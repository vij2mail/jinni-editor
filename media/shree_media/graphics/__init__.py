"""Overlay graphics rendered from contract inputs: info cards, sun-sign panel, subscribe button,
keyword text and the static branding/logo layers. Look and timing measured on the approved
Gemini v3 / pro assets (see each module)."""

from pathlib import Path

from shree_contracts.effects_plan import Graphic, GraphicType, KeywordItem, KeywordStyle

from shree_media.graphics.branding import branding_layer, logo_layer
from shree_media.graphics.card import card_frames, card_size
from shree_media.graphics.encode import write_png, write_webm
from shree_media.graphics.keyword import keyword_image
from shree_media.graphics.panel import panel_frames
from shree_media.graphics.subscribe import subscribe_frames


def render_graphic(g: Graphic, out: str | Path, *, emblem: str | Path | None = None) -> int:
    """Render one effects-plan graphic to a VP9-alpha WebM; returns the frame count.
    ``emblem``: the sign's emblem from shree-library (sun-sign panel only)."""
    if g.type == GraphicType.INFO_CARD:
        if g.text is None:
            raise ValueError(f"{g.id}: an info card needs text")
        frames = card_frames(g.text, g.duration)
    elif g.type == GraphicType.SUN_SIGN_PANEL:
        if g.panel is None or emblem is None:
            raise ValueError(f"{g.id}: a sun-sign panel needs panel text and an emblem")
        frames = panel_frames(g.panel.title, emblem, g.duration, subtitle=g.panel.subtitle)
    elif g.type == GraphicType.SUBSCRIBE_BUTTON:
        frames = subscribe_frames(g.duration)
    else:  # pragma: no cover - enum is closed
        raise ValueError(g.type)
    return write_webm(frames, out)


def render_keyword(item: KeywordItem, style: KeywordStyle, out: str | Path) -> tuple[int, int]:
    """Render one keyword as a transparent PNG; returns its size."""
    im = keyword_image(item.word, style, item.pre)
    write_png(im, out)
    return im.size


__all__ = [
    "branding_layer",
    "card_frames",
    "card_size",
    "keyword_image",
    "logo_layer",
    "panel_frames",
    "render_graphic",
    "render_keyword",
    "subscribe_frames",
    "write_png",
    "write_webm",
]
