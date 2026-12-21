from fractions import Fraction

import pytest
from shree_media.timebase import FrameRange, as_fraction, edited_frames, frame_ranges, frame_to_sample

F30 = Fraction(30)


def test_as_fraction() -> None:
    assert as_fraction("30000/1001") == Fraction(30000, 1001)
    assert as_fraction(30) == F30
    assert as_fraction(29.97) == Fraction(30000, 1001)
    assert as_fraction(23.976) == Fraction(24000, 1001)
    assert as_fraction(25) == Fraction(25)
    assert as_fraction(12.5) == Fraction(25, 2)


def test_samples_per_frame_at_30fps() -> None:
    assert frame_to_sample(1, F30) == 1600
    assert frame_to_sample(475, F30) == 760_000


def test_ntsc_samples_do_not_drift() -> None:
    fps = Fraction(30000, 1001)
    # one hour of 29.97 fps: exact maths, no accumulated rounding
    assert frame_to_sample(107_892, fps) == round(Fraction(107_892 * 48_000 * 1001, 30000))


def test_gemini_keep_ranges_snap_to_frames() -> None:
    # first ranges of the approved Gemini plan_v3 (already on the 30 fps grid)
    fr = frame_ranges([(0.0, 139.2667), (140.8333, 152.6667), (853.0333, 855.0667)], F30, total_frames=25652)
    assert fr == [FrameRange(0, 4178), FrameRange(4225, 4580), FrameRange(25591, 25652)]
    assert edited_frames(fr) == 4178 + 355 + 61


def test_end_clipped_to_recording() -> None:
    assert frame_ranges([(0, 10)], F30, total_frames=100) == [FrameRange(0, 100)]


def test_overlap_and_bad_range_rejected() -> None:
    with pytest.raises(ValueError, match="overlap"):
        frame_ranges([(0, 2), (1, 3)], F30)
    with pytest.raises(ValueError):
        FrameRange(5, 5)
