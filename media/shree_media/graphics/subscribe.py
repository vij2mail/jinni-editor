"""Subscribe button: red pill with a white outline, 'SUBSCRIBE' and a bell, gently pulsing.

Measured on the approved Gemini button (420x140 canvas, 9.5 s): pill 340x88 at (40, 26), 3 px
white outline, red #DC1D27, Poppins Medium 37 px white text, bell on the right; fade in 0.3 s
(ease-out), then the size pulses 1 +/- 6 % with a 1.2 s period (fitted within 0.3 px); fades out
over the last 0.3 s.
"""

import math
from collections.abc import Iterator

from PIL import Image, ImageDraw

from shree_media.graphics.anim import ease_out_cubic, progress
from shree_media.graphics.layers import shadow, with_alpha
from shree_media.graphics.style import FPS, WHITE, font

SIZE = (420, 140)
PILL = (40, 26, 379, 113)
RED = (220, 29, 39)
PULSE, PERIOD, PHASE_S = 0.06, 1.2, 0.996


def _bell(d: ImageDraw.ImageDraw, cx: float, cy: float, s: float) -> None:
    d.pieslice((cx - 13 * s, cy - 16 * s, cx + 13 * s, cy + 10 * s), 180, 360, fill=WHITE)
    d.polygon(
        [
            (cx - 13 * s, cy - 3 * s),
            (cx + 13 * s, cy - 3 * s),
            (cx + 17 * s, cy + 11 * s),
            (cx - 17 * s, cy + 11 * s),
        ],
        fill=WHITE,
    )
    d.ellipse((cx - 2.5 * s, cy - 19 * s, cx + 2.5 * s, cy - 14 * s), fill=WHITE)
    d.ellipse((cx - 5 * s, cy + 12 * s, cx + 5 * s, cy + 20 * s), fill=WHITE)


def button(label: str = "SUBSCRIBE") -> Image.Image:
    im = shadow(SIZE, PILL, 44, offset=4, blur=5, opacity=0.5)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(PILL, 44, fill=(*RED, 255), outline=(*WHITE, 255), width=3)
    d.text((88, 84), label, font=font("Poppins-Medium", 37), fill=WHITE, anchor="ls")
    _bell(d, 334, 70, 1.2)
    return im


def subscribe_frames(duration: float, *, label: str = "SUBSCRIBE", fps: int = FPS) -> Iterator[Image.Image]:
    still = button(label)
    for f in range(round(duration * fps)):
        t = f / fps
        alpha = min(ease_out_cubic(progress(t, 0, 0.3)), 1 - progress(t, duration - 0.3, 0.3))
        k = 1 + PULSE * math.cos(2 * math.pi * (t - PHASE_S) / PERIOD) * progress(t, 0.5, 0.1)
        pic = still
        if abs(k - 1) > 1e-3:
            big = still.resize((round(SIZE[0] * k), round(SIZE[1] * k)), Image.LANCZOS)
            pic = Image.new("RGBA", SIZE, (0, 0, 0, 0))
            ox, oy = (SIZE[0] - big.width) // 2, (SIZE[1] - big.height) // 2
            pic.alpha_composite(big, (max(ox, 0), max(oy, 0)), (max(-ox, 0), max(-oy, 0)))
        yield with_alpha(pic, alpha)
