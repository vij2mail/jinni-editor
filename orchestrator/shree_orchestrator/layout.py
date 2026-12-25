"""Where a run's files live in the work bucket, and the small storage surface the orchestrator needs.

The layout is the jobs' (``shree_jobs.runtime.runner``); a test keeps the two in step. The orchestrator
never writes job outputs. It only reads phase manifests (the source of truth for "done"), and writes
create-only records of its own: the decisions phase and gate results.
"""

from __future__ import annotations

import re
from typing import Protocol

from shree_contracts import Phase, PhaseManifest

#: JobArgs.attempt is 1..10
MAX_ATTEMPT = 10
_ATTEMPT = re.compile(r"attempt-(\d+)\.")


class ObjectStat(Protocol):
    @property
    def bytes(self) -> int: ...


class Storage(Protocol):
    """The part of ``shree_jobs.runtime.storage.Storage`` the orchestrator uses (create-only writes)."""

    def stat(self, uri: str) -> ObjectStat | None: ...

    def read_bytes(self, uri: str) -> bytes: ...

    def write_bytes(self, uri: str, data: bytes, content_type: str | None = None) -> ObjectStat: ...

    def list(self, prefix: str) -> list[str]: ...


def join(prefix: str, *parts: str) -> str:
    return "/".join([prefix.rstrip("/"), *(p.strip("/") for p in parts)])


def phase_dir(work_prefix: str, phase: Phase, stage: str | None = None) -> str:
    base = join(work_prefix, phase.value)
    return join(base, stage) if stage else base


def manifest_uri(
    work_prefix: str, phase: Phase, stage: str | None = None, task_index: int = 0, task_count: int = 1
) -> str:
    name = "manifest.json" if task_count == 1 else f"manifest.task-{task_index:03d}.json"
    return join(phase_dir(work_prefix, phase, stage), name)


def gate_uri(work_prefix: str, gate: str, attempt: int) -> str:
    return join(work_prefix, "gates", f"{gate}.attempt-{attempt}.json")


def read_manifest(storage: Storage, uri: str) -> PhaseManifest | None:
    if storage.stat(uri) is None:
        return None
    return PhaseManifest.model_validate_json(storage.read_bytes(uri))


def stage_manifests(storage: Storage, work_prefix: str, phase: Phase, stage: str) -> list[PhaseManifest]:
    """The task manifests of a parallel stage when every task of one execution has finished, else []."""
    prefix = phase_dir(work_prefix, phase, stage) + "/"
    found = sorted(
        (
            PhaseManifest.model_validate_json(storage.read_bytes(u))
            for u in storage.list(prefix)
            if "/" not in u[len(prefix) :] and u.rsplit("/", 1)[-1].startswith("manifest")
        ),
        key=lambda m: m.task_index,
    )
    if not found:
        return []
    count = found[0].task_count
    if [m.task_index for m in found] != list(range(count)) or any(m.task_count != count for m in found):
        return []
    return found


def next_attempt(storage: Storage, work_prefix: str, phase: Phase, stage: str | None = None) -> int:
    """One more than the highest orchestrator attempt seen in this phase (or stage): its claim
    (``attempt-<n>.orchestrator.json``) or files it left (``attempt-<n>.<task attempt>/``).

    A failed attempt can leave outputs behind (the manifest is written last); a new attempt number
    gives the retry its own folder, so create-only writes never meet them."""
    prefix = phase_dir(work_prefix, phase, stage) + "/"
    seen = [int(m.group(1)) for u in storage.list(prefix) if (m := _ATTEMPT.match(u[len(prefix) :]))]
    return max(seen, default=0) + 1


def claim_attempt(storage: Storage, work_prefix: str, phase: Phase, stage: str | None, record: bytes) -> int:
    """Reserve the next attempt number with a create-only claim file holding ``record``; returns it.
    Two orchestrators racing on one run get different numbers (the loser's create fails, it moves on)."""
    for _ in range(MAX_ATTEMPT + 1):
        n = next_attempt(storage, work_prefix, phase, stage)
        if n > MAX_ATTEMPT:
            return n
        try:
            storage.write_bytes(join(phase_dir(work_prefix, phase, stage), f"attempt-{n}.orchestrator.json"),
                                record, "application/json")  # fmt: skip
            return n
        except FileExistsError:
            continue
    return MAX_ATTEMPT + 1
