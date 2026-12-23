"""API keys for jobs: from the environment (laptop runs) or Secret Manager (Cloud Run).

Read at the moment a job needs one, never logged. On Cloud Run the job's service account needs
``secretAccessor`` on that one secret (Terraform: infra/modules/jobs).
"""

from __future__ import annotations

import base64
import os
from collections.abc import Callable, Mapping

SECRET_MANAGER = "https://secretmanager.googleapis.com/v1"  # noqa: S105 - an API address


def _access_latest(project: str, secret_id: str) -> str:
    import google.auth
    from google.auth.transport.requests import AuthorizedSession

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    url = f"{SECRET_MANAGER}/projects/{project}/secrets/{secret_id}/versions/latest:access"
    r = AuthorizedSession(creds).get(url, timeout=30)
    if r.status_code != 200:
        # the body names the secret and the reason; it never contains the value
        raise RuntimeError(f"Secret Manager: {secret_id} not readable (HTTP {r.status_code}): {r.text[:300]}")
    return base64.b64decode(r.json()["payload"]["data"]).decode("utf-8").strip()


def secret(
    env_name: str,
    secret_id: str,
    *,
    env: Mapping[str, str] | None = None,
    access: Callable[[str, str], str] = _access_latest,
) -> str:
    env = os.environ if env is None else env
    if value := env.get(env_name, "").strip():
        return value
    project = env.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        raise RuntimeError(f"set {env_name}, or GOOGLE_CLOUD_PROJECT to read secret {secret_id}")
    return access(project, secret_id)
