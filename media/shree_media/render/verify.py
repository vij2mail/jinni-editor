# ruff: noqa
# mypy: ignore-errors
"""Plan validation and the render check: frame count, A/V length, audio sync by cross-correlation at
several cut points (<= 1 frame), picture on the planned frame (normalised, by frame index).

Ported UNCHANGED from the laptop's tools/pro/render_edit_pro.py; only ``die``/``print`` became
exceptions/logging.
"""

import json
import logging
import subprocess

import numpy as np

from shree_media.render.graph import SR, voice_chain

log = logging.getLogger("shree_media.render")


class PlanError(ValueError):
    pass


def probe(path):
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=index,codec_type,width,height,r_frame_rate,sample_rate,start_time,nb_frames,duration"
            ":format=duration",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    j = json.loads(out)
    v = next(s for s in j["streams"] if s["codec_type"] == "video")
    a = next((s for s in j["streams"] if s["codec_type"] == "audio"), None)
    n, d = v["r_frame_rate"].split("/")
    return {
        "w": int(v["width"]),
        "h": int(v["height"]),
        "fps_num": int(n),
        "fps_den": int(d),
        "fps": int(n) / int(d),
        "dur": float(j["format"]["duration"]),
        "v_start": float(v.get("start_time", 0) or 0),
        "a_start": float(a.get("start_time", 0) or 0) if a else 0.0,
        "has_audio": a is not None,
        "nb_frames": int(v["nb_frames"]) if v.get("nb_frames", "N/A") not in ("N/A", None) else None,
        "v_dur": float(v.get("duration", 0) or 0),
        "a_dur": float(a.get("duration", 0) or 0) if a else 0.0,
    }


def overlaps(a0, a1, b0, b1):
    return a0 < b1 and b0 < a1


def validate(plan, fps):
    free = [(s["start"], s["end"], s["label"]) for s in plan["effects_free_sections"]]
    problems = []
    for a, b in plan["beauty"]["ranges"]:
        for f0, f1, lab in free:
            if overlaps(a, b, f0, f1):
                problems.append(f"Shimmer range {a}-{b} overlaps {lab}")
    items = [(x["id"], x["source_start"], x["source_end"]) for x in plan["broll"] + plan["graphics"]]
    items += [(s["id"], a, b) for s in plan["static_layers"] for a, b in s["ranges"]]
    for name, a, b in items:
        for f0, f1, lab in free:
            if overlaps(a, b, f0, f1):
                problems.append(f"overlay {name} {a}-{b} overlaps {lab}")
    keeps = [(k["start"], k["end"]) for k in plan["keepRanges"]]
    for f0, f1, lab in free:
        covered = any(a <= f0 + 1e-6 and b >= f1 - 1e-6 for a, b in keeps)
        if not covered:
            problems.append(f"{lab} ({f0}-{f1}) is not kept in full by keepRanges")
    if problems:
        raise PlanError("plan validation failed:\n  " + "\n  ".join(problems))
    log.info(f"plan validated: {len(free)} effect-free sections protected, {len(items)} overlays checked")


def audio_clip(path, t, dur, stream_offset=0.0):
    import numpy as np

    raw = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            f"{max(0, t + stream_offset):.4f}",
            "-t",
            str(dur),
            "-i",
            path,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.float32)


def lag_ms(x, y):
    import numpy as np

    n = min(len(x), len(y))
    if n < 1600:
        return None
    x = x[:n] - x[:n].mean()
    y = y[:n] - y[:n].mean()
    if np.std(x) < 1e-4 or np.std(y) < 1e-4:
        return None
    m = 800  # search +-50 ms
    best, bl = -1e9, 0
    for l in range(-m, m + 1, 4):
        a = x[max(0, l) : n + min(0, l)]
        b = y[max(0, -l) : n - max(0, l)]
        c = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))
        if c > best:
            best, bl = c, l
    for l in range(bl - 4, bl + 5):
        a = x[max(0, l) : n + min(0, l)]
        b = y[max(0, -l) : n - max(0, l)]
        c = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))
        if c > best:
            best, bl = c, l
    return bl / 16.0, best


