"""The golden package tools (no media needed): build from a fake Workshop, check, variants."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from shree_evals import golden as gold

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def test_variants() -> None:
    assert gold.variants_of("abc/proxy.mp4") == ["full"]
    assert gold.variants_of("abc/proxy_60s.mp4") == ["60s", "full"]
    assert gold.variants_of("beauty/models/face_landmarker.task") == ["60s", "full"]


@needs_ffmpeg
def test_build_and_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proxies, beauty, analysis = tmp_path / "Proxies", tmp_path / "beauty", tmp_path / "analysis"
    videos = []
    for k, v in enumerate(gold.VIDEOS):
        d = proxies / v.video_id
        (d / "assets_v3").mkdir(parents=True)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=d=2:s=64x36:r=30:n={k}",
                        "-c:v", "libx264", str(d / "proxy.mp4")], check=True)  # fmt: skip
        (d / "subtitles_v3.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nx\n", encoding="utf-8")
        (d / "assets_v3" / "card.webm").write_bytes(b"card")
        for name in gold.ANALYSIS_FILES:
            (analysis / v.video_id).mkdir(parents=True, exist_ok=True)
            (analysis / v.video_id / name).write_bytes(name.encode())
        videos.append(gold.GoldenVideo(v.video_id, v.name, gold.sha256(d / "proxy.mp4")))
    for name in gold.BEAUTY_FILES:
        (beauty / name).parent.mkdir(parents=True, exist_ok=True)
        (beauty / name).write_text(name, encoding="utf-8")
    monkeypatch.setattr(gold, "VIDEOS", tuple(videos))

    out = gold.build(proxies, beauty, analysis, tmp_path / "pkg")
    manifest = json.loads((out / "golden.json").read_text(encoding="utf-8"))
    vid = videos[0].video_id
    assert manifest["files"][f"{vid}/proxy.mp4"]["variants"] == ["full"]
    assert f"{vid}/proxy_60s.mp4" in manifest["files"] and f"{vid}/assets_v3/card.webm" in manifest["files"]
    assert gold.check(out, "full") == [] and gold.check(out, "60s") == []
    (out / vid / "proxy.mp4").unlink()  # the 60-s variant does not need it
    assert gold.check(out, "60s") == [] and gold.check(out, "full") == [f"missing {vid}/proxy.mp4"]
    (out / vid / "asr.json").write_text("changed", encoding="utf-8")
    assert f"SHA-256 mismatch {vid}/asr.json" in gold.check(out, "60s")
    with pytest.raises(FileExistsError):
        gold.build(proxies, beauty, analysis, out)  # never overwrites
    bad = (gold.GoldenVideo(vid, "x", "0" * 64),)
    monkeypatch.setattr(gold, "VIDEOS", bad)
    with pytest.raises(ValueError, match="not the golden proxy"):
        gold.build(proxies, beauty, analysis, tmp_path / "pkg2")


def test_golden_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHREE_GOLDEN_ROOT", str(tmp_path))
    monkeypatch.setenv("SHREE_GOLDEN_VARIANT", "60s")
    (tmp_path / "v").mkdir()
    (tmp_path / "v" / "proxy_60s.mp4").write_bytes(b"")
    assert gold.golden_proxy("v") == tmp_path / "v" / "proxy_60s.mp4"
    monkeypatch.setenv("SHREE_GOLDEN_VARIANT", "full")
    with pytest.raises(FileNotFoundError, match=r"missing v/proxy\.mp4"):
        gold.golden_proxy("v")
