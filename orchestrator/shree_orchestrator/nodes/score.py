"""Shadow-mode scores: a node's proposal against the reviewed decisions (the authority)."""

from __future__ import annotations

from collections.abc import Sequence

Span = tuple[float, float]


def _merge(spans: Sequence[Span]) -> list[Span]:
    out: list[Span] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _overlap(a: Span, spans: Sequence[Span]) -> float:
    return sum(max(0.0, min(a[1], b) - max(a[0], s)) for s, b in spans)


def _length(spans: Sequence[Span]) -> float:
    return sum(b - a for a, b in spans)


def spans_score(
    proposed: Sequence[Span], reviewed: Sequence[Span], cover: float = 0.5
) -> dict[str, float | int]:
    """Time IoU of the two span sets, recall (reviewed spans at least ``cover`` covered) and precision
    (proposed spans at least ``cover`` inside the reviewed ones)."""
    p, r = _merge(proposed), _merge(reviewed)
    inter = sum(_overlap(x, r) for x in p)
    union = _length(p) + _length(r) - inter
    hit_r = sum(1 for x in r if _overlap(x, p) >= cover * (x[1] - x[0]))
    hit_p = sum(1 for x in p if _overlap(x, r) >= cover * (x[1] - x[0]))
    return {
        "iou": round(inter / union, 3) if union > 0 else 1.0,
        "recall": round(hit_r / len(r), 3) if r else 1.0,
        "precision": round(hit_p / len(p), 3) if p else 1.0,
        "reviewed": len(r), "proposed": len(p),
        "proposed_s": round(_length(p), 1), "reviewed_s": round(_length(r), 1),
    }  # fmt: skip


def retakes_score(
    proposed: Sequence[Span], reviewed: Sequence[Span], min_iou: float = 0.5
) -> dict[str, float | int]:
    """Matched retakes (IoU >= ``min_iou``), false cuts (and the seconds of her speech they would remove),
    missed retakes."""

    def iou(a: Span, b: Span) -> float:
        i = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
        u = (a[1] - a[0]) + (b[1] - b[0]) - i
        return i / u if u > 0 else 0.0

    tp = [x for x in proposed if any(iou(x, y) >= min_iou for y in reviewed)]
    fp = [x for x in proposed if x not in tp]
    fn = [y for y in reviewed if not any(iou(x, y) >= min_iou for x in proposed)]
    return {
        "matched": len(tp),
        "false_cuts": len(fp),
        "false_cut_s": round(_length(fp), 1),
        "missed": len(fn),
    }


def _title_key(t: str) -> set[str]:
    import re

    return {w for w in re.split(r"[^A-Z0-9]+", t.upper()) if w and w not in {"2026", "2027", "2028"}}


def _match_starts(p: Sequence[float], r: Sequence[float], tol_s: float) -> list[tuple[int, int, float]]:
    """One-to-one matches (proposed i, reviewed j, |error|) within ``tol_s``, nearest first."""
    pairs = sorted(
        (abs(a - b), i, j) for i, a in enumerate(p) for j, b in enumerate(r) if abs(a - b) <= tol_s
    )
    used_p: set[int] = set()
    used_r: set[int] = set()
    matched: list[tuple[int, int, float]] = []
    for d, i, j in pairs:
        if i not in used_p and j not in used_r:
            used_p.add(i)
            used_r.add(j)
            matched.append((i, j, d))
    return matched


def _titles_agree(a: str, b: str) -> bool:
    ka, kb = _title_key(a), _title_key(b)
    return bool(ka | kb) and len(ka & kb) / len(ka | kb) >= 0.5


