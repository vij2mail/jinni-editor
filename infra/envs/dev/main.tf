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
