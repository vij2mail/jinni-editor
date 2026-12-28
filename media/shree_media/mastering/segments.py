"""Where the reading's segments are: the pre-produced opening that recordings share, and her narration.

``find_opening`` matches a reference recording of the opening (kept in the library, pinned by SHA-256), so
one new recording is enough. ``shared_opening_end`` compares recordings with each other (the repair tool's
way, when several originals sit in one folder).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import numpy as np

from shree_media.mastering.measure import pcm_exact
from shree_media.models import DEFAULT_MODELS_DIR, MODELS_DIR_ENV, ModelIntegrityError, _sha256


def shared_opening_end(
    original: Path, others: list[Path], r0: float, search_s: float = 300.0
) -> float | None:
    """End of the stretch after ``r0`` that this recording shares sample-for-sample with another recording
    (the pre-produced opening that every video carries; the section manifest counts it as reading)."""
    sr = 8000
    a = pcm_exact(original, r0, search_s, sr).astype(np.float64)

    def corr(x: np.ndarray, y: np.ndarray) -> float:
        n = min(len(x), len(y))
        if n == 0:
            return 0.0
        x, y = x[:n], y[:n]
        d = np.linalg.norm(x) * np.linalg.norm(y)
        return float(np.dot(x, y) / d) if d > 1e-9 else 0.0

    best = None
    for other in others:
        b = pcm_exact(other, r0, search_s, sr).astype(np.float64)
        w = sr  # 1 s steps
        k = 0
        while (k + 1) * w <= min(len(a), len(b)) and corr(
            a[k * w : (k + 1) * w], b[k * w : (k + 1) * w]
        ) > 0.95:
            k += 1
        if k < 5:
            continue  # nothing shared beyond a few seconds
        f = sr // 20  # refine to 50 ms inside the first second that is no longer shared
        j = k * w
        while j + f <= min(len(a), len(b)) and corr(a[j : j + f], b[j : j + f]) > 0.95:
            j += f
        end = r0 + j / sr
        best = end if best is None else max(best, end)
    return round(best, 3) if best is not None else None


# ---- matching a reference recording of the opening (one new recording is enough) ------------------------

REFERENCES_FILE = "openings.json"
MATCH_SR = 8000
MATCH_MIN_CORR = 0.90  # normalised cross-correlation of the whole reference at its best offset
SPAN_CORR = 0.95  # per second along the match: where the recording stops following the reference
MIN_MATCH_S = 5.0


@dataclass(frozen=True)
class OpeningMatch:
    reference: str
    start: float
    end: float
    correlation: float


def references() -> list[dict[str, Any]]:
    """Pinned opening references (``shree_media/data/openings.json``)."""
    data = json.loads(
        resources.files("shree_media.data").joinpath(REFERENCES_FILE).read_text(encoding="utf-8")
    )
    return list(data["references"])


def reference_path(ref: dict[str, Any], root: str | Path | None = None, verify: bool = True) -> Path:
    """A reference file under the models root (the library bucket's ``models/``, mounted read-only at
    ``$SHREE_MODELS_DIR``), checked against its SHA-256 pin."""
    base = Path(root) if root is not None else Path(os.environ.get(MODELS_DIR_ENV, DEFAULT_MODELS_DIR))
    p = base / ref["path"]
    if not p.is_file():
        raise ModelIntegrityError(
            f"opening reference {ref['id']} not found at {p}: upload it once (docs: CLAUDE.md)"
        )
    if verify and (got := _sha256(p)) != ref["sha256"]:
        raise ModelIntegrityError(f"{p}: SHA-256 {got}, pinned {ref['sha256']}")
    return p


def _ncc(x: np.ndarray, ref: np.ndarray) -> np.ndarray:
    """Normalised cross-correlation of ``ref`` at every offset where it fits inside ``x``."""
    n, m = len(x), len(ref)
    size = 1 << (n + m - 1).bit_length()
    num = np.fft.irfft(np.fft.rfft(x, size) * np.conj(np.fft.rfft(ref, size)), size)[: n - m + 1]
    c = np.concatenate([[0.0], np.cumsum(x * x)])
    energy = np.sqrt(np.maximum(c[m:] - c[: n - m + 1], 1e-12)) * np.linalg.norm(ref)
    return num / energy


def _corr(a: np.ndarray, b: np.ndarray) -> float:
    d = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / d) if d > 1e-9 else 0.0


def find_opening(recording: Path, reference: Path, after_s: float, search_s: float = 120.0,
                 reference_id: str = "") -> OpeningMatch | None:  # fmt: skip
    """Where ``reference`` (a recording of the pre-produced opening) plays in ``recording``, searching from
    ``after_s`` - 2 s for ``search_s`` s: start at the best normalised cross-correlation (>= MATCH_MIN_CORR),
    end where the recording stops following it (each second >= SPAN_CORR, refined to 50 ms). None when the
    opening is not there."""
    ref = pcm_exact(reference, 0.0, 3600.0, MATCH_SR).astype(np.float64)
    t0 = max(0.0, after_s - 2.0)
    x = pcm_exact(recording, t0, search_s + len(ref) / MATCH_SR, MATCH_SR).astype(np.float64)
    if len(x) < len(ref) // 2 or not np.any(ref):
        return None
    probe = ref[
        : min(len(ref), len(x) - 1)
    ]  # a recording that ends inside the opening still matches its start
    ncc = _ncc(x, probe)
    k = int(np.argmax(ncc))
    if ncc[k] < MATCH_MIN_CORR:
        return None
    w, f, j = MATCH_SR, MATCH_SR // 20, 0
    limit = min(len(ref), len(x) - k)
    while j + w <= limit and _corr(x[k + j : k + j + w], ref[j : j + w]) > SPAN_CORR:
        j += w
    while j + f <= limit and _corr(x[k + j : k + j + f], ref[j : j + f]) > SPAN_CORR:
        j += f
    if j / MATCH_SR < MIN_MATCH_S:
        return None
    start = t0 + k / MATCH_SR
    return OpeningMatch(
        reference_id, round(start, 3), round(start + j / MATCH_SR, 3), round(float(ncc[k]), 4)
    )


def match_any(recording: Path, after_s: float, root: str | Path | None = None) -> OpeningMatch | None:
    """The first pinned reference that matches ``recording`` after ``after_s`` (the disclaimer's end)."""
    for ref in references():
        m = find_opening(recording, reference_path(ref, root), after_s, reference_id=ref["id"])
        if m is not None:
            return m
    return None


#: an opening that starts this close after the reading's start is taken to start with it (the section
#: manifest's reading start and the match can differ by a frame or two)
SNAP_S = 1.0
MIN_SEGMENT_S = 2.0  # a narration piece shorter than this joins the opening


def segments_for(reading: tuple[float, float], match: OpeningMatch | None) -> list[tuple[str, float, float]]:
    """The reading split into ``(kind, start, end)``: narration, with the matched opening as its own
    segment. Nothing is hardcoded: the opening's span comes from the match in this recording."""
    r0, r1 = reading
    if match is None or match.end <= r0 + MIN_SEGMENT_S or match.start >= r1 - MIN_SEGMENT_S:
        return [("narration", r0, r1)]
    a = r0 if match.start - r0 < max(SNAP_S, MIN_SEGMENT_S) else match.start
    b = r1 if r1 - match.end < MIN_SEGMENT_S else min(match.end, r1)
    out = [("narration", r0, a)] if a > r0 else []
    out.append(("opening", a, b))
    if b < r1:
        out.append(("narration", b, r1))
    return out
