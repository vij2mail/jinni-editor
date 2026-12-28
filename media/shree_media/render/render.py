# ruff: noqa: E501  (long ffmpeg argument lists and plan literals)
"""Full-quality render of an effects-plan from the ORIGINAL recording (laptop render_edit_pro.py, M1-10).

Same steps and safety rules as the laptop script:

1. SHA-256 of the source must equal ``plan.sourceSha256``; a proxy is accepted only in reference
   mode (``reference_from_proxy=True``), whose output name must contain "reference".
2. The plan is validated (no Shimmer/overlay on effect-free sections, those sections kept in full).
3. Shimmer on the reading only (``shree_media.beauty``, chunked and resumable).
4. Pro pass (grade + virtual cameras) if the plan has a "pro" section, then the voice chain's gain
   and latency are measured.
5. One ffmpeg pass: overlays + frame/sample-exact trim (``render.graph``).
6. Verify (frames, A/V length, audio sync <= 1 frame, picture on the planned frame); only a passing
   render is moved to ``out``. Nothing is ever overwritten; every run has its own work folder.

Cloud I/O is not here (M2 jobs wrap this); paths are local.
"""

import datetime
import json
import logging
import math
import os
import posixpath
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from shree_media.beauty import runner as beauty
from shree_media.ffmpeg import filter_complex_file_args, require_tools, run_tool
from shree_media.hashing import sha256_file
from shree_media.mastering import source as srcaudio
from shree_media.probe import count_frames
from shree_media.render import audio, graph, pro_pass, profile, verify
from shree_media.timebase import FrameRange

log = logging.getLogger("shree_media.render")


class RenderError(RuntimeError):
    pass


@dataclass(frozen=True)
class Options:
    beauty_cfg: dict[str, Any]
    face_model: Path
    reference_from_proxy: bool = False
    reference_intermediate: Path | None = None  # reference mode only: a checked Shimmer proxy
    test_until: float | None = None  # testing only: keep ranges up to this source second
    chunk_s: float = beauty.CHUNK_S
    # render-job (M2-05): Shimmer (and pro) already done in parallel tasks and joined; must have
    # exactly the source's frame count. Used in place (not copied).
    prebuilt_intermediate: Path | None = None
    prebuilt_has_pro: bool = False
    # profile.HQ_1080: overlays converted to YUV with the BT.709 matrix, the output tagged BT.709
    exact_color: bool = False
    # profile.HQ_1080: whole-mix true-peak ceiling (dBTP), enforced by a limiter and the audio gate
    max_true_peak_dbtp: float | None = None
    # profile.HQ_1080 (M2-13): the plan's pro.audio.source mastered from the original (no voice chain)
    source_audio: bool = False


def asset_resolver(asset_root: str | Path) -> Callable[[str], str]:
    """Plan paths (``assets_v3/x.webm``) relative to the folder that holds them (as the laptop's P())."""
    root = str(asset_root)
    return lambda rel: rel if os.path.isabs(rel) else posixpath.normpath(posixpath.join(root, rel))


def beauty_frames(ranges: list[list[float]], fps: float) -> tuple[FrameRange, ...]:
    """The laptop engine's ``--only a-b``: frames with a <= n/fps <= b (both ends inclusive)."""
    return tuple(FrameRange(math.ceil(a * fps - 1e-6), math.floor(b * fps + 1e-6) + 1) for a, b in ranges)


def _edit_span(franges: Any, fps: float, f0: int, f1: int) -> tuple[float, float] | None:
    """Source frames [f0, f1) -> the edit seconds of the part of them that is kept (None if none is)."""
    acc, t0, t1 = 0, None, None
    for a, b in franges:
        lo, hi = max(a, f0), min(b, f1)
        if lo < hi:
            t0 = (acc + lo - a) / fps if t0 is None else t0
            t1 = (acc + hi - a) / fps
        acc += b - a
    return None if t0 is None or t1 is None else (t0, t1)


