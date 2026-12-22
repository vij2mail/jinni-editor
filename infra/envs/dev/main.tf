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

# Cloud Run Jobs (M2-07). Dev only for now: prd gets them when production is ready to deploy
# (and only after prd-release-gate.yml passes).
module "jobs" {
  source               = "../../modules/jobs"
  project_id           = var.project_id
  region               = var.region
  jobs_service_account = module.core.service_account_emails["jobs"]
  library_bucket       = module.storage.bucket_names["library"]
  job_events_topic     = module.core.job_events_topic

  depends_on = [module.project_base]
}
