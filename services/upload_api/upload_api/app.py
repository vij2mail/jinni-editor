"""upload-api (M4-06): the phone upload page and its API. Cloud Run service behind IAP, DEV.

    GET  /                          the upload page (static)
    POST /api/uploads               {"name", "size", "sha256"} -> session (or already_uploaded / stored)
    GET  /api/uploads/{sha}/offset  bytes Cloud Storage confirmed
    POST /api/uploads/{sha}/complete  verify + probe, then write the manifest (processing starts)
    GET  /api/status?ids=a,b        per video: processing state, permanent failures, refused uploads
    POST /api/videos/{id}/start     hand a manifest to intake-api when its event is late or lost
    GET  /healthz

Every /api call needs a valid IAP assertion for an allow-listed account, and every POST must come from
this page's own origin (no cross-site requests).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from upload_api.auth import AuthError, IapAuth
from upload_api.core import UploadError, Uploads

log = logging.getLogger("upload_api")
STATIC = Path(__file__).parent / "static"
# the only files served: a fixed table, so no request value ever becomes part of a path
ASSETS = {
    n: (STATIC / n, t)
    for n, t in [("app.js", "text/javascript"), ("sha256.js", "text/javascript"), ("style.css", "text/css")]
}


class Begin(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    size: int
    sha256: str = Field(min_length=64, max_length=64)


def build_uploads() -> Uploads:
    from google.cloud import firestore
    from jinni_uploader.transport import GcsTransport

    from upload_api.cloud import intake_kick, probe_gcs

    project = os.environ["SHREE_PROJECT"]
    intake = os.environ.get("SHREE_INTAKE_URL")
    return Uploads(transport=GcsTransport(), db=firestore.Client(project=project), raw_bucket=f"gs://{project}-shree-raw",
                   probe=probe_gcs, kick=intake_kick(intake) if intake else None)  # fmt: skip


def create_app(
    uploads: Uploads | None = None, auth: IapAuth | None = None, origin: str | None = None
) -> FastAPI:
    app = FastAPI(title="upload-api", docs_url=None, redoc_url=None, openapi_url=None)
    state: dict[str, Any] = {}
    public_origin = origin if origin is not None else os.environ.get("SHREE_PUBLIC_ORIGIN")

    def get_uploads() -> Uploads:
        if "u" not in state:
            state["u"] = uploads or build_uploads()
        return state["u"]  # type: ignore[no-any-return]

    def get_auth() -> IapAuth:
        if "a" not in state:
            state["a"] = auth or IapAuth.from_env(
                os.environ.get("SHREE_IAP_AUDIENCE"), os.environ.get("SHREE_UPLOADERS")
            )
        return state["a"]  # type: ignore[no-any-return]

    def user(request: Request) -> str:
        try:
            who = get_auth().user(request.headers.get("x-goog-iap-jwt-assertion"))
        except AuthError as e:
            raise HTTPException(e.code, str(e)) from e
        if request.method == "POST":  # same-origin only: the page's own host (or the configured origin)
            sent = request.headers.get("origin")
            expected = public_origin or f"https://{request.headers.get('host', '')}"
            if not sent or sent != expected:
                raise HTTPException(403, "requests must come from the upload page")
        return who

    @app.exception_handler(UploadError)
    async def upload_error(request: Request, e: UploadError) -> JSONResponse:
        return JSONResponse({"detail": str(e)}, status_code=e.code)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    async def index(who: str = Depends(user)) -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/me")
    async def me(who: str = Depends(user)) -> dict[str, str]:
        return {"email": who}

    @app.post("/api/uploads")
    def begin(body: Begin, request: Request, who: str = Depends(user)) -> dict[str, Any]:
        return get_uploads().begin(who, body.name, body.size, body.sha256, request.headers["origin"])

    @app.get("/api/uploads/{sha}/offset")
    def offset(sha: str, who: str = Depends(user)) -> dict[str, Any]:
        return get_uploads().offset(sha)

    @app.post("/api/uploads/{sha}/complete")
    def complete(sha: str, who: str = Depends(user)) -> dict[str, Any]:
        return get_uploads().complete(who, sha)

    @app.get("/api/status")
    def status(ids: str, who: str = Depends(user)) -> list[dict[str, Any]]:
        return get_uploads().status([i for i in ids.split(",") if i])

    @app.post("/api/videos/{video}/start")
    def start(video: str, who: str = Depends(user)) -> dict[str, Any]:
        log.info("%s asked to start %s directly", who, video)
        return get_uploads().start(video)

    @app.get("/static/{name}", include_in_schema=False)
    async def asset(name: str, who: str = Depends(user)) -> FileResponse:
        found = ASSETS.get(name)
        if found is None:
            raise HTTPException(404)
        path, media_type = found
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})

    return app


app = create_app()
