# ruff: noqa: E501, N803, N806
"""Final QC (M2-06): the delivered render against the ORIGINAL recording, frame by frame.

The checks the laptop QC (``dev_run qc``) made, moved here unchanged so qc-job and the laptop run the
same code: format and BT.709 tags, frame count = cut, only confirmed retakes removed (silence removal
off), no upscaling zoom, effect-free sections unchanged, no colour drift on the reading, detail kept,
no blockiness. Frames are compared at the same source frame (keep ranges map edit -> source), decoded by
frame index with exact BT.709 colour, never by ``-ss`` seeking.

#25 integrity (``framecheck``): H.264 High profile, a bitrate floor, and no duplicated or dropped frame
around any cut or render chunk join.

#25 picture metrics (``qcmetrics``) on the same samples, per region, against the original passed through
the plan's own full-frame looks: effect-free PSNR and shift, reading colour per channel, skin L*/hue,
overlay ΔE, detail (hair, hands/cards, eyes), high-frequency energy (face, hair, hands), halo, banding,
SSIM, and flicker at render chunk joins. Reported in ``metrics``; FAIL only with ``enforce_metrics``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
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
    metrics: dict[str, Any] = field(default_factory=dict)  # #25 part 2: per metric min/median/max
    crops: list[dict[str, Any]] = field(default_factory=list)  # #25 part 3: QcCrop fields + "image"
    contact: np.ndarray | None = None  # #25 part 3: contact sheet of the delivered render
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
    retakes: list[tuple[float, float]], validation: dict[str, Any], *,
    face_model: Path | None = None, asset: Callable[[str], Path | None] | None = None,
    enforce_metrics: bool = False, grade: dict[str, Any] | None = None,
    card_drawing: list[tuple[float, float]] = (), crops: bool = True,
    render_audio: dict[str, Any] | None = None, work: Path | None = None,
) -> FinalQc:  # fmt: skip
    """``retakes``: the run's decisions; ``validation``: assets' validation.json ({} if none);
    ``face_model``: MediaPipe face landmarker (regions); ``asset``: plan file name -> local file (overlay
    colours); ``enforce_metrics``: picture metrics past their limits FAIL (else WARN "would FAIL")."""
    import cv2
    from shree_media.probe import probe

    from shree_jobs import qcmetrics as qm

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
    status = validation.get("card_drawing_status")  # recorded by assets-job since Dec 31, 2026
    if status == "unverified":  # a note for the reviewer, not a failure (owner decision Dec 31)
        checks.append(Check("card-drawing timing confirmed", "WARN",
                            "overlays disabled: card-drawing timing unverified (no B-roll, no info cards)"))  # fmt: skip
    elif status == "confirmed":
        checks.append(Check("card-drawing timing confirmed", "PASS",
                            f"confirmed{' by review ' + str(validation['card_drawing_review']) if validation.get('card_drawing_review') else ''}; "
                            f"{len(eff.get('broll', []))} B-roll placed"))  # fmt: skip
    cam = (eff.get("pro") or {}).get("camera") or {}
    zoomed = [
        s for s in cam.get("shots", []) if cam.get("enabled") and max(s["zoom_from"], s["zoom_to"]) > 1.0005
    ]
    up = bool(zoomed) and oi.height <= fi.height
    checks.append(Check("no upscaling zoom", "FAIL" if up else "PASS",
                        f"{len(zoomed)} zoomed shots on a {oi.height}p source" if up else "original framing"))  # fmt: skip

    from shree_jobs.framecheck import edit_to_source

    to_source = edit_to_source(keeps, fps)  # frame-exact, as the renderer snaps the keep ranges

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
    col = qm.Collector(enforce=enforce_metrics)
    find_face = qm.face_points(face_model)
    lut, grade_source = _pro_lut(original, eff, oi.width, oi.height, grade)
    ref, look = qm.looks(eff, lut), qm.shimmer(eff, lut)
    layers = _static_layers(eff, asset, W, H, col.notes)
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
        if kind.startswith("effect-free"):
            col.add("effect_free_psnr_db", qm.psnr(f, o))
            rows[-1]["psnr_db"] = round(qm.psnr(f, o), 3)
            base = _encode_baseline(original, to_source(e), oi.width, oi.height, fps)
            if base is not None:  # what the agreed encodes alone cost on these very frames
                if base.shape != o.shape:
                    base = cv2.resize(base, (W, H), interpolation=cv2.INTER_AREA)
                rows[-1]["encode_baseline_psnr_db"] = round(qm.psnr(base, o), 3)
                col.add("effect_free_encode_baseline_psnr_db", qm.psnr(base, o))
                col.add("effect_free_psnr_vs_baseline_db", qm.psnr(f, o) - qm.psnr(base, o))
            col.add("effect_free_shift", max(abs(v) for v in qm.channel_shift(f, o)))
        else:
            pts = find_face(o)
            sref = look(o, pts) if look is not None and pts is not None else None
            rows[-1]["metrics"] = _reading_metrics(col, f, o, ref(o), pts, layers, to_source(e) / fps, sref)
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
    for g in [g for g in eff.get("graphics", []) if g.get("type") == "info_card"][
        :3
    ]:  # overlay colours: cards
        _card_delta_e(col, g, final, original, to_source, nb, fps, W, H, oi, ref, asset)
    _flicker(col, final, original, keeps, fps, nb, W, H, oi, ref, eff, broll + graphics)
    checks += [
        _psnr_check(col),
        col.check("effect-free sections: mean channel shift", "effect_free_shift", "max", " levels"),
        col.check(
            "reading colour vs graded original (per channel)", "reading_channel_shift", "max", " levels"
        ),
        col.check("skin not paler (L* rise)", "skin_dL", "max", " L*"),
        col.check("skin hue shift", "skin_hue_deg", "max", "°"),
        col.check(
            "overlay colours (ΔE)",
            "overlay_dE",
            "max",
            extra=f" ({'; '.join(dict.fromkeys(col.notes))[:400]})" if col.notes else "",
        ),
        col.check("detail kept: lowest region (hair, hands/cards, eyes)", "detail_min", "min"),
        col.check("detail kept: highest region (over-sharpening)", "detail_max", "max"),
        col.check("high-frequency energy (face, hair, hands)", "hf_ratio", "min"),
        col.check("halo/ringing vs original", "halo_excess", "max"),
        col.check("banding on flat areas vs original", "banding_excess", "max"),
        col.check("SSIM vs graded original (background, hands/cards)", "ssim", "min"),
        col.check("flicker at render chunk joins", "flicker", "max", " levels"),
    ]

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
    checks.append(audio_check(original, final, eff, render_audio or {}, work))
    review: list[dict[str, Any]] = []
    contact = None
    if crops:
        moments = _moments(samples, eff, keeps, fps, nb, list(card_drawing), to_source, free)
        review = _crops(moments, final, original, to_source, W, H, oi, find_face, eff)
        contact = _contact_sheet(final, nb, fps, W, H)
    return FinalQc(
        crops=review,
        contact=contact,
        checks=checks,
        stills=rows,
        joins=bad_joins,
        sheet=np.vstack(sheet) if sheet else None,
        metrics={
            "values": col.summary(),
            "enforced": enforce_metrics,
            "grade": grade_source,
            "notes": list(dict.fromkeys(col.notes)),
            "thresholds": {k: {"limit": v[0], "op": v[1], "agreed": v[2]} for k, v in qm.THRESHOLDS.items()},
        },
    )


def audio_check(original: Path, final: Path, eff: dict[str, Any], render_audio: dict[str, Any],
                work: Path | None) -> Check:  # fmt: skip
    """The render's audio QC again, on the delivered file (M2-13: ``shree_media.mastering.source.check``):
    segments at the target, true peak, distortion with the approved transient rule, lag 0, speech-to-noise,
    protected sections. Plans without ``pro.audio.source`` (the laptop voice chain) are not judged here."""
    import tempfile

    from shree_media.mastering import source
    from shree_media.render import graph, verify

    if not ((eff.get("pro") or {}).get("audio") or {}).get("source"):
        return Check(
            "audio (source-faithful)", "PASS", "not a source-audio plan: the render's own gate applies"
        )
    limiter_dbfs, gains = render_audio.get("limiter_dbfs"), render_audio.get("gains_db")
    if limiter_dbfs is None or not gains:
        return Check("audio (source-faithful)", "FAIL", "the render report does not record its audio gains")
    info = verify.probe(str(original))
    fps = float(eff["fps"])
    nframes = info["nb_frames"] or round(info["dur"] * fps)
    spec = source.Spec.from_plan(eff)
    cuts = source.Cuts(graph.frame_ranges(eff, fps, nframes), fps)
    with tempfile.TemporaryDirectory(prefix="audio-qc-", dir=work) as d:
        ref = source.reference(original, spec, cuts, info["a_start"] - info["v_start"], Path(d))
        if len(gains) != len(spec.segments):
            return Check(
                "audio (source-faithful)", "FAIL", f"render gains {gains} do not match the plan's segments"
            )
        for x, g in zip(spec.segments, gains.values(), strict=True):
            x.gain_db = float(g)
        rep = source.check(final, ref, spec, cuts, limiter_dbfs)
    seg = ", ".join(f"{x['kind']} {x['delivered']['I']} LUFS" for x in rep.segments)
    detail = (f"{seg}; true peak {rep.whole.get('TP')} dBTP; worst residual "
              f"{max((w['residual_db'] for w in rep.windows), default=None)} dB; lags "
              f"{sorted({w['lag_samples'] for w in rep.windows})}")  # fmt: skip
    if rep.problems:
        detail += "; " + "; ".join(rep.problems)
    items = [{"key": "audio_qc", "ours": rep.to_json(), "approved": None}]
    return Check("audio (source-faithful)", "PASS" if rep.passed else "FAIL", detail[:1500], items)


# ---- #25 part 2 helpers ----------------------------------------------------------------------------


def _psnr_check(col: Any) -> Check:
    """Effect-free PSNR against what the agreed encodes alone cost on the same frames (encode baseline);
    the absolute 45 dB only when the baseline could not be measured."""
    v = col.values
    if not v.get("effect_free_psnr_vs_baseline_db"):
        return col.check("effect-free sections: PSNR", "effect_free_psnr_db", "min", " dB")
    return col.check("effect-free sections: PSNR vs the agreed encode", "effect_free_psnr_vs_baseline_db", "min", " dB",
                     extra=f"; delivered {min(v['effect_free_psnr_db']):.2f} dB, the agreed encodes alone "
                           f"{min(v['effect_free_encode_baseline_psnr_db']):.2f} dB on the same frames")  # fmt: skip


def _pro_lut(
    original: Path, eff: dict[str, Any], w: int, h: int, recorded: dict[str, Any] | None = None
) -> tuple[np.ndarray | None, dict[str, Any]]:
    """The pro grade LUT the render applied, and where it came from.

    1. ``recorded``: the grade a pro render chunk recorded in its sidecar (``wb_gains_bgr``, ``gamma``):
       exactly the render's LUT (``pro_pass.luts_from``).
    2. Otherwise measured as the renderer measures it: on the Shimmer intermediate, i.e. the original
       after the plan's full-frame looks. Measuring on the untouched original predicts a warmer grade
       than the render's (the white balance then does not see Shimmer's warm grade): Leo, Dec 2026.
    """
    grd = (eff.get("pro") or {}).get("grade") or {}
    if not grd.get("enabled"):
        return None, {"source": "none (the plan has no pro grade)"}
    from shree_media.render import pro_pass

    if recorded and recorded.get("wb_gains_bgr") is not None:
        gains, gamma = recorded["wb_gains_bgr"], recorded.get("gamma", 1.0)
        return pro_pass.luts_from(grd, gains, gamma), {
            "source": "render sidecar",
            "wb_gains_bgr": gains,
            "gamma": gamma,
        }
    from shree_jobs import qcmetrics as qm

    looks = qm.looks({k: v for k, v in eff.items() if k != "pro"})
    lut, info = pro_pass.build_luts(grd, _measure_graded(original, grd["range"], w, h, looks))
    return lut, {"source": "measured on the original after the full-frame looks", **info}


def _measure_graded(original: Path, rng: list[float], w: int, h: int,
                    looks: Callable[[np.ndarray], np.ndarray]) -> tuple[np.ndarray, np.ndarray | None]:  # fmt: skip
    """``pro_pass.measure`` (same samples, same neutral-pixel rule) on graded frames of the original."""
    from shree_media.probe import probe

    fps = float(probe(original).fps)
    ms = []
    for t in np.linspace(rng[0] + 3, rng[1] - 3, 20):
        f = looks(_frame(original, round(t * fps), w, h)).astype(np.uint8)
        c = f[h // 8 : h * 7 // 8, w // 8 : w * 7 // 8].reshape(-1, 3).astype(np.float32) / 255
        mx, mn = c.max(axis=1), c.min(axis=1)
        neutral = (mx - mn < 0.08) & (mx > 0.2) & (mx < 0.92)
        ms.append((c.mean(axis=0), c[neutral].mean(axis=0) if neutral.mean() > 0.02 else None))
    m = np.median(np.array([x[0] for x in ms]), axis=0)
    nz = [x[1] for x in ms if x[1] is not None]
    return m, (np.median(np.array(nz), axis=0) if len(nz) >= 5 else None)


def _static_layers(
    eff: dict[str, Any],
    asset: Callable[[str], Path | None] | None,
    w: int,
    h: int,
    notes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Full-frame static overlays (branding, logo): BGRA image, opacity, active source ranges."""
    import cv2

    out = []
    for layer in eff.get("static_layers", []):
        path = asset(layer["file"]) if asset else None
        img = cv2.imread(str(path), cv2.IMREAD_UNCHANGED) if path else None
        if img is None or img.ndim != 3 or img.shape[2] != 4:
            if notes is not None:
                why = "not found" if path is None else "no alpha channel" if img is not None else "unreadable"
                notes.append(f"static layer {layer.get('file')}: {why}")
            continue
        if img.shape[:2] != (h, w):
            img = cv2.resize(img, (w, h), interpolation=cv2.INTER_AREA)
        m = re.search(r"(\d+)\s*%\s*opacity", layer.get("content", ""))
        if img[:, :, 3].max() < 250:  # the opacity is baked into the PNG's alpha already
            m = None
        out.append({"img": img.astype(np.float32), "opacity": int(m.group(1)) / 100 if m else 1.0,
                    "ranges": layer.get("ranges", [])})  # fmt: skip
    return out


