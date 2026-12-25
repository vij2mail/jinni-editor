# ruff: noqa: E501
"""cloud_validate.py: preconditions, and its checks on a complete simulated cloud run (stub jobs)."""

from __future__ import annotations

import sys
from pathlib import Path

from shree_jobs.runtime import LocalStorage
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.state import MemoryLedger, MemoryMirror
from shree_orchestrator.workflow import Outcome, Workflow

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))
import cloud_validate

WORK = "gs://jinni-editor-dev-shree-work"
V, RUN = DEMO_VIDEO, "validate-20261225-0700"


def test_preconditions() -> None:
    on = {
        "template": {
            "containers": [
                {
                    "env": [
                        {"name": "SHREE_PROJECT", "value": "x"},
                        {"name": "SHREE_CLOUD_CHECKS", "value": "on"},
                    ]
                }
            ]
        }
    }
    assert cloud_validate.cloud_checks_on(on)
    assert not cloud_validate.cloud_checks_on({"template": {"containers": [{"env": []}]}})
    assert cloud_validate.validate_run_id().startswith("validate-")


def test_unretired_smoke_runs(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    s.write_bytes(f"{WORK}/{V}/smoke-a/5-assets/manifest.json", b"{}")
    s.write_bytes(f"{WORK}/{V}/smoke-b/5-assets/manifest.json", b"{}")
    s.write_bytes(f"{WORK}/{V}/smoke-b/retired.json", b"{}")
    s.write_bytes(f"{WORK}/{V}/dev-virgo-1/5-assets/manifest.json", b"{}")
    assert cloud_validate.unretired_smoke_runs(s, V) == ["smoke-a"]


def _cloud_run(tmp: Path, **jobs_kw: object) -> tuple[Workflow, LocalJobs, list[dict]]:
    import asyncio
    from datetime import UTC, datetime

    from shree_contracts import JobEvent, JobStatus
    from shree_orchestrator.host import Host

    storage = LocalStorage(tmp)
    jobs = LocalJobs(storage, hold=True, **jobs_kw)  # type: ignore[arg-type]
    flow = Workflow(storage, jobs, StaticDecisions(demo_decisions()), WORK, "gs://raw", cloud_checks=True, render_tasks=3,
                    log=lambda m: None)  # fmt: skip
    ledger = MemoryLedger()
    host = Host(flow, MemoryMirror(), ledger)

    async def drive() -> None:
        await host.start(V, RUN)
        n = 0
        while True:
            args = jobs.calls[-1]
            jobs.finish_all()
            for t in range(args.task_count):
                n += 1
                ev = JobEvent(video_id=V, run_id=RUN, phase=args.phase, job=args.job, status=JobStatus.SUCCEEDED,
                              seconds=1, finished_at=datetime.now(UTC), task_index=t, stage=args.stage)  # fmt: skip
                h = await host.on_event(f"m{n}", ev.model_dump_json().encode())
            if h.outcome != "running":
                return

    asyncio.run(drive())
    return flow, jobs, list(ledger.entries.values())


def test_checks_pass_on_a_complete_cloud_run(tmp_path: Path) -> None:
    flow, _, ledger = _cloud_run(tmp_path)
    assert flow.advance(V, RUN).outcome is Outcome.AWAITING_APPROVAL
    rows = cloud_validate.step_report(flow, V, RUN)
    assert [r["step"] for r in rows] == [
        "intake",
        "analysis",
        "assets",
        "qc:preflight",
        "render:shimmer",
        "render",
        "qc:final",
    ]
    assert all(r["done"] and len(r["attempts"]) == 1 for r in rows)
    assert rows[1]["api_usd"] == 0.15 and all(r["wall_seconds"] is not None for r in rows)
    doc = {"state": "awaiting_approval", "active": False}
    results = cloud_validate.checks(flow, doc, V, RUN, ledger, rows)
    assert all(ok for _, ok, _ in results), [r for r in results if not r[1]]


def test_checks_catch_duplicates_and_a_wrong_end_state(tmp_path: Path) -> None:
    flow, _, ledger = _cloud_run(tmp_path)
    rows = cloud_validate.step_report(flow, V, RUN)
    rows[4]["attempts"] = [1, 2]
    dup = [*ledger, dict(next(e for e in ledger if e["stage"] == "shimmer"))]
    results = dict(
        (n, ok)
        for n, ok, _ in cloud_validate.checks(flow, {"state": "failed", "active": False}, V, RUN, dup, rows)
    )
    assert results["one execution per step"] is False
    assert results["ledger: no task reported succeeded twice"] is False
    assert results["final status: awaiting approval"] is False
