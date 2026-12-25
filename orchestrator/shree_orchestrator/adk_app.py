# ruff: noqa: E501
"""The ADK app (M3-02): the fixed workflow as an ADK agent whose jobs are long-running tool calls.

One ADK session per run (``user_id`` = video id, ``session_id`` = run id). Each invocation advances the
workflow once (``Workflow.advance``):

- a job was started, or is still running -> the agent emits a ``run_job`` function call marked
  long-running and the session parks. Nothing waits or polls.
- a job event arrives (Pub/Sub ``job-events`` -> callback-api -> ``Host.on_event``) -> the host sends the
  matching function response and the session resumes: the agent advances again.
- decisions/checks not available, a failure, the spend cap or the end -> a final text event with the
  outcome; the session stays until something new arrives (a decisions commit, the sweep, a resume).

The session is a convenience, not the state: every invocation recomputes from the work bucket, so a
lost session (an in-memory session service after a restart) costs nothing and repeats nothing. The LLM
judgment nodes (M3-03..07) will run as sub-agents inside the decisions and QC steps; their JSON is
validated by code before it is committed (``decisions.commit``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents import BaseAgent, InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from pydantic import ConfigDict

from shree_orchestrator.state import RunMirror, doc_for
from shree_orchestrator.workflow import Workflow

APP_NAME = "shree-orchestrator"
RUN_JOB = "run_job"
RESUME = "resume"  # a person's resume: allows one more round of attempts after a failure
PENDING = "pending_call"


def call_id(step: str | None, attempt: int | None) -> str:
    return f"{step}#{attempt}"


class WorkflowAgent(BaseAgent):
    """Deterministic: no model call. Advances the run once per invocation."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    workflow: Any  # Workflow (Any: pydantic does not need to know the dataclass)
    mirror: Any = None  # RunMirror | None

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        video, run = ctx.session.user_id, ctx.session.id
        text = "".join(p.text or "" for p in (ctx.user_content.parts or [])) if ctx.user_content else ""
        flow: Workflow = self.workflow
        a = await asyncio.to_thread(flow.advance, video, run, manual=text.strip() == RESUME)
        mirror: RunMirror | None = self.mirror
        if mirror is not None:
            await asyncio.to_thread(mirror.put, doc_for(video, run, a))
        if a.in_flight:
            cid = call_id(a.step, a.attempt)
            fc = types.FunctionCall(id=cid, name=RUN_JOB, args={"step": a.step, "attempt": a.attempt,
                                                                "execution": a.execution})  # fmt: skip
            yield Event(author=self.name, invocation_id=ctx.invocation_id,
                        content=types.Content(role="model", parts=[types.Part(function_call=fc)]),
                        long_running_tool_ids={cid}, actions=EventActions(state_delta={PENDING: cid}))  # fmt: skip
            return
        summary = {"outcome": a.outcome.value, "step": a.step, "detail": a.detail, "cost_usd": a.cost_usd}
        yield Event(author=self.name, invocation_id=ctx.invocation_id,
                    content=types.Content(role="model", parts=[types.Part(text=json.dumps(summary))]),
                    actions=EventActions(state_delta={PENDING: None, "outcome": a.outcome.value}))  # fmt: skip


def build_agent(workflow: Workflow, mirror: RunMirror | None = None) -> WorkflowAgent:
    return WorkflowAgent(name="shree_workflow", description="Phases 1-7 of one recording", workflow=workflow,
                         mirror=mirror)  # fmt: skip
