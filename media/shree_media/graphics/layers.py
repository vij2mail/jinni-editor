"""Small RGBA helpers on PIL images."""

import numpy as np
from PIL import Image, ImageDraw, ImageFilter


def with_alpha(im: Image.Image, a: float) -> Image.Image:
    if a >= 0.999:
        return im
    arr = np.array(im)
    arr[..., 3] = (arr[..., 3].astype(np.float32) * max(0.0, a)).astype(np.uint8)
    return Image.fromarray(arr, "RGBA")


def shadow(size: tuple[int, int], box: tuple[int, int, int, int], radius: int, *, offset: int = 8,
           blur: float = 11.0, opacity: float = 0.55) -> Image.Image:  # fmt: skip
    """Soft drop shadow of a rounded box, falling downward."""
    sh = Image.new("L", size, 0)
    x0, y0, x1, y1 = box
    ImageDraw.Draw(sh).rounded_rectangle((x0, y0 + offset, x1, y1 + offset), radius, fill=int(255 * opacity))
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    out = Image.new("RGBA", size, (0, 0, 0, 0))
    out.putalpha(sh)
    return out


def text_with_spacing(
    draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, font, fill, spacing: float
) -> None:  # type: ignore[no-untyped-def]
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill, anchor="ls")
        x += font.getlength(ch) + spacing


def spaced_length(text: str, font, spacing: float) -> float:  # type: ignore[no-untyped-def]
    return sum(font.getlength(c) for c in text) + spacing * max(0, len(text) - 1)


def text_shadow(
    layer: Image.Image, *, offset: tuple[int, int] = (2, 3), blur: float = 2.0, opacity: float = 0.7
) -> Image.Image:
    """Soft dark shadow of a text layer (same size), to put under it."""
    a = layer.split()[3].filter(ImageFilter.GaussianBlur(blur)).point(lambda v: int(v * opacity))
    sh = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    sh.putalpha(a)
    out = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    out.alpha_composite(sh, offset)
    return out
