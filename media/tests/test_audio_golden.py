"""Audio regression suite (M2-15) on excerpts of the Dec 2026 batch's original recordings
(``shree_evals.golden_audio``): the opening is found without timestamps, every segment lands on -16 LUFS,
true peak, alignment, speech-to-noise and distortion hold, and the numbers match the recorded ones."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from shree_evals import golden_audio as ga

# CI sets SHREE_REQUIRE_GOLDEN_AUDIO: there the suite must run (a missing package fails, never skips)
REQUIRED = os.environ.get("SHREE_REQUIRE_GOLDEN_AUDIO") == "1"
SKIP = ga.root() is None and not REQUIRED
pytestmark = [pytest.mark.golden, pytest.mark.skipif(SKIP, reason="SHREE_GOLDEN_AUDIO_ROOT not set")]


@pytest.mark.parametrize("case", ga.CASES, ids=[c.name for c in ga.CASES])
def test_audio_case(case: ga.Case, tmp_path: Path) -> None:
    root = ga.root()
    assert root is not None, "SHREE_GOLDEN_AUDIO_ROOT not set: fetch the audio-v1 package"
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


def test_the_held_recording_is_held_with_its_moment_and_only_a_decision_releases_it(tmp_path: Path) -> None:
    """A real hold (Capricorn 484.2 s): QC holds it and lists that moment; accepting it, or riding it by the
    suggested gain, passes; nothing is applied without the decision."""
    root = ga.root()
    assert root is not None, "SHREE_GOLDEN_AUDIO_ROOT not set: fetch the audio-v1 package"
    held = ga.run_case(ga.HELD, root, tmp_path / "held")
    assert not held["passed"] and held["held_windows"] >= 1
    assert any("held for a decision" in p for p in held["problems"])
    a, b = ga.HELD_MOMENT
    assert any(s <= a + 0.05 and e >= b - 0.05 for s, e, _ in held["suggested"]), held["suggested"]
    for name in ("capricorn-held-accepted", "capricorn-held-ride"):
        case = next(c for c in ga.CASES if c.name == name)
        got = ga.run_case(case, root, tmp_path / name)
        assert got["passed"], (name, got["problems"])