def chapters_score(proposed: Sequence[tuple[float, str]], reviewed: Sequence[tuple[float, str]],
                   tol_s: float = 5.0) -> dict[str, float | int]:  # fmt: skip
    """Chapter starts matched one-to-one within ``tol_s`` (nearest first): recall, precision, median
    start error, and how often the matched titles agree (word overlap >= 0.5, years ignored)."""
    matched = _match_starts([p[0] for p in proposed], [r[0] for r in reviewed], tol_s)
    errs = sorted(d for _, _, d in matched)
    titles = sum(_titles_agree(proposed[i][1], reviewed[j][1]) for i, j, _ in matched)
    return {
        "recall": round(len(matched) / len(reviewed), 3) if reviewed else 1.0,
        "precision": round(len(matched) / len(proposed), 3) if proposed else 1.0,
        "median_start_error_s": round(errs[len(errs) // 2], 2) if errs else 0.0,
        "title_agreement": round(titles / len(matched), 3) if matched else 0.0,
        "reviewed": len(reviewed), "proposed": len(proposed), "matched": len(matched),
    }  # fmt: skip


_STOP = {
    "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "at", "for", "with", "by", "is", "are",
    "be",
    "will", "may", "can", "you", "your", "they", "their", "them", "it", "its", "this", "that", "some", "not",
    "no", "all", "from", "as", "too", "very", "more", "what", "who",
}  # fmt: skip


def _content(lines: Sequence[str]) -> set[str]:
    import re

    words = re.findall(r"[a-z0-9]+", " ".join(lines).lower())
    return {w.rstrip("s") if len(w) > 3 else w for w in words if w not in _STOP}


def line_f1(a: Sequence[str], b: Sequence[str]) -> float:
    """Content-word F1 of two cards' lines (English; stop words dropped, plural -s folded)."""
    ka, kb = _content(a), _content(b)
    if not ka or not kb:
        return 0.0
    hit = len(ka & kb)
    return 0.0 if hit == 0 else round(2 * hit / (len(ka) + len(kb)), 3)


Card = tuple[float, str, Sequence[str]]  # (start, title, lines)


def cards_score(
    proposed: Sequence[Card], reviewed: Sequence[Card], tol_s: float = 5.0
) -> dict[str, float | int]:
    """Info cards: the chapter measures on (start, title), plus for the matched cards the content-word F1
    of their lines and the facts (numbers, months, years, signs, initials) the reviewed lines carry
    that the proposed lines also carry (pooled counts, so a set can add them up)."""
    from shree_orchestrator.nodes.facts import facts_of

    out = chapters_score([(c[0], c[1]) for c in proposed], [(c[0], c[1]) for c in reviewed], tol_s)
    matched = _match_starts([c[0] for c in proposed], [c[0] for c in reviewed], tol_s)
    f1 = [line_f1(proposed[i][2], reviewed[j][2]) for i, j, _ in matched if reviewed[j][2]]
    rev_f = prop_f = hit = 0
    for i, j, _ in matched:
        ini = "INITIAL" in reviewed[j][1].upper()
        fr = {f for ln in reviewed[j][2] for f in facts_of(ln, ini)}
        fp = {f for ln in proposed[i][2] for f in facts_of(ln, ini)}
        rev_f, prop_f, hit = rev_f + len(fr), prop_f + len(fp), hit + len(fr & fp)
    return {
        **out,
        "line_f1": round(sum(f1) / len(f1), 3) if f1 else 0.0,
        "line_f1_sum": round(sum(f1), 3), "line_f1_n": len(f1),
        "facts_reviewed": rev_f, "facts_proposed": prop_f, "facts_matched": hit,
        "lines": sum(len(c[2]) for c in proposed),
    }  # fmt: skip


def _family(e: str) -> str:
    return e.split("-")[0].lower()


def broll_score(
    proposed: Sequence[tuple[float, float, str]],
    reviewed: Sequence[tuple[float, float, str]],
    min_iou: float = 0.2,
) -> dict[str, float | int]:
    """B-roll: the span measures (``spans_score`` on phrase start .. sentence end) plus emotion agreement
    on moments matched one-to-one (IoU >= ``min_iou``, best first): the same folder (``emotion``) or the
    same family (Neutral = Neutral-calm: ``emotion_family``)."""

    def iou(a: tuple[float, float, str], b: tuple[float, float, str]) -> float:
        i = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
        u = (a[1] - a[0]) + (b[1] - b[0]) - i
        return i / u if u > 0 else 0.0

    pairs = sorted(
        ((iou(p, r), i, j) for i, p in enumerate(proposed) for j, r in enumerate(reviewed)), reverse=True
    )
    used_p: set[int] = set()
    used_r: set[int] = set()
    matched: list[tuple[int, int]] = []
    for v, i, j in pairs:
        if v >= min_iou and i not in used_p and j not in used_r:
            used_p.add(i)
            used_r.add(j)
            matched.append((i, j))
    same = sum(proposed[i][2] == reviewed[j][2] for i, j in matched)
    fam = sum(_family(proposed[i][2]) == _family(reviewed[j][2]) for i, j in matched)
    return {
        **spans_score([(a, b) for a, b, _ in proposed], [(a, b) for a, b, _ in reviewed]),
        "matched": len(matched), "emotion_same": same, "emotion_family": fam,
        "emotion": round(same / len(matched), 3) if matched else 0.0,
    }  # fmt: skip
