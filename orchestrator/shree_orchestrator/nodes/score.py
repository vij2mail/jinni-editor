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
