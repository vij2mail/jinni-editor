# ruff: noqa: E501
"""M3-06 B-roll node (shadow mode): narration-synchronized moments from quotes, an emotion folder and a library
clip; never over the greeting, card handling or protected sections; weak boundaries skipped."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import EditDecisions, JobName, OutputFile, Pauses, Phase, PhaseManifest, Sentences, Words
from shree_contracts.analysis import Pause, Sentence, Word, WordSource
from shree_jobs import library
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.decisions import Decided, DecisionContext
from shree_orchestrator.layout import manifest_uri
from shree_orchestrator.nodes import broll, card_text
from shree_orchestrator.nodes.llm import RecordedLlm, prompt_key
from shree_orchestrator.nodes.score import broll_score
from shree_orchestrator.nodes.shadow import ShadowDecisions, shadow_uri
from shree_orchestrator.nodes.timeline import NodeInput, with_decided

VID = "7836eb1bcdda48f0b6f21f6586be4b3d"
SHA = "c" * 64
IDS = {"videoId": VID, "sourceSha256": SHA}
SCRIPT = [
    ("हेलो टू माय लियोज़ वेलकम टू योर रीडिंग", 1.0),  # 0: greeting
    ("जॉब अगर आप सर्च कर रहे हो तो इस साल जॉब मिल सकती है बहुत अप्रिशिएशन मिलेगा", 0.6),  # 1: a visual phrase
    ("चलिए कार्ड निकालते हैं शफल करते हैं", 5.0),  # 2: card drawing
    ("सिंगल्स के लिए कोई प्रपोज करता दिख रहा है गुलाब के साथ", 0.6),  # 3: a visual phrase
    ("ठीक है", 0.6),  # 4: too short
]
CLIPS = (("broll/Happiness/claude-new-job-good-package-increment.mp4", 5.0),
         ("broll/Love/claude-crush-proposing-with-a-rose.mp4", 6.0),
         ("broll/Love/claude-couple-in-harmony-at-sunset.mp4", 6.042))  # fmt: skip


def node_input(**kw: Any) -> NodeInput:
    words, sentences, pauses, t = [], [], [], 20.0
    for text, pause_after in SCRIPT:
        first = len(words)
        for w in text.split():
            words.append(Word(text=w, start=round(t, 3), end=round(t + 0.35, 3), source=WordSource.WHISPER))
            t += 0.4
        sentences.append(Sentence(start=words[first].start, end=words[-1].end, text=text,
                                  first_word=first, last_word=len(words) - 1))  # fmt: skip
        pauses.append(Pause(start=words[-1].end, end=round(words[-1].end + pause_after, 3)))
        t = words[-1].end + pause_after + 0.05
    ss = sentences
    inp = NodeInput(VID, Words(**IDS, asr="t:1", aligner="t", words=words), Sentences(**IDS, sentences=ss),
                    Pauses(**IDS, pauses=pauses), (15.0, 200.0), card_drawing=((ss[2].start, ss[2].end + 5.0),),
                    sign_panel_start=ss[0].start - 6.0, broll_clips=CLIPS)  # fmt: skip
    return replace(inp, **kw)


def run(moments: list[dict[str, Any]], inp: NodeInput | None = None) -> broll.Proposal:
    inp = inp or node_input()
    return broll.propose(
        inp, RecordedLlm(answers={prompt_key(broll.SYSTEM, broll.prompt(inp)): {"moments": moments}})
    )


JOB = {"sentence": 1, "start_text": "इस साल जॉब मिल", "end_text": "बहुत अप्रिशिएशन मिलेगा", "emotion": "happiness",
       "moment": "job: appreciation", "clip": "broll/Happiness/claude-new-job-good-package-increment.mp4"}  # fmt: skip
LOVE = {"sentence": 3, "start_text": "सिंगल्स के लिए कोई", "end_text": "गुलाब के साथ", "emotion": "Love",
        "moment": "a proposal with a rose", "clip": "broll/Love/claude-crush-proposing-with-a-rose.mp4"}  # fmt: skip


def test_a_moment_starts_with_the_phrase_and_ends_with_its_words() -> None:
    inp, p = node_input(), run([JOB, LOVE])
    ws, ss = inp.words.words, inp.sentences.sentences
    assert p.rejected == []
    b1, b2 = p.broll
    assert (b1.phrase_start, b1.sentence_end) == (ws[ss[1].first_word + 8].start, ws[ss[1].last_word].end)
    assert (b1.emotion, b1.clip, b1.clip_duration) == ("Happiness", JOB["clip"], 5.0)
    assert b1.phrase.startswith("इस साल") and b2.emotion == "Love" and b2.clip == LOVE["clip"]


def test_an_end_beyond_the_sentence_is_moved_back_to_it() -> None:
    inp = node_input()
    p = run([{**JOB, "end_text": "चलिए कार्ड निकालते"}], replace(inp, card_drawing=()))
    ss, ws = inp.sentences.sentences, inp.words.words
    assert p.broll[0].sentence_end == ws[ss[1].last_word].end and any("moved back" in n for n in p.notes)


@pytest.mark.parametrize(
    ("item", "why"),
    [
        ({**JOB, "emotion": "Joy"}, "emotion not one of"),
        ({**JOB, "start_text": "कोई और शब्द"}, "start quote not found"),
        ({**JOB, "start_text": "बहुत अप्रिशिएशन", "end_text": "बहुत अप्रिशिएशन मिलेगा"}, "phrase only"),  # < 2 s
        ({**JOB, "sentence": 0, "start_text": "हेलो टू माय", "end_text": "योर रीडिंग"}, "over the greeting"),
        (
            {**JOB, "sentence": 2, "start_text": "चलिए कार्ड निकालते", "end_text": "शफल करते हैं"},
            "over the card drawing",
        ),
    ],
)
def test_moments_that_break_a_rule_are_rejected(item: dict[str, Any], why: str) -> None:
    p = run([item])
    assert p.broll == [] and why in p.rejected[0]["why"]


def test_protected_sections_and_unclear_timing_are_skipped() -> None:
    inp = node_input()
    ss = inp.sentences.sentences
    p = run([LOVE], replace(inp, reading=(15.0, ss[3].start + 1.0)))  # the end card starts inside it
    assert p.broll == [] and "outside the reading" in p.rejected[0]["why"]
    ws = list(inp.words.words)
    k = ss[3].first_word + 2
    ws[k] = ws[k].model_copy(update={"end": ws[k].start + 2.5})  # one word stretched over skipped speech
    p = run([LOVE], replace(inp, words=inp.words.model_copy(update={"words": ws})))
    assert p.broll == [] and "unclear word timing" in p.rejected[0]["why"]
    # no pause and no next word at the end: unclear end
    gap = list(inp.words.words)
    j = ss[1].last_word + 1
    gap[j] = gap[j].model_copy(update={"start": gap[j].start + 0.3, "end": gap[j].end + 0.3})
    nopause = replace(inp, words=inp.words.model_copy(update={"words": gap}),
                      pauses=inp.pauses.model_copy(update={"pauses": []}), card_drawing=())  # fmt: skip
    p = run([JOB], nopause)
    assert p.broll == [] and "unclear end" in p.rejected[0]["why"]


def test_overlapping_moments_keep_the_first() -> None:
    p = run([JOB, {**JOB, "start_text": "जॉब मिल सकती है"}])
    assert len(p.broll) == 1 and "overlaps another moment" in p.rejected[0]["why"]


def test_clip_must_be_in_the_library_folder_of_its_emotion() -> None:
    p = run([{**LOVE, "clip": "broll/Love/not-in-the-library.mp4"}])
    assert p.broll[0].clip == "broll/Love/claude-couple-in-harmony-at-sunset.mp4"  # least used, then by name
    assert any("not in the library" in n for n in p.notes)
    p = run([{**JOB, "clip": LOVE["clip"]}])  # a Love clip for a Happiness moment
    assert p.broll[0].clip == JOB["clip"]
    p = run([{**JOB, "emotion": "Fear"}])
    assert p.broll == [] and "no Fear clip" in p.rejected[0]["why"]
    # no library index: emotion only
    p = run([JOB], node_input(broll_clips=()))
    assert p.broll[0].clip == "" and p.broll[0].clip_duration == broll.DEFAULT_CLIP_S
    assert "no library index" in p.notes[-1]


def test_emotions_are_the_library_folders() -> None:
    assert set(broll.EMOTIONS) == set(library.EMOTIONS.values())
    assert broll.catalogue(["broll/Love/a.mp4", "broll/Unknown/b.mp4", "presets/Shimmer.json"]) == [
        ("broll/Love/a.mp4", broll.DEFAULT_CLIP_S)
    ]


def test_broll_score() -> None:
    s = broll_score([(10, 15, "Love"), (40, 44, "Neutral-calm"), (90, 95, "Anger")],
                    [(10, 16, "Love"), (40, 45, "Neutral"), (60, 65, "Fear")])  # fmt: skip
    assert s["matched"] == 2 and s["emotion_same"] == 1 and s["emotion_family"] == 2 and s["emotion"] == 0.5
    assert s["recall"] == round(2 / 3, 3) and s["precision"] == round(2 / 3, 3)


# ---- both nodes in a run ---------------------------------------------------------------------


def _commit(st: LocalStorage, prefix: str, phase: Phase, files: dict[str, bytes]) -> None:
    outs = []
    for name, body in files.items():
        info = st.write_bytes(f"{prefix}/{phase.value}/attempt-1.0/{name}", body, "application/json")
        outs.append(OutputFile(uri=info.uri, sha256=info.sha256 or "0" * 64, bytes=len(body)))
    m = PhaseManifest(video_id=VID, run_id="r1", phase=phase, job=JobName.ANALYZE, attempt="1.0", outputs=outs,
                      seconds=1, finished_at=datetime(2026, 12, 30, tzinfo=UTC))  # fmt: skip
    st.write_bytes(manifest_uri(prefix, phase), m.model_dump_json().encode(), "application/json")


def test_shadow_run_gives_both_nodes_the_reviewed_decisions_and_the_library(tmp_path: Path) -> None:
    from shree_contracts import Sections
    from shree_contracts.analysis import FrameSection, SectionKind
    from shree_contracts.decisions import PanelDecision, TimeSpan

    st, prefix, lib = LocalStorage(tmp_path), f"gs://w/{VID}/r1", "gs://lib"
    base = node_input()
    ss = base.sentences.sentences
    secs = Sections(**IDS, fps=30.0, total_frames=6000, sections=[
        FrameSection(kind=SectionKind.INTRO, start_frame=0, end_frame=100),
        FrameSection(kind=SectionKind.WELCOME, start_frame=100, end_frame=200),
        FrameSection(kind=SectionKind.DISCLAIMER, start_frame=200, end_frame=450),
        FrameSection(kind=SectionKind.READING, start_frame=450, end_frame=6000 - 300),
        FrameSection(kind=SectionKind.END_CARD, start_frame=5700, end_frame=6000)])  # fmt: skip
    _commit(st, prefix, Phase.INTAKE, {"sections.json": secs.model_dump_json().encode()})
    _commit(st, prefix, Phase.ANALYSIS, {"words.json": base.words.model_dump_json().encode(),
                                         "sentences.json": base.sentences.model_dump_json().encode(),
                                         "pauses.json": base.pauses.model_dump_json().encode()})  # fmt: skip
    ref = (Path(__file__).resolve().parents[2] / "library/channel/reference.md").read_bytes()
    st.write_bytes(f"{lib}/channel/reference.md", ref, "text/markdown")
    for name, _ in CLIPS:
        st.write_bytes(f"{lib}/{name}", b"x", "video/mp4")
    reviewed = EditDecisions(
        **IDS,
        card_drawing=[TimeSpan(start=ss[2].start, end=ss[2].end + 5.0)],
        sign_panel=PanelDecision(start=ss[0].start - 6.0, title="SINGH • LEO", sign="leo"),
    )

    class Reviewed:
        def decide(self, ctx: DecisionContext) -> Decided | None:
            return Decided(reviewed, "file:reviewed.json")

    # what the nodes will see: the run's analysis + the reviewed decisions + the library
    seen = with_decided(
        NodeInput(VID, base.words, base.sentences, base.pauses, (15.0, 190.0)), reviewed, ref.decode()
    )
    seen = replace(seen, broll_clips=tuple((n, broll.DEFAULT_CLIP_S) for n, _ in sorted(CLIPS)))
    answers = {prompt_key(broll.SYSTEM, broll.prompt(seen)): {"moments": [JOB, LOVE]},
               prompt_key(card_text.SYSTEM, card_text.prompt(seen)): {"cards": [{
                   "title": "CAREER • JOB SEEKERS", "start": {"sentence": 1, "text": "जॉब अगर आप सर्च"},
                   "end": {"sentence": 1, "text": "बहुत अप्रिशिएशन मिलेगा"},
                   "lines": [{"text": "A job this year", "quote": {"sentence": 1, "text": "इस साल जॉब मिल सकती है"}},
                             {"text": "Instagram @shree_miracle", "quote": {"sentence": 1, "text": ""}},
                             {"text": "WhatsApp 98765 43210", "quote": {"sentence": 1, "text": ""}}]}]}}  # fmt: skip
    ctx = DecisionContext(VID, "r1", prefix, st)
    src = ShadowDecisions(Reviewed(), RecordedLlm(answers=answers), nodes=["card-text", "broll"], library=lib)
    d = src.decide(ctx)
    assert d is not None and d.decisions == reviewed  # the authority is unchanged
    b = json.loads(st.read_bytes(shadow_uri(ctx, "broll")))
    assert [x["emotion"] for x in b["broll"]] == ["Happiness", "Love"] and "error" not in b
    c = json.loads(st.read_bytes(shadow_uri(ctx, "card-text")))
    assert c["cards"][0]["lines"] == ["A job this year", "Instagram @shree_miracle"]
    assert c["rejected"][0]["why"].startswith("not allowed on a card")
    assert any(n.startswith("shadow card-text: 1 cards") for n in d.notes)
