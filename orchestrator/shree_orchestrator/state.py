# ruff: noqa: E501
"""Firestore records around the workflow: the run mirror and the job-event ledger.

Neither is the source of truth (the work bucket is), so losing either never repeats a paid step:

- ``orchestrations/{run}`` (OrchestrationDoc): where each run stands, for people and for the sweep,
  which advances every ``active`` run (a job that died without publishing its event, a decisions file
  committed from the laptop).
- ``job_events/{message id}``: every Pub/Sub delivery handled once. Pub/Sub delivers at least once; a
  redelivered message finds its id and is acknowledged without advancing again. (Advancing twice is
  also safe, since a claimed, running attempt is never started again; the ledger saves the work.)
"""

from __future__ import annotations

import contextlib
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from shree_contracts import OrchestrationDoc, OrchestrationState

from shree_orchestrator.workflow import Advance, Outcome

STATES = {
    Outcome.STARTED: OrchestrationState.RUNNING,
    Outcome.RUNNING: OrchestrationState.RUNNING,
    Outcome.WAITING: OrchestrationState.WAITING,
    Outcome.STOPPED: OrchestrationState.WAITING,
    Outcome.AWAITING_APPROVAL: OrchestrationState.AWAITING_APPROVAL,
    Outcome.FAILED: OrchestrationState.FAILED,
    Outcome.SPEND_CAP: OrchestrationState.SPEND_CAP,
}
#: the sweep keeps looking at runs that wait on decisions (committed from the laptop or, later, the LLM
#: nodes), but not at runs that wait on laptop checks: those continue when the laptop resumes them
ACTIVE_WAITS = ("decisions",)
EVENT_TTL = timedelta(days=30)


def doc_for(video: str, run: str, a: Advance, at: datetime | None = None) -> OrchestrationDoc:
    state = STATES[a.outcome]
    active = state is OrchestrationState.RUNNING or (
        state is OrchestrationState.WAITING and a.step in ACTIVE_WAITS
    )
    return OrchestrationDoc(run_id=run, video_id=video, state=state, active=active, step=a.step, attempt=a.attempt,
                            execution=a.execution, detail=(a.detail or None) and a.detail[:2000],
                            cost_usd=a.cost_usd, updated_at=at or datetime.now(UTC))  # fmt: skip


class RunMirror(Protocol):
    def put(self, doc: OrchestrationDoc) -> None: ...

    def activate(self, video: str, run: str) -> None:
        """Mark a run for the sweep (a new run, or a person's resume from the cloud side)."""
        ...

    def active(self) -> list[tuple[str, str]]: ...


class EventLedger(Protocol):
    """Deliveries already handled. ``mark`` only after handling succeeded: a delivery that failed half-way
    is redelivered by Pub/Sub and handled again (safe: advancing is idempotent)."""

    def seen(self, key: str) -> bool: ...

    def mark(self, key: str) -> None: ...


def event_key(message_id: str | None, data: bytes) -> str:
    return message_id or "sha256-" + hashlib.sha256(data).hexdigest()


class MemoryMirror:
    def __init__(self) -> None:
        self.docs: dict[str, OrchestrationDoc] = {}

    def put(self, doc: OrchestrationDoc) -> None:
        self.docs[doc.run_id] = doc

    def activate(self, video: str, run: str) -> None:
        old = self.docs.get(run)
        self.docs[run] = (old or OrchestrationDoc(run_id=run, video_id=video, state=OrchestrationState.RUNNING,
                                                  active=True, updated_at=datetime.now(UTC))).model_copy(
            update={"active": True})  # fmt: skip

    def active(self) -> list[tuple[str, str]]:
        return [(d.video_id, d.run_id) for d in self.docs.values() if d.active]


class MemoryLedger:
    def __init__(self) -> None:
        self.keys: set[str] = set()

    def seen(self, key: str) -> bool:
        return key in self.keys

    def mark(self, key: str) -> None:
        self.keys.add(key)


class FirestoreMirror:
    def __init__(self, client: Any = None, project: str | None = None) -> None:
        if client is None:
            from google.cloud import firestore

            client = firestore.Client(project=project)
        self.col = client.collection("orchestrations")

    def put(self, doc: OrchestrationDoc) -> None:
        self.col.document(doc.run_id).set(doc.model_dump(mode="python"))

    def activate(self, video: str, run: str) -> None:
        ref = self.col.document(run)
        snap = ref.get()
        if snap.exists:
            ref.update({"active": True, "updated_at": datetime.now(UTC)})
        else:
            self.put(OrchestrationDoc(run_id=run, video_id=video, state=OrchestrationState.RUNNING, active=True,
                                      updated_at=datetime.now(UTC)))  # fmt: skip

    def active(self) -> list[tuple[str, str]]:
        return [(d.get("video_id"), d.get("run_id")) for d in
                (s.to_dict() for s in self.col.where("active", "==", True).stream())]  # fmt: skip


class FirestoreLedger:
    def __init__(self, client: Any = None, project: str | None = None) -> None:
        if client is None:
            from google.cloud import firestore

            client = firestore.Client(project=project)
        self.col = client.collection("job_events")

    def seen(self, key: str) -> bool:
        return bool(self.col.document(key).get().exists)

    def mark(self, key: str) -> None:
        from google.api_core.exceptions import AlreadyExists

        with contextlib.suppress(AlreadyExists):  # create-only; expire_at drives the Firestore TTL (30 days)
            self.col.document(key).create(
                {"at": datetime.now(UTC), "expire_at": datetime.now(UTC) + EVENT_TTL}
            )
