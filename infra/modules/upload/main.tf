# Phone batch upload (M4-06), DEV only: upload-api serves an upload page behind IAP (Google sign-in,
# allow-listed accounts) and hands the phone create-only resumable sessions into shree-raw.
#
#   phone --IAP--> upload-api: session for <id>/<name> (ifGenerationMatch=0, bound to the page's origin)
#   phone --------> Cloud Storage: the bytes, straight from the phone, resumable
#   upload-api: size check + ffprobe of the stored original, then manifest.json LAST (create-only)
#     -> finalize event -> raw-uploads -> intake-api (#36/#37): SHA-256 checked, exactly one run
#
# Least privilege for upload-api (jinni-upload-api):
# - raw bucket: objectCreator (new objects only: without delete it can never replace an object) and
#   objectViewer (stat, read manifests, probe originals);
# - Firestore datastore.user (upload_sessions/; reads videos/ and upload_events/ for status);
# - run.invoker on intake-api only (hand a manifest over directly when its event is late or lost).
# No access to the work, library or output buckets, jobs, secrets or models.
# Only the IAP service agent may invoke upload-api; IAP admits only var.uploaders.

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  enabled = var.upload_image != null
  member  = "serviceAccount:${google_service_account.upload.email}"
  name    = "upload-api"
  # Cloud Run's IAP signs every request with this audience; the app verifies it
  audience  = "/projects/${data.google_project.this.number}/locations/${var.region}/services/upload-api"
  iap_agent = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-iap.iam.gserviceaccount.com"
}

resource "google_service_account" "upload" {
  project      = var.project_id
  account_id   = "jinni-upload-api"
  display_name = "jinni-editor upload-api"
  description  = "Phone batch upload (M4-06): create-only sessions into shree-raw, manifests last"
}

resource "google_storage_bucket_iam_member" "raw_create" {
  bucket = var.raw_bucket
  role   = "roles/storage.objectCreator"
  member = local.member
}

resource "google_storage_bucket_iam_member" "raw_read" {
  bucket = var.raw_bucket
  role   = "roles/storage.objectViewer"
  member = local.member
}

resource "google_project_iam_member" "firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = local.member
}

resource "google_cloud_run_v2_service_iam_member" "upload_calls_intake" {
  count = var.intake_service == null ? 0 : 1

  project  = var.project_id
  location = var.region
  name     = var.intake_service
  role     = "roles/run.invoker"
  member   = local.member
}

resource "google_cloud_run_v2_service" "upload" {
  count = local.enabled ? 1 : 0

  project     = var.project_id
  location    = var.region
  name        = local.name
  ingress     = "INGRESS_TRAFFIC_ALL" # phones on the internet; IAP decides who gets in
  iap_enabled = true
  labels      = { app = "jinni-editor", component = "upload-api" }

  template {
    service_account                  = google_service_account.upload.email
    timeout                          = "1800s" # "start now" waits for intake-api to hash the original
    max_instance_request_concurrency = 20      # light requests; the bytes go to Cloud Storage directly

    scaling {
      min_instance_count = 0
      max_instance_count = var.max_instances
    }

    containers {
      image = var.upload_image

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
        name  = "SHREE_UPLOADERS"
        value = join(",", var.uploaders)
      }
      dynamic "env" {
        for_each = var.intake_url == null ? [] : [var.intake_url]
        content {
          name  = "SHREE_INTAKE_URL"
          value = env.value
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
    google_storage_bucket_iam_member.raw_create,
    google_storage_bucket_iam_member.raw_read,
    google_project_iam_member.firestore,
  ]
}

# IAP forwards admitted requests as its service agent
resource "google_cloud_run_v2_service_iam_member" "iap_invokes_upload" {
  count = local.enabled ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.upload[0].name
  role     = "roles/run.invoker"
  member   = local.iap_agent
}

# The allow-list (authoritative: an account removed here loses access on the next apply)
resource "google_iap_web_cloud_run_service_iam_binding" "uploaders" {
  count = local.enabled ? 1 : 0

  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.upload[0].name
  role                   = "roles/iap.httpsResourceAccessor"
  members                = [for e in var.uploaders : "user:${e}"]
}
