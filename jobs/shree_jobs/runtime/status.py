"""Phase status in Firestore ``runs/{run_id}``: ``phases.<phase>`` follows the PhaseState contract.

The run document is created by intake_api before any job starts; a missing document is an error, not
something a job creates. Only single-task executions write phase status: a multi-task phase (render
chunks) is tracked by the orchestrator from the tasks' job events.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from shree_contracts import JobStatus, Phase

if TYPE_CHECKING:
    from google.cloud import firestore

RUNS = "runs"


class RunDocMissingError(RuntimeError):
    """``runs/{run_id}`` does not exist: the run was never created (intake_api, ``dev_run.create_run``).
    Deterministic, so permanent: retrying cannot create it (Dec 2026: the Whisper parity runs failed 2 x 2
    attempts per step on this)."""

    permanent = True


class StatusStore(Protocol):
    def start(self, run_id: str, phase: Phase, at: datetime) -> None:
        """attempts += 1, started_at = at, status and finished_at cleared (= running)."""
        ...

    def finish(self, run_id: str, phase: Phase, status: JobStatus, at: datetime, cost_usd: float) -> None:
        """status, finished_at; the run's cost_usd grows by cost_usd."""
        ...


def _field(phase: Phase, name: str) -> str:
    from google.cloud.firestore_v1.field_path import FieldPath

    # Phase values contain '-' ("2-analysis"), so the path segment must be quoted.
    return str(FieldPath("phases", phase.value, name).to_api_repr())


class FirestoreStatus:
    def __init__(self, client: firestore.Client | None = None) -> None:
        if client is None:
            from google.cloud import firestore

            client = firestore.Client()
        self._client = client

    def _update(self, run_id: str, update: dict[str, Any]) -> None:
        from google.api_core.exceptions import NotFound

        try:
            self._client.collection(RUNS).document(run_id).update(update)
        except NotFound as e:
            raise RunDocMissingError(
                f"{RUNS}/{run_id} does not exist: create the run before starting jobs"
            ) from e

    def start(self, run_id: str, phase: Phase, at: datetime) -> None:
        from google.cloud import firestore

        self._update(
            run_id,
            {
                _field(phase, "attempts"): firestore.Increment(1),
                _field(phase, "started_at"): at,
                _field(phase, "status"): None,
                _field(phase, "finished_at"): None,
            },
        )

    def finish(self, run_id: str, phase: Phase, status: JobStatus, at: datetime, cost_usd: float) -> None:
        from google.cloud import firestore

        update: dict[str, Any] = {
            _field(phase, "status"): status.value,
            _field(phase, "finished_at"): at,
        }
        if cost_usd > 0:
            update["cost_usd"] = firestore.Increment(cost_usd)
        self._update(run_id, update)


class MemoryStatus:
    """In-memory StatusStore for tests: ``runs[run_id]`` looks like a RunDoc dict."""

    def __init__(self, run_ids: list[str] | None = None) -> None:
        self.runs: dict[str, dict[str, Any]] = {r: {"phases": {}, "cost_usd": 0.0} for r in run_ids or []}

    def _phase(self, run_id: str, phase: Phase) -> dict[str, Any]:
        if run_id not in self.runs:
            raise RunDocMissingError(f"{RUNS}/{run_id} does not exist: create the run before starting jobs")
        phases: dict[str, dict[str, Any]] = self.runs[run_id]["phases"]
        return phases.setdefault(phase.value, {"attempts": 0})

    def start(self, run_id: str, phase: Phase, at: datetime) -> None:
        p = self._phase(run_id, phase)
        p.update(attempts=p["attempts"] + 1, started_at=at, status=None, finished_at=None)

    def finish(self, run_id: str, phase: Phase, status: JobStatus, at: datetime, cost_usd: float) -> None:
        self._phase(run_id, phase).update(status=status.value, finished_at=at)
        self.runs[run_id]["cost_usd"] += cost_usd
