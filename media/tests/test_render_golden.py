"""Golden render: the approved plans rendered from the golden proxies, in reference mode.

Gemini renders its pro plan (grade + virtual cameras + keyword text + voice chain), Cancer its v3
plan (no pro section). Shimmer is skipped (the proxy itself is the reference intermediate); the
engine has its own golden check in test_beauty.py. The verify report must pass: frame count,
A/V length, audio sync <= 1 frame at several cut points, picture on the planned frame.

``60s`` variant: the first 58 s of the 60-s clip (opening + start of the reading). ``full``: the
whole video. Measured when written on the 60-s Gemini clip: A/V lag 0 ms at every check point.
"""

import json
from pathlib import Path

import pytest
from shree_evals import golden as gold
from shree_media.hashing import sha256_file
from shree_media.render import Options, render

pytestmark = [pytest.mark.golden, pytest.mark.skipif(gold.root() is None, reason="SHREE_GOLDEN_ROOT not set")]
ROOT = Path(__file__).parents[2]
PLANS = {gold.GEMINI: "effects-plan_pro.json", gold.CANCER: "effects-plan_v3.json"}


@pytest.mark.parametrize("vid", PLANS)
def test_golden_render_passes_verify(vid: str, tmp_path: Path) -> None:
    plan = json.loads((ROOT / f"contracts/tests/fixtures/{vid}" / PLANS[vid]).read_text(encoding="utf-8"))
    proxy = gold.golden_proxy(vid)
    if gold.is_full():
        assert sha256_file(proxy) == plan["proxySha256"]
    else:  # the 60-s clip is a cut of the proxy: same frames, its own hash
        plan["proxySha256"] = sha256_file(proxy)
    plan_path = tmp_path / "effects-plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    out = tmp_path / "out" / f"{vid}_reference.mp4"
    opts = Options(
        beauty_cfg={}, face_model=Path("none"), reference_from_proxy=True, reference_intermediate=proxy,
        test_until=None if gold.is_full() else 58.0,
    )  # fmt: skip
    rep = render(plan_path, proxy, out, asset_root=gold.golden_file(vid, "assets_v3").parent, opts=opts)
    assert rep["passed"], rep
    assert rep["audio_sync_checks"] and all(abs(c["lag_ms"]) <= 1000 / 30 for c in rep["audio_sync_checks"])
    assert rep["nb_frames"] == rep["expected_frames"]
    assert out.exists()
