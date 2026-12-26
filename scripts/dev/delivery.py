# ruff: noqa: E501
"""DEV delivery helpers for dev_run (laptop): new recordings in, verified finals out.

prepare-raw FILE --workshop DIR          Jinni's job for a recording: Queue/<id>_<name> (hard link, or a
                                         copy; the recording itself is never touched) + manifest.json
                                         from ffprobe and SHA-256. Re-running finds the same id.
download-analysis VIDEO RUN --to DIR     the run's intake + analysis files (probe, sections, pauses,
                                         sentences, words, asr, whisper, proxy) for writing decisions
download-final VIDEO RUN --as NAME       the verified render (<video>_edited.mp4) + render_report.json
qc VIDEO RUN --original F --final F      visual QC of the delivered file against the ORIGINAL (M2-06 subset):
                                         format/tags, no upscaling, colour/tone, detail, blockiness, stills
report VIDEO RUN                         elapsed time and compute cost per phase (Cloud Run list prices)
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from shree_contracts import JobName, Manifest, Phase, PhaseManifest
from shree_contracts.manifest import StreamInfo
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import Storage, sha256_file
from shree_orchestrator.cost import manifest_cost

OPS = "Oprations"
#: Cloud Run jobs (infra/modules/jobs): vCPU, GiB; list prices us-central1, instance billing


# ---------------------------------------------------------------- prepare-raw


def stream_info(path: Path) -> StreamInfo:
    from shree_media.probe import probe

    i = probe(path)
    if i.color_transfer in ("smpte2084", "arib-std-b67"):
        raise SystemExit(f"{path.name} is HDR ({i.color_transfer}); export it as SDR BT.709 first")
    return StreamInfo(
        duration=round(i.duration, 6), width=i.width, height=i.height, audio=i.has_audio,
        audioDuration=None if i.audio_duration is None else round(i.audio_duration, 6),
        videoIndex=i.video_index, audioIndex=i.audio_index, transfer=i.color_transfer or "unknown",
        primaries=i.color_primaries or "unknown", space=i.color_space or "unknown",
        range=i.color_range or "unknown", pixelFormat=i.pix_fmt or "unknown", rotation=i.rotation,
    )  # fmt: skip


def prepare_raw(recording: Path, workshop: Path) -> str:
    """Queue/<id>_<name> + Proxies/<id>/manifest.json. Returns the video id (the same on a re-run)."""
    if not recording.is_file():
        raise SystemExit(f"not found: {recording}")
    queue, proxies = workshop / OPS / "Queue", workshop / OPS / "Proxies"
    queue.mkdir(parents=True, exist_ok=True)
    size = recording.stat().st_size
    for q in queue.glob(f"*_{recording.name}"):
        vid = q.name.split("_", 1)[0]
        mf = proxies / vid / "manifest.json"
        if q.stat().st_size == size and mf.exists():
            m = Manifest.model_validate_json(mf.read_text(encoding="utf-8"))
            print(f"{recording.name}: already prepared as {vid} (manifest kept)")
            if m.sourceBytes != size:
                raise SystemExit(f"{mf} does not match {recording}")
            return vid
    vid = uuid.uuid4().hex
    dst = queue / f"{vid}_{recording.name}"
    try:
        os.link(recording, dst)  # same file, no copy; deleting the link never deletes the recording
    except OSError:
        shutil.copy2(recording, dst)
    print(f"{recording.name}: SHA-256 and ffprobe...", flush=True)
    info = stream_info(dst)
    if info.rotation not in (0,):
        print(f"warning: rotation {info.rotation} - intake checks the frame size against the manifest")
    m = Manifest(
        videoId=vid, sourceFile=dst.name, sourceBytes=size, sourceSha256=sha256_file(dst), source=info
    )
    (proxies / vid).mkdir(parents=True, exist_ok=True)
    (proxies / vid / "manifest.json").write_text(
        m.model_dump_json(indent=2, exclude_none=True), encoding="utf-8"
    )
    print(f"{recording.name}: {info.width}x{info.height}, {info.duration:.1f} s, {info.space}/{info.range}, "
          f"{size / 1024**3:.2f} GiB -> video {vid}")  # fmt: skip
    return vid


# ---------------------------------------------------------------- downloads


def _outputs(storage: Storage, video: str, run: str, phase: Phase) -> dict[str, str]:
    from dev_run import job_args

    a = job_args(JobName.ASSETS, video, run)
    m = PhaseManifest.model_validate_json(storage.read_bytes(manifest_uri(a, 0, phase)))
    return {o.uri.rsplit("/", 1)[-1]: o.uri for o in m.outputs}


ANALYSIS_FILES = ("probe.json", "sections.json", "pauses.json", "sentences.json", "words.json", "asr.json",
                  "whisper.json", "proxy.mp4")  # fmt: skip


def download_analysis(storage: Storage, video: str, run: str, to: Path) -> Path:
    files = {**_outputs(storage, video, run, Phase.INTAKE), **_outputs(storage, video, run, Phase.ANALYSIS)}
    out = to / video / run
    out.mkdir(parents=True, exist_ok=True)
    for name in ANALYSIS_FILES:
        if name in files and not (out / name).exists():
            storage.download_file(files[name], out / name)
            print(f"downloaded {name}")
    print(f"analysis files: {out.resolve()}")
    return out


def download_final(storage: Storage, video: str, run: str, name: str, to: Path) -> Path:
    files = _outputs(storage, video, run, Phase.RENDER)
    edited = next((u for n, u in files.items() if n.endswith("_edited.mp4")), None)
    if edited is None:
        raise SystemExit(f"{run}: no final render yet")
    report = json.loads(storage.read_bytes(files["render_report.json"]))
    to.mkdir(parents=True, exist_ok=True)
    dst = to / name
    if dst.exists():
        raise SystemExit(f"{dst} exists; never overwritten")
    storage.download_file(edited, dst)
    (to / (Path(name).stem + "_render_report.json")).write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(f"{dst} ({dst.stat().st_size / 1024**2:.0f} MiB, {report.get('nb_frames')} frames, verify passed)")
    return dst


# ---------------------------------------------------------------- report


def report(storage: Storage, video: str, run: str) -> dict[str, Any]:
    """Seconds and compute cost per phase from the phase/task manifests (cost_usd = paid APIs)."""
    from dev_run import job_args

    a = job_args(JobName.ASSETS, video, run)
    rows: list[dict[str, Any]] = []
    for phase in (Phase.INTAKE, Phase.ANALYSIS, Phase.ASSETS, Phase.RENDER):
        uris = []
        if phase is Phase.RENDER:
            for stage in ("shimmer", "pro"):
                uris += [(stage, u) for u in storage.list(f"{a.work_prefix}/{phase.value}/{stage}/")
                         if u.rsplit("/", 1)[-1].startswith("manifest")]  # fmt: skip
        uris.append(("", manifest_uri(a, 0, phase)))
        for stage, uri in uris:
            if storage.stat(uri) is None:
                continue
            c = manifest_cost(PhaseManifest.model_validate_json(storage.read_bytes(uri)))
            rows.append({"phase": phase.value + (f"/{stage}" if stage else ""), "seconds": c.seconds,
                         "compute_usd": round(c.compute_usd, 3), "api_usd": round(c.api_usd, 3), "reused": c.reused})  # fmt: skip
    total = {
        "seconds": sum(r["seconds"] for r in rows),
        "usd": round(sum(r["compute_usd"] + r["api_usd"] for r in rows), 2),
    }
    for r in rows:
        print(
            f"{r['phase']:24} {'reused' if r['reused'] else f'{r["seconds"]:7.0f} s  ${r["compute_usd"] + r["api_usd"]:.2f}'}"
        )
    print(f"{'total (task-seconds)':24} {total['seconds']:7.0f} s  ${total['usd']:.2f}")
    return {"video": video, "run": run, "phases": rows, "total": total}


# ---------------------------------------------------------------- qc


FACE_MODEL = Path(
    r"C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop\Oprations\Golden\package_v1\beauty\models\face_landmarker.task"
)


def qc(storage: Storage, video: str, run: str, original: Path, final: Path, out_dir: Path = Path(),
       face_model: Path | None = FACE_MODEL) -> int:  # fmt: skip
    """Delivered file vs the ORIGINAL at the same source frame (shree_jobs.finalqc, as qc-job runs it).
    The run's overlay assets are read from its 5-assets package (read-only) for the overlay colours."""
    import tempfile

    import cv2
    from dev_run import job_args
    from shree_jobs.compare import verdict
    from shree_jobs.finalqc import check_final

    files = _outputs(storage, video, run, Phase.ASSETS)
    eff = json.loads(storage.read_bytes(files["effects-plan.json"]))
    plan = json.loads(storage.read_bytes(files["plan.json"]))
    validation = (
        json.loads(storage.read_bytes(files["validation.json"])) if "validation.json" in files else {}
    )
    has_dec = storage.stat(manifest_uri(job_args(JobName.ASSETS, video, run), 0, Phase.DECISIONS)) is not None
    dec_files = _outputs(storage, video, run, Phase.DECISIONS) if has_dec else {}
    retakes = []
    if dec_files:
        d = json.loads(storage.read_bytes(next(iter(dec_files.values()))))
        retakes = [(r["start"], r["end"]) for r in d.get("retakes", [])]
    tmp = Path(tempfile.mkdtemp(prefix="qc-assets-"))

    def asset(name: str) -> Path | None:  # plan file name -> a local copy of the package's file
        uri = files.get(name.rsplit("/", 1)[-1])
        if uri is None:
            return None
        dest = tmp / name.rsplit("/", 1)[-1]
        if not dest.exists():
            storage.download_file(uri, dest)
        return dest

    model = face_model if face_model is not None and Path(face_model).exists() else None
    a = job_args(JobName.ASSETS, video, run)
    side = next(
        (u for u in storage.list(f"{a.work_prefix}/6-render/pro/") if u.endswith(".json") and "/pro_" in u),
        None,
    )
    grade = json.loads(storage.read_bytes(side)).get("grade") if side else None
    out = check_final(
        original, final, eff, plan, retakes, validation, face_model=model, asset=asset, grade=grade
    )
    checks, rows = out.checks, out.stills
    result = verdict(checks)
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"{c.status:5} {c.name:{width}}  {c.detail}")
    print(f"QC {video} / {run}: {result}")
    stem = out_dir / f"qc-{video}-{run}"
    if out.sheet is not None:
        cv2.imwrite(str(stem) + "_stills.jpg", out.sheet, [cv2.IMWRITE_JPEG_QUALITY, 92])
    Path(str(stem) + ".json").write_text(json.dumps({"result": result, "checks": [c.__dict__ for c in checks],
                                                     "stills": rows, "metrics": out.metrics, "joins": out.joins},
                                                    indent=2, default=str), encoding="utf-8")  # fmt: skip
    print(f"report: {Path(str(stem) + '.json').resolve()} (stills: original left, delivered right)")
    return 1 if result == "FAIL" else 0
