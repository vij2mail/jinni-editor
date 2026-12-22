"""jobs/fetch_models.py: pinned downloads and the never-overwrite publish (M2-08)."""

import base64
import hashlib
import importlib.util
import subprocess
from pathlib import Path
from typing import Any

import pytest

_spec = importlib.util.spec_from_file_location("fetch_models", Path(__file__).parents[1] / "fetch_models.py")
assert _spec and _spec.loader
fm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fm)


def _pins(tmp_path: Path, payload: bytes = b"weights") -> dict:
    src = tmp_path / "src"
    src.mkdir()
    (src / "model.bin").write_bytes(payload)
    return {
        "m": {
            "source": src.as_uri(),
            "path": "m/rev1",
            "files": {"model.bin": hashlib.sha256(b"weights").hexdigest()},
        }
    }


def test_the_repo_pins_load() -> None:
    assert set(fm.load_pins()) == {"whisper-medium", "face-landmarker"}


def test_fetch_checks_sha256(tmp_path: Path) -> None:
    out = fm.fetch("m", tmp_path / "dest", _pins(tmp_path))
    assert (out / "model.bin").read_bytes() == b"weights" and out == tmp_path / "dest" / "m" / "rev1"
    (tmp_path / "x").mkdir()
    bad = _pins(tmp_path / "x", b"tampered")
    with pytest.raises(SystemExit, match="SHA-256 mismatch"):
        fm.fetch("m", tmp_path / "dest2", bad)
    assert not (tmp_path / "dest2" / "m" / "rev1" / "model.bin").exists()


@pytest.mark.parametrize("remote", ["absent", "same", "different"])
def test_publish_never_overwrites(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str) -> None:
    pins = _pins(tmp_path)
    monkeypatch.setattr(fm, "load_pins", lambda: pins)
    monkeypatch.setattr(fm, "_gcloud", lambda: "gcloud")
    md5 = base64.b64encode(hashlib.md5(b"weights").digest()).decode()
    calls: list[list[str]] = []

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[2:4] == ["objects", "describe"]:
            if remote == "absent":
                return subprocess.CompletedProcess(cmd, 1, "", "not found")
            return subprocess.CompletedProcess(cmd, 0, md5 if remote == "same" else "AAAA", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(fm.subprocess, "run", run)
    if remote == "different":
        with pytest.raises(SystemExit, match="not overwriting"):
            fm.publish("m", "b")
    else:
        fm.publish("m", "b")
    cps = [c for c in calls if c[2] == "cp"]
    if remote == "absent":
        assert (
            len(cps) == 1
            and "--if-generation-match=0" in cps[0]
            and cps[0][-1] == "gs://b/models/m/rev1/model.bin"
        )
    else:
        assert cps == []
