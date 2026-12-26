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

import pytest
from shree_contracts import JobEvent, JobName, JobStatus, OrchestrationState, Phase
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.fakes import Client
from shree_orchestrator.host import Host
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.state import FirestoreLedger, FirestoreMirror, MemoryLedger, MemoryMirror, doc_for
from shree_orchestrator.workflow import Advance, Outcome, Workflow

V, RUN = DEMO_VIDEO, "validate-20261225-0708"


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


def test_a_permanent_failure_reaches_videos_even_when_its_event_is_lost(tmp_path: Path) -> None:
    """The job's Pub/Sub event never arrives: the sweep reads the run (the failure record comes before the
    execution's state), and the video's own record says failed and why. Only the current run writes it."""
    from shree_contracts import VideoStatus

    storage = LocalStorage(tmp_path)
    jobs = LocalJobs(storage, hold=True, permanent={(JobName.INTAKE, None)})
    flow = Workflow(storage, jobs, StaticDecisions(demo_decisions()), "gs://w", "gs://r", cloud_checks=True,
                    log=lambda m: None)  # fmt: skip
    client = Client()
    now = datetime.now(UTC)
    client.collection("videos").document(V).set(
        {"video_id": V, "status": "queued", "current_run": RUN, "updated_at": now}
    )
    client.collection("videos").document("other").set(
        {"video_id": "other", "status": "approved", "current_run": "old"}
    )
    host = Host(flow, FirestoreMirror(client), FirestoreLedger(client))

    async def scenario() -> None:
        await host.start(V, RUN)
        assert client.collection("videos").store[V]["status"] == VideoStatus.RUNNING
        jobs.finish_all()  # the intake task fails deterministically; its event is lost
        await host.sweep()

    asyncio.run(scenario())
    video = client.collection("videos").store[V]
    assert video["status"] == VideoStatus.FAILED and video["step"] == "intake"
    assert (
        "permanent failure, not retried" in video["status_detail"] and "THANK YOU" in video["status_detail"]
    )
    assert len(jobs.calls) == 1
    assert client.collection("videos").store["other"]["status"] == "approved"  # untouched


def test_an_older_run_never_overwrites_the_video_status() -> None:
    from shree_contracts import VideoStatus

    client = Client()
    client.collection("videos").document(V).set(
        {"video_id": V, "status": "running", "current_run": "new-run"}
    )
    mirror = FirestoreMirror(client)
    mirror.put(doc_for(V, "old-run", Advance(Outcome.FAILED, "render", detail="old failure")))
    assert client.collection("videos").store[V]["status"] == VideoStatus.RUNNING
    mirror.put(
        doc_for(V, "new-run", Advance(Outcome.WAITING, "decisions", detail="needs reviewed decisions"))
    )
    v = client.collection("videos").store[V]
    assert (v["status"], v["step"], v["status_detail"]) == (
        VideoStatus.WAITING,
        "decisions",
        "needs reviewed decisions",
    )
