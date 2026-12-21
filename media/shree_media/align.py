"""Audio-anchored word timeline: transcript TEXT (transcribe.so) on Whisper TIMES.

transcribe.so has the better words but its times drift locally (on the Gemini reading by up to
19 s around long silences); unprompted Whisper has reliable times but misses words. So:

1. **Coarse map**: only confident pairs (identical words of >= 4 letters) within ``COARSE_WINDOW_S``
   of each other; their heaviest monotonic chain gives a piecewise-linear map from transcript
   time to audio time. (On the Gemini reading the drift reached 47 s.) The drift jumps at
   silences rather than sliding, so a word between two coarse pairs is expected near the offset
   of EITHER neighbour, not an interpolation of both.
2. **Fine match**: every transcript word is compared (normalised Devanagari/Latin, fuzzy) with
   the Whisper words within ``FINE_WINDOW_S`` of where the coarse map puts it; the heaviest chain
   of pairs increasing in both sequences (a weighted longest-increasing-subsequence, O(P log P))
   picks one consistent set of anchors.
3. **Clean-up**: anchors that would squeeze the words between them faster than ``MAX_WPS``
   words per second are dropped (the weaker one goes); **forced anchors** (known times, e.g.
   where the reading starts) win over everything.
4. **Pause-aware retime**: anchored words take Whisper's times; the words between two anchors
   are spread over the speech between them in proportion to their length, skipping every
   detected pause, so no word is placed inside a silence. Words before the first / after the
   last anchor keep the transcript's spacing, shifted by that anchor's offset.

The result is monotonic and non-overlapping by construction (``Words`` validates it).
"""

import bisect
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import pairwise

from shree_contracts import AsrTranscript, Words
from shree_contracts.analysis import Word, WordSource

COARSE_WINDOW_S = 70.0  # transcribe.so drift seen: up to 47 s
FINE_WINDOW_S = 8.0
MIN_SIM = 0.75
MAX_WPS = 9.0  # faster than this between two anchors means one anchor is wrong
MIN_WORD_S = 0.04
_PUNCT = re.compile(r"[\s\u0964\u0965.,!?;:'\"()\[\]{}\-\u2013\u2014\u2026]+")


def normalise(text: str) -> str:
    """Spelling-tolerant key: NFC, no punctuation, nukta dropped, chandrabindu -> anusvara."""
    t = unicodedata.normalize("NFC", text).lower()
    t = _PUNCT.sub("", t)
    return t.replace("\u093c", "").replace("\u0901", "\u0902")


def similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if min(len(a), len(b)) <= 2:  # short words must match exactly
        return 0.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


@dataclass(frozen=True)
class Anchor:
    i: int  # transcript word index
    j: int  # whisper word index (-1 for a forced anchor)
    start: float
    end: float
    weight: float


def candidate_pairs(
    asr: AsrTranscript,
    whisper: AsrTranscript,
    *,
    window: float,
    expected: Sequence[Sequence[float]] | None = None,
    confident_only: bool = False,
) -> list[Anchor]:
    """Pairs (transcript word, Whisper word) that look alike and lie within ``window`` seconds of
    where the transcript word is expected (its own time, or any of ``expected[i]``)."""
    wk = [normalise(w.text) for w in whisper.words]
    ws = [w.start for w in whisper.words]
    out: list[Anchor] = []
    for i, w in enumerate(asr.words):
        key = normalise(w.text)
        if not key or (confident_only and len(key) < 4):
            continue
        centres = expected[i] if expected is not None else (w.start,)
        seen: set[int] = set()
        for t in centres:
            lo = bisect.bisect_left(ws, t - window)
            hi = bisect.bisect_right(ws, t + window)
            for j in range(lo, hi):
                if j in seen:
                    continue
                seen.add(j)
                s = 1.0 if key == wk[j] else 0.0 if confident_only else similarity(key, wk[j])
                if s >= MIN_SIM:
                    dist = min(abs(ws[j] - c) for c in centres)
                    near = 1.0 - min(dist, window) / (2 * window)  # 0.5..1: prefer the closer one
                    ww = whisper.words[j]
                    out.append(Anchor(i, j, ww.start, ww.end, s * near))
    return out


