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

from shree_contracts import OrchestrationDoc, OrchestrationState, VideoStatus

from shree_orchestrator.workflow import Advance, Outcome

STATES = {
    Outcome.STARTED: OrchestrationState.RUNNING,
    Outcome.RUNNING: OrchestrationState.RUNNING,
    Outcome.WAITING: OrchestrationState.WAITING,
    Outcome.STOPPED: OrchestrationState.WAITING,
    Outcome.AWAITING_APPROVAL: OrchestrationState.AWAITING_APPROVAL,
    Outcome.FAILED: OrchestrationState.FAILED,
    Outcome.SPEND_CAP: OrchestrationState.SPEND_CAP,
    Outcome.RETIRED: OrchestrationState.RETIRED,
    Outcome.APPROVED: OrchestrationState.APPROVED,
    Outcome.DELIVERED: OrchestrationState.DELIVERED,
    Outcome.REJECTED: OrchestrationState.REJECTED,
    Outcome.REPROCESSED: OrchestrationState.REPROCESSED,
}
#: what people see per video (videos/{id}), from where its current run stands
VIDEO_STATUS = {
    OrchestrationState.RUNNING: VideoStatus.RUNNING,
    OrchestrationState.WAITING: VideoStatus.WAITING,
    OrchestrationState.AWAITING_APPROVAL: VideoStatus.AWAITING_APPROVAL,
    OrchestrationState.FAILED: VideoStatus.FAILED,
    OrchestrationState.SPEND_CAP: VideoStatus.FAILED,
    OrchestrationState.RETIRED: VideoStatus.RETIRED,
    OrchestrationState.APPROVED: VideoStatus.APPROVED,
    OrchestrationState.DELIVERED: VideoStatus.DELIVERED,
    OrchestrationState.REJECTED: VideoStatus.REJECTED,
    # the video's current run is already the new run by then (approval.py), so this rarely shows
    OrchestrationState.REPROCESSED: VideoStatus.QUEUED,
}


def video_update(doc: OrchestrationDoc) -> dict[str, Any]:
    """The videos/{id} fields a run state sets (status, step, why), so the review app shows a failure even
    when the job's event was delayed or lost: the next sweep reads the run and lands here."""
    update: dict[str, Any] = {"status": VIDEO_STATUS[doc.state].value, "step": doc.step, "status_detail": doc.detail,
              "updated_at": doc.updated_at}  # fmt: skip
    if doc.delivery is not None:  # set once delivered; never cleared by a later write
        update["delivery"] = doc.delivery.model_dump(mode="python")
    return update


#: the sweep keeps looking at runs that wait on decisions (committed from the laptop or, later, the LLM
#: nodes), but not at runs that wait on laptop checks: those continue when the laptop resumes them
ACTIVE_WAITS = ("decisions",)
#: the approval node's step: a run waiting for a review (or an approved run whose delivery is retried)
#: stays active, so the sweep picks up a review recorded in review-ui within one sweep interval
APPROVAL_STEPS = ("approval", "delivery")
EVENT_TTL = timedelta(days=30)


def doc_for(video: str, run: str, a: Advance, at: datetime | None = None) -> OrchestrationDoc:
    state = STATES[a.outcome]
    active = (
        state is OrchestrationState.RUNNING
        or (state is OrchestrationState.WAITING and a.step in ACTIVE_WAITS)
        or (state is OrchestrationState.AWAITING_APPROVAL and a.step in APPROVAL_STEPS)
        or state is OrchestrationState.APPROVED
    )
    return OrchestrationDoc(run_id=run, video_id=video, state=state, active=active, step=a.step, attempt=a.attempt,
                            execution=a.execution, detail=(a.detail or None) and a.detail[:2000],
                            cost_usd=a.cost_usd, delivery=a.delivery,
                            updated_at=at or datetime.now(UTC))  # fmt: skip


class RunMirror(Protocol):
    def put(self, doc: OrchestrationDoc) -> None:
        """Record where the run stands. Never changes ``cloud``: only ``activate`` sets it."""
        ...

    def activate(self, video: str, run: str) -> None:
        """Hand a run to the cloud flow (``cloud`` and ``active``): a new run or a person's resume."""
        ...

    def is_cloud(self, run: str) -> bool: ...

    def state(self, run: str) -> OrchestrationState | None:
        """Where the run stands (None: no document)."""
        ...

    def active(self) -> list[tuple[str, str]]:
        """Runs the sweep advances: handed to the cloud flow and active."""
        ...


class EventLedger(Protocol):
    """Deliveries already handled. ``mark`` only after handling succeeded: a delivery that failed half-way
    is redelivered by Pub/Sub and handled again (safe: advancing is idempotent)."""

    def seen(self, key: str) -> bool: ...

    def mark(self, key: str, info: dict[str, Any] | None = None) -> None:
        """``info``: what the delivery was (run, phase, job, stage, task) and what it led to."""
        ...


