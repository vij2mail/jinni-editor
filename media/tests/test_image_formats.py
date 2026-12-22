"""Which image formats the graphics code lets Pillow decode (CVE-2026-137940 mitigation).

CVE-2026-137940 (Pillow <= 13.1.0, no fixed release yet) is reached through a crafted TIFF that
decodes to a mode "I" image. The channel logo and the sign emblems are the only images we open, so
they are limited to the formats we use; Pillow picks the decoder from the file's bytes, so a TIFF
is refused even when it is named .png.
"""

from pathlib import Path

import numpy as np
import pytest
from PIL import Image, UnidentifiedImageError
from shree_media.graphics import logo_layer, panel_frames
from shree_media.graphics.branding import LOGO_FORMATS
from shree_media.graphics.panel import EMBLEM_FORMATS, _emblem_frames


def _save(tmp_path: Path, name: str, fmt: str, mode: str = "RGB") -> Path:
    p = tmp_path / name
    Image.new(mode, (64, 64), (180, 40, 120) if mode != "I" else -(2**31)).save(p, format=fmt)
    return p


def test_permitted_formats_are_exactly_the_ones_we_use() -> None:
    assert LOGO_FORMATS == ("PNG", "JPEG", "WEBP")
    assert EMBLEM_FORMATS == ("PNG", "JPEG", "WEBP", "GIF")
    assert "TIFF" not in LOGO_FORMATS + EMBLEM_FORMATS


@pytest.mark.parametrize(("fmt", "ext"), [("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp")])
def test_logo_accepts_png_jpeg_webp(tmp_path: Path, fmt: str, ext: str) -> None:
    lg = np.array(logo_layer(_save(tmp_path, f"logo.{ext}", fmt)))
    assert lg[95, 1745, 3] == pytest.approx(round(255 * 0.72), abs=3)


@pytest.mark.parametrize(("fmt", "ext"), [("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp"), ("GIF", "gif")])
def test_emblem_accepts_png_jpeg_webp_gif(tmp_path: Path, fmt: str, ext: str) -> None:
    frames = _emblem_frames(_save(tmp_path, f"sign.{ext}", fmt))
    assert len(frames) == 1 and frames[0][0].size == (386, 386)


def test_animated_gif_emblem_keeps_every_frame_and_its_timing(tmp_path: Path) -> None:
    p = tmp_path / "gemini.gif"
    colours = [(200, 0, 0), (0, 200, 0), (0, 0, 200)]
    first, *rest = [Image.new("RGB", (100, 100), c) for c in colours]
    first.save(p, save_all=True, append_images=rest, duration=[200, 300, 500], loop=0)
    frames = _emblem_frames(p)
    assert [round(d, 3) for _, d in frames] == [0.2, 0.3, 0.5]
    assert [np.array(im)[193, 193, :3].argmax() for im, _ in frames] == [0, 1, 2]  # red, green, blue
    video = list(panel_frames("MITHUN • GEMINI", p, 1.0, subtitle="2027"))
    assert len(video) == 30


def test_logo_refuses_gif(tmp_path: Path) -> None:
    with pytest.raises(UnidentifiedImageError):
        logo_layer(_save(tmp_path, "logo.gif", "GIF"))


@pytest.mark.parametrize("name", ["evil.tif", "evil.png"])  # the extension does not matter
@pytest.mark.parametrize("mode", ["RGB", "I"])  # "I" holding INT32_MIN is the CVE's shape
def test_tiff_is_refused(tmp_path: Path, name: str, mode: str) -> None:
    p = _save(tmp_path, name, "TIFF", mode)
    with Image.open(p) as im:  # it really is a TIFF Pillow could decode
        assert im.format == "TIFF"
    with pytest.raises(UnidentifiedImageError):
        logo_layer(p)
    with pytest.raises(UnidentifiedImageError):
        _emblem_frames(p)
    with pytest.raises(UnidentifiedImageError):
        list(panel_frames("X", p, 1.0))
