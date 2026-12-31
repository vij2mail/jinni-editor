"""Who is asking: the IAP-signed JWT (``x-goog-iap-jwt-assertion``), verified on every request.

IAP signs each request it lets through with ES256; the public keys are published by Google. The app
checks the signature, the issuer, the audience (``/projects/<number>/locations/<region>/services/<name>``
for IAP on Cloud Run), the expiry, and takes the ``email`` claim. No other header is ever trusted for
identity (``x-goog-authenticated-user-email`` can be set by anyone who reaches the container).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

ISSUER = "https://cloud.google.com/iap"
CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"
HEADER = "x-goog-iap-jwt-assertion"
CERTS_TTL_S = 3600


class IapError(Exception):
    """The request carries no valid IAP assertion: refuse it."""


@dataclass(frozen=True)
class Identity:
    email: str
    subject: str


def fetch_certs() -> dict[str, str]:
    """IAP's current public keys (key id -> PEM)."""
    import google.auth.transport.requests

    request = google.auth.transport.requests.Request()
    response = request(CERTS_URL, method="GET")
    if response.status != 200:
        raise IapError(f"could not fetch IAP keys: HTTP {response.status}")
    data = response.data.decode("utf-8") if isinstance(response.data, bytes) else response.data
    keys: dict[str, str] = json.loads(data)
    return keys


class IapVerifier:
    def __init__(
        self,
        audience: str,
        certs: Callable[[], Mapping[str, str]] = fetch_certs,
        clock_skew_s: int = 30,
        now: Callable[[], float] = time.time,
    ) -> None:
        if not audience:
            raise ValueError("an IAP audience is required")
        self.audience = audience
        self._fetch = certs
        self._skew = clock_skew_s
        self._now = now
        self._lock = threading.Lock()
        self._keys: Mapping[str, str] = {}
        self._fetched = -1e18

    def _certs(self, refresh: bool = False) -> Mapping[str, str]:
        with self._lock:
            if refresh or self._now() - self._fetched > CERTS_TTL_S:
                self._keys = dict(self._fetch())
                self._fetched = self._now()
            return self._keys

    def __call__(self, token: str | None) -> Identity:
        from google.auth import jwt

        if not token:
            raise IapError("no IAP assertion")
        try:
            header = jwt.decode_header(token)
        except Exception as e:
            raise IapError(f"malformed IAP assertion: {type(e).__name__}") from e
        if header.get("alg") != "ES256":
            raise IapError(f"IAP assertion must be ES256, got {header.get('alg')!r}")
        kid = header.get("kid")
        if not kid:
            raise IapError("IAP assertion has no key id")
        certs = self._certs()
        if kid not in certs:  # keys rotate: fetch once more before refusing
            certs = self._certs(refresh=True)
        if kid not in certs:
            raise IapError("IAP assertion signed by an unknown key")
        try:
            claims = jwt.decode(
                token, certs={kid: certs[kid]}, audience=self.audience, clock_skew_in_seconds=self._skew
            )
        except Exception as e:
            raise IapError(f"IAP assertion rejected: {type(e).__name__}: {e}") from e
        if claims.get("iss") != ISSUER:
            raise IapError(f"IAP assertion has issuer {claims.get('iss')!r}")
        email = str(claims.get("email") or "").strip().lower()
        if "@" not in email:
            raise IapError("IAP assertion has no email")
        return Identity(email=email, subject=str(claims.get("sub") or ""))
