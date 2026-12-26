"""Frame-exact section boundaries: intro, welcome, DISCLAIMER, reading, THANK YOU end card.

Every Jinni recording opens with the same template (intro montage -> welcome card -> purple
swipe -> bilingual DISCLAIMER card -> blur transition) and ends with a dissolve into the THANK YOU
card. These sections are effect-free and never cut, so they must be found to the frame.

Frames are compared as 64x36 grey thumbnails (mean absolute difference, 0-255):

* **welcome** starts at the first frame matching the welcome-card thumbnail (a hard cut);
* **DISCLAIMER** starts where the swipe has carried the picture away from the welcome card
  (distance first above ``SWIPE_AWAY``) - the swipe belongs to the DISCLAIMER section;
* **reading** starts when the blur transition after the DISCLAIMER card has settled (frame-to-
  frame change below ``SETTLED`` for ``SETTLED_RUN`` frames);
* **THANK YOU** starts at the first frame of the dissolve: walking back from the first frame
  close to the card, the unbroken run of changing frames (change above ``DISSOLVE``).

The welcome/DISCLAIMER thumbnails are identical in every recording so far (distance 0.1-0.2);
the THANK YOU card has changed between template versions, so each video's own last frame is the
reference for the dissolve. These rules reproduce the approved Gemini and Cancer boundaries exactly.

The last frame must still be a THANK YOU card: within ``TEMPLATE_DRIFT`` of one of the registered
card versions (``END_CARDS``). A new template version is registered on purpose (its signature, with
where it came from), never by loosening the limit:

* ``thank_you``: the approved template (Gemini, Cancer, Libra, Leo, Virgo, Taurus);
* ``thank_you_v2`` (Dec 26, 2026): the same card (text, contacts, layout) with a brighter magenta
  glow; Aquarius, Pisces, Sagittarius and Scorpio are 0.8-2.2 from it and 26-29 from the first one.
  Capricorn sits between the two (17.5 / 10.2). Reading frames are ~100 from either.
"""

import json
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from importlib import resources
from pathlib import Path

import numpy as np
from shree_contracts import Sections
from shree_contracts.analysis import FrameSection, SectionKind

from shree_media.ffmpeg import run_bytes
from shree_media.probe import count_frames

W, H = 64, 36
OPENING_S = 30.0  # the template opening is 15.8 s; look this far
TAIL_S = 30.0
MATCH = 12.0  # a frame "is" a card below this distance
SWIPE_AWAY = 20.0
SETTLED = 2.0
SETTLED_RUN = 3
DISSOLVE = 2.5
NEAR_CARD = 20.0
TEMPLATE_DRIFT = 25.0  # a video's THANK YOU card may differ from a registered version up to this
END_CARDS = ("thank_you", "thank_you_v2")  # registered THANK YOU card versions (see the module doc)


class SectionError(ValueError):
    """The recording does not look like a Jinni recording; stop rather than mis-edit it.

    ``permanent``: the same recording always fails the same way, so a job runtime does not retry it."""

    permanent = True


@cache
def signatures() -> dict[str, np.ndarray]:
    raw = json.loads(
        resources.files("shree_media.data").joinpath("section_signatures.json").read_text(encoding="utf-8")
    )
    return {k: np.asarray(raw[k], np.float32) for k in ("welcome", "disclaimer", *END_CARDS)}


def end_card_version(card: np.ndarray) -> tuple[str, float, dict[str, float]]:
    """(closest registered THANK YOU version, its distance, distance to every version) for a frame."""
    sig = signatures()
    dists = {k: round(float(_dist(card[None], sig[k])[0]), 1) for k in END_CARDS}
    best = min(dists, key=lambda k: dists[k])
    return best, dists[best], dists


def thumbnails(path: str | Path, *, first_s: float | None = None, last_s: float | None = None) -> np.ndarray:
    """Grey 64x36 thumbnails of the first or last N seconds, one per decoded frame, in order."""
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if last_s is not None:
        cmd += ["-sseof", f"-{last_s}"]
    cmd += ["-i", str(path), "-map", "0:v:0"]
    if first_s is not None:
        cmd += ["-t", str(first_s)]
    cmd += ["-vf", f"scale={W}:{H}:flags=area,format=gray", "-fps_mode", "passthrough", "-f", "rawvideo", "-"]
    return np.frombuffer(run_bytes(cmd), np.uint8).reshape(-1, H, W).astype(np.float32)


