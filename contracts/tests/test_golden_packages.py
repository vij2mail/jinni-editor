"""Round-trip the approved Gemini and Cancer packages through the contracts."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from shree_contracts import EffectsPlan, Manifest, Plan, read_edl_csv, write_edl_csv

FIX = Path(__file__).parent / "fixtures"
GEMINI = "fd8bc9bdad744be4b90b29f5220e784a"
CANCER = "806f84b81b9a403ba2d08a430cd56f2c"


def load(video: str, name: str) -> Any:
    return json.loads((FIX / video / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("video", [GEMINI, CANCER])
def test_manifest_round_trip(video: str) -> None:
    raw = load(video, "manifest.json")
    m = Manifest.model_validate(raw)
    assert m.videoId == video
    assert m.model_dump(exclude_unset=True) == raw


@pytest.mark.parametrize("video", [GEMINI, CANCER])
def test_plan_round_trip(video: str) -> None:
    raw = load(video, "plan_v3.json")
    p = Plan.model_validate(raw)
    assert p.model_dump(exclude_unset=True) == raw


@pytest.mark.parametrize(
    ("video", "name"),
    [(GEMINI, "effects-plan_v3.json"), (CANCER, "effects-plan_v3.json"), (GEMINI, "effects-plan_pro.json")],
)
def test_effects_plan_round_trip(video: str, name: str) -> None:
    raw = load(video, name)
    e = EffectsPlan.model_validate(raw)
    assert e.model_dump(mode="json", exclude_unset=True) == json.loads(json.dumps(raw))
    # Same cut as the Jinni plan.
    plan = Plan.model_validate(load(video, "plan_v3.json"))
    assert [(k.start, k.end) for k in e.keepRanges] == [(k.start, k.end) for k in plan.keepRanges]
    assert e.timeline.edited_duration == pytest.approx(plan.edited_duration, abs=0.002)


def test_known_golden_facts() -> None:
    g = EffectsPlan.model_validate(load(GEMINI, "effects-plan_v3.json"))
    reading = next(s for s in g.effects_free_sections if s.label.startswith("bilingual"))
    assert round(reading.end * 30) == 475  # reading starts at frame 475
    c = Plan.model_validate(load(CANCER, "plan_v3.json"))
    assert (c.keepRanges[0].end, c.keepRanges[1].start) == (94.7333, 99.6667)  # retake cut


def test_edl_round_trip() -> None:
    text = (FIX / GEMINI / "EDL_pro.csv").read_text(encoding="utf-8-sig")
    edl = read_edl_csv(text)
    assert len(edl.rows) == 50
    assert read_edl_csv(write_edl_csv(edl)) == edl
    # The EDL and the pro camera plan describe the same shots.
    pro = EffectsPlan.model_validate(load(GEMINI, "effects-plan_pro.json")).pro
    assert pro is not None
    assert [r.camera for r in edl.rows] == [s.camera for s in pro.camera.shots]
    assert [(r.zoom_from, r.zoom_to) for r in edl.rows] == [
        (s.zoom_from, s.zoom_to) for s in pro.camera.shots
    ]


# --- the editing rules are enforced ---------------------------------------------


def _pro() -> dict[str, Any]:
    return copy.deepcopy(load(GEMINI, "effects-plan_pro.json"))


def test_broll_must_end_with_its_sentence() -> None:
    raw = _pro()
    b = raw["broll"][0]
    b["source_end"] = b["sentence_end"] + 0.5
    with pytest.raises(ValidationError, match="after its sentence ends"):
        EffectsPlan.model_validate(raw)


def test_no_overlay_in_effect_free_sections() -> None:
    raw = _pro()
    raw["graphics"][0]["source_start"] = raw["graphics"][0]["edit_start"] = 2.0  # inside the intro
    with pytest.raises(ValidationError, match="effect-free section"):
        EffectsPlan.model_validate(raw)


def test_no_beauty_on_the_end_card() -> None:
    raw = _pro()
    raw["beauty"]["ranges"] = [[15.8333, 855.0]]
    with pytest.raises(ValidationError, match="THANK YOU"):
        EffectsPlan.model_validate(raw)


def test_keyword_text_not_over_a_card() -> None:
    raw = _pro()
    card = raw["graphics"][0]
    kw = raw["pro"]["keyword_text"]["items"][0]
    kw["source_start"], kw["source_end"] = card["source_start"] + 1, card["source_start"] + 3
    with pytest.raises(ValidationError, match="overlaps"):
        EffectsPlan.model_validate(raw)


def test_overlay_in_a_removed_part_rejected() -> None:
    raw = _pro()
    gap_start = raw["keepRanges"][0]["end"] + 0.5  # inside the first cut
    raw["broll"][0]["source_start"] = gap_start
    with pytest.raises(ValidationError, match="removed part"):
        EffectsPlan.model_validate(raw)


def test_stale_edit_times_rejected() -> None:
    raw = _pro()
    raw["keepRanges"][3]["edit_start"] += 1
    with pytest.raises(ValidationError, match="edit_start"):
        EffectsPlan.model_validate(raw)
