"""Cloud Storage for the uploader: the resumable upload protocol, create-only.

A resumable session is opened with ``if_generation_match=0`` (it can only create the object, never
replace one) and lives for a week; its URL is kept in the uploader's state file, so an interrupted
upload (network, laptop asleep, process killed) continues from the last byte Cloud Storage confirmed.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

DONE = -1  # offset meaning "the object is complete"


class SessionGoneError(RuntimeError):
    """The resumable session expired or was cancelled: start a new one."""


class ObjectExistsError(RuntimeError):
    """The object already exists (create-only)."""


class TransientError(RuntimeError):
    """Worth retrying: network trouble, 429 or 5xx."""


@dataclass(frozen=True)
class Obj:
    size: int
    md5: str | None  # base64, as Cloud Storage reports it
    generation: str | None
    updated: datetime | None = None  # when the object was written


class Transport(Protocol):
    def stat(self, uri: str) -> Obj | None: ...

    def read(self, uri: str) -> bytes: ...

    def start(self, uri: str, size: int, content_type: str, origin: str | None = None) -> str:
        """A create-only resumable session for ``uri``; returns its URL. ``origin``: the only web origin that
        may send the bytes (a browser upload; Cloud Storage then answers it with CORS headers)."""
        ...

    def offset(self, session: str, size: int) -> int:
        """Bytes the session holds (DONE when complete). Raises SessionGoneError, TransientError."""
        ...

    def put(self, session: str, data: bytes, start: int, size: int) -> int:
        """Send ``data`` at ``start``; returns the next offset (DONE when complete).
        Raises ObjectExistsError, SessionGoneError, TransientError."""
        ...

    def create(self, uri: str, data: bytes, content_type: str) -> None:
        """Create-only small object (the manifest). Raises ObjectExistsError."""
        ...


def _split(uri: str) -> tuple[str, str]:
    bucket, _, name = uri.removeprefix("gs://").partition("/")
    return bucket, name


def _next(resp: Any, size: int) -> int:
    if resp.status_code in (200, 201):
        return DONE
    if resp.status_code == 308:
        rng = resp.headers.get("Range")  # "bytes=0-1234": that much is stored
        return int(rng.split("-")[1]) + 1 if rng else 0
    if resp.status_code == 412:
        raise ObjectExistsError("the object already exists")
    if resp.status_code in (404, 410):
        raise SessionGoneError(f"resumable session gone (HTTP {resp.status_code})")
    if resp.status_code == 429 or resp.status_code >= 500:
        raise TransientError(f"HTTP {resp.status_code}")
    raise RuntimeError(f"upload refused: HTTP {resp.status_code} {resp.text[:300]}")


class GcsTransport:
    def __init__(self, client: Any = None, http: Any = None) -> None:
        if client is None:
            from google.cloud import storage

            client = storage.Client()
        if http is None:
            import requests

            http = requests.Session()
        self.client, self.http = client, http

    def stat(self, uri: str) -> Obj | None:
        bucket, name = _split(uri)
        b = self.client.bucket(bucket).get_blob(name)
        return (
            None
            if b is None
            else Obj(int(b.size or 0), b.md5_hash, str(b.generation) if b.generation else None, b.updated)
        )

    def read(self, uri: str) -> bytes:
        bucket, name = _split(uri)
        data: bytes = self.client.bucket(bucket).blob(name).download_as_bytes()
        return data

    def start(self, uri: str, size: int, content_type: str, origin: str | None = None) -> str:
        bucket, name = _split(uri)
        url: str = (
            self.client.bucket(bucket)
            .blob(name)
            .create_resumable_upload_session(
                content_type=content_type, size=size, if_generation_match=0, checksum=None, origin=origin
            )
        )
        return url

    def _send(self, session: str, data: bytes, headers: dict[str, str], size: int) -> int:
        import requests

        try:
            resp = self.http.put(session, data=data, headers=headers, timeout=300)
        except (requests.ConnectionError, requests.Timeout) as e:
            raise TransientError(str(e)) from e
        return _next(resp, size)

    def offset(self, session: str, size: int) -> int:
        return self._send(session, b"", {"Content-Range": f"bytes */{size}", "Content-Length": "0"}, size)

    def put(self, session: str, data: bytes, start: int, size: int) -> int:
        end = start + len(data) - 1
        return self._send(session, data, {"Content-Range": f"bytes {start}-{end}/{size}"}, size)

    def create(self, uri: str, data: bytes, content_type: str) -> None:
        from google.api_core.exceptions import PreconditionFailed

        bucket, name = _split(uri)
        try:
            self.client.bucket(bucket).blob(name).upload_from_string(
                data, content_type=content_type, if_generation_match=0
            )
        except PreconditionFailed as e:
            raise ObjectExistsError(uri) from e


def md5_b64(hexdigest: str) -> str:
    return base64.b64encode(bytes.fromhex(hexdigest)).decode()
