"""Accepted differences: explicit, exact, auditable; never widen a tolerance or hide a failure."""

import json
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError
from shree_jobs import acceptance, library
from shree_jobs.compare import compare, verdict
from shree_jobs.cutcheck import check_joins

ROOT = Path(__file__).parents[2]
GEMINI = "fd8bc9bdad744be4b90b29f5220e784a"
FIX = ROOT / f"contracts/tests/fixtures/{GEMINI}"
GOLD = json.loads((FIX / "effects-plan_v3.json").read_text(encoding="utf-8"))
PLAN = json.loads((FIX / "plan_v3.json").read_text(encoding="utf-8"))
ACC = acceptance.load(ROOT / f"evals/accepted_differences/{GEMINI}.json")


def dev_gemini_01() -> tuple[dict, dict]:
    """The approved edit with exactly what DEV produced differently (original audio, measured cards)."""
    eff, plan = json.loads(json.dumps(GOLD)), json.loads(json.dumps(PLAN))
    for b in eff["broll"]:
        p = b["library_file"].replace("\\", "/").split("/")
        b["library_file"] = library.broll_object(p[-3], p[-2], p[-1])
    for c in eff["graphics"]:
        d = {"OVERALL ENERGY 2027": 1, "LOVE • IN CONTACT": 1, "NO CONTACT • OUTCOME": 5}.get(
            c.get("text", {}).get("title", ""), 0
        )
        c["width"] += d
        c["x"] -= d
    # dev-gemini-01's keep ranges as reported (original audio): keep 4 moved 16 frames; keep 2, 5 and 15
    # one edge each exactly 1 frame off (stored to 4 decimals)
    plan["keepRanges"][4] = {"start": 365.7333, "end": 376.4}
    plan["keepRanges"][2]["end"] = 273.9667
    plan["keepRanges"][5]["start"] = 376.9667
    plan["keepRanges"][15]["end"] = 706.0333
    return eff, plan


def run(eff: dict, plan: dict, acc: acceptance.AcceptedDifferences | None = ACC) -> dict:
    checks = compare(
        eff, plan, GOLD, PLAN, srt=" --> " * 350, validation={"files": ["a"], "skipped_broll": []}
    )
    checks, used = acceptance.apply(checks, acc)
    return {"by": {c.name: c for c in checks}, "verdict": verdict(checks), "used": [a.id for a in used]}


def test_without_acceptances_the_dev_run_still_fails() -> None:
    r = run(*dev_gemini_01(), acc=None)
    assert r["by"]["keep ranges"].status == "FAIL" and r["verdict"] == "FAIL"
    (item,) = r["by"]["keep ranges"].items
    assert item["key"] == "keep[4]" and item["frames"] == pytest.approx(16.0, abs=0.01)
    assert r["by"]["info card width"].status == "WARN"


def test_reviewed_acceptances_make_exactly_these_differences_accepted() -> None:
    r = run(*dev_gemini_01())
    assert (
        r["by"]["keep ranges"].status == "ACCEPTED"
        and "gemini-keep-4-original-audio" in r["by"]["keep ranges"].detail
    )
    assert r["by"]["info card width"].status == "ACCEPTED"
    assert r["by"]["accepted differences"].status == "PASS"
    assert r["verdict"] == "ACCEPTED"  # visible: never reported as a plain PASS
    assert sorted(r["used"]) == sorted(a.id for a in ACC.accepted)
    assert all(c.status in ("PASS", "ACCEPTED") for c in r["by"].values())


def test_any_change_in_the_values_fails_again() -> None:
    eff, plan = dev_gemini_01()
    plan["keepRanges"][4]["start"] = 365.7  # one more frame earlier than the accepted value
    r = run(eff, plan)
    assert (
        r["by"]["keep ranges"].status == "FAIL" and "not accepted: keep[4]" in r["by"]["keep ranges"].detail
    )
    assert r["by"]["accepted differences"].status == "WARN"  # the keep entry is now stale
    eff, plan = dev_gemini_01()
    plan["keepRanges"][7]["end"] += 0.1  # a new difference elsewhere
    assert run(eff, plan)["by"]["keep ranges"].status == "FAIL"


def test_width_beyond_the_graphics_standard_cannot_be_accepted() -> None:
    eff, plan = dev_gemini_01()
    card = next(c for c in eff["graphics"] if c.get("text", {}).get("title") == "NO CONTACT • OUTCOME")
    card["width"] += 1  # +6 px: beyond the M1-07 standard -> FAIL, even though the title has an entry
    card["x"] -= 1
    assert run(eff, plan)["by"]["info card width"].status == "FAIL"


def test_strict_checks_are_never_acceptable() -> None:
    raw = json.loads((ROOT / f"evals/accepted_differences/{GEMINI}.json").read_text(encoding="utf-8"))
    raw["accepted"][0] = {**raw["accepted"][0], "check": "B-roll never runs past its sentence"}
    with pytest.raises(ValidationError, match="can never be accepted"):
        acceptance.AcceptedDifferences.model_validate(raw)
    raw = json.loads((ROOT / f"evals/accepted_differences/{GEMINI}.json").read_text(encoding="utf-8"))
    raw["accepted"].append(raw["accepted"][0])
    with pytest.raises(ValidationError, match="unique"):
        acceptance.AcceptedDifferences.model_validate(raw)


