"""Info card: gold-framed purple card with a title and lines that appear one by one.

Measured on the approved Gemini v3 cards (e.g. CAREER, 864x400, 10 s):
* canvas = card + 30 px margin for the shadow; card width = longest of title/lines + 2 x 45,
  at least 580 px canvas; height 214 + 62 per line (3 lines: 400, 2 lines: 338);
* title Cinzel Bold 41.5 px, 2 px tracking, light gold, cap top at y 69;
  2 px gold rule at y 130 inset 60 px; lines Playfair Display SemiBold 37.85 px, white,
  baselines 184 + 62 k; title and lines carry a soft drop shadow (2, 3 px, blur 2, 70 %);
* enter: linear fade 0.3 s + slide from +120 px with ease-out-back (0.5 s); lines fade and rise
  6 px over 0.3 s, starting 0.70 s + 0.435 s x k; gold shimmer sweeps the title 0.85-1.15 s;
  exit: last 0.43 s, alpha (1-p)^2 while sliding 220 px right (ease-in).
"""

import math
from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw
from shree_contracts.effects_plan import CardText

from shree_media.graphics.anim import ease_in_quad, ease_out_back, ease_out_cubic, progress
from shree_media.graphics.layers import shadow, spaced_length, text_shadow, text_with_spacing, with_alpha
from shree_media.graphics.style import CARD_ALPHA, CARD_BG, FPS, GOLD, LIGHT_GOLD, WHITE, font

MARGIN = 30
PAD = 45
MIN_WIDTH = 580
BASE_H = 214
LINE_H = 62
RADIUS = 22
BORDER = 4
TITLE_SPACING = 2.0
ENTER_SLIDE = 120
EXIT_SLIDE = 220
EXIT_S = 0.43


def title_font():  # type: ignore[no-untyped-def]
    return font("Cinzel-Variable", 41.5, "Bold")


def line_font():  # type: ignore[no-untyped-def]
    return font("PlayfairDisplay-Variable", 37.85, "SemiBold")


def card_size(text: CardText) -> tuple[int, int]:
    widest = max(
        [spaced_length(text.title, title_font(), TITLE_SPACING)]
        + [line_font().getlength(x) for x in text.lines]
    )
    return max(MIN_WIDTH, math.ceil(widest) + 1 + 2 * (PAD + MARGIN)), BASE_H + LINE_H * len(text.lines)


@dataclass
class _Parts:
    base: Image.Image  # shadow + card + border + rule + title
    title_mask: np.ndarray  # where the title ink is (for the shimmer)
    lines: list[Image.Image]  # one transparent layer per line, in final position


def _parts(text: CardText) -> _Parts:
    w, h = card_size(text)
    box = (MARGIN, MARGIN, w - MARGIN - 1, h - MARGIN - 1)
    base = shadow((w, h), box, RADIUS)
    card = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle(
        box, RADIUS, fill=(*CARD_BG, round(255 * CARD_ALPHA)), outline=(*GOLD, 255), width=BORDER
    )
    d.rectangle((MARGIN + 60, 130, w - MARGIN - 61, 131), fill=(*GOLD, 255))
    tf = title_font()
    tw = spaced_length(text.title, tf, TITLE_SPACING)
    cap = tf.getbbox("H", anchor="ls")[1]  # negative: cap height above the baseline
    tlayer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    text_with_spacing(
        ImageDraw.Draw(tlayer), ((w - tw) / 2, 69 - cap), text.title, tf, (*LIGHT_GOLD, 255), TITLE_SPACING
    )
    base.alpha_composite(card)
    base.alpha_composite(text_shadow(tlayer))
    base.alpha_composite(tlayer)
    lines = []
    for k, line in enumerate(text.lines):
        lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(lay).text(
            (w / 2, 184 + LINE_H * k), line, font=line_font(), fill=(*WHITE, 255), anchor="ms"
        )
        shadowed = text_shadow(lay)
        shadowed.alpha_composite(lay)
        lines.append(shadowed)
    return _Parts(base, np.array(tlayer)[..., 3] > 0, lines)


def _shimmer(base: Image.Image, mask: np.ndarray, p: float) -> Image.Image:
    """Bright diagonal band crossing the title, left to right."""
    arr = np.array(base).astype(np.float32)
    h, w = mask.shape
    xs = np.arange(w)[None, :] + 0.4 * np.arange(h)[:, None]
    centre = -60 + p * (w + 120)
    band = np.clip(1 - np.abs(xs - centre) / 40, 0, 1) * mask
    arr[..., :3] += (255 - arr[..., :3]) * (0.6 * band[..., None])
    return Image.fromarray(arr.astype(np.uint8), "RGBA")


def card_frames(text: CardText, duration: float, fps: int = FPS) -> Iterator[Image.Image]:
    """Every frame of the card's animation (RGBA, canvas size ``card_size(text)``)."""
    parts = _parts(text)
    w, h = parts.base.size
    n = round(duration * fps)
    for f in range(n):
        t = f / fps
        exit_p = progress(t, duration - EXIT_S, EXIT_S)
        alpha = min(progress(t, 0, 0.3), (1 - exit_p) ** 2)
        dx = ENTER_SLIDE * (1 - ease_out_back(progress(t, 0, 0.5))) + EXIT_SLIDE * ease_in_quad(exit_p)
        shimmer = progress(t, 0.85, 0.30)
        base = _shimmer(parts.base, parts.title_mask, shimmer) if 0 < shimmer < 1 else parts.base
        frame = base.copy()
        for k, lay in enumerate(parts.lines):
            lp = progress(t, 0.70 + 0.435 * k, 0.30)
            if lp > 0:
                moved = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                moved.alpha_composite(lay, (0, round(6 * (1 - ease_out_cubic(lp)))))
                frame.alpha_composite(with_alpha(moved, lp))
        out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        out.alpha_composite(with_alpha(frame, alpha), (round(dx), 0)) if round(dx) >= 0 else out.paste(
            with_alpha(frame, alpha), (round(dx), 0)
        )
        yield out
