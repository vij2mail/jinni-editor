"""seed_library.py: approved layout and names, contact/Shimmer/emblem checks, create-only upload."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from shree_jobs import library
from shree_jobs.runtime import LocalStorage

ROOT = Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location("seed_library", ROOT / "scripts/library/seed_library.py")
assert _spec and _spec.loader
seed = importlib.util.module_from_spec(_spec)
sys.modules["seed_library"] = seed  # dataclasses look their module up
_spec.loader.exec_module(seed)

APPROVED = json.loads(seed.APPROVED_PLANS[0].read_text(encoding="utf-8"))["beauty"]["parameters"]
EMBLEMS = ["Aquarius Water Bearer.gif", "Aries Zodiac Emblem-1.gif", "Cancer Zodiac Emblem-4.gif",
           "Capricorn Gold Emblem.png", "Gemini Twins Emblem-3.gif", "Leo Zodiac Lion-5.gif",
           "Libra in Golden Balance.png", "Pisces Koi Zodiac.png", "Sagittarius Zodiac Archer.png",
           "Scorpio Zodiac Grid.gif", "Taurus Zodiac Medallion-2.gif",
           "Virgo Celestial Maiden Sequence-6.gif"]  # fmt: skip


def put(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    w = tmp_path / "Workshop"
    put(
        w / "tools/beauty/presets/Shimmer.json",
        json.dumps({"name": "Shimmer", "description": "x", **APPROVED}),
    )
    put(w / "tools/beauty/presets/Soft.json", "{}")
    put(w / seed.LOGO, "logo")
    for e in EMBLEMS:
        put(w / "Horoscope" / e, e)
    b = w / "b-role-videos"
    put(b / "Claude/Love/Crush proposing with a rose.mp4", "crush")
    put(b / "Claude/Neutral-calm/Meditation, third-eye glow.mp4", "med")
    put(b / "GoogleFlow/Happiness/Friends_smiling_and_walking_b81603d5.mp4", "friends")
    put(b / "pexels/horizontal/Love/6028842-hd_1920_1080_25fps.mp4", "love1")
    put(b / "pexels/horizontal/Relationship/6028842-hd_1920_1080_25fps.mp4", "love1")  # copy of Love
    put(b / "pexels/horizontal/Neutral/8102717-uhd_4096_2160_25fps.mp4", "n")
    put(b / "pexels/horizontal/Neutral/8102717-uhd_4096_2160_25fps (1).mp4", "n")  # duplicate
    put(b / "pexels/horizontal/misc/Tarot_With_Shree_111_Intro_5sec.mp4", "intro5")
    (b / "pexels/horizontal/New folder").mkdir(parents=True)
    (b / "pexels/Vertical").mkdir(parents=True)
    put(w / "intro-video/shree-intro-latest.mp4", "intro")
    put(w / "background-music/111_bg_music1.mpeg", "m1")
    return w


def test_plan_uses_the_approved_layout_and_names(ws: Path) -> None:
    plan = seed.make_plan(ws)
    objects = [i.object for i in plan.items]
    assert (
        "presets/Shimmer.json" in objects
        and "channel/reference.md" in objects
        and "branding/logo.png" in objects
    )
    assert sorted(o for o in objects if o.startswith("horoscope/")) == sorted(
        f"horoscope/{s}.{'png' if s in ('capricorn', 'libra', 'pisces', 'sagittarius') else 'gif'}"
        for s in library.SIGNS
    )
    assert "broll/Love/claude-crush-proposing-with-a-rose.mp4" in objects
    assert "broll/Neutral-calm/claude-meditation-third-eye-glow.mp4" in objects
    assert "broll/Happiness/googleflow-friends-smiling-and-walking-b81603d5.mp4" in objects
    assert "broll/Love/pexels-6028842-hd-1920-1080-25fps.mp4" in objects
    assert "templates/intro.mp4" in objects and "music/111-bg-music1.mpeg" in objects
    assert not any("intro-5sec" in o for o in objects)  # the channel intro is not B-roll
    assert len([o for o in objects if o.startswith("broll/Neutral/")]) == 1  # "(1)" copy left out
    assert len(plan.duplicates) == 2
    assert any("New folder" in s for s in plan.skipped) and any("Vertical" in s for s in plan.skipped)
    for o in objects:  # one naming convention: lower-case slugs, emotion folders as in library.EMOTIONS
        name = o.rsplit("/", 1)[-1]
        assert o.startswith(("presets/", "channel/", "branding/")) or name == name.lower()
        assert " " not in o and "," not in o


def test_the_approved_shimmer_settings_are_required(ws: Path) -> None:
    changed = {**APPROVED, "glow": {"enabled": True, "strength": 80}}
    put(ws / "tools/beauty/presets/Shimmer.json", json.dumps({"name": "Shimmer", **changed}))
    with pytest.raises(seed.SeedError, match="glow"):
        seed.make_plan(ws)


def test_every_sign_needs_an_emblem(ws: Path) -> None:
    (ws / "Horoscope" / "Leo Zodiac Lion-5.gif").unlink()
    with pytest.raises(seed.SeedError, match="leo"):
        seed.make_plan(ws)


def test_the_reference_file_has_every_approved_kind_of_contact() -> None:
    text = seed.REFERENCE.read_text(encoding="utf-8")
    seed.check_reference(text)
    assert library.instagram_handle(text) == "@shree_miracle"
    for k in ("TAROT WITH SHREE 111", "Psychic Drishty", "shreetarotreadings@gmail.com"):
        assert k in text
    assert "90370" not in text and "Shreespiritual111" not in text  # no WhatsApp; the old email is gone
    for rule in ("Effect-free sections", "Narration-synchronized B-roll", "Shimmer"):
        assert rule in text
    with pytest.raises(seed.SeedError, match="email"):
        seed.check_reference("Instagram @shree_miracle\nFacebook: Psychic Drishty")
    with pytest.raises(seed.SeedError, match="phone"):
        seed.check_reference(
            "Instagram @shree_miracle\nFacebook: Psychic Drishty\nWhatsApp: +91 90370 59303\nEmail: a@b.com"
        )


def test_upload_is_create_only(ws: Path, tmp_path: Path) -> None:
    plan = seed.make_plan(ws)
    s = LocalStorage(tmp_path / "gcs")
    first = seed.upload(s, ws, plan, bucket="gs://lib")
    assert len(first["uploaded"]) == len(plan.items) and not first["conflicts"]
    assert seed.upload(s, ws, plan, bucket="gs://lib")["kept"] == first["uploaded"]
    s.path("gs://lib/branding/logo.png").write_text("someone else's logo")
    again = seed.upload(s, ws, plan, bucket="gs://lib")
    assert again["conflicts"] == ["branding/logo.png"]
    assert s.read_bytes("gs://lib/branding/logo.png") == b"someone else's logo"  # never replaced


def test_dev_bucket_only() -> None:
    assert seed.BUCKET == "gs://jinni-editor-dev-shree-library"
