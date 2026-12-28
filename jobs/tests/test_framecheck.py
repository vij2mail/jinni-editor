# ruff: noqa: E501
"""framecheck: duplicated/dropped frames at cuts and chunk joins; H.264 High profile; bitrate floor."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from shree_jobs.framecheck import continuity, encode_checks, encode_info, joins, read_frames

FPS, W, H, SECONDS = 30, 320, 180, 8
KEEPS = [(0.0, 2.0), (3.0, 6.5)]  # edit 0-60 = source 0-60, edit 60-195 = source 90-225
CHUNK = 60  # source render chunks of 2 s here (60 s in production)


def encode(frames: list[np.ndarray], path: Path, crf: int = 18) -> Path:
    from shree_media.render.profile import BT709_TAGS

    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
           "-pix_fmt", "yuv420p", *BT709_TAGS, str(path)]  # fmt: skip
    subprocess.run(cmd, input=b"".join(f.tobytes() for f in frames), check=True)
    return path


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[np.ndarray]]:
    tmp = tmp_path_factory.mktemp("fc")
    src = tmp / "original.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", f"testsrc2=s={W}x{H}:r={FPS}:d={SECONDS}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", str(src)], check=True)  # fmt: skip
    return src, read_frames(src, 0, FPS * SECONDS, W, H)


def source_order() -> list[int]:
    return [*range(0, 60), *range(90, 195)]


def check(media: tuple[Path, list[np.ndarray]], order: list[int], tmp: Path, **kw: object):  # type: ignore[no-untyped-def]
    src, frames = media
    final = encode([frames[i] for i in order], tmp / "final.mp4")
    return continuity(
        final,
        src,
        KEEPS,
        FPS,
        edit_frames=len(order),
        source_frames=FPS * SECONDS,
        size=(W, H),
        source_size=(W, H),
        chunk_frames=CHUNK,
        **kw,
    )  # type: ignore[arg-type]


def test_joins_are_the_cuts_and_the_chunk_boundaries() -> None:
    assert joins(KEEPS, FPS, 195, CHUNK) == [(60, "cut"), (90, "chunk join"), (150, "chunk join")]


def test_mapping_is_frame_exact_at_four_decimal_keep_times() -> None:
    from shree_jobs.framecheck import edit_to_source

    # the approved Gemini plan: 0-139.2667, 140.8333-152.6667 (139.2667 x 30 = 4178.001)
    keeps = [(0.0, 139.2667), (140.8333, 152.6667)]
    to_source = edit_to_source(keeps, 30)
    assert [to_source(e) for e in (4176, 4177, 4178, 4179)] == [4176, 4177, 4225, 4226]
    assert joins(keeps, 30, 4533, 1800) == [(1800, "chunk join"), (3600, "chunk join"), (4178, "cut")]


def test_a_correct_render_passes(media, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    c, rows = check(media, source_order(), tmp_path)
    assert c.status == "PASS" and rows == [] and "3 join(s) checked" in c.detail


def test_a_dropped_frame_at_a_chunk_join_fails(media, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    order = source_order()
    order.remove(120)  # source frame 120 lost at the 2nd chunk join
    order.append(195)  # same length: everything after it is one frame early
    c, rows = check(media, order, tmp_path)
    assert c.status == "FAIL" and rows[0]["kind"] == "chunk join"
    assert rows[0]["frames"][0]["matches_source"] == rows[0]["frames"][0]["source_frame"] + 1


def test_a_duplicated_frame_at_a_cut_fails(media, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    order = source_order()
    i = order.index(90)
    order = [*order[:i], 89, *order[i:-1]]  # one repeated frame before the second keep range
    c, rows = check(media, order, tmp_path)
    assert c.status == "FAIL" and rows[0]["edit_frame"] == 60


def test_a_still_scene_never_trips_it(tmp_path: Path) -> None:
    still = [np.full((H, W, 3), 120, np.uint8) for _ in range(FPS * SECONDS)]
    for _k, f in enumerate(still):
        f[40:60, 40:60] = 200  # the same picture every frame (shuffling pause, nobody moving)
    src = encode(still, tmp_path / "still.mp4")
    c, _ = check((src, read_frames(src, 0, FPS * SECONDS, W, H)), [*source_order()[:-1], 194], tmp_path)
    assert c.status == "PASS"


def test_windows_under_broll_are_skipped(media, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    order = source_order()
    order[order.index(120)] = 121  # a local fault at the chunk join at source 4.0 s
    assert check(media, order, tmp_path)[0].status == "FAIL"
    c, _rows = check(media, order, tmp_path, skip=[(3.8, 4.2)])  # B-roll over source 4.0 s (frame 120)
    assert c.status == "PASS" and "1 under B-roll/graphics/zoom skipped" in c.detail


def test_encode_profile_and_bitrate(media, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    _src, frames = media
    info = encode_info(encode(frames[:60], tmp_path / "e.mp4", crf=16))
    assert info["codec"] == "h264" and info["profile"] == "High"
    checks = {c.name: c for c in encode_checks(info, W, H, FPS)}
    assert checks["H.264 High profile"].status == "PASS"
    assert checks["bitrate above the floor"].status == "PASS"
    starved = encode_checks({"codec": "h264", "profile": "Main", "video_bit_rate": 1_500_000}, 1920, 1080, 30)
    assert [c.status for c in starved] == ["FAIL", "FAIL"]
    assert (
        encode_checks({"codec": "h264", "profile": "High", "video_bit_rate": 3_000_000}, 1920, 1080, 30)[
            1
        ].status
        == "WARN"
    )
    assert (
        encode_checks({"codec": "h264", "profile": "High", "video_bit_rate": 12_000_000}, 1920, 1080, 30)[
            1
        ].status
        == "PASS"
    )


def test_encode_baseline_measures_what_compression_alone_costs(media) -> None:  # type: ignore[no-untyped-def]
    from shree_jobs import qcmetrics as qm
    from shree_jobs.finalqc import _encode_baseline

    src, frames = media
    base = _encode_baseline(src, 100, W, H, FPS)
    assert base is not None and base.shape == (H, W, 3)
    p = qm.psnr(base, frames[100].astype(np.float32))
    assert 30 < p < 99  # lossy, but close: testsrc2 at CRF 8 then CRF 16


def test_review_crops_stay_inside_the_frame_and_map_source_to_edit() -> None:
    from shree_jobs.finalqc import _box, _source_to_edit

    assert _box(10, 10, 640, 360, 1920, 1080) == (0, 0, 640, 360)  # clipped at the corner, never scaled
    assert _box(1915, 1075, 640, 360, 1920, 1080) == (1280, 720, 640, 360)
    keeps = [(0.0, 139.2667), (140.8333, 152.6667)]
    assert _source_to_edit(keeps, 30, 4225) == 4178 and _source_to_edit(keeps, 30, 4200) is None  # cut away
