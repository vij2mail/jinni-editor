# upload-api (M4-06): phone batch upload

An upload page for the phone, behind IAP (Google sign-in; only `uploaders` get in, and the app checks the
signed IAP header and the allow-list again). Choose several videos; each goes on its own:

1. **SHA-256 on the phone** (plain JS, `static/sha256.js`). Video id = SHA-256[:32], the same as the
   laptop uploader (#38): the same recording is one video wherever it comes from.
2. **Session**: `POST /api/uploads` returns a create-only resumable session (`ifGenerationMatch=0`,
   bound to the page's origin) for `<id>/<name>` in shree-raw. Already uploaded → nothing is sent.
3. **Bytes straight to Cloud Storage** in 16 MiB chunks with per-video progress. After any error (or a
   reload, or the next day) the server asks Cloud Storage how many bytes it holds and the upload continues
   there; an expired session (one week) is replaced. An object already there is never replaced.
4. **Complete**: the server checks the stored size, probes the original with ffprobe (the phone has no
   stream info; HDR is refused here, before anything starts) and writes `manifest.json` **last**,
   create-only. Its finalize event starts intake-api, which checks size + SHA-256 and starts one run;
   that run waits for reviewed editing decisions.
5. **Status** per video, every 30 s: processing state from `videos/{id}`, including permanent failures
   the orchestrator records even when job events were lost (#122), and uploads intake-api refused
   (`upload_events`). If nothing has picked up a manifest after 10 minutes the page offers
   *Start processing now*, which hands it to intake-api directly (idempotent: one file, one run).

One failed video never stops the others. The phone must keep the page open while uploading (the page
keeps the screen awake where the browser allows).

Setup (DEV, once): `scripts\dev\setup_upload_iap.cmd`, then `upload_image` + `uploaders` in
`infra/envs/dev/terraform.tfvars`, plan, review, apply. Later images: `scripts\deploy\roll_dev_upload.cmd <sha>`.
