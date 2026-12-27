# ruff: noqa: E501
"""qc-job (M2-06): checks that keep a run honest, in the cloud.

Stage ``preflight`` (before any render spend; the orchestrator's preflight gate):

- ``rules``: the 5-assets package against the channel's editing rules (``freshcheck``): protected
  sections, only confirmed retakes cut (silence removal off), B-roll narration-synchronized and never
  over card handling, Shimmer with the approved settings on the reading only, cards, subtitles,
  cameras never upscaling, HQ_1080 delivery settings.
- ``cut``: every join of the cut on the original's own audio and words (``cutcheck``): no word
  clipped, joins in quiet audio.

The same checks as the laptop's ``dev_run validate-fresh`` / ``verify-cut``, on the same inputs, read
by their SHA-256 from the run's manifests. The approved Shimmer settings are those of the approved
package (``data/approved_shimmer.json``, kept equal to the fixture by a test), never the library's
copy, so the check cannot pass by comparing the preset with itself.

A FAIL is a result, not a job failure: the job succeeds and writes ``preflight.json`` with
``"result": "FAIL"``; the orchestrator stops the run (no retry, no render). Only a crash fails the job.

Final stage (no stage; the orchestrator's QC gate): ``finalqc.check_final`` on the delivered render
against the ORIGINAL recording at the same source frame (the checks the laptop's ``dev_run qc`` made,
same code). Both files are read where they are, through read-only Cloud Storage mounts of the raw and
work buckets (``SHREE_GCS_MOUNT``/<bucket>/<object>): the original (up to ~2 GB) and the render do not
fit in the job's in-memory disk. Each is SHA-256-checked against its manifest while it is read.
Reports: ``qc_report.json`` + ``qc_stills.jpg`` (original left, delivered right) under ``7-qc/``.
"""

from __future__ import annotations

import hashlib
import json
import os
from importlib import resources
from pathlib import Path
from typing import Any

from shree_contracts import EditDecisions, OutputFile, Phase, Words
from shree_contracts.analysis import Pauses

from shree_jobs.runtime.runner import JobContext

PREFLIGHT = "preflight"


def approved_shimmer() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        resources.files("shree_jobs.data").joinpath("approved_shimmer.json").read_text(encoding="utf-8")
    )
    return dict(data["parameters"])


def _outputs(ctx: JobContext, phase: Phase) -> dict[str, Any]:
    m = ctx.phase_manifest(phase)
    return {o.uri.rsplit("/", 1)[-1]: o for o in m.outputs if "/assets/" not in o.uri}


def _json(ctx: JobContext, f: Any) -> Any:
    return json.loads(ctx.fetch(f).read_text(encoding="utf-8"))


def rules(ctx: JobContext) -> dict[str, Any]:
    from shree_jobs.compare import verdict
    from shree_jobs.freshcheck import check

    assets, analysis = _outputs(ctx, Phase.ASSETS), _outputs(ctx, Phase.ANALYSIS)
    decided = next(iter(_outputs(ctx, Phase.DECISIONS).values()))
    decisions = EditDecisions.model_validate_json(ctx.fetch(decided, "decisions.json").read_bytes())
    words = Words.model_validate_json(ctx.fetch(analysis["words.json"]).read_bytes())
    pauses = Pauses.model_validate_json(ctx.fetch(analysis["pauses.json"]).read_bytes())
    checks = check(
        _json(ctx, assets["effects-plan.json"]), _json(ctx, assets["plan.json"]), decisions,
        srt=ctx.fetch(assets["subtitles.srt"]).read_text(encoding="utf-8"),
        validation=_json(ctx, assets["validation.json"]),
        pauses=[(p.start, p.end) for p in pauses.pauses],
        words=[(w.text, w.start, w.end) for w in words.words],
        approved_shimmer=approved_shimmer(),
    )  # fmt: skip
    return {"result": verdict(checks), "checks": [c.__dict__ for c in checks]}


