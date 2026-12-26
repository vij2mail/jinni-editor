# ruff: noqa: E501
"""Event-driven orchestration: advance never waits, never starts a step twice; the ADK host resumes on events."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from shree_contracts import JobEvent, JobName, JobStatus, OrchestrationState, Phase
from shree_jobs.runtime import LocalStorage
from shree_orchestrator.host import Host
from shree_orchestrator.jobs import execution_state
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.state import MemoryLedger, MemoryMirror, doc_for
from shree_orchestrator.workflow import Advance, Outcome, Workflow

V, RUN = DEMO_VIDEO, "event-run-1"
WORK, RAW = "gs://t-shree-work", "gs://t-shree-raw"
PREFIX = f"{WORK}/{V}/{RUN}"


def cloud_flow(tmp: Path, **kw: object) -> tuple[Workflow, LocalJobs]:
    """The cloud wiring: no checks available here (they wait for the laptop / qc-job)."""
    storage = LocalStorage(tmp)
    jobs = LocalJobs(storage, hold=True)
    defaults: dict[str, object] = {"decisions": StaticDecisions(demo_decisions()), "render_tasks": 3,
                                   "log": lambda m: None}  # fmt: skip
    defaults.update(kw)
    return Workflow(storage, jobs, work_bucket=WORK, raw_bucket=RAW, **defaults), jobs  # type: ignore[arg-type]


def event(job: JobName, phase: Phase, stage: str | None = None, task: int = 0) -> bytes:
    return JobEvent(video_id=V, run_id=RUN, phase=phase, job=job, status=JobStatus.SUCCEEDED, seconds=1.0,
                    finished_at=datetime.now(UTC), task_index=task, stage=stage).model_dump_json().encode()  # fmt: skip


def test_a_running_step_is_watched_not_started_again(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    first = wf.advance(V, RUN)
    assert first.outcome is Outcome.STARTED and first.step == "intake" and first.attempt == 1
    for _ in range(3):  # duplicate events, the sweep, a laptop resume
        again = wf.advance(V, RUN)
        assert again.outcome is Outcome.RUNNING and again.execution == first.execution
    assert wf.advance(V, RUN, manual=True).outcome is Outcome.RUNNING  # a resume never starts a second one
    assert len(jobs.calls) == 1


def test_a_claim_being_started_blocks_others_until_it_is_stale(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 24, tzinfo=UTC)
    clock = {"now": t0}
    wf, jobs = cloud_flow(tmp_path, now=lambda: clock["now"])
    # another orchestrator claimed attempt 1 and has not recorded its execution yet
    wf.storage.write_bytes(f"{PREFIX}/1-intake/attempt-1.orchestrator.json",
                           json.dumps({"step": "intake", "attempt": 1, "trigger": "auto", "at": t0.isoformat()}).encode())  # fmt: skip
    a = wf.advance(V, RUN)
    assert a.outcome is Outcome.RUNNING and a.detail == "being started" and not jobs.calls
    clock["now"] = t0 + timedelta(minutes=11)  # the other start crashed
    a = wf.advance(V, RUN)
    assert a.outcome is Outcome.STARTED and a.attempt == 2 and len(jobs.calls) == 1


def test_a_failed_start_is_recorded_and_retried_at_once(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    calls = {"n": 0}
    real = jobs.start

    def flaky(args):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("HTTP 503")
        return real(args)

    jobs.start = flaky  # type: ignore[method-assign]
    a = wf.advance(V, RUN)
    assert a.outcome is Outcome.RUNNING and "HTTP 503" in (a.detail or "")
    rec = json.loads(wf.storage.read_bytes(f"{PREFIX}/1-intake/attempt-1.execution.json"))
    assert rec["execution"] is None and "HTTP 503" in rec["error"]
    a = wf.advance(V, RUN)
    assert a.outcome is Outcome.STARTED and a.attempt == 2


def test_a_failed_execution_is_retried_once_then_the_run_stops(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    jobs.fail = {(JobName.INTAKE, None): 5}
    wf.advance(V, RUN)
    jobs.finish_all()
    assert wf.advance(V, RUN).attempt == 2
    jobs.finish_all()
    stop = wf.advance(V, RUN)
    assert stop.outcome is Outcome.FAILED and "2 attempt(s) failed" in (stop.detail or "")
    assert wf.advance(V, RUN).outcome is Outcome.FAILED  # the sweep does not retry a stopped run
    assert wf.advance(V, RUN, manual=True).attempt == 3  # a person's resume does


def test_the_cloud_flow_never_renders_without_preflight(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    while (a := wf.advance(V, RUN)).in_flight:
        jobs.finish_all()
    assert a.outcome is Outcome.WAITING and a.step == "preflight"
    assert not [c for c in jobs.calls if c.job is JobName.RENDER]
    # the laptop records its checks; the next advance renders
    for name in ("rules", "cut"):
        wf.storage.write_bytes(f"{PREFIX}/gates/{name}.attempt-1.json", json.dumps({"passed": True}).encode())
    assert wf.advance(V, RUN).step == "render:shimmer"


def test_host_resumes_the_adk_session_on_job_events(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    mirror, ledger = MemoryMirror(), MemoryLedger()
    host = Host(wf, mirror, ledger)

    async def scenario() -> None:
        assert await host.start(V, RUN) == "running"
        assert mirror.docs[RUN].state is OrchestrationState.RUNNING and mirror.docs[RUN].step == "intake"
        session = await host.sessions.get_session(app_name="shree-orchestrator", user_id=V, session_id=RUN)
        assert session.state["pending_call"] == "intake#1"
        jobs.finish_all()
        handled = await host.on_event("m-1", event(JobName.INTAKE, Phase.INTAKE))
        assert handled.status == "advanced" and handled.outcome == "running"
        assert [c.job for c in jobs.calls] == [JobName.INTAKE, JobName.ANALYZE]
        # Pub/Sub redelivers the same message: nothing happens
        assert (await host.on_event("m-1", event(JobName.INTAKE, Phase.INTAKE))).status == "duplicate"
        assert len(jobs.calls) == 2
        jobs.finish_all()
        await host.on_event("m-2", event(JobName.ANALYZE, Phase.ANALYSIS))
        jobs.finish_all()
        await host.on_event("m-3", event(JobName.ASSETS, Phase.ASSETS))
        assert mirror.docs[RUN].state is OrchestrationState.WAITING and mirror.docs[RUN].step == "preflight"
        assert not mirror.docs[RUN].active  # waits for the laptop checks, not for the sweep

    asyncio.run(scenario())


def test_parallel_task_events_start_the_next_stage_once(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    host = Host(wf, MemoryMirror(), MemoryLedger())
    for name in ("rules", "cut"):
        wf.storage.write_bytes(f"{PREFIX}/gates/{name}.attempt-1.json", json.dumps({"passed": True}).encode())

    async def scenario() -> None:
        await host.start(V, RUN)
        while (await host.advance(V, RUN)) == "running" and not any(c.stage for c in jobs.calls):
            jobs.finish_all()
        assert jobs.calls[-1].stage == "shimmer" and jobs.calls[-1].task_count == 3
        jobs.finish_all()
        for task in range(3):  # one event per task, any order, some twice
            await host.on_event(f"s-{task}", event(JobName.RENDER, Phase.RENDER, "shimmer", task))
            await host.on_event(f"s-{task}", event(JobName.RENDER, Phase.RENDER, "shimmer", task))
        finals = [c for c in jobs.calls if c.job is JobName.RENDER and c.stage is None]
        assert len(finals) == 1 and len([c for c in jobs.calls if c.stage == "shimmer"]) == 1

    asyncio.run(scenario())


def test_bad_events_are_acknowledged_and_sweep_isolates_failures(tmp_path: Path) -> None:
    wf, _ = cloud_flow(tmp_path)
    mirror = MemoryMirror()
    host = Host(wf, mirror, MemoryLedger())

    async def scenario() -> None:
        assert (await host.on_event("x", b"{not json")).status == "ignored"
        mirror.activate("f" * 32, "broken-run")  # its storage holds an unreadable effects-plan
        wf.storage.write_bytes(f"{WORK}/{'f' * 32}/broken-run/5-assets/manifest.json", b"{garbage")
        mirror.activate(V, RUN)
        results = await host.sweep()
        assert results["broken-run"].startswith("error:") and results[RUN] == "running"

    asyncio.run(scenario())


def test_execution_state_and_mirror_docs() -> None:
    assert not execution_state({"taskCount": 3, "succeededCount": 2}).done
    ok = execution_state({"taskCount": 3, "succeededCount": 3, "completionTime": "2026-12-24T10:00:00Z"})
    assert ok.done and ok.ok
    bad = execution_state({"taskCount": 3, "succeededCount": 2, "failedCount": 1, "completionTime": "x"})
    assert bad.done and not bad.ok and "1 failed" in (bad.error or "")
    assert doc_for(V, RUN, Advance(Outcome.WAITING, "decisions")).active
    assert not doc_for(V, RUN, Advance(Outcome.WAITING, "preflight")).active
    assert not doc_for(V, RUN, Advance(Outcome.FAILED, "assets")).active
    assert doc_for(V, RUN, Advance(Outcome.RUNNING, "render:shimmer", 1, "e")).active


CANCELLED = [{"type": "Completed", "state": "CONDITION_FAILED", "executionReason": "CANCELLED"}]


def test_cancelled_execution_is_terminal_without_a_completion_time() -> None:
    # render-job-c4c2c (Dec 2026): cancelled during capacity recovery, no completionTime; the laptop
    # waited on it forever and never started the next attempt
    pending = {"taskCount": 8, "succeededCount": 3, "runningCount": 0}
    assert not execution_state(pending).done  # queued tasks, nothing cancelled: still running
    st = execution_state({**pending, "cancelledCount": 5, "conditions": CANCELLED})
    assert st.done and not st.ok and st.cancelled
    assert st.succeeded == 3 and "cancelled" in (st.error or "") and "5 cancelled" in (st.error or "")
    # no condition yet, but every task is accounted for and none runs: cancelled
    st = execution_state({**pending, "cancelledCount": 5})
    assert st.done and st.cancelled
    # deleted executions end the same way
    assert execution_state({**pending, "conditions": [{"executionReason": "DELETED"}]}).cancelled
    # still cancelling with a task running: not done yet (its chunks may still be uploaded)
    cancelling = [{"type": "Completed", "state": "CONDITION_RECONCILING", "executionReason": "CANCELLING"}]
    assert not execution_state(
        {**pending, "runningCount": 1, "cancelledCount": 4, "conditions": cancelling}
    ).done
    # with a completion time: failed, marked cancelled; an ordinary failure is not
    done = execution_state({**pending, "cancelledCount": 5, "completionTime": "x", "conditions": CANCELLED})
    assert done.done and done.cancelled and not done.ok
    plain = execution_state({"taskCount": 8, "succeededCount": 7, "failedCount": 1, "completionTime": "x"})
    assert plain.done and not plain.cancelled
    good = execution_state({"taskCount": 8, "succeededCount": 8, "completionTime": "x"})
    assert good.ok and not good.cancelled


def test_events_of_runs_not_handed_to_the_cloud_are_left_alone(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    mirror = MemoryMirror()
    host = Host(wf, mirror, MemoryLedger())
    # a laptop run (orchestrate.py) mirrors its state, but was never handed to the cloud flow
    mirror.put(doc_for(V, RUN, Advance(Outcome.WAITING, "decisions")))

    async def scenario() -> None:
        handled = await host.on_event("l-1", event(JobName.INTAKE, Phase.INTAKE))
        assert handled.status == "ignored" and "not handed" in handled.detail
        assert await host.sweep() == {}
        assert not jobs.calls
        await host.start(V, RUN)  # cloud-start
        assert len(jobs.calls) == 1
        mirror.put(doc_for(V, RUN, Advance(Outcome.RUNNING, "intake", 1, "e")))  # a later laptop mirror write
        assert mirror.is_cloud(RUN)

    asyncio.run(scenario())


def test_cloud_flow_runs_end_to_end_without_the_laptop(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path, cloud_checks=True)
    while (a := wf.advance(V, RUN)).in_flight:
        jobs.finish_all()
    assert a.outcome is Outcome.AWAITING_APPROVAL
    qc = [(c.stage, c.phase) for c in jobs.calls if c.job is JobName.QC]
    assert qc == [("preflight", Phase.QC), (None, Phase.QC)]  # each once: before render, after it
    gate = json.loads(wf.storage.read_bytes(f"{PREFIX}/gates/qc.attempt-1.json"))
    assert gate["passed"] and gate["by"] == "qc-job" and gate["details"]["report"].endswith("qc_report.json")
    order = [c.job for c in jobs.calls]
    assert order.index(JobName.RENDER) > order.index(JobName.QC)  # render only after preflight


def test_cloud_final_qc_fail_stops_before_approval_once(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path, cloud_checks=True)
    jobs.final_qc = "FAIL"
    while (a := wf.advance(V, RUN)).in_flight:
        jobs.finish_all()
    assert a.outcome is Outcome.FAILED and a.step == "qc"
    for _ in range(2):
        assert wf.advance(V, RUN).outcome is Outcome.FAILED
    assert len([c for c in jobs.calls if c.job is JobName.QC and c.stage is None]) == 1
    assert len(wf.storage.list(f"{PREFIX}/gates/qc.attempt-")) == 1


def test_a_retired_run_is_never_advanced_again(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path, cloud_checks=True)
    while (a := wf.advance(V, RUN)).in_flight and a.step != "preflight":
        jobs.finish_all()
    n = len(jobs.calls)
    assert wf.retire(V, RUN, "smoke test") and not wf.retire(V, RUN, "again")  # create-only
    mirror = MemoryMirror()
    host = Host(wf, mirror, MemoryLedger())

    async def scenario() -> None:
        await host.start(V, RUN, resume=True)  # even a person's resume or the sweep
        await host.sweep()
        await host.on_event("r-1", event(JobName.ASSETS, Phase.ASSETS))

    asyncio.run(scenario())
    assert wf.advance(V, RUN, manual=True).outcome is Outcome.RETIRED
    assert (
        len(jobs.calls) == n
        and mirror.docs[RUN].state is OrchestrationState.RETIRED
        and not mirror.docs[RUN].active
    )


def test_the_ledger_records_which_run_a_delivery_was_for(tmp_path: Path) -> None:
    wf, jobs = cloud_flow(tmp_path)
    ledger = MemoryLedger()
    host = Host(wf, MemoryMirror(), ledger)

    async def scenario() -> None:
        await host.start(V, RUN)
        jobs.finish_all()
        await host.on_event("e-1", event(JobName.INTAKE, Phase.INTAKE))
        await host.on_event("e-1", event(JobName.INTAKE, Phase.INTAKE))

    asyncio.run(scenario())
    assert ledger.entries == {
        "e-1": {
            "run_id": RUN,
            "video_id": V,
            "phase": "1-intake",
            "job": "intake",
            "stage": None,
            "task_index": 0,
            "status": "succeeded",
            "handled": "advanced",
            "outcome": "running",
        }
    }


def test_an_uploaded_recording_waits_for_reviewed_decisions(tmp_path: Path) -> None:
    """The cloud flow (callback-api) has no decision source until the AI nodes are approved: a new run
    stops at decisions, stays active for the sweep, and continues once reviewed decisions are committed."""
    from shree_orchestrator.decisions import Decided, DecisionContext, NoDecisions, commit

    wf, jobs = cloud_flow(tmp_path, decisions=NoDecisions(), cloud_checks=True)
    mirror = MemoryMirror()
    host = Host(wf, mirror, MemoryLedger())

    async def scenario() -> None:
        await host.start(V, RUN)
        while (await host.advance(V, RUN)) == "running":
            jobs.finish_all()
        doc = mirror.docs[RUN]
        assert doc.state is OrchestrationState.WAITING and doc.step == "decisions" and doc.active
        assert [c.job for c in jobs.calls] == [JobName.INTAKE, JobName.ANALYZE]  # nothing edited or rendered
        for _ in range(3):  # sweeps while waiting change nothing
            await host.sweep()
        assert len(jobs.calls) == 2
        commit(DecisionContext(V, RUN, PREFIX, wf.storage), Decided(demo_decisions(), "file:reviewed"), None)
        await host.sweep()
        assert jobs.calls[-1].job is JobName.ASSETS

    asyncio.run(scenario())


def test_a_permanent_job_failure_is_not_retried(tmp_path: Path) -> None:
    """Like intake-job-g6279 / intake-job-9xvxb: a recording without its THANK YOU card fails the same way
    every time. The job records it; the run stops after ONE execution; only a person's resume tries again."""
    from shree_jobs.runtime.runner import failure_uri as job_failure_uri
    from shree_orchestrator.layout import failure_uri

    wf, jobs = cloud_flow(tmp_path)
    jobs.permanent = {(JobName.INTAKE, None)}
    host = Host(wf, MemoryMirror(), MemoryLedger())

    async def scenario() -> None:
        await host.start(V, RUN)
        jobs.finish_all()
        for i in range(3):  # its event, redeliveries, sweeps
            await host.on_event(f"p-{i}", event(JobName.INTAKE, Phase.INTAKE))
            await host.sweep()

    asyncio.run(scenario())
    a = wf.advance(V, RUN)
    assert (
        a.outcome is Outcome.FAILED
        and a.step == "intake"
        and "permanent failure, not retried" in (a.detail or "")
    )
    assert "THANK YOU" in (a.detail or "")
    assert len(jobs.calls) == 1  # one execution, no automatic retry
    assert wf.advance(V, RUN, manual=True).attempt == 2  # a person may still try again
    args = jobs.calls[0]
    assert failure_uri(PREFIX, Phase.INTAKE, None, 1, 0) == job_failure_uri(args, 0)
