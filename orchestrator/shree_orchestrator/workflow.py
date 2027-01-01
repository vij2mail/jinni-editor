# ruff: noqa: E501
"""Phases 1-7 as code: one run of one recording, from the raw upload to a render waiting for approval.

    1-intake      intake-job                     verify the upload, proxy, audio
    2-analysis    analyze-job [whisper,] final   Whisper (chunks across N tasks first when analyze_tasks
                                                 > 1, #90) + transcribe.so + pauses -> words, sentences
    4-decisions   DecisionSource                 EditDecisions (LLM nodes M3-03..06; reviewed file for now)
    5-assets      assets-job                     plan, effects-plan, graphics, subtitles, B-roll package
    preflight     gates                          editing-rule checks + cut check, before any render spend
    6-render      render-job shimmer, [pro,] final   HQ_1080 chunks in parallel, final from the original
    7-qc          gates (qc-job, M2-06)          integrity, framing, colour, detail against the original
                  -> awaiting approval
    approval      ApprovalNode (M5-03, optional) the newest review of THIS render (reviews/): approve ->
                  delivery (M5-05: create-only copy to the output bucket, SHA-256 verified); reject ->
                  stops with the notes; reprocess -> a NEW run from the chosen phase (``approval.py``)

``advance`` never waits. It looks at the run, does the next thing that can be done now (start a job,
commit decisions, run a check) and returns. A job event, the sweep or the laptop runner calls it again.
``run`` (laptop) loops over ``advance`` and polls the job it started.

Rules:

- **Persistent state = the work bucket.** A step is done when its phase manifest exists (all task
  manifests for a parallel render stage). Every job start is claimed first, create-only, as
  ``<phase>/attempt-<n>.orchestrator.json``, then its execution is recorded as
  ``attempt-<n>.execution.json``. Firestore only mirrors this (``orchestrations/{run}``).
- **Never two executions of one step.** A step with a claimed attempt whose execution is still
  running (or is being started) is only watched. Two orchestrators racing for the same attempt number
  cannot both claim it, and the loser starts nothing. So duplicate events, the sweep and a laptop
  run at the same time never start a second render or transcription.
- **Retries.** When the latest attempt failed, the next is claimed under a new number (its own output
  folder). Automatic retries stop after ``1 + retries`` failures in a row; a manual resume allows one
  more round. Finished render tasks are skipped by the job; transcribe.so reuses its transcription.
  At most 10 attempts per phase (``JobArgs``).
- **Failure isolation.** A failure stops this run at that step; finished phases are kept; no other run
  is touched. Failed checks, invalid decisions and deterministic job failures (a recording that is not a
  Jinni recording, a wrong upload, an integrity mismatch: recorded by the job as
  ``attempt-<n>.failed-task-<i>.json``) are not retried automatically.
- **Spend cap.** Before a step the run's cost so far (``cost.py``: compute estimate from the manifests'
  task-seconds + paid APIs) is compared with ``max_cost_usd``; the run stops instead of spending past it.
- **Checks are never skipped.** A check step with no checks available here (the cloud flow, until
  qc-job #25 runs them) waits; render never starts without a passed preflight.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from shree_contracts import DeliveryRecord, JobArgs, JobName, Phase

from shree_orchestrator.cost import failed_cost, total
from shree_orchestrator.decisions import DecisionContext, DecisionError, DecisionSource, commit
from shree_orchestrator.jobs import ExecState, JobRunner, wait
from shree_orchestrator.layout import (
    MAX_ATTEMPT,
    Storage,
    claim_uri,
    claims,
    create_json,
    execution_uri,
    gate_uri,
    manifest_uri,
    permanent_failures,
    read_json,
    read_manifest,
    spent_records,
    stage_manifests,
)

if TYPE_CHECKING:
    from shree_orchestrator.approval import ApprovalNode

#: a claim with no recorded execution after this long is a start that crashed
STALE_CLAIM_S = 600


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
    parallel: bool = False  # runs as several tasks (analyze_tasks for analyze-job, else render_tasks)

    @property
    def label(self) -> str:
        return f"{self.name}:{self.stage}" if self.stage else self.name


INTAKE = Step("intake", Phase.INTAKE, Kind.JOB, JobName.INTAKE)
ANALYSIS = Step("analysis", Phase.ANALYSIS, Kind.JOB, JobName.ANALYZE)
#: Whisper chunks decoded across tasks before the analyze run, which then decodes nothing (#90)
WHISPER = Step("analysis", Phase.ANALYSIS, Kind.JOB, JobName.ANALYZE, "whisper", parallel=True)
DECISIONS = Step("decisions", Phase.DECISIONS, Kind.DECISIONS)
ASSETS = Step("assets", Phase.ASSETS, Kind.JOB, JobName.ASSETS)
PREFLIGHT = Step("preflight", Phase.ASSETS, Kind.GATE)
FINAL = Step("render", Phase.RENDER, Kind.JOB, JobName.RENDER)
QC = Step("qc", Phase.QC, Kind.GATE)
#: checks each gate step needs (laptop, or qc-job in the cloud)
GATE_NAMES = {"preflight": ("rules", "cut"), "qc": ("qc",)}
#: qc-job runs the checks in the cloud (#25): preflight stage before render, final stage after it
QC_PREFLIGHT = Step("preflight", Phase.QC, Kind.JOB, JobName.QC, "preflight")
QC_FINAL = Step("qc", Phase.QC, Kind.JOB, JobName.QC)
#: qc-job step, its report file, and how the report reads per gate name
CLOUD_CHECKS = {"preflight": (QC_PREFLIGHT, "preflight.json"), "qc": (QC_FINAL, "qc_report.json")}
#: a run retired on purpose (a smoke test, a superseded run): never advanced again
RETIRED = "retired.json"


def render_steps(storage: Storage, work_prefix: str) -> list[Step]:
    """shimmer, [pro,] final: pro only when the run's effects-plan has a grade or virtual cameras."""
    m = read_manifest(storage, manifest_uri(work_prefix, Phase.ASSETS))
    if m is None:
        raise RuntimeError("5-assets has no manifest")
    plan_uri = next(o.uri for o in m.outputs if o.uri.endswith("/effects-plan.json"))
    pro = json.loads(storage.read_bytes(plan_uri)).get("pro") or {}
    has_pro = (pro.get("camera") or {}).get("enabled") or (pro.get("grade") or {}).get("enabled")
    stages = ["shimmer", "pro"] if has_pro else ["shimmer"]
    return [
        *(Step("render", Phase.RENDER, Kind.JOB, JobName.RENDER, s, parallel=True) for s in stages),
        FINAL,
    ]


