# End-to-end test on DEV (M5): upload -> intake -> cloud run -> review-ui approval -> delivery

Applies to **jinni-editor-dev** only. Two layers:

| Layer | What | Cost |
| --- | --- | --- |
| Offline, in CI | `orchestrator/tests/test_e2e_flow.py`: one recording through uploader -> intake-api -> callback-api (Host, ADK app, Workflow, cloud checks) -> stub jobs on the real job runtime -> reviewed decisions + the four shadow nodes on a fake model -> review-ui (IAP-verified) -> approval node -> delivery; plus holds, failed QC, reject, reprocess, idempotent delivery, create-only everywhere | free |
| On DEV, by a person | `scripts\dev\e2e_dev.cmd` (this page) | a few dollars, capped |

The DEV run is **prepared, not executed**: nothing below has been run by an agent. Every step marked
**needs owner approval** changes the DEV project or spends money; Vijay runs it.

## 0. Prerequisites (each: needs owner approval)

All commands: PowerShell, from `C:\SRC\SEEMA VIJAY\jinni-editor`, on an up-to-date `main` that contains #164
(review-ui), #166 (approval node + delivery) and this PR.

```powershell
git checkout main; git pull
gcloud auth login
gcloud auth application-default login
gcloud config set project jinni-editor-dev
```

### 0.1 Images from `main` (needs owner approval)

The image workflows run on merge to `main` when their own paths change, so each image has its own newest
commit. Use, per image, the 40-character commit of its newest successful run on `main` (at or after #166 for
callback-api and review-ui); the commands below use one `$SHA` where they are the same:

```powershell
$SHA = git rev-parse origin/main   # or the headSha of the run listed below
gh run list --workflow dev-image.yml --branch main --limit 3
gh run list --workflow dev-callback-image.yml --branch main --limit 3
gh run list --workflow dev-review-image.yml --branch main --limit 3
# if a run for $SHA is missing:  gh workflow run dev-review-image.yml --ref main ; gh run watch
gcloud artifacts docker images describe "us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/review-ui:$SHA" --format="value(image_summary.digest)"
```

### 0.2 Terraform: review-ui behind IAP + reviewers, output-bucket IAM for callback-api (#164/#166) (needs owner approval)

The repository is **public**: reviewer emails never go into a committed file. They live in
`infra/envs/dev/reviewers.auto.tfvars` on the laptop only (`*.auto.tfvars` is git-ignored; Terraform loads it
automatically). The image digest is not personal and goes into `terraform.tfvars` through a PR like any other change.

```hcl
# infra/envs/dev/terraform.tfvars (committed): review-ui (M5-02) first create, pinned by digest
review_image = "us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/review-ui@sha256:<digest from 0.1>"
```

```powershell
# infra/envs/dev/reviewers.auto.tfvars (laptop only, never committed): who may open review-ui
@'
reviewers = ["<reviewer email>", "<second reviewer email>"]
'@ | Set-Content -Encoding utf8 infra\envs\dev\reviewers.auto.tfvars
git check-ignore infra/envs/dev/reviewers.auto.tfvars   # must print the path (ignored)
```

```powershell
terraform -chdir=infra/envs/dev init
terraform -chdir=infra/envs/dev plan -out=e2e.tfplan
```

Expected in the plan (anything else, especially a destroy or replace, means drift: stop and check):

- `module.review`: the `review-ui` Cloud Run service (`iap_enabled = true`, env `SHREE_IAP_AUDIENCE`,
  `SHREE_REVIEWERS`, `SHREE_MAX_COST_USD = 5`), objectViewer on the work and output buckets, Firestore user,
  token creator on itself, run.invoker for the IAP service agent only, `roles/iap.httpsResourceAccessor` per reviewer;
- `module.orchestration`: objectViewer + objectCreator for callback-api on `jinni-editor-dev-shree-output`
  (create-only delivery, no delete), if not applied with #166 yet.

```powershell
terraform -chdir=infra/envs/dev apply e2e.tfplan
terraform -chdir=infra/envs/dev output review_url
```

IAP on a project without an organization: if the apply asks for an OAuth client, enable IAP on the service
once in the console (Security > Identity-Aware Proxy > Cloud Run > `review-ui` > on), then plan + apply again.

### 0.3 Roll callback-api, review-ui and the jobs to `main` (needs owner approval)

