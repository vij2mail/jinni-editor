"""M3-06: B-roll moments (shadow mode).

Narration-synchronized B-roll (channel rule): a clip starts with the phrase it illustrates and fades out
at or before the end of that sentence; the next sentence returns to Shree. The model proposes moments
with quotes; code decides:

* **Times from the words**: the start quote's first word starts the clip; the end quote's last word is
  where the narration it illustrates stops (``sentence_end``), never after the end of the sentence the
  phrase is in (capped there, noted). The plan builder then ends the clip at the pause that follows.
* **Skipped**: phrases under ``MIN_S`` (2 s); unclear boundaries (a word over ``MAX_WORD_S`` long, the
  ASR stretching one word over skipped speech, or no pause / next word at the end); anything outside the
  reading (intro, welcome card, DISCLAIMER, end card are protected), over the greeting (reading start to
  the end of the sun-sign panel), over card drawing / selection / reveal (given as input); overlaps
  between moments. (Info cards may sit over B-roll, as in the approved edits: the card-text node keeps
  its cards clear of B-roll when told to, ``card_text.AVOID_BROLL``.)
* **Emotion and clip**: the emotion must be one of the library's emotion folders. The clip must be a
  library object in that folder (``broll/<Emotion>/...``); when the model's pick is not, code picks the
  least-used clip of that emotion (then by name), noted. Without a library index (no ``broll/`` listing
  given in ``NodeInput.broll_clips``) the moment keeps the emotion only (``clip`` empty,
  ``clip_duration`` ``DEFAULT_CLIP_S``).

The output has the reviewed decisions' shape (``BrollDecision``).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from shree_contracts.decisions import BrollDecision

from shree_orchestrator.nodes.llm import Llm, Usage
from shree_orchestrator.nodes.timeline import PANEL_S, NodeInput, overlaps

NODE = "broll"
VERSION = "broll-v1"
TIER = "flash"

#: the library's emotion folders (shree_jobs.library.EMOTIONS; a test keeps the two in step)
EMOTIONS = ("Anger", "Determination", "Disgust", "Fear", "Happiness", "Love", "Misc", "Neutral",
            "Neutral-calm", "Sadness", "Surprise")  # fmt: skip
MIN_S = 2.0  # place.MIN_BROLL_S
MAX_S = 20.0  # the reviewed moments run 2.0-16.8 s
MAX_WORD_S = 2.0  # a longer word is the ASR stretching one word over speech it skipped: unclear timing
MAX_MOMENTS = 20
PAUSE_S = 0.25  # the plan builder's sentence pause
END_TOLERANCE_S, END_SEARCH_S = 0.15, 0.6  # place.sentence_end: where the sound of the phrase stops
DEFAULT_CLIP_S = 6.0  # the library clips run 5-6 s
GREETING_FALLBACK_S = 60.0  # no sun-sign panel or card known: the first minute of the reading

SYSTEM = f"""You assist the editor of the YouTube channel TAROT WITH SHREE 111. Shree records a yearly tarot
reading for one zodiac sign in Hindi/Hinglish. You get the reading's transcript as numbered sentences (S<n>)
with times. You pick the B-ROLL moments: short stock clips of real people shown over her voice to
illustrate what she says. Code checks and converts everything you return.

A good moment is a concrete, visual phrase about the viewer's life: a new job, a proposal, an argument
at home, studying, meditating, money worries, travel, a reunion. For each moment:
- sentence: the sentence number where the phrase is.
- start_text: the first 3-6 words of the phrase, exactly as in the transcript (the clip starts there).
- end_text: the last 3-6 words of the phrase, exactly as in the transcript, in the SAME sentence (the clip
  fades out there; it never runs into the next sentence). The phrase lasts at least 2 seconds.
- emotion: one of {", ".join(EMOTIONS)}.
- moment: a short English description of what the clip shows (e.g. "job: appreciation & recognition").
- clip: the library clip that fits best, copied exactly from the CLIPS list under that emotion
  (empty when the list is empty).
NEVER pick a phrase during the greeting, while she invokes, shuffles, draws, names or shows cards, or
where the transcript says NO B-ROLL. Skip phrases whose start or end is unclear. Usually 8-14 moments in a
reading, spread over its topics, never two in a row in the same sentence part.

