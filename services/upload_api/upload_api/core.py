"""Phone batch upload (M4-06): the server half. The browser hashes each file (SHA-256), asks for a session,
sends the bytes straight to Cloud Storage, then asks to complete; this module decides and verifies.

Rules (the same as the laptop uploader, #38):

* video id = SHA-256[:32]: the same file from the phone or the laptop is the same video, never two runs;
* the original goes to ``<id>/<name>`` through a create-only resumable session (``ifGenerationMatch=0``)
  bound to this page's origin; the session is kept in ``upload_sessions/{sha256}`` so a reload, a dropped
  network or another device continues where Cloud Storage stopped (sessions live for a week);
* an object already there is never replaced: same size = these bytes (its folder is named by their
  hash; intake-api verifies the SHA-256 anyway), other size = refused;
* complete: the stored object's size must equal the announced size; ffprobe reads it from Cloud Storage
  (the phone has no stream info; HDR is refused here, before anything starts); the manifest is written
  LAST, create-only. Its finalize event starts intake-api (#36/#37), which checks size + SHA-256 again and
  starts exactly one run;
* status: what the app knows about each video, from ``videos/{id}`` (the run's status, including
  permanent failures that the orchestrator's sweep records even when job events were lost, #122) and
  ``upload_events`` (uploads intake-api refused). A manifest with no outcome yet after STUCK_AFTER is
  reported as delayed, and ``start`` hands it to intake-api directly (idempotent: one file, one run).
"""

# ruff: noqa: E501
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from jinni_uploader.transport import DONE, ObjectExistsError, SessionGoneError, Transport
from jinni_uploader.upload import content_type, object_name
from shree_contracts import Manifest
from shree_contracts.manifest import StreamInfo

log = logging.getLogger("upload_api")

SHA256 = re.compile(r"^[0-9a-f]{64}$")
MAX_BYTES = 20 * 1024**3  # far above any reading (~2 GB); a guard against nonsense, not a policy
STUCK_AFTER = timedelta(minutes=10)
SESSIONS = "upload_sessions"


