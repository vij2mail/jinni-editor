# ruff: noqa: E501, N806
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

import numpy as np
from shree_contracts import JobName, Manifest, Phase, PhaseManifest
from shree_contracts.manifest import StreamInfo
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import Storage, sha256_file

OPS = "Oprations"
#: Cloud Run jobs (infra/modules/jobs): vCPU, GiB; list prices us-central1, instance billing
JOB_RESOURCES = {"intake": (4, 8), "analyze": (4, 8), "assets": (2, 4), "render": (8, 16), "qc": (2, 4)}
VCPU_S, GIB_S = 0.000018, 0.000002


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
    jobs = {Phase.INTAKE: "intake", Phase.ANALYSIS: "analyze", Phase.ASSETS: "assets", Phase.RENDER: "render"}
    for phase, job in jobs.items():
        uris = []
        if phase is Phase.RENDER:
            for stage in ("shimmer", "pro"):
                uris += [(stage, u) for u in storage.list(f"{a.work_prefix}/{phase.value}/{stage}/")
                         if u.rsplit("/", 1)[-1].startswith("manifest")]  # fmt: skip
        uris.append(("", manifest_uri(a, 0, phase)))
        for stage, uri in uris:
            if storage.stat(uri) is None:
                continue
            m = PhaseManifest.model_validate_json(storage.read_bytes(uri))
            forked = str(m.attempt).startswith("fork:")
            cpu, gib = JOB_RESOURCES[job]
            compute = 0.0 if forked else m.seconds * (cpu * VCPU_S + gib * GIB_S)
            rows.append({"phase": phase.value + (f"/{stage}" if stage else ""), "seconds": 0 if forked else m.seconds,
                         "compute_usd": round(compute, 3), "api_usd": round(m.cost_usd, 3), "reused": forked})  # fmt: skip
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


def _frame(path: Path, n: int, w: int, h: int) -> np.ndarray:
    from shree_media.beauty.runner import _frames
    from shree_media.timebase import FrameRange

    return next(_frames(path, FrameRange(n, n + 1), w, h, exact_color=True)).astype(np.float32)


def _hp(x: np.ndarray) -> float:
    import cv2

    y = cv2.cvtColor(x.astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32)
    return float((y - cv2.GaussianBlur(y, (0, 0), 1.5)).std())


def _block(x: np.ndarray) -> float:
    import cv2

    d = np.abs(np.diff(cv2.cvtColor(x.astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32), axis=1))
    return float(d[:, 7::8].mean() / max(d.mean(), 1e-6))


