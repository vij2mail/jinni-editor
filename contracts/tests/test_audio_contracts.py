# ruff: noqa: E501
"""Audio segments (the shared opening vs her narration) and owner-approved gain rides (Dec 2026)."""

import pytest
from pydantic import ValidationError
from shree_contracts import AudioSegments
from shree_contracts.decisions import AudioAccept, AudioRide, EditDecisions

SHA = "a" * 64
HEAD = {"videoId": "806f84b81b9a403ba2d08a430cd56f2c", "sourceSha256": SHA}


def test_opening_and_narration_cover_the_reading() -> None:
    s = AudioSegments(**HEAD, reading=(15.833, 777.433),
                      segments=[{"kind": "opening", "start": 15.833, "end": 81.833},
                                {"kind": "narration", "start": 81.833, "end": 777.433}],
                      opening={"reference": "tarot-opening-2027-v1", "correlation": 0.9986})  # fmt: skip
    assert [x.kind for x in s.segments] == ["opening", "narration"]
    one = AudioSegments(
        **HEAD, reading=(15.833, 777.433), segments=[{"kind": "narration", "start": 15.833, "end": 777.433}]
    )
    assert one.opening is None


@pytest.mark.parametrize(
    ("segments", "opening", "match"),
    [
        ([{"kind": "narration", "start": 15.833, "end": 700.0}], None, "end at"),
        ([{"kind": "opening", "start": 15.833, "end": 81.8}, {"kind": "narration", "start": 82.0, "end": 777.433}],
         {"reference": "r", "correlation": 0.99}, "gap"),
        ([{"kind": "opening", "start": 15.833, "end": 81.8}, {"kind": "narration", "start": 81.8, "end": 777.433}],
         None, "reference match"),
        ([{"kind": "narration", "start": 15.833, "end": 777.433}], {"reference": "r", "correlation": 0.99}, "reference match"),
    ],
)  # fmt: skip
def test_segments_are_refused_when_inconsistent(segments: list, opening: dict | None, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        AudioSegments(**HEAD, reading=(15.833, 777.433), segments=segments, opening=opening)


def test_gain_rides_are_owner_approved_short_and_attenuating() -> None:
    r = AudioRide(start=420.30, end=421.25, gain_db=-7.0, approved_by="Vijay", reason="emphasised 'obstacle'")
    assert r.gain_db == -7.0
    with pytest.raises(ValidationError):
        AudioRide(start=420.3, end=421.25, gain_db=-7.0)  # nobody approved it
    with pytest.raises(ValidationError):
        AudioRide(start=420.3, end=421.25, gain_db=2.0, approved_by="Vijay")  # rides only lower
    with pytest.raises(ValidationError):
        AudioRide(start=420.3, end=421.25, gain_db=-13.0, approved_by="Vijay")
    with pytest.raises(ValidationError, match="at most 5 s"):
        AudioRide(start=400.0, end=406.0, gain_db=-3.0, approved_by="Vijay")


def test_decisions_keep_rides_apart_and_default_to_none() -> None:
    base = {"videoId": HEAD["videoId"], "sourceSha256": SHA}
    assert EditDecisions(**base).audio_rides == []
    ok = [{"start": 10.0, "end": 11.0, "gain_db": -6.0, "approved_by": "V"},
          {"start": 11.1, "end": 12.0, "gain_db": -6.0, "approved_by": "V"}]  # fmt: skip
    assert len(EditDecisions(**base, audio_rides=ok).audio_rides) == 2
    bad = [ok[0], {"start": 11.05, "end": 12.0, "gain_db": -6.0, "approved_by": "V"}]
    with pytest.raises(ValidationError, match="overlap"):
        EditDecisions(**base, audio_rides=bad)


def test_accepted_peak_moments_are_owner_approved_and_short() -> None:
    a = AudioAccept(start=155.5, end=155.7, approved_by="Vijay", note="a card tap, fine as is")
    assert a.end - a.start < 2
    with pytest.raises(ValidationError):
        AudioAccept(start=10, end=10.5, approved_by="")
    with pytest.raises(ValidationError, match="at most 2 s"):
        AudioAccept(start=10, end=13, approved_by="Vijay")