def test_golden_inputs_need_no_acceptance() -> None:
    eff = json.loads(json.dumps(GOLD))
    for b in eff["broll"]:
        p = b["library_file"].replace("\\", "/").split("/")
        b["library_file"] = library.broll_object(p[-3], p[-2], p[-1])
    r = run(eff, PLAN)
    assert r["verdict"] == "WARN" and r["by"]["accepted differences"].status == "WARN"  # every entry stale
    assert r["by"]["keep ranges"].status == "PASS" and r["by"]["info card width"].status == "PASS"


# ---- cut check -----------------------------------------------------------------------------------

SR = 16_000


def audio(spans: list[tuple[float, float]], seconds: float = 10.0) -> np.ndarray:
    rng = np.random.default_rng(1)
    x = rng.normal(0, 10 ** (-60 / 20), int(seconds * SR)).astype(np.float32)  # room tone
    for a, b in spans:
        t = np.arange(int((b - a) * SR)) / SR
        x[int(a * SR) : int(a * SR) + t.size] += 0.3 * np.sin(2 * np.pi * 220 * t)
    return x


def test_cut_check_passes_a_clean_join_and_reports_the_heard_pause() -> None:
    x = audio([(1.0, 3.0), (5.0, 7.0)])
    words = [("a", 1.0, 3.0), ("b", 5.0, 7.0)]
    (j,) = check_joins([(0.0, 3.3), (4.7, 10.0)], x, SR, words)
    assert (
        j.status == "PASS" and j.clipped_words == [] and j.heard_pause_s == pytest.approx(0.6, abs=0.1)
    )  # 50 ms windows: errs short, never long
    assert j.out_peak_dbfs < -38 and j.in_peak_dbfs < -38


def test_cut_check_fails_clipped_narration_and_cuts_in_sound() -> None:
    x = audio([(1.0, 3.0), (5.0, 7.0)])
    (j,) = check_joins([(0.0, 2.5), (4.7, 10.0)], x, SR, [("a", 1.0, 3.0), ("b", 5.0, 7.0)])
    assert j.status == "FAIL" and j.clipped_words == ["a"] and "speech energy" in j.reason
    (k,) = check_joins([(0.0, 3.05), (4.7, 10.0)], x, SR, [("a", 1.0, 3.0), ("b", 5.0, 7.0)])
    assert (
        k.status == "WARN" and k.margin_out_s is not None and k.margin_out_s < 0.1
    )  # hard join, nothing clipped


def test_a_word_stretched_over_silence_is_a_timestamp_overlap_not_a_clip() -> None:
    # dev-gemini-01 joins 14/15: "होंगे" timed 660.4-662.8 s over a 1.1 s pause of room tone
    x = audio([(1.0, 3.0), (5.0, 7.0)])
    (j,) = check_joins([(0.0, 3.3), (4.7, 10.0)], x, SR, [("a", 1.0, 4.9), ("b", 5.0, 7.0)])
    assert j.status == "PASS" and j.clipped_words == [] and j.timestamp_overlaps == ["a"]
    assert j.margin_out_s == pytest.approx(0.3, abs=0.06)  # to the real end of speech (3.0 s)
    # quiet speech below the trim threshold in the removed span still fails, timestamps or not
    y = audio([(1.0, 3.0), (5.0, 7.0)])
    t = np.arange(int(0.4 * SR)) / SR
    y[int(3.8 * SR) : int(3.8 * SR) + t.size] += 0.006 * np.sin(2 * np.pi * 220 * t)  # about -47 dBFS
    (k,) = check_joins([(0.0, 3.3), (4.7, 10.0)], y, SR, [("b", 5.0, 7.0)])
    assert k.status == "FAIL" and k.removed_max_rms_db > -50


def test_one_frame_stored_to_four_decimals_is_one_frame() -> None:
    eff, plan = dev_gemini_01()
    checks = compare(
        eff, plan, GOLD, PLAN, srt=" --> " * 350, validation={"files": ["a"], "skipped_broll": []}
    )
    keep = next(c for c in checks if c.name == "keep ranges")
    # DEV keep[2], [5], [15] are exactly 1 frame off (e.g. 273.9667 vs 273.9333): within the 1-frame rule
    assert [i["key"] for i in keep.items] == ["keep[4]"]
    plan["keepRanges"][2]["end"] = 274.0  # 2 frames: still caught
    checks = compare(
        eff, plan, GOLD, PLAN, srt=" --> " * 350, validation={"files": ["a"], "skipped_broll": []}
    )
    assert "keep[2]" in [i["key"] for i in next(c for c in checks if c.name == "keep ranges").items]


def test_a_matching_entry_is_not_stale_while_other_items_still_fail() -> None:
    eff, plan = dev_gemini_01()
    plan["keepRanges"][7]["end"] += 0.1  # an unaccepted difference next to the accepted keep[4]
    r = run(eff, plan)
    keep = r["by"]["keep ranges"]
    assert keep.status == "FAIL" and "not accepted: keep[7]" in keep.detail
    assert "gemini-keep-4-original-audio" in keep.detail  # named as matching, not applied
    assert r["by"]["accepted differences"].status == "PASS"  # nothing stale
