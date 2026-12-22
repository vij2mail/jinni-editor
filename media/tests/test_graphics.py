import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from shree_contracts import EffectsPlan
from shree_contracts.effects_plan import CardText, Graphic, PanelText
from shree_evals import golden as gold
from shree_media.graphics import (
    branding_layer,
    card_frames,
    card_size,
    keyword_image,
    logo_layer,
    panel_frames,
    render_graphic,
    render_keyword,
    subscribe_frames,
    write_webm,
)

FIX = Path(__file__).parents[2] / "contracts" / "tests" / "fixtures"
GEMINI, CANCER = "fd8bc9bdad744be4b90b29f5220e784a", "806f84b81b9a403ba2d08a430cd56f2c"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def decode(path: str) -> bytes:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-c:v",
        "libvpx-vp9",
        "-i",
        path,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-",
    ]
    return subprocess.run(cmd, capture_output=True, check=True).stdout


def plan(vid: str, name: str = "effects-plan_v3.json") -> EffectsPlan:
    return EffectsPlan.model_validate_json((FIX / vid / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("vid", [GEMINI, CANCER])
def test_card_sizes_match_the_approved_cards(vid: str) -> None:
    cards = [g for g in plan(vid).graphics if g.text is not None]
    diffs = [card_size(g.text)[0] - g.width for g in cards if g.text]
    assert all(card_size(g.text)[1] == g.height for g in cards if g.text)  # heights exact
    assert sum(abs(d) <= 1 for d in diffs) >= len(diffs) - 1, diffs  # all but one within 1 px
    assert max(abs(d) for d in diffs) <= 5, diffs


def test_card_animation_timing() -> None:
    text = CardText(title="CAREER", lines=["One", "Two", "Three"])
    frames = [np.array(f) for f in card_frames(text, 10.0)]
    assert len(frames) == 300
    w, h = card_size(text)
    alpha = [f[h // 2, w // 2, 3] for f in frames]
    assert alpha[0] == 0 and alpha[9] >= 240 and alpha[-1] <= 2  # 0.3 s fade in, faded out at the end

    def left_edge(f: np.ndarray) -> int:
        return int(np.flatnonzero(f[h // 2, :, 3] > 200)[0])

    assert left_edge(frames[9]) == pytest.approx(30 - 12, abs=2)  # ease-out-back overshoot
    assert left_edge(frames[20]) == 30

    def ink(f: np.ndarray, k: int) -> int:  # white text pixels of line k, inside the card
        band = f[150 + 62 * k : 196 + 62 * k, 70 : w - 70]
        return int(((band[..., :3] > 200).all(-1) & (band[..., 3] > 200)).sum())

    lines = [[ink(f, k) for k in range(3)] for f in frames]
    assert (
        lines[20] == [0, 0, 0] and lines[40][0] > 0 and lines[40][2] == 0 and lines[60][2] > 0
    )  # one by one


def test_min_width_and_two_line_height() -> None:
    assert card_size(CardText(title="X", lines=["a", "b"])) == (580, 338)


def _emblem(tmp_path: Path) -> Path:
    frames = [Image.new("RGB", (100, 100), c) for c in [(200, 0, 0), (0, 0, 200)]]
    p = tmp_path / "emblem.gif"
    frames[0].save(p, save_all=True, append_images=frames[1:], duration=500, loop=0)
    return p


def test_panel_plays_the_emblem_and_fades(tmp_path: Path) -> None:
    frames = [np.array(f) for f in panel_frames("MITHUN • GEMINI", _emblem(tmp_path), 2.0, subtitle="2027")]
    assert len(frames) == 60 and frames[0][280, 224, 3] == 0 and frames[30][280, 224, 3] == 255
    red, blue = frames[10][280, 224], frames[20][280, 224]  # 0.33 s: 1st GIF frame, 0.67 s: 2nd
    assert red[0] > 150 > red[2] and blue[2] > 150 > blue[0]


def test_subscribe_pulses_with_a_1_2_s_period() -> None:
    frames = [np.array(f) for f in subscribe_frames(6.0)][30:150]
    widths = np.array([np.ptp(np.flatnonzero(f[70, :, 3] > 128)) for f in frames], float)
    lag = np.argmax([np.corrcoef(widths[:-k], widths[k:])[0, 1] for k in range(20, 60)]) + 20
    assert lag == pytest.approx(36, abs=2)  # 1.2 s at 30 fps
    assert (widths.max() - widths.min()) / widths.mean() == pytest.approx(0.12, abs=0.02)


def test_keyword_sizes_match_the_approved_pngs() -> None:
    pro = plan(GEMINI, "effects-plan_pro.json").pro
    assert pro is not None
    for it in pro.keyword_text.items:
        im = keyword_image(it.word, pro.keyword_text.style, it.pre)
        assert im.height == it.height and abs(im.width - it.width) <= 8


def test_static_layers(tmp_path: Path) -> None:
    b = np.array(branding_layer("@shree_miracle", 2027))
    assert b.shape == (1080, 1920, 4) and b[68, 300, 3] > 200 and b[1040, 1700, 3] > 0 and b[540, 960, 3] == 0
    logo = tmp_path / "logo.png"
    Image.new("RGBA", (400, 200), (120, 40, 140, 255)).save(logo)
    lg = np.array(logo_layer(logo))
    assert lg[95, 1745, 3] == pytest.approx(round(255 * 0.72), abs=3) and lg[540, 960, 3] == 0


@needs_ffmpeg
def test_webm_keeps_alpha_and_never_overwrites(tmp_path: Path) -> None:
    out = tmp_path / "card.webm"
    times = {"source_start": 1, "source_end": 3, "edit_start": 1, "edit_end": 3, "duration": 2.0}
    text = CardText(title="A", lines=["b", "c"])
    g = Graphic(id="c", type="info_card", file="c.webm", x=0, y=0, width=580, height=338, text=text, **times)
    assert render_graphic(g, out) == 60
    raw = decode(str(out))
    fr = np.frombuffer(raw, np.uint8).reshape(-1, 338, 580, 4)
    assert len(fr) == 60 and fr[0, ..., 3].max() <= 2 and fr[30, 169, 290, 3] > 230 and fr[30, 2, 2, 3] < 10
    with pytest.raises(FileExistsError):
        render_graphic(g, out)
    with pytest.raises(ValueError, match="panel text"):
        render_graphic(g.model_copy(update={"type": "sun_sign_panel"}), tmp_path / "p.webm")
    pro = plan(GEMINI, "effects-plan_pro.json").pro
    assert pro is not None
    assert render_keyword(pro.keyword_text.items[0], pro.keyword_text.style, tmp_path / "kw.png")[1] == 134
    assert write_webm(iter([Image.new("RGBA", (8, 8))] * 3), tmp_path / "t.webm") == 3


def test_panel_contract_field_is_optional() -> None:
    g = next(g for g in plan(GEMINI).graphics if g.type == "sun_sign_panel")
    assert g.panel is None
    PanelText(title="MITHUN • GEMINI", subtitle="2027 • Yearly Reading", sign="gemini")


@pytest.mark.golden
@pytest.mark.skipif(gold.root() is None, reason="SHREE_GOLDEN_ROOT not set")
def test_career_card_matches_the_approved_webm() -> None:
    g = next(g for g in plan(GEMINI).graphics if g.id == "ge_car")
    raw = decode(str(gold.golden_file(GEMINI, g.file)))
    ap = np.frombuffer(raw, np.uint8).reshape(-1, g.height, g.width, 4)
    assert g.text is not None
    ours = list(card_frames(g.text, g.duration))

    def over(x: np.ndarray) -> np.ndarray:
        return x[..., :3] * x[..., 3:] / 255 + 60 * (1 - x[..., 3:] / 255)

    w = min(ap.shape[2], ours[0].width)
    for k in (9, 90, 150):
        o, a = np.array(ours[k], float)[:, :w], ap[k].astype(float)[:, :w]
        assert np.abs(over(o) - over(a)).mean() < 13, k


def test_text_layout_requires_raqm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without Raqm (Windows Pillow wheels lack FriBiDi) cards come out 2-13 px wider than the
    approved ones, so drawing text must stop with a clear error instead."""
    from PIL import features
    from shree_media.graphics import style

    style.font.cache_clear()
    monkeypatch.setattr(features, "check_feature", lambda name: name != "raqm")
    try:
        with pytest.raises(style.TextLayoutError, match="FriBiDi"):
            card_size(CardText(title="CAREER", lines=["One"]))
    finally:
        monkeypatch.undo()
        style.font.cache_clear()
    assert card_size(CardText(title="X", lines=["a", "b"])) == (580, 338)
