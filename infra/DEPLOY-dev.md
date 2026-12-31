# Dev deployment and smoke test (M2-10)

Applies to **jinni-editor-dev** only. Production is never touched by these steps; prd needs its own
approval and must pass `.github/workflows/prd-release-gate.yml` first.

The whole chain (upload -> intake -> phases 1-7 -> review-ui approval -> delivery) is checked with the
end-to-end runbook **[docs/e2e-dev.md](../docs/e2e-dev.md)**; the complete deployment and validation order is
**[docs/dev-checklist.md](../docs/dev-checklist.md)**.

## What gets created

`terraform -chdir=infra/envs/dev plan` on `main` after M2-10 merges shows **3 to add, 1 to change,
0 to destroy** now that the 8 M2-07 resources are applied (on a fresh project: 11 to add, 1 to change).
The rows marked M2-07 below already exist in dev:

| Resource | From | What it is |
| --- | --- | --- |
| `google_cloud_run_v2_job` × 5 | M2-07 | intake-, analyze-, assets-, render-, qc-job (placeholder image, deletion protection) |
| `google_service_account.analyze` | M2-07 | `jinni-job-analyze` |
| `google_storage_bucket_iam_member.analyze_library_read` | M2-07 | read-only (`objectViewer`) on the library bucket |
| `google_pubsub_topic_iam_member.analyze_publish` | M2-07 | publish to `job-events` |
| `google_service_account.deploy` | M2-10 | `jinni-ci-deploy`, image push only |
| `google_artifact_registry_repository_iam_member.push` | M2-10 | `artifactregistry.writer` on the `jinni-editor` repository |
| `google_service_account_iam_member.github_main` | M2-10 | only GitHub Actions on `main` may use `jinni-ci-deploy` |
| `google_artifact_registry_repository.images` **(change, in place)** | M2-10 | `docker_config.immutable_tags = true`: a pushed tag can never be moved |

Anything else (another change, any destroy or replace) means the state has drifted: stop and check.

## Steps (cmd, from `C:\SRC\SEEMA VIJAY\jinni-editor`)

### 1. Plan and apply dev

```
git checkout main
git pull
terraform -chdir=infra/envs/dev init
terraform -chdir=infra/envs/dev plan -out=dev.tfplan
terraform -chdir=infra/envs/dev apply dev.tfplan
```

Applying the saved plan applies exactly what you reviewed.

### 2. Publish a tested image (GitHub Actions, Workload Identity, immutable commit tag)

CI's `docker build (shree-media)` job only builds and tests the image; it never pushes. Publishing is
`.github/workflows/dev-image.yml`, in two jobs:

1. **verify** (no cloud credentials): builds the image; lints the Dockerfile (hadolint); runs the offline
   smoke test with Whisper mounted read-only; Trivy fails on any critical fixable vulnerability or any
   secret found in the image; the dependency audit runs (dev scope: only the owner-approved, expiring
   exceptions in `security/audit-exceptions.json`); a CycloneDX SBOM is kept as a run artifact for 90
   days. Pull requests that touch the image run this job too, so the checks are proven before merge.
2. **push** (only on `main`, only after verify passed): rebuilds from verify's build cache and checks
   it is the very image verify tested (same image ID); signs in through Workload Identity as
   `jinni-ci-deploy` (no keys; only `main` may use it; it can only push images); pushes
   `us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/shree-media:<40-char commit sha>`.
   Tags are immutable, so a commit tag always names that one build; a re-run does not push again.
   The run summary shows the tag and the digest.

`main` only accepts merges with `ci-ok` green, so every published commit has also passed CI.

After the apply in step 1 (the push that runs on the M2-10 merge itself fails if the account does
not exist yet; just run it again):

```
gh workflow run dev-image.yml --ref main
gh run watch
gcloud artifacts docker images list us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/shree-media --include-tags --limit 5
```

### 3. Roll the image into the five jobs (without fighting Terraform)

Terraform creates the jobs and owns everything about them except the image
(`lifecycle { ignore_changes = [image, client, client_version] }`). Roll the image with:

```
scripts\deploy\roll_dev_image.cmd <commit sha>
terraform -chdir=infra/envs/dev plan
```

