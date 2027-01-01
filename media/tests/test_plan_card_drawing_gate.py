# ruff: noqa: E501
"""Card-drawing gate in the plan builder (owner decision Dec 31, 2026): B-roll and info cards only where the
card-drawing timing is confirmed; unverified = none anywhere, noted; confirmed = never over a span.

Built on the approved Gemini package (contracts/tests/fixtures) like test_plan.py's end-to-end build.
"""

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from shree_contracts import EditDecisions, Sections, Words
from shree_contracts.analysis import FrameSection, SectionKind, Word, WordSource
from shree_media.plan.build import OVERLAYS_OFF, Edit, Inputs, build

ROOT = Path(__file__).parents[2]
VID = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "165293e3c1851046c196989bd035b0ba7dc0de12c347a056355236a028fb86c3"
FIX = ROOT / f"contracts/tests/fixtures/{VID}"
FPS = 30.0
DURATION = 855.066667
EDGES = [0, 264, 340, 475, 25591, 25652]


@pytest.fixture(scope="module")
def approved() -> dict[str, Any]:
    return json.loads((FIX / "effects-plan_v3.json").read_text(encoding="utf-8"))


def _pauses(name: str) -> list[tuple[float, float]]:
    d = json.loads((ROOT / "media/tests/fixtures" / name).read_text(encoding="utf-8"))
    return [(p["start"], p["end"]) for p in d["pauses"]]


def _words(pauses: list[tuple[float, float]], start: float, end: float) -> Words:
    ws, t, n = [], start + 0.2, 0
    for a, b in [*pauses, (end, end)]:
        while t + 0.25 < min(a, end):
            ws.append(
                Word(text=f"w{n}", start=round(t, 3), end=round(t + 0.25, 3), source=WordSource.WHISPER)
            )
            t += 0.3
            n += 1
        t = max(t, b + 0.05)
    return Words(videoId=VID, sourceSha256=SHA, asr="s", aligner="s", words=ws)


def _decisions(approved: dict[str, Any], **over: Any) -> EditDecisions:
    cards = [g for g in approved["graphics"] if g["type"] == "info_card"]
    data = dict(
        videoId=VID, sourceSha256=SHA, reading="Gemini 2027",
        card_drawing=[{"start": s["start"], "end": s["end"], "reason": "card drawing"}
                      for s in approved["protected_sections"] if "card" in s["label"]],
        cards=[{"start": g["source_start"], "title": g["text"]["title"], "lines": g["text"]["lines"]} for g in cards],
        broll=[{"phrase_start": b["source_start"], "sentence_end": b["sentence_end"], "emotion": b["emotion"],
                "moment": b["moment"], "clip": b["library_file"], "clip_duration": 12.0} for b in approved["broll"]],
        sign_panel={"start": 106.6, "title": "MITHUN • GEMINI", "subtitle": "2027", "sign": "gemini"},
        subscribe_at=834.4,
    )  # fmt: skip
    return EditDecisions.model_validate(data | over)


def _build(approved: dict[str, Any], dec: EditDecisions, **inp: Any) -> Edit:
    pauses = _pauses("gemini_pauses.json")
    sections = Sections(
        videoId=VID, sourceSha256=SHA, fps=30, total_frames=EDGES[-1],
        sections=[FrameSection(kind=k, start_frame=a, end_frame=b) for k, a, b in zip(SectionKind, EDGES[:-1], EDGES[1:], strict=True)],
    )  # fmt: skip
    return build(
        Inputs(
            video_id=VID, source_sha256=SHA, source_file="gemini.mov", fps=FPS, width=1920, height=1080,
            duration=DURATION, sections=sections, trim_pauses=_pauses("gemini_trim_pauses.json"), pauses=pauses,
            words=_words(pauses, EDGES[3] / FPS, EDGES[4] / FPS), decisions=dec,
            beauty_preset={"name": "Shimmer", **approved["beauty"]["parameters"]},
            pro_preset=json.loads((ROOT / "media/shree_media/data/preset_pro.json").read_text(encoding="utf-8")),
            speech_16k=np.full(int(DURATION * 16000), 0.02, np.float32), asset_prefix="ge", **inp,
        ),
        card_size=lambda t: (600, 400), keyword_size=lambda w, p, s: (200, 130),
    )  # fmt: skip


