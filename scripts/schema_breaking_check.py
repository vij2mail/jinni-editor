"""Fail when a contract schema on this branch drops or renames a field that the base branch has,
or makes a previously optional field required. Additions are fine.

Usage: python scripts/schema_breaking_check.py origin/main
"""

import json
import subprocess
import sys
from pathlib import Path

SCHEMAS = Path("contracts/schemas")


def at_ref(ref: str, path: Path) -> dict | None:
    r = subprocess.run(  # noqa: S603 - fixed git command, ref from CI
        ["git", "show", f"{ref}:{path.as_posix()}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return json.loads(r.stdout) if r.returncode == 0 else None


def fields(schema: dict) -> tuple[set[str], set[str]]:
    props = set(schema.get("properties", {}))
    return props, set(schema.get("required", []))


def main(ref: str) -> int:
    problems: list[str] = []
    for path in sorted(SCHEMAS.glob("*.schema.json")):
        old = at_ref(ref, path)
        if old is None:
            continue
        new = json.loads(path.read_text(encoding="utf-8"))
        old_p, old_r = fields(old)
        new_p, new_r = fields(new)
        problems += [f"{path.name}: field '{f}' removed" for f in sorted(old_p - new_p)]
        problems += [f"{path.name}: field '{f}' became required" for f in sorted((new_r - old_r) & old_p)]
    for p in problems:
        print(p)
    if problems:
        print("Breaking contract change: bump schemaVersion and migrate readers, then label the PR.")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "origin/main"))
