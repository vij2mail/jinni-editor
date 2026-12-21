"""Keyword text (months/years actually spoken) as a transparent PNG.

Port of the laptop's tools/pro/textfx.py ``keyword_png`` (approved pro preset): optional small
'pre' line in the secondary colour, the word in the highlight colour with a short underline, on
a soft dark plate with a drop shadow. Style comes from the contract (``KeywordStyle``); the
renderer animates it (fade + slide-in + fade-out, ``KeywordAnimation``).
"""

from PIL import Image, ImageDraw, ImageFilter
from shree_contracts.effects_plan import KeywordStyle

from shree_media.graphics.style import font, hexrgb


def _fonts(style: KeywordStyle):  # type: ignore[no-untyped-def]
    name = style.font.removesuffix(".ttf")
    big = font(name, style.size)
    small = font(name.replace("SemiBold", "Regular"), int(style.size * 0.55))
    return big, small


def keyword_image(word: str, style: KeywordStyle, pre: str = "") -> Image.Image:
    big, small = _fonts(style)
    pad = 24
    pw = small.getbbox(pre.upper())[2] if pre else 0
    wb = big.getbbox(word)
    w = pad * 2 + max(pw, wb[2]) + 8
    h = pad * 2 + (int(style.size * 0.7) if pre else 0) + wb[3] + 18
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    y = pad
    if pre:
        d.text((pad + 4, y), pre.upper(), font=small, fill=(*hexrgb(style.secondary), 255))
        y += int(style.size * 0.7)
    d.text((pad + 4, y), word, font=big, fill=(*hexrgb(style.highlight), 255))
    d.rectangle(
        [pad + 4, y + wb[3] + 8, pad + 4 + min(wb[2], 140), y + wb[3] + 12],
        fill=(*hexrgb(style.highlight), 230),
    )
    if style.plate:  # soft dark plate so the text reads on any background
        pl = Image.new("RGBA", im.size, (0, 0, 0, 0))
        plate = (*hexrgb(style.plate), int(255 * style.plate_opacity))
        ImageDraw.Draw(pl).rounded_rectangle([4, 6, w - 4, h - 6], radius=18, fill=plate)
        pl.alpha_composite(im)
        im = pl
    if style.shadow:
        a = im.split()[3].filter(ImageFilter.GaussianBlur(5))
        sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
        sh.putalpha(a.point(lambda v: int(v * 0.65)))
        base = Image.new("RGBA", im.size, (0, 0, 0, 0))
        base.alpha_composite(sh, (3, 3))
        base.alpha_composite(im)
        im = base
    return im
