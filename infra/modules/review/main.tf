# Review (M5-02, #41), DEV only: review-ui, the owner's approval page, behind IAP on Cloud Run (no load
# balancer). Each request reaches the container only through IAP, signed with x-goog-iap-jwt-assertion;
# the app verifies it against SHREE_IAP_AUDIENCE (/projects/<number>/locations/<region>/services/review-ui).
#
# Least privilege for review-ui (jinni-review-ui):
# - work bucket: objectViewer only (reads manifests, QC reports and stills, and signs GET URLs for the
#   render; it cannot write, change or delete anything there);
# - output bucket: objectViewer only (M5-05: once a run is delivered, the download link is a signed GET
#   URL of the delivered copy; it cannot write, change or delete anything there);
# - Firestore datastore.user (reads videos/, runs/, orchestrations/; creates reviews/ records);
# - token creator on ITSELF only (IAM signBlob: V4 signed URLs without a key file).
# No access to the raw or library buckets, Cloud Run Jobs, Pub/Sub, Secret Manager or Vertex AI:
# it can never publish, deliver or delete anything.
# Who may open it: the IAP access list (var.reviewers, roles/iap.httpsResourceAccessor on this service).
# Cloud Run's own invoker check admits only the IAP service agent.
#
# First IAP use in a project without an organization: Terraform cannot create the OAuth client; enable IAP
# on the service once from the console (Security > Identity-Aware Proxy) if the apply asks for it.

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  enabled   = var.review_image != null
  review    = "serviceAccount:${var.review_service_account}"
  name      = "review-ui"
  audience  = "/projects/${data.google_project.this.number}/locations/${var.region}/services/${local.name}"
  iap_agent = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-iap.iam.gserviceaccount.com"
}

resource "google_storage_bucket_iam_member" "review_work_read" {
  bucket = var.work_bucket
  role   = "roles/storage.objectViewer"
  member = local.review
}

resource "google_storage_bucket_iam_member" "review_output_read" {
  bucket = var.output_bucket
  role   = "roles/storage.objectViewer"
  member = local.review
}

resource "google_project_iam_member" "review_firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = local.review
}

resource "google_service_account_iam_member" "review_signs_urls" {
  service_account_id = "projects/${var.project_id}/serviceAccounts/${var.review_service_account}"
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.review
}

resource "google_cloud_run_v2_service" "review" {
  count = local.enabled ? 1 : 0

  project     = var.project_id
  location    = var.region
  name        = local.name
  ingress     = "INGRESS_TRAFFIC_ALL" # IAP sits in front of the service; it decides who gets through
  iap_enabled = true
  labels      = { app = "jinni-editor", component = "review-ui" }

  template {
    service_account                  = var.review_service_account
    timeout                          = "60s"
    max_instance_request_concurrency = 20

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = var.review_image

      resources {
        limits   = { cpu = "1", memory = "512Mi" }
        cpu_idle = true
      }

      env {
        name  = "SHREE_PROJECT"
        value = var.project_id
      }
      env {
        name  = "SHREE_IAP_AUDIENCE"
        value = local.audience
      }
      env {
        name  = "SHREE_REVIEWERS"
        value = join(",", var.reviewers)
      }
      dynamic "env" {
        for_each = var.max_cost_usd == null ? [] : [var.max_cost_usd]
        content {
          name  = "SHREE_MAX_COST_USD" # a reprocess estimated over the per-run cap is refused before it is recorded
          value = tostring(env.value)
        }
      }

      startup_probe {
        http_get {
          path = "/healthz"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, client, client_version]
  }

  depends_on = [
    google_storage_bucket_iam_member.review_work_read,
    google_storage_bucket_iam_member.review_output_read,
    google_project_iam_member.review_firestore,
    google_service_account_iam_member.review_signs_urls,
  ]
}

# IAP forwards requests as its service agent: the only invoker of the service.
resource "google_cloud_run_v2_service_iam_member" "iap_invokes_review" {
  count = local.enabled ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.review[0].name
  role     = "roles/run.invoker"
  member   = local.iap_agent
}

# The people who may open the page (IAP access list for this service only).
resource "google_iap_web_cloud_run_service_iam_member" "reviewers" {
  for_each = local.enabled ? toset(var.reviewers) : toset([])

  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.review[0].name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "user:${each.value}"
}
