# ruff: noqa: E501
"""jinni-uploader (M4-03): raw recordings to shree-raw, so the cloud flow starts by itself.

For each file, independently (one failure never stops the others):

  1. SHA-256 + MD5 of the local file (one streamed pass) and its stream info (ffprobe): an HDR or
     unreadable file stops here, nothing is uploaded.
  2. Video id = the first 32 hex of the SHA-256: the same file always gets the same id, so uploading it
     again finds its manifest and changes nothing (intake-api also refuses the same bytes under another id).
  3. Resumable upload of the original to ``<raw>/<id>/<name>``, create-only (``if_generation_match=0``):
     8 MiB chunks; transient errors (network, 429, 5xx) retried with exponential backoff; the session URL
     is kept in a state file, so an interrupted upload (even a killed process) resumes from the last byte
     Cloud Storage confirmed. An object already there is never replaced: if it holds exactly these bytes
     it is reused, otherwise the file fails.
  4. Verify: the object's size and MD5 (Cloud Storage's own) equal the local file's.
  5. Only then the manifest, last and create-only: its finalize event starts processing (intake-api checks
     size + SHA-256 again and starts exactly one run). A manifest already there for the same bytes means
     "already uploaded"; for other bytes, the file fails.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shree_contracts import Manifest
from shree_contracts.manifest import StreamInfo
from shree_media.probe import MediaInfo

from jinni_uploader.transport import (
    DONE,
    ObjectExistsError,
    SessionGoneError,
    TransientError,
    Transport,
    md5_b64,
)

CHUNK = 8 * 1024 * 1024  # a multiple of 256 KiB, as the resumable protocol requires
Progress = Callable[[str, int, int], None]  # (file name, bytes confirmed, total)


@dataclass
class Result:
    file: str
    status: str  # uploaded | already_uploaded | failed
    video_id: str | None = None
    uri: str | None = None
    detail: str = ""


def hashes(path: Path, chunk: int = CHUNK) -> tuple[str, str, int]:
    """(SHA-256 hex, MD5 hex, size) in one streamed pass."""
    sha, md5, size = hashlib.sha256(), hashlib.md5(usedforsecurity=False), 0
    with path.open("rb") as f:
        while data := f.read(chunk):
            sha.update(data)
            md5.update(data)
            size += len(data)
    return sha.hexdigest(), md5.hexdigest(), size


def object_name(path: Path) -> str:
    """A safe object name from the file name (letters, digits, dot, dash, underscore)."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", path.name).strip("._") or "recording"
    return stem[:120]


def content_type(path: Path) -> str:
    return {
        ".mov": "video/quicktime",
        ".mp4": "video/mp4",
        ".m4v": "video/mp4",
        ".mkv": "video/x-matroska",
    }.get(path.suffix.lower(), "application/octet-stream")


def stream_info(path: Path) -> StreamInfo:
    """The manifest's stream description (ffprobe). HDR is refused: the edits are SDR BT.709."""
    from shree_media.probe import probe

    return to_stream_info(probe(path), path.name)


def to_stream_info(i: MediaInfo, name: str) -> StreamInfo:
    """ffprobe result -> the manifest's StreamInfo; raises ValueError for HDR (the edits are SDR BT.709)."""
    if i.color_transfer in ("smpte2084", "arib-std-b67"):
        raise ValueError(f"{name} is HDR ({i.color_transfer}); record or export it as SDR (HDR video off)")
    return StreamInfo(
        duration=round(i.duration, 6), width=i.width, height=i.height, audio=i.has_audio,
        audioDuration=None if i.audio_duration is None else round(i.audio_duration, 6),
        videoIndex=i.video_index, audioIndex=i.audio_index, transfer=i.color_transfer or "unknown",
        primaries=i.color_primaries or "unknown", space=i.color_space or "unknown",
        range=i.color_range or "unknown", pixelFormat=i.pix_fmt or "unknown", rotation=i.rotation,
    )  # fmt: skip


