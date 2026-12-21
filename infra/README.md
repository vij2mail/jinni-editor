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

State lives in a GCS bucket per project (created once by hand, see M0-07):

```powershell
cd infra/envs/dev
copy backend.hcl.example backend.hcl      # set the state bucket
copy terraform.tfvars.example terraform.tfvars
terraform init -backend-config=backend.hcl
terraform plan
```

CI runs `terraform fmt -check`, `terraform validate` and `tflint` on every PR that touches `infra/`.
`terraform plan` in CI is enabled once Workload Identity Federation is set up (M0-07).
