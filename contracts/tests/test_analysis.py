import pytest
from pydantic import ValidationError
from shree_contracts import Pauses, Sections, Words
from shree_contracts.analysis import SectionKind
from shree_contracts.edl import format_timecode, parse_timecode

HDR = {"videoId": "fd8bc9bdad744be4b90b29f5220e784a", "sourceSha256": "a" * 64}


def test_gemini_sections_frame_exact() -> None:
    s = Sections.model_validate(
        HDR
        | {
            "fps": 30,
            "total_frames": 25652,
            "sections": [
                {"kind": "intro", "start_frame": 0, "end_frame": 264},
                {"kind": "welcome", "start_frame": 264, "end_frame": 340},
                {"kind": "disclaimer", "start_frame": 340, "end_frame": 475},
                {"kind": "reading", "start_frame": 475, "end_frame": 25591},
                {"kind": "end_card", "start_frame": 25591, "end_frame": 25652},
            ],
        }
    )
    assert s.seconds(SectionKind.READING)[0] == pytest.approx(15.8333, abs=1e-4)
    assert s.seconds(SectionKind.END_CARD)[0] == pytest.approx(853.0333, abs=1e-4)


def test_sections_must_tile_the_recording() -> None:
    with pytest.raises(ValidationError, match="must start at frame"):
        Sections.model_validate(
            HDR
            | {
                "fps": 30,
                "total_frames": 100,
                "sections": [
                    {
                        "kind": k,
                        "start_frame": i * 20 + (1 if k == "reading" else 0),
                        "end_frame": i * 20 + 20,
                    }
                    for i, k in enumerate(["intro", "welcome", "disclaimer", "reading", "end_card"])
                ],
            }
        )


def test_words_monotonic() -> None:
    base = HDR | {"asr": "transcribe.so:1", "aligner": "whisper-medium + DP"}
    ok = [{"text": "नमस्ते", "start": 1.0, "end": 1.4, "source": "whisper"}]
    Words.model_validate(
        base | {"words": [*ok, {"text": "दोस्तों", "start": 1.4, "end": 1.9, "source": "anchor"}]}
    )
    with pytest.raises(ValidationError, match="out of order"):
        Words.model_validate(
            base | {"words": [*ok, {"text": "x", "start": 1.2, "end": 1.5, "source": "whisper"}]}
        )


def test_pauses_defaults() -> None:
    p = Pauses.model_validate(HDR | {"pauses": [{"start": 1, "end": 1.3}]})
    assert (p.noise_db, p.min_duration) == (-35.0, 0.18)


@pytest.mark.parametrize(("tc", "t"), [("00:15.833", 15.833), ("13:51.700", 831.7), ("1:02:03.250", 3723.25)])
def test_timecodes(tc: str, t: float) -> None:
    assert parse_timecode(tc) == t
    assert format_timecode(t) == tc
