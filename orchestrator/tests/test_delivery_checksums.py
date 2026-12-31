# ruff: noqa: E501
"""Delivery checksums on LARGE files without large files in the repo: streamed SHA-256 in chunks (never a
whole-file read), multi-chunk objects, a corrupted copy detected and refused, safe resume after a failed
copy. Small chunk sizes keep it fast."""

from __future__ import annotations

import hashlib
import io
import random
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from shree_contracts import OutputFile
from shree_jobs.runtime import LocalStorage
from shree_orchestrator import delivery
from shree_orchestrator.delivery import DeliveryConflictError, deliver, output_uris, sha256_of

V, RUN = "0123456789abcdef0123456789abcdef", "auto-large-01"
WORK, OUT = "gs://t-shree-work", "gs://t-shree-output"
PREFIX = f"{WORK}/{V}/{RUN}"
CHUNK = 64 * 1024
SIZE = 3 * 1024 * 1024 + 12345  # 49 chunks and a bit: generated, never committed


class NoWholeReads(LocalStorage):
    """LocalStorage that refuses read_bytes of the render and counts the chunked reads of its file."""

    def __init__(self, root: Path, big: str) -> None:
        super().__init__(root)
        self.big, self.reads = big, [0]

    def read_bytes(self, uri: str) -> bytes:
        assert uri != self.big and not uri.endswith(".mp4"), f"whole-file read of {uri}"
        return super().read_bytes(uri)

    def path(self, uri: str) -> Any:
        p = super().path(uri)
        if uri != self.big:
            return p
        reads = self.reads

        class Spy:
            def open(self, mode: str = "rb") -> Any:
                fh = p.open(mode)
                real = fh.read

                def read(n: int = -1) -> bytes:
                    assert 0 < n <= CHUNK, f"read of {n} bytes"
                    reads[0] += 1
                    return real(n)

                fh.read = read  # type: ignore[method-assign]
                return fh

            def __fspath__(self) -> str:
                return str(p)

            def __str__(self) -> str:
                return str(p)

            def __getattr__(self, name: str) -> Any:
                return getattr(p, name)

        return Spy()


@pytest.fixture
def big(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[NoWholeReads, OutputFile, bytes]:
    monkeypatch.setattr(delivery, "CHUNK", CHUNK)
    data = random.Random(7).randbytes(SIZE)
    uri = f"{PREFIX}/6-render/attempt-1.0/{V}_edited.mp4"
    s = NoWholeReads(tmp_path, uri)
    LocalStorage(tmp_path).write_bytes(uri, data)
    return s, OutputFile(uri=uri, sha256=hashlib.sha256(data).hexdigest(), bytes=SIZE), data


def run(s: LocalStorage, render: OutputFile) -> Any:
    return deliver(s, work_prefix=PREFIX, output_bucket=OUT, video=V, run=RUN, render=render, review_id="r-1",
                   approved_by="owner@example.com", report={"x": 1}, now=lambda: datetime(2026, 12, 30, tzinfo=UTC),
                   log=lambda m: None)  # fmt: skip


def test_streamed_hash_of_a_multi_chunk_file(big: tuple[NoWholeReads, OutputFile, bytes]) -> None:
    s, render, data = big
    assert sha256_of(s, render.uri) == hashlib.sha256(data).hexdigest()
    assert s.reads[0] >= SIZE // CHUNK  # many chunked reads, none of the whole file


def test_gcs_hash_is_streamed_in_chunks() -> None:
    from shree_orchestrator.gcs import GcsStore

    data = random.Random(3).randbytes(5 * 1000 + 17)
    sizes: list[int] = []

    class Reader(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            sizes.append(n or -1)
            return super().read(n)

    class Blob:
        def open(self, mode: str, chunk_size: int) -> Reader:
            assert mode == "rb" and chunk_size == 1000
            return Reader(data)

    class Client:
        def bucket(self, name: str) -> Any:
            return type("B", (), {"blob": lambda self, n: Blob()})()

    assert GcsStore(Client()).sha256("gs://o/x.mp4", chunk=1000) == hashlib.sha256(data).hexdigest()
    assert len(sizes) == 7 and set(sizes) == {1000}


def test_large_delivery_is_streamed_verified_and_idempotent(
    big: tuple[NoWholeReads, OutputFile, bytes],
) -> None:
    s, render, _data = big
    rec = run(s, render)
    dst = output_uris(OUT, V, RUN)[0]
    assert rec.uri == dst and rec.sha256 == render.sha256 and rec.bytes == SIZE
    assert hashlib.sha256(LocalStorage(s.root).read_bytes(dst)).hexdigest() == render.sha256
    assert run(s, render) == rec  # resume: done, nothing copied again


def test_a_corrupted_copy_is_detected_and_refused(big: tuple[NoWholeReads, OutputFile, bytes],
                                                  monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    s, render, data = big
    plain = LocalStorage(s.root)

    def corrupting(storage: Any, src: str, dst: str, content_type: str) -> None:
        if dst.endswith(".mp4"):
            flipped = bytearray(data)
            flipped[SIZE // 2] ^= 0xFF  # one bit-flipped byte in the middle of a chunk
            plain.write_bytes(dst, bytes(flipped))
        else:
            plain.write_bytes(dst, plain.read_bytes(src))

    monkeypatch.setattr(delivery, "_copy", corrupting)
    with pytest.raises(DeliveryConflictError, match="after the copy"):
        run(s, render)
    assert s.stat(f"{PREFIX}/delivery/delivered.json") is None
    monkeypatch.undo()
    monkeypatch.setattr(delivery, "CHUNK", CHUNK)
    dst = output_uris(OUT, V, RUN)[0]
    with pytest.raises(DeliveryConflictError, match="already there"):  # a resume never overwrites it
        run(s, render)
    assert hashlib.sha256(plain.read_bytes(dst)).hexdigest() != render.sha256


def test_a_truncated_partial_copy_is_refused_not_overwritten(
    big: tuple[NoWholeReads, OutputFile, bytes],
) -> None:
    s, render, data = big
    dst = output_uris(OUT, V, RUN)[0]
    LocalStorage(s.root).write_bytes(dst, data[: SIZE // 3])  # left by some interrupted writer
    with pytest.raises(DeliveryConflictError):
        run(s, render)
    assert LocalStorage(s.root).stat(dst).bytes == SIZE // 3  # type: ignore[union-attr]


def test_resume_after_a_failed_copy_is_safe(big: tuple[NoWholeReads, OutputFile, bytes],
                                            monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    s, render, _data = big
    real = delivery._copy
    calls = {"n": 0}

    def failing_once(*args: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError(
                "connection reset during rewrite"
            )  # GCS creates nothing on a failed rewrite
        real(*args)

    monkeypatch.setattr(delivery, "_copy", failing_once)
    with pytest.raises(ConnectionError):
        run(s, render)
    dst = output_uris(OUT, V, RUN)[0]
    assert s.stat(dst) is None and s.stat(f"{PREFIX}/delivery/delivered.json") is None
    rec = run(s, render)  # the resume copies, verifies, records
    assert rec.sha256 == render.sha256
    assert hashlib.sha256(LocalStorage(s.root).read_bytes(dst)).hexdigest() == render.sha256
