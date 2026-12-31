"""M3-04: retakes + card-drawing spans (shadow mode).

The model proposes, code decides:

* **Retakes** (cut): only a take she clearly abandoned and said again. The model quotes the abandoned
  words and the start of the take that replaces them; code finds both in the words and keeps a retake
  only if the restart follows the abandoned take within a few words, repeats its opening words, and a
  pause marks the cut. Anything uncertain is rejected: natural self-corrections, emphasis and card
  handling stay (editing policy, Dec 2026). The cut runs from the start of the abandoned take to the
  start of the restart; the plan builder snaps it.
* **Card drawing** (protect): the stretches where she invokes, shuffles, draws, names or shows cards.
  The model gives each end as a quote of the first / last words (with sentence numbers) or as a numbered
  pause from the timeline (a card pulled in silence); code finds quotes in the words
  (falling back to the sentence's own boundary when a quote is not found, noted), keeps the span
  inside the reading, takes the pause right after it and merges overlaps. (A required pause inside was
  tried: 4 of the 38 reviewed spans on the dev set have none, a card pulled while she talks.)

Silence removal stays off; nothing outside the reading is ever proposed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from shree_contracts.decisions import TimeSpan

from shree_orchestrator.nodes.llm import Llm, Usage
from shree_orchestrator.nodes.timeline import NodeInput, shared_share, words_similarity

NODE = "retakes"
VERSION = "retakes-v2"
TIER = "pro"

MAX_RETAKE_S = 30.0
MAX_RETAKES = 6
MAX_GAP_WORDS = 3  # restart starts at most this many words after the abandoned take ends
MIN_ABANDONED_WORDS = 3  # shorter = a self-correction inside a sentence, never cut
MIN_FIRST_WORD_SIM = 0.85  # the restart starts with the abandoned take's first word
MIN_RESTART_SHARED = 0.4  # and repeats its words (share of the restart's first 6 words found in it)
MIN_CUT_PAUSE_S = 0.25  # the cut sits in a pause
CARD_MIN_S, CARD_MAX_S = 1.0, 240.0  # reviewed spans run from 1.7 s (a card pulled) to 40 s (a spread)

SYSTEM = """You assist the editor of the YouTube channel TAROT WITH SHREE 111. Shree (the presenter) records
a yearly tarot reading for one zodiac sign in Hindi/Hinglish, with her hands over a cloth, shuffling,
drawing and showing cards. You get the reading's transcript as numbered sentences (S<n>) with times in
seconds and the pauses between them. You make two judgements; code checks and converts everything.

1. RETAKES: places where she clearly ABANDONED a sentence and said it again from the start, so the
   abandoned attempt should be cut and the complete later take kept. Propose one only when you are
   sure: the same opening words come again within a few words, after a break. NEVER propose:
   natural self-corrections inside a sentence ("Knight of - sorry - Nine of Cups"), repetition for
   emphasis ("vo shakti hai, vo shakti hai"), card names said while drawing, or anything you are
   unsure about. Most readings have NO retakes; an empty list is the normal answer.
   For each: quote the abandoned words exactly as in the transcript (abandoned_text), quote the first
   4-8 words of the take that replaces it (restart_text), give the sentence number where the abandoned
   words are, and a short reason.

2. CARD_DRAWING: EVERY stretch where she handles the cards, long or short. These stretches are protected
   (no B-roll over them, the camera stays wide), so a missed one is worse than a slightly long one.
   A reading has several kinds; mark each one separately:
   - the main spread: invocation/prayer ("please guide ..."), shuffling, the cards placed and named;
   - a pull for one situation or person: she announces a case ("if you are single / married / in a job /
     in contact", "your energy", "their feelings", "for the no-contact people") and pulls a card for it;
   - an obstacle card ("obstacle kya rahega?"), a clarifier or an extra card, partner's signs and lucky
     numbers drawn from cards;
   - the guidance card at the end, with its invocation.
   How a short pull sounds: a short question or announcement, then one or more pauses while she pulls,
   often short broken fragments ("kya hai ye", "dekhiye", "haan", "ok"), then the card named ("so yahan
   ... ki energy hai") before she interprets it. Such a pull can be only 2-6 s and fall inside one
   sentence; it still counts. Most readings have 5-10 stretches, not only the 2-3 big spreads.
   Span: from the announcement / invocation (or the first pause of the pull) to the naming of the card
   (or the last pause of the pull); NOT the interpretation that follows. Give where each starts and ends:
   either a quote of its first / last 2-6 words with the sentence number (start_text, end_text), or, when
   it starts or ends in silence, the pause number (start_pause / end_pause, P<n> in the transcript; -1
   when you quote instead). A card pulled in silence is a stretch from that pause to that pause. Give a
   short reason (which kind of pull).

Answer only with JSON matching the schema."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "retakes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "sentence": {"type": "integer"},
                    "abandoned_text": {"type": "string"},
                    "restart_text": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["sentence", "abandoned_text", "restart_text", "reason"],
            },
        },
        "card_drawing": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start_pause": {"type": "integer"},
                    "start_sentence": {"type": "integer"},
                    "start_text": {"type": "string"},
                    "end_pause": {"type": "integer"},
                    "end_sentence": {"type": "integer"},
                    "end_text": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": [
                    "start_pause",
                    "start_sentence",
                    "start_text",
                    "end_pause",
                    "end_sentence",
                    "end_text",
                    "reason",
                ],
            },
        },
    },
    "required": ["retakes", "card_drawing"],
}


