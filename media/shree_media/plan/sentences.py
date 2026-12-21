"""Sentences from the aligned words: a sentence ends at a pause of at least ``SENTENCE_PAUSE_S``.

transcribe.so gives no sentence punctuation for these readings, so pauses decide. Using the
same 0.25 s as camera cuts means a B-roll clip may end a little early, never late.
"""

from collections.abc import Sequence

from shree_contracts import Sentences, Words
from shree_contracts.analysis import Sentence

from shree_media.plan.timing import Span

SENTENCE_PAUSE_S = 0.25


def build_sentences(
    words: Words, pauses: Sequence[Span], *, min_pause: float = SENTENCE_PAUSE_S
) -> Sentences:
    breaks = sorted((a, b) for a, b in pauses if b - a >= min_pause)
    out: list[Sentence] = []
    first = 0
    bi = 0
    ws = words.words
    for k in range(len(ws)):
        last = k == len(ws) - 1
        nxt = None if last else ws[k + 1]
        cut = last
        end = ws[k].end
        if nxt is not None:
            while bi < len(breaks) and breaks[bi][1] <= ws[k].end:
                bi += 1
            # a long pause between this word and the next ends the sentence
            cut = bi < len(breaks) and ws[k].end - 0.05 <= breaks[bi][0] and breaks[bi][1] <= nxt.start + 0.05
            if cut:  # the sound stops where the pause starts
                end = max(ws[k].end, min(breaks[bi][0], nxt.start))
        if cut:
            text = " ".join(w.text for w in ws[first : k + 1])
            start = ws[first].start if not out else max(ws[first].start, out[-1].end)
            out.append(
                Sentence(start=start, end=max(end, start + 0.01), text=text, first_word=first, last_word=k)
            )
            first = k + 1
    return Sentences(videoId=words.videoId, sourceSha256=words.sourceSha256, sentences=out)
