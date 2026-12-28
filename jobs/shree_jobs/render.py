"""render-job (phase 6-render): the full-quality edit from the ORIGINAL recording, in parallel tasks.

One render is three executions of render-job (the orchestrator, or ``dev_run``, starts them in order):

1. ``stage="shimmer"``, N tasks: the recording is cut into 60 s chunks (``beauty.plan_chunks``);
   task i does chunks i, i+N, i+2N... Shimmer on the reading only (frames outside the beauty ranges
   are passed through untouched), x264 slow, 4:4:4 CRF 8 (``PROFILE``), frame count checked per chunk.
2. ``stage="pro"``, N tasks (only when the plan has a grade or virtual cameras): every task joins
   all Shimmer chunks (stream copy, exact frame count), measures the grade on the whole reading
   (``pro_pass.prepare``: 20 sampled frames, identical in every task), then runs the pro pass on its
   own chunks' frame ranges.
3. final (no stage, 1 task): joins the last stage's chunks (exact frame count) and hands the result
   to ``shree_media.render.render`` as a prebuilt intermediate: SHA-256 of the original, plan
   validation, voice chain, overlays + frame/sample-exact trim in one ffmpeg pass, verify (frames,
   A/V length, audio sync <= 1 frame, picture on the planned frame). Only a passing render is kept:
   ``<video>_edited.mp4`` + ``render_report.json`` in ``6-render/``.

Every task stays far under Cloud Run's 1 h limit: a 60 s chunk of Shimmer or pro pass takes minutes,
and the final pass is the laptop's single overlay encode (about 17 min there for a 14 min video;
render-job has 8 vCPU for it). Each stage's files live under ``6-render/<stage>/`` with one manifest
per task, so a retried task redoes only its own chunks and a finished stage is skipped on re-run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from shree_contracts import MediaProbe, OutputFile, Phase
from shree_media.beauty import load_preset
from shree_media.beauty import runner as beauty
from shree_media.render import Options, RenderError, beauty_frames, pro_pass, render
from shree_media.render.profile import HQ_1080

from shree_jobs import library
from shree_jobs.runtime import JobContext
from shree_jobs.runtime.runner import failure_uri
from shree_jobs.runtime.storage import download_verified, join

STAGES = ("shimmer", "pro")
CHUNK_S = beauty.CHUNK_S
#: the render profile (shree_media.render.profile): near-lossless 4:4:4 intermediates, colour-exact
#: conversions, Lanczos camera warp, one mild sharpen on the final framing
PROFILE = HQ_1080
CRF, X264_PRESET = PROFILE.intermediate_crf, PROFILE.x264_preset
_CHUNK = re.compile(r"^(?:beauty|pro)_(\d{4})_(\d{6})_(\d{6})\.mp4$")
#: tests replace the beauty engine/face tracker (they need OpenCV + MediaPipe)
FACTORIES: dict[str, Any] = {}


class RenderJobError(RuntimeError):
    pass


class AudioHeldError(RenderError):
    """The render passed every check but the audio QC (M2-13): deterministic, so not retried; the run stops
    until a person adds ``audio_rides`` / ``audio_accepts`` to the decisions (QC lists the moments)."""

    permanent = True


def held_uri(ctx: JobContext) -> str:
    """``6-render[/<stage>]/attempt-<n>.audio-held-task-<i>.json``: the held render's audio QC report."""
    return failure_uri(ctx.args, ctx.task.index).replace(".failed-task-", ".audio-held-task-")


def _by_name(outputs: list[OutputFile]) -> dict[str, OutputFile]:
    return {o.uri.rsplit("/", 1)[-1]: o for o in outputs}


def _rel(uri: str) -> str:
    """Path of an output inside its attempt folder: ``.../attempt-1.0/assets/x.webm`` -> ``assets/x.webm``."""
    m = re.search(r"/attempt-[^/]+/(?:task-\d{3}/)?(.+)$", uri)
    if not m:
        raise RenderJobError(f"not an attempt output: {uri}")
    return m.group(1)


