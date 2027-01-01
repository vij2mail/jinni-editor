# CLAUDE.md: jinni-editor

Context for any Claude Code session working in this repo. Read this first; it is kept short on purpose.

## What this is

`jinni-editor` turns a raw recording from the YouTube channel **TAROT WITH SHREE 111** (presenter: Shree,
i.e. Seema Vijay) into an approved, branded edit, automatically, on Google Cloud. Owner: Vijay Lucky
(GitHub `vij2mail`). The editing logic already works as laptop scripts; this repo productionises it.

- Plan (milestones + 52 issues): GitHub milestones M0-M7, and the doc
  https://claude.ai/artifact/Hd8pJe26iPS2EwcvvWVWrE
- Architecture whiteboard (pipeline, HLD, LLD pages): https://claude.ai/artifact/YBUes3Dn1Hqx6CEQaNdBQ5
- Pick work from the lowest open milestone. Issue titles start with their plan id, e.g. `[M1-04]`.

## Working rules (do not break)

- **Never merge PRs.** Vijay merges. Open a PR, get `ci-ok` green, then tell him the PR number, what it
  changes and that it is ready.
- `main` is protected (PR required, `ci-ok` required and up to date, linear history, applies to admins).
  Branch names: `feat/m1-pauses`, `fix/...`, `chore/...`, `docs/...`. Put `Closes #N` in the PR body.
- Repo settings and branch protection can only be changed from Vijay's machine:
  `scripts/github/apply-repo-settings.ps1`. Labels/milestones/planned issues: edit
  `scripts/github/plan.json`, then `uv run python scripts/github/sync.py --repo vij2mail/jinni-editor`.
- Every issue gets one `type:`, one or more `area:`, one `priority:` label, plus `ai:llm`/`ai:ml` when a
  model is involved. `status:on-hold` = parked on purpose (e.g. M7-02 Gate 1).
- Never commit media, keys, Terraform state or files over 5 MB (hooks + CI block them). Media lives in
  Cloud Storage.
- A change to `contracts/` must re-export schemas: `uv run python -m shree_contracts.export`.
  Removing a field or making one required is a breaking change: bump `schemaVersion`.
- Never overwrite: every Cloud Storage write uses `if-generation-match: 0`; originals are never modified;
  approved outputs are never replaced.
- Dependency audit: no global ignores. Temporary exceptions only in `security/audit-exceptions.json`
  (dev scope, owner-approved, expire within 30 days). Production never takes exceptions: any prd
  deployment must pass `.github/workflows/prd-release-gate.yml` (blocked while CVE-2026-137940 is open).

## Commands

```bash
uv sync --all-packages                 # all workspace packages + dev tools (Python 3.12)
uv run pre-commit install              # once per clone
uv run pytest                          # unit tests (markers: golden, llm)
uv run pre-commit run --all-files      # same hooks CI runs in "lint"
uv run mypy                            # strict on shree_contracts
uv run python -m shree_contracts.export [--check]
terraform -chdir=infra/envs/dev init -backend=false && terraform -chdir=infra/envs/dev validate
uv run python -m shree_orchestrator demo   # phases 1-7 with stub jobs (resume, retries, decisions wait)
```

