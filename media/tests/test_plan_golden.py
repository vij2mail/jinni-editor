# ruff: noqa: E501  (effects-plan dict literals and fixtures read best on one line)
"""Golden check of the whole plan builder on the real words and audio (Gemini and Cancer).

Needs the golden package (SHREE_GOLDEN_ROOT, see shree_evals.golden). The LLM decisions are taken
from the approved packages, so this checks the code's rules, not the model's choices.
Measured when written:
* Gemini: 19/19 keep ranges within 1 frame, 8/8 B-roll (5 exact, 3 within 4 frames of hand-rounded
  ends), camera share A 0.566 / B 0.290 / C 0.144 (approved 0.564 / 0.289 / 0.147), same three
  keyword texts. The director port gave a byte-identical pro block and EDL to the laptop's
  tools/pro/director.py on the same inputs.
* Cancer: 27/27 keep ranges within 1 frame (incl. the confirmed retake 94.75-99.65 s), 8/8 B-roll,
  10/10 cards. B-roll clips are capped at the length of the approved clip files (6 s; one 5 s).
"""

import json
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import AsrTranscript, EditDecisions, Sections
from shree_contracts.analysis import FrameSection, SectionKind
from shree_evals import golden as gold
from shree_media import load_wav
from shree_media.align import align
from shree_media.plan.build import Inputs, build
from shree_media.probe import probe

pytestmark = [pytest.mark.golden, pytest.mark.skipif(gold.root() is None, reason="SHREE_GOLDEN_ROOT not set")]
ROOT = Path(__file__).parents[2]

VIDEOS: dict[str, dict[str, Any]] = {
    gold.GEMINI: {"sha": "165293e3c1851046c196989bd035b0ba7dc0de12c347a056355236a028fb86c3", "prefix": "ge",
               "edges": [0, 264, 340, 475, 25591, 25652], "duration": 855.066667, "pauses": "gemini",
               "retakes": [], "reading": "Mithun (Gemini) 2027", "panel": ("MITHUN • GEMINI", "gemini")},
    gold.CANCER: {"sha": "191b1f584e15524ad2acbf4d1d5ee149d26bf751217fcf863933d8034c29ac3f", "prefix": "ca",
               "edges": [0, 264, 340, 475, 26023, 26082], "duration": 869.4, "pauses": "cancer",
               "retakes": [{"start": 94.75, "end": 99.65, "reason": "confirmed retake (last take kept)"}],
               "reading": "Kark (Cancer) 2027", "panel": ("KARK • CANCER", "cancer")},
}  # fmt: skip


def _pauses(name: str) -> list[tuple[float, float]]:
    return [
        (p["start"], p["end"])
        for p in json.loads((ROOT / "media/tests/fixtures" / name).read_text(encoding="utf-8"))["pauses"]
    ]


def _build(vid: str) -> tuple[Any, dict[str, Any]]:
    v = VIDEOS[vid]
    fix = ROOT / f"contracts/tests/fixtures/{vid}"
    ap = json.loads((fix / "effects-plan_v3.json").read_text(encoding="utf-8"))
    asr = AsrTranscript.model_validate_json(gold.golden_file(vid, "asr.json").read_text(encoding="utf-8"))
    wh = AsrTranscript.model_validate_json(gold.golden_file(vid, "whisper.json").read_text(encoding="utf-8"))
    pauses = _pauses(f"{v['pauses']}_pauses.json")
    words = align(asr, wh, pauses, duration=v["duration"])
    x16, _ = load_wav(gold.golden_file(vid, "normalised.wav"))
    cards = [x for x in ap["graphics"] if x["type"] == "info_card"]
    panel = next(x for x in ap["graphics"] if x["type"] == "sun_sign_panel")
    sub = next(x for x in ap["graphics"] if x["type"] == "subscribe_button")
    dec = EditDecisions(
        videoId=vid, sourceSha256=v["sha"], reading=v["reading"], retakes=v["retakes"],
        card_drawing=[{"start": s["start"], "end": s["end"], "reason": "card drawing"}
                      for s in ap["protected_sections"] if "card" in s["label"]],
        cards=[{"start": c["source_start"], "title": c["text"]["title"], "lines": c["text"]["lines"],
                "duration": c["duration"]} for c in cards],
        broll=[{"phrase_start": b["source_start"], "sentence_end": b["sentence_end"], "phrase": b["phrase"],
                "emotion": b["emotion"], "moment": b["moment"], "clip": b["library_file"],
                "clip_duration": probe(gold.golden_file(vid, b["file"])).duration}
               for b in ap["broll"]],
        sign_panel={"start": panel["source_start"], "title": v["panel"][0], "subtitle": "2027", "sign": v["panel"][1]},
        subscribe_at=sub["source_start"],
    )  # fmt: skip
    edges = v["edges"]
    sections = Sections(
        videoId=vid, sourceSha256=v["sha"], fps=30, total_frames=edges[-1],
        sections=[FrameSection(kind=k, start_frame=a, end_frame=b)
                  for k, a, b in zip(SectionKind, edges[:-1], edges[1:], strict=True)],
    )  # fmt: skip
    sizes = {c["text"]["title"]: (c["width"], c["height"]) for c in cards}
    ed = build(
        Inputs(
            video_id=vid, source_sha256=v["sha"], source_file=f"{vid}.mov", fps=30.0, width=1920, height=1080,
            duration=v["duration"], sections=sections, trim_pauses=_pauses(f"{v['pauses']}_trim_pauses.json"),
            pauses=pauses, words=words, decisions=dec, beauty_preset={"name": "Shimmer", **ap["beauty"]["parameters"]},
            pro_preset=json.loads((ROOT / "media/shree_media/data/preset_pro.json").read_text(encoding="utf-8")),
            speech_16k=x16, asset_prefix=v["prefix"],
        ),
        card_size=lambda t: sizes[t.title],
        keyword_size=lambda w, p, s: (200, 134),
    )  # fmt: skip
    return ed, ap


