# ruff: noqa: E501
"""intake-api (M4-01): a finished upload in shree-raw becomes exactly one cloud run.

Trigger: ``<videoId>/manifest.json`` finalized in the raw bucket (Eventarc, #37). The uploader (laptop
#38, phone #116) writes the original first and the manifest last, so a manifest means "upload done".

For each manifest:
  1. Only ``<32 hex>/manifest.json`` in the raw bucket; anything else is ignored.
  2. The manifest must be valid and name this video; the original must exist with the manifest's size.
  3. Shortcut, only for the very object accepted before (same URI, size and object generation; raw
     uploads are create-only): a redelivered event or re-sent manifest. It only makes sure its run was
     started; nothing is hashed or started again.
  4. Everything else is verified from its bytes first: the original's SHA-256 is computed (streamed) and
     must match the manifest, else REJECTED, even if the claimed hash is already known. A claimed hash
     proves nothing, so classification comes only after verification:
     - ``uploads/{sha256}`` (create-only): one accepted upload per file. The same bytes under another
       video id are a DUPLICATE; under the same video id, its existing run.
     - ``videos/{id}`` already belonging to a different file: CONFLICT.
     Nothing is processed in either case.
  5. ``videos/{id}``, ``runs/{run}`` (run id derived from video id + SHA-256, so racing deliveries name
     the same run), then the run is handed to the cloud flow (``orchestrations/{run}`` cloud + active)
     and callback-api is asked to start it now. If that call fails, the 10-minute sweep starts it.
  6. Every manifest handled leaves ``upload_events/{video}-{generation}`` with its outcome.

A bad upload (invalid manifest, missing original, wrong size or SHA-256) is REJECTED and acknowledged:
retrying would not fix it, and it never blocks other uploads. Only unexpected errors (Firestore or
Storage unavailable) are raised, so Eventarc retries the event.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError
from shree_contracts import Manifest, RunDoc, UploadDoc, UploadState, VideoDoc

log = logging.getLogger(__name__)

MANIFEST = re.compile(r"^(?P<video>[0-9a-f]{32})/manifest\.json$")


class Store(Protocol):
    def stat(self, uri: str) -> Any: ...

    def read_bytes(self, uri: str) -> bytes: ...


class Starter(Protocol):
    def __call__(self, video: str, run: str) -> None: ...


@dataclass(frozen=True)
class Result:
    status: str  # ignored | accepted | already_accepted | duplicate | conflict | rejected
    video_id: str | None = None
    run_id: str | None = None
    detail: str = ""


def run_id_for(video: str, sha256: str) -> str:
    return f"auto-{video[:8]}-{sha256[:8]}"


@dataclass
class Intake:
    store: Store
    db: Any  # google.cloud.firestore.Client (or shree_orchestrator.fakes.Client)
    sha256: Callable[[str], str]  # streamed SHA-256 of a gs:// object
    start: Starter  # hand the run to the cloud flow
    raw_bucket: str  # bucket name, e.g. jinni-editor-dev-shree-raw
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def handle(self, bucket: str, name: str, generation: str | None = None) -> Result:
        m = MANIFEST.match(name)
        if bucket != self.raw_bucket or not m:
            return Result("ignored", detail=f"not a manifest in {self.raw_bucket}: gs://{bucket}/{name}")
        video, gen = m.group("video"), str(generation or "0")
        manifest_uri = f"gs://{bucket}/{name}"
        try:
            man = Manifest.model_validate_json(self.store.read_bytes(manifest_uri))
        except ValidationError as e:
            return self._event(video, gen, None, UploadState.REJECTED, f"invalid manifest: {e.errors()[:3]}")
        if man.videoId != video:
            return self._event(video, gen, man, UploadState.REJECTED, f"manifest names video {man.videoId}")
        if "/" in man.sourceFile or man.sourceFile in (".", ".."):
            return self._event(
                video, gen, man, UploadState.REJECTED, f"sourceFile is not a file name: {man.sourceFile!r}"
            )
        src = f"gs://{bucket}/{video}/{man.sourceFile}"
        st = self.store.stat(src)
        if st is None:
            return self._event(video, gen, man, UploadState.REJECTED, f"original missing: {src}")
        if int(st.bytes) != man.sourceBytes:
            return self._event(video, gen, man, UploadState.REJECTED,
                               f"size {st.bytes} != manifest {man.sourceBytes}: {src}")  # fmt: skip

        uploads, videos = self.db.collection("uploads"), self.db.collection("videos")
        gen_src = getattr(st, "generation", None)
        known = uploads.document(man.sourceSha256).get()
        prior = (known.to_dict() or {}) if known.exists else {}
        if (prior and prior.get("video_id") == video and prior.get("source_uri") == src
                and prior.get("source_bytes") == man.sourceBytes and gen_src and prior.get("source_generation") == str(gen_src)):  # fmt: skip
            # the very object accepted before (same URI, size and generation; raw uploads are create-only):
            # a redelivered event or re-sent manifest. Never hash or start it a second time.
            self._ensure_started(video, man, src, str(prior["run_id"]))
            return self._result(
                "already_accepted", video, str(prior["run_id"]), gen, man, UploadState.ACCEPTED
            )

        # Anything else is verified from its bytes BEFORE it is classified: a claimed hash proves nothing.
        digest = self.sha256(src)
        if digest != man.sourceSha256:
            return self._event(
                video, gen, man, UploadState.REJECTED, f"SHA-256 {digest} != manifest {man.sourceSha256}"
            )
        if prior:  # the same bytes were accepted before
            if prior.get("video_id") != video:
                return self._event(video, gen, man, UploadState.DUPLICATE,
                                   f"the same file was accepted as video {prior.get('video_id')}", run=prior.get("run_id"))  # fmt: skip
            self._ensure_started(video, man, src, str(prior["run_id"]))  # same video, same bytes: its run
            return self._result(
                "already_accepted", video, str(prior["run_id"]), gen, man, UploadState.ACCEPTED
            )
        owner = videos.document(video).get()
        if owner.exists and (owner.to_dict() or {}).get("source_sha256") != digest:
            return self._event(
                video, gen, man, UploadState.CONFLICT, "video id already belongs to a different file"
            )
        run = run_id_for(video, digest)
        accepted = UploadDoc(video_id=video, source_uri=src, source_sha256=digest, source_bytes=man.sourceBytes,
                             source_generation=str(gen_src) if gen_src else None, manifest_generation=gen,
                             state=UploadState.ACCEPTED, run_id=run, at=self.now())  # fmt: skip
        try:
            uploads.document(digest).create(accepted.model_dump(mode="python"))
        except Exception as e:
            if type(e).__name__ != "AlreadyExists":
                raise
            return self.handle(bucket, name, generation)  # a racing delivery got there first: decide again
        self._ensure_started(video, man, src, run)
        return self._result("accepted", video, run, gen, man, UploadState.ACCEPTED)

    def _ensure_started(self, video: str, man: Manifest, src: str, run: str) -> None:
        """Create-only records, then the hand-off; every step can be repeated safely."""
        now = self.now()
        for col, key, doc in (
            ("videos", video, VideoDoc(video_id=video, source_uri=src, source_sha256=man.sourceSha256,
                                       current_run=run, created_at=now, updated_at=now)),
            ("runs", run, RunDoc(run_id=run, video_id=video, created_at=now)),
        ):  # fmt: skip
            ref = self.db.collection(col).document(key)
            if not ref.get().exists:
                try:
                    ref.create(doc.model_dump(mode="python"))
                except Exception as e:
                    if type(e).__name__ != "AlreadyExists":
                        raise
        self.start(video, run)

    def _result(
        self, status: str, video: str, run: str, gen: str, man: Manifest, state: UploadState
    ) -> Result:
        self._record(video, gen, man, state, None, run)
        return Result(status, video, run)

    def _event(self, video: str, gen: str, man: Manifest | None, state: UploadState, detail: str,
               run: str | None = None) -> Result:  # fmt: skip
        log.warning("upload %s (%s): %s %s", video, gen, state.value, detail)
        self._record(video, gen, man, state, detail, run)
        return Result(state.value, video, run, detail)

    def _record(self, video: str, gen: str, man: Manifest | None, state: UploadState, detail: str | None,
                run: str | None) -> None:  # fmt: skip
        if man is None:  # an unreadable manifest: keep what is known
            doc: dict[str, Any] = {"video_id": video, "manifest_generation": gen, "state": state.value,
                                   "detail": detail, "at": self.now()}  # fmt: skip
        else:
            doc = UploadDoc(video_id=video, source_uri=f"{video}/{man.sourceFile}", source_sha256=man.sourceSha256,
                            source_bytes=man.sourceBytes, manifest_generation=gen, state=state, run_id=run,
                            detail=detail, at=self.now()).model_dump(mode="python")  # fmt: skip
        self.db.collection("upload_events").document(f"{video}-{gen}").set(doc)