def cut(ctx: JobContext) -> dict[str, Any]:
    from shree_media.audio import load_wav

    from shree_jobs.cutcheck import check_joins, room_tone

    plan = _json(ctx, _outputs(ctx, Phase.ASSETS)["plan.json"])
    keeps = [(k["start"], k["end"]) for k in plan["keepRanges"]]
    words = Words.model_validate_json(ctx.fetch(_outputs(ctx, Phase.ANALYSIS)["words.json"]).read_bytes())
    x, sr = load_wav(ctx.fetch(_outputs(ctx, Phase.INTAKE)["audio_plain.wav"]))
    joins = check_joins(keeps, x, sr, [(w.text, w.start, w.end) for w in words.words])
    floor, speech = room_tone(x, sr)
    statuses = {j.status for j in joins}
    result = "FAIL" if "FAIL" in statuses else "WARN" if "WARN" in statuses else "PASS"
    return {"result": result, "keep_ranges": keeps, "room_tone_db": round(floor, 1),
            "speech_threshold_db": round(speech, 1), "joins": [j.as_dict() for j in joins]}  # fmt: skip


MOUNT_ENV = "SHREE_GCS_MOUNT"


def mounted(ctx: JobContext, f: OutputFile) -> Path:
    """A large object read in place through the read-only bucket mount, SHA-256-checked, recorded as an
    input. Without a mount (laptop tests) it is downloaded and checked like any input."""
    root = os.environ.get(MOUNT_ENV)
    if not root:
        return ctx.fetch(f)
    path = Path(root) / f.uri[len("gs://") :]
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(8 * 1024 * 1024):
            h.update(chunk)
    if h.hexdigest() != f.sha256:
        raise RuntimeError(f"{f.uri}: SHA-256 through the mount does not match the manifest")
    ctx.inputs.append(f)
    return path


def _original(ctx: JobContext) -> OutputFile:
    """The raw recording intake read (its manifest's input with the source SHA-256)."""
    intake = ctx.phase_manifest(Phase.INTAKE)
    raws = [
        i
        for i in intake.inputs
        if "-shree-raw/" in i.uri and not i.uri.endswith(".json") and "proxy" not in i.uri
    ]
    if len(raws) != 1:
        raise RuntimeError(f"intake manifest names {len(raws)} original recordings: {[i.uri for i in raws]}")
    return raws[0]


def _face_model() -> Path | None:
    """render-job's face landmarker (baked into the shree-media image); None where it is absent (tests)."""
    try:
        from shree_jobs.render import _face_model as face_model

        path = face_model()
    except Exception:
        return None
    return path if path.exists() else None


def _recorded_grade(ctx: JobContext) -> dict[str, Any] | None:
    """The grade the pro render stage recorded (its chunks' sidecars agree), or None (no pro stage)."""
    try:
        tasks = ctx.stage_manifests(Phase.RENDER, "pro")
    except (FileNotFoundError, RuntimeError):
        return None
    side = next((o for m in tasks for o in m.outputs if o.uri.endswith(".json") and "/pro_" in o.uri), None)
    if side is None:
        return None
    grade = json.loads(ctx.fetch(side, "pro-grade.json").read_text(encoding="utf-8")).get("grade") or None
    return dict(grade) if grade else None


