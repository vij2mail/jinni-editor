# ruff: noqa: E402, E501, N803, N806
"""DEV render-quality investigation, run on the laptop (original, approved edit and GCP render are local;
the Shimmer and pro chunks of a run are downloaded from the DEV work bucket). No cloud jobs, no cost.

    stages  VIDEO RUN   identical source frames through every stage: original -> Shimmer -> pro -> GCP final,
                        plus the approved laptop edit. No-zoom (camera A), zoomed (B, C) and card-drawing
                        moments; full frames, 100% crops (face, hair, hands/cards), detail metrics per stage.
    samples VIDEO RUN   a 30 s window rendered with the pipeline's own code: the current settings and improved
                        ones (and without virtual cameras), plus the same window from the GCP render and the
                        approved edit; side-by-side videos and stills. A fresh recording (no approved edit, no
                        GCP render yet) works too: ``--variants hq1080`` renders only the recommended profile.
    compare VIDEO RUN   stills, metrics and side-by-sides from the samples already rendered (renders nothing).

Detail metric ("detail kept"): standard deviation of the luma high-pass (luma minus a 1.5 px Gaussian blur) of
a region, relative to the same region of the ORIGINAL frame. For zoomed frames the region is first mapped back to
source geometry (INTER_AREA), so 100% means as much fine detail per source pixel as the recording. Robust to the
grade (tone changes) but not to smoothing, blur, ringing or block artefacts. Laplacian variance is reported too.
Shimmer smooths skin on purpose, so its face number drops by design; hair, hands and cards must not.

Output: quality-<video>-<run>/ next to where it runs (git-ignored).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_run as dev
from shree_contracts import JobName, Phase, PhaseManifest
from shree_jobs.runtime import GcsStorage
from shree_jobs.runtime.runner import manifest_uri
from shree_jobs.runtime.storage import Storage, join
from shree_media.beauty.runner import Chunk, Job, _frames, run_chunk
from shree_media.render import (
    beauty_frames,
    pro_pass,
)
from shree_media.render.pro_pass import ProPass, build_luts, ease, measure
from shree_media.render.profile import FINAL_ENCODE_TAGS, HQ_1080
from shree_media.timebase import FrameRange

STAGES = ("original", "shimmer", "pro", "gcp_final", "approved")
FINAL_ENC = [
    "-c:v",
    "libx264",
    "-preset",
    "slow",
    "-crf",
    "16",
    "-pix_fmt",
    "yuv420p",
]  # render.py, unchanged
VARIANTS: dict[str, dict[str, Any]] = {
    # what the full GCP render did (shree_jobs.render): 4:2:0 CRF 12 intermediates, bicubic zoom, sharpen before zoom
    "current": {"pix_fmt": "yuv420p", "crf": 12, "interpolation": "cubic", "sharpen_after_zoom": False, "camera": True},
    # near-lossless 4:4:4 intermediates (no chroma loss, no visible generation loss), Lanczos zoom, sharpen last
    "hq": {"pix_fmt": "yuv444p", "crf": 6, "interpolation": "lanczos", "sharpen_after_zoom": True, "camera": True},
    # the same without virtual cameras: what the zoom itself costs
    "hq_nozoom": {"pix_fmt": "yuv444p", "crf": 6, "interpolation": "lanczos", "sharpen_after_zoom": True,
                  "camera": False},
    # the recommended render profile (shree_media.render.profile.HQ_1080): what render-job now does
    "hq1080": {"pix_fmt": HQ_1080.intermediate_pix_fmt, "crf": HQ_1080.intermediate_crf,
               "interpolation": HQ_1080.interpolation, "sharpen_after_zoom": HQ_1080.sharpen_after_zoom,
               "camera": False, "exact_color": True, "sharpen_amount": HQ_1080.sharpen_amount},
}  # fmt: skip
DEFAULT_VARIANTS = ("current", "hq", "hq_nozoom", "hq1080")


# ---- inputs ---------------------------------------------------------------------------------------


class Run:
    def __init__(self, storage: Storage, video: str, run: str, cache: Path) -> None:
        self.storage, self.video, self.run, self.cache = storage, video, run, cache
        self.args = dev.job_args(JobName.RENDER, video, run)
        assets = self._manifest(Phase.ASSETS)
        top = {o.uri.rsplit("/", 1)[-1]: o.uri for o in assets.outputs if "/assets/" not in o.uri}
        self.effects = json.loads(storage.read_bytes(top["effects-plan.json"]))
        self.plan = json.loads(storage.read_bytes(top["plan.json"]))
        self.fps = float(self.effects["fps"])
        self.W, self.H = int(self.effects["width"]), int(self.effects["height"])
        fixture = dev.FIXTURES / video / "plan_v3.json"  # golden videos only; a fresh recording has none
        approved = json.loads(fixture.read_text(encoding="utf-8")) if fixture.exists() else None
        self.approved_keeps = [(k["start"], k["end"]) for k in approved["keepRanges"]] if approved else None
        self.keeps = [(k["start"], k["end"]) for k in self.plan["keepRanges"]]

    def _manifest(
        self, phase: Phase, stage: str | None = None, task: int = 0, count: int = 1
    ) -> PhaseManifest:
        a = self.args.model_copy(update={"task_count": count})
        return PhaseManifest.model_validate_json(self.storage.read_bytes(manifest_uri(a, task, phase, stage)))

    def chunk_file(self, stage: str, n: int) -> tuple[Path, int]:
        """The local copy of the ``stage`` chunk holding source frame n, and n's index inside it."""
        prefix = join(self.args.work_prefix, Phase.RENDER.value, stage) + "/"
        for uri in self.storage.list(prefix):
            name = uri.rsplit("/", 1)[-1]
            if not name.endswith(".mp4") or not name.startswith(("beauty_", "pro_")):
                continue
            a, b = int(name.split("_")[2]), int(name.split("_")[3].split(".")[0])
            if a <= n < b:
                local = self.cache / stage / name
                if not local.exists():
                    local.parent.mkdir(parents=True, exist_ok=True)
                    print(f"  downloading {stage} chunk {name}", flush=True)
                    self.storage.download_file(uri, local)
                return local, n - a
        raise SystemExit(f"no {stage} chunk holds frame {n} under {prefix}")

    def grade_info(self, original: Path | None = None) -> dict[str, Any]:
        """The grade the GCP render measured; with no render yet, measured on the original's reading."""
        prefix = join(self.args.work_prefix, Phase.RENDER.value, "pro") + "/"
        side = next((u for u in self.storage.list(prefix) if u.endswith(".json") and "/pro_" in u), None)
        if side is not None:
            return dict(json.loads(self.storage.read_bytes(side))["grade"])
        if original is None:
            raise SystemExit("no GCP render to take the grade from; pass the original")
        grd = self.effects["pro"]["grade"]
        return build_luts(grd, measure(original, *grd["range"], self.W, self.H))[1]