@dataclass
class Uploader:
    transport: Transport
    raw_bucket: str  # gs://<project>-shree-raw
    state_dir: Path  # resumable sessions survive a restart here
    probe: Callable[[Path], StreamInfo] = stream_info
    progress: Progress = lambda name, done, total: None
    chunk: int = CHUNK
    max_tries: int = 8  # per chunk, for transient errors
    sleep: Callable[[float], None] = time.sleep
    log: Callable[[str], None] = print
    _rng: random.Random = field(default_factory=lambda: random.Random(7))  # noqa: S311 - backoff jitter only
    _fails: int = 0  # consecutive transient failures

    def upload_batch(self, files: list[Path]) -> list[Result]:
        results = []
        for f in files:
            try:
                results.append(self.upload(f))
            except Exception as e:  # batch isolation: this file failed, the next one still goes
                results.append(Result(f.name, "failed", detail=f"{type(e).__name__}: {e}"[:500]))
                self.log(f"{f.name}: FAILED {e}")
        return results

    def upload(self, path: Path) -> Result:
        sha, md5, size = hashes(path, self.chunk)
        if size == 0:
            raise ValueError("empty file")
        video = sha[:32]
        info = self.probe(path)
        name = object_name(path)
        uri = f"{self.raw_bucket}/{video}/{name}"
        manifest_uri = f"{self.raw_bucket}/{video}/manifest.json"
        manifest = Manifest(videoId=video, sourceFile=name, sourceBytes=size, sourceSha256=sha, source=info)

        existing = self.transport.stat(manifest_uri)
        if existing is not None:  # uploaded before: never a second manifest, never a second run
            prior = Manifest.model_validate_json(self.transport.read(manifest_uri))
            if prior.sourceSha256 != sha:
                raise RuntimeError(f"{manifest_uri} describes other bytes ({prior.sourceSha256})")
            self.progress(path.name, size, size)
            return Result(
                path.name, "already_uploaded", video, f"{self.raw_bucket}/{video}/{prior.sourceFile}"
            )

        self._upload_object(path, uri, size, md5)
        obj = self.transport.stat(uri)
        if obj is None or obj.size != size or obj.md5 != md5_b64(md5):
            raise RuntimeError(
                f"{uri} does not match the local file after upload (size/MD5); no manifest written"
            )
        try:  # last: its finalize event starts processing
            self.transport.create(manifest_uri, manifest.model_dump_json(indent=2, exclude_none=True).encode(),
                                  "application/json")  # fmt: skip
        except ObjectExistsError:
            prior = Manifest.model_validate_json(self.transport.read(manifest_uri))
            if prior.sourceSha256 != sha:
                raise RuntimeError(
                    f"{manifest_uri} appeared with other bytes ({prior.sourceSha256})"
                ) from None
            return Result(path.name, "already_uploaded", video, uri)
        self._state(self._key(uri)).unlink(missing_ok=True)
        self.log(f"{path.name}: uploaded as video {video}; processing starts in the cloud")
        return Result(path.name, "uploaded", video, uri)

    # ---- the resumable upload ------------------------------------------------------------------
    def _state(self, key: str) -> Path:
        return self.state_dir / f"{key}.json"

    def _upload_object(self, path: Path, uri: str, size: int, md5: str) -> None:
        obj = self.transport.stat(uri)
        if obj is not None:  # create-only: reuse exactly these bytes, never replace anything
            if obj.size == size and obj.md5 == md5_b64(md5):
                self.progress(path.name, size, size)
                return
            raise RuntimeError(f"{uri} already exists with other content; nothing replaced")
        key = self._key(uri)
        state = self._load(key, uri, size)
        session, offset = state.get("session"), 0
        if session:
            try:
                offset = self._retry(lambda: self.transport.offset(session, size))
            except SessionGoneError:
                session = None
        if not session:
            session = self.transport.start(uri, size, content_type(path))
            self._save(
                key,
                {"uri": uri, "size": size, "session": session, "started_at": datetime.now(UTC).isoformat()},
            )
            offset = 0
        if offset != DONE and offset:
            self.log(f"{path.name}: resuming at {offset / size:.0%}")
        stalled = 0
        with path.open("rb") as f:
            while offset != DONE:
                self.progress(path.name, offset, size)
                f.seek(offset)
                data = f.read(self.chunk)
                start = offset
                offset = self._retry(lambda d=data, s=start: self.transport.put(session, d, s, size),
                                     recover=lambda: self.transport.offset(session, size))  # fmt: skip
                # after a failed send Cloud Storage may still hold only what it had: send that chunk again,
                # a bounded number of times
                progressed = offset == DONE or offset > start
                stalled = 0 if progressed else stalled + 1
                if progressed:
                    self._fails = 0  # backoff starts over once bytes go through
                if stalled > self.max_tries:
                    raise RuntimeError(
                        f"upload made no progress at byte {start} after {self.max_tries} tries"
                    )
        self.progress(path.name, size, size)

    @staticmethod
    def _key(uri: str) -> str:
        """One state file (one resumable session) per target object."""
        return hashlib.sha256(uri.encode()).hexdigest()

    def _load(self, key: str, uri: str, size: int) -> dict[str, Any]:
        p = self._state(key)
        if not p.exists():
            return {}
        state: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
        return state if state.get("uri") == uri and state.get("size") == size else {}

    def _save(self, key: str, state: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._state(key).write_text(json.dumps(state, indent=2), encoding="utf-8")

    def _retry(self, call: Callable[[], int], recover: Callable[[], int] | None = None) -> int:
        """Transient errors: exponential backoff with jitter that grows with CONSECUTIVE failures (1 s .. 60 s)
        and resets once bytes go through. After a failed send, ``recover`` asks Cloud Storage how much it
        really stored, and that answer is what counts (nothing is sent twice)."""
        while True:
            try:
                return call()
            except TransientError as e:
                self._fails += 1
                if self._fails > self.max_tries:
                    raise
                delay = min(60.0, 2 ** (self._fails - 1)) * (0.5 + self._rng.random() / 2)
                self.log(f"   transient error ({e}); retry {self._fails}/{self.max_tries} in {delay:.1f} s")
                self.sleep(delay)
                if recover is not None:
                    call = recover  # ask where the upload stands; the caller sends the next chunk from there
