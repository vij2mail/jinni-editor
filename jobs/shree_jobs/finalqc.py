# ruff: noqa: E501
"""Final QC (M2-06): the delivered render against the ORIGINAL recording, frame by frame.

The checks the laptop QC (``dev_run qc``) made, moved here unchanged so qc-job and the laptop run the
same code: format and BT.709 tags, frame count = cut, only confirmed retakes removed (silence removal
off), no upscaling zoom, effect-free sections unchanged, no colour drift on the reading, detail kept,
no blockiness. Frames are compared at the same source frame (keep ranges map edit -> source), decoded by
frame index with exact BT.709 colour, never by ``-ss`` seeking.

#25 integrity (``framecheck``): H.264 High profile, a bitrate floor, and no duplicated or dropped frame
around any cut or render chunk join.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from shree_jobs.compare import Check


@dataclass
class FinalQc:
    checks: list[Check]
    stills: list[dict[str, Any]] = field(default_factory=list)
    joins: list[dict[str, Any]] = field(default_factory=list)  # joins with a duplicated or dropped frame
    sheet: np.ndarray | None = None  # original left, delivered right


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


def check_final(
    original: Path, final: Path, eff: dict[str, Any], plan: dict[str, Any],
    retakes: list[tuple[float, float]], validation: dict[str, Any],
) -> FinalQc:  # fmt: skip
    """``retakes``: the run's decisions; ``validation``: assets' validation.json ({} if none)."""
    import cv2
    from shree_media.probe import probe

    fps = float(eff["fps"])
    keeps = [(k["start"], k["end"]) for k in plan["keepRanges"]]
    checks: list[Check] = []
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
    W, H = fi.width, fi.height  # noqa: N806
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
    from shree_media.beauty.runner import CHUNK_S

    from shree_jobs.framecheck import continuity, encode_checks, encode_info

    checks += encode_checks(encode_info(final), W, H, fps)
    zoomed_spans = [(s["start"], s["end"]) for s in zoomed]
    join_check, bad_joins = continuity(
        final, original, keeps, fps, edit_frames=nb, source_frames=src_frames, size=(W, H),
        source_size=(oi.width, oi.height), chunk_frames=max(1, round(CHUNK_S * fps)),
        skip=broll + graphics + zoomed_spans,
    )  # fmt: skip
    checks.append(join_check)
    return FinalQc(checks, rows, joins=bad_joins, sheet=np.vstack(sheet) if sheet else None)
