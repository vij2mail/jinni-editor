"""Dependency audit with scoped, expiring exceptions (security/audit-exceptions.json).

    python scripts/security_audit.py --scope dev --requirements req.txt   # CI on every PR
    python scripts/security_audit.py --scope prd --requirements req.txt   # production release gate

Rules (checked here, so a bad entry fails CI instead of silently widening the audit):
* an exception names one vulnerability id (+ aliases), one package and exact versions;
* scope must be "dev" - production never takes exceptions;
* it must have an approver, a reason and a mitigation, and expire at most 30 days after approval;
* an expired exception is an error (the audit fails until it is renewed by the owner or removed);
* it is applied only while the locked version of the package is one of the listed versions.
Everything else pip-audit reports still fails the run (``--strict`` stays on).
"""

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCEPTIONS = ROOT / "security" / "audit-exceptions.json"
MAX_DAYS = 30
SCOPES = ("dev", "prd")
REQUIRED = (
    "id",
    "package",
    "versions",
    "scope",
    "approved_by",
    "approved_on",
    "expires_on",
    "reason",
    "mitigation",
)


class PolicyError(ValueError):
    pass


def load(path: Path = EXCEPTIONS) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["exceptions"]


def validate(exceptions: Sequence[dict], today: dt.date) -> None:
    problems = []
    for e in exceptions:
        name = e.get("id", "?")
        if missing := [k for k in REQUIRED if not e.get(k)]:
            problems.append(f"{name}: missing {', '.join(missing)}")
            continue
        if e["scope"] != "dev":
            problems.append(f"{name}: scope {e['scope']!r} - exceptions are allowed for dev only")
        approved, expires = dt.date.fromisoformat(e["approved_on"]), dt.date.fromisoformat(e["expires_on"])
        if not approved < expires <= approved + dt.timedelta(days=MAX_DAYS):
            problems.append(
                f"{name}: must expire within {MAX_DAYS} days of approval ({approved} -> {expires})"
            )
        if expires < today:
            problems.append(f"{name}: expired on {expires} - renew it (owner approval) or remove it")
        if approved > today:
            problems.append(f"{name}: approved in the future ({approved})")
        if not isinstance(e["versions"], list) or not all(isinstance(v, str) for v in e["versions"]):
            problems.append(f"{name}: versions must be a list of exact versions")
    if problems:
        raise PolicyError("audit exceptions are invalid:\n  " + "\n  ".join(problems))


def locked_versions(requirements: str) -> dict[str, str]:
    """name -> version from a ``uv export`` requirements file (``name==version`` lines)."""
    out = {}
    for line in requirements.splitlines():
        if m := re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)", line.strip()):
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


def ignores(exceptions: Sequence[dict], scope: str, requirements: str, today: dt.date) -> list[str]:
    """Vulnerability ids pip-audit may skip for ``scope`` (always none for prd)."""
    if scope not in SCOPES:
        raise PolicyError(f"unknown scope {scope!r}")
    validate(exceptions, today)
    if scope != "dev":
        return []
    locked = locked_versions(requirements)
    ids: list[str] = []
    for e in exceptions:
        if locked.get(e["package"].lower()) in e["versions"]:
            ids += [e["id"], *e.get("aliases", [])]
    return ids


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scope", choices=SCOPES, required=True)
    ap.add_argument("--requirements", type=Path, required=True)
    a = ap.parse_args(argv)
    try:
        skip = ignores(
            load(), a.scope, a.requirements.read_text(encoding="utf-8"), dt.datetime.now(dt.UTC).date()
        )
    except PolicyError as e:
        print(e, file=sys.stderr)
        return 2
    for v in skip:
        print(f"[{a.scope}] temporary exception applied: {v} (security/audit-exceptions.json)")
    if a.scope == "prd":
        print("[prd] no exceptions: every known vulnerability blocks a production release")
    cmd = ["uvx", "pip-audit", "-r", str(a.requirements), "--strict"]
    for v in skip:
        cmd += ["--ignore-vuln", v]
    return subprocess.run(cmd, check=False).returncode  # noqa: S603


if __name__ == "__main__":
    sys.exit(main())
