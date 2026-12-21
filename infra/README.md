# infra

Terraform for the two GCP projects (one for dev, one for prd), region `us-central1`.

```
infra/
├── modules/
│   ├── project_base/   # APIs, Artifact Registry
│   ├── storage/        # shree-raw, shree-work, shree-library, shree-output buckets
│   └── core/           # Firestore, Pub/Sub job-events (+ dead letter), service accounts, secrets
└── envs/
    ├── dev/
    └── prd/
```

Projects: `jinni-editor-dev` (440028121651) and `jinni-editor-prd` (323221211432), billing account
`01DE5A-A8899A-3E0628`. Each env's `versions.tf` names its state bucket and `terraform.tfvars` its project.

## One-time bootstrap (M0-07)

`bootstrap/bootstrap.ps1` (run once on the owner's laptop, safe to re-run) creates, in both projects, the
APIs Terraform needs, the versioned state bucket `<project>-tfstate`, Workload Identity Federation
(pool `github`, provider `jinni-editor`, trusting only GitHub repository id `1505127248`, and only for
`pull_request` runs or runs on `refs/heads/main`) and the read-only service account `jinni-ci-plan`
(Viewer, Security Reviewer, Object Viewer on the state bucket) that CI impersonates:

```powershell
powershell -ExecutionPolicy Bypass -File infra\bootstrap\bootstrap.ps1
```

## Day to day

```powershell
gcloud auth application-default login            # once; Terraform uses your login
terraform -chdir=infra/envs/dev init
terraform -chdir=infra/envs/dev plan
terraform -chdir=infra/envs/dev apply            # only from your laptop
```

CI runs `terraform fmt -check`, `validate` and `tflint` on every PR that touches `infra/`, then a read-only
`terraform plan -lock=false` for dev and prd (output in the job summary). CI never applies.
