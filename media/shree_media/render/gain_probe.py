"""Root-cause probe for the Dec 2026 narration attenuation (-35.4 LUFS delivered, -15 target).

``python -m shree_media.render.gain_probe RECORDING --reading START END [--json]``

For the ffmpeg on PATH it measures the voice chain's loudness on the reading three ways and shows where the
OLD predicted gain (``audio.measure_voice_gain``) actually lands on the applied path (the render graph's own
voice branch, ``audio.voice_branch_loudness``), next to the closed-loop gain (``audio.calibrate_voice_gain``):

- ``old_path``: what ``measure_voice_gain`` measures (``-ss START -to END`` before ``-i``, source rate);
- ``from_zero_48k``: what the graph does (decode from t=0, ``aresample=48000``, chain, then the reading);
- ``from_zero_source_rate``: from t=0 at the source rate (separates the seek from the resampling).

Root cause (found with this probe, Dec 2026): ffmpeg 5.1 (Debian bookworm, the batch's image) rejects
``ebur128=framelog=quiet``. The filter fails, ffmpeg exits 1 and still prints a Summary of zeros; the old
code read "I: 0.0 LUFS" without the exit code and gave -15 dB (-35.4 LUFS delivered).
``historical_measurement`` re-runs that exact command and reports its exit code; the fixed measurement uses
``framelog=verbose`` (valid on 5.1 and 6.1) and raises on a non-zero exit. CI runs it on the pinned ffmpeg
and on Debian bookworm's.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from importlib import resources
from typing import Any

from shree_media.render import audio
from shree_media.render.graph import voice_chain


def _plan(r0: float, r1: float) -> dict[str, Any]:
    preset = json.loads(
        resources.files("shree_media.data").joinpath("preset_pro.json").read_text(encoding="utf-8")
    )
    return {"pro": {"audio": {"params": preset["audio"]}, "camera": {"range": [r0, r1]}}}


def _lufs(args: list[str], af: str) -> float:
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "info", *args, "-map", "0:a:0"]
    cmd += ["-af", af + ",ebur128=framelog=verbose", "-f", "null", "-"]
    o = subprocess.run(cmd, capture_output=True, text=True)  # noqa: S603 - fixed tool
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", o.stderr)
    if o.returncode or not m:
        raise RuntimeError(f"loudness measurement failed (exit {o.returncode}):\n{o.stderr[-800:]}")
    return float(m[-1])


def historical(src: str, r0: float, r1: float, chain: str) -> dict[str, Any]:
    """The exact command the batch's renders ran (``framelog=quiet``, stderr read without the exit code)."""
    cmd = ["ffmpeg", "-v", "info", "-ss", str(r0), "-to", str(r1), "-i", src, "-map", "0:a:0"]
    cmd += ["-af", chain + ",ebur128=framelog=quiet", "-f", "null", "-"]
    o = subprocess.run(cmd, capture_output=True, text=True)  # noqa: S603 - fixed tool
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", o.stderr)
    return {"exit_code": o.returncode, "parsed_lufs": float(m[-1]) if m else None,
            "rejects_framelog_quiet": 'Unable to parse option value "quiet"' in o.stderr}  # fmt: skip


def probe(src: str, r0: float, r1: float) -> dict[str, Any]:
    plan = _plan(r0, r1)
    au = plan["pro"]["audio"]["params"]
    chain = voice_chain(au)
    target = au["loudness"]["I"]
    paths = {
        "old_path": _lufs(["-ss", str(r0), "-to", str(r1), "-i", src], chain),
        "from_zero_48k": _lufs(["-i", src], f"aresample=48000,{chain},atrim=start={r0}:end={r1}"),
        "from_zero_source_rate": _lufs(["-i", src], f"{chain},atrim=start={r0}:end={r1}"),
    }
    hist = historical(src, r0, r1, chain)
    if hist["parsed_lufs"] is not None:
        hist["gain_db_it_gave"] = round(target - hist["parsed_lufs"], 2)
    old_gain, old_measured = audio.measure_voice_gain(src, plan)
    vl = audio.chain_latency_samples(plan)
    applied, _ = audio.voice_branch_loudness(src, plan, 30.0, 0.0, old_gain, vl)
    cal_gain, passes = audio.calibrate_voice_gain(src, plan, 30.0, 0.0, vl)
    return {
        "ffmpeg": audio.ffmpeg_version(),
        "historical_measurement": hist,
        "target_lufs": target,
        "chain_loudness_lufs": paths,
        "old_measured_lufs": old_measured,
        "old_gain_db": round(old_gain, 2),
        "old_gain_lands_at_lufs": applied,
        "old_error_lu": round(applied - target, 2),
        "calibrated_gain_db": cal_gain,
        "calibrated_lands_at_lufs": passes[-1]["reading_lufs"],
        "voice_latency_samples": vl,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("recording")
    ap.add_argument("--reading", nargs=2, type=float, required=True, metavar=("START", "END"))
    ap.add_argument(
        "--max-error-lu", type=float, help="exit 1 if the calibrated gain misses the target by more"
    )
    a = ap.parse_args(argv)
    r = probe(a.recording, *a.reading)
    print(json.dumps(r, indent=2))
    if a.max_error_lu is not None and abs(r["calibrated_lands_at_lufs"] - r["target_lufs"]) > a.max_error_lu:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
