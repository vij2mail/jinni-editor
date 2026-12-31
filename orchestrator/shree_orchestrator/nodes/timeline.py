"""What a node sees, and how its quotes become times.

The model gets the reading as numbered sentences with their times and the pauses between them; it
answers with quotes (and sentence numbers). Code finds each quote in the words, so every time a node
proposes comes from the audio-anchored word timeline, never from the model.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from typing import Any

from shree_contracts import Pauses, Sentences, Words

_PUNCT = re.compile(r"[\s\u0964\u0965.,!?;:'\"()\[\]{}\-\u2013\u2014\u2026]+")
TIMELINE_PAUSE_S = 1.0  # pauses at least this long are written into the timeline


def normalise(text: str) -> str:
    """Spelling-tolerant key (as shree_media.align): NFC, no punctuation, nukta dropped, chandrabindu
    -> anusvara."""
    t = unicodedata.normalize("NFC", text).lower()
    t = _PUNCT.sub("", t)
    return t.replace("\u093c", "").replace("\u0901", "\u0902")


def _sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if min(len(a), len(b)) <= 2:
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


@dataclass(frozen=True)
class NodeInput:
    video_id: str
    words: Words
    sentences: Sentences
    pauses: Pauses
    reading: tuple[float, float]  # reading start .. THANK YOU end card start (protected outside)
    # what is already decided for this recording (shadow mode: the reviewed decisions), so a node can
    # keep clear of it: card-drawing spans, B-roll and info cards on screen, the sun-sign panel's start
    card_drawing: tuple[tuple[float, float], ...] = ()
    broll: tuple[tuple[float, float], ...] = ()
    cards: tuple[tuple[float, float], ...] = ()
    sign_panel_start: float | None = None
    channel_reference: str = ""  # library channel/reference.md: the only source of contact details
    broll_clips: tuple[tuple[str, float], ...] = ()  # library B-roll clips: (object name, seconds)

    @property
    def pause_spans(self) -> list[tuple[float, float]]:
        return [(p.start, p.end) for p in self.pauses.pauses]

    def reading_sentences(self) -> list[tuple[int, object]]:
        a, b = self.reading
        return [(k, s) for k, s in enumerate(self.sentences.sentences) if a - 0.5 <= s.start < b]

    def timeline_pauses(self, min_pause_s: float = TIMELINE_PAUSE_S) -> list[tuple[float, float]]:
        """The pauses >= ``min_pause_s`` inside the reading, in order: the timeline's P<n>."""
        a, b = self.reading
        return [p for p in sorted(self.pause_spans) if a <= p[0] and p[1] <= b and p[1] - p[0] >= min_pause_s]

    def timeline(self, min_pause_s: float = TIMELINE_PAUSE_S) -> str:
        """Numbered sentences with times, and the numbered pauses >= ``min_pause_s`` where they fall (a node
        that numbers pauses must validate with the same ``min_pause_s``)."""
        lines = [f"READING {self.reading[0]:.1f}-{self.reading[1]:.1f} s (outside it: protected, never cut)"]
        pauses = list(enumerate(self.timeline_pauses(min_pause_s)))
        k_p = 0
        for k, s in self.reading_sentences():
            while k_p < len(pauses) and pauses[k_p][1][0] < s.start - 0.05:  # type: ignore[attr-defined]
                n, (p0, p1) = pauses[k_p]
                lines.append(f"   P{n} pause {p1 - p0:.1f} s [{p0:.1f}-{p1:.1f}]")
                k_p += 1
            inside = []
            while k_p < len(pauses) and pauses[k_p][1][1] <= s.end + 0.05:  # type: ignore[attr-defined]
                n, (p0, p1) = pauses[k_p]
                inside.append(f"P{n} {p1 - p0:.1f} s at {p0:.1f}")
                k_p += 1
            extra = f"  (pauses inside: {', '.join(inside)})" if inside else ""
            lines.append(f"S{k} [{s.start:.1f}-{s.end:.1f}] {s.text}{extra}")  # type: ignore[attr-defined]
        for n, (p0, p1) in pauses[k_p:]:
            lines.append(f"   P{n} pause {p1 - p0:.1f} s [{p0:.1f}-{p1:.1f}]")
        return "\n".join(lines)

    def find_quote(self, quote: str, near_sentence: int | None = None, after_word: int = -1,
                   window: int = 3) -> tuple[int, int] | None:  # fmt: skip
        """Word index range [first, last] of ``quote`` in the transcript (fuzzy, word by word), searched
        in sentences ``near_sentence`` +- ``window`` when given, starting after ``after_word``."""
        q = [normalise(w) for w in quote.split() if normalise(w)]
        if not q:
            return None
        ws = self.words.words
        lo, hi = 0, len(ws)
        if near_sentence is not None and 0 <= near_sentence < len(self.sentences.sentences):
            ss = self.sentences.sentences
            lo = ss[max(0, near_sentence - window)].first_word
            hi = ss[min(len(ss) - 1, near_sentence + window)].last_word + 1
        lo = max(lo, after_word + 1)
        keys = [normalise(w.text) for w in ws]
        best: tuple[float, int] | None = None
        for i in range(lo, max(lo, hi - len(q) + 1)):
            score = sum(_sim(q[k], keys[i + k]) for k in range(len(q))) / len(q)
            if best is None or score > best[0] + 1e-9:
                best = (score, i)
        if best is None or best[0] < 0.8:
            return None
        return best[1], best[1] + len(q) - 1

    def pause_before(self, word: int, tol: float = 0.3) -> tuple[float, float] | None:
        t = self.words.words[word].start
        cands = [p for p in self.pause_spans if abs(p[1] - t) <= tol]
        return max(cands, key=lambda p: p[1] - p[0]) if cands else None

    def pauses_between(self, a: float, b: float) -> list[tuple[float, float]]:
        return [p for p in self.pause_spans if p[0] >= a - 0.05 and p[1] <= b + 0.05]


