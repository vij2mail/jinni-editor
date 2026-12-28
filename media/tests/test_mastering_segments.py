# ruff: noqa: E501
"""Finding the shared pre-produced opening from a pinned reference recording (one new recording is enough)."""

import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from shree_media.mastering import segments as seg
from shree_media.models import ModelIntegrityError

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
OPENING = "0.3*sin(2*PI*330*t+2*sin(2*PI*0.7*t))*(0.6+0.4*sin(2*PI*1.3*t))"  # music-like, not periodic over the span


def _audio(path: Path, expr: str, d: float) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=44100:d={d}",
                    "-c:a", "aac", "-b:a", "192k", str(path)], check=True)  # fmt: skip


@needs_ffmpeg
def test_finds_the_opening_and_where_her_narration_starts(tmp_path: Path) -> None:
    ref = tmp_path / "ref.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"aevalsrc='{OPENING}':s=16000:d=12",
                    "-c:a", "flac", str(ref)], check=True)  # fmt: skip
    rec = tmp_path / "rec.m4a"  # 4 s intro, the opening from 4 s to 16 s, then different 'narration'
    _audio(
        rec,
        f"if(lt(t,4),0.2*sin(2*PI*500*t),if(lt(t,16),{OPENING.replace('t', '(t-4)')},0.1*sin(2*PI*210*t)*sin(2*PI*3*t)))",
        30,
    )
    m = seg.find_opening(rec, ref, after_s=4.0, search_s=20.0, reference_id="ref")
    assert m is not None and m.reference == "ref" and m.correlation > 0.95
    assert m.start == pytest.approx(4.0, abs=0.01) and m.end == pytest.approx(16.0, abs=0.06)


@needs_ffmpeg
def test_no_match_when_the_opening_is_not_there(tmp_path: Path) -> None:
    ref = tmp_path / "ref.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"aevalsrc='{OPENING}':s=16000:d=12",
                    "-c:a", "flac", str(ref)], check=True)  # fmt: skip
    rec = tmp_path / "other.m4a"
    _audio(rec, "0.2*sin(2*PI*250*t)*sin(2*PI*2*t)+0.01*sin(2*PI*3000*t)", 40)
    assert seg.find_opening(rec, ref, after_s=4.0, search_s=20.0) is None


def test_reference_pins_and_their_check(tmp_path: Path) -> None:
    refs = seg.references()
    assert refs and all(len(r["sha256"]) == 64 and r["path"].startswith("openings/") for r in refs)
    with pytest.raises(ModelIntegrityError, match="not found"):
        seg.reference_path(refs[0], tmp_path)
    p = tmp_path / refs[0]["path"]
    p.parent.mkdir(parents=True)
    p.write_bytes(b"not the reference")
    with pytest.raises(ModelIntegrityError, match="SHA-256"):
        seg.reference_path(refs[0], tmp_path)


def test_ncc_peaks_at_the_true_offset() -> None:
    rng = np.random.default_rng(3)
    ref = rng.standard_normal(4000)
    x = np.concatenate([rng.standard_normal(1234) * 0.5, ref * 0.3, rng.standard_normal(3000) * 0.5])
    c = seg._ncc(x, ref)
    assert int(np.argmax(c)) == 1234 and c.max() > 0.5
