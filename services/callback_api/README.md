# callback-api

The orchestrator's event receiver (M3-02), a Cloud Run service in DEV. It hosts the ADK app
(`shree_orchestrator.adk_app`) until it moves to Agent Runtime (M3-09).

| Route | Caller | Does |
| --- | --- | --- |
| `POST /pubsub/job-events` | Pub/Sub push (`job-events-callback`, OIDC as `jinni-events-push`) | skips a delivery already handled (Firestore `job_events/{message id}`), then resumes the run's ADK session: the workflow advances once |
| `POST /sweep` | Cloud Scheduler every 10 min (OIDC as `jinni-sweep`) | advances every active run (a job killed before its event, decisions committed from the laptop) |
| `POST /runs` | (intake-api in M4-01) | starts or resumes a run |
| `GET /healthz` | Cloud Run startup probe | |

No public access: only the two invoker accounts reach it. A 5xx makes Pub/Sub redeliver (10 s to
10 min backoff), then the dead-letter topic after 10 attempts (kept 7 days in
`job-events-dead-letter-hold`). One instance, one request at a time.

After final QC the run waits for a review (M5-03, `shree_orchestrator.approval`): awaiting-approval runs
stay active, so the sweep reads `reviews/` and acts on the newest review of the run's current render
(other render hashes are ignored). Approve (final QC PASS/WARN, no unresolved timing/audio hold, checked
again here) -> delivery (M5-05, `shree_orchestrator.delivery`): create-only, SHA-256-verified copy to
`<project>-shree-output/<video>/completed/` plus a delivery report; `orchestrations/{run}` and `videos/{id}`
become `delivered`. Reject -> the run is closed for good (a later approve is refused and recorded).
Reprocess (also of failed, held and rejected runs; the sweep finds reviews without a recorded outcome in
`review_actions/`) -> confirmed and within budget (`SHREE_MAX_COST_USD` per run, optional
`SHREE_MAX_VIDEO_COST_USD` per video) -> a NEW run from the chosen phase (earlier phases reused, `runs/` +
`orchestrations/` created, `videos/{id}.current_run` moved). Every review gets one recorded outcome.
Nothing is published and nothing is deleted.

Image: `services/callback_api/Dockerfile` (contracts + orchestrator + ADK; no media stack), built by
`.github/workflows/dev-callback-image.yml`, rolled with `scripts\deploy\roll_dev_callback.cmd SHA`.
