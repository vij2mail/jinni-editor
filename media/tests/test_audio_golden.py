"""Audio regression suite (M2-15) on excerpts of the Dec 2026 batch's original recordings
(``shree_evals.golden_audio``): the opening is found without timestamps, every segment lands on -16 LUFS,
true peak, alignment, speech-to-noise and distortion hold, and the numbers match the recorded ones."""

from __future__ import annotations

from pathlib import Path

import pytest
from shree_evals import golden_audio as ga

pytestmark = [pytest.mark.golden,
              pytest.mark.skipif(ga.root() is None, reason="SHREE_GOLDEN_AUDIO_ROOT not set")]  # fmt: skip


@pytest.mark.parametrize("case", ga.CASES, ids=[c.name for c in ga.CASES])
def test_audio_case(case: ga.Case, tmp_path: Path) -> None:
    root = ga.root()
    assert root is not None
    assert not ga.check(root), ga.check(root)
    want = ga.expected()["cases"][case.name]
    got = ga.run_case(case, root, tmp_path)
    # the requirements, as absolutes
    assert all(abs(v + 16.0) <= 0.5 for v in got["delivered_lufs"]), got
    assert got["true_peak_dbtp"] <= -1.5
    assert got["lags"] == [0]
    assert all(d <= 3.0 for d in got["snr_drop_db"])
    assert all(c >= 0.98 for c in got["protected_correlation"])
    assert got["passed"] == want["passed"], got["problems"]
    # the recorded behaviour (pinned ffmpeg: small tolerances only)
    assert [s[0] for s in got["segments"]] == [s[0] for s in want["segments"]]
    for g, w in zip(got["segments"], want["segments"], strict=True):
        assert g[1] == pytest.approx(w[1], abs=0.05) and g[2] == pytest.approx(w[2], abs=0.05)
    assert got["gains_db"] == pytest.approx(want["gains_db"], abs=0.2)
    assert got["true_peak_dbtp"] == pytest.approx(want["true_peak_dbtp"], abs=0.3)
    assert got["worst_residual_db"] <= want["worst_residual_db"] + 1.5
    assert got["held_windows"] == want["held_windows"]
