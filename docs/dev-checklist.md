# DEV deployment and validation checklist

Applies to **jinni-editor-dev** only; production is never touched. Work top to bottom: every gate must be
ticked before the next stage. **Owner** = Vijay runs it or approves it first (it changes DEV or spends money).
Commands are PowerShell from `C:\SRC\SEEMA VIJAY\jinni-editor`; the detailed commands of stages 1-4 are in
[e2e-dev.md](e2e-dev.md) (sections in brackets) and [../infra/DEPLOY-dev.md](../infra/DEPLOY-dev.md).

Standing rules for every stage: create-only writes, originals never modified, approved outputs never replaced,
no publishing (YouTube stays manual), human approval of every delivered edit, shadow nodes OFF in the DEV
cloud service (`services/callback_api/tests/test_shadow_off.py`), production security gate unchanged.

## 0. Preflight (free)

- [ ] `main` is up to date and its last CI run has `ci-ok` green (`gh run list --workflow ci.yml --branch main --limit 1`).
- [ ] No open PR that the deployment depends on.
- [ ] `git checkout main; git pull; uv sync --all-packages`
- [ ] `gcloud auth login`, `gcloud auth application-default login`, `gcloud config set project jinni-editor-dev`.
- [ ] Reviewer emails received (Vijay, Seema) and written to `infra\envs\dev\reviewers.auto.tfvars` only
      (git-ignored: `git check-ignore` prints its path) [0.2].

## 1. Images (Owner)

- [ ] Image workflows green on `main` for shree-media, callback-api, intake-api, review-ui [0.1].
- [ ] review-ui digest copied into `infra/envs/dev/terraform.tfvars` (`review_image`) through a small PR.

## 2. Terraform (Owner: plan reviewed together, then apply)

- [ ] `terraform -chdir=infra/envs/dev plan -out=dev.tfplan`, output shared for review.
- [ ] Plan contains only: the `review-ui` service behind IAP + its IAM (reviewers, objectViewer on work and output,
      Firestore user, token creator on itself, invoker for the IAP agent), callback-api objectViewer + objectCreator on
      `jinni-editor-dev-shree-output`. **No destroy, no replace, no change to buckets' retention or public access.**
- [ ] `terraform -chdir=infra/envs/dev apply dev.tfplan`; `terraform -chdir=infra/envs/dev output review_url`.
- [ ] IAP enabled on `review-ui` (one console step if the apply asks for an OAuth client) [0.2].
- [ ] A second `plan` says "No changes".

## 3. Roll the services and jobs (Owner)

- [ ] `roll_dev_callback.cmd`, `roll_dev_review.cmd`, `roll_dev_image.cmd`, `roll_dev_intake.cmd` with each image's
      commit [0.3]; `terraform plan` still "No changes".
- [ ] callback-api env (read-only check): `SHREE_CLOUD_CHECKS=on`, `SHREE_MAX_COST_USD=5`, **no** `SHREE_SHADOW_NODES`,
      no `SHREE_LLM_*`.
- [ ] review-ui env: `SHREE_REVIEWERS` lists exactly the two reviewers, `SHREE_MAX_COST_USD=5`.

## 4. Access checks (free)

- [ ] Vijay and Seema each open `review_url`: the video list loads.
- [ ] A browser signed in with another Google account gets IAP's 403.
- [ ] `curl.exe -sI <review_url>` (no browser session): a redirect to Google sign-in or 401/403, never the page.

## 5. Smoke tests (Owner, small cost)

- [ ] `scripts\dev\ingest_smoke.cmd`: upload -> intake-api -> one run; a duplicate starts nothing.
- [ ] `scripts\dev\cloud_smoke.cmd`: phases advance in the cloud; sweep works; spend recorded.

## 6. End-to-end on DEV (Owner, capped at $5)

Decisions: the ORIGINAL timeline is the reviewed decision set of this infrastructure test (owner decision Dec 31).

