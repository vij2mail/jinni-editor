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


def rcase(false_cuts: int = 0, missed: int = 0, card_recall: float = 0.4) -> dict[str, Any]:
    return {
        "retakes": {"matched": 1, "false_cuts": false_cuts, "false_cut_s": 3.0 * false_cuts,
                    "missed": missed},
        "card_drawing": {"iou": 0.5, "recall": card_recall, "precision": 0.5, "reviewed": 5, "proposed": 3,
                         "proposed_s": 60.0, "reviewed_s": 90.0},
    }  # fmt: skip


def test_retakes_are_judged_on_their_own_and_card_drawing_is_reported_only() -> None:
    """Owner decision Dec 31: card-drawing automation parked; thresholds unchanged, not in the verdict."""
    out = shadow_eval.judge({"cancer": rcase(), "gemini-x1": rcase(), "dev-leo-7836eb1b": rcase()})
    assert out["PASS"] and out["retakes_PASS"] and not out["card_drawing_automatic_PASS"]
    assert shadow_eval.CRITERIA["card_drawing_automatic"]["recall_min"] == 0.85  # unchanged


def test_a_false_cut_on_cancer_counts_too() -> None:
    """Dec 31 run 1: a 3 s cut over a self-correction in Cancer used to go uncounted."""
    out = shadow_eval.judge({"cancer": rcase(false_cuts=1), "gemini-x1": rcase()})
    assert out["retakes_false_cuts"] == 1 and not out["retakes_PASS"] and not out["PASS"]


def test_a_missed_cancer_retake_fails() -> None:
    assert not shadow_eval.judge({"cancer": rcase(missed=1)})["PASS"]