class UploadError(Exception):
    """A request that cannot succeed as asked (shown to the person; retrying the same request will not help)."""

    def __init__(self, message: str, code: int = 409) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Uploads:
    transport: Transport
    db: Any  # google.cloud.firestore.Client (or shree_orchestrator.fakes.Client)
    raw_bucket: str  # gs://<project>-shree-raw
    probe: Callable[[str], StreamInfo]  # gs:// uri -> StreamInfo; ValueError = unusable recording
    kick: Callable[[str, str], None] | None = None  # (bucket, manifest name) -> intake-api /manifests
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    # --- paths ---------------------------------------------------------------------------------
    def _folder(self, sha: str) -> str:
        return f"{self.raw_bucket}/{sha[:32]}"

    def _manifest(self, sha: str) -> str:
        return f"{self._folder(sha)}/manifest.json"

    def _session(self, sha: str) -> Any:
        return self.db.collection(SESSIONS).document(sha)

    def _prior(self, sha: str) -> Manifest | None:
        uri = self._manifest(sha)
        if self.transport.stat(uri) is None:
            return None
        prior = Manifest.model_validate_json(self.transport.read(uri))
        if prior.sourceSha256 != sha:  # cannot happen with ids made from the hash; never overwrite it
            raise UploadError(f"video {sha[:32]} already holds other bytes; nothing was changed")
        return prior

    # --- 1. begin -----------------------------------------------------------------------------
    def begin(self, user: str, name: str, size: int, sha256: str, origin: str) -> dict[str, Any]:
        sha = sha256.lower()
        if not SHA256.match(sha):
            raise UploadError("sha256 must be 64 hex characters", 400)
        if not 0 < size <= MAX_BYTES:
            raise UploadError(f"size must be between 1 byte and {MAX_BYTES} bytes", 400)
        video = sha[:32]
        if self._prior(sha) is not None:
            return {"status": "already_uploaded", "video_id": video}
        file = object_name(Path(name))
        uri = f"{self._folder(sha)}/{file}"

        snap = self._session(sha).get()
        if snap.exists:
            s = snap.to_dict() or {}
            if s.get("uri") == uri and s.get("size") == size and s.get("origin") == origin:
                try:
                    done = self.transport.offset(s["session_url"], size)
                    return {"status": "upload", "video_id": video, "session_url": s["session_url"],
                            "offset": size if done == DONE else done}  # fmt: skip
                except SessionGoneError:
                    log.info("session for %s expired; starting a new one", uri)

        existing = self.transport.stat(uri)
        if existing is not None:
            if existing.size != size:
                raise UploadError(
                    f"{file} is already stored for this video with other content; it is never replaced"
                )
            self._session(sha).set(self._doc(user, uri, size, sha, origin, None))
            return {"status": "stored", "video_id": video, "offset": size}

        url = self.transport.start(uri, size, content_type(Path(file)), origin=origin)
        self._session(sha).set(self._doc(user, uri, size, sha, origin, url))
        log.info("upload session for %s (%d bytes) by %s", uri, size, user)
        return {"status": "upload", "video_id": video, "session_url": url, "offset": 0}

    def _doc(self, user: str, uri: str, size: int, sha: str, origin: str, url: str | None) -> dict[str, Any]:
        return {"uri": uri, "size": size, "sha256": sha, "origin": origin, "session_url": url, "user": user,
                "state": "uploading", "created_at": self.now()}  # fmt: skip

    # --- 2. where does it stand ---------------------------------------------------------------
    def offset(self, sha256: str) -> dict[str, Any]:
        """Bytes Cloud Storage confirmed (asked from here: the browser cannot always read the Range header)."""
        s = self._session_doc(sha256)
        if s.get("session_url") is None:
            return {"offset": s["size"], "done": True}
        try:
            done = self.transport.offset(s["session_url"], s["size"])
        except SessionGoneError:
            return {"offset": 0, "gone": True}  # the browser begins again; a new session is made
        return {"offset": s["size"] if done == DONE else done, "done": done == DONE}

    def _session_doc(self, sha256: str) -> dict[str, Any]:
        snap = self._session(sha256.lower()).get()
        if not snap.exists:
            raise UploadError("no upload session for this file; begin it first", 404)
        return snap.to_dict() or {}

    # --- 3. complete --------------------------------------------------------------------------
    def complete(self, user: str, sha256: str) -> dict[str, Any]:
        sha = sha256.lower()
        video = sha[:32]
        if self._prior(sha) is not None:
            return {"status": "already_uploaded", "video_id": video}
        s = self._session_doc(sha)
        uri, size = s["uri"], s["size"]
        obj = self.transport.stat(uri)
        if obj is None:
            raise UploadError("the recording is not fully uploaded yet; continue the upload")
        if obj.size != size:
            raise UploadError(
                f"stored {obj.size} bytes, the phone announced {size}; nothing was started", 422
            )
        try:
            info = self.probe(uri)
        except ValueError as e:  # HDR, no video stream, unreadable: say so now, start nothing
            self._session(sha).update({"state": "refused", "detail": str(e), "updated_at": self.now()})
            raise UploadError(str(e), 422) from e
        file = uri.rsplit("/", 1)[1]
        manifest = Manifest(videoId=video, sourceFile=file, sourceBytes=size, sourceSha256=sha, source=info)
        try:  # LAST: this object's finalize event is what starts processing
            self.transport.create(
                self._manifest(sha), manifest.model_dump_json(indent=2).encode(), "application/json"
            )
        except ObjectExistsError:
            return {"status": "already_uploaded", "video_id": video}
        self._session(sha).update({"state": "uploaded", "updated_at": self.now()})
        log.info("uploaded %s (%d bytes) by %s; manifest written", uri, size, user)
        return {"status": "uploaded", "video_id": video}

    # --- 4. what happened next ----------------------------------------------------------------
    def status(self, video_ids: list[str]) -> list[dict[str, Any]]:
        return [self._status(v) for v in video_ids[:50]]

    def _status(self, video: str) -> dict[str, Any]:
        out: dict[str, Any] = {"video_id": video}
        if not re.fullmatch(r"[0-9a-f]{32}", video):
            return out | {"state": "unknown"}
        man = self.transport.stat(f"{self.raw_bucket}/{video}/manifest.json")
        if man is None:
            return out | {"state": "not_uploaded"}
        doc = self.db.collection("videos").document(video).get()
        if doc.exists:
            d = doc.to_dict() or {}
            return out | {"state": str(d.get("status", "processing")), "step": d.get("step"),
                          "detail": d.get("status_detail"), "run_id": d.get("current_run")}  # fmt: skip
        ev = self.db.collection("upload_events").document(f"{video}-{man.generation}").get()
        if (
            ev.exists
        ):  # intake-api handled it but started nothing for this video (refused, duplicate, conflict)
            e = ev.to_dict() or {}
            return out | {
                "state": f"intake_{e.get('state')}",
                "detail": e.get("detail"),
                "run_id": e.get("run_id"),
            }
        age = self.now() - (man.updated or self.now())
        return out | {"state": "delayed" if age > STUCK_AFTER else "waiting_for_intake",
                      "detail": f"manifest written {int(age.total_seconds() // 60)} min ago"}  # fmt: skip

    def start(self, video: str) -> dict[str, Any]:
        """Hand a written manifest to intake-api directly (when its event is late or lost). Idempotent:
        intake-api's create-only ``uploads/{sha256}`` claim means one file still starts one run."""
        if not re.fullmatch(r"[0-9a-f]{32}", video):
            raise UploadError("not a video id", 400)
        if self.transport.stat(f"{self.raw_bucket}/{video}/manifest.json") is None:
            raise UploadError("this video has no manifest yet", 404)
        if self.kick is None:
            raise UploadError("direct start is not configured here; the event will start it", 503)
        bucket = self.raw_bucket.removeprefix("gs://")
        self.kick(bucket, f"{video}/manifest.json")
        return self._status(video)