CARD_DEFAULT_S = 10.0  # the plan builder's default for a card without a duration (3 lines; 9 s for fewer)
PANEL_S = 8.5  # the sun-sign panel's time on screen (shree_media.plan.place)


def card_seconds(card: Any) -> float:
    """How long a reviewed info card is on screen (the plan builder's rule)."""
    lines = card.get("lines", []) if isinstance(card, dict) else card.lines
    dur = card.get("duration") if isinstance(card, dict) else card.duration
    return float(dur or (CARD_DEFAULT_S if len(lines) >= 3 else 9.0))


def with_decided(inp: NodeInput, decisions: Any, channel_reference: str = "") -> NodeInput:
    """``inp`` plus what is decided for the recording (an ``EditDecisions`` or its JSON dict)."""
    d = decisions if isinstance(decisions, dict) else decisions.model_dump()
    panel = d.get("sign_panel") or {}
    return replace(
        inp,
        card_drawing=tuple(sorted((float(c["start"]), float(c["end"])) for c in d.get("card_drawing", []))),
        broll=tuple(
            sorted(
                (
                    float(b["phrase_start"]),
                    min(float(b["sentence_end"]), float(b["phrase_start"]) + float(b["clip_duration"])),
                )
                for b in d.get("broll", [])
            )
        ),
        cards=tuple(
            sorted((float(c["start"]), float(c["start"]) + card_seconds(c)) for c in d.get("cards", []))
        ),
        sign_panel_start=float(panel["start"]) if panel.get("start") is not None else None,
        channel_reference=channel_reference or inp.channel_reference,
    )


def overlaps(a: float, b: float, spans: Sequence[tuple[float, float]]) -> tuple[float, float] | None:
    """The first of ``spans`` that overlaps ``[a, b)``."""
    return next(((s, e) for s, e in spans if a < e and s < b), None)


def words_similarity(a: Sequence[str], b: Sequence[str]) -> float:
    """How alike two word runs are (0..1), position by position on the shorter run."""
    a2, b2 = [normalise(x) for x in a], [normalise(x) for x in b]
    n = min(len(a2), len(b2))
    if n == 0:
        return 0.0
    return sum(_sim(a2[k], b2[k]) for k in range(n)) / n


def shared_share(run: Sequence[str], pool: Sequence[str], min_sim: float = 0.85) -> float:
    """Share of ``run``'s words that also occur (fuzzily) in ``pool``."""
    keys = [normalise(x) for x in pool]
    hits = sum(1 for w in run if any(_sim(normalise(w), k) >= min_sim for k in keys))
    return hits / len(run) if run else 0.0
