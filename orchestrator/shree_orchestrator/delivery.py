# ruff: noqa: E501
"""Delivery (M5-05): the approved render into ``<project>-shree-output/<video>/completed/``.

    <output>/<video>/completed/<video>_<run>_edited.mp4           the approved render, byte for byte
    <output>/<video>/completed/<video>_<run>_delivery_report.json  what was delivered, who approved it,
                                                                   final QC, render report, cost

Rules:

- **Only an approved render** (``approval.py`` calls this after its checks) and only the exact bytes
  approved: the source's SHA-256 is checked against the approved hash before the copy.
- **Create-only.** Every write uses ``if-generation-match: 0`` (GcsStore.copy / write_bytes); nothing in
  the output bucket is ever replaced or deleted.
- **Verified.** After the copy the delivered object's SHA-256 is computed again and must equal the
  approved hash.
- **Idempotent.** On a resume, an object already there with the same bytes counts as delivered; an
  object there with OTHER bytes is refused (DeliveryConflictError, permanent): a person looks, nothing is
  overwritten. The delivery report is written to the work bucket first (create-only) and copied like the
  render, so a resume copies the same bytes.
- **Nothing is published.** No public ACL, no YouTube, no notification: the output bucket keeps its own
  access rules (uniform access, public access prevention enforced). People download through review-ui's
  short-lived signed URL. There is no delete path.
- The run's work folder records the result once (``delivery/delivered.json``, ``DeliveryRecord``).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from shree_contracts import DeliveryRecord, OutputFile

from shree_orchestrator.layout import Storage, join, read_json

#: bytes per read when hashing: a render is GBs and is never read into memory whole
CHUNK = 8 * 1024 * 1024
DELIVERED = "delivery/delivered.json"
REPORT = "delivery/delivery_report.json"


class DeliveryConflictError(RuntimeError):
    """Deterministic: the output already holds other bytes, or the source is not what was approved."""

    permanent = True


def completed_prefix(output_bucket: str, video: str) -> str:
    return f"{output_bucket.rstrip('/')}/{video}/completed"


def output_uris(output_bucket: str, video: str, run: str) -> tuple[str, str]:
    """(render, delivery report) in the output bucket for one run. review-ui signs the first."""
    base = f"{completed_prefix(output_bucket, video)}/{video}_{run}"
    return f"{base}_edited.mp4", f"{base}_delivery_report.json"


def sha256_of(storage: Storage, uri: str, chunk: int | None = None) -> str:
    """SHA-256 of an object, streamed in ``chunk``-byte reads (never the whole file in memory):
    GcsStore.sha256 (blob reader) or a local file (LocalStorage.path). Small stores without either
    (test fakes) are hashed from their bytes."""
    size = chunk or CHUNK
    fn = getattr(storage, "sha256", None)
    if callable(fn):
        return str(fn(uri, chunk=size))
    path = getattr(storage, "path", None)
    if callable(path):
        h = hashlib.sha256()
        with path(uri).open("rb") as fh:
            while data := fh.read(size):
                h.update(data)
        return h.hexdigest()
    return hashlib.sha256(storage.read_bytes(uri)).hexdigest()


def _copy(storage: Storage, src: str, dst: str, content_type: str) -> None:
    fn = getattr(storage, "copy", None)
    if callable(fn):  # server-side, create-only (GcsStore.copy): nothing passes through this process
        fn(src, dst)
        return
    path, from_file = getattr(storage, "path", None), getattr(storage, "upload_file", None)
    if callable(path) and callable(from_file):  # LocalStorage: streamed, create-only, atomic
        from_file(path(src), dst, content_type)
        return
    storage.write_bytes(dst, storage.read_bytes(src), content_type)  # small test fakes


def copy_verified(storage: Storage, src: str, dst: str, sha256: str, content_type: str) -> bool:
    """Copy ``src`` to ``dst`` create-only and verify ``dst``'s SHA-256. True if this call copied it,
    False if the same bytes were already there. Other bytes there: DeliveryConflictError."""
    copied = False
    if storage.stat(dst) is None:
        try:
            _copy(storage, src, dst, content_type)
            copied = True
        except FileExistsError:  # created meanwhile (a racing resume): verified below like any other
            pass
    got = sha256_of(storage, dst)
    if got != sha256:
        state = "after the copy" if copied else "already there"
        raise DeliveryConflictError(
            f"{dst} {state} has SHA-256 {got[:12]}…, the approved file {sha256[:12]}…: refused, never "
            "overwritten; a person must look"
        )
    return copied


def deliver(
    storage: Storage,
    *,
    work_prefix: str,
    output_bucket: str,
    video: str,
    run: str,
    render: OutputFile,
    review_id: str,
    approved_by: str,
    report: dict[str, Any],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    log: Callable[[str], None] = print,
) -> DeliveryRecord:
    """Deliver the approved ``render`` of this run (see the module rules). Returns the record."""
    done = read_json(storage, join(work_prefix, DELIVERED))
    if done is not None:
        record = DeliveryRecord.model_validate(done)
        if record.sha256 != render.sha256:
            raise DeliveryConflictError(f"{run} was delivered with another render ({record.sha256[:12]}…)")
        if storage.stat(record.uri) is None:
            raise DeliveryConflictError(f"{record.uri} is recorded as delivered but is not there")
        return record

    source = sha256_of(storage, render.uri)
    if source != render.sha256:
        raise DeliveryConflictError(
            f"{render.uri} has SHA-256 {source[:12]}…, not the approved {render.sha256[:12]}…; not delivered"
        )
    video_dst, report_dst = output_uris(output_bucket, video, run)

    report_src = join(work_prefix, REPORT)
    if storage.stat(report_src) is None:
        with contextlib.suppress(FileExistsError):  # written by a racing resume: that one is delivered
            data = (json.dumps(report, indent=2, default=str) + "\n").encode()
            storage.write_bytes(report_src, data, "application/json")
    report_sha = sha256_of(storage, report_src)

    if copy_verified(storage, render.uri, video_dst, render.sha256, "video/mp4"):
        log(f"delivery: copied {render.uri} -> {video_dst} (SHA-256 verified)")
    copy_verified(storage, report_src, report_dst, report_sha, "application/json")

    record = DeliveryRecord(run_id=run, review_id=review_id, approved_by=approved_by, uri=video_dst,
                            sha256=render.sha256, bytes=render.bytes, report_uri=report_dst, at=now())  # fmt: skip
    try:
        storage.write_bytes(join(work_prefix, DELIVERED), record.model_dump_json(indent=2).encode(),
                            "application/json")  # fmt: skip
    except FileExistsError:
        existing = DeliveryRecord.model_validate(read_json(storage, join(work_prefix, DELIVERED)))
        if existing.sha256 != render.sha256:
            raise DeliveryConflictError(f"{run} was delivered with another render") from None
        return existing
    return record
