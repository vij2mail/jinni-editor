# ruff: noqa: E501
"""M3-04 retakes + card-drawing node (shadow mode): code turns the model's quotes into times and keeps
only what it can confirm; a shadow proposal never replaces the reviewed decisions."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import EditDecisions, JobName, OutputFile, Pauses, Phase, PhaseManifest, Sentences, Words
from shree_contracts.analysis import Pause, Sentence, Word, WordSource
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.decisions import Decided, DecisionContext
from shree_orchestrator.layout import manifest_uri
from shree_orchestrator.nodes import retakes
from shree_orchestrator.nodes.llm import LlmAnswer, RecordedLlm, Usage, prompt_key
from shree_orchestrator.nodes.score import retakes_score, spans_score
from shree_orchestrator.nodes.shadow import ShadowDecisions, shadow_uri
from shree_orchestrator.nodes.timeline import NodeInput

VID = "806f84b81b9a403ba2d08a430cd56f2c"
SHA = "a" * 64
IDS = {"videoId": VID, "sourceSha256": SHA}

# sentence 0: intro talk; 1: an abandoned take + its restart (a retake); 2: a self-correction;
# 3: invocation + shuffle (pause) + card named; 4: interpretation
SCRIPT = [
    ("आज हम कर्क राशि की रीडिंग देखेंगे", 0.0),
    ("सिंगल्स क्रश के लिए देख रहे हैं", 0.7),  # abandoned, then a 0.7 s pause
    ("सिंगल्स हैं तो क्या होगा क्रश हैं तो क्या होगा", 0.3),
    ("नाइट ऑफ सॉरी नाइन ऑफ कप्स आया है", 0.3),  # self-correction: never a retake
    ("चलिए कार्ड निकालते हैं शफल करते हैं", 6.0),  # invocation, then 6 s of shuffling
    ("द स्टार कार्ड आया है", 0.4),
    ("इसका मतलब है आपको उम्मीद रखनी है", 0.0),
]


def node_input() -> NodeInput:
    words, sentences, pauses, t = [], [], [], 20.0
    for text, pause_after in SCRIPT:
        first = len(words)
        for w in text.split():
            words.append(Word(text=w, start=round(t, 3), end=round(t + 0.3, 3), source=WordSource.WHISPER))
            t += 0.35
        sentences.append(Sentence(start=words[first].start, end=words[-1].end, text=text,
                                  first_word=first, last_word=len(words) - 1))  # fmt: skip
        if pause_after:
            pauses.append(Pause(start=round(words[-1].end, 3), end=round(words[-1].end + pause_after, 3)))
            t = words[-1].end + pause_after + 0.05
    return NodeInput(VID, Words(**IDS, asr="t:1", aligner="t", words=words),
                     Sentences(**IDS, sentences=sentences), Pauses(**IDS, pauses=pauses), (15.0, 80.0))  # fmt: skip


def llm_for(inp: NodeInput, data: dict[str, Any]) -> RecordedLlm:
    return RecordedLlm(answers={prompt_key(retakes.SYSTEM, retakes.prompt(inp)): data})


def test_a_clear_retake_is_cut_from_the_abandoned_take_to_the_restart() -> None:
    inp = node_input()
    ans = {"retakes": [{"sentence": 1, "abandoned_text": "सिंगल्स क्रश के लिए देख रहे हैं",
                        "restart_text": "सिंगल्स हैं तो क्या होगा", "reason": "restarted"}], "card_drawing": []}  # fmt: skip
    p = retakes.propose(inp, llm_for(inp, ans))
    ws = inp.words.words
    s1, s2 = inp.sentences.sentences[1], inp.sentences.sentences[2]
    assert [(r.start, r.end) for r in p.retakes] == [(ws[s1.first_word].start, ws[s2.first_word].start)]
    assert p.rejected == []


@pytest.mark.parametrize(
    ("item", "why"),
    [
        (
            {"sentence": 3, "abandoned_text": "नाइट ऑफ", "restart_text": "नाइन ऑफ कप्स"},
            "a correction, not a retake",
        ),
        (
            {"sentence": 1, "abandoned_text": "सिंगल्स क्रश के लिए", "restart_text": "आज हम कर्क"},
            "not found after",
        ),
        ({"sentence": 1, "abandoned_text": "यह शब्द नहीं हैं", "restart_text": "सिंगल्स हैं"}, "not found"),
        ({"sentence": 0, "abandoned_text": "आज हम कर्क", "restart_text": "सिंगल्स हैं तो"}, "words after"),
    ],
)
def test_uncertain_retakes_are_rejected_with_a_reason(item: dict[str, Any], why: str) -> None:
    inp = node_input()
    p = retakes.propose(inp, llm_for(inp, {"retakes": [{**item, "reason": "x"}], "card_drawing": []}))
    assert p.retakes == [] and why in p.rejected[0]["why"]


def test_a_retake_without_a_pause_at_the_cut_is_rejected() -> None:
    inp = node_input()
    s1_end = inp.sentences.sentences[1].end
    kept = [
        x for x in inp.pauses.pauses if abs(x.start - s1_end) > 0.01
    ]  # the 0.7 s pause after the abandoned take
    no_pause = NodeInput(inp.video_id, inp.words, inp.sentences, Pauses(**IDS, pauses=kept), inp.reading)
    ans = {"retakes": [{"sentence": 1, "abandoned_text": "सिंगल्स क्रश के लिए देख रहे हैं",
                        "restart_text": "सिंगल्स हैं तो", "reason": "x"}], "card_drawing": []}  # fmt: skip
    p = retakes.propose(no_pause, llm_for(no_pause, ans))
    assert p.retakes == [] and "no pause" in p.rejected[0]["why"]


def test_nothing_outside_the_reading_is_proposed() -> None:
    inp = node_input()
    late = NodeInput(inp.video_id, inp.words, inp.sentences, inp.pauses, (24.0, 80.0))  # reading starts later
    ans = {"retakes": [{"sentence": 1, "abandoned_text": "सिंगल्स क्रश के लिए देख रहे हैं",
                        "restart_text": "सिंगल्स हैं तो क्या", "reason": "x"}], "card_drawing": []}  # fmt: skip
    p = retakes.propose(late, llm_for(late, ans))
    assert p.retakes == [] and "outside the reading" in p.rejected[0]["why"]


def _card(**kw: Any) -> dict[str, Any]:
    base = {
        "start_pause": -1,
        "start_sentence": -1,
        "start_text": "",
        "end_pause": -1,
        "end_sentence": -1,
        "end_text": "",
        "reason": "x",
    }
    return {**base, **kw}


def test_card_drawing_spans_come_from_quotes_and_include_the_following_pause() -> None:
    inp = node_input()
    ans = {
        "retakes": [],
        "card_drawing": [
            _card(
                start_sentence=4, start_text="चलिए कार्ड निकालते हैं", end_sentence=5, end_text="स्टार कार्ड आया है"
            )
        ],
    }
    (span,) = retakes.propose(inp, llm_for(inp, ans)).card_drawing
    ws, s4, s5 = inp.words.words, inp.sentences.sentences[4], inp.sentences.sentences[5]
    after = next(x for x in inp.pauses.pauses if abs(x.start - s5.end) < 0.01)
    assert span.start == ws[s4.first_word].start and span.end == after.end


def test_a_card_pulled_in_silence_is_given_as_a_numbered_pause() -> None:
    inp = node_input()
    tp = inp.timeline_pauses(retakes.PAUSE_S)  # the node's own numbering (v2: pauses from 0.5 s)
    (p0,) = [p for p in tp if p[1] - p[0] > 5]  # the 6 s shuffle
    n = tp.index(p0)
    assert f"P{n} pause 6.0 s" in retakes.prompt(inp)
    ans = {"retakes": [], "card_drawing": [_card(start_pause=n, end_pause=n)]}
    (span,) = retakes.propose(inp, llm_for(inp, ans)).card_drawing
    assert (span.start, span.end) == (round(p0[0], 3), round(p0[1], 3))


def test_v2_numbers_short_pauses_so_a_quick_pull_can_be_named() -> None:
    """Dev-set cycle (Dec 31): clarifier / obstacle pulls sit in 0.5-1 s pauses the 1.0 s timeline hid."""
    inp = node_input()
    short = [p for p in inp.timeline_pauses(retakes.PAUSE_S) if 0.5 <= p[1] - p[0] < 1.0]
    assert short and all(
        p not in inp.timeline_pauses() for p in short
    )  # new in v2, not in the 1.0 s timeline
    n = inp.timeline_pauses(retakes.PAUSE_S).index(short[0])
    assert f"P{n} " in retakes.prompt(inp)
    # a 0.6 s pull alone is below the 1.0 s minimum span: the validation does not change with v2
    ans = {"retakes": [], "card_drawing": [_card(start_pause=n, end_pause=n)]}
    p = retakes.propose(inp, llm_for(inp, ans))
    assert not p.card_drawing and "long (allowed" in p.rejected[0]["why"]


def test_a_card_quote_not_found_falls_back_to_the_sentence_and_says_so() -> None:
    inp = node_input()
    ans = {
        "retakes": [],
        "card_drawing": [
            _card(start_sentence=4, start_text="कुछ और शब्द", end_sentence=5, end_text="स्टार कार्ड आया है")
        ],
    }
    (span,) = retakes.propose(inp, llm_for(inp, ans)).card_drawing
    assert span.start == inp.sentences.sentences[4].start and "start quote not found" in span.reason


def test_card_spans_outside_the_length_bounds_or_without_a_start_are_rejected() -> None:
    inp = node_input()
    ans = {
        "retakes": [],
        "card_drawing": [
            _card(
                start_sentence=5, start_text="द", end_sentence=5, end_text="द"
            ),  # a single short word, 0.3 s
            _card(end_sentence=5, end_text="स्टार कार्ड आया है"),
        ],
    }  # no start at all
    p = retakes.propose(inp, llm_for(inp, ans))
    assert p.card_drawing == [] and {r["why"].split(" (")[0] for r in p.rejected} >= {"no valid start"}


def test_scores() -> None:
    assert spans_score([(10, 20)], [(10, 20)]) == {"iou": 1.0, "recall": 1.0, "precision": 1.0, "reviewed": 1,
                                                    "proposed": 1, "proposed_s": 10.0, "reviewed_s": 10.0}  # fmt: skip
    s = spans_score([(10, 15), (40, 50)], [(10, 20)])
    assert s["recall"] == 1.0 and s["precision"] == 0.5 and s["iou"] == round(5 / 20, 3)
    assert retakes_score([(94.8, 99.6)], [(94.75, 99.65)]) == {
        "matched": 1,
        "false_cuts": 0,
        "false_cut_s": 0.0,
        "missed": 0,
    }
    assert retakes_score([(10, 14)], []) == {"matched": 0, "false_cuts": 1, "false_cut_s": 4.0, "missed": 0}


# ---- shadow mode inside a run --------------------------------------------------------------


def _commit(st: LocalStorage, prefix: str, phase: Phase, files: dict[str, bytes]) -> None:
    outs = []
    for name, body in files.items():
        info = st.write_bytes(f"{prefix}/{phase.value}/attempt-1.0/{name}", body, "application/json")
        outs.append(OutputFile(uri=info.uri, sha256=info.sha256 or "0" * 64, bytes=len(body)))
    m = PhaseManifest(video_id=VID, run_id="r1", phase=phase, job=JobName.ANALYZE, attempt="1.0", outputs=outs,
                      seconds=1, finished_at=datetime(2026, 12, 30, tzinfo=UTC))  # fmt: skip
    st.write_bytes(manifest_uri(prefix, phase), m.model_dump_json().encode(), "application/json")


class Reviewed:
    def decide(self, ctx: DecisionContext) -> Decided | None:
        return Decided(EditDecisions(**IDS), "file:reviewed.json")


class PricedLlm:
    def __init__(self, inner: RecordedLlm) -> None:
        self.inner = inner

    def generate_json(self, **kw: Any) -> LlmAnswer:
        a = self.inner.generate_json(**kw)
        return LlmAnswer(a.data, "gemini-test", Usage(9000, 1500, 0.0123))


def test_shadow_proposal_is_written_next_to_the_reviewed_decisions_which_stay_the_authority(
    tmp_path: Path,
) -> None:
    from shree_contracts import Sections
    from shree_contracts.analysis import FrameSection, SectionKind

    st, prefix = LocalStorage(tmp_path), f"gs://w/{VID}/r1"
    inp = node_input()
    secs = Sections(**IDS, fps=30.0, total_frames=3000, sections=[
        FrameSection(kind=SectionKind.INTRO, start_frame=0, end_frame=100),
        FrameSection(kind=SectionKind.WELCOME, start_frame=100, end_frame=200),
        FrameSection(kind=SectionKind.DISCLAIMER, start_frame=200, end_frame=450),
        FrameSection(kind=SectionKind.READING, start_frame=450, end_frame=2400),
        FrameSection(kind=SectionKind.END_CARD, start_frame=2400, end_frame=3000)])  # fmt: skip
    _commit(st, prefix, Phase.INTAKE, {"sections.json": secs.model_dump_json().encode()})
    _commit(st, prefix, Phase.ANALYSIS, {"words.json": inp.words.model_dump_json().encode(),
                                         "sentences.json": inp.sentences.model_dump_json().encode(),
                                         "pauses.json": inp.pauses.model_dump_json().encode()})  # fmt: skip
    ctx = DecisionContext(VID, "r1", prefix, st)
    run_input = NodeInput(VID, inp.words, inp.sentences, inp.pauses, (15.0, 80.0))
    ans = {"retakes": [{"sentence": 1, "abandoned_text": "सिंगल्स क्रश के लिए देख रहे हैं",
                        "restart_text": "सिंगल्स हैं तो क्या होगा", "reason": "restarted"}], "card_drawing": []}  # fmt: skip
    src = ShadowDecisions(Reviewed(), PricedLlm(llm_for(run_input, ans)), nodes=["retakes"])
    d = src.decide(ctx)
    assert (
        d is not None and d.source == "file:reviewed.json" and d.decisions.retakes == []
    )  # authority unchanged
    assert d.cost_usd == 0.0123
    rec = json.loads(st.read_bytes(shadow_uri(ctx, "retakes")))
    assert rec["node"] == "retakes" and len(rec["retakes"]) == 1 and rec["usage"]["cost_usd"] == 0.0123
    assert src.decide(ctx) is not None  # resume: not proposed (or paid) twice, file untouched
    assert json.loads(st.read_bytes(shadow_uri(ctx, "retakes"))) == rec


class FailingLlm:
    """A billed answer that is not JSON (cut off at the output limit)."""

    def generate_json(self, **kw: Any) -> LlmAnswer:
        from shree_orchestrator.nodes.llm import LlmError

        raise LlmError("not JSON (finish MAX_TOKENS)", Usage(9000, 12000, 0.276))


def test_a_failed_billed_call_still_counts_toward_the_run_cost(tmp_path: Path) -> None:
    from shree_contracts import Sections
    from shree_contracts.analysis import FrameSection, SectionKind

    st, prefix = LocalStorage(tmp_path), f"gs://w/{VID}/r3"
    inp = node_input()
    secs = Sections(**IDS, fps=30.0, total_frames=3000, sections=[
        FrameSection(kind=SectionKind.INTRO, start_frame=0, end_frame=100),
        FrameSection(kind=SectionKind.WELCOME, start_frame=100, end_frame=200),
        FrameSection(kind=SectionKind.DISCLAIMER, start_frame=200, end_frame=450),
        FrameSection(kind=SectionKind.READING, start_frame=450, end_frame=2400),
        FrameSection(kind=SectionKind.END_CARD, start_frame=2400, end_frame=3000)])  # fmt: skip
    _commit(st, prefix, Phase.INTAKE, {"sections.json": secs.model_dump_json().encode()})
    _commit(st, prefix, Phase.ANALYSIS, {"words.json": inp.words.model_dump_json().encode(),
                                         "sentences.json": inp.sentences.model_dump_json().encode(),
                                         "pauses.json": inp.pauses.model_dump_json().encode()})  # fmt: skip
    ctx = DecisionContext(VID, "r3", prefix, st)
    d = ShadowDecisions(Reviewed(), FailingLlm(), nodes=["retakes"]).decide(ctx)
    assert d is not None and d.decisions.retakes == [] and d.cost_usd == 0.276  # the spend cap sees it
    rec = json.loads(st.read_bytes(shadow_uri(ctx, "retakes")))
    assert "MAX_TOKENS" in rec["error"] and rec["calls"][0]["cost_basis"] == "billed tokens"


def test_a_failing_node_never_blocks_the_run(tmp_path: Path) -> None:
    st, prefix = LocalStorage(tmp_path), f"gs://w/{VID}/r2"
    ctx = DecisionContext(VID, "r2", prefix, st)  # no analysis at all
    d = ShadowDecisions(Reviewed(), RecordedLlm(), nodes=["retakes"]).decide(ctx)
    assert d is not None and any("inputs unavailable" in n for n in d.notes)


def test_nodes_are_off_unless_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    from shree_orchestrator.nodes.shadow import enabled_nodes

    monkeypatch.delenv("SHREE_SHADOW_NODES", raising=False)
    assert enabled_nodes() == []
    monkeypatch.setenv("SHREE_SHADOW_NODES", "retakes")
    assert enabled_nodes() == ["retakes"]
    monkeypatch.setenv("SHREE_SHADOW_NODES", "b-roll-picks")
    with pytest.raises(ValueError, match="unknown"):
        enabled_nodes()
