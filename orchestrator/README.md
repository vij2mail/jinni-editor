# shree-orchestrator

Phases 1-7 of one run as code (M3-01), calling the existing Cloud Run Jobs. Later milestones add the
ADK app and long-running wait (M3-02), the LLM judgment nodes (M3-03..07), guards (M3-08) and the
Agent Runtime deployment (M3-09).

| Module | What it does |
| --- | --- |
| `workflow.py` | `Workflow.run(video, run)`: intake -> analysis -> decisions -> assets -> preflight gate -> render (shimmer, [pro,] final) -> QC gate -> awaiting approval |
| `jobs.py` | `JobRunner` interface; `CloudRunJobs` starts `<job>-job` through the Admin API with `SHREE_JOB_ARGS` and waits |
| `decisions.py` | `DecisionSource` (the LLM nodes plug in here); `FileDecisions` reads the reviewed `scripts/dev/decisions/<video>.json`; `commit` validates and writes `4-decisions` |
| `layout.py` | the work-bucket layout shared with `shree_jobs.runtime` (a test keeps them in step), attempt claims |
| `local.py` | stub jobs on the jobs' real runtime, for tests and `python -m shree_orchestrator demo` |

## How a run behaves

- **State = manifests.** A step is done when its phase manifest exists (all task manifests for a
  parallel render stage). Running a run again resumes at the first unfinished step.
- **Retries.** A failed job is retried (`retries`, default 1) under a new orchestrator attempt, claimed
  create-only as `<phase>/attempt-<n>.orchestrator.json`, so a retry never meets a failed attempt's
  files. Finished render tasks are skipped by the job. At most 10 attempts per phase (`JobArgs`).
- **Failure isolation.** A failure stops only this run, at that step, with the error in the report.
  Gates and invalid decisions are not retried.
- **Spend.** Each step's `cost_usd` comes from its manifest (transcribe.so today, Gemini later).
  `max_cost_usd` stops the run before a step once the recorded spend has reached it.
- **Records.** Gate results go to `gates/<name>.attempt-<n>.json`; Firestore `runs/{run}.phases`
  gets the phases the jobs do not record themselves (decisions, render stages, QC).

## Commands

```bash
uv run python -m shree_orchestrator demo     # phases 1-7 on a temp folder with stub jobs
uv run pytest orchestrator/tests
```

DEV on real recordings (laptop): `scripts\dev\run_video.cmd RECORDING Name [TASKS]`, which runs
`scripts/dev/orchestrate.py` (also `resume VIDEO RUN --original REC --name Name` and `status VIDEO RUN`).
