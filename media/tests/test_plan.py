# ruff: noqa: E501  (effects-plan dict literals and fixtures read best on one line)
"""Plan builder (M1-09): keep ranges, narration-synced B-roll, graphics placement, director, SRT.

The rules are checked against the approved Gemini v3/pro package (contracts/tests/fixtures) using
numbers-only fixtures (pause lists); words and audio here are synthetic. The full run on the real
words and audio is in test_plan_golden.py.
"""

import json
import re
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest
from shree_contracts import EditDecisions, EffectsPlan, Sections, Words
from shree_contracts.analysis import FrameSection, SectionKind, Word, WordSource
from shree_contracts.decisions import BrollDecision, CardDecision, PanelDecision
from shree_media.plan import cut, place
from shree_media.plan.build import Inputs, build
from shree_media.plan.director import direct
from shree_media.plan.subtitles import build_srt
from shree_media.plan.timing import edited_duration, snap, snap_down, to_edit

ROOT = Path(__file__).parents[2]
VID = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "165293e3c1851046c196989bd035b0ba7dc0de12c347a056355236a028fb86c3"
FIX = ROOT / f"contracts/tests/fixtures/{VID}"
FPS = 30.0
DURATION = 855.066667
EDGES = [0, 264, 340, 475, 25591, 25652]  # frame-exact sections of the Gemini recording (M1-06)


def _pauses(name: str) -> list[tuple[float, float]]:
    d = json.loads((ROOT / "media/tests/fixtures" / name).read_text(encoding="utf-8"))
    return [(p["start"], p["end"]) for p in d["pauses"]]


