"""qc_reference.py refuses a wrong original and never touches the reference."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import qc_reference

GEMINI = "fd8bc9bdad744be4b90b29f5220e784a"


def test_needs_both_files(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="--original"):
        qc_reference.main(["cancer", "--out", str(tmp_path)])
    with pytest.raises(SystemExit, match="not found"):
        qc_reference.main(
            [GEMINI, "--reference", str(tmp_path / "x.mp4"), "--original", str(tmp_path / "y.mov")]
        )


def test_refuses_an_original_with_another_sha(tmp_path: Path) -> None:
    ref, orig = tmp_path / "ref.mp4", tmp_path / "orig.mov"
    ref.write_bytes(b"approved edit")
    orig.write_bytes(b"some other recording")
    with pytest.raises(SystemExit, match="is not this video's original"):
        qc_reference.main(
            [GEMINI, "--reference", str(ref), "--original", str(orig), "--out", str(tmp_path / "o")]
        )
    assert ref.read_bytes() == b"approved edit" and not (tmp_path / "o").exists()