- [ ] `scripts\dev\e2e_dev.cmd --source "C:\SRC\SEEMA VIJAY\videos\Virgo.mov" --max-usd 5` [1].
- [ ] Confirm card-drawing spans in review-ui before overlays appear: run page -> **Card drawing** (while the run
      waits for its decisions, or at awaiting approval): start from the suggestions, an earlier version or the
      committed spans; add, remove and correct spans against the proxy preview; note + "I checked these against
      the video" -> a new create-only version (owner decision Dec 31: automatic detection parked; without a
      confirmed timing the edit has NO B-roll and NO info cards, QC shows a WARN note). The newest version is used
      when the decisions are committed (`dev_run seed-decisions`, `e2e_dev`, `orchestrate.py`).
- [ ] New cloud runs default to UNVERIFIED card drawing (owner decision Dec 31, 19:54). A cloud run = any run
      handed to the cloud flow (intake-api uploads, `orchestrate.py cloud-start`, reprocess forks:
      `orchestrations/{run}.cloud`), plus the commits that hand one over (`e2e_dev`, `cloud_smoke`,
      `cloud_validate`, `dev_run seed-decisions --cloud` or for a run already marked cloud, `orchestrate.py
      run|resume` of a cloud run). Confirmed only by (1) the newest `card_drawing_reviews/` version for the
      recording, or (2) a decisions file that itself contains `"card_drawing_status": "confirmed"` (the key
      written by the person; a file without the key does NOT count). Laptop-only runs and the golden graph:
      unchanged. Check the run log: `decisions: overlays disabled ... new cloud run ...` when unverified.
- [ ] Zero spans: tick BOTH "I checked these spans against the video" and "There is no card drawing in this
      recording" (the record keeps `no_card_drawing_confirmed: true`); without the second tick it is refused.
- [ ] After the decisions are committed (rendered / awaiting approval / failed, held or rejected): the page only
      offers **Save and reprocess from decisions** (estimate shown, "Start a NEW run" tick, budget check). The
      committed decisions never change; the NEW run reuses intake + analysis, takes the old decisions with the
      newest confirmed version, and runs assets, render and QC again. Approved or delivered renders: refused.
- [ ] Every phase ran once; no hold (or each hold explained and handled); final QC PASS or WARN; spend <= cap.
- [ ] Stops at awaiting approval and prints the review-ui URL.
- [ ] A reviewer watches the edit in review-ui, ticks "I watched", approves.
- [ ] `scripts\dev\e2e_dev.cmd --video V --run R --after-approval --signed-url URL` passes: delivered, output copy
      SHA-256 = render, one generation (create-only), bucket not public, review outcome recorded, the download serves
      the output copy.
- [ ] Negative checks in review-ui on the same run: a second approve is refused; nothing offers publish or delete.

## 7. AI node evaluations (shadow mode; Owner approves each paid step)

Order (owner decisions Dec 25/31): retakes (#30), chapters (#29), card text (#31), B-roll (#32). Each node: free
`--dry-run`, free `--count-tokens` (real prompt sizes), paid dev set, results reviewed together, then the held-out set
once on the frozen node. A node may be switched on in the cloud only after BOTH sets pass and the owner approves.

- [ ] Retakes dev set (approved, cap $1.50): `--count-tokens` first; its real worst case must fit the cap.
- [ ] Retakes dev results reviewed with the owner (`.shadow\retakes-dev.json`: scores, failed calls, `spent_usd`).
- [ ] Retakes held-out (Owner): only after that review.
- [ ] Chapters (Owner): criteria = 100% correct signs, at most ONE panel timing miss per set (Libra exception).
- [ ] Card text (Owner): cards allowed over B-roll, never during card drawing; 0 contact violations.
- [ ] B-roll (Owner).
- [ ] Revised chapters criterion validated on a FRESH recording (not in the dev or held-out sets; Aries is the one sign
      not covered yet): analysis run, owner reviews its sun-sign panel, free oracle check, then its paid case.

Every paid run counts every call, failed ones included (billed tokens, or the call's worst case when the usage is
unknown) and stops before a call that could pass `--max-usd`.

## 8. Sign-off

- [ ] Roadmap updated (doc "jinni-editor roadmap"), issues closed with their evidence.
- [ ] Anything that failed is an issue with the run id, the hold or QC report and the decision taken.
- [ ] Production stays as it is: prd needs its own approval and `.github/workflows/prd-release-gate.yml` green
      (blocked while CVE-2026-137940 is open).