The script finds the digest of the commit tag and points all five jobs at `...shree-media@sha256:...`
(DEV project only, hard-coded). The plan afterwards must say **No changes**. Never change CPU,
memory, timeouts, service accounts, mounts or env with gcloud: change Terraform.

Then run the smoke test on Cloud Run:

```
gcloud run jobs execute analyze-job --region us-central1 --project jinni-editor-dev --args=smoke --wait
```

`--args=smoke` replaces the job's usual argument for this one execution only (no lasting change).

### 4. Check the result

```
gcloud logging read "resource.type=cloud_run_job AND resource.labels.job_name=analyze-job" --project jinni-editor-dev --freshness=30m --limit 50 --format="value(textPayload)"
```

Pass = the execution succeeded and the log shows:

```
whisper: /mnt/models/whisper/faster-whisper-medium/08e178d.../ not writable, SHA-256 ok
whisper: medium int8 loaded and ran in ... s
mediapipe: face landmarker ok
opencv 5.1.0; raqm ok; ffmpeg version 5.1.x ...
```

This proves, on Cloud Run: the read-only mount at `/mnt/models` works, `jinni-job-analyze` can read
the model, every model file matches its pinned SHA-256, the job cannot write the model folder,
Whisper loads and runs, and the Face Landmarker, OpenCV, Raqm and ffmpeg work in the deployed image.

Typical failures: `model not found at /mnt/models/...` (mount or `only-dir`), `403`/permission
denied (library IAM), `SHA-256 ..., pinned ...` (bucket copy differs from the pins), image pull
error (step 2 not done or wrong tag).

### Undo

The jobs cost nothing while idle. To go back to an earlier build, roll its commit:
`scripts\deploy\roll_dev_image.cmd <earlier commit sha>` (published images are kept).
Removing the jobs needs `deletion_protection = false` applied first, then removing the module.

## Running costs (list prices, us-central1)

- **Idle:** Cloud Run Jobs bill only while an execution runs, so five idle jobs cost $0.
- **One smoke run:** analyze-job, 4 vCPU and 8 GiB for about 4 minutes: about 960 vCPU-seconds and
  1,920 GiB-seconds, roughly $0.02, and inside the monthly free tier.
- **Storage:** the Whisper copy in the library bucket (1.43 GiB) costs about $0.03 a month; the
  images in Artifact Registry (about 0.47 GB each, mostly shared layers; nothing deletes them yet) cost cents a month
  beyond the free 0.5 GB.
- **A real video, later (rough, to be measured in M2-03..06):** about 24,000 vCPU-seconds and 77,000
  GiB-seconds for intake, analyze, assets, render and qc together, about $0.60 at list price; the
  free tier covers the first few videos a month.
- Same-region traffic (bucket to job, registry to job) is free. The dev budget ($50) alerts at 50, 90
  and 100%.

## Validate intake, analyze and assets in DEV (before the M3 orchestrator)

Uses `scripts\dev\dev_run.cmd`. It targets `jinni-editor-dev` only, every write is create-only,
and each run id has its own work folder. Prerequisites:
- the M2-03/M2-04 Terraform is applied (9 IAM grants);
- an image built from main is rolled out to the jobs (`scripts\deploy\roll_dev_image.cmd`);
- the library is seeded (`scripts\library\seed_library.cmd upload`, M4-04);
- `gcloud auth login` and `gcloud auth application-default login` are done.

```
set V=fd8bc9bdad744be4b90b29f5220e784a
set R=dev-gemini-01
scripts\dev\dev_run.cmd upload-raw %V% --workshop "C:\SRC\SEEMA VIJAY\claude_Edited_videos\Workshop"
scripts\dev\dev_run.cmd create-run %V% %R%
scripts\dev\dev_run.cmd execute intake %V% %R%
scripts\dev\dev_run.cmd execute analyze %V% %R%
scripts\dev\dev_run.cmd seed-decisions %V% %R%
scripts\dev\dev_run.cmd execute assets %V% %R%
scripts\dev\dev_run.cmd status %V% %R%
scripts\dev\dev_run.cmd validate-assets %V% %R%
scripts\dev\dev_run.cmd render %V% %R% --tasks 8
scripts\dev\dev_run.cmd status %V% %R%
```