def coarse_map(asr: AsrTranscript, chain: Sequence[Anchor]) -> list[tuple[float, ...]]:
    """Where each transcript word is expected in the audio: its time shifted by the offset of the
    coarse pair before it and of the one after it (one centre if both agree within 2 s)."""
    if not chain:
        return [(w.start,) for w in asr.words]
    ks = [a.i for a in chain]
    offs = [a.start - asr.words[a.i].start for a in chain]
    out: list[tuple[float, ...]] = []
    for i, w in enumerate(asr.words):
        r = bisect.bisect_left(ks, i)
        on_pair = r < len(ks) and ks[r] == i
        near = [offs[r]] if on_pair else [offs[x] for x in (r - 1, r) if 0 <= x < len(ks)]
        if len(near) == 2 and abs(near[0] - near[1]) < 2.0:
            near = [(near[0] + near[1]) / 2]
        out.append(tuple(w.start + o for o in near))
    return out


def best_chain(pairs: Sequence[Anchor]) -> list[Anchor]:
    """Max-weight subsequence strictly increasing in both i and j (Fenwick tree on j)."""
    if not pairs:
        return []
    js = sorted({p.j for p in pairs})
    rank = {j: k + 1 for k, j in enumerate(js)}
    n = len(js)
    tree_w = [0.0] * (n + 1)
    tree_p = [-1] * (n + 1)
    order = sorted(range(len(pairs)), key=lambda k: (pairs[k].i, -pairs[k].j))  # same i: no chaining
    best = [0.0] * len(pairs)
    prev = [-1] * len(pairs)

    def query(r: int) -> tuple[float, int]:
        bw, bp = 0.0, -1
        while r > 0:
            if tree_w[r] > bw:
                bw, bp = tree_w[r], tree_p[r]
            r -= r & -r
        return bw, bp

    def update(r: int, w: float, k: int) -> None:
        while r <= n:
            if w > tree_w[r]:
                tree_w[r], tree_p[r] = w, k
            r += r & -r

    for k in order:
        r = rank[pairs[k].j]
        bw, bp = query(r - 1)
        best[k], prev[k] = bw + pairs[k].weight, bp
        update(r, best[k], k)
    k = max(range(len(pairs)), key=lambda x: best[x])
    chain: list[Anchor] = []
    while k != -1:
        chain.append(pairs[k])
        k = prev[k]
    return chain[::-1]


def _too_fast(a: Anchor, b: Anchor) -> bool:
    words_between = b.i - a.i - 1
    room = b.start - a.end
    return room < 0 or words_between > MAX_WPS * room + 1


def clean_anchors(chain: list[Anchor], forced: Sequence[Anchor] = ()) -> list[Anchor]:
    """Drop anchors that make the words between neighbours impossibly fast; forced ones stay."""
    forced_i = {f.i for f in forced}
    anchors = sorted([a for a in chain if a.i not in forced_i] + list(forced), key=lambda a: a.i)
    changed = True
    while changed:
        changed = False
        for k in range(len(anchors) - 1):
            a, b = anchors[k], anchors[k + 1]
            if _too_fast(a, b):
                if a.j < 0 and b.j < 0:  # two forced anchors disagree: keep both
                    continue
                drop = k + 1 if a.j < 0 else k if b.j < 0 else (k if a.weight < b.weight else k + 1)
                anchors.pop(drop)
                changed = True
                break
    return anchors