def audio_gate(out: Path, plan: dict[str, Any], franges: Any, fps: float, voice: bool,
               max_tp: float | None, rep: dict[str, Any]) -> dict[str, Any]:  # fmt: skip
    """Mandatory loudness gate on the encoded render (Dec 2026): the reading at the plan's target
    (+- GATE_TOLERANCE_LU) and, with a true-peak ceiling, no peak above it. Adds ``audio`` to the report;
    a failure sets ``passed`` False through ``error_audio`` so the render is not published."""
    out_rep: dict[str, Any] = {"audio": rep}
    if not voice:
        return out_rep
    rd = [round(x * fps) for x in plan["pro"]["camera"]["range"]]
    span = _edit_span(franges, fps, rd[0], rd[1])  # a test render may keep only the reading's start
    if span is None or span[1] - span[0] < 3.0:
        out_rep["error_audio"] = f"the edit keeps too little of the reading to check its loudness: {span}"
        return out_rep
    t0, t1 = span
    target = plan["pro"]["audio"]["params"]["loudness"]["I"]
    i, tp, whole_tp = audio.output_loudness(out, t0, t1)
    rep.update({"reading_s": [round(t0, 3), round(t1, 3)], "target_lufs": target, "reading_lufs": i,
                "reading_tp_dbtp": tp, "whole_tp_dbtp": whole_tp})  # fmt: skip
    bad = []
    if abs(i - target) > audio.GATE_TOLERANCE_LU:
        bad.append(f"reading at {i} LUFS, target {target} +-{audio.GATE_TOLERANCE_LU}")
    if max_tp is not None and whole_tp > max_tp:
        bad.append(f"true peak {whole_tp} dBTP above {max_tp}")
    if bad:
        out_rep["error_audio"] = "; ".join(bad)
    return out_rep


def _count_inputs(args: list[str]) -> int:
    return sum(1 for a in args if a == "-i")


def _master_audio(src: Path, plan: dict[str, Any], franges: Any, fps: float, a_offset: float,
                  work: Path) -> tuple[Path, Any, Any, Any]:  # fmt: skip
    """The delivered audio track for ``franges`` (``shree_media.mastering.srcaudio.master``)."""
    try:
        spec = srcaudio.Spec.from_plan(plan)
    except srcaudio.MasteringError as e:
        raise RenderError(f"{e}: re-run assets-job for this plan (HQ_1080 needs pro.audio.source)") from e
    cuts = srcaudio.Cuts(list(franges), fps)
    tr = (plan.get("pro") or {}).get("transitions", {})
    declick = (tr.get("audio_micro_crossfade_ms", 0) or 0) / 1000.0 if tr.get("enabled") else 0.0
    m = srcaudio.master(src, spec, cuts, a_offset, work, declick_s=declick)
    log.info("source audio: gains %s, limiter %.2f dBFS, delay %d samples undone, tries %s", m.gains_db,
             m.limiter_dbfs, m.processing_delay_samples, [t["whole"]["TP"] for t in m.tries])  # fmt: skip
    return Path(m.track), spec, cuts, m


