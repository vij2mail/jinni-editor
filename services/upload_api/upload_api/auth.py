"""Who is asking: IAP signs every request it lets through (``x-goog-iap-jwt-assertion``). The app checks
that signature, issuer and audience itself (defence in depth if IAP were ever switched off or bypassed),
then the allow-list. Unsigned ``x-goog-authenticated-*`` headers are never trusted."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

IAP_ISSUER = "https://cloud.google.com/iap"
IAP_CERTS = "https://www.gstatic.com/iap/verify/public_key-jwk"


class AuthError(Exception):
    def __init__(self, message: str, code: int = 401) -> None:
        super().__init__(message)
        self.code = code


def google_verify(token: str, audience: str) -> dict[str, Any]:
    import google.auth.transport.requests
    from google.oauth2 import id_token

    claims: dict[str, Any] = id_token.verify_token(
        token, google.auth.transport.requests.Request(), audience=audience, certs_url=IAP_CERTS
    )
    return claims


@dataclass
class IapAuth:
    audience: str  # /projects/<number>/locations/<region>/services/upload-api
    allowed: frozenset[str]  # lower-case e-mail addresses
    verify: Callable[[str, str], dict[str, Any]] = google_verify

    @classmethod
    def from_env(cls, audience: str | None, uploaders: str | None) -> IapAuth:
        if not audience or not uploaders:
            raise RuntimeError("SHREE_IAP_AUDIENCE and SHREE_UPLOADERS must be set")
        return cls(audience, frozenset(e.strip().lower() for e in uploaders.split(",") if e.strip()))

    def user(self, assertion: str | None) -> str:
        if not assertion:
            raise AuthError("not signed in through IAP")
        try:
            claims = self.verify(assertion, self.audience)
        except Exception as e:  # bad signature, expired, wrong audience
            raise AuthError(f"invalid IAP assertion ({type(e).__name__})") from e
        if claims.get("iss") != IAP_ISSUER:
            raise AuthError("invalid IAP assertion (issuer)")
        email = str(claims.get("email") or "").lower()
        if email not in self.allowed:
            raise AuthError(f"{email or 'this account'} may not upload", 403)
        return email
