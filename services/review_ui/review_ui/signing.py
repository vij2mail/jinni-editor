"""Short-lived V4 signed URLs (GET only) for the render's preview and the approved render's download.

Objects stay private: a signed URL lets one browser read one object for a few minutes, nothing else.
On Cloud Run the service account has no private key, so the URL is signed through the IAM
``signBlob`` API (``iam.serviceAccountTokenCreator`` on itself, Terraform).
"""

from __future__ import annotations

import threading
from datetime import timedelta
from typing import Any, Protocol


class Signer(Protocol):
    def sign(
        self, uri: str, ttl_s: int, *, filename: str | None = None, content_type: str | None = None
    ) -> str:
        """A GET URL for ``uri`` valid ``ttl_s`` seconds; ``filename`` makes browsers download it."""
        ...


def _split(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError(f"not a gs:// URI: {uri}")
    bucket, _, name = uri[5:].partition("/")
    return bucket, name


def _has_key(credentials: Any) -> bool:
    from google.oauth2 import service_account

    return isinstance(credentials, service_account.Credentials)


class GcsSigner:
    def __init__(self, client: Any = None, credentials: Any = None) -> None:
        import google.auth

        if credentials is None:
            credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if client is None:
            from google.cloud import storage

            client = storage.Client(credentials=credentials)
        self.client, self.credentials = client, credentials
        self._lock = threading.Lock()

    def _token(self) -> str:
        import google.auth.transport.requests

        with self._lock:
            if not self.credentials.valid:
                self.credentials.refresh(google.auth.transport.requests.Request())
            return str(self.credentials.token)

    def sign(
        self, uri: str, ttl_s: int, *, filename: str | None = None, content_type: str | None = None
    ) -> str:
        bucket, name = _split(uri)
        extra: dict[str, Any] = {}
        if filename:
            safe = "".join(c for c in filename if c.isalnum() or c in "._-") or "render.mp4"
            extra["response_disposition"] = f'attachment; filename="{safe}"'
        if content_type:
            extra["response_type"] = content_type
        if not _has_key(self.credentials):  # Cloud Run: sign through IAM signBlob as the service account
            token = self._token()  # a refresh also resolves the metadata server's "default" email
            extra.update(service_account_email=self.credentials.service_account_email, access_token=token)
        url: str = (
            self.client.bucket(bucket)
            .blob(name)
            .generate_signed_url(version="v4", expiration=timedelta(seconds=ttl_s), method="GET", **extra)
        )
        return url
