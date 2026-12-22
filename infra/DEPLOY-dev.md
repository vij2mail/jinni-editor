# Dev deployment and smoke test (M2-10)

Applies to **jinni-editor-dev** only. Production is never touched by these steps; prd needs its own
approval and must pass `.github/workflows/prd-release-gate.yml` first.

## What gets created

`terraform -chdir=infra/envs/dev plan` on `main` (after M2-10 merges) shows **11 to add, 0 to change,
0 to destroy**:

| Resource | From | What it is |
| --- | --- | --- |
| `google_cloud_run_v2_job` × 5 | M2-07 | intake-, analyze-, assets-, render-, qc-job (placeholder image, deletion protection) |
| `google_service_account.analyze` | M2-07 | `jinni-job-analyze` |
| `google_storage_bucket_iam_member.analyze_library_read` | M2-07 | read-only (`objectViewer`) on the library bucket |
| `google_pubsub_topic_iam_member.analyze_publish` | M2-07 | publish to `job-events` |
| `google_service_account.deploy` | M2-10 | `jinni-ci-deploy`, image push only |
| `google_artifact_registry_repository_iam_member.push` | M2-10 | `artifactregistry.writer` on the `jinni-editor` repository |
| `google_service_account_iam_member.github_main` | M2-10 | only GitHub Actions on `main` may use `jinni-ci-deploy` |

Anything else in the plan (a change or a destroy) means the state has drifted: stop and check.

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

### 2. Push a tested image

The `dev image` workflow builds the image, runs the smoke test in CI and pushes
`us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/shree-media:<git sha>`. It runs by itself
on merges to `main` that touch the image; after the first apply, start it once by hand:

```
gh workflow run dev-image.yml --ref main
gh run watch
gcloud artifacts docker images list us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/shree-media --include-tags --limit 5
```

### 3. Roll the image into analyze-job and run the smoke test on Cloud Run

```
set IMAGE=us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/shree-media:<git sha from step 2>
gcloud run jobs update analyze-job --region us-central1 --project jinni-editor-dev --image %IMAGE%
gcloud run jobs execute analyze-job --region us-central1 --project jinni-editor-dev --args=smoke --wait
```

`--args=smoke` replaces the job's usual argument for this one execution only.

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

The jobs cost nothing while idle. To roll analyze-job back to the placeholder image:
`gcloud run jobs update analyze-job --region us-central1 --project jinni-editor-dev --image us-docker.pkg.dev/cloudrun/container/job:latest`.
Removing the jobs needs `deletion_protection = false` applied first, then removing the module.

## Running costs (list prices, us-central1)

- **Idle:** Cloud Run Jobs bill only while an execution runs, so five idle jobs cost $0.
- **One smoke run:** analyze-job, 4 vCPU and 8 GiB for about 4 minutes: about 960 vCPU-seconds and
  1,920 GiB-seconds, roughly $0.02, and inside the monthly free tier.
- **Storage:** the Whisper copy in the library bucket (1.43 GiB) costs about $0.03 a month; the
  images in Artifact Registry (about 0.47 GB each, layers shared, newest 20 kept) cost cents a month
  beyond the free 0.5 GB.
- **A real video, later (rough, to be measured in M2-03..06):** about 24,000 vCPU-seconds and 77,000
  GiB-seconds for intake, analyze, assets, render and qc together, about $0.60 at list price; the
  free tier covers the first few videos a month.
- Same-region traffic (bucket to job, registry to job) is free. The dev budget ($50) alerts at 50, 90
  and 100%.
