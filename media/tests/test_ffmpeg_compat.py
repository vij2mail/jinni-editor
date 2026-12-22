"""ffmpeg versions: CI's Ubuntu 6.1 only knows -filter_complex_script; 7.0+ reads files with
``-/filter_complex`` and newer releases (the Windows 9.0.2 build) dropped the old option."""

import shutil
from pathlib import Path

import pytest
from shree_media import ffmpeg
from shree_media.ffmpeg import filter_complex_file_args, parse_major, run_tool


@pytest.mark.parametrize(
    ("line", "major"),
    [
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023 the FFmpeg developers", 6),
        ("ffmpeg version 9.0.2-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers", 9),
        ("ffmpeg version 7.0.2-static https://johnvansickle.com/ffmpeg/", 7),
        ("ffmpeg version n7.1 Copyright (c) 2000-2024", 7),
        ("ffmpeg version 4.4.2-0ubuntu0.22.04.1", 4),
        ("ffmpeg version N-118000-g1234abcd Copyright (c) 2000-2026", None),  # git master: newest
        ("ffmpeg version 2026-05-06-git-0123456789-full_build-www.gyan.dev", None),
    ],
)
def test_parse_major(line: str, major: int | None) -> None:
    assert parse_major(line) == major


def test_filter_file_option_per_version(tmp_path: Path) -> None:
    g = tmp_path / "graph with space.txt"
    assert filter_complex_file_args(g, major=6) == ["-filter_complex_script", str(g)]
    assert filter_complex_file_args(g, major=7) == ["-/filter_complex", str(g)]
    assert filter_complex_file_args(g, major=9) == ["-/filter_complex", str(g)]


def test_unknown_builds_use_the_new_option(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ffmpeg, "ffmpeg_major", lambda binary="ffmpeg": None)
    assert filter_complex_file_args(tmp_path / "g.txt")[0] == "-/filter_complex"
    monkeypatch.setattr(ffmpeg, "ffmpeg_major", lambda binary="ffmpeg": 6)
    assert filter_complex_file_args(tmp_path / "g.txt")[0] == "-filter_complex_script"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_installed_ffmpeg_runs_a_graph_from_a_file(tmp_path: Path) -> None:
    """Whatever ffmpeg is on PATH (6.1 in CI, 9.0.2 on Windows) accepts the arguments we build."""
    graph = tmp_path / "graph with space.txt"
    graph.write_text(
        "color=c=red:s=64x36:r=30:d=1[v];\r\nanullsrc=r=48000:cl=mono,atrim=0:1[a]", encoding="utf-8"
    )
    out = tmp_path / "out.mp4"
    run_tool(["ffmpeg", "-v", "error", "-nostdin", *filter_complex_file_args(graph),
              "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-c:a", "aac", str(out)])  # fmt: skip
    assert out.stat().st_size > 0
