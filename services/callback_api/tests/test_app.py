"""callback-api: Pub/Sub push handling, the sweep and starting runs."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path

import callback_api
from callback_api.app import create_app
from fastapi.testclient import TestClient
from shree_contracts import JobEvent, JobName, JobStatus, Phase
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.host import Host
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.state import MemoryLedger, MemoryMirror
from shree_orchestrator.workflow import Workflow

V, RUN = DEMO_VIDEO, "cb-run-0001"


def client(tmp: Path) -> tuple[TestClient, LocalJobs, MemoryMirror]:
    storage = LocalStorage(tmp)
    jobs = LocalJobs(storage, hold=True)
    flow = Workflow(storage, jobs, StaticDecisions(demo_decisions()), "gs://t-shree-work", "gs://t-shree-raw",
                    log=lambda m: None)  # fmt: skip
    mirror = MemoryMirror()
    return TestClient(create_app(Host(flow, mirror, MemoryLedger()))), jobs, mirror


def push(data: bytes, message_id: str) -> dict[str, object]:
    return {
        "message": {"data": base64.b64encode(data).decode(), "messageId": message_id},
        "subscription": "s",
    }


def test_version() -> None:
    assert callback_api.__version__ == "0.1.0"


def test_start_push_duplicate_and_sweep(tmp_path: Path) -> None:
    c, jobs, mirror = client(tmp_path)
    assert c.get("/healthz").json() == {"status": "ok"}
    r = c.post("/runs", json={"video_id": V, "run_id": RUN})
    assert r.status_code == 200 and r.json()["outcome"] == "running"
    jobs.finish_all()
    ev = JobEvent(video_id=V, run_id=RUN, phase=Phase.INTAKE, job=JobName.INTAKE, status=JobStatus.SUCCEEDED,
                  seconds=1, finished_at=datetime.now(UTC)).model_dump_json().encode()  # fmt: skip
    r = c.post("/pubsub/job-events", json=push(ev, "42"))
    assert r.status_code == 200 and r.json() == {"status": "advanced", "outcome": "running"}
    assert c.post("/pubsub/job-events", json=push(ev, "42")).json()["status"] == "duplicate"
    assert [a.job for a in jobs.calls] == [JobName.INTAKE, JobName.ANALYZE]
    assert c.post("/sweep").json() == {"runs": {RUN: "running"}}
    assert len(jobs.calls) == 2 and mirror.docs[RUN].step == "analysis"


def test_bad_messages(tmp_path: Path) -> None:
    c, _, _ = client(tmp_path)
    assert c.post("/pubsub/job-events", json=push(b"not an event", "1")).json()["status"] == "ignored"
    assert (
        c.post("/pubsub/job-events", json={"message": {"data": "%%%", "messageId": "2"}}).status_code == 400
    )
    assert c.post("/runs", json={"video_id": "nope", "run_id": RUN}).status_code == 422


def test_errors_make_pubsub_redeliver(tmp_path: Path) -> None:
    c, jobs, _ = client(tmp_path)
    c.post("/runs", json={"video_id": V, "run_id": RUN})

    def boom(execution: str) -> None:
        raise RuntimeError("Admin API down")

    jobs.status = boom  # type: ignore[assignment,method-assign]
    ev = JobEvent(video_id=V, run_id=RUN, phase=Phase.INTAKE, job=JobName.INTAKE, status=JobStatus.SUCCEEDED,
                  seconds=1, finished_at=datetime.now(UTC)).model_dump_json().encode()  # fmt: skip
    with TestClient(c.app, raise_server_exceptions=False) as c2:
        assert c2.post("/pubsub/job-events", json=push(ev, "7")).status_code == 500
