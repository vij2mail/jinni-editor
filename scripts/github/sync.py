"""Create or update the repo's labels, milestones and planned issues from plan.json.

Idempotent: labels are created or updated, milestones matched by title, issues matched by their
"[Mx-yy]" title prefix and never duplicated. Uses the GitHub REST API through `gh api`.

    python scripts/github/sync.py --repo vij2mail/jinni-editor [--prune-default-labels] [--dry-run]
"""

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

PLAN = Path(__file__).with_name("plan.json")
DEFAULT_LABELS = {
    "accessibility",
    "bug",
    "documentation",
    "duplicate",
    "enhancement",
    "good first issue",
    "help wanted",
    "invalid",
    "question",
    "wontfix",
}
PLAN_DOC = "https://claude.ai/artifact/Hd8pJe26iPS2EwcvvWVWrE"


def gh(method: str, path: str, body: dict[str, Any] | None = None, dry: bool = False) -> Any:
    if dry and method != "GET":
        print(f"[dry-run] {method} {path} {json.dumps(body or {})[:120]}")
        return {}
    cmd = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
    if body is not None:
        cmd += ["--input", "-"]
    r = subprocess.run(  # noqa: S603 - fixed gh command
        cmd,
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"{method} {path} failed: {r.stderr.strip() or r.stdout.strip()}")
    return json.loads(r.stdout) if r.stdout.strip() else {}


def paged(path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        batch = gh("GET", f"{path}{sep}per_page=100&page={page}")
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--prune-default-labels", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    repo, dry = a.repo, a.dry_run

    have = {lb["name"]: lb for lb in paged(f"repos/{repo}/labels")}
    for name, color, desc in plan["labels"]:
        want = {"name": name, "color": color, "description": desc}
        if name not in have:
            gh("POST", f"repos/{repo}/labels", want, dry)
            print(f"label + {name}")
        elif have[name]["color"].lower() != color.lower() or (have[name]["description"] or "") != desc:
            gh("PATCH", f"repos/{repo}/labels/{name.replace(':', '%3A')}", want, dry)
            print(f"label ~ {name}")
    if a.prune_default_labels:
        for name in sorted(DEFAULT_LABELS & set(have)):
            gh("DELETE", f"repos/{repo}/labels/{name.replace(' ', '%20')}", None, dry)
            print(f"label - {name}")

    ms = {m["title"]: m for m in paged(f"repos/{repo}/milestones?state=all")}
    number: dict[str, int] = {}
    for title, desc in plan["milestones"]:
        if title not in ms:
            ms[title] = gh("POST", f"repos/{repo}/milestones", {"title": title, "description": desc}, dry)
            print(f"milestone + {title}")
        number[title.split()[0]] = ms[title].get("number", 0)

    existing = {
        i["title"].split("]")[0] + "]": i
        for i in paged(f"repos/{repo}/issues?state=all")
        if "pull_request" not in i and i["title"].startswith("[")
    }
    created = 0
    for mkey, iid, title, labels, done in plan["issues"]:
        key = f"[{iid}]"
        if key in existing:
            continue
        mtitle = next(t for t, _ in plan["milestones"] if t.split()[0] == mkey)
        body = (
            f"**Milestone:** {mtitle}\n\n### Done when\n\n- [ ] {done}\n\n"
            f"Plan: [jinni-editor monorepo: milestones and issues]({PLAN_DOC}) ({iid})\n"
        )
        gh(
            "POST",
            f"repos/{repo}/issues",
            {"title": f"{key} {title}", "body": body, "labels": labels.split(","), "milestone": number[mkey]},
            dry,
        )
        created += 1
        print(f"issue + {key} {title}")
        time.sleep(1.2)  # stay under GitHub's content-creation rate limit
    print(f"done: {created} issues created")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