DEV runs on real recordings: `scripts\dev\run_video.cmd RECORDING Name [TASKS]` (laptop; wraps
`scripts/dev/orchestrate.py run|resume|status|cloud-start`). Resumable: finished steps come from the manifests.
Cloud flow (M3-02): `job-events` -> callback-api -> ADK session resumes -> `Workflow.advance`; a 10-min sweep
advances active runs. Only runs handed over with `orchestrate.py cloud-start` (`orchestrations/{run}.cloud`)
are touched; `orchestrate.py retire` stops a run for good. qc-job runs the checks in the cloud (#25): stage `preflight`
(rules + cut) before render, final stage (render vs original, read through read-only bucket mounts) after it;
callback-api uses them when `cloud_checks` is on, otherwise they wait for the laptop.
Smoke test: `scripts\dev\cloud_smoke.cmd` (`--run RUN --check-only` / `--resume`). Full validation (checks on,
HQ_1080 render, final QC, ledger, cost/time, awaiting approval; budget-capped): `scripts\dev\cloud_validate.cmd`.
Cost = compute estimate + paid APIs (`shree_orchestrator.cost`), the same in the orchestrator and the delivery report.
Parallel Whisper (#90, parked Dec 30: production stays single-task): `analyze_tasks` > 1 (callback-api `SHREE_ANALYZE_TASKS`, `orchestrate.py --analyze-tasks`; default 1)
runs stage `2-analysis/whisper` first: task i decodes chunks i, i+N, ... into the shared `whisper-cache/`, task 0 also gets the
transcript; the analyze run then decodes nothing and reuses it (byte-identical files). `timings.json` per run. Check:
`scripts\dev\whisper_parity.cmd VIDEO`; explain a difference: `scripts\dev\whisper_diff.cmd VIDEO RUN_A RUN_B` (read-only).
Every chunk is decoded with its own seed (`whisper.chunk_seed`, from its boundaries, set right before each decode):
the temperature fallback samples, and unseeded it gave other words on every execution (Gemini parity, Dec 28).
Ingestion (M4): shree-raw OBJECT_FINALIZE -> Pub/Sub `raw-uploads` (bucket notification) -> authenticated push
(retry, dead letter) -> intake-api (only `<id>/manifest.json` counts): size + SHA-256 checked,
`uploads/{sha256}` create-only (one run per file; duplicates, conflicts and bad uploads start nothing) -> cloud run.
New runs wait for reviewed decisions (no AI decisions until approved). Trigger test: `scripts\dev\ingest_smoke.cmd`.
Laptop upload (M4-01, #38): `scripts\dev\upload.cmd FILE...` (resumable sessions in `~/.jinni-uploader`, create-only,
size + MD5 verified, manifest last; same file again = `already_uploaded`; one failure never stops the batch).
Deterministic job failures (`permanent = True` on SectionError, IntakeError, IntegrityError) are recorded as
`attempt-<n>.failed-task-<i>.json`, end the task without an error exit (no Cloud Run retry) and stop the run (no
orchestrator retry; only a person's resume tries again). Transient errors still raise and are retried.
A missing `runs/{run}` document is permanent too (`RunDocMissingError`): create runs with `dev_run.create_run`
before starting jobs (whisper_parity and cloud_validate do). Every failed task attempt writes
`attempt-<n>.spent-task-<i>.<a>.json` (its seconds): the cost model and the spend cap count it (no manifest).

Approval + delivery (M5-03/05, `shree_orchestrator.approval`, `.delivery`): after final QC the run waits (active) for
the newest `reviews/` record of ITS current render (other render hashes ignored). Approve only with final QC PASS/WARN
(never ACCEPTED) and no unresolved hold (re-checked in the node) -> create-only, SHA-256-verified copy to
`<project>-shree-output/<video>/completed/` + delivery report -> `delivered` (`DeliveryRecord` on videos/orchestrations);
other bytes there = permanent refusal. Rejected runs are CLOSED for good (later approves refused + recorded, even
after a resume). Reprocess (failed, held, rejected or awaiting runs; confirmed, notes, budget-checked by
`shree_orchestrator.budget` vs the per-run cap) always forks a NEW run at `reprocess_from` (`fork.py`); the sweep acts
on reviews of stopped cloud runs (no laptop). Every review gets ONE outcome, create-only: `approval/reviews/<id>.json`
+ Firestore `review_actions/`. review-ui downloads the output copy once delivered. No publish, no delete path.

End-to-end (M5): offline in CI `orchestrator/tests/test_e2e_flow.py` (+ `test_e2e_card_drawing.py`) (uploader -> intake-api -> callback-api -> stub jobs
-> reviewed decisions + 4 shadow nodes on a fake model -> review-ui with IAP -> approval -> delivery; holds, QC FAIL,
reject, reprocess, idempotent delivery, create-only). On DEV (person-run, capped, stops at awaiting approval):
`scripts\dev\e2e_dev.cmd` (+ `--check-only`, `--after-approval --signed-url`); prerequisites in `docs/e2e-dev.md`.

LLM nodes (M3-03..06) run in SHADOW mode first (owner decision, Dec 25): `shree_orchestrator.nodes` (model answers
quotes, code converts them to times and validates); `ShadowDecisions` writes `4-decisions/shadow/<node>.json` next
to the reviewed decisions, which stay the authority. Off unless `SHREE_SHADOW_NODES` lists a node (paid calls;
model id `SHREE_LLM_MODEL_PRO`/`_FLASH`, price `SHREE_LLM_PRICE_<TIER>`). Score offline: `scripts/dev/shadow_eval.py` (`--oracle`:
perfect answers from the reviewed decisions = the pipeline's ceiling). Each paid run keeps its own answers (`.shadow/answers/<node>-<set>-<UTC time>/`);
the fingerprint covers the node module and `timeline.py`. Owner rules (Dec 31): every shadow node stays OFF in the DEV cloud
service until its own evaluation passes (`services/callback_api/tests/test_shadow_off.py`); chapters needs 100% correct
signs and allows ONE sun-sign panel timing miss per set (Libra exception, `evals/shadow/criteria_chapters.json`). Nodes: `retakes` (FROZEN at retakes-v1, owner decision Dec 31: module sha256[:12] 474ef4ecc67a,
guarded by a test; judged on retakes alone, a false cut fails on ANY recording; automatic card-drawing detection is PARKED,
its scores are reported against unchanged thresholds but no longer decide; v2's prompt lives in git history, PR #170),
`chapters`, `card-text` (#31: every
number/month/year/sign/initial on a line must be in the words it quotes; contacts only from `channel/reference.md`),
`broll` (#32: emotion folder + clip from the library `broll/` listing); the last two also get the reviewed card_drawing,
B-roll, cards and sun-sign panel to keep clear of.

Card drawing (owner decision Dec 31, 2026): automatic card-drawing detection is PARKED; spans come from a manual
review in review-ui (`/runs/{run}/card-drawing`: suggestions from `4-decisions/shadow/retakes.json`, earlier versions
or the committed spans; add/remove/correct, 1.0-240 s, inside the reading, no overlap; note + "I checked these against
the video"). Each save is a NEW create-only `card_drawing_reviews/` record (`CardDrawingReview`; newest wins, history
kept, no delete). When decisions are committed (`ReviewedCardDrawing` in `orchestrate.py`/callback-api, `dev_run
seed-decisions`, `e2e_dev`) the newest record for the recording supplies `card_drawing` with
`card_drawing_status: confirmed` + `card_drawing_review`. Reviewed decisions files stay `confirmed` on laptop runs (the default,
omitted when serialised: legacy bytes and the golden graph unchanged). `unverified` -> the plan builder places NO
B-roll and NO info cards (noted in plan/effects notes and validation.json; QC WARN, not FAIL) and the card-text and
broll shadow nodes are skipped (no paid call). Confirmed: B-roll never over a span, and assets-job
(`Inputs.cards_clear_of_card_drawing=True`; off in the golden tests) skips any info card that would show during one.
Owner decisions Dec 31, 19:54: (1) NEW CLOUD RUNS default to `unverified`. A cloud run = callback-api's runs (intake-api,
`cloud-start`, reprocess forks: `orchestrations/{run}.cloud`) and every commit that hands one over (`e2e_dev`, `cloud_smoke`,
`cloud_validate`, `dev_run seed-decisions --cloud`/already-cloud run, `orchestrate.py` for a cloud run):
`ReviewedCardDrawing(cloud=...)` confirms only via the newest review or a decisions file that itself states
`"card_drawing_status": "confirmed"` (`explicitly_confirmed`: the key in the file; the contract default does not count).
Laptop-only runs keep the default (bytes unchanged). (2) Zero spans need `no_card_drawing_confirmed` ("There is no card
drawing in this recording", `CardDrawingReview` schema v2; a v1 record with no spans confirms nothing). (3) Once a run's
decisions are committed, review-ui offers only "Save and reprocess from decisions": the version + a reprocess
`ReviewDoc.card_drawing_review` (confirm, estimate, budget); the approval node forks (intake + analysis reused), commits
the old decisions with the newest confirmed version into the NEW run (create-only) and hands it over; assets/render/QC
run again; old decisions and delivered outputs never change. (4) e2e: `orchestrator/tests/test_e2e_card_drawing.py`.

CI (`.github/workflows/ci.yml`): path-filtered jobs `lint`, `unit tests`, `contracts`, `media golden checks`,
`orchestrator evals`, `docker build (shree-media)`, `terraform`, `security`, all gathered in the one required
check **`ci-ok`**. Any change under `.github/workflows/` runs every job.

## Layout

| Folder | Package / target | Notes |
| --- | --- | --- |
| `contracts/` | `shree_contracts` | Manifest, Plan, EffectsPlan (v3 + `pro`), EDL CSV, analysis files (pauses, words, sentences, sections), JobArgs, JobEvent, VideoDoc, RunDoc; schemas in `contracts/schemas/`; real golden packages in `contracts/tests/fixtures/` |
| `media/` | `shree_media` | Port of the laptop scripts (M1). Pure functions, no cloud calls |
| `jobs/` | `shree_jobs` + `jobs/Dockerfile` (`shree-media` image) | Cloud Run Jobs: intake, analyze, assets, render, qc (M2) |
| `orchestrator/` | `shree_orchestrator` | Workflow of phases 1-7 over the jobs (M3-01); ADK app on Agent Runtime (M3-02, M3-09) |
| `services/` | `intake_api`, `callback_api`, `review_ui` | Cloud Run services (callback-api M3-02; M4, M5) |
| `infra/` | Terraform | `modules/{project_base,storage,core,jobs,ci_deploy,orchestration,ingest}` (orchestration, ingest: dev only), `envs/{dev,prd}`, provider `hashicorp/google ~> 8.12` |
| `evals/` | `shree_evals` | Golden videos + LLM node evals |
| `tools/jinni_uploader/` | `jinni_uploader` | Laptop upload to `shree-raw` (M4) |

## Architecture (decided)

- Trigger: Jinni (Vijay's local tool) uploads original + `manifest.json` (written last) to `shree-raw`
  -> Eventarc -> `intake_api` verifies SHA-256, creates `videos/{id}` in Firestore, starts a run.
  Cloud Storage replaces Google Drive for delivery.
- Orchestrator: ADK on Agent Runtime. Phases 1-7 are a fixed workflow in code; the LLM is used only in
  6 judgment nodes (chapters + sun sign, retakes, card-drawing pauses, card text, B-roll moments, QC of
  stills), each returning JSON that code validates. Long waits use long-running tools; job events resume.
  State lives in the work bucket (phase manifests + create-only attempt claims, so a step never runs
  twice); Firestore `orchestrations/` mirrors it and `job_events/` drops duplicate deliveries. Until
  M3-09 the ADK app runs inside callback-api (DEV).
- Work: Cloud Run Jobs from one image. Render is split into parallel chunks; keep every task under 1 h
  (GPU task timeouts are documented as 1 h on one Google page and 12 h on another).
- Storage: buckets `<project>-shree-{raw,work,library,output}` (work auto-deletes after 30 days),
  Firestore (`videos`, `runs`), Pub/Sub `job-events` (+ dead letter), Secret Manager
  (`transcribe-so-api-key`, `kling-api-key`).
- GCP: two projects (dev, prd), region **us-central1**. CI deploys to dev on merge; prd is manual.
- Models: Gemini (Pro tier for chapters/retakes/card text, Flash tier for B-roll picks/QC). ASR:
  **transcribe.so** for the first build behind an ASR adapter; Chirp 3 (`us` endpoint, hi-IN, 20-min chunks
  with word timestamps) is tested later (M7-01). Whisper (faster-whisper medium) runs inside analyze-job;
  its model is not in the image but read from the library bucket (`models/`, read-only Cloud Storage
  mount at `/mnt/models`, SHA-256 checked; pins in `media/shree_media/data/models.json`).
  MediaPipe (Shimmer filter) runs inside render-job. Veo optional later, replacing Kling.
- Human gate: final approval only (review_ui behind IAP). Gate 1 (transcript review) is on hold.

## Editing rules the code must keep (from the approved edits)

- Channel/brand: on screen she is **Shree**. Never use anything from Bharti Singh / The Divine Tarot
  (style reference only). Contacts only from the channel reference file in `shree-library`
  (Instagram @shree_miracle, Facebook Psychic Drishty, email shreetarotreadings@gmail.com). No WhatsApp or
  phone number anywhere. No avatars.
- Protected, effect-free sections: intro, welcome card, DISCLAIMER, THANK YOU end card (incl. its
  dissolve). No beauty filter, grade or overlay there; found frame-exactly per video.
- Silence/pause removal is OFF by default (owner decision, Dec 2026; `SHREE_SILENCE_REMOVAL=on` on
  assets-job turns it back on): a silence is often her shuffling, arranging, selecting or showing cards.
  The timeline is the original's except confirmed retakes (clearly repeated or abandoned takes; keep the
  intended complete take; never an uncertain one). Natural self-corrections and card handling stay.
- B-roll never covers card drawing, selection, reveal or display (the `card_drawing` spans).
- Info cards may stay on screen over B-roll (owner decision Dec 31, 2026: non-obstructive, same panel place;
  `card_text.AVOID_BROLL = False`), never during card drawing.
- **Shimmer** beauty preset on the reading only; natural skin tones (grade must not make skin paler).
- **Narration-synchronized B-roll**: never a fixed duration. Start with the phrase, fade out at or before
  the sentence end, return to Shree for the next sentence; skip phrases under ~2 s or with unclear
  boundaries. B-roll: real people aged 20-40, emotion-matched, muted, no watermark.
- Virtual cameras never upscale (owner decision, Dec 2026; `shree_media.render.profile.framing`): a crop needs
  `source_height / zoom >= delivery_height`. 1080p delivered at 1080p = original framing, no digital zoom or
  push-ins (jump cuts stay hard cuts in pauses, as in the approved edits). A 4K source delivered at 1080p may
  use eye-anchored crops 115/125% from its own pixels. Camera cuts only inside pauses >= 0.25 s; greeting and
  card drawing stay wide.
- Render profile `HQ_1080` (render-job): colour-exact BT.709/TV-range conversions with accurate rounding at
  every stage hand-off, 4:4:4 CRF 8 intermediates, one mild sharpen (0.12) on the final framing, final x264
  slow CRF 16 yuv420p tagged BT.709. `LAPTOP` stays only for the golden regression tests.
- Keyword text only for months/years actually spoken; never while a card or B-roll is on screen.
- Audio on `HQ_1080` (M2-13, `shree_media.mastering`): source-faithful, no voice chain (its compressor cost
  4-6 dB of speech-to-noise). assets-job writes `audio_segments.json`: the shared pre-produced opening found
  by a pinned reference (`data/openings.json`, file in shree-library `models/openings/`, SHA-256 checked;
  never fixed timestamps) and her narration. Each segment gets one closed-loop static gain to -16 LUFS;
  protected sections stay at their recorded level (smooth limiter only); a fast 4x limiter (delay measured
  and removed) keeps the AAC encode <= -1.5 dBTP; owner-approved `audio_rides` from decisions.json.
  The render muxes that track as encoded and is published only if the full audio QC passes on the encoded
  file (every segment +-0.5 LU, true peak, residual <= -25 dB in EVERY 20 s window of the reading vs the
  original at its intended gain, lag 0 samples, speech-to-noise within 3 dB per segment, protected
  correlation >= 0.98). Owner-approved transient rule: isolated < 100 ms events where the original exceeds
  full scale leave the residual (reported, <= 12 dB reduction). Anything else over the limit holds the
  render (permanent, not retried; `6-render/attempt-<n>.audio-held-task-<i>.json` lists the moments): a
  person listens, then adds `audio_rides` or `audio_accepts` (accepted moments only leave the residual) and
  resumes. QC never applies a ride. qc-job's final stage repeats the same QC. ffmpeg is pinned (6.1.2,
  `data/ffmpeg.json`, built by `scripts/ffmpeg/build.sh`): Debian's 5.1 rejected `framelog=quiet`, which
  gave the -35 LUFS renders. `LAPTOP` keeps the voice chain for the golden tests. Delivered edits from
  before M2-13: `scripts/dev/audio_repair.py --batch` (create-only).
- Final render from the ORIGINAL recording, original resolution; the proxy is only for previews.

## Hard-won technical lessons (keep them in the port)

- Word timing on the cloud profile (Dec 30, 2026; `shree_media.align.CLOUD`, analyze-job): Whisper sometimes
  skips speech and stretches one word over it (Gemini single-task run: 8.2 s); such words (> 2 s) never anchor,
  words between anchors go on the speech clock, cue-stacked transcript words are spread at 4 words/s. `LAPTOP`
  keeps the old behaviour for the golden references. assets-job then runs `shree_media.timing_qc`: >= 5 words
  in < 0.25 s or a subtitle > 75 chars/s holds the run (permanent; `5-assets/attempt-<n>.timing-held-task-<i>.json`
  lists start/end, reason, action); a person retimes or adds `timing_accepts` to decisions.json and resumes.
  Regression: timing-v1 package (9 DEV recordings + Gemini pair) in the golden bucket.
- transcribe.so word/cue timestamps drift up to ~25 s. Build an audio-anchored timeline: unprompted
  Whisper medium word times + silencedetect pauses (-35 dB, >= 0.18 s) + transcript text aligned onto it
  (monotonic DP over matched words, forced anchors, pause-aware redistribution). Prompted Whisper copies
  the prompt: do not prompt it.
- Time video by frame index (`setpts=N/(fps*TB)`), audio by sample count (48 kHz, 1600 samples/frame at
  30 fps). Intermediates from chunked runs have irregular PTS; using PTS caused 6-18 ms drift per cut.
- Verify every render: frame count, audio length, cross-correlation A/V lag <= 1 frame at several cut
  points (target 0 ms), picture alignment on normalised frames by frame index (not `-ss` seeking).
- The voice chain's `afftdn` delays audio by 1200 samples (25 ms): measure and trim it. Apply the voice
  chain to the reading only; static gain to -15 LUFS, limiter 0.8.
- Run two big models at once and the 8 GB box OOMs; run heavy steps sequentially or chunked/resumable.
- Golden videos: Gemini `fd8bc9bdad744be4b90b29f5220e784a` (reading starts frame 475 = 15.833 s, end card
  dissolve 853.033 s) and Cancer `806f84b81b9a403ba2d08a430cd56f2c` (retake cut 94.75-99.65 s, end card
  867.433 s). Their approved v3 packages are the M1-11 fixtures.

## Where the code to port lives (Vijay's laptop)

`C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop\`:
- `Oprations\Proxies\<videoId>\`: `plan_v3.json`, `effects-plan_v3.json`, `effects-plan_pro.json`,
  `subtitles_v3.srt`, `render_edit_v3.py`, `render_edit_pro.py`, `pro_pass.py`, `assets_v3\`, `EDL_pro.csv`
- `tools\pro\` (preset_pro.json, director.py, pro_pass.py, textfx.py), `tools\beauty\`
  (beauty_engine_v2.py, presets incl. Shimmer.json, face_landmarker.task)
- Library assets (B-roll by emotion, Horoscope emblems, logo, fonts, intro, music) under `Workshop\`;
  they move to `shree-library` in M4-04.
Ask Vijay to share the folder (or attach files) before porting; do not guess file contents.