def _flat_opaque(img: np.ndarray, min_alpha: int = 128) -> np.ndarray:
    """Overlay pixels whose colour can be checked: well inside the overlay (alpha >= ``min_alpha``, eroded)
    and away from text and edges (luma gradient < 6 levels/pixel; soft gradients and plates qualify)."""
    import cv2

    g = cv2.cvtColor(img[:, :, :3].astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32)
    grad = np.hypot(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)) / 4
    core = cv2.erode((img[:, :, 3] >= min_alpha).astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool)
    return core & (cv2.dilate(grad, np.ones((5, 5), np.uint8)) < 6.0)


def _reading_metrics(col: Any, f: np.ndarray, o: np.ndarray, og: np.ndarray, pts: np.ndarray | None,
                     layers: list[dict[str, Any]], t: float, sref: np.ndarray | None = None) -> dict[str, Any]:  # fmt: skip
    """``og``: the original with the plan's full-frame looks; ``sref``: with its full Shimmer look (face
    judged against it), or None when the plan has no Shimmer (the face is then judged against ``og``)."""
    from shree_jobs import qcmetrics as qm

    active = [layer for layer in layers if any(a <= t <= b for a, b in layer["ranges"])]
    over = np.zeros(f.shape[:2], bool)
    for layer in active:
        over |= layer["img"][:, :, 3] > 0
    R = qm.regions(f.shape, pts, over)
    m: dict[str, Any] = {"face": pts is not None}
    m["channel_shift"] = qm.channel_shift(f, og, R.background)
    col.add("reading_channel_shift", max(abs(v) for v in m["channel_shift"]))
    face_ref = sref if sref is not None else og  # what the face should look like
    if R.skin is not None and R.skin.sum() > 500:
        m["skin_dL"], m["skin_hue_deg"] = qm.skin_change(f, face_ref, R.skin)  # added by the pipeline
        col.add("skin_dL", m["skin_dL"])
        col.add("skin_hue_deg", m["skin_hue_deg"])
        # informational: the whole change against the untouched original (Shimmer's own lift included)
        m["skin_dL_vs_original"], m["skin_hue_vs_original"] = qm.skin_change(f, o, R.skin)
        col.add("skin_dL_vs_original", m["skin_dL_vs_original"])
        col.add("skin_hue_vs_original", m["skin_hue_vs_original"])
    for name, mask in (("hair", R.hair), ("hands", R.hands), ("eyes", R.eyes)):
        if mask is not None and mask.sum() > 500:
            r = qm.detail_ratio(f, face_ref if name == "eyes" else og, mask)
            m[f"detail_{name}"] = round(r, 4)
            col.add("detail_min", r)
            col.add("detail_max", r)
            col.add(f"detail_{name}", r)
    for name, mask in (("face", R.face), ("hair", R.hair), ("hands", R.hands)):
        if mask is not None and mask.sum() > 500:
            r = qm.hf_ratio(f, face_ref if name == "face" else og, mask)
            m[f"hf_{name}"] = round(r, 4)
            col.add("hf_ratio", r)
            col.add(f"hf_{name}", r)
    edges = qm.strong_edges(og, R.hair | R.hands | R.background)
    if edges.sum() > 200:
        m["halo_excess"] = qm.halo(f, edges) / max(qm.halo(og, edges), 1e-6) - 1
        col.add("halo_excess", m["halo_excess"])
    flat = qm.flat_areas(og, R.background)
    if flat.sum() > 2000:
        m["banding_excess"] = qm.banding(f, flat) - qm.banding(og, flat)
        col.add("banding_excess", m["banding_excess"])
    m["ssim"] = qm.ssim(f, og, R.background | R.hands)
    col.add("ssim", m["ssim"])
    for layer in active:
        mask = _flat_opaque(layer["img"])
        if mask.sum() <= 200:
            col.notes.append(f"static layer: only {int(mask.sum())} flat opaque pixels")
        if mask.sum() > 200:
            a = layer["img"][:, :, 3:] / 255.0 * layer["opacity"]
            expected = a * layer["img"][:, :, :3] + (1 - a) * og
            col.add("overlay_dE", qm.delta_e(f, expected, mask))
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in m.items()}


