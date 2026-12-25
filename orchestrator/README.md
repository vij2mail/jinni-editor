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
| `adk_app.py` | the ADK app (M3-02): `WorkflowAgent` advances once per invocation; a running job is a long-running `run_job` call, so the session parks |
| `host.py` | runs the ADK app for callback-api: `start`, `on_event` (duplicate check, then resume the session), `sweep` |
| `state.py` | Firestore `orchestrations/{run}` mirror and `job_events/{message id}` ledger |
| `gcs.py` | create-only Cloud Storage without the media stack |

## How a run behaves

- **State = manifests.** A step is done when its phase manifest exists (all task manifests for a
  parallel render stage). Running a run again resumes at the first unfinished step.
- **One execution per step.** Every start is claimed create-only as `<phase>/attempt-<n>.orchestrator.json`,
  then its execution is recorded as `attempt-<n>.execution.json`. While that execution runs (or is
  being started), every advance only watches it: duplicate events, the sweep and a laptop resume
  never start a second render or transcription.
- **Retries.** A failed job is retried (`retries`, default 1) under the next attempt number, so a retry
  never meets a failed attempt's files; a person's resume allows one more round. Finished render tasks
  are skipped by the job. At most 10 attempts per phase (`JobArgs`).
- **Failure isolation.** A failure stops only this run, at that step, with the error in the report.
  Gates and invalid decisions are not retried.
- **Cost** (`cost.py`, one model for the orchestrator and the delivery report): compute estimate (the
  manifests' task-seconds x the job's Terraform vCPU/GiB x list price) + paid APIs (manifest `cost_usd`:
  transcribe.so, later Gemini). `max_cost_usd` stops the run before a step once the total reaches it.
- **Cloud opt-in.** callback-api advances only runs handed to the cloud flow (`orchestrations/{run}.cloud`,
  set by `orchestrate.py cloud-start` or `POST /runs`). Events of laptop runs and earlier runs are
  acknowledged and left alone; the sweep skips them too.
- **Retire.** `retired.json` in a run's work folder (create-only, `orchestrate.py retire`) means the run is
  never advanced again, by events, the sweep or a resume.
- **Checks are never skipped.** Preflight needs `rules` and `cut`, QC needs `qc`, recorded in
  `gates/<name>.attempt-<n>.json` wherever they ran. Where they are not available (the cloud flow
  until qc-job #25) the run waits; render never starts without a passed preflight. With `cloud_checks`, qc-job
  runs them (preflight stage before render, final stage after it); its report becomes the gate records.

## Commands

```bash
uv run python -m shree_orchestrator demo     # phases 1-7 on a temp folder with stub jobs
uv run pytest orchestrator/tests
```

DEV on real recordings (laptop): `scripts\dev\run_video.cmd RECORDING Name [TASKS]`, which runs
`scripts/dev/orchestrate.py` (also `resume VIDEO RUN --original REC --name Name` and `status VIDEO RUN`).
