# ruff: noqa: E501, RUF001  (the channel's card examples use the en dash)
"""M3-05: info-card text (shadow mode).

The info cards are the channel's bottom-right panels: a title in the card style (OVERALL ENERGY 2027,
CAREER • JOB SEEKERS, LUCKY NUMBERS, POSSIBLE INITIALS, THEIR FEELINGS, ...) and one to three short
English lines summing up what she says about that topic. The model proposes each card with quotes; code
decides:

* **When**: the card opens where she starts the topic (start quote, found in the words) and stays only
  while she talks about it: until the end quote, the next card, or anything already on screen or
  protected (card drawing, given as input; B-roll only when ``AVOID_BROLL``), at most ``DUR_MAX_S``; under ``DUR_MIN_S`` it is
  dropped. Never outside the reading.
* **What**: every line carries a quote of the words it sums up; the quote must be in the transcript
  where she talks about that topic, and every number, month, year, zodiac sign or initial on the line
  must be among the quoted words (``facts``). So a card never shows a number, date or sign she did not
  say (keyword text follows the same rule in the director: months/years actually spoken).
* **Never on a card**: phone numbers, WhatsApp, any e-mail, handle or page that is not in the channel
  reference file (``channel/reference.md``; without it no contact detail is allowed at all), links, and
  anything from Bharti Singh / The Divine Tarot.

The output has the reviewed decisions' shape (``CardDecision``: start, title, lines, duration).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from shree_contracts.decisions import CardDecision

from shree_orchestrator.nodes.facts import missing
from shree_orchestrator.nodes.llm import Llm, Usage
from shree_orchestrator.nodes.timeline import NodeInput

NODE = "card-text"
VERSION = "card-text-v1"
TIER = "pro"

MAX_CARDS = 28
MAX_TITLE = 32
MAX_LINE = 44  # the reviewed lines run up to 44 characters (577 lines, Dec 2026)
MAX_LINES = 3
MIN_GAP_S = 4.0  # between two card starts
DUR_MIN_S, DUR_MAX_S = 6.0, 12.0  # CardDecision's bounds
MAX_TOPIC_S = 240.0  # a topic's talk (start quote .. end quote) is never longer
SUPPORT_SLACK_S = 3.0  # a line's quote may start this much before the card
SHIFT_MAX_S = 1.5  # a start this close before the end of a card-drawing span moves to its end
MIN_QUOTE_WORDS = 2
# Owner decision Dec 31, 2026: non-obstructive info cards MAY be on screen over B-roll (as in the approved
# edits); they keep their own panel place, so they hide nothing more than over Shree. Never with card drawing.
# True restores the stricter Dec 30 brief (no card while B-roll is on screen).
AVOID_BROLL = False

_TITLE_OK = re.compile(r"^[A-Z0-9 •&'\u2019\-/]+$")
_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_HANDLE = re.compile(r"(?<![\w.@])@[A-Za-z0-9._]+")
_PHONE = re.compile(r"\+?\d[\d\s().\-]{5,}\d")
_BANNED = re.compile(
    r"whats\s*app|व्हाट्सएप|व्हाट्सऐप|bharti|भारती|divine\s*tarot|telegram|"
    r"\bcall\s+(?:me|us|on|at)\b|\bdm\b|https?://|www\.|\.com\b",
    re.I,
)

# the channel's cards on the dev set (Gemini, Leo, Taurus, Virgo): style, never a closed list
EXAMPLES = [
    ("OVERALL ENERGY 2027", ["Impulsive energy this year", "Quick decisions, little thinking", "Take calculated decisions"]),
    ("CAREER • JOB SEEKERS", ["A job is likely, but takes time", "Best period: June – October", "Appreciation & recognition"]),
    ("CAREER • JOB SEEKERS", ["More waiting needed", "Job after week 7", "Or in July"]),
    ("LOVE • SINGLES", ["Someone attractive arrives", "Aries • Leo • Sagittarius", "Liked by many"]),
    ("HEALTH • EYES & SUN", ["Eye issues need care", "Surya Namaskar daily", "Morning sun, 6–7 am"]),
    ("LUCKY NUMBERS", ["4 • 5 • 4", "3 • 7"]),
    ("THEIR FEELINGS", ["Two of Cups – love is there", "Many 'whys' in their mind", "Ego, negativity"]),
    ("NO CONTACT", ["Ego & protective energy", "Controlling • Karmic triggers", "Frustration taken out on you"]),
]  # fmt: skip
TITLES = [
    "OVERALL ENERGY 2027", "CAREER • JOB SEEKERS", "CAREER • IN A JOB", "BUSINESS", "STUDENTS", "HEALTH",
    "OBSTACLE", "LOVE • SINGLES", "LOVE • CRUSH", "LOVE • IN CONTACT", "LOVE • MARRIED", "NO CONTACT",
    "THEIR FEELINGS", "THEIR ENERGY", "THEIR INTENTIONS", "THEIR STATE OF MIND", "HOW THEY SEE YOU",
    "YOUR ENERGY", "OUTCOME", "PARTNER'S SIGNS", "POSSIBLE INITIALS", "LUCKY NUMBERS", "GUIDANCE 2027",
]  # fmt: skip

SYSTEM = f"""You assist the editor of the YouTube channel TAROT WITH SHREE 111. Shree records a yearly tarot
reading for one zodiac sign in Hindi/Hinglish. You get the reading's transcript as numbered sentences (S<n>)
with times. You write the INFO CARDS: a small panel shown when she starts a topic, with a title and 1-{MAX_LINES}
short English lines that sum up what she says about it. Code checks and converts everything you return.