def _card_frame(path: Path, n: int) -> np.ndarray | None:
    """Frame ``n`` of a VP9 card with its alpha, BGRA (None if it cannot be decoded)."""
    import json as _json

    from shree_media.ffmpeg import FFmpegError, run_bytes, run_tool

    try:
        st = _json.loads(run_tool(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                   "stream=width,height", "-of", "json", str(path)]))["streams"][0]  # fmt: skip
        w, h = int(st["width"]), int(st["height"])
        raw = run_bytes(["ffmpeg", "-v", "error", "-nostdin", "-c:v", "libvpx-vp9", "-i", str(path), "-vf",
                         f"select=eq(n\\,{n})", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgra", "-"])  # fmt: skip
    except (FFmpegError, KeyError, IndexError, ValueError):
        return None
    if len(raw) != w * h * 4:
        return None
    return np.frombuffer(raw, np.uint8).reshape(h, w, 4).astype(np.float32)


def _card_delta_e(col: Any, g: dict[str, Any], final: Path, original: Path, to_source: Callable[[int], int], nb: int,
                  fps: float, W: int, H: int, oi: Any, ref: Callable[[np.ndarray], np.ndarray],
                  asset: Callable[[str], Path | None] | None) -> None:  # fmt: skip
    import cv2

    path = asset(g["file"]) if asset else None
    if path is None:
        col.notes.append(f"card {g['file']}: not found")
        return
    mid = (g["source_start"] + g["source_end"]) / 2
    e = next((i for i in range(nb) if to_source(i) / fps >= mid), None)
    if e is None:
        return
    card = _card_frame(path, max(0, round((to_source(e) / fps - g["source_start"]) * fps)))
    if card is None:
        col.notes.append(f"card {g['file']}: could not be decoded with its alpha (libvpx-vp9)")
        return
    sx, sy = W / 1920, H / 1080  # overlay x/y are authored on 1920x1080
    x, y = round(g["x"] * sx), round(g["y"] * sy)
    w, h = round(g["width"] * sx), round(g["height"] * sy)
    if card.shape[:2] != (h, w):
        card = cv2.resize(card, (w, h), interpolation=cv2.INTER_AREA)
    if x < 0 or y < 0 or x + w > W or y + h > H:
        return
    f = _frame(final, e, W, H)[y : y + h, x : x + w]
    o = _frame(original, to_source(e), oi.width, oi.height)
    if o.shape[:2] != (H, W):
        o = cv2.resize(o, (W, H), interpolation=cv2.INTER_AREA)
    og = ref(o)[y : y + h, x : x + w]
    mask = _flat_opaque(card)
    if mask.sum() <= 200:
        col.notes.append(f"card {g['file']}: only {int(mask.sum())} flat opaque pixels")
    if mask.sum() > 200:
        from shree_jobs import qcmetrics as qm

        alpha = card[:, :, 3:] / 255.0
        col.add("overlay_dE", qm.delta_e(f, alpha * card[:, :, :3] + (1 - alpha) * og, mask))


def _flicker(col: Any, final: Path, original: Path, keeps: list[tuple[float, float]], fps: float, nb: int, W: int,
             H: int, oi: Any, ref: Callable[[np.ndarray], np.ndarray], eff: dict[str, Any],
             skip: list[tuple[float, float]], limit: int = 12) -> None:  # fmt: skip
    """Mean colour step across each render chunk join, render vs the graded original (chunks graded
    alike: the steps agree)."""
    import cv2
    from shree_media.beauty.runner import CHUNK_S

    from shree_jobs.framecheck import edit_to_source, joins, read_frames

    to_source = edit_to_source(keeps, fps)
    beauty = [tuple(r) for r in (eff.get("beauty") or {}).get("ranges", [])]
    done = 0
    for e, kind in joins(keeps, fps, nb, max(1, round(CHUNK_S * fps))):
        if kind != "chunk join" or e < 1 or done >= limit:
            continue
        t = to_source(e) / fps
        if not any(a + 1 <= t <= b - 1 for a, b in beauty) or any(a - 0.6 <= t <= b + 0.6 for a, b in skip):
            continue
        fr = read_frames(final, e - 1, e + 1, W, H)
        s = to_source(e - 1)
        orr = read_frames(original, s, s + 2, oi.width, oi.height)
        if len(fr) != 2 or len(orr) != 2:
            continue
        if orr[0].shape[:2] != (H, W):
            orr = [cv2.resize(x, (W, H), interpolation=cv2.INTER_AREA) for x in orr]
        df = fr[1].reshape(-1, 3).astype(np.float32).mean(0) - fr[0].reshape(-1, 3).astype(np.float32).mean(0)
        g0, g1 = ref(orr[0]), ref(orr[1])
        do = g1.reshape(-1, 3).mean(0) - g0.reshape(-1, 3).mean(0)
        col.add("flicker", float(np.abs(df - do).max()))
        done += 1


def _encode_baseline(original: Path, s: int, w: int, h: int, fps: float, span: int = 30) -> np.ndarray | None:
    """Source frame ``s`` after the agreed encodes alone (HQ_1080: yuv444p CRF 8 slow intermediate, then
    the final x264 slow CRF 16 yuv420p, BT.709), from a window of ``2 x span`` frames around it. Its PSNR
    against the original is what compression costs on these very frames: a render at that level is
    compression, below it is a defect."""
    import subprocess
    import tempfile

    from shree_media.ffmpeg import FFmpegError, run_tool
    from shree_media.render.profile import BT709_TAGS, encode_args

    from shree_jobs.framecheck import read_frames

    a = max(0, s - span)
    frames = read_frames(original, a, s + span, w, h)
    if len(frames) <= s - a:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="qc-baseline-") as tmp:
            inter, final = Path(tmp) / "inter.mp4", Path(tmp) / "final.mp4"
            enc = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}",
                   "-r", f"{fps}", "-i", "-", *encode_args(True), "-c:v", "libx264", "-preset", "slow", "-crf", "8",
                   "-pix_fmt", "yuv444p", str(inter)]  # fmt: skip
            subprocess.run(enc, input=b"".join(np.ascontiguousarray(f).tobytes() for f in frames), check=True,  # noqa: S603
                           capture_output=True)  # fmt: skip
            run_tool(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(inter), "-c:v", "libx264", "-preset", "slow",
                      "-crf", "16", "-pix_fmt", "yuv420p", *BT709_TAGS, str(final)])  # fmt: skip
            out = read_frames(final, s - a, s - a + 1, w, h)
    except (FFmpegError, OSError, subprocess.CalledProcessError):
        return None
    return out[0].astype(np.float32) if out else None