Answer only with JSON matching the schema."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "moments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "sentence": {"type": "integer"},
                    "start_text": {"type": "string"},
                    "end_text": {"type": "string"},
                    "emotion": {"type": "string"},
                    "moment": {"type": "string"},
                    "clip": {"type": "string"},
                },
                "required": ["sentence", "start_text", "end_text", "emotion", "moment", "clip"],
            },
        }
    },
    "required": ["moments"],
}

Clip = tuple[str, float]  # (library object name "broll/<Emotion>/<slug>.mp4", seconds)


@dataclass
class Proposal:
    node: str
    version: str
    model: str
    broll: list[BrollDecision] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        return f"{len(self.broll)} B-roll moments, {len(self.rejected)} rejected"

    def as_dict(self) -> dict[str, Any]:
        return {
            "node": self.node, "version": self.version, "model": self.model,
            "broll": [b.model_dump() for b in self.broll], "notes": self.notes,
            "rejected": self.rejected, "usage": self.usage.__dict__, "raw": self.raw,
        }  # fmt: skip


def emotion_of(name: str) -> str | None:
    want = name.strip().lower()
    return next((e for e in EMOTIONS if e.lower() == want), None)


def catalogue(objects: Sequence[str], seconds: dict[str, float] | None = None) -> list[Clip]:
    """Library clips from a ``broll/`` listing (object names), with their seconds when known."""
    out = []
    for o in sorted(set(objects)):
        parts = o.split("/")
        if len(parts) == 3 and parts[0] == "broll" and emotion_of(parts[1]) and parts[2]:
            out.append((o, float((seconds or {}).get(o, DEFAULT_CLIP_S))))
    return out


def greeting(inp: NodeInput) -> tuple[float, float]:
    """The greeting: from the reading start to the end of the sun-sign panel (else to the first card,
    else the first ``GREETING_FALLBACK_S``)."""
    a = inp.reading[0]
    if inp.sign_panel_start is not None:
        return a, max(a, inp.sign_panel_start + PANEL_S)
    if inp.cards:
        return a, max(a, inp.cards[0][0])
    return a, a + GREETING_FALLBACK_S


def no_broll(inp: NodeInput) -> list[tuple[float, float, str]]:
    g = greeting(inp)
    out = [(g[0], g[1], "greeting")]
    out += [(a, b, "card drawing") for a, b in inp.card_drawing]
    return sorted(out)


def prompt(inp: NodeInput) -> str:
    clips = inp.broll_clips
    no = "; ".join(f"[{a:.1f}-{b:.1f}] {k}" for a, b, k in no_broll(inp))
    by: dict[str, list[str]] = {}
    for name, _ in clips:
        by.setdefault(name.split("/")[1], []).append(name)
    lib = (
        "\n".join(f"  {e}: {', '.join(v)}" for e, v in sorted(by.items()))
        or "  (empty: give the emotion only)"
    )
    return (
        "TRANSCRIPT\n" + inp.timeline() + f"\n\nNO B-ROLL (protected): {no}"
        f"\n\nCLIPS\n{lib}\n\nReturn moments as JSON."
    )


def propose(inp: NodeInput, llm: Llm) -> Proposal:
    ans = llm.generate_json(tier=TIER, system=SYSTEM, prompt=prompt(inp), schema=SCHEMA)
    p = Proposal(NODE, VERSION, ans.model, usage=ans.usage, raw=ans.data)
    p.broll, p.notes, p.rejected = validate_moments(inp, ans.data.get("moments", []))
    return p


def _clear_end(inp: NodeInput, end: float, last_word: int) -> bool:
    """place.sentence_end's rule: a pause starts at (or just after) the end, or the next word does."""
    for a, b in inp.pause_spans:
        if b - a >= PAUSE_S and end - END_TOLERANCE_S <= a <= end + END_SEARCH_S:
            return True
    ws = inp.words.words
    return last_word + 1 < len(ws) and abs(ws[last_word + 1].start - end) <= END_TOLERANCE_S


