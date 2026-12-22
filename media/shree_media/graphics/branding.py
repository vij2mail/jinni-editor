"""Static full-frame layers shown over the whole reading (never on effect-free sections).

* ``branding_layer``: Instagram pill top-left (gold outline, dark purple, Instagram glyph, the
  handle) and '(c) <year> TAROT WITH SHREE 111 | All Rights Reserved' bottom-right, white ~65 %.
* ``logo_layer``: the channel logo top-right on a soft cream glow plate, 72 % opacity.
Contacts come from the caller (the channel reference file in shree-library), never hard-coded.
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from shree_media.graphics.layers import text_shadow, with_alpha
from shree_media.graphics.style import CARD_BG, GOLD, WHITE, font

FRAME = (1920, 1080)
PILL = (38, 36, 438, 101)


def _instagram_glyph(size: int) -> Image.Image:
    g = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    grad = Image.linear_gradient("L").resize((size, size)).rotate(45)
    pink = Image.new("RGBA", (size, size), (221, 42, 123, 255))
    orange = Image.new("RGBA", (size, size), (245, 133, 41, 255))
    col = Image.composite(pink, orange, grad)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), size // 4, fill=255)
    g.paste(col, (0, 0), mask)
    d = ImageDraw.Draw(g)
    s = size
    d.rounded_rectangle((s * 0.2, s * 0.2, s * 0.8, s * 0.8), s * 0.17, outline=WHITE, width=max(2, s // 16))
    d.ellipse((s * 0.36, s * 0.36, s * 0.64, s * 0.64), outline=WHITE, width=max(2, s // 16))
    d.ellipse((s * 0.66, s * 0.27, s * 0.73, s * 0.34), fill=WHITE)
    return g


def branding_layer(instagram: str, year: int, *, channel: str = "TAROT WITH SHREE 111") -> Image.Image:
    im = Image.new("RGBA", FRAME, (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(PILL, 32, fill=(*CARD_BG, 235), outline=(*GOLD, 255), width=3)
    im.alpha_composite(_instagram_glyph(48), (PILL[0] + 22, PILL[1] + 9))
    d.text((PILL[0] + 86, 82), instagram, font=font("Poppins-Medium", 32), fill=WHITE, anchor="ls")
    txt = Image.new("RGBA", FRAME, (0, 0, 0, 0))
    ImageDraw.Draw(txt).text((1879, 1050), f"\u00a9 {year} {channel}  |  All Rights Reserved",
                             font=font("Poppins-Regular", 28), fill=(*WHITE, 166), anchor="rs")  # fmt: skip
    im.alpha_composite(text_shadow(txt, offset=(2, 2), blur=1.5, opacity=0.6))
    im.alpha_composite(txt)
    return im


# Formats Pillow may open for the channel logo (decoder chosen by content; TIFF and the rest refused,
# see CVE-2026-137940).
LOGO_FORMATS = ("PNG", "JPEG", "WEBP")


def logo_layer(
    logo: str | Path, *, box: tuple[int, int, int, int] = (1580, 0, 1910, 187), opacity: float = 0.72
) -> Image.Image:
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    plate = Image.new("L", (w, h), 0)
    ImageDraw.Draw(plate).rounded_rectangle((14, 10, w - 15, h - 11), 24, fill=235)
    plate = plate.filter(ImageFilter.GaussianBlur(10))
    layer = Image.new("RGBA", (w, h), (246, 238, 222, 0))
    layer.putalpha(plate)
    with Image.open(logo, formats=LOGO_FORMATS) as lg:
        fitted = ImageOps.contain(lg.convert("RGBA"), (w - 40, h - 24), Image.LANCZOS)
    layer.alpha_composite(fitted, ((w - fitted.width) // 2, (h - fitted.height) // 2))
    im = Image.new("RGBA", FRAME, (0, 0, 0, 0))
    im.alpha_composite(with_alpha(layer, opacity), (x0, y0))
    return im
