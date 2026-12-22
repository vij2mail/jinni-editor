import json
import shutil
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest
from shree_contracts import Pauses
from shree_media import ANALYSIS_RATE, Variant, detect_pauses, extract_speech, load_wav, parse_silencedetect
from shree_media.ffmpeg import run_tool
from shree_media.pauses import merge_touching

FIX = Path(__file__).parent / "fixtures"
CONTRACT_FIX = Path(__file__).parents[2] / "contracts" / "tests" / "fixtures"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")

LOG = """
[silencedetect @ 0x1] silence_start: -0.01
[silencedetect @ 0x1] silence_end: 0.52 | silence_duration: 0.53
size=N/A time=00:00:03.00 bitrate=N/A
[silencedetect @ 0x1] silence_start: 1.25
[silencedetect @ 0x1] silence_end: 1.6 | silence_duration: 0.35
[silencedetect @ 0x1] silence_start: 2.7
"""


def test_parse_log() -> None:
    assert parse_silencedetect(LOG, duration=3.0) == [(0.0, 0.52), (1.25, 1.6), (2.7, 3.0)]
    assert parse_silencedetect(LOG) == [(0.0, 0.52), (1.25, 1.6)]  # open silence dropped without a duration


def test_touching_pauses_merged() -> None:
    assert merge_touching([(1.0, 1.5), (1.5, 2.0), (3.0, 3.2)]) == [(1.0, 2.0), (3.0, 3.2)]


def test_gemini_cut_gaps_fall_inside_detected_pauses() -> None:
    """Detected on the plain audio of the Gemini recording (-35 dB, >= 0.18 s): every gap the
    approved v3 plan removed lies inside one detected pause, with >= 0.25 s of pause either side."""
    pauses = Pauses.model_validate_json((FIX / "gemini_pauses.json").read_text(encoding="utf-8"))
    plan = json.loads(
        (CONTRACT_FIX / "fd8bc9bdad744be4b90b29f5220e784a" / "plan_v3.json").read_text(encoding="utf-8")
    )
    keep = plan["keepRanges"]
    for a, b in pairwise(keep):
        g0, g1 = a["end"], b["start"]
        hit = [p for p in pauses.pauses if p.start <= g0 - 0.25 and p.end >= g1 + 0.25]
        assert hit, f"cut gap {g0}-{g1} is not inside a detected pause"


def _tone_with_gaps(path: Path, gaps: list[tuple[float, float]], total: float, delay: float = 0.0) -> None:
    """48 kHz speech-level tone with exact silent gaps."""
    t = np.arange(int(total * 48_000)) / 48_000
    x = 0.3 * np.sin(2 * np.pi * 220 * t)
    for a, b in gaps:
        x[int(a * 48_000) : int(b * 48_000)] = 0
    raw = path.with_suffix(".f32")
    raw.write_bytes(x.astype(np.float32).tobytes())
    af = ["-af", f"adelay={int(delay * 1000)}:all=1"] if delay else []
    run_tool(["ffmpeg", "-v", "error", "-nostdin", "-f", "f32le", "-ar", "48000", "-ac", "1", "-i", str(raw),
              *af, "-c:a", "pcm_s16le", str(path)])  # fmt: skip


@needs_ffmpeg
def test_detects_pauses_of_018s_and_longer(tmp_path: Path) -> None:
    src = tmp_path / "tone.wav"
    _tone_with_gaps(src, [(1.0, 1.1), (2.0, 2.2), (3.0, 3.5)], total=4.0)  # 0.10 s gap is too short
    wav = extract_speech(src, tmp_path / "a16.wav")
    x, sr = load_wav(wav)
    assert sr == ANALYSIS_RATE and len(x) == 4 * ANALYSIS_RATE
    found = detect_pauses(wav, duration=4.0)
    assert len(found) == 2
    for (a, b), (wa, wb) in zip(found, [(2.0, 2.2), (3.0, 3.5)], strict=True):
        assert abs(a - wa) < 0.01 and abs(b - wb) < 0.01


@needs_ffmpeg
def test_offset_puts_pauses_on_the_video_clock(tmp_path: Path) -> None:
    # the audio content runs 0.5 s late; an offset of -0.5 s moves the pause back to 2.0 s
    src = tmp_path / "late.wav"
    _tone_with_gaps(src, [(2.0, 2.4)], total=4.0, delay=0.5)
    wav = extract_speech(src, tmp_path / "a16.wav", audio_offset=-0.5)
    (a, b), *_ = [p for p in detect_pauses(wav) if p[0] > 1]
    assert abs(a - 2.0) < 0.01 and abs(b - 2.4) < 0.01


@needs_ffmpeg
def test_normalised_variant_and_no_overwrite(tmp_path: Path) -> None:
    src = tmp_path / "tone.wav"
    _tone_with_gaps(src, [], total=1.0)
    out = extract_speech(src, tmp_path / "n.wav", variant=Variant.NORMALISED)
    assert load_wav(out)[1] == ANALYSIS_RATE
    with pytest.raises(FileExistsError):
        extract_speech(src, out)
