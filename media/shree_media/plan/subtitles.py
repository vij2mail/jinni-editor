"""Subtitles on the EDITED timeline (rule of the approved v3 SRT: one line, up to 9 words and 48
characters; a cue runs until the next one starts, unless a long pause or a cut comes first)."""

from collections.abc import Sequence

from shree_contracts import Words

from shree_media.plan.timing import Span, to_edit

MAX_WORDS = 9
MAX_CHARS = 48
HOLD_S = 0.6  # a cue stays this long after its last word before a long gap


def _tc(t: float) -> str:
    ms = round(t * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(words: Words, keeps: Sequence[Span], reading: Span) -> str:
    """Cues for the words spoken in the reading that survive the cut."""
    kept = []
    for w in words.words:
        if reading[0] <= w.start < reading[1]:
            e0, e1 = to_edit(w.start, keeps), to_edit(w.end, keeps)
            if e0 is not None:
                kept.append((w.text, e0, e1 if e1 is not None else e0 + 0.05))
    cues: list[list[tuple[str, float, float]]] = []
    for item in kept:
        cur = cues[-1] if cues else None
        if cur is not None:
            text = " ".join(x[0] for x in [*cur, item])
            gap = item[1] - cur[-1][2]
            if len(cur) < MAX_WORDS and len(text) <= MAX_CHARS and gap < 1.0:
                cur.append(item)
                continue
        cues.append([item])
    lines = []
    for k, cue in enumerate(cues):
        start = cue[0][1]
        nxt = cues[k + 1][0][1] if k + 1 < len(cues) else None
        end = cue[-1][2] + HOLD_S
        if nxt is not None and nxt - cue[-1][2] < 1.0:
            end = nxt
        elif nxt is not None:
            end = min(end, nxt)
        lines.append(f"{k + 1}\n{_tc(start)} --> {_tc(end)}\n{' '.join(x[0] for x in cue)}\n")
    return "\n".join(lines)
