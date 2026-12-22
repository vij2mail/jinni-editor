# Image push from GitHub Actions (M2-10). A push-only account: it can write images to one Artifact
# Registry repository and nothing else (it cannot change jobs, buckets or IAM). Only workflow runs on
# `main` can use it: the bootstrap's Workload Identity provider already limits tokens to this repo
# (repository_id) and to pull requests or main; this binding narrows it to main.
# Rolling an image into the jobs stays a manual `gcloud run jobs update` until the deploy step exists.

data "google_project" "this" {
  project_id = var.project_id
}

resource "google_service_account" "deploy" {
  project      = var.project_id
  account_id   = "jinni-ci-deploy"
  display_name = "jinni-editor CI image push"
  description  = "GitHub Actions on main: push shree-media images to Artifact Registry (nothing else)"
}

resource "google_artifact_registry_repository_iam_member" "push" {
  project    = var.project_id
  location   = var.region
  repository = var.repository_id
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.deploy.email}"
}

resource "google_service_account_iam_member" "github_main" {
  service_account_id = google_service_account.deploy.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${data.google_project.this.number}/locations/global/workloadIdentityPools/${var.wif_pool}/attribute.ref/${var.git_ref}"
}