@dataclass(frozen=True)
class GateResult:
    passed: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)


Gate = Callable[[str, str], GateResult]  # (video_id, run_id) -> result


class Outcome(StrEnum):
    STARTED = "started"  # a job execution was started by this call
    RUNNING = "running"  # a job execution is in flight (or being started); nothing to do now
    AWAITING_APPROVAL = "awaiting_approval"  # rendered and QC passed (M5 takes over)
    STOPPED = "stopped"  # reached the requested last step
    WAITING = "waiting"  # decisions or checks are not available here yet
    FAILED = "failed"
    SPEND_CAP = "spend_cap"
    RETIRED = "retired"  # retired on purpose; nothing is ever started for it again
    APPROVED = "approved"  # approved; delivery not finished yet (a transient error: the sweep retries)
    DELIVERED = "delivered"  # the approved render is in the output bucket, SHA-256 verified
    REJECTED = "rejected"  # the reviewer rejected this render (notes in detail); nothing more happens
    REPROCESSED = "reprocessed"  # a NEW run continues from the chosen phase (detail names it)


#: outcomes that are not a failure of the run
SETTLED = (Outcome.AWAITING_APPROVAL, Outcome.STOPPED, Outcome.APPROVED, Outcome.DELIVERED,
           Outcome.REJECTED, Outcome.REPROCESSED)  # fmt: skip


@dataclass(frozen=True)
class Advance:
    outcome: Outcome
    step: str | None = None
    attempt: int | None = None
    execution: str | None = None
    detail: str | None = None
    cost_usd: float = 0.0
    delivery: DeliveryRecord | None = None  # set when delivered

    @property
    def in_flight(self) -> bool:
        return self.outcome in (Outcome.STARTED, Outcome.RUNNING)


@dataclass
class StepLog:
    step: str
    status: str  # done | running | failed | waiting | pending
    attempts: int = 0
    seconds: float = 0.0
    cost_usd: float = 0.0  # compute_usd + api_usd
    detail: str = ""
    compute_usd: float = 0.0
    api_usd: float = 0.0


