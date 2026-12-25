"""Phases 1-7 as code: one run of one recording, from the raw upload to a render waiting for approval.

    1-intake      intake-job                    verify the upload, proxy, audio
    2-analysis    analyze-job                   Whisper + transcribe.so + pauses -> words, sentences, sections
    3/4-decisions DecisionSource                EditDecisions (LLM nodes M3-03..06; reviewed file until then)
    5-assets      assets-job                    plan, effects-plan, graphics, subtitles, B-roll package
    preflight     gate                          editing-rule checks + cut check, before any render spend
    6-render      render-job shimmer, [pro,] final   HQ_1080 chunks in parallel, final from the original
    7-qc          gate (qc-job, M2-06)          integrity, framing, colour, detail against the original
                  -> awaiting approval (M5)

Rules the engine keeps:

- **The manifests are the state.** A step is done when its phase manifest (or every task manifest of
  a parallel stage) exists. Re-running a run resumes at the first unfinished step; nothing finished
  is repeated or overwritten. Firestore ``runs/{run}`` mirrors it for people (M5 review UI).
- **Retries** get a new orchestrator attempt number (``JobArgs.attempt``), so a retry writes into its
  own folder; inside a parallel stage, tasks that already finished are skipped by the job itself.
- **Failure isolation.** A failure stops this run at that step with the error recorded; finished
  phases are kept for the resume, and no other run is touched. Gates and invalid decisions are never
  retried (they would fail the same way).
- **Spend cap.** Before each step the run's spend so far (from the manifests) is checked against
  ``max_cost_usd``; the run stops instead of spending past it.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from shree_contracts import JobArgs, JobName, JobStatus, Phase

from shree_orchestrator.decisions import DecisionContext, DecisionError, DecisionSource, commit
from shree_orchestrator.jobs import JobRunner
from shree_orchestrator.layout import (
    MAX_ATTEMPT,
    Storage,
    claim_attempt,
    gate_uri,
    manifest_uri,
    read_manifest,
    stage_manifests,
)


class Kind(StrEnum):
    JOB = "job"
    DECISIONS = "decisions"
    GATE = "gate"


@dataclass(frozen=True)
class Step:
    name: str
    phase: Phase
    kind: Kind
    job: JobName | None = None
    stage: str | None = None
    parallel: bool = False  # runs as the run's render task count

    @property
    def label(self) -> str:
        return f"{self.name}:{self.stage}" if self.stage else self.name


INTAKE = Step("intake", Phase.INTAKE, Kind.JOB, JobName.INTAKE)
ANALYSIS = Step("analysis", Phase.ANALYSIS, Kind.JOB, JobName.ANALYZE)
DECISIONS = Step("decisions", Phase.DECISIONS, Kind.DECISIONS)
ASSETS = Step("assets", Phase.ASSETS, Kind.JOB, JobName.ASSETS)
PREFLIGHT = Step("preflight", Phase.ASSETS, Kind.GATE)
QC = Step("qc", Phase.QC, Kind.GATE)


def render_steps(storage: Storage, work_prefix: str) -> list[Step]:
    """shimmer, [pro,] final: pro only when the run's effects-plan has a grade or virtual cameras."""
    m = read_manifest(storage, manifest_uri(work_prefix, Phase.ASSETS))
    if m is None:
        raise RuntimeError("5-assets has no manifest")
    plan_uri = next(o.uri for o in m.outputs if o.uri.endswith("/effects-plan.json"))
    pro = json.loads(storage.read_bytes(plan_uri)).get("pro") or {}
    has_pro = (pro.get("camera") or {}).get("enabled") or (pro.get("grade") or {}).get("enabled")
    stages = ["shimmer", "pro"] if has_pro else ["shimmer"]
    render = [Step("render", Phase.RENDER, Kind.JOB, JobName.RENDER, s, parallel=True) for s in stages]
    return [*render, Step("render", Phase.RENDER, Kind.JOB, JobName.RENDER)]


@dataclass(frozen=True)
class GateResult:
    passed: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


Gate = Callable[[str, str], GateResult]  # (video_id, run_id) -> result


class Recorder(Protocol):
    """``shree_jobs.runtime.status.StatusStore``: Firestore ``runs/{run}.phases`` for people to read."""

    def start(self, run_id: str, phase: Phase, at: datetime) -> None: ...

    def finish(self, run_id: str, phase: Phase, status: JobStatus, at: datetime, cost_usd: float) -> None: ...


class Outcome(StrEnum):
    AWAITING_APPROVAL = "awaiting_approval"  # rendered and QC passed (M5 takes over)
    STOPPED = "stopped"  # reached the requested last step
    WAITING = "waiting"  # decisions not available yet
    FAILED = "failed"
    SPEND_CAP = "spend_cap"