def render(
    plan_path: str | Path, source: str | Path, out: str | Path, *, asset_root: str | Path, opts: Options
) -> dict[str, Any]:
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    src, out = Path(source).resolve(), Path(out).resolve()
    if not src.exists():
        raise RenderError(f"source not found: {src}")
    require_tools("ffmpeg", "ffprobe")

    digest = sha256_file(src)
    if digest == plan["sourceSha256"]:
        ref_mode = False
    elif opts.reference_from_proxy and digest == plan.get("proxySha256"):
        ref_mode = True
        log.info("SHA-256 matches the PROXY - reference/test mode")
    else:
        raise RenderError(
            f"SHA-256 mismatch (file {digest}, plan {plan['sourceSha256']}): wrong or modified recording"
        )
    if ref_mode and "reference" not in out.name.lower():
        raise RenderError("in proxy reference mode the output name must contain 'reference'")
    if opts.reference_intermediate and not ref_mode:
        raise RenderError("reference_intermediate is only allowed in proxy reference mode")
    if opts.prebuilt_intermediate and (opts.reference_intermediate or opts.test_until):
        raise RenderError(
            "prebuilt_intermediate cannot be combined with reference_intermediate or test_until"
        )
    if "Completed" in out.parts:
        raise RenderError("output must not be inside Completed")
    if out.exists():
        raise FileExistsError(f"output already exists, not overwriting: {out}")

    info = verify.probe(str(src))
    fps = info["fps"]
    if abs(fps - plan["fps"]) > 0.01:
        raise RenderError(f"frame rate {fps} differs from plan {plan['fps']}")
    nframes = info["nb_frames"] or round(info["dur"] * fps)
    verify.validate(plan, fps)
    franges = graph.frame_ranges(plan, fps, nframes)
    if opts.test_until:
        franges = [(x, min(y, int(opts.test_until * fps))) for x, y in franges if x < opts.test_until * fps]
    a_offset = info["a_start"] - info["v_start"]
    log.info("source %dx%d @ %g fps, %d frames; audio offset %.1f ms; %d ranges -> %.3f s", info["w"], info["h"],
             fps, nframes, a_offset * 1000, len(franges), sum(b - x for x, b in franges) / fps)  # fmt: skip

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    work = out.parent / f"work_{stamp}_{os.getpid()}"
    work.mkdir(parents=True, exist_ok=False)

    # 1) Shimmer on the reading only
    inter = work / "shimmer_intermediate.mp4"
    total = int((opts.test_until + 1) * fps) if opts.test_until else nframes
    if opts.reference_intermediate:
        shutil.copy(opts.reference_intermediate, inter)
    elif opts.prebuilt_intermediate:
        inter = Path(opts.prebuilt_intermediate)
    else:
        job = beauty.Job(src=src, work_dir=work / "beauty", cfg=opts.beauty_cfg, model_path=opts.face_model,
                         width=info["w"], height=info["h"], fps=fps, total_frames=total,
                         only=beauty_frames(plan["beauty"]["ranges"], fps), crf=12, x264_preset="slow")  # fmt: skip
        beauty.concat(beauty.run(job, opts.chunk_s), inter, expected_frames=total)
    ii = verify.probe(str(inter))
    if (ii["w"], ii["h"]) != (info["w"], info["h"]):
        raise RenderError("Shimmer intermediate resolution differs from the source")
    exp_inter = total if not opts.reference_intermediate else nframes
    if opts.prebuilt_intermediate:
        if (got := count_frames(inter)) != nframes:  # joined chunks: exact, counted
            raise RenderError(f"prebuilt intermediate has {got} frames, the source {nframes}")
    elif ii["nb_frames"] is not None and abs(ii["nb_frames"] - exp_inter) > 2:
        raise RenderError(f"Shimmer intermediate has {ii['nb_frames']} frames, expected {exp_inter}")

    # 1b) pro preset: grade + virtual cameras
    pro = plan.get("pro") or {}
    if (
        pro.get("camera", {}).get("enabled") or pro.get("grade", {}).get("enabled")
    ) and not opts.prebuilt_has_pro:
        inter2 = work / "pro_intermediate.mp4"
        pp = pro_pass.prepare(inter, plan)
        crf, preset = (16, "veryfast") if ref_mode else (12, "slow")
        until = (
            FrameRange(0, min(ii["nb_frames"] or total, int((opts.test_until + 1) * fps)))
            if opts.test_until
            else None
        )
        rep = pro_pass.run(inter, inter2, pp, frames=until, crf=crf, x264_preset=preset)
        log.info("pro pass: %s", rep)
        inter = inter2
    vg, vl = None, 0
    audio_rep: dict[str, Any] = {"ffmpeg": audio.ffmpeg_version()}
    track = None
    if opts.source_audio:  # M2-13: the delivered track first (seconds of audio work, before the long encode)
        track, spec, cuts, mastered = _master_audio(src, plan, franges, fps, a_offset, work / "audio")
        audio_rep.update({"mode": "source", **asdict(mastered)})
    elif pro.get("audio", {}).get("enabled"):
        vl = audio.chain_latency_samples(plan)
        # closed loop on the graph's own voice branch (not a prediction on another path: Dec 2026 fix)
        vg, passes = audio.calibrate_voice_gain(str(src), plan, fps, a_offset, vl)
        audio_rep.update({"voice_gain_db": vg, "voice_latency_samples": vl, "calibration": passes})
        log.info("voice gain %+.2f dB (calibrated: %s); latency %d samples undone", vg, passes, vl)
    final_peak = None
    if opts.max_true_peak_dbtp is not None and track is None:
        limit = opts.max_true_peak_dbtp - 1.0  # headroom for the AAC encode
        final_peak = (audio.peak_limiter(limit), audio.peak_limiter_latency(limit))
        audio_rep.update({"peak_limiter_dbfs": limit, "peak_limiter_latency_samples": final_peak[1]})

    # 2) overlays + frame/sample-exact trim in one ffmpeg pass
    inputs, fc = graph.build_graph(plan, info["w"], info["h"], fps, info["dur"], franges, a_offset, vg, vl,
                                   P=asset_resolver(asset_root), exact_color=opts.exact_color,
                                   final_peak=final_peak, audio_track=track is not None)  # fmt: skip
    gpath = work / "graph.txt"
    gpath.write_text(";\n".join(fc), encoding="utf-8", newline="\n")
    tmp = work / "render.mp4"
    enc = (["-preset", "medium", "-crf", "20", "-maxrate", "3000k", "-bufsize", "6000k"] if ref_mode
           else ["-preset", "slow", "-crf", "16"])  # fmt: skip
    if track is None:
        amap = ["-map", "[aout]", "-c:a", "aac", "-b:a", "256k", "-ar", str(graph.SR)]
        extra_in: list[str] = []
    else:  # the mastered, peak-checked AAC exactly as encoded (its true peak was measured on these bytes)
        amap = ["-map", f"{2 + _count_inputs(inputs)}:a:0", "-c:a", "copy"]
        extra_in = ["-i", str(track)]
    run_tool(["ffmpeg", "-n", "-v", "error", "-nostdin", "-i", str(inter), "-i", str(src), *inputs, *extra_in,
              *filter_complex_file_args(gpath), "-map", "[vout]", *amap,
              "-c:v", "libx264", *enc, "-pix_fmt", "yuv420p", "-r", str(fps),
              *(profile.BT709_TAGS if opts.exact_color else []),
              "-movflags", "+faststart", str(tmp)])  # fmt: skip

    # 3) verify, then publish (never overwrite)
    src_off = info["v_start"] - min(info["v_start"], info["a_start"])
    report = verify.verify(str(tmp), str(src), str(inter), plan, franges, fps, a_offset, src_off)
    if track is None:
        report.update(audio_gate(tmp, plan, franges, fps, vg is not None, opts.max_true_peak_dbtp, audio_rep))
    else:  # the full audio QC on the delivered file (M2-13): nothing is published on a failure
        qc = srcaudio.check(tmp, Path(mastered.reference), spec, cuts, mastered.limiter_dbfs)
        report["audio"] = {**audio_rep, "qc": qc.to_json()}
        if not qc.passed:
            report["error_audio"] = "; ".join(qc.problems)
    if "error_audio" in report:
        report["passed"] = False
    report.update({"source": str(src), "sourceSha256": digest, "plan": str(Path(plan_path).resolve()),
                   "work": str(work), "resolution": f"{info['w']}x{info['h']}", "fps": fps,
                   "reference_mode": ref_mode})  # fmt: skip
    (work / "render_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if not report["passed"]:
        raise RenderError(f"verification failed - output NOT published. See {work / 'render_report.json'}")
    if out.exists():
        raise FileExistsError(f"output appeared meanwhile, not overwriting: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(tmp), str(out))
    shutil.copy(work / "render_report.json", out.with_name(out.stem + "_render_report.json"))
    log.info("DONE -> %s", out)
    return report
