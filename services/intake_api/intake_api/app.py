"""intake-api: turns a finished upload into one cloud run (M4-01). Cloud Run service, DEV.

    POST /                 Eventarc (#37): Cloud Storage "object finalized" CloudEvent for shree-raw
                           (binary mode: ce-* headers, the object resource as the JSON body)
    POST /manifests        {"bucket", "name"[, "generation"]}: the same for one manifest (manual re-run)
    GET  /healthz

Only identities with run.invoker on this service reach it (no public access). 2xx acknowledges the
event, including rejected uploads (retrying cannot fix them); 5xx makes Eventarc retry.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from intake_api.intake import Intake

log = logging.getLogger("intake_api")


class ManifestRef(BaseModel):
    bucket: str
    name: str
    generation: str | None = None


def kick_callback(url: str | None) -> Any:
    """Hand-off: orchestrations/{run} cloud + active (the sweep's guarantee), then ask callback-api to
    start it now. A failed call is only logged: the next sweep (10 min) starts the run anyway."""
    from shree_orchestrator.state import FirestoreMirror

    project = os.environ["SHREE_PROJECT"]
    mirror = FirestoreMirror(project=project)

    def start(video: str, run: str) -> None:
        mirror.activate(video, run)
        if not url:
            return
        try:
            import google.auth.transport.requests
            import google.oauth2.id_token
            import requests

            token = google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), url)
            r = requests.post(f"{url}/runs", json={"video_id": video, "run_id": run},
                              headers={"Authorization": f"Bearer {token}"}, timeout=120)  # fmt: skip
            r.raise_for_status()
        except Exception as e:
            log.warning("callback-api did not start %s now (%s); the sweep will", run, e)

    return start


def build_intake() -> Intake:
    from google.cloud import firestore
    from shree_orchestrator.gcs import GcsStore

    project = os.environ["SHREE_PROJECT"]
    store = GcsStore()
    return Intake(store=store, db=firestore.Client(project=project), sha256=store.sha256,
                  start=kick_callback(os.environ.get("SHREE_CALLBACK_URL")),
                  raw_bucket=f"{project}-shree-raw")  # fmt: skip


def create_app(intake: Intake | None = None) -> FastAPI:
    app = FastAPI(title="intake-api", docs_url=None, redoc_url=None, openapi_url=None)
    state: dict[str, Intake] = {}

    def get() -> Intake:
        if "intake" not in state:
            state["intake"] = intake or build_intake()
        return state["intake"]

    def run(bucket: str, name: str, generation: str | None) -> dict[str, Any]:
        try:
            r = get().handle(bucket, name, generation)
        except Exception as e:  # unexpected (Firestore/Storage): 500, Eventarc retries
            log.exception("manifest gs://%s/%s not handled", bucket, name)
            raise HTTPException(500, type(e).__name__) from e
        log.info("gs://%s/%s: %s %s %s", bucket, name, r.status, r.run_id or "", r.detail)
        return {"status": r.status, "video_id": r.video_id, "run_id": r.run_id, "detail": r.detail}

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/")
    async def event(request: Request) -> dict[str, Any]:
        body = await request.json()
        if (
            request.headers.get("ce-type", "google.cloud.storage.object.v1.finalized")
            != "google.cloud.storage.object.v1.finalized"
        ):
            return {"status": "ignored", "detail": request.headers.get("ce-type")}
        bucket, name = body.get("bucket"), body.get("name")
        if not bucket or not name:
            raise HTTPException(400, "not a Cloud Storage object event")
        return run(bucket, name, str(body.get("generation") or "") or None)

    @app.post("/manifests")
    async def manifests(ref: ManifestRef) -> dict[str, Any]:
        return run(ref.bucket, ref.name, ref.generation)

    return app


app = create_app()
