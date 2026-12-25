"""Job runtime (M2-02): what every Cloud Run Job shares.

- ``storage``: create-only Cloud Storage writes (``if_generation_match=0``), SHA-256 on every object.
- ``runner``: one task's lifecycle; the phase manifest is written last, once.
- ``status``: phase status in Firestore ``runs/{run_id}``.
- ``events``: the JobEvent on Pub/Sub ``job-events``.

A job module only writes ``work(ctx)``; ``run(job_args_argv, work)`` wires the cloud clients.
"""

from __future__ import annotations

from shree_jobs.runtime.events import EventPublisher, MemoryEvents, PubSubEvents
from shree_jobs.runtime.runner import JobContext, TaskEnv, Work, load_args, manifest_uri, run_task
from shree_jobs.runtime.status import FirestoreStatus, MemoryStatus, StatusStore
from shree_jobs.runtime.storage import (
    AlreadyExistsError,
    GcsStorage,
    IntegrityError,
    LocalStorage,
    Storage,
)

__all__ = [
    "AlreadyExistsError",
    "EventPublisher",
    "FirestoreStatus",
    "GcsStorage",
    "IntegrityError",
    "JobContext",
    "LocalStorage",
    "MemoryEvents",
    "MemoryStatus",
    "PubSubEvents",
    "StatusStore",
    "Storage",
    "TaskEnv",
    "Work",
    "load_args",
    "manifest_uri",
    "run",
    "run_task",
]


def run(argv: list[str], work: Work) -> int:
    """Entry point for a job on Cloud Run: real clients, exit code 0 on success or skip."""
    args = load_args(argv)
    result = run_task(
        args,
        work,
        storage=GcsStorage(),
        status=FirestoreStatus(),
        events=PubSubEvents(),
        task=TaskEnv.from_env(),
    )
    print(f"{args.job.value} {args.phase.value}: {result.value}")
    # FAILED is only returned for a permanent failure (recorded); exit 0 so Cloud Run does not retry it.
    # Any other failure raised, exits non-zero, and Cloud Run may retry the task.
    return 0
