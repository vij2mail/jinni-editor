"""review-ui settings, from the service's environment (set by Terraform).

SHREE_PROJECT          GCP project (buckets are <project>-shree-<name>)
SHREE_IAP_AUDIENCE     /projects/<number>/locations/<region>/services/review-ui (required)
SHREE_REVIEWERS        optional allowlist of emails (comma separated), on top of IAP's own access list
SHREE_PREVIEW_TTL_S    lifetime of the preview's signed URL (default 3600, at most 14400)
SHREE_DOWNLOAD_TTL_S   lifetime of the approved render's download URL (default 600, at most 3600)
SHREE_MAX_COST_USD     the per-run spend cap (the same value as callback-api's): a reprocess whose estimate
                       is over it is refused here before it is recorded (the approval node checks again)
SHREE_REVIEW_DEV_USER  LOCAL DEVELOPMENT ONLY: skip IAP and act as this email. Refused on Cloud Run
                       (K_SERVICE set) so a deployed service can never run without IAP.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

MAX_PREVIEW_TTL_S = 4 * 3600
MAX_DOWNLOAD_TTL_S = 3600


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    project: str
    iap_audience: str | None = None
    dev_user: str | None = None
    reviewers: frozenset[str] = field(default_factory=frozenset)
    preview_ttl_s: int = 3600
    download_ttl_s: int = 600
    max_cost_usd: float | None = None

    def __post_init__(self) -> None:
        if not self.project:
            raise SettingsError("SHREE_PROJECT is required")
        if not self.iap_audience and not self.dev_user:
            raise SettingsError("SHREE_IAP_AUDIENCE is required (requests are only accepted through IAP)")
        if not 60 <= self.preview_ttl_s <= MAX_PREVIEW_TTL_S:
            raise SettingsError(f"preview TTL must be 60..{MAX_PREVIEW_TTL_S} s")
        if not 60 <= self.download_ttl_s <= MAX_DOWNLOAD_TTL_S:
            raise SettingsError(f"download TTL must be 60..{MAX_DOWNLOAD_TTL_S} s")

    @property
    def work_bucket(self) -> str:
        return f"{self.project}-shree-work"

    @property
    def output_bucket(self) -> str:
        """Delivered renders (M5-05): once a run is delivered, downloads come from here (read-only)."""
        return f"{self.project}-shree-output"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        dev_user = (env.get("SHREE_REVIEW_DEV_USER") or "").strip().lower() or None
        if dev_user and env.get("K_SERVICE"):
            raise SettingsError("SHREE_REVIEW_DEV_USER is for local development only; refused on Cloud Run")
        reviewers = frozenset(
            e.strip().lower() for e in (env.get("SHREE_REVIEWERS") or "").split(",") if e.strip()
        )
        return cls(
            project=env.get("SHREE_PROJECT", ""),
            iap_audience=(env.get("SHREE_IAP_AUDIENCE") or "").strip() or None,
            dev_user=dev_user,
            reviewers=reviewers,
            preview_ttl_s=int(env.get("SHREE_PREVIEW_TTL_S") or 3600),
            download_ttl_s=int(env.get("SHREE_DOWNLOAD_TTL_S") or 600),
            max_cost_usd=float(env["SHREE_MAX_COST_USD"]) if env.get("SHREE_MAX_COST_USD") else None,
        )
