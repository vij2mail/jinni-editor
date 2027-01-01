"""The repository is public: reviewer email addresses live only in the git-ignored
infra/envs/<env>/reviewers.auto.tfvars on the owner's laptop (owner decision Dec 31, 2026)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ALLOWED = (
    "@gcp-sa-",
    ".iam.gserviceaccount.com",
    "@cloudbuild.gserviceaccount.com",
    "shreetarotreadings@gmail.com",
)


def test_no_personal_email_in_committed_terraform() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "infra"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    found = []
    for rel in tracked:
        if not rel.endswith((".tf", ".tfvars")):
            continue
        for m in EMAIL.finditer((ROOT / rel).read_text(encoding="utf-8")):
            if not any(a in m.group(0) for a in ALLOWED) and not m.group(0).endswith(
                ("example.com", ".example")
            ):
                found.append(f"{rel}: {m.group(0)}")
    assert not found, f"email addresses in committed Terraform (use reviewers.auto.tfvars): {found}"


def test_the_local_reviewers_file_is_ignored() -> None:
    for env in ("dev", "prd"):
        p = f"infra/envs/{env}/reviewers.auto.tfvars"
        r = subprocess.run(["git", "check-ignore", "-q", p], cwd=ROOT, check=False)
        assert r.returncode == 0, f"{p} must be git-ignored"