def final(ctx: JobContext) -> dict[str, Any]:

    from shree_jobs.compare import verdict
    from shree_jobs.finalqc import check_final

    assets = _outputs(ctx, Phase.ASSETS)
    eff, plan = _json(ctx, assets["effects-plan.json"]), _json(ctx, assets["plan.json"])
    validation = _json(ctx, assets["validation.json"]) if "validation.json" in assets else {}
    decided = next(iter(_outputs(ctx, Phase.DECISIONS).values()))
    decisions = EditDecisions.model_validate_json(ctx.fetch(decided, "decisions.json").read_bytes())
    render = ctx.phase_manifest(Phase.RENDER)
    edited = [o for o in render.outputs if o.uri.endswith("_edited.mp4")]
    if len(edited) != 1:
        raise RuntimeError(f"6-render lists {len(edited)} final renders")
    package = {
        o.uri.rsplit("/", 1)[-1]: o for o in ctx.phase_manifest(Phase.ASSETS).outputs if "/assets/" in o.uri
    }

    def asset(name: str) -> Path | None:  # a plan file name (assets_v3/x.webm) -> the package's copy
        f = package.get(name.rsplit("/", 1)[-1])
        return ctx.fetch(f, f"assets/{name.rsplit('/', 1)[-1]}") if f else None

    reports = [o for o in render.outputs if o.uri.endswith("render_report.json")]
    render_audio = (_json(ctx, reports[0]).get("audio") or {}) if reports else {}
    out = check_final(mounted(ctx, _original(ctx)), mounted(ctx, edited[0]), eff, plan,
                      [(r.start, r.end) for r in decisions.retakes], validation,
                      face_model=_face_model(), asset=asset, grade=_recorded_grade(ctx),
                      card_drawing=[(c.start, c.end) for c in decisions.card_drawing],
                      enforce_metrics=os.environ.get("SHREE_QC_ENFORCE_METRICS") == "on",
                      render_audio=render_audio, work=ctx.in_dir)  # fmt: skip
    return write_review(out, ctx.out_dir, video=ctx.args.video_id, run=ctx.args.run_id, render=edited[0].uri,
                        result=verdict(out.checks))  # fmt: skip


def write_review(out: Any, folder: Path, *, video: str, run: str, render: str, result: str) -> dict[str, Any]:
    """The reviewer's files (#25 part 3): ``qc_stills.jpg``, ``qc_contact_sheet.jpg``, ``crops/*.jpg`` (1:1,
    original | delivered) and the report, validated as ``QcReport``. Returns the report as a dict."""
    import cv2
    from shree_contracts import QcReport

    folder.mkdir(parents=True, exist_ok=True)
    stills = contact = None
    if out.sheet is not None:
        cv2.imwrite(str(folder / "qc_stills.jpg"), out.sheet, [cv2.IMWRITE_JPEG_QUALITY, 92])
        stills = "qc_stills.jpg"
    if out.contact is not None:
        cv2.imwrite(str(folder / "qc_contact_sheet.jpg"), out.contact, [cv2.IMWRITE_JPEG_QUALITY, 88])
        contact = "qc_contact_sheet.jpg"
    crops = []
    for c in out.crops:
        (folder / c["file"]).parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(folder / c["file"]), c["image"], [cv2.IMWRITE_JPEG_QUALITY, 95])
        crops.append({k: v for k, v in c.items() if k != "image"})
    report = QcReport(video=video, run=run, render=render, result=result, checks=[c.__dict__ for c in out.checks],
                      metrics=out.metrics, stills=out.stills, joins=out.joins, stills_sheet=stills,
                      contact_sheet=contact, crops=crops)  # fmt: skip
    data: dict[str, Any] = json.loads(report.model_dump_json())
    return data


def work(ctx: JobContext) -> None:
    if ctx.args.stage is None:
        report = final(ctx)
        (ctx.out_dir / "qc_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(f"qc final {ctx.args.run_id}: {report['result']}")
        return
    if ctx.args.stage != PREFLIGHT:
        raise ValueError(f"qc-job: unknown stage {ctx.args.stage!r}")
    reports = {"rules": rules(ctx), "cut": cut(ctx)}
    for name, report in reports.items():
        (ctx.out_dir / f"{name}.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    summary = {
        "video": ctx.args.video_id, "run": ctx.args.run_id,
        "result": "FAIL" if any(r["result"] == "FAIL" for r in reports.values()) else
                  "WARN" if any(r["result"] == "WARN" for r in reports.values()) else "PASS",
        "checks": {name: r["result"] for name, r in reports.items()},
        "failed": {name: [c for c in r.get("checks", r.get("joins", [])) if c.get("status") == "FAIL"]
                   for name, r in reports.items() if r["result"] == "FAIL"},
    }  # fmt: skip
    (ctx.out_dir / "preflight.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"qc preflight {ctx.args.run_id}: {summary['result']} {summary['checks']}")
