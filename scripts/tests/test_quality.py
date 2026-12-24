"""scripts/dev/quality.py: labels without fontconfig, and a failed side-by-side never stops the report."""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location("quality", ROOT / "scripts/dev/quality.py")
assert spec and spec.loader
quality = importlib.util.module_from_spec(spec)
sys.modules["quality"] = quality
spec.loader.exec_module(quality)


def test_labels_are_drawn_without_fonts(tmp_path: Path) -> None:
    import cv2

    img = cv2.imread(str(quality.label_png(tmp_path / "l.png", "approved", "hq")), cv2.IMREAD_UNCHANGED)
    assert img.shape == (72, 1920, 4)
    assert img[..., 3].max() == 255 and img[..., 3].min() == 0  # opaque text, transparent elsewhere


def test_a_failed_side_by_side_is_recorded_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in ("approved", "gcp_production", "hq", "hq_nozoom", "current"):
        (tmp_path / f"{n}.mp4").write_bytes(b"x")

    def boom(*a: Any) -> None:
        raise subprocess.CalledProcessError(3221225477, ["ffmpeg"])

    monkeypatch.setattr(quality, "ffmpeg", boom)
    monkeypatch.setattr(quality, "stills", lambda r, out, n0, n1: [{"still": 0}])
    r = SimpleNamespace(effects={"pro": {"camera": {"anchor": {"x": 960}}}}, W=1920, H=1080, fps=30.0)
    res = quality.compare(r, tmp_path, 0)
    assert res["stills"] == [{"still": 0}]
    assert len(res["side_by_side"]) == len(quality.PAIRS)
    assert all(v.startswith(("skipped", "not rendered")) for v in res["side_by_side"].values())
    assert (
        sum(v.startswith("skipped") for v in res["side_by_side"].values()) == 5
    )  # rendered pairs that failed
