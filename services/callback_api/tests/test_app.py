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


def test_build_host_reads_cloud_checks_from_the_environment(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Regression: SHREE_CLOUD_CHECKS=on was set by Terraform but build_host never read it, so the
    validation run waited at preflight for the laptop."""
    import shree_orchestrator.approval as approval
    import shree_orchestrator.gcs as gcs
    import shree_orchestrator.jobs as jobs_mod
    import shree_orchestrator.state as state
    from callback_api.app import build_host, cloud_checks_enabled

    monkeypatch.setattr(gcs, "GcsStore", lambda: object())
    monkeypatch.setattr(jobs_mod, "CloudRunJobs", lambda project, region: object())
    monkeypatch.setattr(state, "FirestoreMirror", lambda project=None: object())
    monkeypatch.setattr(state, "FirestoreLedger", lambda project=None: object())
    monkeypatch.setattr(approval, "FirestoreReviews", lambda project=None, mirror=None: object())
    monkeypatch.setattr("callback_api.app.Host", lambda flow, mirror, ledger: flow)
    monkeypatch.setenv("SHREE_PROJECT", "jinni-editor-dev")
    monkeypatch.setenv("SHREE_REGION", "us-central1")
    for value, expected in [("on", True), ("ON ", True), ("off", False), ("", False)]:
        monkeypatch.setenv("SHREE_CLOUD_CHECKS", value)
        assert cloud_checks_enabled() is expected
        flow = build_host()
        assert flow.cloud_checks is expected and flow.work_bucket == "gs://jinni-editor-dev-shree-work"  # type: ignore[attr-defined]
    monkeypatch.delenv("SHREE_CLOUD_CHECKS")
    assert build_host().cloud_checks is False  # type: ignore[attr-defined]
    # M5-03/05: the approval node delivers to the output bucket of the same project, nowhere else
    assert build_host().approval.output_bucket == "gs://jinni-editor-dev-shree-output"  # type: ignore[attr-defined]
    # owner decision Dec 31, 2026 (19:54): every run here is a cloud run (card drawing unverified unless
    # confirmed), and a "Save and reprocess" of card drawing can read the confirmed versions
    from shree_orchestrator.card_drawing import FirestoreCardDrawingReviews, ReviewedCardDrawing

    host = build_host()
    assert isinstance(host.decisions, ReviewedCardDrawing) and host.decisions.cloud is True  # type: ignore[attr-defined]
    assert isinstance(host.approval.card_drawing, FirestoreCardDrawingReviews)  # type: ignore[attr-defined]