@dataclass
class Proposal:
    node: str
    version: str
    model: str
    retakes: list[TimeSpan] = field(default_factory=list)
    card_drawing: list[TimeSpan] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node, "version": self.version, "model": self.model,
            "retakes": [r.model_dump() for r in self.retakes],
            "card_drawing": [c.model_dump() for c in self.card_drawing],
            "rejected": self.rejected, "usage": self.usage.__dict__, "raw": self.raw,
        }  # fmt: skip


# v2 (Dec 31, dev-set cycle): short pulls sit in 0.5-1 s pauses, so this node numbers pauses from 0.5 s
# (the other nodes keep the 1.0 s timeline); prompt and validation use the same numbering.
PAUSE_S = 0.5


def prompt(inp: NodeInput) -> str:
    return "TRANSCRIPT\n" + inp.timeline(PAUSE_S) + "\n\nReturn retakes and card_drawing as JSON."


def propose(inp: NodeInput, llm: Llm) -> Proposal:
    ans = llm.generate_json(tier=TIER, system=SYSTEM, prompt=prompt(inp), schema=SCHEMA)
    p = Proposal(NODE, VERSION, ans.model, usage=ans.usage, raw=ans.data)
    p.retakes, rej1 = validate_retakes(inp, ans.data.get("retakes", []))
    p.card_drawing, rej2 = validate_card_drawing(inp, ans.data.get("card_drawing", []))
    p.rejected = rej1 + rej2
    return p


def _inside_reading(inp: NodeInput, a: float, b: float) -> bool:
    return inp.reading[0] - 1e-6 <= a and b <= inp.reading[1] + 1e-6


def validate_retakes(
    inp: NodeInput, items: list[dict[str, Any]]
) -> tuple[list[TimeSpan], list[dict[str, Any]]]:
    ws = inp.words.words
    kept: list[TimeSpan] = []
    rejected: list[dict[str, Any]] = []

    def reject(item: dict[str, Any], why: str) -> None:
        rejected.append({"kind": "retake", "item": item, "why": why})

    for it in items[: MAX_RETAKES + 5]:
        ab = inp.find_quote(str(it.get("abandoned_text", "")), it.get("sentence"))
        if ab is None:
            reject(it, "abandoned_text not found in the transcript near that sentence")
            continue
        rs = inp.find_quote(str(it.get("restart_text", "")), it.get("sentence"), after_word=ab[1])
        if rs is None:
            reject(it, "restart_text not found after the abandoned words")
            continue
        if rs[0] - ab[1] - 1 > MAX_GAP_WORDS:
            reject(
                it, f"restart starts {rs[0] - ab[1] - 1} words after the abandoned take (max {MAX_GAP_WORDS})"
            )
            continue
        abandoned = [w.text for w in ws[ab[0] : ab[1] + 1]]
        restart = [w.text for w in ws[rs[0] : rs[0] + 6]]
        if len(abandoned) < MIN_ABANDONED_WORDS:
            reject(
                it,
                f"abandoned take has {len(abandoned)} words (min {MIN_ABANDONED_WORDS}): "
                "a correction, not a retake",
            )
            continue
        first = words_similarity(abandoned[:1], restart[:1])
        shared = shared_share(restart, abandoned)
        if first < MIN_FIRST_WORD_SIM or shared < MIN_RESTART_SHARED:
            reject(
                it,
                f"restart does not repeat the abandoned opening "
                f"(first word {first:.2f}, shared {shared:.2f})",
            )
            continue
        start, end = ws[ab[0]].start, ws[rs[0]].start
        cut_pauses = [p for p in inp.pauses_between(ws[ab[1]].end, end) if p[1] - p[0] >= MIN_CUT_PAUSE_S]
        if not cut_pauses:
            reject(it, f"no pause >= {MIN_CUT_PAUSE_S} s between the abandoned take and the restart")
            continue
        if end - start > MAX_RETAKE_S:
            reject(it, f"retake would cut {end - start:.1f} s (max {MAX_RETAKE_S})")
            continue
        if not _inside_reading(inp, start, end):
            reject(it, "outside the reading (protected)")
            continue
        if any(start < k.end and k.start < end for k in kept):
            reject(it, "overlaps another retake")
            continue
        kept.append(
            TimeSpan(start=round(start, 3), end=round(end, 3), reason=str(it.get("reason", ""))[:200])
        )
    if len(kept) > MAX_RETAKES:
        for k in kept[MAX_RETAKES:]:
            rejected.append(
                {"kind": "retake", "item": k.model_dump(), "why": f"more than {MAX_RETAKES} retakes"}
            )
        kept = kept[:MAX_RETAKES]
    return sorted(kept, key=lambda t: t.start), rejected


