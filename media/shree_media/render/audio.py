# ruff: noqa
# mypy: ignore-errors
"""Voice chain loudness and latency: static gain to the target LUFS, the chain's delay undone.

Ported UNCHANGED from the laptop's tools/pro/render_edit_pro.py; only ``die``/``print`` became
exceptions/logging.
"""

import logging
import subprocess

import numpy as np

from shree_media.render.graph import SR, voice_chain

log = logging.getLogger("shree_media.render")


def measure_voice_gain(src, plan):
    """static gain so the processed reading lands on the target loudness (no pumping, intro untouched)."""
    import re

    au = plan["pro"]["audio"]["params"]
    r0, r1 = plan["pro"]["camera"]["range"]
    o = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "info",
            "-ss",
            str(r0),
            "-to",
            str(r1),
            "-i",
            src,
            "-map",
            "0:a:0",
            "-af",
            voice_chain(au) + ",ebur128=framelog=verbose",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    # Dec 2026 root cause (M2-14): this used to read stderr without the exit code. ffmpeg 5.1 (Debian
    # bookworm, the image's) rejects ``framelog=quiet``, fails, and still prints a Summary of zeros:
    # "I: 0.0 LUFS" was read as the narration's loudness and the gain came out -15 dB (-35.4 LUFS delivered).
    if o.returncode:
        raise RuntimeError(f"loudness measurement failed (ffmpeg exit {o.returncode}): {o.stderr[-800:]}")
    o = o.stderr
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", o)
    if not m:
        raise RuntimeError("could not measure loudness")
    return au["loudness"]["I"] - float(m[-1]), float(m[-1])


def chain_latency_samples(plan):
    """the voice chain (noise reduction) delays the signal slightly - measure it on noise and undo it."""
    import numpy as np

    au = plan["pro"]["audio"]["params"]

    def run(af):
        return np.frombuffer(
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"anoisesrc=d=3:c=pink:r={SR}:a=0.3:seed=7",
                    "-af",
                    af,
                    "-f",
                    "f32le",
                    "-ac",
                    "1",
                    "-",
                ],
                capture_output=True,
                check=True,
            ).stdout,
            dtype=np.float32,
        )

    x = run("anull")
    y = run(voice_chain(au))
    n = min(len(x), len(y))
    seg = slice(SR // 2, SR // 2 + SR)
    best, lag = -1, 0
    for L in range(0, 4800, 1):
        c = float(np.dot(x[seg], y[seg.start + L : seg.stop + L]))
        if c > best:
            best, lag = c, L
    return lag


# ---------------------------------------------------------------------------------------------------
# Not part of the laptop port (Dec 2026 fix): Capricorn's cloud render delivered the reading at
# -35.4 LUFS against the -15 target. ``measure_voice_gain`` PREDICTS the gain on a different path than the
# one the graph applies (source rate instead of 48 kHz, decoding from the reading instead of from t=0, no
# limiter), and the render image's ffmpeg comes unpinned from Debian, so one build can make the two paths
# disagree. ``calibrate_voice_gain`` measures the graph's own voice branch, same filters in the same
# order with the same ffmpeg, and corrects the gain until the reading lands on target; ``output_loudness``
# then checks the encoded file (render.py refuses to publish a render whose reading is off target).

GAIN_TOLERANCE_LU = 0.2  # calibration: stop when the voice branch is this close to the target
GATE_TOLERANCE_LU = 1.0  # gate on the encoded render: reading within target +- this


def _ebur128(args, af):
    import re

    o = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "info", *args, "-af",
                        af + ",ebur128=peak=true:framelog=verbose", "-f", "null", "-"],
                       capture_output=True, text=True)  # fmt: skip
    if o.returncode:
        raise RuntimeError(f"loudness measurement failed: {o.stderr[-800:]}")
    s = o.stderr[o.stderr.rfind("Summary:") :]
    i = re.search(r"I:\s+(-?[\d.]+) LUFS", s)
    tp = re.search(r"True peak:\s+Peak:\s+(-?[\d.]+|-inf) dBFS", s)
    if not (i and tp):
        raise RuntimeError("could not read the loudness summary")
    return float(i.group(1)), float(tp.group(1))