# ---- #25 part 3: what the reviewer looks at -----------------------------------------------------------


def _source_to_edit(keeps: list[tuple[float, float]], fps: float, s: int) -> int | None:
    from shree_jobs.framecheck import edit_ranges

    for e0, s0, s1 in edit_ranges(keeps, fps):
        if s0 <= s < s1:
            return e0 + (s - s0)
    return None


def _moments(samples: list[tuple[int, str]], eff: dict[str, Any], keeps: list[tuple[float, float]], fps: float,
             nb: int, card_drawing: list[tuple[float, float]], to_source: Callable[[int], int],
             free: list[tuple[float, float, str]]) -> list[tuple[int, str]]:  # fmt: skip
    """Edit frames of the key moments: the wide reading, card drawing, B-roll, an info card, the end card."""
    out: list[tuple[int, str]] = []
    reading = [e for e, k in samples if k == "reading"]
    if reading:
        out.append((reading[0], "reading-wide"))

    def at(t: float, label: str) -> None:
        e = _source_to_edit(keeps, fps, round(t * fps))
        if e is not None and 0 <= e < nb:
            out.append((e, label))

    if card_drawing:
        a, b = card_drawing[0]
        at((a + b) / 2, "card-drawing")
    if eff.get("broll"):
        br = eff["broll"][0]
        at((br["source_start"] + br["source_end"]) / 2, "broll")
    cards = [g for g in eff.get("graphics", []) if g.get("type") == "info_card"]
    if cards:
        at((cards[0]["source_start"] + cards[0]["source_end"]) / 2, "info-card")
    end = [e for e, k in samples if k.startswith("effect-free") and "thank" in k.lower()]
    if end:
        out.append((end[0], "end-card"))
    return out


