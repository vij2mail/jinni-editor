"""Model pins and the SHA-256 check (M2-08)."""

import hashlib
from pathlib import Path

import pytest
from shree_media import models
from shree_media.models import ModelIntegrityError, model_dir, mounted_dir, pins, verify


def test_pins_cover_both_models() -> None:
    p = pins()
    assert set(p) == {"whisper-medium", "face-landmarker"}
    assert set(p["whisper-medium"]["files"]) == {
        "model.bin",
        "config.json",
        "tokenizer.json",
        "vocabulary.txt",
    }
    assert "08e178d48790749d25932bbc082711ddcfdfbc4f" in p["whisper-medium"]["path"]  # revision-pinned
    assert all(len(h) == 64 for m in p.values() for h in m["files"].values())


def test_model_dir_follows_the_mount(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rel = pins()["whisper-medium"]["path"]
    monkeypatch.delenv("SHREE_MODELS_DIR", raising=False)
    assert model_dir("whisper-medium") == Path("/mnt/models") / rel
    monkeypatch.setenv("SHREE_MODELS_DIR", str(tmp_path))
    assert model_dir("whisper-medium") == tmp_path / rel


def test_verify(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    good = {"a.bin": b"weights", "b.json": b"{}"}
    fake = {"m": {"path": "m", "files": {k: hashlib.sha256(v).hexdigest() for k, v in good.items()}}}
    monkeypatch.setattr(models, "pins", lambda: fake)
    for k, v in good.items():
        (tmp_path / k).write_bytes(v)
    verify("m", tmp_path)
    (tmp_path / "a.bin").write_bytes(b"other weights")
    (tmp_path / "b.json").unlink()
    with pytest.raises(ModelIntegrityError) as e:
        verify("m", tmp_path)
    assert "a.bin: SHA-256" in str(e.value) and "missing" in str(e.value)


def test_mounted_dir_explains_a_missing_mount(tmp_path: Path) -> None:
    with pytest.raises(ModelIntegrityError, match="mounted at"):
        mounted_dir("whisper-medium", tmp_path)
    (tmp_path / pins()["whisper-medium"]["path"]).mkdir(parents=True)
    assert mounted_dir("whisper-medium", tmp_path) == tmp_path / pins()["whisper-medium"]["path"]
