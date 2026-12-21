import pytest
from pydantic import ValidationError
from shree_contracts import Plan

VID = "fd8bc9bdad744be4b90b29f5220e784a"
SHA = "a" * 64


def make(ranges: list[tuple[float, float]]) -> Plan:
    return Plan.model_validate(
        {
            "videoId": VID,
            "sourceSha256": SHA,
            "keepRanges": [{"start": a, "end": b} for a, b in ranges],
        }
    )


def test_valid_plan_and_duration() -> None:
    p = make([(0, 10), (12.5, 20)])
    assert p.schemaVersion == 1
    assert p.edited_duration == pytest.approx(17.5)


def test_overlap_rejected() -> None:
    with pytest.raises(ValidationError, match="overlap"):
        make([(0, 10), (9, 20)])


def test_reversed_range_rejected() -> None:
    with pytest.raises(ValidationError):
        make([(5, 4)])


def test_unknown_field_rejected() -> None:
    with pytest.raises(ValidationError):
        Plan.model_validate(
            {"videoId": VID, "sourceSha256": SHA, "keepRanges": [{"start": 0, "end": 1}], "extra": 1}
        )