def frame_small(path, t):
    import numpy as np

    raw = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            f"{t:.4f}",
            "-i",
            path,
            "-frames:v",
            "1",
            "-vf",
            "crop=iw/3:ih/2:iw/3:ih/4,scale=96:96",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.uint8).astype(np.float32)


def frames_by_index(path, idx):
    """exact frames by decode order (frame n of the file), centre crop, 96x96 gray"""
    import numpy as np

    idx = sorted(set(idx))
    if not idx:
        return {}
    sel = "+".join(f"eq(n\\,{i})" for i in idx)
    raw = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            path,
            "-vf",
            f"select='{sel}',crop=iw/3:ih/2:iw/3:ih/4,scale=96:96",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    a = np.frombuffer(raw, dtype=np.uint8).astype(np.float32).reshape(-1, 96 * 96)
    return dict(zip(idx, a))


def verify(out, src, inter, plan, franges, fps, a_offset, src_off):
    import numpy as np

    info = probe(out)
    exp_frames = sum(b - a for a, b in franges)
    exp = exp_frames / fps
    rep = {
        "expected_frames": exp_frames,
        "expected_duration": round(exp, 3),
        "video_duration": info["v_dur"],
        "audio_duration": info["a_dur"],
        "nb_frames": info["nb_frames"],
    }
    ok = True
    if info["nb_frames"] is not None and abs(info["nb_frames"] - exp_frames) > 1:
        ok = False
        rep["error_frames"] = "frame count differs from plan"
    if abs(info["a_dur"] - info["v_dur"]) > 1.0 / fps + 0.03:
        ok = False
        rep["error_av_length"] = "audio and video lengths differ"
    # audio sync: output vs original at the mapped source time
    edit0, pts = 0, []
    for a, b in franges:
        if (b - a) / fps > 8:
            pts.append(((edit0 + 2 * fps) / fps, (a + 2 * fps) / fps))
        edit0 += b - a
    step = max(1, len(pts) // 6)
    lags = []
    for et, st in pts[::step][:6]:
        r = lag_ms(audio_clip(out, et, 3), audio_clip(src, st, 3, stream_offset=src_off))
        if r:
            lags.append(
                {"edit_t": round(et, 2), "source_t": round(st, 2), "lag_ms": r[0], "corr": round(r[1], 3)}
            )
    rep["audio_sync_checks"] = lags
    if not lags or any(abs(l["lag_ms"]) > 1000.0 / fps for l in lags):
        ok = False
        rep["error_audio_sync"] = "audio offset larger than one frame (or no measurable points)"
    # picture alignment: output frame vs Shimmer intermediate (centre crop, away from overlays)
    busy = [(x["source_start"], x["source_end"]) for x in plan["broll"] + plan["graphics"]]
    busy += [
        (k["source_start"], k["source_end"])
        for k in plan.get("pro", {}).get("keyword_text", {}).get("items", [])
    ]
    dwin = [
        (x["edit_t"] - 0.2, x["edit_t"] + x["duration"] + 0.2)
        for x in plan.get("pro", {}).get("transitions", {}).get("dissolves", [])
    ]
    vchk = []
    sel = [
        (et, st)
        for et, st in pts[::step][:6]
        if not any(overlaps(st - 0.2, st + 0.2, a, b) for a, b in busy)
        and not any(a <= et <= b for a, b in dwin)
    ]
    nz = lambda v: (v - v.mean()) / (v.std() + 1e-6) * 40.0  # brightness/contrast-neutral comparison
    fo = frames_by_index(out, [int(round(et * fps)) for et, st in sel])
    fi = frames_by_index(inter, [int(round(st * fps)) + k for et, st in sel for k in (-1, 0, 1)])
    for et, st in sel:
        o = fo[int(round(et * fps))]
        d = [float(np.abs(nz(o) - nz(fi[int(round(st * fps)) + k])).mean()) for k in (-1, 0, 1)]
        vchk.append({"edit_t": round(et, 2), "diff_prev_same_next": [round(x, 2) for x in d]})
        if d[1] > min(d[0], d[2]) + 0.5:
            ok = False
            rep["error_video_alignment"] = "picture not on the planned frame"
    rep["video_alignment_checks"] = vchk
    rep["passed"] = ok
    return rep
