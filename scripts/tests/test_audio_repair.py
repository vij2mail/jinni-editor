# ruff: noqa: E501
"""Audio-only loudness repair: video copied bit-exact, reading to target, intro untouched, peaks limited."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import audio_repair as ar

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def make_edit(path: Path) -> None:
    """12 s: a hot 'intro' (0-3 s, peaks above full scale) then a quiet 'reading' (3-12 s), H.264 video."""
    tone = (
        "aevalsrc='if(lt(t,3),1.6*sin(2*PI*440*t),0.05*sin(2*PI*300*t)*(1+0.5*sin(2*PI*2*t)))':s=48000:d=12"
    )
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=12",
                    "-f", "lavfi", "-i", tone, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-shortest", str(path)], check=True)  # fmt: skip


@pytest.fixture(scope="module")
def edit(tmp_path_factory: pytest.TempPathFactory) -> Path:
    p = tmp_path_factory.mktemp("edit") / "edit.mp4"
    make_edit(p)
    return p


def test_repairs_the_reading_and_keeps_the_video_and_the_intro(edit: Path, tmp_path: Path) -> None:
    out = tmp_path / "repaired.mp4"
    rep = ar.repair(edit, out, 3.0, 11.5, target=-16.0, tp=-1.5)
    assert rep.passed, rep.problems
    assert out.exists() and out.with_suffix(".audio-repair.json").exists()
    assert rep.video_sha256_equal and rep.lag_samples == 0
    assert abs(rep.after_reading["I"] + 16.0) <= 0.5 and rep.after_whole["TP"] <= -1.5
    assert rep.gain_db > 10  # the quiet reading was raised
    # the intro keeps its recorded level, apart from peak limiting (it was above full scale)
    before, after = ar.pcm(edit, 0.5, 2.0), ar.pcm(out, 0.5, 2.0)
    rms = lambda x: 20 * np.log10(np.sqrt(np.mean(np.square(x))) + 1e-12)  # noqa: E731
    assert abs(rms(before) - rms(after)) < 4.5  # limited from +4 dBFS peaks to -2.5, not re-levelled
    assert np.max(np.abs(after)) < 10 ** (-1.5 / 20)
    report = json.loads(out.with_suffix(".audio-repair.json").read_text())
    assert report["passed"] is True and report["gain_db"] == rep.gain_db


def test_never_overwrites(edit: Path, tmp_path: Path) -> None:
    out = tmp_path / "exists.mp4"
    out.write_bytes(b"keep me")
    with pytest.raises(ar.RepairError, match="already exists"):
        ar.repair(edit, out, 3.0, 11.5)
    assert out.read_bytes() == b"keep me"
    with pytest.raises(ar.RepairError, match="new file"):
        ar.repair(edit, edit, 3.0, 11.5)


def test_a_failed_check_writes_nothing(edit: Path, tmp_path: Path) -> None:
    out = tmp_path / "unreachable.mp4"
    rep = ar.repair(edit, out, 3.0, 11.5, target=-3.0, tp=-1.5)  # -3 LUFS cannot fit under -1.5 dBTP
    assert not rep.passed and not out.exists()
    assert out.with_suffix(".audio-repair.json").exists()  # the report says why
    assert not list(tmp_path.glob(".audio-repair-*"))  # no temporary files left behind


def test_gain_only_inside_the_reading() -> None:
    f = ar.gain_filter(6.0, 15.833, 777.433, 0.25, -2.5)
    assert "if(lt(t,15.833),1," in f and "if(lt(t,777.433)," in f and ",1))))" in f
    assert "alimiter=limit=0.749894" in f and "latency=1" in f and "aresample=192000" in f
