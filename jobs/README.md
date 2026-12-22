# shree-jobs

Cloud Run Job entry points: intake, analyze, assets, render, qc (M2).

## Runtime (`shree_jobs.runtime`, M2-02)

Every job writes only a work function; the runtime does the rest:

```python
from shree_jobs.runtime import JobContext, run


def work(ctx: JobContext) -> None:
    (wav,) = ctx.phase_manifest(Phase.INTAKE).outputs
    audio = ctx.fetch(wav)  # downloaded, SHA-256 checked, recorded as an input
    (ctx.out_dir / "pauses.json").write_text(...)
    ctx.cost_usd += 0.0


raise SystemExit(run(sys.argv[1:], work))  # JobArgs from --args-json or SHREE_JOB_ARGS
```

1. `runs/{run_id}.phases.<phase>`: attempts + 1, started_at (single-task phases only).
2. If `<work_prefix>/<phase>/manifest.json` exists and its outputs match: **skipped**, same outputs announced.
3. Otherwise `work(ctx)`; every file in `out_dir` goes to `<phase>/attempt-<a>.<t>/...`, create-only
   (`if_generation_match=0`), SHA-256 in the object's metadata.
4. The phase manifest (`PhaseManifest` contract) is written last, create-only. If another run wrote it
   first, that run's result is used.
5. Status `succeeded` / `skipped` / `failed`, run cost, and a `JobEvent` on Pub/Sub `job-events`.
   A failure is recorded and announced, then the task exits non-zero so Cloud Run can retry it.

Multi-task executions (render chunks) write `manifest.task-NNN.json` and `task-NNN/` folders, and leave
Firestore status to the orchestrator, which follows their events.
