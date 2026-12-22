"""Channel look (measured on the approved Gemini v3 assets) and the packaged fonts."""

from functools import cache
from importlib import resources

from PIL import ImageFont, features

GOLD = (232, 184, 74)  # #E8B84A border, rules
LIGHT_GOLD = (255, 221, 140)  # #FFDD8C titles
CARD_BG = (32, 7, 48)  # #200730
CARD_ALPHA = 0.95
WHITE = (255, 255, 255)
RED = (220, 30, 40)
FPS = 30


class TextLayoutError(RuntimeError):
    """Pillow cannot use Raqm (HarfBuzz shaping with kerning) here, so text would be measured wrong."""


def require_raqm() -> None:
    """The approved cards were measured with Raqm. Pillow's BASIC fallback ignores kerning and makes
    cards 2-13 px wider (measured on the approved Gemini and Cancer cards), so refuse to draw.

    Pillow wheels load FriBiDi at run time: Linux needs ``libfribidi0`` (in the CI runner and the
    shree-media image); Windows needs ``fribidi-0.dll`` (or ``fribidi.dll``) on PATH, e.g. from the
    conda-forge ``fribidi`` package.
    """
    if not features.check_feature("raqm"):
        raise TextLayoutError(
            "Pillow's Raqm text layout is not available (FriBiDi not found), so card text would be "
            "measured without kerning and cards would not match the approved ones. Install FriBiDi: "
            "Linux `apt-get install libfribidi0`; Windows: put fribidi-0.dll on PATH "
            '(e.g. conda-forge `fribidi`). Check: python -c "from PIL import features; '
            "print(features.check_feature('raqm'))\""
        )


@cache
def font(name: str, size: float, variation: str | None = None) -> ImageFont.FreeTypeFont:
    """``name``: PlayfairDisplay-Variable, Cinzel-Variable, Poppins-Regular/Medium/SemiBold."""
    require_raqm()
    path = resources.files("shree_media.data").joinpath("fonts", f"{name}.ttf")
    f = ImageFont.truetype(str(path), size, layout_engine=ImageFont.Layout.RAQM)
    if variation:
        f.set_variation_by_name(variation)
    return f


def hexrgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