@pytest.fixture(scope="module")
def approved() -> dict:
    return json.loads((FIX / "effects-plan_v3.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def approved_keeps() -> list[tuple[float, float]]:
    plan = json.loads((FIX / "plan_v3.json").read_text(encoding="utf-8"))
    return [(k["start"], k["end"]) for k in plan["keepRanges"]]


def _protected(approved: dict) -> list[tuple[float, float]]:
    drawing = [(s["start"], s["end"]) for s in approved["protected_sections"] if "card" in s["label"]]
    return [(0.0, EDGES[3] / FPS), (EDGES[4] / FPS, DURATION), *drawing]


def _word(text: str, s: float, e: float) -> Word:
    return Word(text=text, start=s, end=e, source=WordSource.WHISPER)


def _synthetic_words(pauses: list[tuple[float, float]], start: float, end: float) -> Words:
    """One word every 0.3 s of speech between the pauses, with a year and a month spoken."""
    ws: list[Word] = []
    t, k = start, 0
    for a, b in [*sorted(pauses), (end, end)]:
        while t + 0.25 <= min(a, end):
            text = {40: "2027", 400: "अगस्त", 800: "जनवरी"}.get(k, f"w{k}")
            pre = {400: "After", 800: "Till"}.get(k)
            if pre:
                ws.append(_word(pre, t, t + 0.12))
                t += 0.13
            ws.append(_word(text, t, t + 0.25))
            t, k = t + 0.3, k + 1
        t = max(t, b)
        if t >= end:
            break
    return Words(videoId=VID, sourceSha256=SHA, asr="synthetic", aligner="synthetic", words=ws)


# ---------- timing ----------


def test_snapping_and_edit_time() -> None:
    assert snap(1.01, 30) == 1.0 and snap_down(1.0499, 30) == 1.0333
    keeps = [(0.0, 2.0), (3.0, 5.0)]
    assert to_edit(1.0, keeps) == 1.0 and to_edit(4.0, keeps) == 3.0 and to_edit(2.5, keeps) is None
    assert edited_duration(keeps) == 4.0


# ---------- keep ranges ----------


def test_pause_trim_reproduces_the_approved_gemini_cut(approved: dict, approved_keeps: list) -> None:
    cuts = cut.removals(_pauses("gemini_trim_pauses.json"), _protected(approved), [])
    keeps = cut.keep_ranges(DURATION, FPS, cuts)
    assert len(keeps) == len(approved_keeps) == 19
    worst = max(max(abs(a - c), abs(b - d)) for (a, b), (c, d) in zip(keeps, approved_keeps, strict=True))
    assert worst * FPS <= 1.01  # every boundary within one frame


def test_protected_sections_and_retakes() -> None:
    protected = [(0.0, 10.0)]
    cuts = cut.removals([(5.0, 7.0), (20.0, 22.0), (30.0, 30.5)], protected, [(40.0, 45.0)])
    assert cuts == [(20.3, 21.7), (40.0, 45.0)]  # 30.0-30.5 too short; 5-7 protected
    with pytest.raises(ValueError, match="protected"):
        cut.removals([], protected, [(9.0, 12.0)])
    keeps = cut.keep_ranges(60.0, FPS, cuts)
    assert keeps[0] == (0.0, 20.3) and keeps[-1] == (45.0, 60.0)


# ---------- B-roll ----------


def test_broll_ends_with_the_sentence(approved: dict, approved_keeps: list) -> None:
    breaks = [(a, b) for a, b in _pauses("gemini_pauses.json") if b - a >= 0.25]
    words = [_word("मुझे", 338.71, 338.9)]  # word boundary used when no pause follows
    dec = [
        BrollDecision(phrase_start=b["source_start"], sentence_end=b["sentence_end"], phrase=b["phrase"],
                      emotion=b["emotion"], moment=b["moment"], clip=b["library_file"], clip_duration=12.0)
        for b in approved["broll"]
    ]  # fmt: skip
    placed, skipped = place.place_broll(
        dec, breaks, words, approved_keeps, FPS, file_of=lambda n, d: f"b{n}.mp4"
    )
    assert skipped == [] and len(placed) == len(approved["broll"])
    for ours, ap in zip(placed, approved["broll"], strict=True):
        assert ours.source_start == ap["source_start"]
        assert ours.source_end <= ours.sentence_end  # never past the sentence
        assert abs(ours.source_end - ap["source_end"]) <= 5 / FPS  # approved ends were hand-rounded
    # a clip never longer than its file, and one with no boundary near the given end is skipped
    short = BrollDecision(
        phrase_start=201.3, sentence_end=205.4, emotion="Love", moment="m", clip="c", clip_duration=3.0
    )
    unclear = BrollDecision(
        phrase_start=600.0, sentence_end=601.0, emotion="Love", moment="u", clip="c", clip_duration=9.0
    )
    placed, skipped = place.place_broll(
        [short, unclear], breaks, [], approved_keeps, FPS, file_of=lambda n, d: "x"
    )
    assert placed[0].duration == 3.0 and skipped == ["u: unclear sentence end near 601.0 s"]


def test_broll_under_two_seconds_is_skipped() -> None:
    keeps = [(0.0, 100.0)]
    d = BrollDecision(
        phrase_start=10.0, sentence_end=11.5, emotion="Love", moment="m", clip="c", clip_duration=9.0
    )
    placed, skipped = place.place_broll([d], [(11.5, 12.0)], [], keeps, FPS, file_of=lambda n, d: "x")
    assert placed == [] and "only 1.50 s" in skipped[0]


def test_broll_never_covers_card_handling() -> None:
    keeps = [(0.0, 100.0)]
    d = BrollDecision(
        phrase_start=10.0, sentence_end=14.0, emotion="Love", moment="m", clip="c", clip_duration=9.0
    )
    breaks = [(14.0, 14.5)]
    placed, skipped = place.place_broll(
        [d], breaks, [], keeps, FPS, file_of=lambda n, d: "x", avoid=[(12.0, 20.0)]
    )
    assert placed == [] and "card drawing/handling" in skipped[0]
    placed, _ = place.place_broll([d], breaks, [], keeps, FPS, file_of=lambda n, d: "x", avoid=[(14.5, 20.0)])
    assert len(placed) == 1


# ---------- graphics ----------


def test_cards_panel_and_subscribe_positions(approved: dict, approved_keeps: list) -> None:
    cards = [g for g in approved["graphics"] if g["type"] == "info_card"]
    sizes = {g["text"]["title"]: (g["width"], g["height"]) for g in cards}
    dec = [
        CardDecision(
            start=g["source_start"],
            title=g["text"]["title"],
            lines=g["text"]["lines"],
            duration=g["duration"],
        )
        for g in cards
    ]
    placed = place.place_cards(dec, approved_keeps, FPS, "ge", lambda t: sizes[t.title])
    for ours, ap in zip(placed, cards, strict=True):
        assert (ours.x, ours.y, ours.width, ours.height) == (ap["x"], ap["y"], ap["width"], ap["height"])
        assert ours.duration == ap["duration"] and ours.source_start == ap["source_start"]
        assert ours.edit_start == pytest.approx(ap["edit_start"], abs=0.04)
    panel = place.place_panel(
        PanelDecision(start=106.6, title="MITHUN", sign="gemini"), approved_keeps, FPS, "ge"
    )
    assert (panel.x, panel.y, panel.duration) == (1420, 200, 8.5)
    sub = place.place_subscribe(834.4, approved_keeps, FPS)
    assert (sub.x, sub.y, sub.duration) == (30, 900, 9.5)


# ---------- director ----------


def test_director_matches_the_approved_pro_preset(approved: dict) -> None:
    pauses = _pauses("gemini_pauses.json")
    words = _synthetic_words(pauses, EDGES[3] / FPS, EDGES[4] / FPS)
    preset = json.loads((ROOT / "media/shree_media/data/preset_pro.json").read_text(encoding="utf-8"))
    rng = np.random.default_rng(1)
    audio = (rng.standard_normal(int(DURATION * 16000)) * 0.05).astype(np.float32)
    wl = [{"t": w.text, "s": w.start, "e": w.end} for w in words.words]
    pro, rows = direct(approved, preset, pauses, wl, audio, 16000)
    shots = pro["camera"]["shots"]
    r0 = approved["beauty"]["ranges"][0][0]
    assert shots[0]["camera"] == "A" and shots[0]["end"] - r0 >= 25 - 0.5  # greeting stays wide
    assert abs(sum(pro["camera"]["share"].values()) - 1) < 0.01
    for a, b in pairwise(shots):
        assert b["start"] == a["end"]
    drawing = [(s["start"], s["end"]) for s in approved["protected_sections"] if "card" in s["label"]]
    for s in shots:  # card drawing stays wide
        if any(s["start"] < y and x < s["end"] for x, y in drawing):
            assert s["camera"] == "A"
    kw = pro["keyword_text"]["items"]
    assert [k["word"] for k in kw] == ["2027", "AUGUST", "JANUARY"]
    assert kw[1]["pre"] == "After"
    busy = [(g["source_start"], g["source_end"]) for g in approved["graphics"]]
    busy += [(b["source_start"], b["source_end"]) for b in approved["broll"]]
    for k in kw:
        assert not any(
            k["source_start"] < y and x < k["source_end"] for x, y in busy
        )  # never over a card or B-roll
    assert len(rows) == len(shots)


# ---------- subtitles ----------


def test_srt_single_line_cues_on_the_cut() -> None:
    ws = [_word(f"w{k}", 1.0 + 0.4 * k, 1.3 + 0.4 * k) for k in range(30)]
    words = Words(videoId=VID, sourceSha256=SHA, asr="s", aligner="s", words=ws)
    srt = build_srt(words, [(0.0, 5.0), (6.0, 20.0)], (0.0, 20.0))
    cues = srt.strip().split("\n\n")
    assert all(len(c.split("\n")) == 3 for c in cues)
    for c in cues:
        text = c.split("\n")[2]
        assert len(text.split()) <= 9 and len(text) <= 48
    assert "w12" not in srt  # 5.8 s was cut out
    times = re.findall(r"(\d\d):(\d\d):(\d\d),(\d{3}) --> ", srt)
    starts = [int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000 for h, m, s, ms in times]
    assert starts == sorted(starts) and max(starts) < 19.0  # edit time


# ---------- end to end ----------


def test_build_produces_valid_plan_effects_edl_and_srt(approved: dict) -> None:
    pauses = _pauses("gemini_pauses.json")
    words = _synthetic_words(pauses, EDGES[3] / FPS, EDGES[4] / FPS)
    sections = Sections(
        videoId=VID, sourceSha256=SHA, fps=30, total_frames=EDGES[-1],
        sections=[FrameSection(kind=k, start_frame=a, end_frame=b) for k, a, b in zip(SectionKind, EDGES[:-1], EDGES[1:], strict=True)],
    )  # fmt: skip
    cards = [g for g in approved["graphics"] if g["type"] == "info_card"]
    dec = EditDecisions(
        videoId=VID, sourceSha256=SHA, reading="Gemini 2027",
        card_drawing=[{"start": s["start"], "end": s["end"], "reason": "card drawing"}
                      for s in approved["protected_sections"] if "card" in s["label"]],
        cards=[{"start": g["source_start"], "title": g["text"]["title"], "lines": g["text"]["lines"]} for g in cards],
        broll=[{"phrase_start": b["source_start"], "sentence_end": b["sentence_end"], "emotion": b["emotion"],
                "moment": b["moment"], "clip": b["library_file"], "clip_duration": 12.0} for b in approved["broll"]],
        sign_panel={"start": 106.6, "title": "MITHUN • GEMINI", "subtitle": "2027", "sign": "gemini"},
        subscribe_at=834.4,
    )  # fmt: skip
    inp = Inputs(
        video_id=VID, source_sha256=SHA, source_file="gemini.mov", fps=FPS, width=1920, height=1080,
        duration=DURATION, sections=sections, trim_pauses=_pauses("gemini_trim_pauses.json"), pauses=pauses,
        words=words, decisions=dec, beauty_preset={"name": "Shimmer", **approved["beauty"]["parameters"]},
        pro_preset=json.loads((ROOT / "media/shree_media/data/preset_pro.json").read_text(encoding="utf-8")),
        speech_16k=np.full(int(DURATION * 16000), 0.02, np.float32), asset_prefix="ge",
    )  # fmt: skip
    ed = build(inp, card_size=lambda t: (600, 400), keyword_size=lambda w, p, s: (200, 130))
    EffectsPlan.model_validate(json.loads(ed.effects.model_dump_json()))  # round-trips through the contract
    assert len(ed.plan.keepRanges) == 19
    assert [tuple(r) for r in ed.effects.beauty.ranges] == [
        (15.8333, 853.0)
    ]  # reading start .. end card - 1 frame
    assert [s.label for s in ed.effects.effects_free_sections][-1].startswith("THANK YOU")
    assert ed.effects.pro is not None and len(ed.edl.rows) == len(ed.effects.pro.camera.shots)
    assert ed.srt.startswith("1\n00:00:")
    assert len(ed.effects.broll) == 8 and ed.skipped == []


def test_sentences_end_at_long_pauses() -> None:
    from shree_media.plan.sentences import build_sentences

    ws = [_word("a", 0.0, 0.3), _word("b", 0.35, 0.6), _word("c", 1.0, 1.2), _word("d", 1.22, 1.4)]
    words = Words(videoId=VID, sourceSha256=SHA, asr="s", aligner="s", words=ws)
    s = build_sentences(words, [(0.62, 0.95), (1.2, 1.21)])
    assert [x.text for x in s.sentences] == ["a b", "c d"] and s.sentences[0].end == 0.62