def event_key(message_id: str | None, data: bytes) -> str:
    return message_id or "sha256-" + hashlib.sha256(data).hexdigest()


class MemoryMirror:
    def __init__(self) -> None:
        self.docs: dict[str, OrchestrationDoc] = {}
        self.videos: dict[str, dict[str, Any]] = {}  # videos/{id}: only those created (by intake-api)

    def put(self, doc: OrchestrationDoc) -> None:
        old = self.docs.get(doc.run_id)
        self.docs[doc.run_id] = doc.model_copy(update={"cloud": bool(old and old.cloud)})
        video = self.videos.get(doc.video_id)
        if video is not None and video.get("current_run") == doc.run_id:
            video.update(video_update(doc))

    def activate(self, video: str, run: str) -> None:
        old = self.docs.get(run) or OrchestrationDoc(run_id=run, video_id=video, state=OrchestrationState.RUNNING,
                                                     active=True, updated_at=datetime.now(UTC))  # fmt: skip
        self.docs[run] = old.model_copy(update={"active": True, "cloud": True})

    def is_cloud(self, run: str) -> bool:
        return bool(self.docs.get(run) and self.docs[run].cloud)

    def state(self, run: str) -> OrchestrationState | None:
        doc = self.docs.get(run)
        return doc.state if doc else None

    def active(self) -> list[tuple[str, str]]:
        return [(d.video_id, d.run_id) for d in self.docs.values() if d.active and d.cloud]


class MemoryLedger:
    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}

    @property
    def keys(self) -> set[str]:
        return set(self.entries)

    def seen(self, key: str) -> bool:
        return key in self.entries

    def mark(self, key: str, info: dict[str, Any] | None = None) -> None:
        self.entries.setdefault(key, dict(info or {}))


class FirestoreMirror:
    def __init__(self, client: Any = None, project: str | None = None) -> None:
        if client is None:
            from google.cloud import firestore

            client = firestore.Client(project=project)
        self.col = client.collection("orchestrations")
        self.videos = client.collection("videos")

    def put(self, doc: OrchestrationDoc) -> None:  # merge: an existing "cloud" flag is kept
        self.col.document(doc.run_id).set(doc.model_dump(mode="python", exclude={"cloud"}), merge=True)
        ref = self.videos.document(doc.video_id)
        snap = ref.get()  # only the video's current run speaks for it; laptop runs without a video doc: none
        if snap.exists and (snap.to_dict() or {}).get("current_run") == doc.run_id:
            ref.update(video_update(doc))

    def activate(self, video: str, run: str) -> None:
        ref = self.col.document(run)
        if ref.get().exists:
            ref.update({"active": True, "cloud": True, "updated_at": datetime.now(UTC)})
        else:
            doc = OrchestrationDoc(run_id=run, video_id=video, state=OrchestrationState.RUNNING, active=True,
                                   cloud=True, updated_at=datetime.now(UTC))  # fmt: skip
            ref.set(doc.model_dump(mode="python"))

    def is_cloud(self, run: str) -> bool:
        snap = self.col.document(run).get()
        return bool(snap.exists and (snap.to_dict() or {}).get("cloud") is True)

    def state(self, run: str) -> OrchestrationState | None:
        snap = self.col.document(run).get()
        value = (snap.to_dict() or {}).get("state") if snap.exists else None
        return OrchestrationState(value) if value else None

    def active(self) -> list[tuple[str, str]]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        docs = (s.to_dict() or {} for s in self.col.where(filter=FieldFilter("active", "==", True)).stream())
        return [(d["video_id"], d["run_id"]) for d in docs if d.get("cloud") is True]


class FirestoreLedger:
    def __init__(self, client: Any = None, project: str | None = None) -> None:
        if client is None:
            from google.cloud import firestore

            client = firestore.Client(project=project)
        self.col = client.collection("job_events")

    def seen(self, key: str) -> bool:
        return bool(self.col.document(key).get().exists)

    def mark(self, key: str, info: dict[str, Any] | None = None) -> None:
        from google.api_core.exceptions import AlreadyExists

        now = datetime.now(UTC)
        with contextlib.suppress(AlreadyExists):  # create-only; expire_at drives the Firestore TTL (30 days)
            self.col.document(key).create({**(info or {}), "at": now, "expire_at": now + EVENT_TTL})

    def for_run(self, run: str) -> list[dict[str, Any]]:
        """Deliveries handled for one run (the smoke test's and the validation's ledger checks)."""
        from google.cloud.firestore_v1.base_query import FieldFilter

        return [s.to_dict() or {} for s in self.col.where(filter=FieldFilter("run_id", "==", run)).stream()]