def edited_index(keeps: list[tuple[float, float]], n: int, fps: float) -> int | None:
    """Index in the edited video of source frame n (None when cut)."""
    m = 0
    for s, e in keeps:
        a, b = round(s * fps), round(e * fps)
        if a <= n < b:
            return m + n - a
        m += b - a
    return None


def zoom_at(effects: dict[str, Any], n: int, fps: float) -> float:
    t = n / fps
    cam = (effects.get("pro") or {}).get("camera", {})
    for s in cam.get("shots", []) if cam.get("enabled") else []:
        if s["start"] <= t < s["end"]:
            u = (t - s["start"]) / max(1e-6, s["end"] - s["start"])
            return float(s["zoom_from"] + (s["zoom_to"] - s["zoom_from"]) * ease(u, s["ease"]))
    return 1.0


def frame(path: Path, n: int, W: int, H: int) -> np.ndarray:
    # decoded as players show HD video (BT.709, TV range), so colour comparisons are fair
    return next(_frames(path, FrameRange(n, n + 1), W, H, exact_color=True)).copy()


# ---- regions and metrics ------------------------------------------------------------------------


def regions(effects: dict[str, Any], W: int, H: int) -> dict[str, tuple[int, int, int, int]]:
    """Boxes (x0, y0, x1, y1) in source pixels around the eye anchor of the virtual cameras."""
    a = (effects.get("pro") or {}).get("camera", {}).get("anchor", {})
    ax, ay = float(a.get("x", W / 2)), float(a.get("y", H / 3))
    top, chin = float(a.get("forehead_y", ay - 100)), float(a.get("chin_y", ay + 180))
    fh = chin - top  # forehead -> chin

    def box(cx: float, cy: float, w: int, h: int) -> tuple[int, int, int, int]:
        x0 = int(min(max(0, cx - w / 2), W - w))
        y0 = int(min(max(0, cy - h / 2), H - h))
        return x0, y0, x0 + w, y0 + h

    return {
        "face": box(ax, (top + chin) / 2, int(fh * 1.5), int(fh * 1.4)),
        "hair": box(ax, top - fh * 0.45, int(fh * 2.2), int(fh * 0.7)),
        "hands_cards": box(W / 2, H - 200, 1100, 400),
    }


