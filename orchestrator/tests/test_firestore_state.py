"""The Firestore mirror and ledger themselves (not only their in-memory twins), on a fake client.

Regression for the DEV validation run validate-20261225-0708: FirestoreLedger kept an old
``mark(key)`` while the host called ``mark(key, info)`` (every job-event push answered 500) and had no
``for_run``; the in-memory twins had both, so no test noticed.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from google.api_core.exceptions import AlreadyExists
from shree_contracts import JobEvent, JobName, JobStatus, OrchestrationState, Phase
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.host import Host
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.state import FirestoreLedger, FirestoreMirror, MemoryLedger, MemoryMirror, doc_for
from shree_orchestrator.workflow import Advance, Outcome, Workflow

V, RUN = DEMO_VIDEO, "validate-20261225-0708"


class Snap:
    def __init__(self, data: dict[str, Any] | None) -> None:
        self._data = data

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return None if self._data is None else dict(self._data)


class Ref:
    def __init__(self, store: dict[str, dict[str, Any]], key: str) -> None:
        self.store, self.key = store, key

    def get(self) -> Snap:
        return Snap(self.store.get(self.key))

    def create(self, data: dict[str, Any]) -> None:
        if self.key in self.store:
            raise AlreadyExists(self.key)
        self.store[self.key] = dict(data)

    def set(self, data: dict[str, Any], merge: bool = False) -> None:
        self.store[self.key] = {**self.store.get(self.key, {}), **data} if merge else dict(data)

    def update(self, data: dict[str, Any]) -> None:
        if self.key not in self.store:
            raise KeyError(self.key)
        self.store[self.key].update(data)


class Query:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def stream(self) -> list[Snap]:
        return [Snap(r) for r in self.rows]


class Collection:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, Any]] = {}

    def document(self, key: str) -> Ref:
        return Ref(self.store, key)

    def where(self, *args: Any, filter: Any = None) -> Query:
        assert not args and filter is not None, (
            "positional where() is deprecated: use filter=FieldFilter(...)"
        )
        assert filter.op_string == "=="
        return Query([r for r in self.store.values() if r.get(filter.field_path) == filter.value])


class Client:
    def __init__(self) -> None:
        self.cols: dict[str, Collection] = {}

    def collection(self, name: str) -> Collection:
        return self.cols.setdefault(name, Collection())


@pytest.mark.parametrize(("real", "twin"), [(FirestoreLedger, MemoryLedger), (FirestoreMirror, MemoryMirror)])
def test_firestore_classes_have_the_same_methods_as_their_twins(real: type, twin: type) -> None:
    for name, fn in inspect.getmembers(twin, inspect.isfunction):
        if name.startswith("_"):
            continue
        assert hasattr(real, name), f"{real.__name__} has no {name}()"
        assert list(inspect.signature(getattr(real, name)).parameters) == list(
            inspect.signature(fn).parameters
        ), name
    assert hasattr(FirestoreLedger, "for_run")


def test_ledger_records_the_delivery_once_and_finds_it_by_run() -> None:
    ledger = FirestoreLedger(Client())
    assert not ledger.seen("m-1")
    ledger.mark("m-1", {"run_id": RUN, "job": "assets", "handled": "advanced"})
    ledger.mark(
        "m-1", {"run_id": RUN, "job": "assets", "handled": "advanced"}
    )  # a racing duplicate: no error
    ledger.mark("m-2", {"run_id": "other-run"})
    ledger.mark("m-3")
    assert ledger.seen("m-1")
    rows = ledger.for_run(RUN)
    assert len(rows) == 1 and rows[0]["job"] == "assets" and isinstance(rows[0]["expire_at"], datetime)


def test_mirror_keeps_the_cloud_flag_and_sweeps_only_cloud_runs() -> None:
    mirror = FirestoreMirror(Client())
    mirror.put(doc_for(V, "laptop-run", Advance(Outcome.WAITING, "decisions")))  # active, never handed over
    mirror.activate(V, RUN)
    mirror.put(doc_for(V, RUN, Advance(Outcome.RUNNING, "render:shimmer", 1, "e")))
    assert mirror.is_cloud(RUN) and not mirror.is_cloud("laptop-run")
    assert mirror.active() == [(V, RUN)]
    mirror.put(doc_for(V, RUN, Advance(Outcome.AWAITING_APPROVAL)))
    assert mirror.active() == [] and mirror.is_cloud(RUN)
    assert mirror.col.store[RUN]["state"] == OrchestrationState.AWAITING_APPROVAL


def test_job_events_are_answered_and_recorded_with_the_firestore_ledger(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    jobs = LocalJobs(storage, hold=True)
    flow = Workflow(storage, jobs, StaticDecisions(demo_decisions()), "gs://w", "gs://r", cloud_checks=True,
                    log=lambda m: None)  # fmt: skip
    client = Client()
    host = Host(flow, FirestoreMirror(client), FirestoreLedger(client))

    async def scenario() -> None:
        await host.start(V, RUN)
        jobs.finish_all()
        ev = JobEvent(video_id=V, run_id=RUN, phase=Phase.INTAKE, job=JobName.INTAKE,
                      status=JobStatus.SUCCEEDED, seconds=1, finished_at=datetime.now(UTC))  # fmt: skip
        handled = await host.on_event("42", ev.model_dump_json().encode())  # raised TypeError before the fix
        assert handled.status == "advanced"
        assert (await host.on_event("42", ev.model_dump_json().encode())).status == "duplicate"

    asyncio.run(scenario())
    rows = FirestoreLedger(client).for_run(RUN)
    assert [(r["job"], r["handled"], r["outcome"]) for r in rows] == [("intake", "advanced", "running")]
