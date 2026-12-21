import hashlib
from fractions import Fraction
from pathlib import Path

import pytest
from shree_media import parse_probe, sha256_file

IPHONE = {
    "streams": [
        {"index": 0, "codec_type": "audio", "sample_rate": "48000", "channels": 1, "start_time": "0.000000",
         "duration": "855.028345"},
        {"index": 1, "codec_type": "video", "width": 1920, "height": 1080, "r_frame_rate": "30/1",
         "start_time": "0.000000", "duration": "855.066667", "nb_frames": "25652", "pix_fmt": "yuv420p",
         "color_transfer": "bt709", "color_primaries": "bt709", "color_space": "bt709", "color_range": "tv",
         "side_data_list": [{"rotation": 0}]},
    ],
    "format": {"duration": "855.066667"},
}  # fmt: skip


def test_parse_gemini_like_probe() -> None:
    m = parse_probe(IPHONE)
    assert (m.width, m.height, m.fps) == (1920, 1080, Fraction(30))
    assert (m.video_index, m.audio_index) == (1, 0)  # iPhone .mov: audio first, like the Gemini manifest
    assert m.total_frames == 25652
    assert m.audio_offset == 0.0
    assert m.rotation == 0


def test_frame_count_from_duration_when_unknown() -> None:
    data = {**IPHONE, "streams": [dict(IPHONE["streams"][1], nb_frames="N/A")]}
    m = parse_probe(data)
    assert not m.has_audio
    assert m.total_frames == 25652


def test_no_video_rejected() -> None:
    with pytest.raises(ValueError, match="no video"):
        parse_probe({"streams": [IPHONE["streams"][0]], "format": {"duration": "1"}})


def test_sha256_file(tmp_path: Path) -> None:
    p = tmp_path / "x.bin"
    data = b"shree" * 3_000_000  # > one 8 MB chunk
    p.write_bytes(data)
    assert sha256_file(p) == hashlib.sha256(data).hexdigest()