class _Inputs:
    def __init__(self, ctx: JobContext) -> None:
        intake_m = ctx.phase_manifest(Phase.INTAKE)
        self.assets = ctx.phase_manifest(Phase.ASSETS).outputs
        intake = _by_name(intake_m.outputs)
        top = {_rel(o.uri): o for o in self.assets}
        if "effects-plan.json" not in top:
            raise RenderJobError("5-assets has no effects-plan.json")
        self.plan_file = top["effects-plan.json"]
        self.plan: dict[str, Any] = json.loads(ctx.fetch(self.plan_file).read_text(encoding="utf-8"))
        self.probe = MediaProbe.model_validate_json(
            ctx.fetch(intake["probe.json"]).read_text(encoding="utf-8")
        )
        if self.plan["sourceSha256"] != self.probe.sourceSha256:
            raise RenderJobError("effects-plan.json is for a different recording than probe.json")
        original = next((i for i in intake_m.inputs if i.sha256 == self.probe.sourceSha256), None)
        if original is None:
            raise RenderJobError("intake's manifest does not list the original as an input")
        self.original = original
        self.fps = self.probe.fps
        self.chunks = beauty.plan_chunks(self.probe.total_frames, self.fps, CHUNK_S)

    @property
    def has_pro(self) -> bool:
        pro = self.plan.get("pro") or {}
        return bool(pro.get("camera", {}).get("enabled") or pro.get("grade", {}).get("enabled"))

    def fetch_original(self, ctx: JobContext) -> Path:
        suffix = Path(self.original.uri).suffix
        return ctx.fetch_uri(self.original.uri, self.original.sha256, name=f"source{suffix}")


def _mine(chunks: list[beauty.Chunk], ctx: JobContext) -> list[beauty.Chunk]:
    return [c for c in chunks if c.index % ctx.task.count == ctx.task.index]


def _beauty_cfg(ctx: JobContext, plan: dict[str, Any]) -> dict[str, Any]:
    """The library preset named by the plan; its settings must be the ones the plan recorded."""
    name = plan["beauty"].get("preset", "Shimmer")
    lib = library.prefix()
    for uri in ctx.storage.list(join(lib, library.PRESETS)):
        ctx.fetch_uri(uri, name=f"presets/{uri.rsplit('/', 1)[-1]}")
    cfg = load_preset(name, ctx.in_dir / "presets")
    recorded = plan["beauty"]["parameters"]
    if {k: cfg.get(k) for k in recorded} != recorded:
        raise RenderJobError(f"library preset {name} differs from the settings recorded in the effects-plan")
    return {**cfg, "name": name}


def _face_model() -> Path:
    if p := os.environ.get("SHREE_FACE_MODEL"):
        return Path(p)
    from shree_media.models import model_dir

    return model_dir("face-landmarker") / "face_landmarker.task"


def _stage_chunks(ctx: JobContext, stage: str, chunks: list[beauty.Chunk]) -> list[OutputFile]:
    """One file per planned chunk from a finished stage, in order; refuses gaps and mismatches."""
    found: dict[int, OutputFile] = {}
    for m in ctx.stage_manifests(Phase.RENDER, stage):
        for o in m.outputs:
            if mm := _CHUNK.match(o.uri.rsplit("/", 1)[-1]):
                found[int(mm.group(1))] = o
                c = chunks[int(mm.group(1))] if int(mm.group(1)) < len(chunks) else None
                if c is None or (c.frames.start, c.frames.end) != (int(mm.group(2)), int(mm.group(3))):
                    raise RenderJobError(f"{stage} chunk {o.uri} does not match the chunk plan")
    if sorted(found) != [c.index for c in chunks]:
        missing = sorted({c.index for c in chunks} - set(found))
        raise RenderJobError(f"{stage} stage is missing chunk(s) {missing}")
    return [found[c.index] for c in chunks]


def _join(ctx: JobContext, files: list[OutputFile], out: Path, frames: int) -> Path:
    local = [ctx.fetch(f, name=f"chunks/{f.uri.rsplit('/', 1)[-1]}") for f in files]
    try:
        return beauty.concat(local, out, expected_frames=frames)
    finally:
        for f in local:
            f.unlink(missing_ok=True)


def shimmer(ctx: JobContext) -> None:
    inp = _Inputs(ctx)
    cfg = _beauty_cfg(ctx, inp.plan)
    src = inp.fetch_original(ctx)
    job = beauty.Job(
        src=src, work_dir=ctx.out_dir, cfg=cfg, model_path=_face_model(), width=inp.probe.width,
        height=inp.probe.height, fps=inp.fps, total_frames=inp.probe.total_frames,
        only=beauty_frames(inp.plan["beauty"]["ranges"], inp.fps), crf=CRF, x264_preset=X264_PRESET,
        pix_fmt=PROFILE.intermediate_pix_fmt, exact_color=PROFILE.exact_color,
    )  # fmt: skip
    mine = _mine(inp.chunks, ctx)
    for c in mine:
        beauty.run_chunk(job, c, **FACTORIES)
    src.unlink()
    print(f"shimmer: task {ctx.task.index}/{ctx.task.count} did chunks {[c.index for c in mine]}", flush=True)