def _box(cx: float, cy: float, w: int, h: int, W: int, H: int) -> tuple[int, int, int, int]:
    w, h = min(w, W), min(h, H)
    x = int(min(max(0, cx - w / 2), W - w))
    y = int(min(max(0, cy - h / 2), H - h))
    return x, y, w, h


def _label(img: np.ndarray, text: str) -> np.ndarray:
    import cv2

    bar = np.full((30, img.shape[1], 3), 24, np.uint8)
    cv2.putText(bar, text, (8, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (235, 235, 235), 1, cv2.LINE_AA)
    return np.vstack([bar, img])


def _crops(moments: list[tuple[int, str]], final: Path, original: Path, to_source: Callable[[int], int], W: int,
           H: int, oi: Any, find_face: Callable[[np.ndarray], np.ndarray | None],
           eff: dict[str, Any]) -> list[dict[str, Any]]:  # fmt: skip
    """1:1 crops (no scaling), original | delivered, per key moment: face, hair, hands/cards, or the card /
    the frame centre where that is the point."""
    import cv2

    out = []
    for e, moment in moments:
        f = _frame(final, e, W, H)
        o = _frame(original, to_source(e), oi.width, oi.height)
        if o.shape != f.shape:
            o = cv2.resize(o, (W, H), interpolation=cv2.INTER_AREA)
        boxes: dict[str, tuple[int, int, int, int]] = {}
        if moment in ("reading-wide", "card-drawing"):
            pts = find_face(o)
            if pts is not None:
                x0, y0 = pts.min(0)
                x1, y1 = pts.max(0)
                fw, fh = x1 - x0, y1 - y0
                boxes["face"] = _box(
                    (x0 + x1) / 2, (y0 + y1) / 2, max(384, int(fw * 1.3)), max(384, int(fh * 1.3)), W, H
                )
                boxes["hair"] = _box((x0 + x1) / 2, y0 - 0.25 * fh, max(384, int(fw * 1.6)), 320, W, H)
                boxes["hands"] = _box(W / 2, min(H - 180, y1 + 0.9 * fh), 640, 360, W, H)
            else:
                boxes["hands"] = _box(W / 2, H * 0.75, 640, 360, W, H)
        elif moment == "info-card":
            g = next(g for g in eff["graphics"] if g.get("type") == "info_card")
            sx, sy = W / 1920, H / 1080
            boxes["card"] = (max(0, round(g["x"] * sx)), max(0, round(g["y"] * sy)),
                             min(W, round(g["width"] * sx)), min(H, round(g["height"] * sy)))  # fmt: skip
        else:
            boxes["frame"] = _box(W / 2, H / 2, 640, 360, W, H)
        for region, (x, y, w, h) in boxes.items():
            pair = np.hstack(
                [o[y : y + h, x : x + w], np.full((h, 6, 3), 255, np.float32), f[y : y + h, x : x + w]]
            )
            img = _label(np.clip(pair, 0, 255).astype(np.uint8),
                         f"ORIGINAL | DELIVERED   {moment} {region}   edit {e} / source {to_source(e)}   1:1")  # fmt: skip
            out.append({"file": f"crops/{e:06d}_{moment}_{region}.jpg", "moment": moment, "region": region,
                        "edit_frame": e, "source_frame": to_source(e), "box": (x, y, w, h), "image": img})  # fmt: skip
    return out


def _contact_sheet(
    final: Path, nb: int, fps: float, W: int, H: int, cols: int = 4, rows: int = 5
) -> np.ndarray | None:
    """The delivered render at ``cols x rows`` evenly spaced frames, with edit timecodes."""
    import cv2

    n = cols * rows
    if nb < n:
        return None
    tw, th = 384, round(384 * H / W)
    tiles = []
    for k in range(n):
        e = round((k + 0.5) * nb / n)
        t = e / fps
        thumb = cv2.resize(
            np.clip(_frame(final, e, W, H), 0, 255).astype(np.uint8), (tw, th), interpolation=cv2.INTER_AREA
        )
        tiles.append(_label(thumb, f"{int(t // 60):02d}:{t % 60:05.2f}  (frame {e})"))
    return np.vstack([np.hstack(tiles[r * cols : (r + 1) * cols]) for r in range(rows)])
