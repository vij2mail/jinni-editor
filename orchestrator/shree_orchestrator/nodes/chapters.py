"""M3-03: chapters + sun sign (shadow mode).

* **Sun sign**: which sign the reading is for, and where she first greets that sign's people (the
  sun-sign panel appears there). Code checks the sign against the twelve, finds the quote in the words
  and keeps the panel inside the reading.
* **Chapters**: where each topic of the reading starts (overall energy, career, business, students,
  health, love by situation, no contact, guidance, ...) with a short title in the channel's card style.
  The info cards (#31 writes their lines) open at these starts. Code finds each start quote, keeps
  chapters inside the reading, in order and at least ``MIN_GAP_S`` apart, and checks the titles
  (upper case, short, no contact details: those come only from the channel reference).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from shree_contracts.decisions import PanelDecision

from shree_orchestrator.nodes.llm import Llm, Usage
from shree_orchestrator.nodes.timeline import NodeInput

NODE = "chapters"
VERSION = "chapters-v1"
TIER = "pro"

SIGNS = {  # English -> Hindi name on the panel ("SINGH • LEO")
    "aries": "MESH", "taurus": "VRISHABH", "gemini": "MITHUN", "cancer": "KARK", "leo": "SINGH",
    "virgo": "KANYA", "libra": "TULA", "scorpio": "VRISHCHIK", "sagittarius": "DHANU",
    "capricorn": "MAKAR", "aquarius": "KUMBH", "pisces": "MEEN",
}  # fmt: skip
MIN_GAP_S = 4.0  # reviewed cards come as close as ~5 s (a topic and its follow-up)
MAX_CHAPTERS = 24
MAX_TITLE = 32
# a title never carries contact details or links (contacts only from the channel reference file)
_NO_CONTACT = re.compile(r"@|https?://|www\.|\d{6,}|whatsapp|insta|facebook|gmail|email|\bcall\b", re.I)
_TITLE_OK = re.compile(r"^[A-Z0-9 •&'\u2019\-/]+$")

# the channel's card titles on the dev set (reviewed Gemini, Leo, Taurus, Virgo): style, not a closed list
TITLE_STYLE = [
    "OVERALL ENERGY 2027", "CAREER • JOB SEEKERS", "CAREER • IN A JOB", "BUSINESS", "STUDENTS", "HEALTH",
    "LOVE • SINGLES", "LOVE • CRUSH", "LOVE • IN CONTACT", "LOVE • MARRIED", "NO CONTACT",
    "NO CONTACT • OUTCOME", "OBSTACLES", "THEIR FEELINGS", "HOW THEY SEE YOU", "YOUR ENERGY",
    "GUIDANCE 2027", "LUCKY NUMBERS",
]  # fmt: skip

SYSTEM = f"""You assist the editor of the YouTube channel TAROT WITH SHREE 111. Shree records a yearly tarot
reading for one zodiac sign in Hindi/Hinglish. You get the reading's transcript as numbered sentences (S<n>)
with times. Code checks and converts everything you return.

1. SIGN: the zodiac sign this reading is for (one of: {", ".join(SIGNS)}), and where she first
   greets that sign's people or names the sign the reading is for ("hello to my Leos", "Singh rashi
   walon ke liye"): quote 3-6 words there exactly as in the transcript, with the sentence number.

2. CHAPTERS: every place a new topic of the reading starts, in order: e.g. the overall energy of the
   year, career (job seekers / in a job), business, students, health, love by situation (singles,
   crush, in contact, married), no contact, partners' feelings, obstacles, guidance, lucky numbers.
   For each: quote the first 3-6 words where she starts that topic, with the sentence number, and a
   title in the channel's card style: UPPER CASE English, at most {MAX_TITLE} characters, parts joined
   with " • ". Titles used before: {"; ".join(TITLE_STYLE)}. Use a new title when the topic is new.
   Start at the topic's announcement (e.g. "career ki baat karen to"), not at the card drawing before it.
   Never put names, handles, links or phone numbers in a title.

Answer only with JSON matching the schema."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sign": {"type": "string"},
        "sign_sentence": {"type": "integer"},
        "sign_text": {"type": "string"},
        "chapters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "sentence": {"type": "integer"},
                    "start_text": {"type": "string"},
                    "title": {"type": "string"},
                },
                "required": ["sentence", "start_text", "title"],
            },
        },
    },
    "required": ["sign", "sign_sentence", "sign_text", "chapters"],
}


@dataclass
class Chapter:
    start: float
    title: str