@dataclass
class StepLog:
    step: str
    status: str  # done (already finished) | ran | failed | waiting | skipped-cap
    attempts: int = 0
    seconds: float = 0.0
    cost_usd: float = 0.0
    detail: str = ""


@dataclass
class RunReport:
    video_id: str
    run_id: str
    outcome: Outcome = Outcome.FAILED
    steps: list[StepLog] = field(default_factory=list)
    failed_step: str | None = None
    error: str | None = None

    @property
    def cost_usd(self) -> float:
        return round(sum(s.cost_usd for s in self.steps), 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "run_id": self.run_id,
            "outcome": self.outcome.value,
            "failed_step": self.failed_step,
            "error": self.error,
            "cost_usd": self.cost_usd,
            "steps": [s.__dict__ for s in self.steps],
        }


class StepError(RuntimeError):
    def __init__(self, message: str, *, retry: bool = True) -> None:
        super().__init__(message)
        self.retry = retry


@dataclass
class Workflow:
    storage: Storage
    jobs: JobRunner
    decisions: DecisionSource
    work_bucket: str  # gs://<project>-shree-work
    raw_bucket: str  # gs://<project>-shree-raw
    library_prefix: str | None = None  # every B-roll clip must exist here
    preflight: list[tuple[str, Gate]] = field(default_factory=list)
    qc: list[tuple[str, Gate]] = field(default_factory=list)
    recorder: Recorder | None = None
    render_tasks: int = 8
    retries: int = 1  # extra attempts per job step
    max_cost_usd: float | None = None
    log: Callable[[str], None] = print

    def work_prefix(self, video: str, run: str) -> str:
        return f"{self.work_bucket}/{video}/{run}"

    # ---- state -------------------------------------------------------------------------------
    def is_done(self, step: Step, video: str, run: str) -> bool:
        prefix = self.work_prefix(video, run)
        if step.kind is Kind.GATE:
            return all(self._gate_passed(prefix, name) for name, _ in self._gates(step))
        if step.stage:
            return bool(stage_manifests(self.storage, prefix, step.phase, step.stage))
        return self.storage.stat(manifest_uri(prefix, step.phase)) is not None

    def _gates(self, step: Step) -> list[tuple[str, Gate]]:
        return self.preflight if step is PREFLIGHT else self.qc

    def _gate_passed(self, prefix: str, name: str) -> bool:
        return any(
            json.loads(self.storage.read_bytes(u)).get("passed") is True
            for u in self.storage.list(f"{prefix}/gates/{name}.attempt-")
        )

    def spent(self, step: Step, video: str, run: str) -> float:
        """Recorded spend of a finished step (manifest cost_usd: transcribe.so, Gemini, ...)."""
        prefix = self.work_prefix(video, run)
        if step.kind is Kind.GATE:
            return 0.0
        if step.stage:
            return sum(m.cost_usd for m in stage_manifests(self.storage, prefix, step.phase, step.stage))
        m = read_manifest(self.storage, manifest_uri(prefix, step.phase))
        return m.cost_usd if m else 0.0

    def steps(self, video: str, run: str) -> list[Step]:
        """The run's steps; render stages are known once 5-assets exists."""
        head = [INTAKE, ANALYSIS, DECISIONS, ASSETS, PREFLIGHT]
        try:
            render = render_steps(self.storage, self.work_prefix(video, run))
        except RuntimeError:
            render = [Step("render", Phase.RENDER, Kind.JOB, JobName.RENDER)]
        return [*head, *render, QC]

    # ---- running ------------------------------------------------------------------------------
    def run(self, video: str, run: str, *, through: str | None = None) -> RunReport:
        """Run (or resume) the run up to and including the step named ``through`` (default: all)."""
        report = RunReport(video, run)
        i = 0
        while True:
            steps = self.steps(video, run)  # recomputed: render stages appear after assets
            if i >= len(steps):
                report.outcome = Outcome.AWAITING_APPROVAL
                return report
            step = steps[i]
            i += 1
            if self.is_done(step, video, run):
                note = "no checks configured" if step.kind is Kind.GATE and not self._gates(step) else ""
                report.steps.append(
                    StepLog(step.label, "done", cost_usd=self.spent(step, video, run), detail=note)
                )
            else:
                if self.max_cost_usd is not None and report.cost_usd >= self.max_cost_usd:
                    report.steps.append(StepLog(step.label, "skipped-cap"))
                    report.outcome, report.failed_step = Outcome.SPEND_CAP, step.label
                    report.error = f"spent ${report.cost_usd:.2f} >= cap ${self.max_cost_usd:.2f}"
                    self.log(f"{step.label}: not started, {report.error}")
                    return report
                entry = self._run_step(step, video, run)
                report.steps.append(entry)
                if entry.status == "waiting":
                    report.outcome, report.failed_step = Outcome.WAITING, step.label
                    report.error = entry.detail
                    return report
                if entry.status == "failed":
                    report.outcome, report.failed_step, report.error = (
                        Outcome.FAILED,
                        step.label,
                        entry.detail,
                    )
                    return report
            if through is not None and step.name == through and step.stage is None:
                report.outcome = Outcome.STOPPED
                return report

    def _run_step(self, step: Step, video: str, run: str) -> StepLog:
        started = time.monotonic()
        # single-task jobs record their own phase; the orchestrator records the rest (not preflight)
        owned = (
            step.kind is Kind.DECISIONS or step is QC or (step.kind is Kind.JOB and step.stage is not None)
        )
        if self.recorder and owned:
            self.recorder.start(run, step.phase, datetime.now(UTC))
        attempts, error = 0, ""
        limit = 1 + (self.retries if step.kind is Kind.JOB else 0)
        while attempts < limit:
            attempts += 1
            try:
                if step.kind is Kind.JOB:
                    self._job(step, video, run)
                elif step.kind is Kind.DECISIONS:
                    if not self._decide(video, run):
                        return StepLog(step.label, "waiting", attempts, detail=(
                            "no decisions for this video yet (LLM nodes M3-03..06; until then "
                            f"scripts/dev/decisions/{video}.json)"))  # fmt: skip
                else:
                    self._gate(step, video, run)
                error = ""
                break
            except StepError as e:
                error = str(e)
                self.log(f"{step.label}: attempt {attempts} failed: {error}")
                if not e.retry:
                    break
            except Exception as e:  # failure isolation: any error stops this run at this step only
                error = f"{type(e).__name__}: {e}"
                self.log(f"{step.label}: attempt {attempts} failed: {error}")
                if step.kind is not Kind.JOB:
                    break
        seconds = round(time.monotonic() - started, 1)
        cost = 0.0 if error else self.spent(step, video, run)
        if self.recorder and owned:
            status = JobStatus.FAILED if error else JobStatus.SUCCEEDED
            self.recorder.finish(run, step.phase, status, datetime.now(UTC), cost)
        if error:
            return StepLog(step.label, "failed", attempts, seconds, 0.0, error)
        self.log(f"{step.label}: done in {seconds:.0f} s" + (f" (${cost:.2f})" if cost else ""))
        return StepLog(step.label, "ran", attempts, seconds, cost)

    def _job(self, step: Step, video: str, run: str) -> None:
        assert step.job is not None
        prefix = self.work_prefix(video, run)
        claim = json.dumps({"step": step.label, "at": datetime.now(UTC).isoformat()}).encode()
        attempt = claim_attempt(self.storage, prefix, step.phase, step.stage, claim)
        if attempt > MAX_ATTEMPT:
            raise StepError(f"{step.label} used all {MAX_ATTEMPT} attempts; fork a new run", retry=False)
        extra = (
            {"manifest_uri": f"{self.raw_bucket}/{video}/manifest.json"} if step.job is JobName.INTAKE else {}
        )
        args = JobArgs(
            job=step.job, video_id=video, run_id=run, phase=step.phase, work_prefix=prefix,
            attempt=attempt, task_count=self.render_tasks if step.parallel else 1, stage=step.stage, **extra,
        )  # fmt: skip
        self.log(
            f"{step.label}: starting {step.job.value}-job (attempt {attempt}, {args.task_count} task(s))"
        )
        result = self.jobs.run(args)
        if not result.ok:
            raise StepError(f"{result.execution or step.job.value + '-job'}: {result.error}")
        if not self.is_done(step, video, run):
            raise StepError(f"{result.execution} finished but left no complete manifest", retry=True)

    def _decide(self, video: str, run: str) -> bool:
        ctx = DecisionContext(video, run, self.work_prefix(video, run), self.storage)
        decided = self.decisions.decide(ctx)
        if decided is None:
            return False
        try:
            commit(ctx, decided, self.library_prefix)
        except DecisionError as e:
            raise StepError(str(e), retry=False) from e
        self.log(f"decisions: committed from {decided.source}")
        return True

    def _gate(self, step: Step, video: str, run: str) -> None:
        prefix = self.work_prefix(video, run)
        failed = []
        for name, gate in self._gates(step):
            if self._gate_passed(prefix, name):
                continue
            result = gate(video, run)
            attempt = 1 + len(self.storage.list(f"{prefix}/gates/{name}.attempt-"))
            record = {"gate": name, "passed": result.passed, "summary": result.summary,
                      "details": result.details, "at": datetime.now(UTC).isoformat()}  # fmt: skip
            self.storage.write_bytes(gate_uri(prefix, name, attempt), json.dumps(record, indent=2).encode(),
                                     "application/json")  # fmt: skip
            self.log(f"{step.label}/{name}: {'PASS' if result.passed else 'FAIL'} {result.summary}")
            if not result.passed:
                failed.append(f"{name}: {result.summary}")
        if failed:
            raise StepError("; ".join(failed), retry=False)
