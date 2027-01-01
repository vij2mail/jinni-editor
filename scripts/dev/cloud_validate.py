# ruff: noqa: E501
"""DEV only: end-to-end validation of the cloud flow with automatic checks, on an isolated run.

    uv run python scripts/dev/cloud_validate.py [--max-cost 4] [--timeout-min 150]
    uv run python scripts/dev/cloud_validate.py --run validate-YYYYMMDD-HHMM --check-only

Before anything starts (preconditions; any failure stops here, nothing is created):
  - callback-api runs with SHREE_CLOUD_CHECKS=on (the enable-cloud-checks plan was applied)
  - every earlier smoke-test run (smoke-*) of the source video is retired, so the cloud flow can never
    take one into a render

The run (a NEW run forked from Virgo's dev-virgo-50438455: intake + analysis reused, nothing transcribed
again, no existing run, render or approved video touched):
  fork -> reviewed decisions -> cloud-start -> sweep now -> callback-api drives everything:
  assets -> qc-job preflight (rules + cut) -> HQ_1080 render (shimmer [pro] final, parallel tasks)
  -> qc-job final QC (render vs original) -> awaiting approval

Budget: the run's cost (compute estimate + paid APIs, shree_orchestrator.cost) is checked every poll.
Past --max-cost the run is retired at once (create-only marker): nothing new starts; a job already
running finishes. callback-api's own per-run cap (SHREE_MAX_COST_USD, $5) is the second fence.

Checks (cloud-validation-RUN.json):
  - automatic preflight: rules + cut recorded by qc-job, PASS
  - HQ_1080 render: render verified (frame count, A/V sync), not reference mode; final QC format check
    (1920x1080 yuv420p BT.709) PASS
  - automatic final QC: recorded by qc-job, PASS (or WARN)
  - one execution per step: exactly one claimed attempt per step (more = a retry, listed)
  - event ledger: the run's deliveries recorded once each; no task reported succeeded twice; every
    delivery for the run was advanced (none ignored)
  - final status: orchestrations/RUN awaiting_approval, active false
  - cost and time per step: task-seconds, compute estimate, paid APIs, and wall time (claim -> manifest)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cloud_smoke
import dev_run
import orchestrate
from dev_run import DECISIONS_DIR, PROJECT, REGION, WORK

VIRGO = cloud_smoke.VIRGO
SERVICE = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/{REGION}/services/callback-api"
DONE_STATES = ("awaiting_approval", "failed", "spend_cap", "retired")


def validate_run_id(now: datetime | None = None) -> str:
    return "validate-" + (now or datetime.now(UTC)).strftime("%Y%m%d-%H%M")


def cloud_checks_on(service: dict[str, Any]) -> bool:
    env = ((service.get("template") or {}).get("containers") or [{}])[0].get("env") or []
    return any(e.get("name") == "SHREE_CLOUD_CHECKS" and e.get("value") == "on" for e in env)


def unretired_smoke_runs(storage: Any, video: str) -> list[str]:
    prefix = f"{WORK}/{video}/"
    runs = sorted({u[len(prefix) :].split("/", 1)[0] for u in storage.list(prefix + "smoke-")})
    return [r for r in runs if storage.stat(f"{prefix}{r}/retired.json") is None]


def step_report(flow: Any, video: str, run: str) -> list[dict[str, Any]]:
    """Per step: done, attempts claimed, task-seconds, compute/API cost, wall time (first claim -> manifest)."""
    from shree_orchestrator.cost import total
    from shree_orchestrator.layout import claim_uri, claims, read_json
    from shree_orchestrator.workflow import QC_FINAL, QC_PREFLIGHT, Kind

    prefix = flow.work_prefix(video, run)
    steps = [s for s in flow.steps(video, run) if s.kind is Kind.JOB]
    steps.insert(next(i for i, s in enumerate(steps) if s.job and s.job.value == "render"), QC_PREFLIGHT)
    steps.append(QC_FINAL)
    rows = []
    for s in steps:
        ms = flow._manifests(s, prefix)
        ns = claims(flow.storage, prefix, s.phase, s.stage)
        c = total(ms)
        first = (
            (read_json(flow.storage, claim_uri(prefix, s.phase, s.stage, ns[0])) or {}).get("at")
            if ns
            else None
        )
        end = max((m.finished_at for m in ms), default=None)
        wall = (end - datetime.fromisoformat(first)).total_seconds() if first and end else None
        label = (
            "qc:" + s.stage
            if s.job and s.job.value == "qc" and s.stage
            else ("qc:final" if s.job and s.job.value == "qc" else s.label)
        )
        rows.append({"step": label, "done": bool(ms), "attempts": ns, "reused": c.reused,
                     "task_seconds": round(c.seconds, 1), "wall_seconds": round(wall, 1) if wall is not None else None,
                     "compute_usd": round(c.compute_usd, 4), "api_usd": round(c.api_usd, 4), "total_usd": round(c.total_usd, 4)})  # fmt: skip
    return rows


def ledger_checks(ledger: list[dict[str, Any]]) -> list[tuple[str, bool | None, str]]:
    ok_tasks = Counter(
        (e.get("phase"), e.get("stage"), e.get("task_index"))
        for e in ledger
        if e.get("status") == "succeeded"
    )
    twice = [k for k, n in ok_tasks.items() if n > 1]
    ignored = [e for e in ledger if e.get("handled") != "advanced"]
    return [
        ("ledger: deliveries recorded for the run", bool(ledger), f"{len(ledger)} deliveries"),
        (
            "ledger: no task reported succeeded twice",
            not twice,
            f"{twice}" if twice else f"{len(ok_tasks)} task(s), once each",
        ),
        (
            "ledger: every delivery advanced the run (none ignored)",
            not ignored,
            f"{len(ignored)} ignored" if ignored else "",
        ),
    ]


def checks(
    flow: Any,
    doc: dict[str, Any],
    video: str,
    run: str,
    ledger: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> list[tuple[str, bool | None, str]]:
    prefix = flow.work_prefix(video, run)
    storage = flow.storage

    def gate(name: str) -> dict[str, Any]:
        recs = [json.loads(storage.read_bytes(u)) for u in storage.list(f"{prefix}/gates/{name}.attempt-")]
        return next((r for r in recs if r.get("by") == "qc-job"), recs[-1] if recs else {})

    def outputs(phase: str) -> dict[str, str]:
        from shree_contracts import PhaseManifest

        uri = f"{prefix}/{phase}/manifest.json"
        if storage.stat(uri) is None:
            return {}
        return {
            o.uri.rsplit("/", 1)[-1]: o.uri
            for o in PhaseManifest.model_validate_json(storage.read_bytes(uri)).outputs
        }

    render, qcf = outputs("6-render"), outputs("7-qc")
    rr = (
        json.loads(storage.read_bytes(render["render_report.json"])) if "render_report.json" in render else {}
    )
    qr = json.loads(storage.read_bytes(qcf["qc_report.json"])) if "qc_report.json" in qcf else {}
    fmt = next((c for c in qr.get("checks", []) if c.get("name") == "format and colour tags"), {})
    multi = [r for r in rows if len(r["attempts"]) > 1]
    pre = {n: gate(n) for n in ("rules", "cut")}
    return [
        ("automatic preflight: rules + cut by qc-job, passed",
         all(g.get("by") == "qc-job" and g.get("passed") for g in pre.values()),
         ", ".join(f"{n}: {g.get('summary', 'none')}" for n, g in pre.items())),
        ("HQ_1080 render verified (frames, A/V sync), not reference mode",
         bool(rr) and rr.get("passed") is True and rr.get("reference_mode") is False,
         f"{rr.get('resolution')} {rr.get('nb_frames')} frames, passed={rr.get('passed')}" if rr else "no render report"),
        ("HQ_1080 delivery format (1920x1080 yuv420p BT.709)", fmt.get("status") == "PASS", fmt.get("detail", "no final QC report")),
        ("automatic final QC by qc-job, passed", gate("qc").get("by") == "qc-job" and gate("qc").get("passed") is True,
         gate("qc").get("summary", "none")),
        ("one execution per step", not multi,
         "; ".join(f"{r['step']}: attempts {r['attempts']}" for r in multi) or f"{len(rows)} steps, one attempt each (reused: {sum(r['reused'] for r in rows)})"),
        *ledger_checks(ledger),
        ("final status: awaiting approval", doc.get("state") == "awaiting_approval" and doc.get("active") is False,
         f"{doc.get('state')} (active={doc.get('active')}) {doc.get('detail') or ''}".strip()),
    ]  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    from google.cloud import firestore
    from shree_jobs.runtime import GcsStorage
    from shree_orchestrator.card_drawing import FirestoreCardDrawingReviews
    from shree_orchestrator.state import FirestoreLedger, FirestoreMirror

    dev_run._utf8_output()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from-video", default=VIRGO[0])
    ap.add_argument("--from-run", default=VIRGO[1])
    ap.add_argument("--run", help="an existing validation run (with --check-only, or to keep watching it)")
    ap.add_argument("--check-only", action="store_true", help="only the checks and the report: no changes")
    ap.add_argument("--max-cost", type=float, default=4.0, help="USD; past it the run is retired (default 4)")
    ap.add_argument("--timeout-min", type=float, default=150)
    a = ap.parse_args(argv)
    if a.check_only and not a.run:
        raise SystemExit("--check-only needs --run RUN")

    storage, db = GcsStorage(), firestore.Client(project=PROJECT)
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(creds)
    flow = orchestrate.build(storage, original=None, name="", out_dir=Path(), tasks=8, max_cost=None)
    video, run = a.from_video, a.run or validate_run_id()

    if not a.run:
        print("0. preconditions")
        r = session.get(SERVICE, timeout=60)
        r.raise_for_status()
        if not cloud_checks_on(r.json()):
            raise SystemExit(
                "   callback-api does not run with SHREE_CLOUD_CHECKS=on: apply the enable-cloud-checks plan first"
            )
        print("   callback-api: SHREE_CLOUD_CHECKS=on")
        left = unretired_smoke_runs(storage, video)
        if left:
            raise SystemExit("   earlier smoke runs are not retired: " + ", ".join(left) + "\n   retire each first: "
                             f'uv run python scripts\\dev\\orchestrate.py retire {video} RUN --reason "cloud smoke test"')  # fmt: skip
        print("   earlier smoke runs: all retired")
        print(f"1. fork {a.from_run} -> {run} (intake + analysis reused, nothing transcribed)")
        dev_run.fork_run(storage, video, a.from_run, run)
        dev_run.create_run(video, run)
        print("2. decisions: the reviewed file")
        # a cloud run: card drawing is unverified unless a review confirms it (owner decision Dec 31)
        dev_run.seed_decisions(storage, video, run, DECISIONS_DIR / f"{video}.json",
                               FirestoreCardDrawingReviews(db), cloud=True)  # fmt: skip
        print(f"3. hand to the cloud flow (budget ${a.max_cost:.2f}) and run the sweep now")
        FirestoreMirror(db).activate(video, run)
        cloud_smoke.run_sweep(session)
    started = time.monotonic()
    print(f"4. watching orchestrations/{run}" + (" (skipped: --check-only)" if a.check_only else ""))
    seen, deadline, retired_for_budget = None, started + (0 if a.check_only else a.timeout_min * 60), False
    while time.monotonic() < deadline:
        doc = db.collection("orchestrations").document(run).get().to_dict() or {}
        now = (doc.get("state"), doc.get("step"), doc.get("attempt"))
        if now != seen:
            print(
                f"   {datetime.now().strftime('%H:%M:%S')}  {now[0]} at {now[1]} (attempt {now[2]}) {doc.get('detail') or ''}"
            )
            seen = now
        if doc.get("state") in DONE_STATES:
            break
        spent = flow.spent(video, run)
        if spent > a.max_cost and not retired_for_budget:
            flow.retire(video, run, f"validation budget ${a.max_cost:.2f} exceeded (${spent:.2f})")
            retired_for_budget = True
            print(f"   BUDGET: ${spent:.2f} > ${a.max_cost:.2f}: run retired, nothing new starts")
        time.sleep(30)
    print("5. checks")
    doc = db.collection("orchestrations").document(run).get().to_dict() or {}
    rows = step_report(flow, video, run)
    results = checks(flow, doc, video, run, FirestoreLedger(db).for_run(run), rows)
    for name, ok, info in results:
        print(
            f"   {'SKIP' if ok is None else 'PASS' if ok else 'FAIL'}  {name}"
            + (f" ({info})" if info else "")
        )
    print("6. cost and time per step (compute is an estimate; reused phases cost this run nothing)")
    for r in rows:
        wall = f"{r['wall_seconds']:7.0f} s wall" if r["wall_seconds"] is not None else "          -"
        print(
            f"   {r['step']:16} {'reused' if r['reused'] else ('done' if r['done'] else 'NOT DONE'):8} {r['task_seconds']:8.0f} task-s  {wall}  ${r['total_usd']:.3f}"
        )
    total_usd = round(sum(r["total_usd"] for r in rows), 3)
    walls = [r["wall_seconds"] for r in rows if r["wall_seconds"] is not None]
    print(
        f"   {'total':16} ${total_usd:.3f} (compute ${sum(r['compute_usd'] for r in rows):.3f} + APIs ${sum(r['api_usd'] for r in rows):.3f});"
        f" steps' wall time {sum(walls) / 60:.1f} min"
    )
    passed = all(ok is not False for _, ok, _ in results) and not retired_for_budget
    out = Path(f"cloud-validation-{run}.json")
    out.write_text(json.dumps({"video": video, "run": run, "passed": passed, "budget_usd": a.max_cost,
                               "retired_for_budget": retired_for_budget, "total_usd": total_usd,
                               "checks": [{"check": n, "passed": ok, "info": i} for n, ok, i in results],
                               "steps": rows, "orchestration": {k: str(v) for k, v in doc.items()}}, indent=2),
                   encoding="utf-8")  # fmt: skip
    print(f"VERDICT {'PASS' if passed else 'FAIL'}  ({out.resolve()})")
    print(
        "The validation render stays in the work bucket (auto-deleted after 30 days); it is not an approved output."
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
