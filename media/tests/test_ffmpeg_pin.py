"""The pinned ffmpeg (M2-14): the pin is complete, image and CI build from it, the check catches drift."""

from pathlib import Path

import pytest
from shree_media import ffmpeg_pin

ROOT = Path(__file__).parents[2]


def test_pin_is_complete_and_from_a_versioned_source() -> None:
    p = ffmpeg_pin.pin()
    assert p["version"] in p["source"] and len(p["sha256"]) == 64
    assert {"--enable-libx264", "--enable-libvpx", "--enable-libsoxr", "--enable-zlib"} <= set(p["configure"])
    assert set(p["required"]) == {"encoders", "decoders", "filters", "libraries"}


def test_image_and_ci_build_the_pin_with_one_script() -> None:
    dockerfile = (ROOT / "jobs/Dockerfile").read_text()
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "scripts/ffmpeg/build.sh" in dockerfile and "media/shree_media/data/ffmpeg.json" in dockerfile
    assert "apt-get install -y --no-install-recommends ffmpeg" not in dockerfile  # never Debian's again
    assert "scripts/ffmpeg/build.sh" in ci


def _fake(version: str, libs: str, encoders: str, decoders: str, filters: str):
    out = {"-version": f"ffmpeg version {version} Copyright (c) 2000-2023\n", "-buildconf": libs,
           "-encoders": encoders, "-decoders": decoders, "-filters": filters}  # fmt: skip
    return lambda *args: out[args[0]]


def _listing(names: list[str]) -> str:
    return "\n".join(f" V..... {n}  something" for n in names)


def test_check_passes_on_the_pinned_build_and_names_every_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    p = ffmpeg_pin.pin()
    req = p["required"]
    good = _fake(p["version"], " ".join(f"--enable-{x}" for x in req["libraries"]),
                 _listing(req["encoders"]), _listing(req["decoders"]), _listing(req["filters"]))  # fmt: skip
    monkeypatch.setattr(ffmpeg_pin, "_run", good)
    assert ffmpeg_pin.problems() == []
    bad = _fake("5.1.6-0+deb12u1", "--enable-libx264", _listing(["aac"]), _listing(req["decoders"]),
                _listing([f for f in req["filters"] if f != "alimiter"]))  # fmt: skip
    monkeypatch.setattr(ffmpeg_pin, "_run", bad)
    found = ffmpeg_pin.problems()
    assert any("pinned 6.1.2" in x for x in found) and "not built with --enable-libsoxr" in found
    assert "missing encoder libx264" in found and "missing filter alimiter" in found


def test_no_measurement_depends_on_framelog_quiet() -> None:
    """Root cause of the Dec 2026 -35.4 LUFS renders: ffmpeg 5.1 rejects ``framelog=quiet``, exits 1 and still
    prints a Summary of zeros. Only the probe's replay of the historical command may use it."""
    offenders = []
    for base in ("media/shree_media", "jobs/shree_jobs", "scripts/dev"):
        for f in (ROOT / base).rglob("*.py"):
            for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if 'framelog=quiet"' in line and f.name != "gain_probe.py":
                    offenders.append(f"{f.relative_to(ROOT)}:{i}")
    assert offenders == []


def test_a_failed_loudness_measurement_raises_instead_of_reading_zeros(tmp_path: Path) -> None:
    import shutil

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    from shree_media.render import audio
    from shree_media.render.gain_probe import _plan

    with pytest.raises(RuntimeError, match="ffmpeg exit"):
        audio.measure_voice_gain(str(tmp_path / "missing.m4a"), _plan(15.833, 60.0))
