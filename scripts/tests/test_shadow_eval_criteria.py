"""The #29 chapters criteria (owner decision Dec 31, 2026): zodiac identification 100% correct, at most ONE
sun-sign panel timing miss per evaluation set (the Libra exception)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import shadow_eval


def case(correct: bool = True, panel_err: float | None = 0.2) -> dict[str, Any]:
    return {
        "sign": {"correct": correct, "panel_error_s": panel_err},
        "chapters": {"reviewed": 10, "proposed": 10, "matched": 10, "title_agreement": 1.0,
                     "median_start_error_s": 0.0},
    }  # fmt: skip


def judge(*cases: dict[str, Any]) -> dict[str, Any]:
    return shadow_eval.judge_chapters({f"c{i}": c for i, c in enumerate(cases)})


def test_one_panel_miss_per_set_passes() -> None:
    out = judge(case(), case(), case(), case(), case(), case(panel_err=25.7))
    assert out["panel_misses"] == 1 and out["panel_ok"] and out["PASS"]


def test_two_panel_misses_fail() -> None:
    out = judge(case(), case(), case(), case(panel_err=4.0), case(panel_err=None))
    assert out["panel_misses"] == 2 and not out["panel_ok"] and not out["PASS"]


def test_one_wrong_sign_fails_even_with_perfect_timing() -> None:
    out = judge(case(), case(), case(), case(), case(correct=False))
    assert not out["sign_correct_all"] and not out["PASS"]
