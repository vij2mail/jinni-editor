# ruff: noqa: E501  (effects-plan dict literals and fixtures read best on one line)
"""Place B-roll and graphics on the cut (rules measured on the approved v3 plans).

* B-roll (narration-synchronized): starts with its phrase (snapped to the frame), its fade-out
  completes at or before the end of the sentence the phrase is in (last frame <= sentence end),
  never longer than the clip; skipped when shorter than ``MIN_BROLL_S`` or when the phrase is not
  on the cut. 0.5 s alpha fades; muted; full frame.
* Info card: from the start of its topic phrase, 9 s (2 lines) or 10 s (3 lines), bottom-right
  (right edge 1910, bottom 1010 on a 1080p frame).
  Never during card drawing (owner rule Dec 31, 2026; it may sit over B-roll): a card whose time on
  screen would overlap an ``avoid`` span is skipped, with the reason.
* Sun-sign panel: 8.5 s at (1420, 200); subscribe button: 9.5 s at (30, 900).
Times are on the original recording; edit times follow from the keep ranges.
"""

from collections.abc import Callable, Sequence

from shree_contracts.analysis import Word
from shree_contracts.decisions import BrollDecision, CardDecision, PanelDecision
from shree_contracts.effects_plan import BRoll, CardText, Graphic, GraphicType, PanelText

from shree_media.plan.timing import Span, snap, snap_down, to_edit

MIN_BROLL_S = 2.0
BROLL_FADE_S = 0.5
END_TOLERANCE_S = 0.15  # the model's end vs the pause start
END_SEARCH_S = 0.6  # how far after it a pause still counts as that sentence's end
CARD_RIGHT, CARD_BOTTOM = 1910, 1010
PANEL_XY, PANEL_SIZE, PANEL_S = (1420, 200), (460, 560), 8.5
SUBSCRIBE_XY, SUBSCRIBE_SIZE, SUBSCRIBE_S = (30, 900), (420, 140), 9.5

SizeOf = Callable[[CardText], tuple[int, int]]


def _card_size(text: CardText) -> tuple[int, int]:
    from shree_media.graphics.card import card_size  # the graphics package (M1-07)

    return card_size(text)


def _times(start: float, end: float, keeps: Sequence[Span], what: str) -> dict[str, float]:
    e0, e1 = to_edit(start, keeps), to_edit(end, keeps)
    if e0 is None:
        raise ValueError(f"{what} starts at {start} s, which is cut out")
    if e1 is None:  # ends inside a removed part: it runs for its duration on the cut
        e1 = e0 + (end - start)
    return {"source_start": start, "source_end": end, "edit_start": e0, "edit_end": round(e1, 3),
            "duration": round(end - start, 4)}  # fmt: skip


def sentence_end(said_end: float, breaks: Sequence[Span], words: Sequence[Word]) -> float | None:
    """Where the sound of a sentence stops: the start of the first pause (>= 0.25 s) at or just after
    the end the model gave, else that end itself when a word boundary is there; None = unclear."""
    for a, _ in breaks:
        if said_end - END_TOLERANCE_S <= a <= said_end + END_SEARCH_S:
            return a
        if a > said_end + END_SEARCH_S:
            break
    if any(abs(w.start - said_end) <= END_TOLERANCE_S for w in words):
        return said_end
    return None


