from pathlib import Path

import numpy as np
import pytest
from shree_contracts.analysis import SectionKind
from shree_evals import golden as gold
from shree_media.sections import (
    END_CARDS,
    OPENING_S,
    TEMPLATE_DRIFT,
    Boundaries,
    SectionError,
    detect,
    end_card_version,
    find_end_card,
    find_opening,
    signatures,
    thumbnails,
    to_contract,
)

VID = "fd8bc9bdad744be4b90b29f5220e784a"
RNG = np.random.default_rng(7)


def noise(n: int) -> np.ndarray:
    """n frames of 'reading': a busy picture with small frame-to-frame motion."""
    base = RNG.uniform(60, 200, (36, 64)).astype(np.float32)
    return np.stack([base + RNG.normal(0, 0.4, base.shape) for _ in range(n)]).astype(np.float32)


def blend(a: np.ndarray, b: np.ndarray, n: int) -> np.ndarray:
    """Eased transition from a to b (fast at first, settling at the end, like the real ones)."""
    w = [1 - (1 - (k + 1) / (n + 1)) ** 3 for k in range(n)]
    return np.stack([a + (b - a) * x for x in w]).astype(np.float32)


def opening() -> np.ndarray:
    """Template opening like Gemini: intro 0-263, welcome 264-339 (swipe from ~338),
    DISCLAIMER 340-474 incl. swipe and blur, reading from 475."""
    s = signatures()
    intro = noise(264)
    welcome = np.repeat(s["welcome"][None], 74, axis=0)
    swipe = blend(s["welcome"], s["disclaimer"], 12)  # frames 338-349
    card = np.repeat(s["disclaimer"][None], 110, axis=0)  # 350-459
    reading = noise(60)
    # blur 460-475 ending like the real one: frame changes ... 8.3, 3.3, 1.4 (frame 475), then still
    dist = float(np.abs(reading[0] - s["disclaimer"]).mean())
    tail = [8.3 / dist, 3.3 / dist, 1.4 / dist]
    steps = [(1 - sum(tail)) / 13] * 13 + tail
    w = np.cumsum(steps)
    blur = np.stack([s["disclaimer"] + (reading[0] - s["disclaimer"]) * x for x in w]).astype(np.float32)
    return np.concatenate([intro, welcome, swipe, card, blur, reading[1:]])


def test_opening_found_to_the_frame() -> None:
    w, d, r = find_opening(opening())
    assert w == 264
    assert 338 <= d <= 342  # where the swipe has moved away from the welcome card
    assert r == 475


def test_end_card_starts_with_the_dissolve() -> None:
    s = signatures()
    reading = noise(200)
    dissolve = blend(reading[-1], s["thank_you"], 15)
    card = np.repeat(s["thank_you"][None], 45, axis=0)
    tail = np.concatenate([reading, dissolve, card])
    assert find_end_card(tail, base=25391) == 25391 + 200


def test_not_a_jinni_recording_is_refused() -> None:
    with pytest.raises(SectionError, match="no welcome card"):
        find_opening(noise(300))
    with pytest.raises(SectionError, match="THANK YOU"):
        find_end_card(noise(100), base=0)


def test_contract_tiles_the_recording() -> None:
    s = to_contract(Boundaries(264, 340, 475, 25591, 25652), video_id=VID, source_sha256="a" * 64, fps=30)
    assert [x.kind for x in s.sections] == list(SectionKind)
    assert s.seconds(SectionKind.READING) == pytest.approx((15.8333, 853.0333), abs=1e-4)


GOLDEN = {
    "fd8bc9bdad744be4b90b29f5220e784a": (264, 340, 475, 25591),  # Gemini
    "806f84b81b9a403ba2d08a430cd56f2c": (264, 340, 475, 26023),  # Cancer
}


needs_golden = pytest.mark.skipif(gold.root() is None, reason="SHREE_GOLDEN_ROOT not set")


@pytest.mark.golden
@needs_golden
@pytest.mark.parametrize(("vid", "want"), GOLDEN.items())
def test_golden_boundaries(vid: str, want: tuple[int, int, int, int]) -> None:
    proxy = gold.golden_proxy(vid)
    if not gold.is_full():  # the 60-s clip has the opening only
        assert find_opening(thumbnails(proxy, first_s=OPENING_S)) == want[:3]
        return
    s = detect(proxy, video_id=vid, source_sha256="a" * 64, fps=30)
    assert tuple(x.start_frame for x in s.sections[1:]) == want


# ---- THANK YOU card versions (Dec 26, 2026: Aquarius, Pisces, Sagittarius, Scorpio failed intake) ----

TAILS = (
    Path(__file__).parent / "fixtures" / "endcards"
)  # last 150 frames, 64x36 grey thumbnails, of each recording
#: frames before the end where the dissolve into the card starts (checked by eye on the full-size frames:
#: Aquarius frame -67 is still her closing namaste, -66 is the first frame of the transition)
REAL = {
    "gemini-approved": ("thank_you", 61),
    "libra": ("thank_you", 76),
    "capricorn": ("thank_you_v2", 65),
    "aquarius": ("thank_you_v2", 66),
    "pisces": ("thank_you_v2", 65),
    "sagittarius": ("thank_you_v2", 66),
    "scorpio": ("thank_you_v2", 67),
}


def tail(name: str) -> np.ndarray:
    return np.load(TAILS / f"{name}.npz")["tail"].astype(np.float32)


@pytest.mark.parametrize("name", sorted(REAL))
def test_real_end_cards_are_found_to_the_frame(name: str) -> None:
    version, frames_before_end = REAL[name]
    t = tail(name)
    got, d, _ = end_card_version(t[-1])
    assert got == version and d <= TEMPLATE_DRIFT
    assert len(t) - find_end_card(t, base=0) == frames_before_end


def test_the_new_card_was_refused_by_the_old_signature_alone() -> None:
    """The root cause: the brighter v2 card is 26-29 from the first card, over the (unchanged) limit."""
    for name in ("aquarius", "pisces", "sagittarius", "scorpio"):
        _, _, dists = end_card_version(tail(name)[-1])
        assert dists["thank_you"] > TEMPLATE_DRIFT >= dists["thank_you_v2"]


def test_the_check_is_as_strict_as_before() -> None:
    assert TEMPLATE_DRIFT == 25.0  # a new card version is registered, the limit is never raised
    assert END_CARDS == ("thank_you", "thank_you_v2")
    s = signatures()
    assert float(np.abs(s["thank_you"] - s["thank_you_v2"]).mean()) > TEMPLATE_DRIFT  # two distinct versions
    for name in REAL:  # ordinary reading frames are nowhere near any card
        _, d, _ = end_card_version(tail(name)[0])
        assert d > 3 * TEMPLATE_DRIFT
    black = np.zeros((36, 64), np.float32)  # a fade to black instead of the card
    white = np.full((36, 64), 255.0, np.float32)
    for last in (black, white):
        with pytest.raises(SectionError, match="thank_you_v2"):
            find_end_card(np.concatenate([tail("aquarius")[:-1], last[None]]), base=0)
    with pytest.raises(SectionError, match="never raise the limit"):
        find_end_card(noise(100), base=0)


def test_a_recording_cut_mid_dissolve_is_refused() -> None:
    t = tail("aquarius")
    start = len(t) - 66
    with pytest.raises(SectionError):  # the recording ends 5 frames into the transition, not on the card
        find_end_card(t[: start + 5], base=0)