@dataclass
class Proposal:
    node: str
    version: str
    model: str
    sign_panel: PanelDecision | None = None
    chapters: list[Chapter] = field(default_factory=list)
    reading: str = ""
    rejected: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw: dict[str, Any] = field(default_factory=dict)

    # shared shape with the retakes node (shadow records, cost)
    retakes: list[Any] = field(default_factory=list)
    card_drawing: list[Any] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node, "version": self.version, "model": self.model,
            "sign_panel": self.sign_panel.model_dump() if self.sign_panel else None,
            "chapters": [{"start": c.start, "title": c.title} for c in self.chapters],
            "reading": self.reading, "rejected": self.rejected, "usage": self.usage.__dict__, "raw": self.raw,
        }  # fmt: skip


def prompt(inp: NodeInput) -> str:
    return "TRANSCRIPT\n" + inp.timeline() + "\n\nReturn sign, sign_sentence, sign_text and chapters as JSON."


def year_of(inp: NodeInput) -> str:
    """The year the reading is for: the most frequent 20xx she says (the panel's subtitle)."""
    years = re.findall(r"\b(20[2-4]\d)\b", " ".join(w.text for w in inp.words.words))
    return max(set(years), key=years.count) if years else ""


def propose(inp: NodeInput, llm: Llm) -> Proposal:
    ans = llm.generate_json(tier=TIER, system=SYSTEM, prompt=prompt(inp), schema=SCHEMA)
    p = Proposal(NODE, VERSION, ans.model, usage=ans.usage, raw=ans.data)
    p.sign_panel, p.reading, rej1 = validate_sign(inp, ans.data)
    p.chapters, rej2 = validate_chapters(inp, ans.data.get("chapters", []))
    p.rejected = rej1 + rej2
    return p


def validate_sign(
    inp: NodeInput, data: dict[str, Any]
) -> tuple[PanelDecision | None, str, list[dict[str, Any]]]:
    sign = str(data.get("sign", "")).strip().lower()
    if sign not in SIGNS:
        return None, "", [{"kind": "sign", "item": data.get("sign"), "why": "not one of the twelve signs"}]
    found = inp.find_quote(str(data.get("sign_text", "")), data.get("sign_sentence"))
    if found is None:
        return None, "", [{"kind": "sign", "item": data.get("sign_text"), "why": "sign quote not found"}]
    start = inp.words.words[found[0]].start
    if not inp.reading[0] - 1e-6 <= start < inp.reading[1]:
        return None, "", [{"kind": "sign", "item": data.get("sign_text"), "why": "outside the reading"}]
    year = year_of(inp)
    hindi = SIGNS[sign]
    panel = PanelDecision(start=round(start, 2), title=f"{hindi} • {sign.upper()}", subtitle=year, sign=sign)
    return panel, f"{hindi.title()} ({sign.title()}) {year}".strip(), []


def validate_chapters(
    inp: NodeInput, items: list[dict[str, Any]]
) -> tuple[list[Chapter], list[dict[str, Any]]]:
    out: list[Chapter] = []
    rejected: list[dict[str, Any]] = []
    for it in items[: MAX_CHAPTERS + 10]:
        title = re.sub(r"\s+", " ", str(it.get("title", "")).strip()).upper()
        if not title or len(title) > MAX_TITLE or not _TITLE_OK.match(title) or _NO_CONTACT.search(title):
            rejected.append(
                {
                    "kind": "chapter",
                    "item": it,
                    "why": "title not in the card style or carries contact details",
                }
            )
            continue
        found = inp.find_quote(str(it.get("start_text", "")), it.get("sentence"))
        if found is None:
            rejected.append({"kind": "chapter", "item": it, "why": "start quote not found"})
            continue
        start = inp.words.words[found[0]].start
        if not inp.reading[0] - 1e-6 <= start < inp.reading[1]:
            rejected.append({"kind": "chapter", "item": it, "why": "outside the reading"})
            continue
        if out and start < out[-1].start + MIN_GAP_S:
            rejected.append(
                {
                    "kind": "chapter",
                    "item": it,
                    "why": f"less than {MIN_GAP_S} s after the previous chapter (or out of order)",
                }
            )
            continue
        out.append(Chapter(round(start, 2), title))
    if len(out) > MAX_CHAPTERS:
        rejected += [
            {"kind": "chapter", "item": c.__dict__, "why": f"more than {MAX_CHAPTERS} chapters"}
            for c in out[MAX_CHAPTERS:]
        ]
        out = out[:MAX_CHAPTERS]
    return out, rejected
