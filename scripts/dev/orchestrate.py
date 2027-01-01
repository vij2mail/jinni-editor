# ruff: noqa: E501
"""DEV only: one resumable command per recording, through the orchestrator's workflow (M3-01).

Replaces ``new_video.cmd`` + ``finish_video.cmd``: prepare + upload (manifest last) + run record, then
intake -> analysis -> decisions -> assets -> rule and cut checks -> HQ_1080 render (parallel tasks)
-> download + QC against the original -> cost report. Run it again at any time: finished steps are
read from the run's manifests and never repeated, a failed job is retried once with a new attempt,
and nothing is ever overwritten.

    orchestrate.py run    RECORDING NAME [--tasks N] [--max-cost USD] [--through STEP]
    orchestrate.py resume VIDEO RUN --original RECORDING --name NAME [...]
    orchestrate.py status VIDEO RUN
    orchestrate.py cloud-start VIDEO RUN     hand the run to the cloud flow (callback-api): marks it
                                             active; the next job event or sweep (10 min) advances it
    orchestrate.py retire VIDEO RUN --reason TEXT
                                             never advance this run again (create-only retired.json in
                                             its work folder; nothing is deleted), e.g. a smoke-test run

Until the LLM decision nodes exist (M3-03..06) the decisions step reads the reviewed file
``scripts/dev/decisions/VIDEO.json``. Without it the run stops at "waiting", downloads the analysis
files for review, and continues from there on the next ``run``/``resume``.

Everything targets jinni-editor-dev (no option to change it). Needs ``gcloud auth application-default
login`` on the laptop.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delivery
import dev_run
from dev_run import DECISIONS_DIR, LIBRARY, PROJECT, RAW, REGION, WORK
from shree_orchestrator.card_drawing import FirestoreCardDrawingReviews, ReviewedCardDrawing
from shree_orchestrator.decisions import FileDecisions
from shree_orchestrator.jobs import CloudRunJobs
from shree_orchestrator.workflow import GateResult, Outcome, RunReport, Workflow

INTAKE_DIR = Path(r"C:\SRC\SEEMA VIJAY\Jinni-Editor-DEV-Intake")
OUT_DIR = Path(r"C:\SRC\SEEMA VIJAY\videos\HQ1080")
STEPS = ("intake", "analysis", "decisions", "assets", "preflight", "render", "qc")


def run_id(name: str, video: str) -> str:
    return f"dev-{name.lower()}-{video[:8]}"


def final_name(name: str) -> str:
    return f"{name}-2027-HQ1080.mp4"


def is_cloud_run(run: str) -> bool:
    """orchestrations/{run} is marked cloud (cloud-start, intake-api, a reprocess fork)."""
    from shree_orchestrator.state import FirestoreMirror

    return FirestoreMirror(project=PROJECT).is_cloud(run)


def build(
    storage: object,
    *,
    original: Path | None,
    name: str,
    out_dir: Path,
    tasks: int,
    max_cost: float | None,
    jobs: object | None = None,
    analyze_tasks: int = 1,
) -> Workflow:

    def rules(video: str, run: str) -> GateResult:
        code = dev_run.validate_fresh(storage, video, run)  # type: ignore[arg-type]
        return GateResult(code == 0, f"editing rules: see fresh-validation-{video}-{run}.json")

    def cut(video: str, run: str) -> GateResult:
        code = dev_run.verify_cut(storage, video, run)  # type: ignore[arg-type]
        return GateResult(code == 0, f"cut check on the original's audio: verify-cut-{video}-{run}.json")

    def qc(video: str, run: str) -> GateResult:
        if original is None:
            return GateResult(False, "QC needs --original (the recording on this laptop)")
        final = out_dir / final_name(name)
        if not final.exists():
            delivery.download_final(storage, video, run, final.name, out_dir)  # type: ignore[arg-type]
        code = delivery.qc(storage, video, run, original, final)  # type: ignore[arg-type]
        return GateResult(code == 0, f"QC of {final} against {original.name}")

    return Workflow(
        storage=storage,  # type: ignore[arg-type]
        jobs=jobs or CloudRunJobs(PROJECT, REGION),  # type: ignore[arg-type]
        # the reviewed file; the newest confirmed card-drawing review (review-ui) supplies card_drawing
        # a run handed to the cloud flow (orchestrations/{run}.cloud) is a cloud run: card drawing is then
        # unverified unless a review confirms it or the file states "card_drawing_status": "confirmed"
        decisions=ReviewedCardDrawing(
            FileDecisions(DECISIONS_DIR), FirestoreCardDrawingReviews(project=PROJECT), cloud=is_cloud_run
        ),
        work_bucket=WORK,
        raw_bucket=RAW,
        library_prefix=LIBRARY,
        preflight=[("rules", rules), ("cut", cut)],
        qc=[("qc", qc)],
        render_tasks=tasks,
        analyze_tasks=analyze_tasks,
        max_cost_usd=max_cost,
    )


def finish(storage: object, report: RunReport, workshop: Path) -> int:
    video, run = report.video_id, report.run_id
    if report.outcome is Outcome.WAITING:
        delivery.download_analysis(storage, video, run, workshop / "Review")  # type: ignore[arg-type]
        print(f"WAITING: write scripts/dev/decisions/{video}.json from the analysis files, then re-run.")
    if report.outcome is Outcome.AWAITING_APPROVAL:
        r = delivery.report(storage, video, run)  # type: ignore[arg-type]
        Path(f"report-{video}-{run}.json").write_text(json.dumps(r, indent=2), encoding="utf-8")
    out = Path(f"orchestrator-{video}-{run}.json")
    out.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    print(
        f"{run}: {report.outcome.value}"
        + (f" at {report.failed_step}: {report.error}" if report.error else "")
    )
    print(
        f"cost ${report.cost_usd:.2f} (compute estimate ${report.compute_usd:.2f} + paid APIs ${report.api_usd:.2f}); step log: {out.resolve()}"
    )
    return (
        0
        if report.outcome in (Outcome.AWAITING_APPROVAL, Outcome.STOPPED, Outcome.WAITING, Outcome.RETIRED)
        else 1
    )


def main(argv: list[str] | None = None) -> int:
    from shree_jobs.runtime import GcsStorage

    dev_run._utf8_output()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("run", "resume"):
        p = sub.add_parser(cmd)
        if cmd == "run":
            p.add_argument("recording", type=Path)
            p.add_argument("name")
        else:
            p.add_argument("video")
            p.add_argument("run")
            p.add_argument("--original", type=Path)
            p.add_argument("--name", required=True)
        p.add_argument("--tasks", type=int, default=dev_run.RENDER_TASKS, help="parallel render tasks")
        p.add_argument("--analyze-tasks", type=int, default=1,
                       help="Whisper across this many tasks before the analyze run (#90); 1 = one analyze task")  # fmt: skip
        p.add_argument("--max-cost", type=float, help="stop before a step once recorded spend reaches it")
        p.add_argument("--through", choices=STEPS, help="stop after this step")
        p.add_argument("--workshop", type=Path, default=INTAKE_DIR)
        p.add_argument("--out", type=Path, default=OUT_DIR)
    for cmd in ("status", "cloud-start", "retire"):
        p = sub.add_parser(cmd)
        p.add_argument("video")
        p.add_argument("run")
        if cmd == "retire":
            p.add_argument("--reason", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "retire":
        return retire(a.video, a.run, a.reason)
    if a.cmd == "cloud-start":
        from shree_orchestrator.state import FirestoreMirror

        FirestoreMirror(project=PROJECT).activate(a.video, a.run)
        print(
            f"{a.run}: active for the cloud flow (orchestrations/{a.run} in {PROJECT}); advances on the next"
        )
        print(
            "job event or sweep. Run it now: gcloud scheduler jobs run orchestrator-sweep --location us-central1"
        )
        return 0

    storage = GcsStorage()
    if a.cmd == "status":
        flow = build(storage, original=None, name="", out_dir=OUT_DIR, tasks=1, max_cost=None)
        for step in flow.steps(a.video, a.run):
            print(f"{step.label:16} {'done' if flow.is_done(step, a.video, a.run) else '-'}")
        return 0
    if a.cmd == "run":
        recording = a.recording.resolve()
        video = delivery.prepare_raw(recording, a.workshop)
        run = run_id(a.name, video)
        (a.workshop / f"{a.name.lower()}.run.txt").write_text(f"{video} {run}\n", encoding="utf-8")
        print(f"VIDEO={video}  RUN={run}")
        dev_run.upload_raw(storage, video, a.workshop)
        dev_run.create_run(video, run)
        original, name = recording, a.name
    else:
        video, run, original, name = a.video, a.run, a.original, a.name
    flow = build(storage, original=original, name=name, out_dir=a.out, tasks=a.tasks, max_cost=a.max_cost,
                 analyze_tasks=a.analyze_tasks)  # fmt: skip
    report = flow.run(video, run, through=a.through)
    _mirror(video, run, report)
    return finish(storage, report, a.workshop)


def retire(
    video: str, run: str, reason: str, storage: object | None = None, mirror: object | None = None
) -> int:
    from shree_jobs.runtime import GcsStorage
    from shree_orchestrator.state import FirestoreMirror, doc_for
    from shree_orchestrator.workflow import Advance

    flow = build(storage or GcsStorage(), original=None, name="", out_dir=OUT_DIR, tasks=1, max_cost=None)
    new = flow.retire(video, run, reason)
    a = flow.advance(video, run)  # reads the marker: nothing is started
    assert a.outcome is Outcome.RETIRED, a
    (mirror or FirestoreMirror(project=PROJECT)).put(
        doc_for(video, run, Advance(Outcome.RETIRED, detail=reason))
    )  # type: ignore[attr-defined]
    print(
        f"{run}: {'retired' if new else 'was already retired'} ({a.detail}); job events, the sweep and resumes leave it alone"
    )
    return 0


def _mirror(video: str, run: str, report: RunReport) -> None:
    """Keep orchestrations/{run} in step with what the laptop did (best effort: not the state)."""
    try:
        from shree_orchestrator.state import FirestoreMirror, doc_for
        from shree_orchestrator.workflow import Advance

        last = Advance(report.outcome, report.failed_step, detail=report.error, cost_usd=report.cost_usd)
        FirestoreMirror(project=PROJECT).put(doc_for(video, run, last))
    except Exception as e:
        print(f"note: orchestrations/{run} not updated ({type(e).__name__}: {e})")


if __name__ == "__main__":
    sys.exit(main())