def pro(ctx: JobContext) -> None:
    inp = _Inputs(ctx)
    if not inp.has_pro:
        raise RenderJobError("the effects-plan has no grade or virtual cameras: skip the pro stage")
    inter = _join(ctx, _stage_chunks(ctx, "shimmer", inp.chunks), ctx.work_dir / "shimmer.mp4",
                  inp.probe.total_frames)  # fmt: skip
    pp = pro_pass.prepare(inter, inp.plan, PROFILE)
    mine = _mine(inp.chunks, ctx)
    for c in mine:
        name = f"pro_{c.index:04d}_{c.frames.start:06d}_{c.frames.end:06d}.mp4"
        pro_pass.run(inter, ctx.out_dir / name, pp, frames=c.frames, crf=CRF, x264_preset=X264_PRESET,
                     pix_fmt=PROFILE.intermediate_pix_fmt, exact_color=PROFILE.exact_color)  # fmt: skip
    inter.unlink()
    print(f"pro: task {ctx.task.index}/{ctx.task.count} did chunks {[c.index for c in mine]}; "
          f"grade {pp.grade_info}", flush=True)  # fmt: skip


def final(ctx: JobContext) -> None:
    inp = _Inputs(ctx)
    stage = "pro" if inp.has_pro else "shimmer"
    inter = _join(ctx, _stage_chunks(ctx, stage, inp.chunks), ctx.work_dir / "intermediate.mp4",
                  inp.probe.total_frames)  # fmt: skip
    pkg = ctx.work_dir / "package"
    for o in inp.assets:  # the package as assets-job wrote it: plan paths are relative to its root
        download_verified(ctx.storage, o.uri, pkg / _rel(o.uri), o.sha256)
        ctx.inputs.append(o)
    src = inp.fetch_original(ctx)
    out = ctx.work_dir / "render" / f"{inp.probe.videoId}_edited.mp4"
    opts = Options(beauty_cfg={}, face_model=Path("unused"), prebuilt_intermediate=inter,
                   prebuilt_has_pro=inp.has_pro, exact_color=PROFILE.exact_color,
                   max_true_peak_dbtp=PROFILE.max_true_peak_dbtp,
                   source_audio=PROFILE.source_audio)  # fmt: skip
    try:
        report = render(pkg / "effects-plan.json", src, out, asset_root=pkg, opts=opts)
    except RenderError as e:  # the work folder is temporary: put the failed checks in the error (logs)
        reports = sorted(out.parent.glob("work_*/render_report.json"))
        if reports:
            rep = json.loads(reports[-1].read_text(encoding="utf-8"))
            bad = {k: v for k, v in rep.items() if k.startswith("error") or k == "passed"}
            if set(bad) == {"passed", "error_audio"}:  # only the audio QC: a decision, not a retry
                uri = held_uri(ctx)
                ctx.storage.write_bytes(
                    uri, json.dumps(rep.get("audio", {}), indent=2).encode(), "application/json"
                )
                raise AudioHeldError(
                    f"audio QC held the render (report: {uri}): {bad['error_audio'][:1200]}"
                ) from e
            raise RenderError(f"{e}: {json.dumps(bad)[:1500]}") from e
        raise
    src.unlink()
    inter.unlink()
    shutil.move(str(out), ctx.out_dir / out.name)
    shutil.move(str(out.with_name(out.stem + "_render_report.json")), ctx.out_dir / "render_report.json")
    print(
        f"render: {report['nb_frames']} frames, {report['video_duration']:.3f} s, verify passed", flush=True
    )


def work(ctx: JobContext) -> None:
    stage = ctx.args.stage
    if stage == "shimmer":
        shimmer(ctx)
    elif stage == "pro":
        pro(ctx)
    elif stage is None:
        if ctx.args.task_count != 1:
            raise RenderJobError("the final render step runs as one task")
        final(ctx)
    else:
        raise RenderJobError(f"unknown render stage {stage!r} (use {', '.join(STAGES)} or none)")