callback-api must run the approval node + delivery (#166); the jobs must contain the timing guards (#161) and
qc-job (#25). Terraform ignores later image changes, so `plan` stays "No changes" afterwards.

```powershell
# each script refuses a commit that has no published image ("image not found"): use that image's own commit
cmd /c "scripts\deploy\roll_dev_callback.cmd $SHA"
cmd /c "scripts\deploy\roll_dev_review.cmd $SHA"
cmd /c "scripts\deploy\roll_dev_image.cmd $SHA"
cmd /c "scripts\deploy\roll_dev_intake.cmd $SHA"
terraform -chdir=infra/envs/dev plan
```

Check (read-only): callback-api runs with `SHREE_CLOUD_CHECKS=on` and `SHREE_MAX_COST_USD=5` (the script refuses
otherwise):

```powershell
gcloud run services describe callback-api --region us-central1 --format="yaml(spec.template.spec.containers[0].env)"
```

### 0.4 Reviewer access (needs owner approval)

Each reviewer opens `<review_url>` in a browser signed in with an email listed in `reviewers`; IAP asks
them to sign in. A stranger gets IAP's 403; a listed email outside the app's allowlist gets the app's 403.

### 0.5 Shadow LLM nodes (optional, PAID, needs owner approval)

Owner decision Dec 31, 2026: the DEV **cloud service** (callback-api) keeps every shadow node OFF until that
node's own evaluation passes (`scripts/dev/shadow_eval.py`, dev set then held-out set, results reviewed with the
owner). callback-api commits reviewed decisions only (`NoDecisions`) and Terraform sets no `SHREE_SHADOW_NODES`;
a test (`services/callback_api/tests/test_shadow_off.py`) keeps it that way. On the laptop they stay off by default. Only with `--shadow-nodes ... --llm-max-usd X` (at most $2.00). The laptop's ADC account needs
`roles/aiplatform.user` on jinni-editor-dev, and the model and its price must be configured (no price = refused):

```powershell
$env:SHREE_LLM_MODEL_PRO = "<Gemini Pro model id>"
$env:SHREE_LLM_MODEL_FLASH = "<Gemini Flash model id>"
$env:SHREE_LLM_PRICE_PRO = "<input USD per 1M tokens>,<output USD per 1M tokens>"
$env:SHREE_LLM_PRICE_FLASH = "<input>,<output>"
```

## 1. Run it (needs owner approval: paid run, capped)

```powershell
scripts\dev\e2e_dev.cmd --source "C:\SRC\SEEMA VIJAY\videos\Virgo.mov" --max-usd 5
```

- `--source`: a full recording; a short but COMPLETE fixture is cut from it (opening, 20 s of reading, the last
  20 s of reading, the THANK YOU card) with a unique tag, so its SHA-256 and video id are new, and checked with the
  real section detection before anything is uploaded. `--recording SHORT.mov` uploads a ready file as is (it must
  never have been uploaded before; the script refuses a known SHA-256).
- Decisions (owner decision Dec 31, 2026): the ORIGINAL timeline (no retakes, cards, B-roll, panel) is the reviewed
  decision set of this infrastructure test, and the default (`--no-edit-decisions` says the same explicitly).
  `--decisions REVIEWED.json` (its `videoId` must be the new video's) replaces it for an editing test.
- Budget: `--max-usd` (default and maximum $5.00, the DEV per-run cap) is refused if a full run's conservative
  estimate (`shree_orchestrator.budget`, $4.30, plus `--llm-max-usd`) does not fit; while watching, the run is
  retired at once (create-only marker) when its spend passes it. callback-api's own cap is the second fence.
- With shadow nodes: `--shadow-nodes retakes,chapters,card-text,broll --llm-max-usd 0.50`. Each call is refused
  beforehand if its worst case (prompt + the model's maximum output at the configured price) would pass the budget.

What it prints: each state change (phase, step, holds, final QC), then cost and time per step, the event-ledger
checks, a PASS/FAIL summary (`e2e-dev-<run>.json`), and the review-ui URL of the run. It stops at
**awaiting_approval**. Nothing is approved by the script.

Read-only status of a run at any time:

```powershell
scripts\dev\e2e_dev.cmd --video <video> --run <run> --check-only
```

## 2. Approve in review-ui (a person)

Open the printed `https://review-ui-...run.app/runs/<run>`, watch the edit, tick "I watched the edit",
**Approve**. Within one sweep (10 min) the approval node delivers it. Then click **Download** on the run page and
copy the URL it opens (a 10-minute signed URL).

## 3. Verify the delivery (read-only)

```powershell
scripts\dev\e2e_dev.cmd --video <video> --run <run> --after-approval --signed-url "<Download URL>"
```

Checks: run `delivered`, `approval/approved.json` by a person for THIS render, the review's one recorded outcome
`approved`, `delivery/delivered.json` names the output copy, `videos/{id}` delivered; the output copy's size and
SHA-256 (streamed) equal the render's; create-only (one generation each, metageneration 1, nothing else for the run
in `completed/`); the output bucket is not public; and the signed URL is the OUTPUT copy (never the work bucket),
served as an attachment, first KiB identical. PASS/FAIL summary in `e2e-dev-<run>.json`.

## Afterwards

The test video stays in DEV like any delivered edit (nothing is deleted). Its run is inactive once delivered.
A run stopped on a hold, a failed QC or the budget: read the run page, then `orchestrate.py retire VIDEO RUN
--reason "e2e DEV test"` if it should not be continued.
