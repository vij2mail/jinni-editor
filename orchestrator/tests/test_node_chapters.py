"""M3-03 chapters + sun sign node (shadow mode): quotes become times, the sign is checked against the twelve,
titles follow the card style and never carry contact details."""

from __future__ import annotations

from typing import Any

from shree_contracts import Pauses, Sentences, Words
from shree_contracts.analysis import Sentence, Word, WordSource
from shree_orchestrator.nodes import chapters
from shree_orchestrator.nodes.llm import RecordedLlm, prompt_key
from shree_orchestrator.nodes.score import chapters_score
from shree_orchestrator.nodes.timeline import NodeInput

VID = "7836eb1bcdda48f0b6f21f6586be4b3d"
IDS = {"videoId": VID, "sourceSha256": "b" * 64}
SCRIPT = [
    "नमस्ते आज हम रीडिंग करेंगे",  # 0: before the reading
    "हेलो टू माय लियोज़ वेलकम टू योर रीडिंग 2027",  # 1: greets the sign
    "ओवरऑल एनर्जी की बात करें तो 2027 अच्छा है",  # 2: overall energy
    "करियर की बात करें तो जॉब मिलेगी",  # 3: career
    "स्टूडेंट्स के लिए मेहनत करनी होगी",  # 4: students
]


def node_input() -> NodeInput:
    words, sentences, t = [], [], 10.0
    for text in SCRIPT:
        first = len(words)
        for w in text.split():
            words.append(Word(text=w, start=round(t, 3), end=round(t + 0.3, 3), source=WordSource.WHISPER))
            t += 0.35
        sentences.append(
            Sentence(
                start=words[first].start,
                end=words[-1].end,
                text=text,
                first_word=first,
                last_word=len(words) - 1,
            )
        )
        t += 10.0  # topics well apart
    return NodeInput(
        VID,
        Words(**IDS, asr="t:1", aligner="t", words=words),
        Sentences(**IDS, sentences=sentences),
        Pauses(**IDS, pauses=[]),
        (sentences[1].start - 1.0, 200.0),
    )


def run(data: dict[str, Any]) -> chapters.Proposal:
    inp = node_input()
    return chapters.propose(
        inp, RecordedLlm(answers={prompt_key(chapters.SYSTEM, chapters.prompt(inp)): data})
    )


GOOD = {
    "sign": "Leo",
    "sign_sentence": 1,
    "sign_text": "हेलो टू माय लियोज़",
    "chapters": [
        {"sentence": 2, "start_text": "ओवरऑल एनर्जी की बात", "title": "Overall Energy 2027"},
        {"sentence": 3, "start_text": "करियर की बात करें", "title": "CAREER • JOB SEEKERS"},
        {"sentence": 4, "start_text": "स्टूडेंट्स के लिए", "title": "STUDENTS"},
    ],
}


def test_sign_panel_and_chapters_come_from_the_quotes() -> None:
    inp, p = node_input(), run(GOOD)
    ss, ws = inp.sentences.sentences, inp.words.words
    assert p.sign_panel is not None and p.sign_panel.model_dump() == {
        "start": round(ws[ss[1].first_word].start, 2),
        "title": "SINGH • LEO",
        "subtitle": "2027",
        "sign": "leo",
    }
    assert p.reading == "Singh (Leo) 2027"
    assert [(c.start, c.title) for c in p.chapters] == [
        (round(ws[ss[k].first_word].start, 2), t)
        for k, t in ((2, "OVERALL ENERGY 2027"), (3, "CAREER • JOB SEEKERS"), (4, "STUDENTS"))
    ]
    assert p.rejected == []


def test_an_unknown_sign_or_missing_quote_gives_no_panel() -> None:
    assert run({**GOOD, "sign": "Ophiuchus"}).sign_panel is None
    p = run({**GOOD, "sign_text": "कुछ और"})
    assert p.sign_panel is None and p.rejected[0]["why"] == "sign quote not found"


def test_titles_must_be_card_style_without_contact_details_and_chapters_in_order() -> None:
    bad = {
        **GOOD,
        "chapters": [
            {"sentence": 2, "start_text": "ओवरऑल एनर्जी की बात", "title": "FOLLOW @shree_miracle"},
            {"sentence": 3, "start_text": "करियर की बात करें", "title": "CAREER"},
            {
                "sentence": 2,
                "start_text": "ओवरऑल एनर्जी की बात",
                "title": "OVERALL ENERGY",
            },  # goes back in time
            {"sentence": 0, "start_text": "नमस्ते आज हम", "title": "INTRO"},
        ],
    }  # outside the reading
    p = run(bad)
    assert [c.title for c in p.chapters] == ["CAREER"]
    whys = [r["why"] for r in p.rejected]
    assert (
        any("contact" in w for w in whys)
        and any("previous chapter" in w for w in whys)
        and "outside the reading" in whys
    )


def test_chapters_score() -> None:
    s = chapters_score(
        [(141.0, "OVERALL ENERGY 2027"), (215.0, "CAREER • JOB SEEKERS"), (300.0, "LOVE")],
        [(141.6, "OVERALL ENERGY 2027"), (211.0, "CAREER"), (287.7, "BUSINESS")],
    )
    assert s["matched"] == 2 and s["recall"] == round(2 / 3, 3) and s["precision"] == round(2 / 3, 3)
    assert s["median_start_error_s"] == 4.0 and s["title_agreement"] == 0.5
