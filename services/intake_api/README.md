# intake-api

Turns a finished upload into exactly one cloud run (M4-01). Cloud Run service, DEV.

The uploader (laptop #38, phone #116) writes the original to `shree-raw/<videoId>/` first and
`manifest.json` last. The raw bucket's OBJECT_FINALIZE notifications go to Pub/Sub `raw-uploads`; the
subscription `raw-uploads-intake` pushes them unwrapped (the object resource as the body) to `POST /`, with an
OIDC token as `jinni-uploads-push`, retry 10 s–10 min, dead letter `raw-uploads-dead-letter` after 10 attempts (#37).
New runs wait at decisions for reviewed decisions until the AI decisions are approved.

| Rule | How |
| --- | --- |
| Only real manifests | `<32 hex>/manifest.json` in the raw bucket; anything else is ignored |
| Upload intact | the original exists, with the manifest's size and SHA-256 (hashed from the bucket, streamed) |
| One run per file | `uploads/{sha256}` is created create-only. Only the very object accepted before (same URI, size and object generation) skips verification: a redelivered event or re-sent manifest just re-checks its run. Everything else is hashed **before** it is classified: a claimed hash proves nothing |
| No double processing | verified bytes already accepted under another video id are `duplicate`; another file under a known video id is `conflict`; bytes that do not match their manifest are `rejected` even when the claimed hash is known; none of them starts anything |
| Failure isolation | a bad upload is `rejected`, recorded and acknowledged (Eventarc does not retry it); other uploads are unaffected |
| Start | `videos/{id}` + `runs/{run}` (create-only; run id = `auto-<video8>-<sha8>`), `orchestrations/{run}` cloud + active, then callback-api `POST /runs`; if that call fails, the 10-minute sweep starts the run |
| Trace | every manifest handled: `upload_events/{video}-{generation}` with its outcome |

Routes: `POST /` (Eventarc CloudEvent), `POST /manifests` `{bucket, name}` (manual re-run), `GET /healthz`.
No public access. Image: `services/intake_api/Dockerfile`, built by `.github/workflows/dev-intake-image.yml`,
rolled with `scripts\deploy\roll_dev_intake.cmd SHA`.