@dataclass
class RunReport:
    video_id: str
    run_id: str
    outcome: Outcome
    steps: list[StepLog] = field(default_factory=list)
    failed_step: str | None = None
    error: str | None = None

    @property
    def cost_usd(self) -> float:
        return round(sum(s.cost_usd for s in self.steps), 4)

    @property
    def compute_usd(self) -> float:
        return round(sum(s.compute_usd for s in self.steps), 4)

    @property
    def api_usd(self) -> float:
        return round(sum(s.api_usd for s in self.steps), 4)

    def to_dict(self) -> dict[str, Any]:
        return {"video_id": self.video_id, "run_id": self.run_id, "outcome": self.outcome.value,
                "failed_step": self.failed_step, "error": self.error, "cost_usd": self.cost_usd,
                "compute_usd": self.compute_usd, "api_usd": self.api_usd,
                "steps": [s.__dict__ for s in self.steps]}  # fmt: skip


def _now() -> datetime:
    return datetime.now(UTC)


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
    render_tasks: int = 8
    analyze_tasks: int = 1  # > 1: Whisper across that many tasks first (#90); 1 = one analyze task
    retries: int = 1  # automatic extra attempts per job step
    max_cost_usd: float | None = None
    cloud_checks: bool = False  # run unavailable checks as qc-job (preflight stage, final stage)
    #: the final approval node (M5-03) + delivery (M5-05); None = stop at awaiting approval (laptop)
    approval: ApprovalNode | None = None
    log: Callable[[str], None] = print
    now: Callable[[], datetime] = _now

    def work_prefix(self, video: str, run: str) -> str:
        return f"{self.work_bucket}/{video}/{run}"

    # ---- state -------------------------------------------------------------------------------
    def steps(self, video: str, run: str) -> list[Step]:
        """The run's steps; render stages are known once 5-assets exists."""
        try:
            render = render_steps(self.storage, self.work_prefix(video, run))
        except RuntimeError:
            render = [FINAL]
        return [INTAKE, *self._analysis_steps(video, run), DECISIONS, ASSETS, PREFLIGHT, *render, QC]

    def _analysis_steps(self, video: str, run: str) -> list[Step]:
        """[whisper,] analysis. The whisper stage only for a run not analysed yet (a finished run is never
        sent back to it), and always once it has been started (its tasks count in the run's cost)."""
        prefix = self.work_prefix(video, run)
        started = bool(claims(self.storage, prefix, Phase.ANALYSIS, WHISPER.stage))
        analysed = self.storage.stat(manifest_uri(prefix, Phase.ANALYSIS)) is not None
        return [WHISPER, ANALYSIS] if started or (self.analyze_tasks > 1 and not analysed) else [ANALYSIS]

    def _task_count(self, step: Step) -> int:
        if not step.parallel:
            return 1
        return self.analyze_tasks if step.job is JobName.ANALYZE else self.render_tasks

    def _gates(self, step: Step) -> dict[str, Gate]:
        return dict(self.preflight if step is PREFLIGHT else self.qc)

    def _gate_passed(self, prefix: str, name: str) -> bool:
        return any(
            json.loads(self.storage.read_bytes(u)).get("passed") is True
            for u in self.storage.list(f"{prefix}/gates/{name}.attempt-")
        )

    def is_done(self, step: Step, video: str, run: str) -> bool:
        prefix = self.work_prefix(video, run)
        if step.kind is Kind.GATE:  # every required check passed, wherever it ran
            return all(self._gate_passed(prefix, n) for n in GATE_NAMES[step.name])
        if step.stage:
            return bool(stage_manifests(self.storage, prefix, step.phase, step.stage))
        return self.storage.stat(manifest_uri(prefix, step.phase)) is not None

    def _manifests(self, step: Step, prefix: str) -> list[Any]:
        if step.kind is Kind.GATE:
            return []
        if step.stage:
            return stage_manifests(self.storage, prefix, step.phase, step.stage)
        m = read_manifest(self.storage, manifest_uri(prefix, step.phase))
        return [m] if m else []

    def spent(self, video: str, run: str) -> float:
        """Estimated compute + paid APIs of everything this run has done so far (``cost.py``)."""
        prefix = self.work_prefix(video, run)
        steps = self.steps(video, run)
        done = total([m for s in steps for m in self._manifests(s, prefix)])
        failed = failed_cost([r for s in steps if s.kind is Kind.JOB
                              for r in spent_records(self.storage, prefix, s.phase, s.stage)])  # fmt: skip
        return round(done.total_usd + failed.total_usd, 4)

    # ---- advancing ----------------------------------------------------------------------------
    def advance(self, video: str, run: str, *, manual: bool = False, through: str | None = None) -> Advance:
        """Do the next thing that can be done now for this run and return what happened."""
        prefix = self.work_prefix(video, run)
        retired = read_json(self.storage, f"{prefix}/{RETIRED}")
        if retired is not None:
            return Advance(Outcome.RETIRED, detail=str(retired.get("reason", "")))
        a = self._advance_steps(video, run, prefix, manual, through)
        if (
            self.approval is not None
            and a.outcome is Outcome.FAILED
            and a.step not in ("approval", "delivery")
        ):
            # a failed or held run: a reviewer's reprocess (a NEW run) may move on from here (#42)
            return self.approval.after_failure(self, video, run, a)
        return a

    def _advance_steps(self, video: str, run: str, prefix: str, manual: bool, through: str | None) -> Advance:
        i = 0
        while True:
            steps = self.steps(video, run)  # recomputed: render stages appear once assets exist
            if i >= len(steps):
                if self.approval is None:
                    return Advance(Outcome.AWAITING_APPROVAL, cost_usd=self.spent(video, run))
                return self.approval.advance(self, video, run)
            step = steps[i]
            i += 1
            if not self.is_done(step, video, run):
                spent = self.spent(video, run)
                if self.max_cost_usd is not None and spent >= self.max_cost_usd:
                    detail = f"recorded spend ${spent:.2f} >= cap ${self.max_cost_usd:.2f}"
                    return Advance(Outcome.SPEND_CAP, step.label, detail=detail, cost_usd=spent)
                if step.kind is Kind.JOB:
                    a = self._advance_job(step, video, run, prefix, manual)
                elif step.kind is Kind.DECISIONS:
                    a = self._advance_decisions(video, run, prefix)
                else:
                    a = self._advance_gate(step, video, run, prefix)
                if a is not None:
                    return a
            if through is not None and step.name == through and step.stage is None:
                return Advance(Outcome.STOPPED, step.label, cost_usd=self.spent(video, run))

    def _claim(self, step: Step, prefix: str, n: int) -> dict[str, Any]:
        return read_json(self.storage, claim_uri(prefix, step.phase, step.stage, n)) or {}

    def _advance_job(self, step: Step, video: str, run: str, prefix: str, manual: bool) -> Advance | None:
        ns = claims(self.storage, prefix, step.phase, step.stage)
        n = ns[-1] if ns else 0
        if (
            n
            and not manual
            and (failed := permanent_failures(self.storage, prefix, step.phase, step.stage, n))
        ):
            # deterministic (invalid media, wrong upload, integrity): the same input fails the same way, so
            # no automatic retry; a person's resume may still try again
            ex = read_json(self.storage, execution_uri(prefix, step.phase, step.stage, n)) or {}
            return Advance(Outcome.FAILED, step.label, n, ex.get("execution"),
                           f"permanent failure, not retried: {failed[0].get('error')}")  # fmt: skip
        if n:
            ex = read_json(self.storage, execution_uri(prefix, step.phase, step.stage, n))
            if ex is None:
                at = self._claim(step, prefix, n).get("at")
                age = (self.now() - datetime.fromisoformat(at)).total_seconds() if at else 1e9
                if age < STALE_CLAIM_S:
                    return Advance(Outcome.RUNNING, step.label, n, detail="being started")
                error = f"attempt {n} was claimed {age:.0f} s ago but never started"
            elif ex.get("execution") is None:
                error = str(ex.get("error") or "could not start")
            else:
                st: ExecState = self.jobs.status(ex["execution"])
                if not st.done:
                    return Advance(Outcome.RUNNING, step.label, n, ex["execution"])
                if st.ok and self.is_done(step, video, run):
                    return None  # finished between the two checks
                if st.cancelled and not manual:
                    # a person stopped it (e.g. to free capacity): never restarted by a job event, the sweep
                    # or the laptop loop; their resume starts the next attempt (finished tasks are skipped)
                    return Advance(Outcome.FAILED, step.label, n, ex["execution"],
                                   f"attempt {n} was cancelled ({st.error}); not retried automatically, "
                                   "resume the run to start a new attempt")  # fmt: skip
                error = st.error or "finished but left no complete manifest"
            # the latest attempt failed: one more automatic attempt, or stop
            round_start = next(
                (k for k in reversed(ns) if self._claim(step, prefix, k).get("trigger") == "manual"), 1
            )
            tried = len([k for k in ns if k >= round_start])
            if not manual and tried >= 1 + self.retries:
                return Advance(Outcome.FAILED, step.label, n, (ex or {}).get("execution"),
                               f"{tried} attempt(s) failed; last: {error}")  # fmt: skip
            self.log(f"{step.label}: attempt {n} failed: {error}")
        return self._start(step, video, run, prefix, n + 1, manual)

    def _start(self, step: Step, video: str, run: str, prefix: str, n: int, manual: bool) -> Advance:
        assert step.job is not None
        if n > MAX_ATTEMPT:
            return Advance(
                Outcome.FAILED, step.label, n - 1, detail=f"used all {MAX_ATTEMPT} attempts; fork a new run"
            )
        claim = {"step": step.label, "attempt": n, "trigger": "manual" if manual else "auto",
                 "at": self.now().isoformat()}  # fmt: skip
        if not create_json(self.storage, claim_uri(prefix, step.phase, step.stage, n), claim):
            return Advance(Outcome.RUNNING, step.label, n, detail="claimed by another orchestrator")
        extra = (
            {"manifest_uri": f"{self.raw_bucket}/{video}/manifest.json"} if step.job is JobName.INTAKE else {}
        )
        args = JobArgs(
            job=step.job, video_id=video, run_id=run, phase=step.phase, work_prefix=prefix, attempt=n,
            task_count=self._task_count(step), stage=step.stage, **extra,
        )  # fmt: skip
        ex_uri = execution_uri(prefix, step.phase, step.stage, n)
        record: dict[str, Any] = {"at": self.now().isoformat(), "task_count": args.task_count}
        try:
            execution = self.jobs.start(args)
        except Exception as e:  # recorded, so the next advance retries at once instead of after STALE
            create_json(
                self.storage,
                ex_uri,
                {**record, "execution": None, "error": f"{type(e).__name__}: {e}"[:2000]},
            )
            return Advance(Outcome.RUNNING, step.label, n, detail=f"start failed: {e}")
        create_json(self.storage, ex_uri, {**record, "execution": execution})
        self.log(
            f"{step.label}: started {execution.rsplit('/', 1)[-1]} (attempt {n}, {args.task_count} task(s))"
        )
        return Advance(Outcome.STARTED, step.label, n, execution)

    def _advance_decisions(self, video: str, run: str, prefix: str) -> Advance | None:
        ctx = DecisionContext(video, run, prefix, self.storage)
        decided = self.decisions.decide(ctx)
        if decided is None:
            detail = f"no decisions for this video yet (LLM nodes M3-03..06; until then scripts/dev/decisions/{video}.json)"
            return Advance(Outcome.WAITING, "decisions", detail=detail)
        try:
            commit(ctx, decided, self.library_prefix)
        except DecisionError as e:
            return Advance(Outcome.FAILED, "decisions", detail=str(e))
        self.log(f"decisions: committed from {decided.source}")
        for note in decided.notes:  # e.g. the card-drawing status (overlays off while unverified)
            self.log(f"decisions: {note}"[:1000])
        return None

    def _advance_gate(self, step: Step, video: str, run: str, prefix: str) -> Advance | None:
        gates = self._gates(step)
        missing = [n for n in GATE_NAMES[step.name] if not self._gate_passed(prefix, n)]
        unavailable = [n for n in missing if n not in gates]
        if unavailable and self.cloud_checks:
            return self._cloud_check(step, video, run, prefix)
        if unavailable:
            detail = f"checks {', '.join(unavailable)} are not available here (laptop: orchestrate.py resume; cloud: qc-job #25)"
            return Advance(Outcome.WAITING, step.label, detail=detail)
        failed = []
        for name in missing:
            result = gates[name](video, run)
            attempt = 1 + len(self.storage.list(f"{prefix}/gates/{name}.attempt-"))
            record = {"gate": name, "passed": result.passed, "summary": result.summary, "details": result.details,
                      "at": self.now().isoformat()}  # fmt: skip
            create_json(self.storage, gate_uri(prefix, name, attempt), record)
            self.log(f"{step.label}/{name}: {'PASS' if result.passed else 'FAIL'} {result.summary}")
            if not result.passed:
                failed.append(f"{name}: {result.summary}")
        return Advance(Outcome.FAILED, step.label, detail="; ".join(failed)) if failed else None

    def _cloud_check(self, step: Step, video: str, run: str, prefix: str) -> Advance | None:
        """qc-job: start it (claimed like any job, never twice), then turn its report into gate records.
        A FAIL is recorded once and stops the run: no retry, nothing after it runs."""
        job_step, report_name = CLOUD_CHECKS[step.name]
        done = self._manifests(job_step, prefix)
        if not done:
            a = self._advance_job(job_step, video, run, prefix, manual=False)
            return a if a is not None else self._cloud_check(step, video, run, prefix)
        reports = {o.uri.rsplit("/", 1)[-1]: o.uri for o in done[0].outputs}
        report = json.loads(self.storage.read_bytes(reports[report_name]))
        results = report.get("checks") if step is PREFLIGHT else {"qc": report.get("result")}
        failed = []
        for name in GATE_NAMES[step.name]:
            if self._gate_passed(prefix, name):
                continue
            result = (results or {}).get(name) or "FAIL"
            passed = result in ("PASS", "WARN")
            detail_uri = reports.get(f"{name}.json") or reports.get(report_name)
            recorded = [u for u in self.storage.list(f"{prefix}/gates/{name}.attempt-")
                        if json.loads(self.storage.read_bytes(u)).get("by") == "qc-job"]  # fmt: skip
            if not recorded:
                attempt = 1 + len(self.storage.list(f"{prefix}/gates/{name}.attempt-"))
                record = {"gate": name, "passed": passed, "summary": f"qc-job {step.name}: {result}",
                          "details": {"report": detail_uri, "failed": (report.get("failed") or {}).get(name, [])},
                          "at": self.now().isoformat(), "by": "qc-job"}  # fmt: skip
                create_json(self.storage, gate_uri(prefix, name, attempt), record)
            if not passed:
                failed.append(f"{name}: {result} (see {detail_uri})")
        return Advance(Outcome.FAILED, step.label, detail="; ".join(failed)) if failed else None

    def retire(self, video: str, run: str, reason: str) -> bool:
        """Retire a run on purpose (create-only marker; nothing is deleted). False if it already was."""
        return create_json(self.storage, f"{self.work_prefix(video, run)}/{RETIRED}",
                           {"reason": reason, "at": self.now().isoformat()})  # fmt: skip

    # ---- laptop: loop until the run stops ------------------------------------------------------
    def run(
        self, video: str, run: str, *, through: str | None = None, poll_s: float = 20.0,
        wait_max_s: float = 2 * 3600, sleep: Callable[[float], None] = time.sleep,
    ) -> RunReport:  # fmt: skip
        """Advance until the run stops, waiting for each job it starts (or finds running)."""
        manual = True  # this call is a person's resume: it may start one more round of attempts
        while True:
            a = self.advance(video, run, manual=manual, through=through)
            manual = False
            if not a.in_flight:
                return self.report(video, run, a)
            if a.execution:
                wait(self.jobs, a.execution, poll_s=poll_s, wait_max_s=wait_max_s, sleep=sleep)
            else:
                sleep(poll_s)

    def report(self, video: str, run: str, last: Advance) -> RunReport:
        prefix = self.work_prefix(video, run)
        rep = RunReport(video, run, last.outcome)
        if last.outcome not in SETTLED:
            rep.failed_step, rep.error = last.step, last.detail
        for step in self.steps(video, run):
            ms = self._manifests(step, prefix)
            tries = len(claims(self.storage, prefix, step.phase, step.stage)) if step.kind is Kind.JOB else 0
            mine = step.label == last.step
            if self.is_done(step, video, run):
                status = "done"
            elif mine:
                status = {Outcome.FAILED: "failed", Outcome.WAITING: "waiting"}.get(last.outcome, "running")
            else:
                status = "pending"
            c = total(ms)
            rep.steps.append(StepLog(step.label, status, tries, round(c.seconds, 1), round(c.total_usd, 4),
                                     (last.detail or "") if mine else "", round(c.compute_usd, 4),
                                     round(c.api_usd, 4)))  # fmt: skip
        return rep
