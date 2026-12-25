"""Starting the existing Cloud Run Jobs (intake, analyze, assets, render, qc) and waiting for them.

The jobs are the tested editing engine; the orchestrator only passes them JobArgs (as the
``SHREE_JOB_ARGS`` environment override, like ``scripts/dev/dev_run.py``) and reads their manifests.

``CloudRunJobs`` waits by polling the long-running operation. M3-02 replaces the wait with a parked
ADK session that resumes on the job's event (Pub/Sub ``job-events``); the JobRunner interface stays.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from shree_contracts import JobArgs

RUN_API = "https://run.googleapis.com/v2"


@dataclass(frozen=True)
class JobResult:
    ok: bool
    execution: str = ""
    error: str | None = None
    succeeded: int = 0
    failed: int = 0


class JobRunner(Protocol):
    def run(self, args: JobArgs) -> JobResult:
        """Run one execution of ``<args.job>-job`` with ``args.task_count`` tasks; return when it ends."""
        ...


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


class CloudRunJobs:
    """Admin API client (no gcloud subprocess: cmd.exe re-parses JSON arguments on Windows)."""

    def __init__(
        self,
        project: str,
        region: str,
        session: Any = None,
        *,
        poll_s: float = 20.0,
        wait_max_s: float = 2 * 3600,  # task timeout 1 h, plus Cloud Run's own task retry
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] = print,
    ) -> None:
        self.project, self.region = project, region
        self._session = session
        self.poll_s, self.wait_max_s, self.sleep, self.log = poll_s, wait_max_s, sleep, log

    @property
    def session(self) -> Any:
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            self._session = AuthorizedSession(creds)
        return self._session

    def run(self, args: JobArgs) -> JobResult:
        url, body = run_request(self.project, self.region, args)
        r = self.session.post(url, json=body, timeout=60)
        if r.status_code != 200:
            return JobResult(False, error=f"could not start {args.job.value}-job: HTTP {r.status_code} "
                             f"{r.text[:500]}")  # fmt: skip
        op = r.json()
        execution = ((op.get("metadata") or {}).get("name") or "?").rsplit("/", 1)[-1]
        self.log(f"started {execution} ({args.job.value}-job, {args.task_count} task(s))")
        waited = 0.0
        while not op.get("done"):
            if waited > self.wait_max_s:
                return JobResult(False, execution, f"{execution} still running after {waited:.0f} s")
            self.sleep(self.poll_s)
            waited += self.poll_s
            r = self.session.get(f"{RUN_API}/{op['name']}", timeout=60)
            r.raise_for_status()
            op = r.json()
        if "error" in op:
            return JobResult(False, execution, str(op["error"].get("message", op["error"])))
        ex = op.get("response") or {}
        ok, failed = int(ex.get("succeededCount", 0)), int(ex.get("failedCount", 0))
        good = failed == 0 and ok >= args.task_count
        err = None if good else f"{ok} task(s) succeeded, {failed} failed"
        return JobResult(good, execution, err, ok, failed)