def map_box(
    b: tuple[int, int, int, int], z: float, ax: float, ay: float, W: int, H: int
) -> tuple[int, int, int, int]:
    """The same content in a frame zoomed by z about (ax, ay)."""
    x0, y0, x1, y1 = (ax + z * (b[0] - ax), ay + z * (b[1] - ay), ax + z * (b[2] - ax), ay + z * (b[3] - ay))
    return max(0, int(x0)), max(0, int(y0)), min(W, int(x1)), min(H, int(y1))


def luma(img: np.ndarray) -> np.ndarray:
    import cv2

    return cv2.cvtColor(img, cv2.COLOR_BGR2YCrCb)[:, :, 0].astype(np.float32)


def detail(img: np.ndarray) -> tuple[float, float]:
    import cv2

    y = luma(img)
    hp = y - cv2.GaussianBlur(y, (0, 0), 1.5)
    return float(hp.std()), float(cv2.Laplacian(y, cv2.CV_32F).var())


def crop(img: np.ndarray, b: tuple[int, int, int, int]) -> np.ndarray:
    return img[b[1] : b[3], b[0] : b[2]]


def to_source_scale(c: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    import cv2

    return c if c.shape[1::-1] == size else cv2.resize(c, size, interpolation=cv2.INTER_AREA)


def labelled_row(crops: list[tuple[str, np.ndarray]]) -> np.ndarray:
    import cv2

    h = max(c.shape[0] for _, c in crops) + 40
    tiles = []
    for name, c in crops:
        t = np.full((h, c.shape[1] + 8, 3), 24, np.uint8)
        t[40 : 40 + c.shape[0], 4 : 4 + c.shape[1]] = c
        cv2.putText(t, name, (8, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
        tiles.append(t)
    return np.hstack(tiles)


# ---- stages ---------------------------------------------------------------------------------------


def pick_moments(r: Run) -> list[tuple[str, int]]:
    """A mid-shot frame for cameras A, B and C and one card-drawing frame, kept in both edits, clear of
    B-roll, cards and keyword text."""
    eff, fps = r.effects, r.fps
    busy = [(b["source_start"], b["source_end"]) for b in eff.get("broll", [])]
    busy += [(g["source_start"], g["source_end"]) for g in eff.get("graphics", [])]
    busy += [
        (k["source_start"], k["source_end"])
        for k in (eff.get("pro") or {}).get("keyword_text", {}).get("items", [])
    ]
    lo, hi = eff["beauty"]["ranges"][0][0], eff["beauty"]["ranges"][-1][1]

    def usable(t: float) -> bool:
        n = round(t * fps)
        return (lo + 1 < t < hi - 1 and not any(a - 0.5 <= t <= b + 0.5 for a, b in busy)
                and edited_index(r.keeps, n, fps) is not None and edited_index(r.approved_keeps, n, fps) is not None)  # fmt: skip

    out: list[tuple[str, int]] = []
    shots = (eff.get("pro") or {}).get("camera", {}).get("shots", [])
    for cam in ("A", "B", "C"):
        cands = sorted((s for s in shots if s["camera"] == cam), key=lambda s: -(s["end"] - s["start"]))
        for s in cands:
            t = (s["start"] + s["end"]) / 2
            for dt in (0, -1.5, 1.5, -3, 3):
                if s["start"] + 0.5 < t + dt < s["end"] - 0.5 and usable(t + dt):
                    out.append((f"camera_{cam}", round((t + dt) * fps)))
                    break
            if out and out[-1][0] == f"camera_{cam}":
                break
    for p in eff.get("protected_sections", []):
        if "draw" in p["label"].lower() or "shuffl" in p["label"].lower():
            t = (p["start"] + p["end"]) / 2
            if edited_index(r.keeps, round(t * fps), fps) is not None:
                out.append(("card_drawing", round(t * fps)))
                break
    return out


def stages(r: Run, original: Path, approved: Path, gcp: Path, out: Path) -> dict[str, Any]:
    import cv2

    W, H, fps = r.W, r.H, r.fps
    anchor = (r.effects.get("pro") or {}).get("camera", {}).get("anchor", {})
    ax, ay = float(anchor.get("x", W / 2)), float(anchor.get("y", H / 3))
    boxes = regions(r.effects, W, H)
    report: dict[str, Any] = {"video": r.video, "run": r.run, "regions": boxes, "moments": []}
    for label, n in pick_moments(r):
        z = zoom_at(r.effects, n, fps)
        print(f"{label}: source frame {n} ({n / fps:.3f} s), zoom {z:.3f}", flush=True)
        imgs: dict[str, np.ndarray] = {"original": frame(original, n, W, H)}
        p, k = r.chunk_file("shimmer", n)
        imgs["shimmer"] = frame(p, k, W, H)
        p, k = r.chunk_file("pro", n)
        imgs["pro"] = frame(p, k, W, H)
        imgs["gcp_final"] = frame(gcp, edited_index(r.keeps, n, fps) or 0, W, H)
        imgs["approved"] = frame(approved, edited_index(r.approved_keeps, n, fps) or 0, W, H)
        zoomed = {"pro": z, "gcp_final": z}  # approved (v3) and Shimmer are unzoomed
        m: dict[str, Any] = {
            "label": label,
            "frame": n,
            "time": round(n / fps, 3),
            "zoom": round(z, 3),
            "regions": {},
        }
        for st, img in imgs.items():
            cv2.imwrite(str(out / f"{label}_{st}_full.png"), img)
        for reg, b in boxes.items():
            size = (b[2] - b[0], b[3] - b[1])
            ref_hp, _ = detail(crop(imgs["original"], b))
            row, vals = [], {}
            for st in STAGES:
                bb = map_box(b, zoomed.get(st, 1.0), ax, ay, W, H)
                c = crop(imgs[st], bb)
                hp, lap = detail(to_source_scale(c, size))
                vals[st] = {"detail_kept": round(hp / ref_hp, 3) if ref_hp else None, "laplacian_var": round(lap, 1),
                            "crop_px": [bb[2] - bb[0], bb[3] - bb[1]]}  # fmt: skip
                row.append((f"{st} {vals[st]['detail_kept']:.0%}", c))
            cv2.imwrite(str(out / f"{label}_{reg}_compare.png"), labelled_row(row))
            m["regions"][reg] = vals
        report["moments"].append(m)
    return report


# ---- samples --------------------------------------------------------------------------------------


def pick_window(r: Run, seconds: float) -> float:
    """A window inside one keep range of both edits, in the reading, with at least 8 s each of the wide camera
    and zoomed cameras (camera C preferred: the strongest zoom)."""
    shots = (r.effects.get("pro") or {}).get("camera", {}).get("shots", [])
    lo, hi = r.effects["beauty"]["ranges"][0][0] + 1, r.effects["beauty"]["ranges"][-1][1] - 1
    if r.approved_keeps is None:  # a fresh recording: the longest stretch of one keep range in the reading
        spans = [(max(a, lo), min(b, hi)) for a, b in r.keeps if min(b, hi) - max(a, lo) >= seconds]
        if not spans:
            raise SystemExit(f"no keep range of {seconds} s in the reading; pass --start")
        a, b = max(spans, key=lambda x: x[1] - x[0])
        return round(a + (b - a - seconds) / 2, 3)
    best: tuple[float, float] | None = None
    for s0, e0 in r.keeps:
        for s1, e1 in r.approved_keeps:
            a, b = max(s0, s1, lo), min(e0, e1, hi)
            t = a
            while t + seconds <= b:
                secs = {c: sum(max(0.0, min(s["end"], t + seconds) - max(s["start"], t)) for s in shots
                               if s["camera"] == c) for c in "ABC"}  # fmt: skip
                if secs["A"] >= 8 and secs["B"] + secs["C"] >= 8:
                    score = min(secs["A"], secs["B"] + secs["C"]) + 2 * min(secs["C"], 8)
                    if best is None or score > best[0]:
                        best = (score, round(t, 3))
                t += 2
    if best is None:
        raise SystemExit(
            "no window inside one keep range with 8 s each of wide and zoomed shots; pass --start"
        )
    return best[1]


def still_frames(r: Run, n0: int, n1: int) -> list[int]:
    """Indexes (in the window) at the middle of each camera shot in the window: wide and zoomed both covered."""
    shots = (r.effects.get("pro") or {}).get("camera", {}).get("shots", [])
    t0, t1 = n0 / r.fps, n1 / r.fps
    out = []
    for s in shots:
        a, b = max(s["start"], t0), min(s["end"], t1)
        if b - a >= 1.0:
            out.append(round(((a + b) / 2 - t0) * r.fps))
    out = sorted(set(out))[:5]
    if len(out) < 3:  # no camera shots (original framing): evenly spaced stills
        out = sorted({*out, *(round((n1 - n0) * k / 5) for k in (1, 2, 3, 4))})
    return out


def ffmpeg(*a: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *a], check=True)  # noqa: S603, S607


def samples(r: Run, original: Path, approved: Path | None, gcp: Path | None, out: Path, start: float | None,
            seconds: float, face_model: Path, preset_dir: Path, reuse: bool = True,
            variants: tuple[str, ...] = DEFAULT_VARIANTS) -> dict[str, Any]:  # fmt: skip
    import time

    from shree_media.beauty import load_preset

    W, H, fps = r.W, r.H, r.fps
    t0 = start if start is not None else pick_window(r, seconds)
    n0 = round(t0 * fps)
    n1 = n0 + round(seconds * fps)
    print(f"window: source {t0:.3f}-{n1 / fps:.3f} s (frames {n0}-{n1})", flush=True)
    cfg = {**load_preset(r.effects["beauty"].get("preset", "Shimmer"), preset_dir), "name": "Shimmer"}
    grd = (r.effects.get("pro") or {}).get("grade", {})
    gi = r.grade_info(original) if grd.get("enabled") else {}
    lut = pro_pass.luts_from(grd, gi["wb_gains_bgr"], gi["gamma"]) if gi else None
    total = n1  # frames of the window file start at n0
    results: dict[str, Any] = {"window": [t0, n1 / fps], "frames": [n0, n1], "variants": {}}
    shimmer_done: dict[tuple[str, int], Path] = {}
    for name in variants:
        v = VARIANTS[name]
        vt = time.time()
        d = out / name
        d.mkdir(parents=True, exist_ok=True)
        final = out / f"{name}.mp4"
        if reuse and final.exists() and final.stat().st_size > 0:
            results["variants"][name] = {**v, "reused": True, "bytes": final.stat().st_size}
            print(f"  {name}: reused {final.name}", flush=True)
            continue
        exact = bool(v.get("exact_color"))
        key = (v["pix_fmt"], v["crf"], exact)
        if key not in shimmer_done:
            job = Job(src=original, work_dir=d, cfg=cfg, model_path=face_model, width=W, height=H, fps=fps,
                      total_frames=total, only=beauty_frames(r.effects["beauty"]["ranges"], fps), crf=v["crf"],
                      x264_preset="slow", pix_fmt=v["pix_fmt"], exact_color=exact)  # fmt: skip
            shimmer_done[key] = run_chunk(job, Chunk(0, FrameRange(n0, n1)))
        shim = shimmer_done[key]
        plan = json.loads(json.dumps(r.effects))
        if not v["camera"]:
            plan["pro"]["camera"]["enabled"] = False
        pp = ProPass(
            plan,
            W,
            H,
            fps,
            lut,
            gi,
            interpolation=v["interpolation"],
            sharpen_after_zoom=v["sharpen_after_zoom"],
            sharpen_amount=v.get("sharpen_amount"),
        )
        pro_out = d / "pro.mp4"
        pro_out.unlink(missing_ok=True)
        pro_out.with_suffix(".json").unlink(missing_ok=True)
        pro_pass.run(
            shim,
            pro_out,
            pp,
            crf=v["crf"],
            x264_preset="slow",
            pix_fmt=v["pix_fmt"],
            frame_offset=n0,
            exact_color=exact,
        )
        tags = FINAL_ENCODE_TAGS if exact else []
        ffmpeg(
            "-i", str(pro_out), "-vf", "format=yuv420p", *FINAL_ENC, *tags, "-r", str(fps), "-an", str(final)
        )
        results["variants"][name] = {
            **v,
            "seconds": round(time.time() - vt, 1),
            "bytes": final.stat().st_size,
        }
        print(f"  {name}: {results['variants'][name]['seconds']} s", flush=True)
    # the same window from the real renders, frame-exact, near-lossless for viewing
    for name, src, keeps in (("gcp_production", gcp, r.keeps), ("approved", approved, r.approved_keeps),
                             ("original", original, None)):  # fmt: skip
        if src is None or (keeps is None and name != "original"):
            continue  # a fresh recording: no approved edit / GCP render yet
        if reuse and (out / f"{name}.mp4").exists() and (out / f"{name}.mp4").stat().st_size > 0:
            print(f"  {name}: reused {name}.mp4", flush=True)
            continue
        m0 = n0 if keeps is None else edited_index(keeps, n0, fps)
        assert m0 is not None
        # accurate input seek to half a frame before m0: the first decoded frame is exactly m0 (CFR)
        ffmpeg("-ss", f"{(m0 - 0.5) / fps:.6f}", "-i", str(src), "-frames:v", str(n1 - n0), "-c:v", "libx264",
               "-preset", "slow", "-crf", "8", "-pix_fmt", "yuv420p", "-an", str(out / f"{name}.mp4"))  # fmt: skip
    (out / "report.json").write_text(
        json.dumps(results, indent=2), encoding="utf-8"
    )  # saved before comparisons
    results.update(compare(r, out, n0, n1))
    return results


PAIRS = [("approved", "gcp_production"), ("approved", "hq"), ("gcp_production", "hq"), ("hq", "hq_nozoom"),
         ("current", "gcp_production"), ("original", "hq1080"), ("gcp_production", "hq1080"),
         ("approved", "hq1080")]  # fmt: skip


def label_png(path: Path, left: str, right: str, width: int = 1920, height: int = 72) -> Path:
    """The two labels as a transparent PNG drawn with OpenCV's built-in font: no fontconfig, no font files
    (FFmpeg's drawtext needs fontconfig, which a Windows FFmpeg build often can't load)."""
    import cv2

    img = np.zeros((height, width, 4), np.uint8)
    for x, text in ((0, left), (width // 2, right)):
        (tw, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 1.1, 2)
        img[8 : height - 8, x + 12 : x + 36 + tw] = (0, 0, 0, 160)
        cv2.putText(img, text, (x + 24, height - 24), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (255, 255, 255, 255), 2,
                    cv2.LINE_AA)  # fmt: skip
    cv2.imwrite(str(path), img)
    return path


def compare(r: Run, out: Path, n0: int, n1: int | None = None) -> dict[str, Any]:
    """Stills + detail metrics (always), then the optional side-by-side videos. A failed side-by-side is
    recorded in the report; it never stops the analysis."""
    n1 = n0 + round(30 * r.fps) if n1 is None else n1
    result: dict[str, Any] = {"stills": stills(r, out, n0, n1), "side_by_side": {}}
    anchor = (r.effects.get("pro") or {}).get("camera", {}).get("anchor", {})
    x0 = int(min(max(0, float(anchor.get("x", r.W / 2)) - 480), r.W - 960))
    for a, b in PAIRS:
        name = f"side_by_side_{a}_vs_{b}.mp4"
        try:
            if not ((out / f"{a}.mp4").exists() and (out / f"{b}.mp4").exists()):
                result["side_by_side"][name] = "not rendered (a sample is missing)"
                continue
            lbl = label_png(out / f"label_{a}_vs_{b}.png", a, b)
            ffmpeg("-i", str(out / f"{a}.mp4"), "-i", str(out / f"{b}.mp4"), "-i", str(lbl), "-filter_complex",
                   f"[0:v]crop=960:1080:{x0}:0[l];[1:v]crop=960:1080:{x0}:0[r];[l][r]hstack[s];[s][2:v]overlay=0:0",
                   "-c:v", "libx264", "-preset", "slow", "-crf", "10", "-pix_fmt", "yuv420p", "-an",
                   str(out / name))  # fmt: skip
            result["side_by_side"][name] = "ok"
        except (subprocess.CalledProcessError, OSError) as e:
            result["side_by_side"][name] = f"skipped: {e}"
            print(f"  {name}: skipped ({e})", flush=True)
    return result


def stills(r: Run, out: Path, n0: int, n1: int) -> list[dict[str, Any]]:
    """Stills of every variant at the middle of each camera shot in the window, with detail kept per region."""
    import cv2

    anchor = (r.effects.get("pro") or {}).get("camera", {}).get("anchor", {})
    x0 = int(min(max(0, float(anchor.get("x", r.W / 2)) - 480), r.W - 960))
    names = [n for n in ("original", "approved", "gcp_production", "current", "hq", "hq_nozoom", "hq1080")
             if (out / f"{n}.mp4").exists()]  # fmt: skip
    ax, ay = float(anchor.get("x", r.W / 2)), float(anchor.get("y", r.H / 3))
    boxes = regions(r.effects, r.W, r.H)
    metrics: list[dict[str, Any]] = []
    for k, idx in enumerate(still_frames(r, n0, n1)):
        z = zoom_at(r.effects, n0 + idx, r.fps)
        imgs = {nm: frame(out / f"{nm}.mp4", idx, r.W, r.H) for nm in names}
        row: dict[str, Any] = {"still": k, "source_frame": n0 + idx, "zoom": round(z, 3), "regions": {}}
        for reg, b in boxes.items():
            size = (b[2] - b[0], b[3] - b[1])
            ref, _ = detail(crop(imgs["original"], b))
            vals = {}
            for nm in names:
                zz = 1.0 if nm in ("original", "approved", "hq_nozoom", "hq1080") else z
                vals[nm] = round(
                    detail(to_source_scale(crop(imgs[nm], map_box(b, zz, ax, ay, r.W, r.H)), size))[0] / ref,
                    3,
                )
            row["regions"][reg] = vals
        metrics.append(row)
        for nm, f in imgs.items():
            cv2.imwrite(str(out / f"still{k}_{nm}.png"), f)
        cv2.imwrite(
            str(out / f"still{k}_face_compare.png"),
            labelled_row([(nm, imgs[nm][:, x0 : x0 + 960]) for nm in names]),
        )
    (out / "stills_detail.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    for m in metrics:
        print(f"still {m['still']} (zoom {m['zoom']}):", json.dumps(m["regions"]), flush=True)
    return metrics


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "command",
        choices=["stages", "samples", "compare"],
        help="compare: stills, metrics and side-by-sides from existing samples (renders nothing)",
    )
    ap.add_argument("video")
    ap.add_argument("run")
    ap.add_argument("--original", type=Path)
    ap.add_argument("--approved", type=Path)
    ap.add_argument("--gcp", type=Path)
    ap.add_argument("--fresh", action="store_true", help="samples: render again even if a sample exists")
    ap.add_argument(
        "--variants",
        default=",".join(DEFAULT_VARIANTS),
        help=f"samples: comma list of {', '.join(VARIANTS)} (a fresh recording: hq1080)",
    )
    ap.add_argument("--start", type=float, help="samples: window start (source seconds)")
    ap.add_argument("--seconds", type=float, default=30.0)
    ap.add_argument("--face-model", type=Path)
    ap.add_argument("--presets", type=Path)
    a = ap.parse_args(argv)
    if a.command == "stages" and not (a.original and a.approved and a.gcp):
        raise SystemExit("stages needs --original, --approved and --gcp")
    if a.command == "samples" and not a.original:
        raise SystemExit("samples needs --original (--approved and --gcp when the video has them)")
    variants = tuple(v.strip() for v in a.variants.split(",") if v.strip())
    if unknown := [v for v in variants if v not in VARIANTS]:
        raise SystemExit(f"unknown variants {unknown}; choose from {', '.join(VARIANTS)}")
    out = Path(f"quality-{a.video}-{a.run}") / ("samples" if a.command == "compare" else a.command)
    out.mkdir(parents=True, exist_ok=True)
    r = Run(GcsStorage(), a.video, a.run, Path(f"quality-{a.video}-{a.run}") / "cache")
    if a.command == "stages":
        report = stages(r, a.original, a.approved, a.gcp, out)
    elif a.command == "compare":
        saved = out / "report.json"
        report = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}
        # the window samples used: its saved report, --start, or the same deterministic pick
        t0 = a.start if a.start is not None else None
        n0 = round(t0 * r.fps) if t0 is not None else (report.get("frames") or [None])[0]
        if n0 is None:
            n0 = round(pick_window(r, a.seconds) * r.fps)
        report.update(compare(r, out, n0, n0 + round(a.seconds * r.fps)))
    else:
        if not (a.face_model and a.presets):
            raise SystemExit("samples needs --face-model and --presets")
        report = samples(
            r,
            a.original,
            a.approved,
            a.gcp,
            out,
            a.start,
            a.seconds,
            a.face_model,
            a.presets,
            reuse=not a.fresh,
            variants=variants,
        )
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"wrote {out.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