`render` runs render-job three times: `shimmer` (8 tasks), `pro` (8 tasks, when the effects-plan has
a grade or virtual cameras), then the final step (1 task). The final step only keeps a render whose
verify passes (frame count, A/V length, audio sync <= 1 frame, picture on the planned frame), and
writes `6-render/.../<video>_edited.mp4` and `render_report.json`. Cost (list prices, 8 vCPU / 16 GiB):
0.0648 USD per vCPU-hour of task time plus 0.0072 USD per GiB-hour (about 0.63 USD per task-hour at
8 vCPU / 16 GiB, before the free tier); each execution logs its task time.

`execute` starts the job through the Cloud Run Admin API with this run's JobArgs and waits for it
(no `gcloud` subprocess, so the JSON arguments survive Windows' cmd.exe). `validate-assets` compares
the package with the approved edit in `contracts/tests/fixtures/<video>/`, using the same standard as
the golden tests. It prints PASS/WARN/FAIL per check and writes `assets-validation-<video>-<run>.json`.

`seed-decisions` writes the fixed `scripts/dev/decisions/<video>.json`, which is Gemini's approved v3 decisions
(cards, card-drawing pauses, narration-synchronized B-roll moments, sign panel, subscribe), as phase
`4-decisions`. It stands in for the LLM nodes, so the assets job is tested on its own. analyze reuses
the existing transcribe.so transcript of this recording, so nothing is paid.

Pass: every phase shows `done` and `validate-assets` reports PASS. WARN means a small difference to
the approved edit that is explainable (for example a keep-range edge 2-5 frames away, because the cloud
run detected its own pauses); read the detail column. The
effects-plan keeps the effect-free intro, welcome, DISCLAIMER and THANK YOU sections, and the beauty
block shows the Shimmer preset.

### When validate-assets reports a difference

Never change or delete a finished run's files: every manifest and output is immutable. Investigate,
and regenerate in a new run id that reuses what is still valid.

1. **Re-validate only.** If only the validation logic changed, run `validate-assets` again on the same run.
   The package is unchanged, so nothing is regenerated.
2. **Keep ranges differ.** `scripts\dev\dev_run.cmd diagnose-cut %V% %R%` downloads the run's
   `audio_plain.wav` (from the original) and its proxy. It extracts the proxy's audio the same way and
   reports, for each audio source, the trim pauses and which keep-range edges differ from the approved
   cut, plus the pauses found in only one of them. It writes `cut-diagnosis-<video>-<run>.json`. The approved
   Gemini/Cancer cuts were computed on proxy audio (the golden `plain.wav` is sample-identical to the
   proxy's); dev intake analyses the original.
3. **Regenerate assets, keeping intake + analysis** (after a fix to assets-job, the decisions or the library):
   ```
   scripts\dev\dev_run.cmd fork-run %V% dev-gemini-01 dev-gemini-02
   scripts\dev\dev_run.cmd seed-decisions %V% dev-gemini-02
   scripts\dev\dev_run.cmd execute assets %V% dev-gemini-02
   scripts\dev\dev_run.cmd validate-assets %V% dev-gemini-02
   ```
   `fork-run` writes new manifests for `dev-gemini-02` that list dev-gemini-01's intake and analysis
   files with their SHA-256s. Nothing is copied or changed, and analyze (48 min) is not repeated. Use
   `--through intake` to also redo analysis. A new image only matters if job code changed; roll it first.

### Accepting a verified difference (original vs proxy audio, card widths)

DEV analyses the **original** recording's audio (decision 2026-12-23). The approved golden edits
were cut on proxy audio, so a few keep edges can differ. Such a difference is accepted only like this:

1. `dev_run diagnose-cut` pins the cause: which pause, and which audio, gives which keep edge.
2. `dev_run verify-cut` checks every join of the run's cut on its own audio and words: no word
   clipped, both cut points in quiet audio, margins and heard pause reported.
3. Add an entry to `evals/accepted_differences/<video>.json` in a pull request. It names the exact
   item and values, the cause, what was verified, the evidence (SHA-256s) and the owner's decision.
4. `validate-assets` then reports that check as **ACCEPTED** (never PASS), and the overall result is
   `ACCEPTED`. Any other difference, or any change to the accepted values, still fails.

The golden regression tests stay strict (1 frame) on the golden package's own proxy inputs.