def qc(storage: Storage, video: str, run: str, original: Path, final: Path, out_dir: Path = Path()) -> int:
    """Delivered file vs the ORIGINAL at the same source frame (keep ranges map edit -> source)."""
    import cv2
    from shree_jobs.compare import Check, verdict
    from shree_media.probe import probe

    files = _outputs(storage, video, run, Phase.ASSETS)
    eff = json.loads(storage.read_bytes(files["effects-plan.json"]))
    plan = json.loads(storage.read_bytes(files["plan.json"]))
    fps = float(eff["fps"])
    keeps = [(k["start"], k["end"]) for k in plan["keepRanges"]]
    fi, oi = probe(final), probe(original)
    checks: list[Check] = []
    kept = round(sum(b - a for a, b in keeps) * fps)
    nb = fi.nb_frames or round(fi.duration * fps)
    fmt_ok = ((fi.width, fi.height) == (min(oi.width, 1920), min(oi.height, 1080)) and fi.pix_fmt == "yuv420p"
              and fi.color_space == "bt709" and fi.color_primaries == "bt709" and fi.color_transfer == "bt709")  # fmt: skip
    checks.append(Check("format and colour tags", "PASS" if fmt_ok else "FAIL",
                        f"{fi.width}x{fi.height} {fi.pix_fmt} {fi.color_space}/{fi.color_primaries}/{fi.color_transfer}/"
                        f"{fi.color_range}, {float(fi.fps):.3f} fps"))  # fmt: skip
    checks.append(
        Check("frame count = cut", "PASS" if abs(nb - kept) <= 1 else "FAIL", f"{nb} frames, cut {kept}")
    )
    # silence removal off: the delivered timeline is the original's minus confirmed retakes only
    validation = (
        json.loads(storage.read_bytes(files["validation.json"])) if "validation.json" in files else {}
    )
    from dev_run import job_args

    has_dec = storage.stat(manifest_uri(job_args(JobName.ASSETS, video, run), 0, Phase.DECISIONS)) is not None
    dec_files = _outputs(storage, video, run, Phase.DECISIONS) if has_dec else {}
    retakes = []
    if dec_files:
        d = json.loads(storage.read_bytes(next(iter(dec_files.values()))))
        retakes = [(r["start"], r["end"]) for r in d.get("retakes", [])]
    src_frames = round(float(eff["timeline"]["source_duration"]) * fps)
    expected = src_frames - sum(round(b * fps) - round(a * fps) for a, b in retakes)
    if validation.get("silence_removal") == "off":
        ok = abs(nb - expected) <= 1 + len(retakes)
        checks.append(Check("only confirmed retakes removed", "PASS" if ok else "FAIL",
                            f"{nb} frames; original {src_frames} minus {len(retakes)} retake(s) = {expected}"))  # fmt: skip
    else:
        checks.append(Check("only confirmed retakes removed", "WARN" if validation else "PASS",
                            f"silence removal {validation.get('silence_removal', 'not recorded')}: "
                            f"{(src_frames - nb) / fps:.1f} s removed"))  # fmt: skip
    cam = (eff.get("pro") or {}).get("camera") or {}
    zoomed = [
        s for s in cam.get("shots", []) if cam.get("enabled") and max(s["zoom_from"], s["zoom_to"]) > 1.0005
    ]
    up = bool(zoomed) and oi.height <= fi.height
    checks.append(Check("no upscaling zoom", "FAIL" if up else "PASS",
                        f"{len(zoomed)} zoomed shots on a {oi.height}p source" if up else "original framing"))  # fmt: skip

    def to_source(e: int) -> int:
        t = e / fps
        for a, b in keeps:
            if t < b - a:
                return round((a + t) * fps)
            t -= b - a
        return round(keeps[-1][1] * fps) - 1

    free = [(s["start"], s["end"], s["label"]) for s in eff["effects_free_sections"]]
    reading0 = eff["beauty"]["ranges"][0][0]
    end_card = next((a for a, _, lbl in free if "thank" in lbl.lower()), keeps[-1][1])
    broll = [(b["source_start"], b["source_end"]) for b in eff.get("broll", [])]
    graphics = [(g["source_start"], g["source_end"]) for g in eff.get("graphics", [])]
    # stills: 2 in effect-free sections, 8 in the reading with nothing overlaid
    samples: list[tuple[int, str]] = []
    for a, b, lbl in free[:1] + free[-1:]:
        m = min(0.3, (b - a) / 4)
        e = next((i for i in range(0, nb, 3) if a + m < to_source(i) / fps < b - m), None)
        if e is not None:
            samples.append((e, f"effect-free: {lbl}"))
    clear = [i for i in range(0, nb, 15) if reading0 + 1 < to_source(i) / fps < end_card - 1
             and not any(x - 0.5 <= to_source(i) / fps <= y + 0.5 for x, y in broll + graphics)]  # fmt: skip
    for k in range(8):
        if clear:
            samples.append((clear[round(k * (len(clear) - 1) / 7)], "reading"))
    W, H = fi.width, fi.height
    regions = {
        "top (hair/face)": (W // 4, 0, 3 * W // 4, H // 2),
        "bottom (hands/cards)": (W // 5, H // 2, 4 * W // 5, H),
    }
    rows, sheet = [], []
    for e, kind in samples:
        f, o = _frame(final, e, W, H), _frame(original, to_source(e), oi.width, oi.height)
        if o.shape != f.shape:
            o = cv2.resize(o, (W, H), interpolation=cv2.INTER_AREA)
        shift = (f.reshape(-1, 3).mean(0) - o.reshape(-1, 3).mean(0)).round(2).tolist()
        det = {
            n: round(_hp(f[y0:y1, x0:x1]) / max(_hp(o[y0:y1, x0:x1]), 1e-6), 3)
            for n, (x0, y0, x1, y1) in regions.items()
        }
        rows.append({"edit_frame": e, "source_frame": to_source(e), "kind": kind, "bgr_shift": shift, "detail": det,
                     "blockiness": round(_block(f) - _block(o), 3)})  # fmt: skip
        cx0, cy0 = max(0, W // 2 - 320), H // 6
        cx1, cy1 = min(W, cx0 + 640), min(H, cy0 + 360)
        sheet.append(
            np.hstack([cv2.resize(im[cy0:cy1, cx0:cx1], (640, 360)) for im in (o, f)]).astype(np.uint8)
        )
    ef = [r for r in rows if r["kind"].startswith("effect-free")]
    rd = [r for r in rows if r["kind"] == "reading"]
    worst_ef = max((max(abs(v) for v in r["bgr_shift"]) for r in ef), default=0.0)
    checks.append(Check("effect-free sections unchanged", "FAIL" if worst_ef > 1.5 else "PASS" if ef else "WARN",
                        f"largest mean channel shift {worst_ef:.2f} levels" if ef else "no frame sampled"))  # fmt: skip
    tint = [r["bgr_shift"][0] - r["bgr_shift"][2] for r in rd]  # blue minus red: the old yellow drift
    mt = float(np.mean(tint)) if tint else 0.0
    checks.append(Check("no colour drift on the reading", "PASS" if abs(mt) <= 3 else "WARN" if abs(mt) <= 5 else "FAIL",
                        f"blue-red balance vs original {mt:+.2f} levels (grade only; the old GCP drift was about -8)"))  # fmt: skip
    dets = [v for r in rd for v in r["detail"].values()]
    lo, hi = (min(dets), max(dets)) if dets else (1.0, 1.0)
    checks.append(Check("detail kept (non-face regions)", "PASS" if lo >= 0.9 and hi <= 1.2 else "WARN",
                        f"{lo:.2f}-{hi:.2f} of the original (soft < 0.90, over-sharpened > 1.20)"))  # fmt: skip
    bl = max((r["blockiness"] for r in rows), default=0.0)
    checks.append(
        Check("no blockiness", "PASS" if bl <= 0.05 else "WARN", f"8x8 edge ratio +{bl:.3f} vs original")
    )
    result = verdict(checks)
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"{c.status:5} {c.name:{width}}  {c.detail}")
    print(f"QC {video} / {run}: {result}")
    stem = out_dir / f"qc-{video}-{run}"
    if sheet:
        cv2.imwrite(str(stem) + "_stills.jpg", np.vstack(sheet), [cv2.IMWRITE_JPEG_QUALITY, 92])
    Path(str(stem) + ".json").write_text(json.dumps({"result": result, "checks": [c.__dict__ for c in checks],
                                                     "stills": rows}, indent=2), encoding="utf-8")  # fmt: skip
    print(f"report: {Path(str(stem) + '.json').resolve()} (stills: original left, delivered right)")
    return 1 if result == "FAIL" else 0