def place_broll(
    decisions: Sequence[BrollDecision],
    breaks: Sequence[Span],
    words: Sequence[Word],
    keeps: Sequence[Span],
    fps: float,
    *,
    file_of: Callable[[int, BrollDecision], str],
    avoid: Sequence[Span] = (),
) -> tuple[list[BRoll], list[str]]:
    """(placed clips, reasons for the skipped ones). ``breaks``: pauses >= 0.25 s. ``avoid``: spans
    where B-roll must never cover her (card drawing, selection, reveal and display)."""
    out: list[BRoll] = []
    skipped: list[str] = []
    breaks = sorted(breaks)
    for d in sorted(decisions, key=lambda x: x.phrase_start):
        s_end = sentence_end(d.sentence_end, breaks, words)
        if s_end is None:
            skipped.append(f"{d.moment}: unclear sentence end near {d.sentence_end} s")
            continue
        start = snap(d.phrase_start, fps)
        end = min(snap_down(s_end, fps), snap_down(start + d.clip_duration, fps))
        keep = next(((a, b) for a, b in keeps if a <= start < b), None)
        if keep is None:
            skipped.append(f"{d.moment}: phrase at {start} s is cut out")
            continue
        end = min(end, snap_down(keep[1], fps))  # never across a cut
        if end - start < MIN_BROLL_S:
            skipped.append(f"{d.moment}: only {end - start:.2f} s before the sentence ends")
            continue
        if any(start < b and a < end for a, b in avoid):
            skipped.append(f"{d.moment}: would cover card drawing/handling at {start} s")
            continue
        if out and start < out[-1].source_end:
            skipped.append(f"{d.moment}: overlaps the previous clip")
            continue
        n = len(out) + 1
        out.append(BRoll(
            id=f"broll_{n:02d}", file=file_of(n, d), library_file=d.clip, emotion=d.emotion, moment=d.moment,
            phrase=d.phrase, audio="muted", full_frame=True, x=0, y=0, fade=BROLL_FADE_S,
            sentence_start=round(d.phrase_start, 3), sentence_end=round(s_end, 3),
            timing_rule="narration-synchronized: starts with the phrase, fade-out completes at or before the sentence end",
            transition=f"alpha cross-fade in/out {BROLL_FADE_S} s over the presenter; her voice continues",
            **_times(start, end, keeps, d.moment),
        ))  # fmt: skip
    return out, skipped


def place_cards(
    decisions: Sequence[CardDecision],
    keeps: Sequence[Span],
    fps: float,
    prefix: str,
    size_of: SizeOf = _card_size,
    *,
    avoid: Sequence[Span] = (),
    skipped: list[str] | None = None,
) -> list[Graphic]:
    """Info cards on the cut. ``avoid``: card-drawing spans no card may overlap (skipped cards and why
    go to ``skipped``). The numbering of the placed cards follows the decisions' order."""
    out: list[Graphic] = []
    for k, d in enumerate(sorted(decisions, key=lambda x: x.start)):
        start = snap(d.start, fps)
        dur = d.duration or (10.0 if len(d.lines) >= 3 else 9.0)
        end = snap(start + dur, fps)
        hit = next(((a, b) for a, b in avoid if start < b and a < end), None)
        if hit is not None:
            if skipped is not None:
                skipped.append(f"card {d.title!r}: would show during card drawing {hit[0]}-{hit[1]} s")
            continue
        text = CardText(title=d.title, lines=d.lines)
        w, h = size_of(text)
        gid = f"{prefix}_{k + 1:02d}"
        out.append(Graphic(
            id=gid, type=GraphicType.INFO_CARD, file=f"assets/card_{gid}.webm", x=CARD_RIGHT - w, y=CARD_BOTTOM - h,
            width=w, height=h, text=text,
            animation="slide-in ease-out-back 0.5s, gold shimmer sweep on title, lines rise one by one, fade out 0.4s (baked into the webm)",
            **_times(start, end, keeps, d.title),
        ))  # fmt: skip
    return out


def place_panel(d: PanelDecision, keeps: Sequence[Span], fps: float, prefix: str) -> Graphic:
    start = snap(d.start, fps)
    return Graphic(
        id=f"p_{prefix}", type=GraphicType.SUN_SIGN_PANEL, file=f"assets/p_{prefix}.webm", x=PANEL_XY[0], y=PANEL_XY[1],
        width=PANEL_SIZE[0], height=PANEL_SIZE[1], animation="baked into the webm (alpha)",
        panel=PanelText(title=d.title, subtitle=d.subtitle, sign=d.sign), **_times(start, snap(start + PANEL_S, fps), keeps, "sign panel"),
    )  # fmt: skip


def place_subscribe(at: float, keeps: Sequence[Span], fps: float) -> Graphic:
    start = snap(at, fps)
    return Graphic(
        id="subscribe", type=GraphicType.SUBSCRIBE_BUTTON, file="assets/subscribe.webm", x=SUBSCRIBE_XY[0], y=SUBSCRIBE_XY[1],
        width=SUBSCRIBE_SIZE[0], height=SUBSCRIBE_SIZE[1], animation="baked into the webm (alpha)",
        **_times(start, snap(start + SUBSCRIBE_S, fps), keeps, "subscribe button"),
    )  # fmt: skip
