provider "google" {
  project = var.project_id
  region  = var.region
}

module "project_base" {
  source     = "../../modules/project_base"
  project_id = var.project_id
  region     = var.region
}

module "storage" {
  source      = "../../modules/storage"
  project_id  = var.project_id
  region      = var.region
  name_prefix = var.project_id

  golden_bucket  = true
  golden_readers = ["serviceAccount:jinni-ci-plan@${var.project_id}.iam.gserviceaccount.com"]

  depends_on = [module.project_base]
}

module "core" {
  source     = "../../modules/core"
  project_id = var.project_id
  region     = var.region

  depends_on = [module.project_base]
}

# Cloud Run Jobs (M2-07); prd uses the same module (M2-09).
# Production deployment requires prd-release-gate.yml to pass.
module "jobs" {
  source               = "../../modules/jobs"
  project_id           = var.project_id
  region               = var.region
  jobs_service_account = module.core.service_account_emails["jobs"]
  library_bucket       = module.storage.bucket_names["library"]
  work_bucket          = module.storage.bucket_names["work"]
  raw_bucket           = module.storage.bucket_names["raw"]
  job_events_topic     = module.core.job_events_topic
  transcribe_secret_id = module.core.secret_ids["transcribe-so-api-key"]
  # DEV: 2 h. A 17-min recording plus a queued transcription went past 1 h (dev-taurus, Dec 2026).
  analyze_timeout_s = 7200
  # qc-job's final QC reads the original and the render in place (read-only mounts), #25. DEV only.
  qc_gcs_mounts = [module.storage.bucket_names["raw"], module.storage.bucket_names["work"]]
  # DEV: render tasks hit "The configured memory limit was reached" at 16 GiB (urgent batch, 26 Dec 2026:
  # Shimmer and pro tasks on 13-15 min recordings). Quality and the 8-task chunk plan are unchanged.
  render_memory = "24Gi"

  depends_on = [module.project_base]
}

# Image push from GitHub Actions on main (M2-10). Dev only.
module "ci_deploy" {
  source     = "../../modules/ci_deploy"
  project_id = var.project_id
  region     = var.region

  depends_on = [module.project_base]
}

# One per-run spend cap for the orchestrator (stops a run) and review-ui (refuses a reprocess estimated over
# it before it is recorded; the approval node checks it again before forking a new run).
locals {
  max_cost_usd = 5
}

# Event-driven orchestration (M3-02), DEV only: callback-api receives job-events (Pub/Sub push) and
# the 10-minute sweep, and advances runs through the orchestrator's ADK app. Nothing here in prd.
module "orchestration" {
  source                   = "../../modules/orchestration"
  project_id               = var.project_id
  region                   = var.region
  callback_service_account = module.core.service_account_emails["callback-api"]
  callback_image           = var.callback_image
  job_names                = module.jobs.job_names
  work_bucket              = module.storage.bucket_names["work"]
  output_bucket            = module.storage.bucket_names["output"] # M5-05: create-only delivery
  max_cost_usd             = local.max_cost_usd
  job_events_topic         = module.core.job_events_topic
  dead_letter_topic        = module.core.job_events_dead_letter_topic
  # qc-job runs preflight + final QC in the cloud (rolled to 23fe29f with its read-only mounts, #113); render
  # starts only after the cloud preflight passes; approval only after the cloud final QC passes.
  cloud_checks = true

  depends_on = [module.project_base]
}

# Ingestion (M4-01), DEV only: intake-api verifies an upload and starts exactly one cloud run.
module "ingest" {
  source                 = "../../modules/ingest"
  project_id             = var.project_id
  region                 = var.region
  intake_service_account = module.core.service_account_emails["intake-api"]
  intake_image           = var.intake_image
  raw_bucket             = module.storage.bucket_names["raw"]
  # Precise dependencies on the callback-api service only (its name for intake-api's run.invoker binding, its
  # URL for intake-api's env): both reference google_cloud_run_v2_service.callback, so it is created first.
  # A module-wide depends_on on module.orchestration deferred this module's data sources (project number, GCS
  # agent) whenever orchestration had ANY pending change, which made the four existing agent IAM bindings
  # "known after apply" and forced their replacement (Dec 31 plan).
  callback_service = module.orchestration.callback_service_name
  callback_url     = module.orchestration.callback_url

  depends_on = [module.project_base]
}

# Review (M5-02), DEV only: review-ui, the owner's approval page behind IAP. Read-only on the work bucket;
# records reviewer actions in Firestore reviews/ (create-only). Read-only on the output bucket (signed
# downloads of delivered renders). Never publishes, delivers or deletes.
module "review" {
  source                 = "../../modules/review"
  project_id             = var.project_id
  region                 = var.region
  review_service_account = module.core.service_account_emails["review-ui"]
  review_image           = var.review_image
  work_bucket            = module.storage.bucket_names["work"]
  output_bucket          = module.storage.bucket_names["output"] # M5-05: signed downloads, read-only
  max_cost_usd           = local.max_cost_usd
  reviewers              = var.reviewers

  depends_on = [module.project_base]
}