def _dist(frames: np.ndarray, ref: np.ndarray) -> np.ndarray:
    return np.abs(frames - ref).mean(axis=(1, 2))


def _change(frames: np.ndarray) -> np.ndarray:
    """change[k] = difference between frame k and frame k-1 (change[0] = 0)."""
    d = np.zeros(len(frames), np.float32)
    d[1:] = np.abs(np.diff(frames, axis=0)).mean(axis=(1, 2))
    return d


@dataclass(frozen=True)
class Boundaries:
    welcome: int
    disclaimer: int
    reading: int
    end_card: int
    total: int


def find_opening(frames: np.ndarray) -> tuple[int, int, int]:
    """(welcome, disclaimer, reading) start frames, from thumbnails starting at frame 0."""
    sig = signatures()
    dw, dd, ch = _dist(frames, sig["welcome"]), _dist(frames, sig["disclaimer"]), _change(frames)
    hits = np.flatnonzero(dw < MATCH)
    if not len(hits):
        raise SectionError(f"no welcome card in the first {len(frames)} frames")
    welcome = int(hits[0])
    away = np.flatnonzero(dw[welcome:] > SWIPE_AWAY)
    if not len(away):
        raise SectionError("the welcome card never ends")
    disclaimer = welcome + int(away[0])
    card = np.flatnonzero(dd[disclaimer:] < MATCH)
    if not len(card):
        raise SectionError("no DISCLAIMER card after the welcome card")
    card_end = disclaimer + int(card[-1])
    for k in range(card_end + 1, len(frames) - SETTLED_RUN):
        if (ch[k : k + SETTLED_RUN] < SETTLED).all():
            return welcome, disclaimer, k
    raise SectionError("the transition after the DISCLAIMER card never settles")


def find_end_card(tail: np.ndarray, base: int) -> int:
    """First frame of the dissolve into the THANK YOU card; ``tail`` ends with the recording."""
    card = tail[-1]
    _, d, dists = end_card_version(card)
    if d > TEMPLATE_DRIFT:
        listed = ", ".join(f"{k} {v:.1f}" for k, v in dists.items())
        raise SectionError(
            f"the last frame does not look like the THANK YOU card (distance {d:.1f}; {listed}; limit "
            f"{TEMPLATE_DRIFT:.0f}). If the template changed, register the new card version in "
            "shree_media/data/section_signatures.json (END_CARDS) after review; never raise the limit."
        )
    dt, ch = _dist(tail, card), _change(tail)
    near = np.flatnonzero(dt < NEAR_CARD)
    k = int(near[0]) - 1  # walk back from the first frame close to the card
    while k > 0 and ch[k] > DISSOLVE:
        k -= 1
    return base + k + 1


def detect(path: str | Path, *, video_id: str, source_sha256: str, fps: Fraction | float) -> Sections:
    total = count_frames(path)
    welcome, disclaimer, reading = find_opening(thumbnails(path, first_s=OPENING_S))
    tail = thumbnails(path, last_s=TAIL_S)
    end_card = find_end_card(tail, total - len(tail))
    if not reading < end_card <= total:
        raise SectionError(f"reading starts at frame {reading} but the end card at {end_card}")
    b = Boundaries(welcome, disclaimer, reading, end_card, total)
    return to_contract(b, video_id=video_id, source_sha256=source_sha256, fps=float(fps))


def to_contract(b: Boundaries, *, video_id: str, source_sha256: str, fps: float) -> Sections:
    edges = [0, b.welcome, b.disclaimer, b.reading, b.end_card, b.total]
    kinds = [
        SectionKind.INTRO,
        SectionKind.WELCOME,
        SectionKind.DISCLAIMER,
        SectionKind.READING,
        SectionKind.END_CARD,
    ]
    return Sections(
        videoId=video_id,
        sourceSha256=source_sha256,
        fps=fps,
        total_frames=b.total,
        sections=[
            FrameSection(kind=k, start_frame=a, end_frame=e)
            for k, a, e in zip(kinds, edges, edges[1:], strict=False)
        ],
    )
