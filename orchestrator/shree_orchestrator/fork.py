"""A NEW run that reuses another run's finished phases (a reviewer's reprocess, M5-03).

Nothing is copied or changed: the new run gets new phase manifests (create-only) that list the same files,
with their SHA-256s, under the old run's folder. Jobs read files by the URIs in the manifests, so the new
run's first job uses them as they are; the phases from ``start`` on begin empty in the new run's own
folder. The old run, its render and anything approved are never touched. A reused manifest's attempt is
``fork:<old run>:<attempt>``, which the cost model counts as reused (``cost.manifest_cost``: $0).

The same rule as ``scripts/dev/dev_run.fork_run`` (laptop), generalised to any start phase.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from shree_contracts import REPROCESS_PHASES, Phase

from shree_orchestrator.layout import Storage, manifest_uri, read_manifest

#: the workflow's phases with a phase manifest, in order (3-understand has no step today)
ORDER = (Phase.INTAKE, Phase.ANALYSIS, Phase.DECISIONS, Phase.ASSETS, Phase.RENDER)


class ForkError(RuntimeError):
    """The fork cannot be made as asked (deterministic: the same request fails the same way)."""

    permanent = True


def reused_phases(start: Phase) -> list[Phase]:
    if start not in REPROCESS_PHASES:
        raise ForkError(
            f"a new run starts at one of {', '.join(p.value for p in REPROCESS_PHASES)}, not {start}"
        )
    return list(ORDER[: ORDER.index(start)])


def fork_run(
    storage: Storage,
    work_bucket: str,
    video: str,
    src_run: str,
    dst_run: str,
    start: Phase,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[str]:
    """Reuse ``src_run``'s phases before ``start`` in ``dst_run``. Returns the manifests written.

    Idempotent: a manifest the new run already has is kept when it lists the same files; one that lists
    other files is refused (ForkError), never replaced."""
    if src_run == dst_run:
        raise ForkError("the new run must have its own id")
    src, dst = f"{work_bucket}/{video}/{src_run}", f"{work_bucket}/{video}/{dst_run}"
    written = []
    for phase in reused_phases(start):
        m = read_manifest(storage, manifest_uri(src, phase))
        if m is None:
            raise ForkError(f"{src_run} has no finished {phase.value} to reuse")
        uri = manifest_uri(dst, phase)
        existing = read_manifest(storage, uri)
        if existing is not None:
            if existing.outputs != m.outputs:
                raise ForkError(f"{uri} already lists other files; a fork never replaces a manifest")
            continue
        forked = m.model_copy(update={"run_id": dst_run, "attempt": f"fork:{src_run}:{m.attempt}",
                                      "finished_at": now(), "cost_usd": 0.0})  # fmt: skip
        try:
            storage.write_bytes(uri, forked.model_dump_json(indent=2).encode(), "application/json")
        except FileExistsError:  # a racing fork of the same request: checked like any existing manifest
            again = read_manifest(storage, uri)
            if again is None or again.outputs != m.outputs:
                raise ForkError(f"{uri} already lists other files") from None
            continue
        written.append(uri)
    return written
