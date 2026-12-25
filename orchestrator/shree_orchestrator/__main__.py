# ruff: noqa: E501
"""``python -m shree_orchestrator demo``: phases 1-7 on a temporary folder with stub jobs.

Shows resume, retries and the decisions wait without any cloud access. The DEV runner on real
recordings is ``scripts/dev/orchestrate.py`` (laptop); on Agent Runtime the ADK app wraps the same
Workflow (M3-02, M3-09).
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def demo() -> int:
    from shree_contracts import JobName
    from shree_jobs.runtime import LocalStorage

    from shree_orchestrator.local import DEMO_VIDEO, LocalJobs, StaticDecisions, demo_decisions
    from shree_orchestrator.workflow import GateResult, Workflow

    with tempfile.TemporaryDirectory() as tmp:
        storage = LocalStorage(Path(tmp))
        jobs = LocalJobs(storage, pro=True, fail={(JobName.RENDER, "shimmer"): 1})
        source = StaticDecisions(None)
        flow = Workflow(
            storage, jobs, source, "gs://demo-shree-work", "gs://demo-shree-raw", render_tasks=4,
            preflight=[("rules", lambda v, r: GateResult(True, "stub")), ("cut", lambda v, r: GateResult(True, "stub"))],
            qc=[("qc", lambda v, r: GateResult(True, "stub"))],
        )  # fmt: skip
        print("--- first pass: no decisions yet")
        first = flow.run(DEMO_VIDEO, "demo-run-1")
        print(f"outcome: {first.outcome.value} at {first.failed_step}")
        print("--- decisions arrive; resume (one shimmer task fails once and is retried)")
        source.decisions = demo_decisions()
        second = flow.run(DEMO_VIDEO, "demo-run-1")
        print(json.dumps(second.to_dict(), indent=2))
        return 0 if second.outcome.value == "awaiting_approval" else 1


def main(argv: list[str]) -> int:
    if argv[:1] == ["demo"]:
        return demo()
    print("usage: python -m shree_orchestrator demo")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