def voice_branch(plan, a_offset, voice_gain_db, voice_lat):
    """The graph's voice branch (``graph.build_graph``), source audio in, as one filter string."""
    au = plan["pro"]["audio"]["params"]
    if a_offset > 0:
        apre = f"adelay=delays={int(round(a_offset * SR))}S:all=1,"
    elif a_offset < 0:
        apre = f"atrim=start_sample={int(round(-a_offset * SR))},"
    else:
        apre = ""
    return (f"aresample={SR},asetpts=N/SR/TB,{apre}asetpts=N/SR/TB,"
            f"{voice_chain(au)},atrim=start_sample={voice_lat},asetpts=N/SR/TB,"
            f"volume={voice_gain_db:.2f}dB,alimiter=limit={au['limiter']}:level=false:latency=1,asetpts=N/SR/TB")  # fmt: skip


def reading_samples(plan, fps):
    """The reading (``pro.camera.range``) on the source clock, snapped to frames like the graph, in samples."""
    rd = [int(round(x * fps)) for x in plan["pro"]["camera"]["range"]]
    return int(round(rd[0] * SR / fps)), int(round(rd[1] * SR / fps))


def voice_branch_loudness(src, plan, fps, a_offset, voice_gain_db, voice_lat):
    """Integrated loudness and true peak of the reading as the graph's voice branch outputs it."""
    s0, s1 = reading_samples(plan, fps)
    return _ebur128(["-i", str(src), "-map", "0:a:0"],
                    voice_branch(plan, a_offset, voice_gain_db, voice_lat)
                    + f",atrim=start_sample={s0}:end_sample={s1},asetpts=N/SR/TB")  # fmt: skip


def calibrate_voice_gain(src, plan, fps, a_offset, voice_lat, max_passes=4):
    """Gain that puts the reading on target through the graph's own voice branch (closed loop)."""
    target = plan["pro"]["audio"]["params"]["loudness"]["I"]
    gain, passes = 0.0, []
    for _ in range(max_passes):
        level, peak = voice_branch_loudness(src, plan, fps, a_offset, gain, voice_lat)
        passes.append({"gain_db": round(gain, 2), "reading_lufs": level, "reading_tp": peak})
        err = target - level
        if abs(err) <= GAIN_TOLERANCE_LU:
            return round(gain, 2), passes
        gain += err
    raise RuntimeError(f"voice gain did not converge on {target} LUFS: {passes}")


def output_loudness(path, start_s, end_s):
    """(reading LUFS, reading dBTP, whole-file dBTP) of an encoded render."""
    i, tp = _ebur128(["-ss", f"{start_s}", "-to", f"{end_s}", "-i", str(path), "-map", "0:a:0"], "anull")
    _, whole_tp = _ebur128(["-i", str(path), "-map", "0:a:0"], "anull")
    return i, tp, whole_tp


def ffmpeg_version():
    o = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True)
    return o.stdout.splitlines()[0] if o.stdout else "unknown"


def peak_limiter(limit_dbfs):
    """Whole-mix true-peak limiter (profile.HQ_1080): 4x oversampled so inter-sample peaks are caught."""
    lim = 10 ** (limit_dbfs / 20)
    return (f"aformat=sample_fmts=flt,aresample={SR * 4}:resampler=soxr,"
            f"alimiter=limit={lim:.6f}:level=false:attack=1:release=50:asc=1:latency=1,aresample={SR}:resampler=soxr")  # fmt: skip


def peak_limiter_latency(limit_dbfs):
    """Delay of ``peak_limiter`` with THIS ffmpeg (builds differ: 0 or 48 samples seen), measured on noise."""

    def run(af):
        return np.frombuffer(subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"anoisesrc=d=3:c=pink:r={SR}:a=0.1:seed=7",
             "-af", af, "-f", "f32le", "-ac", "1", "-"], capture_output=True, check=True).stdout, dtype=np.float32)  # fmt: skip

    x, y = run("anull"), run(peak_limiter(limit_dbfs))
    seg = slice(SR // 2, SR // 2 + SR)
    best, lag = -1.0, 0
    for L in range(0, 2400):
        c = float(np.dot(x[seg], y[seg.start + L : seg.stop + L]))
        if c > best:
            best, lag = c, L
    return lag
