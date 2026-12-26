"""Starting the existing Cloud Run Jobs (intake, analyze, assets, render, qc) and reading their state.

The jobs are the tested editing engine; the orchestrator only passes them JobArgs (as the
``SHREE_JOB_ARGS`` environment override) and reads their manifests.

``start`` returns at once with the execution's resource name; ``status`` reads it. The event-driven
flow never waits: a job event (or the sweep) makes the orchestrator look again. ``wait`` is for the
laptop runner, which polls.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from shree_contracts import JobArgs

RUN_API = "https://run.googleapis.com/v2"


@dataclass(frozen=True)
class ExecState:
    done: bool
    ok: bool = False
    error: str | None = None
    succeeded: int = 0
    failed: int = 0
    #: ended by a person's cancel (or deletion): terminal, and never retried automatically
    cancelled: bool = False


class JobRunner(Protocol):
    def start(self, args: JobArgs) -> str:
        """Start one execution of ``<args.job>-job`` with ``args.task_count`` tasks; its resource name.
        Raises when the execution could not be started."""
        ...

    def status(self, execution: str) -> ExecState: ...


def wait(
    jobs: JobRunner, execution: str, *, poll_s: float, wait_max_s: float, sleep: Callable[[float], None]
) -> ExecState:
    waited = 0.0
    while not (st := jobs.status(execution)).done:
        if waited > wait_max_s:
            return ExecState(False, error=f"still running after {waited:.0f} s")
        sleep(poll_s)
        waited += poll_s
    return st


def run_request(project: str, region: str, args: JobArgs) -> tuple[str, dict[str, Any]]:
    """(URL, body) of the Cloud Run Admin API ``jobs:run`` call for this execution."""
    url = f"{RUN_API}/projects/{project}/locations/{region}/jobs/{args.job.value}-job:run"
    body: dict[str, Any] = {
        "overrides": {
            "containerOverrides": [{"env": [{"name": "SHREE_JOB_ARGS", "value": args.model_dump_json()}]}]
        }
    }
    if args.task_count != 1:
        body["overrides"]["taskCount"] = args.task_count
    return url, body


#: Condition.executionReason values that end an execution by a person's action
CANCEL_REASONS = frozenset({"CANCELLED", "DELETED"})


def execution_state(ex: dict[str, Any]) -> ExecState:
    """An Execution resource (Admin API v2) as ExecState: done once it has a completion time, or once it
    was cancelled. A cancelled execution need not get a completion time (the API does not guarantee its
    order; seen on render-job-c4c2c, Dec 2026): its conditions say CANCELLED, or every task is accounted
    for with some cancelled and none running. Still CANCELLING with a task running: not done yet."""
    ok, failed = int(ex.get("succeededCount", 0)), int(ex.get("failedCount", 0))
    cancelled = int(ex.get("cancelledCount", 0))
    running = int(ex.get("runningCount", 0))
    tasks = int(ex.get("taskCount", 1))
    reasons = {str(c.get("executionReason", "")) for c in ex.get("conditions") or []}
    by_person = bool(reasons & CANCEL_REASONS) or (
        cancelled > 0 and running == 0 and ok + failed + cancelled >= tasks
    )
    counts = f"{ok} of {tasks} task(s) succeeded, {failed} failed, {cancelled} cancelled"
    if not ex.get("completionTime"):
        if by_person:
            return ExecState(True, False, f"cancelled: {counts}", ok, failed, cancelled=True)
        return ExecState(False, succeeded=ok, failed=failed)
    good = failed == 0 and cancelled == 0 and ok >= tasks
    was_cancelled = not good and (bool(reasons & CANCEL_REASONS) or cancelled > 0)
    err = None if good else (f"cancelled: {counts}" if was_cancelled else counts)
    return ExecState(True, good, err, ok, failed, cancelled=was_cancelled)


class CloudRunJobs:
    """Admin API client (no gcloud subprocess: cmd.exe re-parses JSON arguments on Windows)."""

    def __init__(self, project: str, region: str, session: Any = None) -> None:
        self.project, self.region = project, region
        self._session = session

    @property
    def session(self) -> Any:
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            self._session = AuthorizedSession(creds)
        return self._session

    def start(self, args: JobArgs) -> str:
        url, body = run_request(self.project, self.region, args)
        r = self.session.post(url, json=body, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f"could not start {args.job.value}-job: HTTP {r.status_code} {r.text[:500]}")
        name = (r.json().get("metadata") or {}).get("name")
        if not name:
            raise RuntimeError(f"{args.job.value}-job started but the response names no execution")
        return str(name)

    def status(self, execution: str) -> ExecState:
        r = self.session.get(f"{RUN_API}/{execution}", timeout=60)
        r.raise_for_status()
        return execution_state(r.json())
