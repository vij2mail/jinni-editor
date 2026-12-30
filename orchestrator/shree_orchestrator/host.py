"""Hosts the ADK app and turns job events, the sweep and start requests into session invocations.

Used by callback-api (Cloud Run service, DEV) until the app moves to Agent Runtime (M3-09); the host
logic stays the same there, only the session service changes.

    start(video, run)      a new run (later from intake-api, M4-01), or a person's resume
    on_event(id, data)     one Pub/Sub delivery of a JobEvent: duplicate check, then resume the session
                           (only runs handed to the cloud flow; events of laptop runs are acknowledged)
    sweep()                every active run once (a job killed before it could publish, a decisions
                           file committed from the laptop), and every stopped run (failed, held,
                           rejected, awaiting approval, reprocessed) with a review that has no recorded
                           outcome yet (M5-03: a reprocess of a failed run needs no laptop); one run's
                           error never stops the others
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService, InMemorySessionService
from google.genai import types
from shree_contracts import JobEvent, OrchestrationState

from shree_orchestrator.adk_app import APP_NAME, PENDING, RESUME, RUN_JOB, build_agent
from shree_orchestrator.state import EventLedger, RunMirror, event_key
from shree_orchestrator.workflow import Workflow

log = logging.getLogger(__name__)

#: stopped runs the sweep advances when one of their reviews has no recorded outcome yet: the approval
#: node records it (refused, rejected, ...) or acts on it (a reprocess forks a NEW run). A running or waiting
#: run is active already; a retired run is never touched.
REVIEWABLE = (
    OrchestrationState.FAILED,
    OrchestrationState.REJECTED,
    OrchestrationState.AWAITING_APPROVAL,
    OrchestrationState.REPROCESSED,
    OrchestrationState.DELIVERED,
    OrchestrationState.APPROVED,
)


@dataclass
class Handled:
    status: str  # advanced | duplicate | ignored
    outcome: str | None = None
    detail: str = ""


@dataclass
class Host:
    workflow: Workflow
    mirror: RunMirror
    ledger: EventLedger
    sessions: BaseSessionService = field(default_factory=InMemorySessionService)

    def __post_init__(self) -> None:
        self.runner = Runner(app_name=APP_NAME, agent=build_agent(self.workflow, self.mirror),
                             session_service=self.sessions)  # fmt: skip

    async def _session(self, video: str, run: str) -> Any:
        s = await self.sessions.get_session(app_name=APP_NAME, user_id=video, session_id=run)
        return s or await self.sessions.create_session(app_name=APP_NAME, user_id=video, session_id=run)

    async def _invoke(self, video: str, run: str, message: types.Content) -> str | None:
        outcome = None
        async for ev in self.runner.run_async(user_id=video, session_id=run, new_message=message):
            delta = ev.actions.state_delta if ev.actions else {}
            if "outcome" in delta:
                outcome = delta["outcome"]
            elif ev.long_running_tool_ids:
                outcome = "running"
        return outcome

    async def advance(
        self, video: str, run: str, *, resume: bool = False, event: JobEvent | None = None
    ) -> str | None:
        session = await self._session(video, run)
        pending = session.state.get(PENDING)
        if pending and not resume:  # answer the parked run_job call: the session resumes
            response = {"event": event.model_dump(mode="json") if event else "sweep"}
            fr = types.FunctionResponse(id=pending, name=RUN_JOB, response=response)
            msg = types.Content(role="user", parts=[types.Part(function_response=fr)])
        else:
            msg = types.Content(role="user", parts=[types.Part(text=RESUME if resume else "advance")])
        return await self._invoke(video, run, msg)

    async def start(self, video: str, run: str, *, resume: bool = False) -> str | None:
        self.mirror.activate(video, run)
        return await self.advance(video, run, resume=resume)

    async def on_event(self, message_id: str | None, data: bytes) -> Handled:
        key = event_key(message_id, data)
        if self.ledger.seen(key):
            return Handled("duplicate")
        try:
            event = JobEvent.model_validate_json(data)
        except ValueError as e:  # not ours or malformed: acknowledge, never retry forever
            log.warning("ignored job event %s: %s", key, e)
            self.ledger.mark(key, {"handled": "ignored", "detail": "malformed"})
            return Handled("ignored", detail=str(e)[:300])
        info = {"run_id": event.run_id, "video_id": event.video_id, "phase": event.phase.value,
                "job": event.job.value, "stage": event.stage, "task_index": event.task_index,
                "status": event.status.value}  # fmt: skip
        if not await asyncio.to_thread(self.mirror.is_cloud, event.run_id):
            # a laptop run or an earlier run: the cloud flow never touches it
            self.ledger.mark(key, {**info, "handled": "ignored", "detail": "not handed to the cloud flow"})
            return Handled("ignored", detail=f"{event.run_id} is not handed to the cloud flow")
        outcome = await self.advance(event.video_id, event.run_id, event=event)
        # only after the advance succeeded: a failed one is redelivered
        self.ledger.mark(key, {**info, "handled": "advanced", "outcome": outcome})
        return Handled("advanced", outcome)

    def _reviewed(self, skip: list[tuple[str, str]]) -> list[tuple[str, str]]:
        board = getattr(self.workflow.approval, "board", None)
        if board is None:
            return []
        return [
            (v, r)
            for v, r in board.unhandled()
            if (v, r) not in skip and self.mirror.is_cloud(r) and self.mirror.state(r) in REVIEWABLE
        ]

    async def sweep(self) -> dict[str, str]:
        results: dict[str, str] = {}
        active = await asyncio.to_thread(self.mirror.active)
        reviewed = await asyncio.to_thread(self._reviewed, active)
        for video, run in [*active, *reviewed]:
            try:
                results[run] = str(await self.advance(video, run))
            except Exception as e:  # failure isolation: the other runs still advance
                log.exception("sweep: %s failed", run)
                results[run] = f"error: {type(e).__name__}: {e}"[:300]
        return results
