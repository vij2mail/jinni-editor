# ruff: noqa: E501
"""DEV only (#90): does Whisper across N tasks give the same words, and how much faster and dearer is it?

    whisper_parity.py VIDEO [--from-run RUN] [--tasks 4] [--max-cost 3]
    whisper_parity.py VIDEO --check-only --single RUN --parallel RUN

From a run of VIDEO whose intake is finished (``--from-run``, or the newest such run found), two NEW runs
reuse that intake (``dev_run.fork_run``: new manifests listing the same files; nothing is copied or
changed) and run only the analysis, at the same time:

* ``parity-<vid8>-<stamp>-x1``: one analyze task (as today);
* ``parity-<vid8>-<stamp>-x<N>``: stage ``whisper`` across N tasks, then the analyze run.

Then it compares the analysis files byte for byte (whisper.json must be identical; words, sentences,
pauses and asr too), also against the source run's own analysis when it has one, and reports wall time,
task-seconds and estimated cost (``shree_orchestrator.cost``) per run, with the per-step timings that
analyze-job writes (``timings.json``). transcribe.so is not paid again: the same recording reuses its
earlier transcription. Both runs are retired at the end (never advanced again; nothing is deleted).
Approved packages, golden fixtures and existing runs are only read.

Needs analyze-job on an image with #90 (``scripts\\deploy\\roll_dev_image.cmd <sha>``).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_run
import orchestrate
from dev_run import WORK
from shree_contracts import Phase, PhaseManifest
from shree_orchestrator.cost import failed_cost, total
from shree_orchestrator.layout import manifest_uri, read_manifest, spent_records, stage_manifests

FILES = ("whisper.json", "words.json", "sentences.json", "pauses.json", "asr.json")
GOLDEN = {"fd8bc9bdad744be4b90b29f5220e784a": "Gemini", "806f84b81b9a403ba2d08a430cd56f2c": "Cancer"}


def prefix(video: str, run: str) -> str:
    return f"{WORK}/{video}/{run}"


def find_source_run(storage: Any, video: str) -> str:
    """The newest run of VIDEO with a finished intake (by its manifest's finish time)."""
    best: tuple[datetime, str] | None = None
    for uri in storage.list(f"{WORK}/{video}/"):
        if not uri.endswith("/1-intake/manifest.json"):
            continue
        run = uri[len(f"{WORK}/{video}/") :].split("/", 1)[0]
        if run.startswith("parity-"):
            continue
        m = PhaseManifest.model_validate_json(storage.read_bytes(uri))
        if best is None or m.finished_at > best[0]:
            best = (m.finished_at, run)
    if best is None:
        raise SystemExit(
            f"no run of {video} has a finished intake; run orchestrate.py ... --through intake first"
        )
    return best[1]


def analysis_files(storage: Any, video: str, run: str) -> dict[str, bytes]:
    m = read_manifest(storage, manifest_uri(prefix(video, run), Phase.ANALYSIS))
    if m is None:
        return {}
    by_name = {o.uri.rsplit("/", 1)[-1]: o.uri for o in m.outputs}
    return {n: storage.read_bytes(by_name[n]) for n in FILES if n in by_name}


def run_numbers(storage: Any, video: str, run: str) -> dict[str, Any]:
    p = prefix(video, run)
    final = read_manifest(storage, manifest_uri(p, Phase.ANALYSIS))
    stage = stage_manifests(storage, p, Phase.ANALYSIS, "whisper")
    manifests = [*stage, *([final] if final else [])]
    failed = [
        *spent_records(storage, p, Phase.ANALYSIS, "whisper"),
        *spent_records(storage, p, Phase.ANALYSIS, None),
    ]
    fc = failed_cost(failed)
    cost = total(manifests) + fc
    timings: dict[str, Any] = {}
    if final is not None:
        t = next((o.uri for o in final.outputs if o.uri.endswith("/timings.json")), None)
        if t:
            timings = json.loads(storage.read_bytes(t))
    return {
        "whisper_tasks": len(stage) or 1,
        "stage_seconds_max": max((m.seconds for m in stage), default=0.0),
        "analyze_seconds": final.seconds if final else None,
        "task_seconds": round(sum(m.seconds for m in manifests) + fc.seconds, 1),
        "complete": final is not None,
        # failed attempts leave no manifest: their seconds come from the runner's spent-task records (a task
        # killed from outside, by a timeout or out of memory, leaves none; the bill still has it)
        "failed_attempts": len(failed),
        "failed_task_seconds": round(fc.seconds, 1),
        "failed_compute_usd": round(fc.compute_usd, 4),
        "cost_usd": round(cost.total_usd, 4),
        "compute_usd": round(cost.total_usd - sum(m.cost_usd for m in manifests), 4),
        "paid_api_usd": round(sum(m.cost_usd for m in manifests), 4),
        "analyze_steps": timings.get("steps"),
        "asr_source": timings.get("asr_source"),
        "decoded_in_analyze_run": len(timings.get("whisper_chunks") or []) if timings else None,
    }


def compare(a: dict[str, bytes], b: dict[str, bytes]) -> dict[str, str]:
    out = {}
    for n in FILES:
        if n not in a or n not in b:
            out[n] = "missing"
        else:
            out[n] = "identical" if a[n] == b[n] else "DIFFERENT"
    return out


def check(storage: Any, video: str, single: str, parallel: str, source: str | None) -> dict[str, Any]:
    s, p = analysis_files(storage, video, single), analysis_files(storage, video, parallel)
    report: dict[str, Any] = {
        "video": video,
        "name": GOLDEN.get(video, ""),
        "runs": {"single": single, "parallel": parallel, "source": source},
        "single_vs_parallel": compare(s, p),
        "numbers": {
            "single": run_numbers(storage, video, single),
            "parallel": run_numbers(storage, video, parallel),
        },
    }
    if source:
        base = analysis_files(storage, video, source)
        if base:
            report["source_vs_single"] = compare(base, s)
            report["numbers"]["source"] = run_numbers(storage, video, source)
    report["verdict"] = (
        "PASS"
        if report["numbers"]["single"]["complete"]
        and report["numbers"]["parallel"]["complete"]
        and report["single_vs_parallel"]["whisper.json"] == "identical"
        and all(v == "identical" for v in report["single_vs_parallel"].values())
        else "FAIL"
    )
    return report


class FirestoreRuns:
    """``runs/{run}`` in Firestore, created the canonical way (``dev_run.create_run``, as cloud_validate does)."""

    def __init__(self) -> None:
        from google.cloud import firestore

        self.db = firestore.Client(project=dev_run.PROJECT)

    def create(self, video: str, run: str) -> None:
        dev_run.create_run(video, run, client=self.db)

    def exists(self, run: str) -> bool:
        return bool(self.db.collection("runs").document(run).get().exists)


def prepare_runs(storage: Any, runs: Any, mirror: Any, video: str, source: str, new: list[str]) -> None:
    """Before anything is paid for: each new run reuses the source's intake, has its ``runs/{run}``
    document (the jobs record their phase status there; without it every task fails, Dec 2026), and is
    not handed to the cloud flow (no ``orchestrations/{run}.cloud``), so it runs analysis only, here."""
    for run in new:
        dev_run.fork_run(storage, video, source, run, Phase.INTAKE)
        runs.create(video, run)
    missing = [r for r in new if not runs.exists(r)]
    if missing:
        raise SystemExit(f"runs/{', '.join(missing)} not found after creating it: nothing was started")
    cloud = [r for r in new if mirror.is_cloud(r)]
    if cloud:
        raise SystemExit(
            f"{', '.join(cloud)} is handed to the cloud flow: a parity run must not be; nothing started"
        )
    print(
        f"runs ready (intake from {source}, runs/ documents present, not in the cloud flow): {', '.join(new)}"
    )


def main(argv: list[str] | None = None, storage: Any = None, jobs: Any = None, mirror: Any = None,
         runs: Any = None) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video")
    ap.add_argument("--from-run")
    ap.add_argument("--tasks", type=int, default=4)
    ap.add_argument(
        "--max-cost", type=float, default=3.0, help="per run: stop before a step once spend reaches it"
    )
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--single")
    ap.add_argument("--parallel")
    ap.add_argument("--out-dir", default=".", help="where the JSON report goes")
    a = ap.parse_args(argv)
    if storage is None:
        from shree_jobs.runtime import GcsStorage

        storage = GcsStorage()
    if a.check_only:
        if not (a.single and a.parallel):
            raise SystemExit("--check-only needs --single RUN and --parallel RUN")
        report = check(storage, a.video, a.single, a.parallel, a.from_run)
    else:
        if a.tasks < 2:
            raise SystemExit("--tasks must be 2 or more")
        source = a.from_run or find_source_run(storage, a.video)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
        single, parallel = f"parity-{a.video[:8]}-{stamp}-x1", f"parity-{a.video[:8]}-{stamp}-x{a.tasks}"
        if mirror is None:
            from shree_orchestrator.state import FirestoreMirror

            mirror = FirestoreMirror(project=dev_run.PROJECT)
        prepare_runs(storage, runs or FirestoreRuns(), mirror, a.video, source, [single, parallel])

        def go(run: str, tasks: int) -> tuple[str, float, str]:
            flow = orchestrate.build(storage, original=None, name="", out_dir=Path(), tasks=1, max_cost=a.max_cost,
                                     jobs=jobs, analyze_tasks=tasks)  # fmt: skip
            t0 = time.monotonic()
            rep = flow.run(a.video, run, through="analysis")
            return run, round(time.monotonic() - t0, 1), rep.outcome.value

        print(f"{a.video} ({GOLDEN.get(a.video, 'not a golden video')}): intake from {source}; "
              f"analysing {single} (1 task) and {parallel} ({a.tasks} Whisper tasks) at the same time")  # fmt: skip
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda x: go(*x), [(single, 1), (parallel, a.tasks)]))
        report = check(storage, a.video, single, parallel, source)
        report["wall_seconds"] = {r: s for r, s, _ in results}
        report["outcomes"] = {r: o for r, _, o in results}
        for run in (single, parallel):
            orchestrate.retire(
                a.video, run, "whisper parity test (#90): analysis only", storage=storage, mirror=mirror
            )

    out = Path(a.out_dir) / (f"whisper-parity-{a.video[:8]}-{datetime.now(UTC).strftime('%Y%m%d-%H%M')}.json")
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(
        json.dumps(
            {k: report[k] for k in ("single_vs_parallel", "numbers", "verdict") if k in report},
            indent=2,
            default=str,
        )
    )
    if "wall_seconds" in report:
        print("wall time:", report["wall_seconds"])
    print(f"VERDICT {report['verdict']}  (report: {out})")
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