def validate_card_drawing(
    inp: NodeInput, items: list[dict[str, Any]]
) -> tuple[list[TimeSpan], list[dict[str, Any]]]:
    ss = inp.sentences.sentences
    spans: list[TimeSpan] = []
    rejected: list[dict[str, Any]] = []
    ws = inp.words.words
    tp = inp.timeline_pauses(PAUSE_S)

    def pause(n: object) -> tuple[float, float] | None:
        return tp[n] if isinstance(n, int) and 0 <= n < len(tp) else None

    for it in items:
        notes: list[str] = []
        p_start, p_end = pause(it.get("start_pause")), pause(it.get("end_pause"))
        a, b = it.get("start_sentence"), it.get("end_sentence")
        start: float | None = p_start[0] if p_start else None
        last_end: float | None = p_end[1] if p_end else None
        first = None
        if start is None:
            if not isinstance(a, int) or not 0 <= a < len(ss):
                rejected.append(
                    {"kind": "card_drawing", "item": it, "why": "no valid start (pause or sentence)"}
                )
                continue
            first = inp.find_quote(str(it.get("start_text", "")), a, window=1)
            if first is None:
                notes.append("start quote not found: sentence start used")
            start = ws[first[0]].start if first else ss[a].start
        if last_end is None:
            if not isinstance(b, int) or not 0 <= b < len(ss):
                rejected.append(
                    {"kind": "card_drawing", "item": it, "why": "no valid end (pause or sentence)"}
                )
                continue
            last = inp.find_quote(str(it.get("end_text", "")), b, window=1,
                                 after_word=(first[0] - 1) if first else -1)  # fmt: skip
            if last is None:
                notes.append("end quote not found: sentence end used")
            last_end = ws[last[1]].end if last else ss[b].end
        if last_end <= start:
            rejected.append({"kind": "card_drawing", "item": it, "why": "ends before it starts"})
            continue
        start, end = max(start, inp.reading[0]), min(last_end, inp.reading[1])
        # the handling usually continues in the pause after the last named card: take that pause too
        after = [p for p in inp.pause_spans if abs(p[0] - last_end) <= 0.3 and p[1] <= inp.reading[1]]
        if after:
            end = max(end, max(q for _, q in after))
        if end - start < CARD_MIN_S or end - start > CARD_MAX_S:
            rejected.append(
                {
                    "kind": "card_drawing",
                    "item": it,
                    "why": f"{end - start:.1f} s long (allowed {CARD_MIN_S}-{CARD_MAX_S})",
                }
            )
            continue
        reason = str(it.get("reason", "")) + (f" ({'; '.join(notes)})" if notes else "")
        spans.append(TimeSpan(start=round(start, 3), end=round(end, 3), reason=reason[:200]))
    merged: list[TimeSpan] = []
    for s in sorted(spans, key=lambda t: t.start):
        if merged and s.start <= merged[-1].end + 0.5:
            m = merged[-1]
            merged[-1] = TimeSpan(
                start=m.start, end=max(m.end, s.end), reason=(m.reason + "; " + s.reason)[:200]
            )
        else:
            merged.append(s)
    return merged, rejected
