"""Phases 1-7 with stub jobs on the jobs' real runtime (LocalStorage, create-only, manifests last)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from shree_contracts import JobName, Phase
from shree_jobs.runtime import LocalStorage
from shree_jobs.runtime.runner import manifest_uri as jobs_manifest_uri
from shree_orchestrator import layout
from shree_orchestrator.decisions import FileDecisions
from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
from shree_orchestrator.workflow import GateResult, Outcome, Workflow

V, RUN = DEMO_VIDEO, "test-run-1"
WORK, RAW, LIB = "gs://t-shree-work", "gs://t-shree-raw", "gs://t-shree-library"
PREFIX = f"{WORK}/{V}/{RUN}"


def flow(tmp: Path, **kw: object) -> tuple[Workflow, LocalStorage, LocalJobs]:
    storage = LocalStorage(tmp)
    jobs = kw.pop("jobs", None) or LocalJobs(storage)
    defaults: dict[str, object] = {
        "decisions": StaticDecisions(demo_decisions()),
        "preflight": [
            ("rules", lambda v, r: GateResult(True, "ok")),
            ("cut", lambda v, r: GateResult(True, "ok")),
        ],
        "qc": [("qc", lambda v, r: GateResult(True, "ok"))],
        "render_tasks": 3,
        "log": lambda m: None,
    }
    defaults.update(kw)
    return Workflow(storage, jobs, work_bucket=WORK, raw_bucket=RAW, **defaults), storage, jobs  # type: ignore[arg-type]


def test_layout_matches_the_jobs(tmp_path: Path) -> None:
    from shree_contracts import JobArgs

    for phase, stage, count, index in [(Phase.ASSETS, None, 1, 0), (Phase.RENDER, "shimmer", 8, 5)]:
        args = JobArgs(job=JobName.RENDER, video_id=V, run_id=RUN, phase=phase, work_prefix=PREFIX,
                       task_count=count, stage=stage)  # fmt: skip
        assert layout.manifest_uri(PREFIX, phase, stage, index, count) == jobs_manifest_uri(args, index)


def test_full_run_in_order_then_awaiting_approval(tmp_path: Path) -> None:
    wf, _, jobs = flow(tmp_path)
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.AWAITING_APPROVAL
    assert [s.step for s in report.steps] == [
        "intake", "analysis", "decisions", "assets", "preflight", "render:shimmer", "render", "qc"
    ]  # fmt: skip
    assert [(a.job, a.stage, a.task_count) for a in jobs.calls] == [
        (JobName.INTAKE, None, 1), (JobName.ANALYZE, None, 1), (JobName.ASSETS, None, 1),
        (JobName.RENDER, "shimmer", 3), (JobName.RENDER, None, 1),
    ]  # fmt: skip
    assert jobs.calls[0].manifest_uri == f"{RAW}/{V}/manifest.json"
    assert report.cost_usd == pytest.approx(0.15)  # transcribe.so, from analyze's manifest


def test_pro_stage_only_when_the_effects_plan_asks(tmp_path: Path) -> None:
    wf, storage, _ = flow(tmp_path)
    wf.jobs = LocalJobs(storage, pro=True)
    report = wf.run(V, RUN)
    assert [s.step for s in report.steps][5:8] == ["render:shimmer", "render:pro", "render"]


def test_resume_repeats_nothing_finished(tmp_path: Path) -> None:
    wf, _, jobs = flow(tmp_path)
    wf.run(V, RUN)
    n = len(jobs.calls)
    again = wf.run(V, RUN)
    assert again.outcome is Outcome.AWAITING_APPROVAL
    assert len(jobs.calls) == n and {s.status for s in again.steps} == {"done"}
    assert again.cost_usd == pytest.approx(0.15)


def test_retry_uses_a_new_attempt_and_parallel_tasks_are_not_redone(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    jobs = LocalJobs(storage, fail={(JobName.RENDER, "shimmer"): 1})
    wf, _, _ = flow(tmp_path, jobs=jobs)
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.AWAITING_APPROVAL
    shimmer = [a for a in jobs.calls if a.stage == "shimmer"]
    assert [a.attempt for a in shimmer] == [1, 2]
    log = next(s for s in report.steps if s.step == "render:shimmer")
    assert log.attempts == 2
    files = storage.list(f"{PREFIX}/6-render/shimmer/")
    # each attempt is claimed; task 0 failed in attempt 1, tasks 1-2 finished there and were not redone
    assert {f"{PREFIX}/6-render/shimmer/attempt-{n}.orchestrator.json" for n in (1, 2)} <= set(files)
    assert any("attempt-1.0/task-001/shimmer-chunk.mp4" in f for f in files)
    assert any("attempt-2.0/task-000/shimmer-chunk.mp4" in f for f in files)
    assert not any("attempt-2.0/task-001" in f for f in files)


def test_cancelled_attempt_is_not_retried_automatically_and_resume_starts_the_next(tmp_path: Path) -> None:
    """A person cancelled a render stage (capacity recovery, Dec 2026): the cancelled execution is terminal,
    nothing restarts it automatically, and their resume starts attempt 2 with the same task count, reusing
    the tasks that finished before the cancel."""
    from shree_jobs.runtime import MemoryEvents, MemoryStatus, TaskEnv, run_task
    from shree_orchestrator.jobs import execution_state

    wf, storage, jobs = flow(tmp_path)
    jobs.hold = True
    for _ in range(20):
        a = wf.advance(V, RUN)
        if a.step == "render:shimmer" and a.execution:
            break
        jobs.finish_all()
    assert a.step == "render:shimmer" and a.execution
    held = jobs._held.pop(a.execution)
    # task 1 finished before the cancel; tasks 0 and 2 were still queued
    run_task(held, jobs._work(held), storage=storage, status=MemoryStatus([RUN]), events=MemoryEvents(),
             task=TaskEnv(index=1, attempt=0, count=held.task_count))  # fmt: skip
    jobs.executions[a.execution] = execution_state({
        "taskCount": 3, "succeededCount": 1, "cancelledCount": 2, "runningCount": 0,
        "conditions": [{"type": "Completed", "state": "CONDITION_FAILED", "executionReason": "CANCELLED"}],
    })  # fmt: skip
    calls = len(jobs.calls)

    auto = wf.advance(V, RUN)  # a job event, the sweep or the laptop loop
    assert auto.outcome is Outcome.FAILED and auto.step == "render:shimmer"
    assert "cancelled" in (auto.detail or "") and "resume" in (auto.detail or "")
    assert len(jobs.calls) == calls  # nothing was started

    jobs.hold = False
    report = wf.run(V, RUN)  # the person's resume
    assert report.outcome is Outcome.AWAITING_APPROVAL
    shimmer = [c for c in jobs.calls if c.stage == "shimmer"]
    assert [(c.attempt, c.task_count) for c in shimmer] == [(1, 3), (2, 3)]
    files = storage.list(f"{PREFIX}/6-render/shimmer/")
    assert any("attempt-1.0/task-001/shimmer-chunk.mp4" in f for f in files)  # kept and reused
    assert not any("attempt-2.0/task-001" in f for f in files)  # not redone
    assert any("attempt-2.0/task-000/shimmer-chunk.mp4" in f for f in files)


def test_failure_stops_the_run_and_a_later_run_resumes_there(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    jobs = LocalJobs(storage, fail={(JobName.ASSETS, None): 2})
    wf, _, _ = flow(tmp_path, jobs=jobs, retries=1)
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.FAILED and report.failed_step == "assets"
    assert "failed" in (report.error or "")
    assert not storage.list(f"{PREFIX}/6-render/")  # nothing after the failure ran
    jobs.fail.clear()
    again = wf.run(V, RUN)
    assert again.outcome is Outcome.AWAITING_APPROVAL
    assert [a.attempt for a in jobs.calls if a.job is JobName.ASSETS] == [1, 2, 3]
    assert [s.status for s in again.steps[:3]] == ["done", "done", "done"]


def test_waits_for_decisions_then_continues(tmp_path: Path) -> None:
    source = StaticDecisions(None)
    wf, _, jobs = flow(tmp_path, decisions=source)
    first = wf.run(V, RUN)
    assert first.outcome is Outcome.WAITING and first.failed_step == "decisions"
    assert [a.job for a in jobs.calls] == [JobName.INTAKE, JobName.ANALYZE]
    source.decisions = demo_decisions()
    assert wf.run(V, RUN).outcome is Outcome.AWAITING_APPROVAL


def test_decisions_from_file_are_checked_and_never_replaced(tmp_path: Path) -> None:
    folder = tmp_path / "decisions"
    folder.mkdir()
    d = demo_decisions().model_copy(update={"videoId": "f" * 32})
    (folder / f"{V}.json").write_text(d.model_dump_json())
    wf, storage, _ = flow(tmp_path / "bucket", decisions=FileDecisions(folder))
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.FAILED and report.failed_step == "decisions"
    assert "not " + V in (report.error or "")
    assert next(s for s in report.steps if s.step == "decisions").status == "failed"
    assert wf.run(V, RUN).failed_step == "decisions"  # the same file fails the same way, nothing committed
    (folder / f"{V}.json").write_text(demo_decisions().model_dump_json())
    assert wf.run(V, RUN).outcome is Outcome.AWAITING_APPROVAL
    # a changed file later is refused, the committed decisions stay
    from shree_orchestrator.decisions import DecisionContext, DecisionError, commit

    other = demo_decisions().model_copy(update={"reading": "changed"})
    from shree_orchestrator.decisions import Decided

    with pytest.raises(DecisionError, match="already has different decisions"):
        commit(DecisionContext(V, RUN, PREFIX, storage), Decided(other, "x"), None)


def test_broll_must_be_in_the_library(tmp_path: Path) -> None:
    d = type(demo_decisions()).model_validate(
        {**demo_decisions().model_dump(),
         "broll": [{"phrase_start": 10, "sentence_end": 14, "emotion": "Love", "moment": "m",
                    "clip": "broll/Love/claude-two-hearts-joining.mp4", "clip_duration": 6.0}]}
    )  # fmt: skip
    wf, storage, _ = flow(tmp_path, decisions=StaticDecisions(d), library_prefix=LIB)
    report = wf.run(V, RUN)
    assert report.failed_step == "decisions" and "not in the library" in (report.error or "")
    storage.write_bytes(f"{LIB}/broll/Love/claude-two-hearts-joining.mp4", b"clip")
    assert wf.run(V, RUN).outcome is Outcome.AWAITING_APPROVAL


def test_a_failed_gate_blocks_render_and_is_recorded(tmp_path: Path) -> None:
    verdict = {"passed": False}
    wf, storage, jobs = flow(
        tmp_path,
        preflight=[
            ("rules", lambda v, r: GateResult(verdict["passed"], "B-roll over card")),
            ("cut", lambda v, r: GateResult(True, "ok")),
        ],
    )
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.FAILED and report.failed_step == "preflight"
    assert not [a for a in jobs.calls if a.job is JobName.RENDER]
    rec = json.loads(storage.read_bytes(f"{PREFIX}/gates/rules.attempt-1.json"))
    assert rec["passed"] is False and rec["summary"] == "B-roll over card"
    verdict["passed"] = True
    assert wf.run(V, RUN).outcome is Outcome.AWAITING_APPROVAL
    assert storage.stat(f"{PREFIX}/gates/rules.attempt-2.json") is not None


def test_spend_cap_stops_before_the_next_step(tmp_path: Path) -> None:
    wf, _, jobs = flow(tmp_path, max_cost_usd=0.10)
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.SPEND_CAP and report.failed_step == "decisions"
    assert [a.job for a in jobs.calls] == [JobName.INTAKE, JobName.ANALYZE]


def test_through_stops_after_that_step(tmp_path: Path) -> None:
    wf, _, _ = flow(tmp_path)
    report = wf.run(V, RUN, through="analysis")
    assert report.outcome is Outcome.STOPPED
    assert [s.step for s in report.steps if s.status == "done"] == ["intake", "analysis"]
    report = wf.run(V, RUN, through="render")
    assert report.outcome is Outcome.STOPPED
    assert [s.step for s in report.steps if s.status != "done"] == ["qc"]


def test_attempts_are_capped(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    jobs = LocalJobs(storage, fail={(JobName.INTAKE, None): 99})
    wf, _, _ = flow(tmp_path, jobs=jobs, retries=3)
    for _ in range(3):
        wf.run(V, RUN)
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.FAILED and "fork a new run" in (report.error or "")
    assert max(a.attempt for a in jobs.calls) == 10


def test_cloud_run_request_carries_the_job_args() -> None:
    from shree_contracts import JobArgs
    from shree_orchestrator.jobs import run_request

    args = JobArgs(job=JobName.RENDER, video_id=V, run_id=RUN, phase=Phase.RENDER, work_prefix=PREFIX,
                   attempt=2, task_count=8, stage="shimmer")  # fmt: skip
    url, body = run_request("jinni-editor-dev", "us-central1", args)
    assert url.endswith("/projects/jinni-editor-dev/locations/us-central1/jobs/render-job:run")
    env = body["overrides"]["containerOverrides"][0]["env"][0]
    assert env["name"] == "SHREE_JOB_ARGS" and JobArgs.model_validate_json(env["value"]) == args
    assert body["overrides"]["taskCount"] == 8


def test_demo_runs() -> None:
    from shree_orchestrator.__main__ import demo

    assert demo() == 0


# ---- parallel Whisper (#90) ------------------------------------------------------------------------


def test_whisper_across_tasks_before_the_analyze_run(tmp_path: Path) -> None:
    wf, _, jobs = flow(tmp_path, analyze_tasks=4)
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.AWAITING_APPROVAL
    assert [s.step for s in report.steps][:3] == ["intake", "analysis:whisper", "analysis"]
    assert [(a.job, a.stage, a.task_count) for a in jobs.calls][:3] == [
        (JobName.INTAKE, None, 1), (JobName.ANALYZE, "whisper", 4), (JobName.ANALYZE, None, 1),
    ]  # fmt: skip
    assert (JobName.RENDER, "shimmer", 3) in [
        (a.job, a.stage, a.task_count) for a in jobs.calls
    ]  # render unchanged
    assert report.cost_usd == pytest.approx(0.15)  # transcribe.so counted once, by the stage's task 0
    again = wf.run(V, RUN)
    assert again.cost_usd == pytest.approx(0.15) and {s.status for s in again.steps} == {"done"}


def test_a_run_already_analysed_is_never_sent_back_to_the_whisper_stage(tmp_path: Path) -> None:
    wf, _, jobs = flow(tmp_path)
    wf.run(V, RUN, through="analysis")  # analysed with one analyze task, then stopped
    n = len(jobs.calls)
    wf.analyze_tasks = 4  # switched on later
    report = wf.run(V, RUN)
    assert "analysis:whisper" not in [s.step for s in report.steps]
    assert all(a.stage != "whisper" for a in jobs.calls[n:])


def test_one_task_keeps_the_single_analyze_step(tmp_path: Path) -> None:
    wf, _, jobs = flow(tmp_path, analyze_tasks=1)
    report = wf.run(V, RUN)
    assert [s.step for s in report.steps][:3] == ["intake", "analysis", "decisions"]
    assert (JobName.ANALYZE, None, 1) in [(a.job, a.stage, a.task_count) for a in jobs.calls]


def test_a_failing_whisper_task_is_retried_without_redoing_the_others(tmp_path: Path) -> None:
    wf, storage, _ = flow(tmp_path, analyze_tasks=3)
    wf.jobs = LocalJobs(storage, fail={(JobName.ANALYZE, "whisper"): 1})
    report = wf.run(V, RUN)
    assert report.outcome is Outcome.AWAITING_APPROVAL
    whisper = [a for a in wf.jobs.calls if a.stage == "whisper"]
    assert [a.attempt for a in whisper] == [1, 2]


def test_spend_counts_failed_attempts(tmp_path: Path) -> None:
    """A failed attempt leaves no manifest; its spent-task record keeps it in the spend (and the cap)."""
    from shree_jobs.runtime import TaskEnv
    from shree_jobs.runtime.runner import spent_uri
    from shree_orchestrator.cost import failed_cost, total
    from shree_orchestrator.layout import manifest_uri, read_manifest, spent_records

    storage = LocalStorage(tmp_path)
    jobs = LocalJobs(storage, fail={(JobName.ANALYZE, None): 1})
    wf, _, _ = flow(tmp_path, jobs=jobs)
    wf.run(V, RUN, through="analysis")
    recs = spent_records(storage, PREFIX, Phase.ANALYSIS, None)
    assert len(recs) == 1 and recs[0]["job"] == "analyze"
    first = next(a for a in jobs.calls if a.job is JobName.ANALYZE)
    assert (
        storage.stat(spent_uri(first, TaskEnv(index=0, count=1, attempt=0))) is not None
    )  # same name as the runner's
    done = [
        m for ph in (Phase.INTAKE, Phase.ANALYSIS) if (m := read_manifest(storage, manifest_uri(PREFIX, ph)))
    ]
    assert wf.spent(V, RUN) == round(total(done).total_usd + failed_cost(recs).total_usd, 4)
