"""Per-run word-timing and subtitle check (cloud profile): finds words squeezed into near-zero time and
subtitles too fast to read, with the timestamps, the reason and what a person should do.

Why: Whisper sometimes skips a stretch of speech; the transcript words it hides are then placed in the
little time that is left and the subtitles flash by (6 of 9 DEV runs checked on Dec 30, 2026 had at
least one such passage before the cloud timing guards in ``shree_media.align``). The guards fix most;
this check holds a run for a person when one still gets through.

Thresholds come from measurements, with a margin so normal fast speech never holds a run:

- ``SQUEEZE_WORDS`` words inside ``SQUEEZE_SPAN_S`` (20 words/s). Her fastest natural stretch on the
  Gemini reading, timed by an independent forced aligner (MMS), was 13.2 words/s over 5 words
  (99th percentile 9.6).
- a subtitle cue over ``SUBTITLE_MAX_CPS`` characters per second (spaces not counted). The owner-
  approved Gemini and Cancer subtitles peak at 36 and 69 (99th percentile 24).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass

from shree_contracts import Words

SQUEEZE_WORDS = 5
SQUEEZE_SPAN_S = 0.25  # 5 words in 0.25 s = 20 words/s
SUBTITLE_MAX_CPS = 75.0

SQUEEZED = "squeezed_words"
FAST_SUBTITLE = "subtitle_too_fast"

_ACTIONS = {
    SQUEEZED: (
        "Listen to the original at {span}. If she says these words there, their subtitles would flash by: "
        "retime those words in words.json (or drop them from the subtitles) before resuming. If the "
        "subtitles there are acceptable, or she does not say these words (a transcript error), add a "
        "timing_accepts entry ({start}-{end}, approved_by) to decisions.json and resume."
    ),
    FAST_SUBTITLE: (
        "Watch the subtitles at {span} (original time). If they cannot be read, the word timing there is "
        "wrong (see any squeezed_words finding nearby): retime those words in words.json before resuming. "
        "If they read well, add a timing_accepts entry ({start}-{end}, approved_by) to decisions.json "
        "and resume."
    ),
}


@dataclass(frozen=True)
class Finding:
    kind: str
    start: float  # original-recording seconds
    end: float
    reason: str
    words: str
    action: str
    accepted: bool = False

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _mmss(t: float) -> str:
    m, s = divmod(t, 60.0)
    return f"{int(m)}:{s:04.1f}"


def _finding(kind: str, start: float, end: float, reason: str, words: str,
             accepts: Sequence[tuple[float, float]]) -> Finding:  # fmt: skip
    span = f"{_mmss(start)}-{_mmss(end)}"
    action = _ACTIONS[kind].format(span=span, start=round(start, 2), end=round(end, 2))
    accepted = any(a <= start + 1e-6 and end <= b + 1e-6 for a, b in accepts)
    return Finding(kind, round(start, 3), round(end, 3), reason, words, action, accepted)


def squeezed(words: Words, span: tuple[float, float] | None = None,
             accepts: Sequence[tuple[float, float]] = ()) -> list[Finding]:  # fmt: skip
    """Passages where ``SQUEEZE_WORDS`` consecutive words fit in ``SQUEEZE_SPAN_S`` (merged)."""
    ws = [w for w in words.words if span is None or span[0] <= w.start < span[1]]
    hits: list[tuple[int, int]] = []
    for i in range(len(ws) - SQUEEZE_WORDS + 1):
        j = i + SQUEEZE_WORDS - 1
        if ws[j].end - ws[i].start < SQUEEZE_SPAN_S:
            if hits and i <= hits[-1][1]:
                hits[-1] = (hits[-1][0], j)
            else:
                hits.append((i, j))
    out = []
    for i, j in hits:
        n, t = j - i + 1, ws[j].end - ws[i].start
        rate = n / max(t, 1e-3)
        reason = (f"{n} words placed in {t:.2f} s ({rate:.0f} words/s; her fastest natural speech "
                  f"is about 13 words/s)")  # fmt: skip
        out.append(_finding(SQUEEZED, ws[i].start, ws[j].end, reason, " ".join(w.text for w in ws[i : j + 1]),
                            accepts))  # fmt: skip
    return out


def _tc(s: str) -> float:
    h, m, rest = s.strip().split(":")
    sec, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000


def edit_to_source(t: float, keeps: Sequence[tuple[float, float]]) -> float:
    """Original-recording seconds of edited time ``t`` (the inverse of ``plan.timing.to_edit``)."""
    done = 0.0
    for a, b in keeps:
        if t <= done + (b - a) + 1e-9:
            return round(a + (t - done), 3)
        done += b - a
    return round(keeps[-1][1], 3) if keeps else t


def check(words: Words, srt: str, keeps: Sequence[tuple[float, float]], reading: tuple[float, float],
          accepts: Sequence[tuple[float, float]] = ()) -> dict[str, object]:  # fmt: skip
    """The whole per-run check (assets-job): squeezed words in the reading + subtitle cues, as a report."""
    found = squeezed(words, reading, accepts)
    found += fast_subtitles(srt, lambda t: edit_to_source(t, keeps), accepts)
    return report(sorted(found, key=lambda f: f.start))


def fast_subtitles(srt: str, to_source: object = None,
                   accepts: Sequence[tuple[float, float]] = ()) -> list[Finding]:  # fmt: skip
    """Cues read faster than ``SUBTITLE_MAX_CPS``. ``to_source`` maps edited to original seconds."""
    out = []
    for block in srt.strip().split("\n\n"):
        lines = block.strip().splitlines()
        if len(lines) < 3:
            continue
        a, b = (_tc(x) for x in lines[1].split(" --> "))
        text = " ".join(lines[2:])
        cps = len(text.replace(" ", "")) / max(b - a, 1e-3)
        if cps > SUBTITLE_MAX_CPS:
            sa, sb = (to_source(a), to_source(b)) if callable(to_source) else (a, b)
            reason = f"subtitle shown {b - a:.2f} s for {len(text)} characters ({cps:.0f} characters/s)"
            out.append(_finding(FAST_SUBTITLE, sa, sb, reason, text, accepts))
    return out


def report(findings: Sequence[Finding]) -> dict[str, object]:
    """What validation.json and a hold file carry: every finding, and whether the run must be held."""
    held = [f for f in findings if not f.accepted]
    return {
        "thresholds": {"squeeze": f"{SQUEEZE_WORDS} words in < {SQUEEZE_SPAN_S} s",
                       "subtitle_max_cps": SUBTITLE_MAX_CPS},  # fmt: skip
        "passed": not held,
        "held": [f.as_dict() for f in held],
        "accepted": [f.as_dict() for f in findings if f.accepted],
    }
