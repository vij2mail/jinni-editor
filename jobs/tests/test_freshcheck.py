# ruff: noqa: E501  (the broken-rule table reads best one rule per line)
"""shree_jobs.freshcheck: the editing-rule checks for a recording with no approved edit.

The approved Gemini edit (v3 + pro) must pass them; each rule, broken on purpose, must fail."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import EditDecisions
from shree_jobs import library
from shree_jobs.compare import verdict
from shree_jobs.freshcheck import check

ROOT = Path(__file__).parents[2]
GEMINI = "fd8bc9bdad744be4b90b29f5220e784a"
FIX = ROOT / "contracts/tests/fixtures" / GEMINI
DECISIONS = EditDecisions.model_validate_json(
    (ROOT / f"scripts/dev/decisions/{GEMINI}.json").read_text(encoding="utf-8")
)
SRT = "1\n00:00:00,500 --> 00:00:02,000\nw0 w1\n\n2\n00:00:02,000 --> 00:00:03,000\nw2\n"


def _approved() -> tuple[dict[str, Any], dict[str, Any]]:
    eff = json.loads((FIX / "effects-plan_v3.json").read_text(encoding="utf-8"))
    eff["pro"] = json.loads((FIX / "effects-plan_pro.json").read_text(encoding="utf-8"))["pro"]
    for b in eff["broll"]:
        parts = b["library_file"].replace("\\", "/").split("/")
        b["library_file"] = library.broll_object(parts[-3], parts[-2], parts[-1])
    return eff, json.loads((FIX / "plan_v3.json").read_text(encoding="utf-8"))


def _pauses(eff: dict[str, Any]) -> list[tuple[float, float]]:
    """Stand-in for pauses.json: a pause around every approved shot change (the director cuts in them)."""
    return [(s["start"] - 0.05, s["start"] + 0.3) for s in eff["pro"]["camera"]["shots"][1:]]


def _run(
    eff: dict[str, Any], plan: dict[str, Any], dec: EditDecisions = DECISIONS, **kw: Any
) -> dict[str, Any]:
    args: dict[str, Any] = {
        "srt": SRT, "validation": {"files": ["assets/x.webm"], "skipped_broll": []}, "pauses": _pauses(eff),
        "words": [], "approved_shimmer": json.loads((FIX / "effects-plan_v3.json").read_text())["beauty"]["parameters"],
    }  # fmt: skip
    args.update(kw)
    return {c.name: c for c in check(eff, plan, dec, **args)}


def test_the_approved_edit_follows_every_rule() -> None:
    eff, plan = _approved()
    checks = _run(eff, plan)
    bad = {n: (c.status, c.detail) for n, c in checks.items() if c.status == "FAIL"}
    assert not bad
    assert verdict(list(checks.values())) in ("PASS", "WARN")
    assert checks["B-roll narration-synchronized"].status == "PASS"
    assert checks["virtual cameras"].status == "PASS"


def _cut_hole(plan: dict[str, Any], a: float, b: float) -> None:
    i = next(i for i, k in enumerate(plan["keepRanges"]) if k["start"] < a and b < k["end"])
    k = plan["keepRanges"][i]
    plan["keepRanges"][i : i + 1] = [{"start": k["start"], "end": a}, {"start": b, "end": k["end"]}]


def _broken(change: Any) -> dict[str, Any]:
    eff, plan = _approved()
    eff, plan = copy.deepcopy(eff), copy.deepcopy(plan)
    change(eff, plan)
    return _run(eff, plan)


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("B-roll narration-synchronized", lambda e, p: e["broll"][0].update(source_end=e["broll"][0]["sentence_end"] + 0.4)),
        ("B-roll narration-synchronized", lambda e, p: e["broll"][1].update(source_start=e["broll"][1]["source_start"] + 0.5)),
        ("B-roll narration-synchronized", lambda e, p: e["broll"][0].update(audio="original")),
        ("nothing over effect-free sections", lambda e, p: e["graphics"][0].update(source_start=1.0)),
        ("nothing over effect-free sections", lambda e, p: e["beauty"].update(ranges=[[0.0, 853.0]])),
        ("Shimmer preset and settings", lambda e, p: e["beauty"]["parameters"].update(glow=0.9)),
        ("protected sections kept in full", lambda e, p: _cut_hole(p, 110.0, 111.0)),  # inside card drawing
        ("virtual cameras", lambda e, p: e["pro"]["camera"]["scales"].update(C=1.25)),
        ("virtual cameras", lambda e, p: next(s for s in e["pro"]["camera"]["shots"] if s["reason"].startswith("card drawing")).update(camera="C")),
        ("keyword text (spoken months/years only)", lambda e, p: e["pro"]["keyword_text"]["items"][0].update(word="LOVE")),
        ("info cards placed", lambda e, p: e["graphics"][1].update(x=e["graphics"][1]["x"] - 40)),
        ("final delivery 1080p from the original", lambda e, p: e.update(height=720)),
    ],
)  # fmt: skip
def test_each_broken_rule_fails(name: str, change: Any) -> None:
    assert _broken(change)[name].status == "FAIL"


def test_a_kept_retake_and_a_skipped_clip_are_reported() -> None:
    eff, plan = _approved()
    keep = plan["keepRanges"][3]
    dec = EditDecisions.model_validate(
        {**DECISIONS.model_dump(), "retakes": [{"start": keep["start"] + 1, "end": keep["start"] + 2}]}
    )
    checks = _run(eff, plan, dec, validation={"files": ["a"], "skipped_broll": ["m: unclear sentence end"]})
    assert checks["retakes removed (last take kept)"].status == "FAIL"
    assert checks["B-roll moments placed"].status == "WARN"


def test_subtitles_must_cover_the_kept_reading() -> None:
    eff, plan = _approved()
    r0 = eff["beauty"]["ranges"][0][0]
    words = [(f"w{i}", r0 + 1 + i, r0 + 1.4 + i) for i in range(10)]
    assert _run(eff, plan, words=words)["subtitles"].status == "WARN"  # 3 of 10 words in the cues
    unordered = "1\n00:00:05,000 --> 00:00:06,000\na\n\n2\n00:00:01,000 --> 00:00:02,000\nb\n"
    assert _run(eff, plan, srt=unordered)["subtitles"].status == "FAIL"


def test_with_silence_removal_off_only_retakes_may_be_cut() -> None:
    eff, plan = _approved()  # the approved edit trims pauses
    off = _run(eff, plan, validation={"files": ["a"], "skipped_broll": [], "silence_removal": "off"})
    assert off["only confirmed retakes removed"].status == "FAIL"
    uncut = {**plan, "keepRanges": [{"start": 0.0, "end": eff["timeline"]["source_duration"]}]}
    ok = _run(eff, uncut, validation={"files": ["a"], "skipped_broll": [], "silence_removal": "off"})
    assert ok["only confirmed retakes removed"].status == "PASS"
    # a package that does not record the policy (before Dec 2026), or with removal switched on: visible
    for validation in (
        {"files": ["a"], "skipped_broll": []},
        {"files": ["a"], "skipped_broll": [], "silence_removal": "on"},
    ):
        assert _run(eff, plan, validation=validation)["only confirmed retakes removed"].status == "WARN"


def test_b_roll_over_card_handling_fails() -> None:
    eff, plan = _approved()
    a, b = DECISIONS.card_drawing[0].start, DECISIONS.card_drawing[0].end
    eff["broll"][0].update(source_start=a + 1, source_end=min(b, a + 4))
    assert _run(eff, plan)["B-roll never covers card drawing/handling"].status == "FAIL"


# ---- card-drawing gate (owner decision Dec 31, 2026) --------------------------------------------------
def test_unverified_card_drawing_is_a_warn_note_when_no_overlays_are_placed() -> None:
    eff, plan = copy.deepcopy(_approved()[0]), _approved()[1]
    eff["broll"], eff["graphics"] = [], [g for g in eff["graphics"] if g["type"] != "info_card"]
    dec = DECISIONS.model_copy(update={"card_drawing_status": "unverified"})
    skipped = [f"{b.moment}: overlays disabled" for b in dec.broll]
    checks = _run(
        eff,
        plan,
        dec,
        validation={
            "files": ["assets/x.webm"],
            "skipped_broll": skipped,
            "skipped_cards": ["x"] * len(dec.cards),
            "overlays": "off: card-drawing timing unverified",
        },
    )
    gate = checks["card-drawing timing confirmed"]
    assert gate.status == "WARN" and "overlays disabled: card-drawing timing unverified" in gate.detail
    assert checks["info cards placed"].status == "PASS"  # none expected while unverified
    assert not [n for n, c in checks.items() if c.status == "FAIL"]
    # overlays placed although the timing is unverified: a broken rule
    eff2, _ = _approved()
    assert _run(eff2, plan, dec)["card-drawing timing confirmed"].status == "FAIL"


def test_confirmed_card_drawing_and_cards_over_it() -> None:
    eff, plan = _approved()
    checks = _run(eff, plan)
    assert checks["card-drawing timing confirmed"].status == "PASS"
    # the approved package predates the rule: two cards over card-display spans are a WARN ...
    assert checks["info cards never during card drawing"].status == "WARN"
    assert "before the rule" in checks["info cards never during card drawing"].detail
    # ... and a FAIL for a package whose builder keeps cards off card drawing (assets-job)
    enforced = _run(
        eff, plan, validation={"files": [], "skipped_broll": [], "cards_clear_of_card_drawing": True}
    )
    assert enforced["info cards never during card drawing"].status == "FAIL"