For every topic of the reading (overall energy, career for job seekers / in a job, business, students,
health, obstacles, love by situation, no contact, their feelings / energy / intentions / state of mind, how
they see you, your energy, outcome, partner's signs, possible initials, lucky numbers, guidance, ...):
- start: the sentence number and the first 3-6 words where she starts the topic, exactly as in the transcript
  (the announcement, e.g. "career ki baat karen to", not the card drawing before it).
- end: the sentence number and the last 3-6 words where she finishes talking about that topic.
- title: UPPER CASE English in the channel's style, at most {MAX_TITLE} characters, parts joined with " • ".
  Titles used before: {"; ".join(TITLES)}.
- lines: 1-{MAX_LINES} lines, each at most {MAX_LINE} characters, plain English (Hindi words in Latin letters
  only for names of remedies or sayings). Each line comes with a quote: the sentence number and 3-12 words,
  exactly as in the transcript, that the line sums up, from where she talks about that topic.
  Write ONLY what she says. Every number, month, year, zodiac sign and initial on a line must be in its
  quote. Lucky numbers, partner's signs and initials: list exactly what she names, joined with " • ".
- NEVER write contact details, phone numbers, WhatsApp, e-mail addresses, handles, links, or the name of
  any other channel or reader on a card.
Never put a card where the transcript says NO CARD (card drawing already on screen there).

Examples of the channel's cards (title: lines):
{chr(10).join(f"  {t}: {' / '.join(ls)}" for t, ls in EXAMPLES)}

Answer only with JSON matching the schema."""

_QUOTE = {
    "type": "object",
    "properties": {"sentence": {"type": "integer"}, "text": {"type": "string"}},
    "required": ["sentence", "text"],
}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "start": _QUOTE,
                    "end": _QUOTE,
                    "lines": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}, "quote": _QUOTE},
                            "required": ["text", "quote"],
                        },
                    },
                },
                "required": ["title", "start", "end", "lines"],
            },
        }
    },
    "required": ["cards"],
}


@dataclass
class Proposal:
    node: str
    version: str
    model: str
    cards: list[CardDecision] = field(default_factory=list)
    support: list[dict[str, Any]] = field(default_factory=list)  # per card: talk end, each line's quote span
    rejected: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        return f"{len(self.cards)} cards, {sum(len(c.lines) for c in self.cards)} lines, {len(self.rejected)} rejected"

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node, "version": self.version, "model": self.model,
            "cards": [c.model_dump() for c in self.cards], "support": self.support,
            "rejected": self.rejected, "usage": self.usage.__dict__, "raw": self.raw,
        }  # fmt: skip


# ---- contacts: only the channel reference file's ------------------------------------------------


@dataclass(frozen=True)
class Contacts:
    emails: frozenset[str] = frozenset()
    handles: frozenset[str] = frozenset()
    facebook: frozenset[str] = frozenset()


def channel_contacts(reference_md: str) -> Contacts:
    """The contact details the channel reference file lists (its Instagram handle, Facebook page name
    and e-mail addresses). Nothing else may appear on a card."""
    emails: set[str] = set()
    handles: set[str] = set()
    fb: set[str] = set()
    for line in reference_md.splitlines():
        low = line.lower()
        emails.update(e.lower() for e in _EMAIL.findall(line))
        if "instagram" in low:
            handles.update(h.lower() for h in _HANDLE.findall(_EMAIL.sub(" ", line)))
        if "facebook" in low and (m := re.search(r"facebook:?\**:?\s*([^(\n]+?)\s*(?:\(|$)", line, re.I)):
            fb.add(m.group(1).strip(" *").lower())
    return Contacts(frozenset(emails), frozenset(handles), frozenset(f for f in fb if f))


def contact_problem(text: str, allowed: Contacts) -> str | None:
    """Why ``text`` may not be on a card (contact details not from the reference, banned names)."""
    rest = text
    for e in allowed.emails:
        rest = re.sub(re.escape(e), " ", rest, flags=re.I)
    if m := _BANNED.search(rest):
        return f"not allowed on a card: {m.group(0)!r}"
    for e in _EMAIL.findall(text):
        if e.lower() not in allowed.emails:
            return f"e-mail {e!r} is not in the channel reference"
    for h in _HANDLE.findall(_EMAIL.sub(" ", text)):
        if h.lower() not in allowed.handles:
            return f"handle {h!r} is not in the channel reference"
    for p in _PHONE.findall(text):
        if sum(c.isdigit() for c in p) >= 7:
            return "a phone number"
    low = text.lower()
    if re.search(r"\binsta(gram)?\b", low) and not any(h in low for h in allowed.handles):
        return "an Instagram mention without the channel's handle"
    if re.search(r"\b(facebook|fb)\b", low) and not any(f in low for f in allowed.facebook):
        return "a Facebook mention without the channel's page"
    return None


def has_allowed_contact(text: str, allowed: Contacts) -> bool:
    low = text.lower()
    return any(x in low for x in (*allowed.emails, *allowed.handles, *allowed.facebook))


# ---- the node -------------------------------------------------------------------------------------


def busy(inp: NodeInput) -> list[tuple[float, float, str]]:
    """What a card must never be on screen with: card drawing (and B-roll when ``AVOID_BROLL``)."""
    out = [(a, b, "card drawing") for a, b in inp.card_drawing]
    if AVOID_BROLL:
        out += [(a, b, "B-roll") for a, b in inp.broll]
    return sorted(out)


def prompt(inp: NodeInput) -> str:
    no = "; ".join(f"[{a:.1f}-{b:.1f}] {k}" for a, b, k in busy(inp)) or "none"
    return (
        "TRANSCRIPT\n"
        + inp.timeline()
        + f"\n\nNO CARD (already on screen there): {no}\n\nReturn cards as JSON."
    )


def propose(inp: NodeInput, llm: Llm) -> Proposal:
    ans = llm.generate_json(tier=TIER, system=SYSTEM, prompt=prompt(inp), schema=SCHEMA)
    p = Proposal(NODE, VERSION, ans.model, usage=ans.usage, raw=ans.data)
    p.cards, p.support, p.rejected = validate_cards(inp, ans.data.get("cards", []))
    return p


def _quote(inp: NodeInput, q: Any, after_word: int = -1, window: int = 3) -> tuple[int, int] | None:
    if not isinstance(q, dict):
        return None
    s = q.get("sentence")
    return inp.find_quote(str(q.get("text", "")), s if isinstance(s, int) else None, after_word, window)


def _title_years_spoken(title: str, inp: NodeInput) -> bool:
    said = " ".join(w.text for w in inp.words.words)
    return all(y in said for y in re.findall(r"\b20\d\d\b", title))


def validate_cards(
    inp: NodeInput, items: list[dict[str, Any]]
) -> tuple[list[CardDecision], list[dict[str, Any]], list[dict[str, Any]]]:
    ws = inp.words.words
    allowed = channel_contacts(inp.channel_reference)
    rejected: list[dict[str, Any]] = []
    cands: list[dict[str, Any]] = []

    def reject(item: Any, why: str, kind: str = "card") -> None:
        rejected.append({"kind": kind, "item": item, "why": why})

    for it in items[: MAX_CARDS + 10]:
        if not isinstance(it, dict):
            reject(it, "not an object")
            continue
        title = re.sub(r"\s+", " ", str(it.get("title", "")).strip()).upper()
        if (why := contact_problem(title, Contacts())) or re.search(r"@|\d{6,}", title):
            reject(it, f"title: {why or 'contact details'}")
            continue
        if not title or len(title) > MAX_TITLE or not _TITLE_OK.match(title):
            reject(it, "title not in the card style")
            continue
        if not _title_years_spoken(title, inp):
            reject(it, "title: a year she never says")
            continue
        first = _quote(inp, it.get("start"))
        if first is None:
            reject(it, "start quote not found")
            continue
        start = ws[first[0]].start
        if not inp.reading[0] - 1e-6 <= start < inp.reading[1]:
            reject(it, "outside the reading")
            continue
        last = _quote(inp, it.get("end"), after_word=first[0] - 1, window=6)
        if last is None or ws[last[1]].end <= start:
            reject(it, "end quote not found after the start")
            continue
        talk_end = min(ws[last[1]].end, start + MAX_TOPIC_S, inp.reading[1])
        lines: list[str] = []
        support: list[dict[str, Any]] = []
        for ln in it.get("lines", []) if isinstance(it.get("lines"), list) else []:
            text = re.sub(r"\s+", " ", str(ln.get("text", "") if isinstance(ln, dict) else "")).strip()
            checked = _line_problem(inp, text, ln, start, talk_end, allowed, "INITIAL" in title)
            if isinstance(checked, str):
                reject({"title": title, "line": ln}, checked, "line")
                continue
            if len(lines) == MAX_LINES:
                reject({"title": title, "line": ln}, f"more than {MAX_LINES} lines", "line")
                continue
            lines.append(text)
            support.append(checked)
        if not lines:
            reject(it, "no line left that is supported by her words")
            continue
        cands.append(
            {"start": start, "talk_end": talk_end, "title": title, "lines": lines, "support": support}
        )

    cards: list[CardDecision] = []
    supports: list[dict[str, Any]] = []
    cands.sort(key=lambda c: c["start"])
    kept: list[dict[str, Any]] = []
    for c in cands:
        if kept and c["start"] < kept[-1]["start"] + MIN_GAP_S:
            reject(c, f"less than {MIN_GAP_S} s after the previous card")
            continue
        kept.append(c)
    spans = busy(inp)
    for k, c in enumerate(kept):
        start, note = c["start"], ""
        inside = next(((a, b, w) for a, b, w in spans if a <= start < b), None)
        if inside is not None and inside[2] == "card drawing" and inside[1] - start <= SHIFT_MAX_S:
            start, note = inside[1], f"start moved to the end of the card drawing at {inside[1]:.2f} s"
            inside = next(((a, b, w) for a, b, w in spans if a <= start < b), None)
        if inside is not None:
            reject(c, f"starts during {inside[2]} ({inside[0]:.1f}-{inside[1]:.1f} s)")
            continue
        want = 12.0 if sum(len(x) for x in c["lines"]) > 90 else (10.0 if len(c["lines"]) >= 3 else 9.0)
        limit = [start + want, c["talk_end"], inp.reading[1]]
        if k + 1 < len(kept):
            limit.append(kept[k + 1]["start"])
        limit += [a for a, _, _ in spans if a >= start]
        end = min(limit)
        dur = int((end - start) * 10) / 10
        if dur < DUR_MIN_S:
            what = min(limit)
            reject(
                c,
                f"only {dur:.1f} s on screen before {_why_end(what, c, kept, k, spans, inp)} (min {DUR_MIN_S})",
            )
            continue
        cards.append(
            CardDecision(
                start=round(start, 2), title=c["title"], lines=c["lines"], duration=min(dur, DUR_MAX_S)
            )
        )
        supports.append({"title": c["title"], "start": round(start, 2), "talk_end": round(c["talk_end"], 2),
                         "lines": c["support"], **({"note": note} if note else {})})  # fmt: skip
    return cards, supports, rejected


def _why_end(t: float, c: dict[str, Any], kept: list[dict[str, Any]], k: int,
             spans: list[tuple[float, float, str]], inp: NodeInput) -> str:  # fmt: skip
    if abs(t - c["talk_end"]) < 1e-9:
        return "she stops talking about it"
    if k + 1 < len(kept) and abs(t - kept[k + 1]["start"]) < 1e-9:
        return "the next card"
    hit = next((w for a, _, w in spans if abs(a - t) < 1e-9), None)
    return hit or "the end of the reading"


def _line_problem(inp: NodeInput, text: str, ln: Any, start: float, talk_end: float, allowed: Contacts,
                  initials: bool) -> str | dict[str, Any]:  # fmt: skip
    """Why a line cannot be on the card, or (when it can) the span of words that supports it."""
    if not text:
        return "empty line"
    if len(text) > MAX_LINE:
        return f"line longer than {MAX_LINE} characters"
    if why := contact_problem(text, allowed):
        return why
    if has_allowed_contact(text, allowed):
        return {"text": text, "from": "channel reference"}
    if _DEVANAGARI.search(text):
        return "not in English"
    q = ln.get("quote") if isinstance(ln, dict) else None
    found = _quote(inp, q, window=4)
    if found is None or found[1] - found[0] + 1 < MIN_QUOTE_WORDS:
        return "quote not found in the transcript"
    ws = inp.words.words
    a, b = ws[found[0]].start, ws[found[1]].end
    if a < start - SUPPORT_SLACK_S or a > talk_end:
        return f"quote at {a:.1f} s is outside the topic ({start:.1f}-{talk_end:.1f} s)"
    said = [w.text for w in ws[found[0] : found[1] + 1]]
    if gone := missing(text, said, initials):
        return "not in the quoted words: " + ", ".join(f"{k} {v}" for k, v in gone)
    return {"text": text, "quote": [round(a, 2), round(b, 2)]}