def validate_moments(
    inp: NodeInput, items: list[dict[str, Any]]
) -> tuple[list[BrollDecision], list[str], list[dict[str, Any]]]:
    clips = inp.broll_clips
    ws, ss = inp.words.words, inp.sentences.sentences
    rejected: list[dict[str, Any]] = []
    notes: list[str] = []
    cands: list[dict[str, Any]] = []
    blocked = no_broll(inp)

    def reject(item: Any, why: str) -> None:
        rejected.append({"kind": "broll", "item": item, "why": why})

    sent_of: dict[int, int] = {}
    for n_s, s in enumerate(ss):
        for w in range(s.first_word, s.last_word + 1):
            sent_of[w] = n_s
    for it in items[: MAX_MOMENTS + 10]:
        if not isinstance(it, dict):
            reject(it, "not an object")
            continue
        emotion = emotion_of(str(it.get("emotion", "")))
        if emotion is None:
            reject(it, f"emotion not one of the library's folders ({', '.join(EMOTIONS)})")
            continue
        n = it.get("sentence")
        near = n if isinstance(n, int) else None
        first = inp.find_quote(str(it.get("start_text", "")), near)
        if first is None:
            reject(it, "start quote not found")
            continue
        last = inp.find_quote(str(it.get("end_text", "")), near, after_word=first[0] - 1)
        if last is None or last[1] < first[0]:
            reject(it, "end quote not found after the start")
            continue
        k = sent_of.get(first[0])
        end_word, note = last[1], ""
        if k is not None and end_word > ss[k].last_word:
            end_word, note = ss[k].last_word, "end moved back to the end of the sentence"
        start, end = ws[first[0]].start, ws[end_word].end
        if any(w.end - w.start > MAX_WORD_S for w in ws[first[0] : end_word + 1]):
            reject(it, f"unclear word timing (a word over {MAX_WORD_S} s)")
            continue
        if not _clear_end(inp, end, end_word):
            reject(it, "unclear end: no pause or next word where the phrase ends")
            continue
        if end - start < MIN_S:
            reject(it, f"phrase only {end - start:.1f} s (min {MIN_S})")
            continue
        if end - start > MAX_S:
            reject(it, f"phrase {end - start:.1f} s (max {MAX_S})")
            continue
        if not (inp.reading[0] <= start and end <= inp.reading[1]):
            reject(it, "outside the reading (protected)")
            continue
        if hit := next(((a, b, w) for a, b, w in blocked if start < b and a < end), None):
            reject(it, f"over the {hit[2]} ({hit[0]:.1f}-{hit[1]:.1f} s)")
            continue
        cands.append({"start": start, "end": end, "emotion": emotion, "it": it, "note": note,
                      "phrase": " ".join(w.text for w in ws[first[0] : end_word + 1])})  # fmt: skip

    used: Counter[str] = Counter()
    lib = {name: sec for name, sec in clips}
    out: list[BrollDecision] = []
    for c in sorted(cands, key=lambda x: x["start"]):
        if out and overlaps(c["start"], c["end"], [(b.phrase_start, b.sentence_end) for b in out]):
            reject(c["it"], "overlaps another moment")
            continue
        if len(out) == MAX_MOMENTS:
            reject(c["it"], f"more than {MAX_MOMENTS} moments")
            continue
        emotion, pick = c["emotion"], str(c["it"].get("clip", "")).strip()
        if not clips:
            clip, seconds = "", DEFAULT_CLIP_S
        elif pick in lib and pick.split("/")[1] == emotion:
            clip, seconds = pick, lib[pick]
        else:
            mine = sorted((used[n], n) for n in lib if n.split("/")[1] == emotion)
            if not mine:
                reject(c["it"], f"the library has no {emotion} clip")
                continue
            clip, seconds = mine[0][1], lib[mine[0][1]]
            notes.append(
                f"{c['start']:.2f} s: clip {pick!r} not in the library's {emotion} folder: picked {clip}"
            )
        used[clip] += 1
        if c["note"]:
            notes.append(f"{c['start']:.2f} s: {c['note']}")
        moment = str(c["it"].get("moment", "")).strip()[:80] or emotion.lower()
        out.append(BrollDecision(phrase_start=round(c["start"], 3), sentence_end=round(c["end"], 3),
                                 phrase=c["phrase"][:200], emotion=emotion, moment=moment, clip=clip,
                                 clip_duration=seconds))  # fmt: skip
    if not clips:
        notes.append("no library index: emotion only (clip empty)")
    return out, notes, rejected