@pytest.mark.parametrize("vid", VIDEOS)
def test_plan_matches_the_approved_edit(vid: str) -> None:
    ed, ap = _build(vid)
    fix = ROOT / f"contracts/tests/fixtures/{vid}"
    gold_keeps = [
        (k["start"], k["end"])
        for k in json.loads((fix / "plan_v3.json").read_text(encoding="utf-8"))["keepRanges"]
    ]
    keeps = [(k.start, k.end) for k in ed.plan.keepRanges]
    assert len(keeps) == len(gold_keeps)
    assert (
        max(max(abs(a - c), abs(b - d)) for (a, b), (c, d) in zip(keeps, gold_keeps, strict=True)) * 30
        <= 1.01
    )
    assert ed.skipped == []
    for ours, b in zip(ed.effects.broll, ap["broll"], strict=True):
        assert ours.source_start == b["source_start"] and abs(ours.source_end - b["source_end"]) <= 5 / 30
        assert ours.source_end <= ours.sentence_end
    cards = [g for g in ed.effects.graphics if g.type == "info_card"]
    for ours, c in zip(cards, [g for g in ap["graphics"] if g["type"] == "info_card"], strict=True):
        assert (ours.x, ours.y, ours.duration) == (c["x"], c["y"], c["duration"])
        assert abs(ours.source_start - c["source_start"]) <= 1 / 30 + 1e-6  # frame-snapped (approved: 298.95)
    assert [tuple(r) for r in ed.effects.beauty.ranges] == [tuple(r) for r in ap["beauty"]["ranges"]]
    assert 300 <= ed.srt.count(" --> ") <= 400


def test_gemini_director_matches_the_approved_pro_plan() -> None:
    ed, _ = _build(gold.GEMINI)
    pro_ap = json.loads(
        (ROOT / f"contracts/tests/fixtures/{gold.GEMINI}/effects-plan_pro.json").read_text(encoding="utf-8")
    )["pro"]
    pro = ed.effects.pro
    assert pro is not None
    for cam, share in pro_ap["camera"]["share"].items():
        assert abs(pro.camera.share[cam] - share) <= 0.02
    assert [(k.pre, k.word) for k in pro.keyword_text.items] == [
        (k["pre"], k["word"]) for k in pro_ap["keyword_text"]["items"]
    ]
    assert abs(len(pro.camera.shots) - len(pro_ap["camera"]["shots"])) <= 3


@pytest.mark.parametrize("vid", VIDEOS)
def test_cut_from_the_golden_proxy_audio_matches_the_approved_cut(vid: str) -> None:
    """Strict regression on identical inputs, end to end: the golden plain.wav is the proxy's audio
    (from which the approved cut was made). Trim pauses re-detected on it, through the cut rules, must
    give the approved keep ranges: same count, every edge within 1 frame. Original-audio differences on
    DEV runs are handled only by reviewed entries in evals/accepted_differences/ (never read here)."""
    from shree_media.pauses import detect_pauses
    from shree_media.plan import cut

    v = VIDEOS[vid]
    fix = ROOT / f"contracts/tests/fixtures/{vid}"
    ap = json.loads((fix / "effects-plan_v3.json").read_text(encoding="utf-8"))
    approved = [
        (k["start"], k["end"])
        for k in json.loads((fix / "plan_v3.json").read_text(encoding="utf-8"))["keepRanges"]
    ]
    trim = detect_pauses(
        gold.golden_file(vid, "plain.wav"),
        noise_db=cut.TRIM_NOISE_DB,
        min_duration=cut.TRIM_MIN_PAUSE_S,
        duration=v["duration"],
    )
    edges = v["edges"]
    protected = [
        (0.0, edges[3] / 30),
        (edges[4] / 30, round(v["duration"], 6)),
        *[(s["start"], s["end"]) for s in ap["protected_sections"] if "card" in s["label"]],
    ]
    keeps = cut.keep_ranges(
        v["duration"], 30.0, cut.removals(trim, protected, [(r["start"], r["end"]) for r in v["retakes"]])
    )
    assert len(keeps) == len(approved)
    worst = max(max(abs(a - c), abs(b - d)) for (a, b), (c, d) in zip(keeps, approved, strict=True)) * 30
    assert worst <= 1.01, worst
