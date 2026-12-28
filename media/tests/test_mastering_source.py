"""Source-faithful audio (M2-13): the clock, the segment curve, mastering and the audio QC on a synthetic
recording with a louder 'opening', a retake-like cut, and a held peak the QC must hold for a decision."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from shree_media.mastering import segments, source
from shree_media.mastering.curve import segment_points
from shree_media.mastering.measure import MasteringError, loudness
from shree_media.mastering.segments import OpeningMatch

FPS = 30.0
R0, OP_END, R1, DUR = 2.0, 8.0, 26.0, 28.0


def test_cuts_map_source_and_edit_seconds() -> None:
    c = source.Cuts([(0, 300), (330, 840)], FPS)  # 10.0-11.0 s cut out
    assert c.total_samples == (27 * 48000)
    assert c.edit_time(5.0) == 5.0 and c.edit_time(12.0) == 11.0
    assert c.edit_time(10.5) == 10.0 and c.edit_time(10.5, after=False) == 10.0
    assert c.edit_span(9.0, 12.0) == (9.0, 11.0)
    assert float(c.source_time(10.5)) == pytest.approx(11.5)
    assert c.kept_whole(2, 9) and not c.kept_whole(9, 12)


def test_segment_points_cover_the_reading() -> None:
    pts = segment_points(R0, R1, 0.25, [(R0, OP_END, -6.0), (OP_END, R1, 3.0)])
    assert pts[0] == (R0, 1.0) and pts[-1] == (R1, 1.0)
    assert [t for t, _ in pts] == sorted(t for t, _ in pts)
    with pytest.raises(MasteringError, match="do not cover"):
        segment_points(R0, R1, 0.25, [(R0 + 1, R1, 0.0)])


def test_segments_for_uses_the_match_not_timestamps() -> None:
    assert segments.segments_for((R0, R1), None) == [("narration", R0, R1)]
    m = OpeningMatch("ref", R0 + 0.3, OP_END, 0.99)  # within SNAP_S of the reading's start
    assert segments.segments_for((R0, R1), m) == [("opening", R0, OP_END), ("narration", OP_END, R1)]
    late = OpeningMatch("ref", 6.0, 12.0, 0.99)
    assert segments.segments_for((R0, R1), late) == [
        ("narration", R0, 6.0), ("opening", 6.0, 12.0), ("narration", 12.0, R1)
    ]  # fmt: skip


def _recording(path: Path, burst: bool) -> None:
    """Protected tone, a loud 'opening' (2-8 s), quieter 'narration' with room noise; optionally a held
    120 ms burst at 18 s that the limiter must reshape (not a transient: the original is under full scale)."""
    speech = "0.06*sin(2*PI*230*t)*(0.55+0.45*sin(2*PI*1.3*t))"
    opening = "0.6*sin(2*PI*330*t)*(0.6+0.4*sin(2*PI*0.9*t))"
    expr = (f"if(lt(t,{R0}),0.05*sin(2*PI*440*t),if(lt(t,{OP_END}),{opening},"
            f"if(lt(t,{R1}),{speech}{'+if(between(t,18,18.12),0.5*sin(2*PI*900*t),0)' if burst else ''},"
            f"0.05*sin(2*PI*440*t))))+0.002*(random(0)-0.5)")  # fmt: skip
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=48000:d={DUR}",
                    "-ac", "2", "-c:a", "pcm_s16le", str(path)], check=True)  # fmt: skip


def _spec() -> source.Spec:
    return source.Spec(
        (R0, R1), [source.Segment("opening", R0, OP_END), source.Segment("narration", OP_END, R1)]
    )


@pytest.mark.parametrize("cut", [False, True])
def test_master_meets_every_audio_requirement(tmp_path: Path, cut: bool) -> None:
    rec = tmp_path / "rec.wav"
    _recording(rec, burst=False)
    fr = [(0, 450), (480, 840)] if cut else [(0, 840)]  # cut: 15.0-16.0 s, like a retake
    cuts, spec = source.Cuts(fr, FPS), _spec()
    m = source.master(rec, spec, cuts, 0.0, tmp_path / "w")
    rep = source.check(Path(m.track), Path(m.reference), spec, cuts, m.limiter_dbfs)
    assert rep.passed, rep.problems
    assert m.gains_db["opening@2"] < 0 < m.gains_db["narration@8"]  # each segment its own gain
    assert all(abs(s["delivered"]["I"] + 16) <= 0.5 for s in rep.segments)
    assert rep.whole["TP"] <= -1.5
    assert {w["lag_samples"] for w in rep.windows} == {0}
    assert all(p["correlation"] >= 0.98 for p in rep.protected)
    assert rep.duration_s[1] == pytest.approx(cuts.total_samples / 48000, abs=0.05)
    with pytest.raises(FileExistsError):  # create-only
        source.master(rec, _spec(), cuts, 0.0, tmp_path / "w")


def test_a_held_peak_is_suggested_never_applied_and_can_be_accepted(tmp_path: Path) -> None:
    rec = tmp_path / "rec.wav"
    _recording(rec, burst=True)
    cuts, spec = source.Cuts([(0, 840)], FPS), _spec()
    m = source.master(rec, spec, cuts, 0.0, tmp_path / "w")
    rep = source.check(Path(m.track), Path(m.reference), spec, cuts, m.limiter_dbfs)
    assert not rep.passed and any("held for a decision" in p for p in rep.problems)
    (s,) = rep.suggested_rides
    assert s["start"] <= 18.0 and s["end"] >= 18.1 and s["gain_db"] < 0
    assert loudness(Path(m.track))["TP"] <= -1.5  # suggested, not applied: the track is as mastered
    spec.accepts = [(s["start"], s["end"])]  # the owner listened and accepted it (decisions.audio_accepts)
    again = source.check(Path(m.track), Path(m.reference), spec, cuts, m.limiter_dbfs)
    assert again.passed, again.problems
    assert again.accepted == [{"start": s["start"], "end": s["end"]}]


def test_spec_from_plan_needs_the_source_block() -> None:
    with pytest.raises(MasteringError, match=r"pro\.audio\.source"):
        source.Spec.from_plan({"pro": {"audio": {"enabled": True}}})
    spec = source.Spec.from_plan({"pro": {"audio": {"source": {
        "segments": [{"kind": "narration", "start": 2, "end": 26}],
        "rides": [{"start": 10, "end": 10.5, "gain_db": -3, "approved_by": "Vijay"}],
        "accepts": [{"start": 12, "end": 12.2, "approved_by": "Vijay"}]}}}})  # fmt: skip
    assert spec.rides == [(10.0, 10.5, -3.0)] and spec.accepts == [(12.0, 12.2)]
    assert spec.reading == (2.0, 26.0)
