# ruff: noqa: E501
"""DEV only: end-to-end smoke test of the cloud orchestration (callback-api, job-events push, sweep).

Uses a NEW run forked from a finished one (default: Virgo's dev-virgo-50438455), so nothing is
transcribed again and no existing run, render or approved video is touched:

  1. fork-run  intake + analysis reused (new manifests listing the same files; $0)
  2. decisions the reviewed scripts/dev/decisions/VIDEO.json committed as 4-decisions
  3. hand-off  orchestrations/RUN marked cloud + active; Cloud Scheduler runs the sweep now
  4. watch     the sweep starts assets-job from callback-api; its event comes back through the
               authenticated push subscription; the run must stop at "waiting: preflight" (no
               checks in the cloud until qc-job #25), i.e. render is NOT started
  5. verify    exactly one assets attempt claimed + one execution; the job event recorded once in
               job_events/; orchestrations/RUN says waiting at preflight; no render attempt

Cost: one assets-job execution (2 vCPU, a few minutes: about $0.02). Writes
cloud-smoke-RUN.json with every check. Needs `gcloud auth application-default login`.

    uv run python scripts/dev/cloud_smoke.py [--from-video V --from-run R] [--timeout-min 30]
    uv run python scripts/dev/cloud_smoke.py --run smoke-YYYYMMDD-HHMM --check-only   checks, no changes
    uv run python scripts/dev/cloud_smoke.py --run smoke-YYYYMMDD-HHMM --resume       run the sweep, watch, check

The ledger check reads job_events/ for this run (each delivery records its run since #113): every
job event of the run was handled once, the assets event advanced the run.
Afterwards retire the run: orchestrate.py retire VIDEO RUN --reason "cloud smoke test"
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_run
from dev_run import DECISIONS_DIR, PROJECT, REGION, WORK

VIRGO = ("50438455cd25495ebbaa22239500c9d6", "dev-virgo-50438455")
SWEEP_JOB = f"projects/{PROJECT}/locations/{REGION}/jobs/orchestrator-sweep"


def smoke_run_id(now: datetime | None = None) -> str:
    return "smoke-" + (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M")


def run_sweep(session: Any) -> None:
    r = session.post(f"https://cloudscheduler.googleapis.com/v1/{SWEEP_JOB}:run", json={}, timeout=60)
    if r.status_code != 200:
        raise SystemExit(f"could not run the sweep: HTTP {r.status_code} {r.text[:300]}")


def checks(
    storage: Any, db: Any, video: str, run: str, ledger: list[dict[str, Any]]
) -> list[tuple[str, bool | None, str]]:
    from shree_contracts import Phase
    from shree_orchestrator.layout import claims, execution_uri

    prefix = f"{WORK}/{video}/{run}"
    doc = (db.collection("orchestrations").document(run).get().to_dict()) or {}
    ns = claims(storage, prefix, Phase.ASSETS, None)
    execs = [n for n in ns if storage.stat(execution_uri(prefix, Phase.ASSETS, None, n)) is not None]
    renders = claims(storage, prefix, Phase.RENDER, "shimmer") + claims(storage, prefix, Phase.RENDER, None)
    assets_events = [e for e in ledger if e.get("job") == "assets"]
    return [
        ("assets finished (5-assets manifest)", storage.stat(f"{prefix}/5-assets/manifest.json") is not None, ""),
        ("exactly one assets attempt claimed", len(ns) == 1, f"{len(ns)} claim(s)"),
        ("its execution recorded once", len(execs) == 1, f"{len(execs)} record(s)"),
        ("run waits at preflight, or is retired",
         (doc.get("state") == "waiting" and doc.get("step") == "preflight") or doc.get("state") == "retired",
         f"{doc.get('state')} at {doc.get('step')}"),
        ("render NOT started", not renders, f"{len(renders)} render claim(s)"),
        ("run handed to the cloud flow", doc.get("cloud") is True, ""),
        ("ledger: the assets event was handled once and advanced the run",
         (len(assets_events) == 1 and assets_events[0].get("handled") == "advanced") if ledger else None,
         f"{len(assets_events)} assets deliveries, {len(ledger)} for the run" if ledger else
         "not verifiable: deliveries before #113 carry no run id"),
    ]  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    from google.cloud import firestore
    from shree_jobs.runtime import GcsStorage
    from shree_orchestrator.card_drawing import FirestoreCardDrawingReviews
    from shree_orchestrator.state import FirestoreMirror

    dev_run._utf8_output()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from-video", default=VIRGO[0])
    ap.add_argument("--from-run", default=VIRGO[1])
    ap.add_argument("--run", help="an existing smoke run (with --check-only or --resume)")
    ap.add_argument(
        "--check-only", action="store_true", help="only the checks: no fork, no sweep, no waiting"
    )
    ap.add_argument("--resume", action="store_true", help="run the sweep for --run, then watch and check")
    ap.add_argument("--timeout-min", type=float, default=30)
    a = ap.parse_args(argv)

    storage, db = GcsStorage(), firestore.Client(project=PROJECT)
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(creds)
    if (a.check_only or a.resume) and not a.run:
        raise SystemExit("--check-only and --resume need --run RUN")
    video, run = a.from_video, a.run or smoke_run_id()
    if a.resume:
        FirestoreMirror(db).activate(video, run)
        run_sweep(session)
    if not a.run:
        print(f"1. fork {a.from_run} -> {run} (intake + analysis reused, nothing transcribed)")
        dev_run.fork_run(storage, video, a.from_run, run)
        dev_run.create_run(video, run)
        print("2. decisions: the reviewed file")
        # a cloud run: card drawing is unverified unless a review confirms it (owner decision Dec 31)
        dev_run.seed_decisions(storage, video, run, DECISIONS_DIR / f"{video}.json",
                               FirestoreCardDrawingReviews(db), cloud=True)  # fmt: skip
        print("3. hand the run to the cloud flow and run the sweep now")
        FirestoreMirror(db).activate(video, run)
        run_sweep(session)
    print("4. watching orchestrations/" + run + (" (skipped: --check-only)" if a.check_only else ""))
    seen, deadline = None, time.monotonic() + (0 if a.check_only else a.timeout_min * 60)
    while time.monotonic() < deadline:
        doc = db.collection("orchestrations").document(run).get().to_dict() or {}
        now = (doc.get("state"), doc.get("step"), doc.get("attempt"))
        if now != seen:
            print(
                f"   {datetime.now().strftime('%H:%M:%S')}  {now[0]} at {now[1]} (attempt {now[2]}) {doc.get('detail') or ''}"
            )
            seen = now
        if (
            doc.get("state") in ("waiting", "failed", "spend_cap", "awaiting_approval")
            and doc.get("step") != "decisions"
        ):
            break
        time.sleep(15)
    print("5. checks")
    from shree_orchestrator.state import FirestoreLedger

    results = checks(storage, db, video, run, FirestoreLedger(db).for_run(run))
    for name, ok, info in results:
        print(
            f"   {'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {name}"
            + (f" ({info})" if info else "")
        )
    passed = all(ok is not False for _, ok, _ in results)
    out = Path(f"cloud-smoke-{run}.json")
    out.write_text(json.dumps({"video": video, "run": run, "passed": passed,
                               "checks": [{"check": n, "passed": ok, "info": i} for n, ok, i in results]}, indent=2),
                   encoding="utf-8")  # fmt: skip
    print(f"VERDICT {'PASS' if passed else 'FAIL'}  ({out.resolve()})")
    print(
        f'retire it when done: uv run python scripts\\dev\\orchestrate.py retire {video} {run} --reason "cloud smoke test"'
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
