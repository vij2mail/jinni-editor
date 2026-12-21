# ruff: noqa: E501  (effects-plan dict literals and fixtures read best on one line)
"""Gemini golden check of the whole plan builder on the real words and audio.

Needs SHREE_GOLDEN_DIR (see test_align_golden.py) with ``asr.json``, ``whisper.json`` and
``normalised.wav`` (shree_media.audio normalised 16 kHz analysis audio). The LLM decisions are
taken from the approved package, so this checks the code's rules, not the model's choices.
Measured when written: 19/19 keep ranges within 1 frame, 8/8 B-roll (5 exact, 3 within 4 frames
of hand-rounded ends), camera share A 0.566 / B 0.290 / C 0.144 (approved 0.564 / 0.289 / 0.147),
same three keyword texts. The director port gave a byte-identical pro block and EDL to the
laptop's tools/pro/director.py on the same inputs.
"""

import json
import os
from pathlib import Path

import pytest
from shree_contracts import AsrTranscript, EditDecisions, Sections
from shree_contracts.analysis import FrameSection, SectionKind
from shree_media import load_wav
from shree_media.align import align
from shree_media.plan.build import Inputs, build

GOLDEN = os.environ.get("SHREE_GOLDEN_DIR")
pytestmark = [pytest.mark.golden, pytest.mark.skipif(not GOLDEN, reason="SHREE_GOLDEN_DIR not set")]
ROOT = Path(__file__).parents[2]
VID = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "165293e3c1851046c196989bd035b0ba7dc0de12c347a056355236a028fb86c3"
FIX = ROOT / f"contracts/tests/fixtures/{VID}"
EDGES = [0, 264, 340, 475, 25591, 25652]


def _pauses(name: str) -> list[tuple[float, float]]:
    return [
        (p["start"], p["end"])
        for p in json.loads((ROOT / "media/tests/fixtures" / name).read_text())["pauses"]
    ]


def test_gemini_plan_matches_the_approved_edit() -> None:
    g = Path(str(GOLDEN))
    ap = json.loads((FIX / "effects-plan_v3.json").read_text(encoding="utf-8"))
    pro_ap = json.loads((FIX / "effects-plan_pro.json").read_text(encoding="utf-8"))["pro"]
    gold_keeps = [
        (k["start"], k["end"]) for k in json.loads((FIX / "plan_v3.json").read_text())["keepRanges"]
    ]
    asr = AsrTranscript.model_validate_json((g / "asr.json").read_text(encoding="utf-8"))
    wh = AsrTranscript.model_validate_json((g / "whisper.json").read_text(encoding="utf-8"))
    pauses = _pauses("gemini_pauses.json")
    words = align(asr, wh, pauses, duration=855.067)
    x16, _ = load_wav(g / "normalised.wav")
    cards = [x for x in ap["graphics"] if x["type"] == "info_card"]
    dec = EditDecisions(
        videoId=VID, sourceSha256=SHA, reading="Mithun (Gemini) 2027",
        card_drawing=[{"start": s["start"], "end": s["end"], "reason": "card drawing"}
                      for s in ap["protected_sections"] if "card" in s["label"]],
        cards=[{"start": c["source_start"], "title": c["text"]["title"], "lines": c["text"]["lines"],
                "duration": c["duration"]} for c in cards],
        broll=[{"phrase_start": b["source_start"], "sentence_end": b["sentence_end"], "phrase": b["phrase"],
                "emotion": b["emotion"], "moment": b["moment"], "clip": b["library_file"], "clip_duration": 12.0}
               for b in ap["broll"]],
        sign_panel={"start": 106.6, "title": "MITHUN • GEMINI", "subtitle": "2027 • Yearly Reading", "sign": "gemini"},
        subscribe_at=834.4,
    )  # fmt: skip
    sections = Sections(
        videoId=VID, sourceSha256=SHA, fps=30, total_frames=EDGES[-1],
        sections=[FrameSection(kind=k, start_frame=a, end_frame=b)
                  for k, a, b in zip(SectionKind, EDGES[:-1], EDGES[1:], strict=True)],
    )  # fmt: skip
    sizes = {c["text"]["title"]: (c["width"], c["height"]) for c in cards}
    ed = build(
        Inputs(
            video_id=VID, source_sha256=SHA, source_file="gemini.mov", fps=30.0, width=1920, height=1080,
            duration=855.066667, sections=sections, trim_pauses=_pauses("gemini_trim_pauses.json"),
            pauses=pauses, words=words, decisions=dec, beauty_preset={"name": "Shimmer", **ap["beauty"]["parameters"]},
            pro_preset=json.loads((ROOT / "media/shree_media/data/preset_pro.json").read_text()),
            speech_16k=x16, asset_prefix="ge",
        ),
        card_size=lambda t: sizes[t.title],
        keyword_size=lambda w, p, s: (200, 134),
    )  # fmt: skip

    keeps = [(k.start, k.end) for k in ed.plan.keepRanges]
    assert (
        max(max(abs(a - c), abs(b - d)) for (a, b), (c, d) in zip(keeps, gold_keeps, strict=True)) * 30
        <= 1.01
    )
    assert ed.skipped == []
    for ours, b in zip(ed.effects.broll, ap["broll"], strict=True):
        assert ours.source_start == b["source_start"] and abs(ours.source_end - b["source_end"]) <= 5 / 30
    pro = ed.effects.pro
    assert pro is not None
    for cam, share in pro_ap["camera"]["share"].items():
        assert abs(pro.camera.share[cam] - share) <= 0.02
    assert [(k.pre, k.word) for k in pro.keyword_text.items] == [
        (k["pre"], k["word"]) for k in pro_ap["keyword_text"]["items"]
    ]
    assert abs(len(pro.camera.shots) - len(pro_ap["camera"]["shots"])) <= 3
    assert 300 <= ed.srt.count(" --> ") <= 360  # approved: 324 cues
