# review-ui

The owner's approval page (M5-02, #41). Cloud Run service behind IAP, DEV. Mobile first, server-rendered
(FastAPI + Jinja2), no JavaScript.

| Page | What it shows / does |
| --- | --- |
| `/` | every video with its processing status, step and why (from `videos/`), newest first |
| `/runs/{run}` | where the run stands (`orchestrations/`), phases, **holds** a person must act on (word timing: `5-assets/attempt-<n>.timing-held-task-<i>.json`; audio: `6-render[/<stage>]/attempt-<n>.audio-held-task-<i>.json`) with each moment, the reason and the recommended action; permanent failures; the edit (preview); the final QC (`7-qc/qc_report.json`), its checks, stills sheet, contact sheet and 1:1 crops; decisions so far |
| approve / reject / reprocess | one `reviews/{review_id}` document (`ReviewDoc`), created once, never changed |
| `/runs/{run}/card-drawing` | the card-drawing spans to confirm (owner decision Dec 31, 2026: automatic detection parked): the model's suggestions (`4-decisions/shadow/retakes.json`), earlier confirmed versions (history), the committed decisions' spans, a signed proxy preview with a link per span. Add / remove / correct spans (1.0-240 s, inside the reading, no overlap), a note and "I checked these against the video" -> one NEW `card_drawing_reviews/{review_id}` document (`CardDrawingReview`), created once; the newest is current. No spans also needs "There is no card drawing in this recording" (`no_card_drawing_confirmed`). While the run waits for its decisions: a plain save. Once its decisions are committed (awaiting approval, failed, held, rejected): only "Save and reprocess from decisions" (version + a reprocess `reviews/` record naming it: "Start a NEW run" tick, estimate, budget); the committed decisions never change; approved/delivered renders refused. Until confirmed, the edit has no B-roll and no info cards (new cloud runs start unverified) |
| `/runs/{run}/download` | the **approved** render only: a short-lived signed URL (attachment). Once delivered (M5-05), the URL is for the delivered copy in the **output** bucket, never the work bucket |

| Rule | How |
| --- | --- |
| Only through IAP | every request (but `/healthz`, the startup probe) needs a valid `x-goog-iap-jwt-assertion`: ES256 signature with Google's IAP keys, issuer, audience `SHREE_IAP_AUDIENCE`, expiry. The reviewer is its `email` claim; no other header is trusted. Optional allowlist `SHREE_REVIEWERS`. `SHREE_REVIEW_DEV_USER` skips IAP for local development only and is refused on Cloud Run |
| Never publishes | no route publishes, delivers, copies or uploads anything; the service account cannot write any bucket (objectViewer on work and output). An approval is a record: the final approval node (#42, in callback-api) and delivery (#44) act on it |
| Never deletes | there is no delete action at all (owner decision, Dec 25, 2026: deletes only after an explicit confirmation) |
| Private objects | the preview (60 min) and the download (10 min) are V4 signed GET URLs, signed through IAM signBlob; QC images are streamed by the app, and only files the run's 7-qc manifest lists |
| What was judged | approve and reject carry the render's SHA-256 from the 6-render manifest; the form's hash must match the current render (a stale page is refused). Approve needs a passed final QC (PASS/WARN), no active hold and "I watched the edit"; reject and reprocess need notes; reprocess also names the phase its NEW run starts at (`reprocess_from`: 2-analysis, 4-decisions, 5-assets, 6-render), shows the estimated cost of each start (`shree_orchestrator.budget`), needs the "Start a NEW run" confirmation and is refused over the per-run cap (`SHREE_MAX_COST_USD`). Reprocess is offered on failed, held, rejected and awaiting runs. A rejected run is closed: approve is never offered or accepted again. An approved render takes no further decisions |
| Same-origin forms | POSTs need a same-origin `Origin` / `Sec-Fetch-Site` (IAP's cookie must not let another site post an approval) |

Local run (no IAP, fake identity; reads the real dev project with your own credentials):

```bash
SHREE_PROJECT=jinni-editor-dev SHREE_REVIEW_DEV_USER=you@example.com uv run uvicorn review_ui.app:app --reload
```

Image: `services/review_ui/Dockerfile`, built by `.github/workflows/dev-review-image.yml`; first create with
Terraform `review_image` (+ `reviewers`), later images `scripts\deploy\roll_dev_review.cmd SHA`.
