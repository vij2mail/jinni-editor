"""Sun-sign panel: '<HINDI> • <ENGLISH>' title, the sign's emblem in a gold frame, a subtitle.

Measured on the approved Gemini panel (460x560 canvas, 8.5 s): panel 449x547 at (0, 0) with a
soft shadow right/below; body #1D062C at 91 %; 4 px gold border, radius 22; title Cinzel Bold,
gold, centred at y ~40; emblem window x 31-417, y 77-463 (3 px gold frame, radius 18), emblem
scaled to cover it; subtitle Playfair Display SemiBold, white, baseline ~520. Fades in over
0.4 s while growing from 98 % to 100 % (ease-out), fades out over the last 0.35 s. An animated
GIF emblem keeps playing (frame durations from the file).
"""

from collections.abc import Iterator
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps, ImageSequence

from shree_media.graphics.anim import ease_out_cubic, progress
from shree_media.graphics.layers import shadow, text_shadow, with_alpha
from shree_media.graphics.style import FPS, GOLD, LIGHT_GOLD, WHITE, font

SIZE = (460, 560)
BOX = (0, 0, 448, 546)
WINDOW = (31, 77, 417, 463)
BODY = (29, 6, 44)
BODY_ALPHA = 0.91
RADIUS = 22
FADE_IN, FADE_OUT = 0.4, 0.35


# Formats Pillow may open for a sign emblem (stills + the animated GIFs in Horoscope/). Pillow picks
# the decoder from the file's content, not its name, so anything else (TIFF above all: CVE-2026-137940
# is a crafted TIFF) is refused with UnidentifiedImageError even when it is named .png.
EMBLEM_FORMATS = ("PNG", "JPEG", "WEBP", "GIF")


def _emblem_frames(path: str | Path) -> list[tuple[Image.Image, float]]:
    """(frame fitted to the window, seconds it shows) for a still image or an animated GIF."""
    w, h = WINDOW[2] - WINDOW[0], WINDOW[3] - WINDOW[1]
    with Image.open(path, formats=EMBLEM_FORMATS) as im:
        out = []
        for fr in ImageSequence.Iterator(im):
            dur = (fr.info.get("duration") or 100) / 1000
            out.append((ImageOps.fit(fr.convert("RGBA"), (w, h), Image.LANCZOS), dur))
    return out


def _showing(frames: list[tuple[Image.Image, float]], pos: float) -> Image.Image:
    """The GIF frame on screen ``pos`` seconds into one loop."""
    for im, d in frames:
        if pos < d:
            return im
        pos -= d
    return frames[-1][0]


def _static(title: str, subtitle: str) -> tuple[Image.Image, Image.Image]:
    """(under the emblem: shadow + body + border + title + subtitle, over it: the window frame)."""
    base = shadow(SIZE, BOX, RADIUS, offset=6, blur=6, opacity=0.5)
    d = ImageDraw.Draw(base)
    d.rounded_rectangle(BOX, RADIUS, fill=(*BODY, round(255 * BODY_ALPHA)), outline=(*GOLD, 255), width=4)
    txt = Image.new("RGBA", SIZE, (0, 0, 0, 0))
    td = ImageDraw.Draw(txt)
    td.text((224, 57), title, font=font("Cinzel-Variable", 37, "Bold"), fill=(*LIGHT_GOLD, 255), anchor="ms")
    td.text(
        (224, 520),
        subtitle,
        font=font("PlayfairDisplay-Variable", 33, "SemiBold"),
        fill=(*WHITE, 255),
        anchor="ms",
    )
    base.alpha_composite(text_shadow(txt))
    base.alpha_composite(txt)
    frame = Image.new("RGBA", SIZE, (0, 0, 0, 0))
    ImageDraw.Draw(frame).rounded_rectangle(WINDOW, 18, outline=(*GOLD, 255), width=3)
    return base, frame


def panel_frames(
    title: str, emblem: str | Path, duration: float, *, subtitle: str = "", fps: int = FPS
) -> Iterator[Image.Image]:
    base, window_frame = _static(title, subtitle)
    emblem_frames = _emblem_frames(emblem)
    total = sum(d for _, d in emblem_frames)
    mask = Image.new("L", (WINDOW[2] - WINDOW[0], WINDOW[3] - WINDOW[1]), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, mask.width - 1, mask.height - 1), 18, fill=255)
    for f in range(round(duration * fps)):
        t = f / fps
        pic = base.copy()
        pic.paste(_showing(emblem_frames, t % total if total > 0 else 0.0), WINDOW[:2], mask)
        pic.alpha_composite(window_frame)
        grow = 0.98 + 0.02 * ease_out_cubic(progress(t, 0, 0.5))
        if grow < 0.9999:
            small = pic.resize((round(SIZE[0] * grow), round(SIZE[1] * grow)), Image.LANCZOS)
            pic = Image.new("RGBA", SIZE, (0, 0, 0, 0))
            pic.alpha_composite(small, ((SIZE[0] - small.width) // 2, (SIZE[1] - small.height) // 2))
        alpha = min(progress(t, 0, FADE_IN), 1 - progress(t, duration - FADE_OUT, FADE_OUT))
        yield with_alpha(pic, alpha)
