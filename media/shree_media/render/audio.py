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
            voice_chain(au) + ",ebur128=framelog=quiet",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    ).stderr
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