def _speech(a: float, b: float, pauses: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """[a, b] minus the pauses inside it."""
    out: list[tuple[float, float]] = []
    pos = a
    for p0, p1 in pauses:
        if p1 <= pos or p0 >= b:
            continue
        if p0 > pos:
            out.append((pos, p0))
        pos = max(pos, p1)
    if b > pos:
        out.append((pos, b))
    return out or [(a, b)]  # all pause: fall back to the whole gap


def spread(
    texts: Sequence[str], a: float, b: float, pauses: Sequence[tuple[float, float]]
) -> list[tuple[float, float]]:
    """Place words in order over the speech in [a, b], by length, never inside a pause. (Using the
    transcript's own spacing instead was measured worse on the Gemini reading: p90 1.01 vs 0.90 s.)"""
    if not texts:
        return []
    if b - a < MIN_WORD_S * len(texts):  # no room: tiny equal slots, still in order
        step = max(b - a, 1e-3 * len(texts)) / len(texts)
        return [(a + k * step, a + (k + 1) * step) for k in range(len(texts))]
    parts = _speech(a, b, pauses)
    total = sum(q - p for p, q in parts)
    weights = [len(normalise(t)) + 1 for t in texts]
    scale = total / sum(weights)
    out: list[tuple[float, float]] = []
    seg, used = 0, 0.0  # current speech part, seconds used in it
    for wgt in weights:
        need = wgt * scale
        p, q = parts[seg]
        if used + need > (q - p) + 1e-9 and seg + 1 < len(parts) and used > 0:
            seg, used = seg + 1, 0.0  # does not fit: start the word after the pause
            p, q = parts[seg]
        s = p + used
        e = min(q, s + need) if seg + 1 < len(parts) else s + need
        out.append((s, max(e, s + 1e-3)))
        used += e - s
    # keep inside [a, b] (rounding, or a squeezed last part)
    return [(min(max(s, a), b), min(max(e, a), b)) for s, e in out]


def align(
    asr: AsrTranscript,
    whisper: AsrTranscript,
    pauses: Sequence[tuple[float, float]],
    *,
    duration: float,
    forced: Sequence[tuple[int, float, float]] = (),
) -> Words:
    """``forced``: (transcript word index, start, end) known for certain."""
    if asr.sourceSha256 != whisper.sourceSha256:
        raise ValueError("ASR and Whisper are from different recordings")
    pauses = sorted(pauses)
    forced_a = [Anchor(i, -1, s, e, float("inf")) for i, s, e in forced]
    coarse = clean_anchors(
        best_chain(candidate_pairs(asr, whisper, window=COARSE_WINDOW_S, confident_only=True))
    )
    expected = coarse_map(asr, coarse)
    fine = best_chain(candidate_pairs(asr, whisper, window=FINE_WINDOW_S, expected=expected))
    anchors = clean_anchors(fine, forced_a)
    n = len(asr.words)
    times: list[tuple[float, float] | None] = [None] * n
    kind: list[WordSource] = [WordSource.REDISTRIBUTED] * n
    conf: list[float | None] = [None] * n
    for an in anchors:
        times[an.i] = (an.start, an.end)
        kind[an.i] = WordSource.ANCHOR if an.j < 0 else WordSource.WHISPER
        conf[an.i] = 1.0 if an.j < 0 else round(min(1.0, an.weight), 3)

    # gaps between anchors (and before the first / after the last one)
    edges = [-1, *[a.i for a in anchors], n]
    for left, right in pairwise(edges):
        idx = list(range(left + 1, right))
        if not idx:
            continue
        lt = times[left][1] if left >= 0 and times[left] else None
        rt = times[right][0] if right < n and times[right] else None
        if lt is None or rt is None:
            # before the first / after the last anchor (or none at all): the transcript's own
            # spacing, shifted by the neighbouring anchor's offset; the final pass keeps order
            off = 0.0
            if rt is not None:
                off = rt - asr.words[right].start
            elif lt is not None:
                off = lt - asr.words[left].end
            for k in idx:
                w = asr.words[k]
                s0 = min(max(0.0, w.start + off), duration)
                times[k] = (s0, min(max(s0, w.end + off), duration))
                if rt is not None:
                    times[k] = (min(times[k][0], rt), min(times[k][1], rt))
            continue
        for k, (s, e) in zip(idx, spread([asr.words[k].text for k in idx], lt, rt, pauses), strict=True):
            times[k] = (s, e)

    # final pass: monotonic, non-overlapping, inside the recording
    words: list[Word] = []
    prev_end = 0.0
    for k, w in enumerate(asr.words):
        t = times[k]
        assert t is not None
        s = round(max(t[0], prev_end), 3)
        e = round(min(max(t[1], s + 1e-3), duration), 3)
        if e <= s:  # squeezed at the very end of the file
            s, e = round(prev_end, 3), round(prev_end + 1e-3, 3)
        words.append(Word(text=w.text, start=s, end=e, source=kind[k], confidence=conf[k]))
        prev_end = e
    matched = sum(1 for k in kind if k is not WordSource.REDISTRIBUTED)
    return Words(
        videoId=asr.videoId,
        sourceSha256=asr.sourceSha256,
        asr=f"{asr.provider}:{asr.provider_id}",
        aligner=f"{whisper.provider_id}; monotonic weighted chain, {matched}/{n} anchored, pause-aware",
        language=asr.language,
        words=words,
    )
