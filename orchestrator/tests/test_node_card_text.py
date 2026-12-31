# ruff: noqa: E501, RUF001
"""M3-05 info-card text node (shadow mode): a card opens where she starts the topic and stays only while she
talks about it, never with card drawing or B-roll; every line is traced to her words (numbers, months,
years, signs, initials included); contact details only from the channel reference."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import Pauses, Sentences, Words
from shree_contracts.analysis import Sentence, Word, WordSource
from shree_orchestrator.nodes import card_text
from shree_orchestrator.nodes.facts import facts_of, missing
from shree_orchestrator.nodes.llm import RecordedLlm, prompt_key
from shree_orchestrator.nodes.score import cards_score, line_f1
from shree_orchestrator.nodes.timeline import NodeInput

VID = "7836eb1bcdda48f0b6f21f6586be4b3d"
IDS = {"videoId": VID, "sourceSha256": "b" * 64}
REFERENCE = (Path(__file__).resolve().parents[2] / "library/channel/reference.md").read_text(encoding="utf-8")
SCRIPT = [
    "नमस्ते आज हम रीडिंग करेंगे",  # 0: before the reading
    "करियर की बात करें तो जॉब मिलेगी जून से लेके अक्टूबर के बीच में",  # 1: career starts
    "बहुत अप्रिशिएशन और रिकॉग्निशन मिलेगा आपको इस साल 2027 में",  # 2: career continues
    "लकी नंबर्स हैं फोर फाइव और सेवन ठीक है",  # 3: lucky numbers
    "पार्टनर की साइन हो सकती है लियो जेमिनी और एरीज़ ठीक है",  # 4: partner's signs
    "इनिशियल्स हो सकते हैं ए आर और एस ठीक है",  # 5: initials
]
STEP = 0.8  # one word every 0.8 s: a topic of one sentence lasts 6-10 s


def node_input(**kw: Any) -> NodeInput:
    words, sentences, t = [], [], 10.0
    for text in SCRIPT:
        first = len(words)
        for w in text.split():
            words.append(Word(text=w, start=round(t, 3), end=round(t + 0.6, 3), source=WordSource.WHISPER))
            t += STEP
        sentences.append(Sentence(start=words[first].start, end=words[-1].end, text=text,
                                  first_word=first, last_word=len(words) - 1))  # fmt: skip
        t += 6.0
    inp = NodeInput(VID, Words(**IDS, asr="t:1", aligner="t", words=words), Sentences(**IDS, sentences=sentences),
                    Pauses(**IDS, pauses=[]), (sentences[1].start - 1.0, 300.0), channel_reference=REFERENCE)  # fmt: skip
    return replace(inp, **kw)


def run(cards: list[dict[str, Any]], inp: NodeInput | None = None) -> card_text.Proposal:
    inp = inp or node_input()
    key = prompt_key(card_text.SYSTEM, card_text.prompt(inp))
    return card_text.propose(inp, RecordedLlm(answers={key: {"cards": cards}}))


def q(sentence: int, text: str) -> dict[str, Any]:
    return {"sentence": sentence, "text": text}


CAREER = {
    "title": "Career • Job seekers",
    "start": q(1, "करियर की बात करें"),
    "end": q(2, "इस साल 2027 में"),
    "lines": [
        {"text": "Best period: June – October", "quote": q(1, "जून से लेके अक्टूबर")},
        {"text": "Appreciation & recognition", "quote": q(2, "बहुत अप्रिशिएशन और रिकॉग्निशन")},
    ],
}
NUMBERS = {"title": "LUCKY NUMBERS", "start": q(3, "लकी नंबर्स हैं"), "end": q(3, "सेवन ठीक है"),
           "lines": [{"text": "4 • 5 • 7", "quote": q(3, "फोर फाइव और सेवन")}]}  # fmt: skip
SIGNS = {"title": "PARTNER'S SIGNS", "start": q(4, "पार्टनर की साइन"), "end": q(4, "एरीज़ ठीक है"),
         "lines": [{"text": "Leo • Gemini • Aries", "quote": q(4, "लियो जेमिनी और एरीज़")}]}  # fmt: skip


def test_a_card_opens_at_the_topic_and_stays_while_she_talks_about_it() -> None:
    inp, p = node_input(), run([CAREER, NUMBERS])
    ws, ss = inp.words.words, inp.sentences.sentences
    assert p.rejected == []
    c1, c2 = p.cards
    assert (c1.start, c1.title, c1.lines) == (round(ws[ss[1].first_word].start, 2), "CAREER • JOB SEEKERS",
                                              ["Best period: June – October", "Appreciation & recognition"])  # fmt: skip
    assert c1.duration == 9.0  # two lines: 9 s, and she talks longer than that
    talk = ws[ss[3].last_word].end - ws[ss[3].first_word].start
    assert c2.title == "LUCKY NUMBERS" and c2.lines == ["4 • 5 • 7"] and c2.duration == int(talk * 10) / 10
    assert p.support[0]["lines"][0]["quote"][0] == round(ws[ss[1].first_word + 7].start, 2)


@pytest.mark.parametrize(
    ("base", "line", "quote", "why"),
    [
        (NUMBERS, "4 • 5 • 8", q(3, "फोर फाइव और सेवन"), "number 8"),  # a number she did not say
        (CAREER, "Best period: March", q(1, "जून से लेके अक्टूबर"), "month march"),  # a month she did not say
        (CAREER, "Exams in 2028", q(2, "इस साल 2027 में"), "year 2028"),
        (SIGNS, "Leo • Gemini • Pisces", q(4, "लियो जेमिनी और एरीज़"), "sign pisces"),
        (CAREER, "A job after June", q(1, "कोई और शब्द यहाँ"), "quote not found"),
        (CAREER, "Recognition", q(5, "इनिशियल्स हो सकते हैं"), "outside the topic"),  # her words, another topic
        (CAREER, "x" * 45, q(1, "जून से लेके अक्टूबर"), "longer than 44"),
        (CAREER, "जून से अक्टूबर", q(1, "जून से लेके अक्टूबर"), "not in English"),
    ],
)
def test_a_line_must_be_traced_to_her_words(
    base: dict[str, Any], line: str, quote: dict[str, Any], why: str
) -> None:
    card = {**base, "lines": [base["lines"][0], {"text": line, "quote": quote}]}
    p = run([card])
    assert p.cards[0].lines == [base["lines"][0]["text"]]
    assert len(p.rejected) == 1 and p.rejected[0]["kind"] == "line" and why in p.rejected[0]["why"]


def test_signs_and_initials_she_names_pass() -> None:
    initials = {"title": "POSSIBLE INITIALS", "start": q(5, "इनिशियल्स हो सकते"), "end": q(5, "एस ठीक है"),
                "lines": [{"text": "A • R • S", "quote": q(5, "ए आर और एस")}]}  # fmt: skip
    p = run([SIGNS, initials])
    assert [c.lines for c in p.cards] == [["Leo • Gemini • Aries"], ["A • R • S"]] and p.rejected == []
    bad = {**initials, "lines": [{"text": "A • R • K", "quote": q(5, "ए आर और एस")}]}
    assert "initial k" in run([bad]).rejected[0]["why"]


@pytest.mark.parametrize(
    "line",
    [
        "WhatsApp me for a reading",
        "Call 98765 43210 today",
        "+91 98765-43210",
        "Mail readings@example.com",
        "Follow @someone_else",
        "Bharti Singh's reading",
        "As on The Divine Tarot",
        "Visit www.example.com",
        "Book at https://example.com",
        "Facebook: Tarot Page",
        "Instagram: @shree_tarot",
    ],
)
def test_contact_details_outside_the_channel_reference_are_rejected(line: str) -> None:
    p = run([{**CAREER, "lines": [CAREER["lines"][0], {"text": line, "quote": q(1, "जून से लेके अक्टूबर")}]}])
    assert p.cards[0].lines == ["Best period: June – October"]
    assert p.rejected[0]["kind"] == "line"


def test_only_the_channel_references_contacts_are_allowed() -> None:
    allowed = card_text.channel_contacts(REFERENCE)
    assert allowed.handles == {"@shree_miracle"} and allowed.emails == {"shreetarotreadings@gmail.com"}
    assert allowed.facebook == {"psychic drishty"}
    lines = [{"text": "Instagram @shree_miracle", "quote": q(1, "")},
             {"text": "shreetarotreadings@gmail.com", "quote": q(1, "")},
             {"text": "Facebook: Psychic Drishty", "quote": q(1, "")}]  # fmt: skip
    assert run([{**CAREER, "lines": lines}]).cards[0].lines == [x["text"] for x in lines]
    # without the reference file nothing is allowed
    p = run([{**CAREER, "lines": lines}], node_input(channel_reference=""))
    assert p.cards == [] and len(p.rejected) == 4


def test_titles_never_carry_contacts_and_follow_the_card_style() -> None:
    for title, why in [("FOLLOW @SHREE_MIRACLE", "title"), ("WHATSAPP ME", "title"),
                       ("Career: बात", "card style"), ("GUIDANCE 2031", "year")]:  # fmt: skip
        p = run([{**CAREER, "title": title}])
        assert p.cards == [] and why in p.rejected[0]["why"], title


def test_never_with_card_drawing_and_over_broll_only_when_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    inp = node_input()
    ws, ss = inp.words.words, inp.sentences.sentences
    t1 = ws[ss[1].first_word].start
    # starts inside a card-drawing span: rejected
    p = run([CAREER], replace(inp, card_drawing=((t1 - 5.0, t1 + 4.0),)))
    assert p.cards == [] and "starts during card drawing" in p.rejected[0]["why"]
    # a span ending just after the start: the card opens at its end
    p = run([CAREER], replace(inp, card_drawing=((t1 - 5.0, t1 + 1.0),)))
    assert p.cards[0].start == round(t1 + 1.0, 2) and "moved" in p.support[0]["note"]
    # owner decision Dec 31: a card may stay on screen over B-roll (non-obstructive)
    p = run([CAREER], replace(inp, broll=((t1 + 3.0, t1 + 8.0),)))
    assert p.cards and p.cards[0].start == round(t1, 2) and p.cards[0].duration > 8.0 - 3.0
    assert "B-roll" not in card_text.prompt(replace(inp, broll=((t1 + 3.0, t1 + 8.0),)))
    # the stricter rule (AVOID_BROLL) still works: B-roll 7 s in, the card leaves before it; 3 s in, too short
    monkeypatch.setattr(card_text, "AVOID_BROLL", True)
    p = run([CAREER], replace(inp, broll=((t1 + 7.0, t1 + 11.0),)))
    assert p.cards[0].duration == 7.0
    p = run([CAREER], replace(inp, broll=((t1 + 3.0, t1 + 8.0),)))
    assert p.cards == [] and "before B-roll" in p.rejected[0]["why"]


def test_cards_stay_inside_the_reading_and_apart() -> None:
    before = {**CAREER, "start": q(0, "नमस्ते आज हम")}
    p = run([before])
    assert p.cards == [] and p.rejected[0]["why"] == "outside the reading"
    twice = run([CAREER, {**CAREER, "title": "CAREER • IN A JOB", "start": q(1, "की बात करें तो")}])
    assert len(twice.cards) == 1 and "after the previous card" in twice.rejected[0]["why"]
    four = {**NUMBERS, "lines": NUMBERS["lines"] * 4}
    assert len(run([four]).cards[0].lines) == 3


def test_facts_of_a_line() -> None:
    assert facts_of("May take you for granted") == []  # the verb, not the month
    assert facts_of("Possibly in May") == [("month", "may")]
    assert facts_of("Job after week 7 / Or in July") == [("number", "7"), ("month", "july")]
    assert facts_of("Goals at 100%, two offers") == [("number", "100"), ("number", "2")]
    assert facts_of("A job is likely") == []  # "A" is an article unless the card lists initials
    assert facts_of("A • R • S", initials=True) == [("initial", "a"), ("initial", "r"), ("initial", "s")]
    assert missing("Exams in 2027", ["एग्ज़ाम्स", "2027", "में"]) == []
    assert missing("Four • Seven", ["फोर", "सात"]) == []


def test_cards_score() -> None:
    s = cards_score(
        [(141.0, "OVERALL ENERGY 2027", ["Impulsive energy", "Quick decisions"]), (300.0, "LUCKY NUMBERS", ["4 • 5"])],
        [(141.6, "OVERALL ENERGY 2027", ["Impulsive energy this year", "Quick decisions, little thinking"]),
         (211.0, "CAREER", ["A job is likely"]), (301.0, "LUCKY NUMBERS", ["4 • 5 • 7"])],
    )  # fmt: skip
    assert s["matched"] == 2 and s["recall"] == round(2 / 3, 3) and s["precision"] == 1.0
    assert s["facts_reviewed"] == 3 and s["facts_matched"] == 2 and s["line_f1_n"] == 2
    assert line_f1(["Impulsive energy"], ["Impulsive energy this year"]) == round(2 * 2 / (2 + 3), 3)
