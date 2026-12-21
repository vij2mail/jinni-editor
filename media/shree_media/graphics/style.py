"""Channel look (measured on the approved Gemini v3 assets) and the packaged fonts."""

from functools import cache
from importlib import resources

from PIL import ImageFont

GOLD = (232, 184, 74)  # #E8B84A border, rules
LIGHT_GOLD = (255, 221, 140)  # #FFDD8C titles
CARD_BG = (32, 7, 48)  # #200730
CARD_ALPHA = 0.95
WHITE = (255, 255, 255)
RED = (220, 30, 40)
FPS = 30


@cache
def font(name: str, size: float, variation: str | None = None) -> ImageFont.FreeTypeFont:
    """``name``: PlayfairDisplay-Variable, Cinzel-Variable, Poppins-Regular/Medium/SemiBold."""
    path = resources.files("shree_media.data").joinpath("fonts", f"{name}.ttf")
    f = ImageFont.truetype(str(path), size)
    if variation:
        f.set_variation_by_name(variation)
    return f


def hexrgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
