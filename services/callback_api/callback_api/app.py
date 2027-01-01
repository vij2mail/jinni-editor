"""callback-api: the orchestrator's event receiver (Cloud Run service, DEV).

    POST /pubsub/job-events   Pub/Sub push of ``job-events`` (OIDC as jinni-events-push)
    POST /sweep               Cloud Scheduler every 10 min (OIDC as jinni-sweep): advance active runs
    POST /runs                {"video_id", "run_id", "resume": bool}: start or resume a run (also: act on a
                              review now instead of at the next sweep)
    GET  /healthz

Cloud Run checks the caller's identity before a request reaches this code: only the push and
scheduler accounts may invoke the service (no public access). Responses: 2xx acknowledges a push;
5xx makes Pub/Sub redeliver with backoff, then the dead-letter topic after 10 attempts.

One instance, one request at a time (Terraform): events for a run are handled in order. Safety does
not depend on it, though: a claimed, running attempt is never started twice.
"""

from __future__ import annotations

import base64
import logging
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from shree_contracts.plan import VideoId
from shree_orchestrator.host import Host

log = logging.getLogger("callback_api")


class StartRun(BaseModel):
    video_id: VideoId
    run_id: str = Field(min_length=6, max_length=64)
    resume: bool = False


def cloud_checks_enabled() -> bool:
    return os.environ.get("SHREE_CLOUD_CHECKS", "off").strip().lower() == "on"


def build_host() -> Host:
    """The cloud wiring, from the service's environment (set by Terraform)."""
    from shree_orchestrator.approval import ApprovalNode, FirestoreReviews
    from shree_orchestrator.card_drawing import FirestoreCardDrawingReviews, ReviewedCardDrawing
    from shree_orchestrator.decisions import NoDecisions
    from shree_orchestrator.gcs import GcsStore
    from shree_orchestrator.jobs import CloudRunJobs
    from shree_orchestrator.state import FirestoreLedger, FirestoreMirror
    from shree_orchestrator.workflow import Workflow

    project, region = os.environ["SHREE_PROJECT"], os.environ["SHREE_REGION"]
    mirror = FirestoreMirror(project=project)
    flow = Workflow(
        storage=GcsStore(),
        jobs=CloudRunJobs(project, region),
        # committed from the laptop until the LLM nodes (M3-03..06); whatever source decides, the newest
        # confirmed card-drawing review (review-ui, owner decision Dec 31) supplies card_drawing. Every run
        # here is a cloud run: without a confirming review (or an explicit "card_drawing_status":
        # "confirmed" in the decisions) card drawing is unverified, so no B-roll and no info cards
        decisions=ReviewedCardDrawing(
            NoDecisions(), FirestoreCardDrawingReviews(project=project), cloud=True
        ),
        work_bucket=f"gs://{project}-shree-work",
        raw_bucket=f"gs://{project}-shree-raw",
        render_tasks=int(os.environ.get("SHREE_RENDER_TASKS", "8")),
        analyze_tasks=int(os.environ.get("SHREE_ANALYZE_TASKS", "1")),  # > 1: Whisper across tasks (#90)
        max_cost_usd=float(os.environ["SHREE_MAX_COST_USD"])
        if os.environ.get("SHREE_MAX_COST_USD")
        else None,
        # SHREE_CLOUD_CHECKS=on (Terraform cloud_checks): preflight + final QC run as qc-job (#25);
        # anything else: the checks wait for the laptop
        cloud_checks=cloud_checks_enabled(),
        # M5-03/M5-05: after final QC the run waits for a person's review in review-ui (reviews/); only an
        # approve of this exact render (QC PASS/WARN, no unresolved hold) delivers it, create-only, to the
        # output bucket. Nothing is published.
        approval=ApprovalNode(
            FirestoreReviews(project=project, mirror=mirror),
            output_bucket=f"gs://{project}-shree-output",
            # "Save and reprocess" of card drawing after a render: the new run's decisions are this run's
            # with the newest confirmed card-drawing version applied (owner decision Dec 31, 19:54)
            card_drawing=FirestoreCardDrawingReviews(project=project),
            # optional total budget per video over all its runs (reprocess checks it); the per-run cap
            # is SHREE_MAX_COST_USD (the workflow's spend cap)
            max_video_usd=float(os.environ["SHREE_MAX_VIDEO_COST_USD"])
            if os.environ.get("SHREE_MAX_VIDEO_COST_USD")
            else None,
            log=log.info,
        ),
        log=log.info,
    )
    return Host(flow, mirror, FirestoreLedger(project=project))


def create_app(host: Host | None = None) -> FastAPI:
    app = FastAPI(title="callback-api", docs_url=None, redoc_url=None, openapi_url=None)
    state: dict[str, Host] = {}

    def get_host() -> Host:
        if "host" not in state:
            state["host"] = host or build_host()
        return state["host"]

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/pubsub/job-events")
    async def job_events(request: Request) -> dict[str, Any]:
        envelope = await request.json()
        message = (envelope or {}).get("message") or {}
        try:
            data = base64.b64decode(message.get("data", ""), validate=True)
        except ValueError as e:
            raise HTTPException(400, "message.data is not base64") from e
        try:
            handled = await get_host().on_event(message.get("messageId") or message.get("message_id"), data)
        except Exception as e:  # 500: Pub/Sub redelivers (the ledger is only marked after success)
            log.exception("job event not handled")
            raise HTTPException(500, f"{type(e).__name__}") from e
        log.info("job event %s: %s %s", message.get("messageId"), handled.status, handled.outcome)
        return {"status": handled.status, "outcome": handled.outcome}

    @app.post("/sweep")
    async def sweep() -> dict[str, Any]:
        return {"runs": await get_host().sweep()}

    @app.post("/runs")
    async def runs(body: StartRun) -> dict[str, Any]:
        outcome = await get_host().start(body.video_id, body.run_id, resume=body.resume)
        return {"run_id": body.run_id, "outcome": outcome}

    return app


app = create_app()