def _overlap(a: float, b: float, spans: list[tuple[float, float]]) -> bool:
    return any(a < e and s < b for s, e in spans)


def test_legacy_reviewed_decisions_build_exactly_as_before(approved: dict[str, Any]) -> None:
    """The default (a reviewed decisions file, no status) and an explicit 'confirmed' give byte-identical
    packages, with no gate note: the golden graph and earlier runs are unchanged."""
    legacy = _build(approved, _decisions(approved))
    explicit = _build(approved, _decisions(approved, card_drawing_status="confirmed"))
    for a, b in ((legacy.effects, explicit.effects), (legacy.plan, explicit.plan)):
        assert a.model_dump_json() == b.model_dump_json()
    assert legacy.srt == explicit.srt and legacy.edl == explicit.edl
    assert OVERLAYS_OFF not in legacy.effects.notes and "disabled" not in legacy.plan.notes
    assert len(legacy.effects.broll) == 8 and legacy.skipped == [] and legacy.skipped_cards == []
    assert legacy.overlays == "on" and not legacy.cards_clear_of_card_drawing
    # the decisions file itself serialises as before (no new keys at their defaults)
    assert "card_drawing_status" not in _decisions(approved).model_dump_json()


def test_unverified_card_drawing_places_no_broll_and_no_cards(approved: dict[str, Any]) -> None:
    dec = _decisions(approved, card_drawing_status="unverified")
    ed = _build(approved, dec, cards_clear_of_card_drawing=True)
    assert ed.effects.broll == []
    assert [g for g in ed.effects.graphics if g.type.value == "info_card"] == []
    kinds = sorted(g.type.value for g in ed.effects.graphics)
    assert kinds == ["subscribe_button", "sun_sign_panel"]  # not affected by the gate
    assert ed.overlays.startswith("off") and "card-drawing timing unverified" in ed.effects.notes
    assert "card-drawing timing unverified" in ed.plan.notes
    assert len(ed.skipped) == len(dec.broll) and all(OVERLAYS_OFF in s for s in ed.skipped)
    assert len(ed.skipped_cards) == len(dec.cards)
    # the cut and the protected card-drawing pauses are the same as with confirmed timing
    assert ed.plan.keepRanges == _build(approved, _decisions(approved)).plan.keepRanges


def test_confirmed_spans_keep_broll_and_cards_clear(approved: dict[str, Any]) -> None:
    dec = _decisions(approved)
    drawing = [(c.start, c.end) for c in dec.card_drawing]
    ed = _build(approved, dec, cards_clear_of_card_drawing=True)
    assert ed.cards_clear_of_card_drawing
    cards = [g for g in ed.effects.graphics if g.type.value == "info_card"]
    assert not any(_overlap(b.source_start, b.source_end, drawing) for b in ed.effects.broll)
    assert not any(_overlap(g.source_start, g.source_end, drawing) for g in cards)
    # the approved package has two cards over card-display spans (from before the rule): skipped, with why
    assert len(cards) + len(ed.skipped_cards) == len(dec.cards) and ed.skipped_cards
    assert all("during card drawing" in s for s in ed.skipped_cards)
    assert "Skipped cards" in ed.effects.notes


def test_a_card_moved_off_the_span_is_placed(approved: dict[str, Any]) -> None:
    dec = _decisions(approved, card_drawing=[{"start": 200.0, "end": 230.0, "reason": "spread"}],
                     cards=[{"start": 225.0, "title": "LOVE", "lines": ["a", "b"]},
                            {"start": 240.0, "title": "WORK", "lines": ["c", "d"]}])  # fmt: skip
    ed = _build(approved, dec, cards_clear_of_card_drawing=True)
    titles = [g.text.title for g in ed.effects.graphics if g.text is not None]
    assert titles == ["WORK"] and "'LOVE'" in ed.skipped_cards[0]
