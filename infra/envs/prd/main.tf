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

  depends_on = [module.project_base]
}

module "core" {
  source     = "../../modules/core"
  project_id = var.project_id
  region     = var.region

  depends_on = [module.project_base]
}

# Cloud Run Jobs (M2-07 module, M2-09). Planned in CI like everything here; applied by hand only,
# after the Whisper model is published to the prd library bucket
# (scripts\models\publish_whisper.cmd prd) and .github/workflows/prd-release-gate.yml passes.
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

  depends_on = [module.project_base]
}
