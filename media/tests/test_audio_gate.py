# ruff: noqa: E501
"""Render audio (Dec 2026 fix): the voice gain is calibrated on the graph's own voice branch, the encoded
render is gated on the reading's loudness and the true peak, and the HQ_1080 limiter keeps sync."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from shree_media.render import audio, graph
from shree_media.render.profile import HQ_1080, LAPTOP
from shree_media.render.render import _edit_span, audio_gate

ROOT = Path(__file__).parents[2]
FIX = ROOT / "contracts/tests/fixtures/fd8bc9bdad744be4b90b29f5220e784a"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def _plan(r0: float, r1: float) -> dict:
    plan = json.loads((FIX / "effects-plan_pro.json").read_text(encoding="utf-8"))
    plan["pro"]["camera"]["range"] = [r0, r1]
    return plan


def _source(path: Path, expr: str, d: float = 20.0) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=44100:d={d}",
                    "-c:a", "aac", "-b:a", "192k", str(path)], check=True)  # fmt: skip


SPEECH = "if(lt(t,4),0.3*sin(2*PI*440*t),0.08*sin(2*PI*220*t)*(1+0.6*sin(2*PI*3*t))*gt(sin(2*PI*0.7*t),-0.5))"


@needs_ffmpeg
@pytest.mark.parametrize("scale", [1.0, 0.05])
def test_calibration_lands_the_voice_branch_on_target(tmp_path: Path, scale: float) -> None:
    """Whatever the source level, the gain is measured on the applied path, so the reading lands on target."""
    src = tmp_path / "src.m4a"
    _source(src, f"{scale}*{SPEECH}")
    plan = _plan(4.0, 19.0)
    vl = audio.chain_latency_samples(plan)
    gain, passes = audio.calibrate_voice_gain(src, plan, 30.0, 0.0, vl)
    level, _ = audio.voice_branch_loudness(src, plan, 30.0, 0.0, gain, vl)
    target = plan["pro"]["audio"]["params"]["loudness"]["I"]
    assert abs(level - target) <= audio.GAIN_TOLERANCE_LU, passes
    assert passes[0]["gain_db"] == 0.0


def _wav(path: Path, expr: str, d: float = 12.0) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=48000:d={d}",
                    "-c:a", "aac", "-b:a", "192k", str(path)], check=True)  # fmt: skip


@needs_ffmpeg
def test_gate_refuses_a_quiet_reading(tmp_path: Path) -> None:
    out = tmp_path / "render.m4a"
    _wav(out, "if(lt(t,2),0.3*sin(2*PI*440*t),0.005*sin(2*PI*220*t))")  # reading near -45 LUFS
    plan = _plan(2.0, 11.0)
    rep = audio_gate(out, plan, [(0, 360)], 30.0, True, None, {})
    assert "error_audio" in rep and "LUFS" in rep["error_audio"]
    assert rep["audio"]["reading_lufs"] < -30


@needs_ffmpeg
def test_gate_passes_a_reading_on_target_and_checks_the_peak(tmp_path: Path) -> None:
    out = tmp_path / "render.m4a"
    _wav(out, "if(lt(t,2),1.5*sin(2*PI*440*t),0.2*sin(2*PI*220*t))")  # reading about -17 LUFS, hot intro
    plan = _plan(2.0, 11.0)
    plan["pro"]["audio"]["params"]["loudness"]["I"] = audio.output_loudness(out, 2.0, 11.0)[0]
    rep = audio_gate(out, plan, [(0, 360)], 30.0, True, None, {})
    assert "error_audio" not in rep
    rep = audio_gate(out, plan, [(0, 360)], 30.0, True, -1.5, {})
    assert "true peak" in rep["error_audio"]  # the hot intro, without the HQ_1080 limiter


def test_reading_span_through_cuts_and_partial_renders() -> None:
    fr = [(0, 300), (450, 900)]
    assert _edit_span(fr, 30.0, 150, 600) == (5.0, 15.0)  # 150..300 then 450..600, cut removed
    assert _edit_span(fr, 30.0, 150, 2000) == (5.0, 25.0)  # a test render stops inside the reading
    assert _edit_span(fr, 30.0, 320, 440) is None  # all of it cut


def test_hq_profile_limits_true_peak_laptop_graph_unchanged() -> None:
    assert HQ_1080.max_true_peak_dbtp == -1.5 and LAPTOP.max_true_peak_dbtp is None
    plan = _plan(15.8333, 853.0)
    fr = [(0, 475), (475, 25591), (25591, 25652)]
    _, plain = graph.build_graph(plan, 1920, 1080, 30.0, 855.0, fr, 0.0, 3.2, 1200, P=str)
    _, limited = graph.build_graph(plan, 1920, 1080, 30.0, 855.0, fr, 0.0, 3.2, 1200, P=str,
                                   final_peak=(audio.peak_limiter(-2.5), 48))  # fmt: skip
    assert plain[-1].endswith("[vout][aout]") and plain == [*limited[:-2], plain[-1]]
    assert limited[-2].endswith("[vout][amix]")
    total = round(25652 * 48000 / 30)
    assert limited[-1].startswith("[amix]aformat=sample_fmts=flt,aresample=192000")
    assert f"atrim=start_sample=48,asetpts=N/SR/TB,apad,atrim=end_sample={total}" in limited[-1]
    assert limited[-1].endswith("[aout]")


@needs_ffmpeg
def test_peak_limiter_latency_is_measured_and_removing_it_keeps_sync(tmp_path: Path) -> None:
    import numpy as np

    lat = audio.peak_limiter_latency(-2.5)
    assert 0 <= lat < 2400

    def run(af: str) -> np.ndarray:
        return np.frombuffer(subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=3:c=pink:r=48000:a=0.1:seed=3",
             "-af", af, "-f", "f32le", "-ac", "1", "-"], capture_output=True, check=True).stdout, dtype=np.float32)  # fmt: skip

    x = run("anull")
    y = run(audio.peak_limiter(-2.5) + f",atrim=start_sample={lat},asetpts=N/SR/TB")
    seg = slice(48000, 96000)
    lags = [float(np.dot(x[seg], y[seg.start + k : seg.stop + k])) for k in range(0, 8)]
    assert int(np.argmax(lags)) == 0
