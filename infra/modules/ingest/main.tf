# Ingestion (M4-01), DEV only: intake-api turns a finished upload (manifest.json in shree-raw) into
# exactly one cloud run. The Eventarc trigger that calls it is M4-02 (#37).
#
# Least privilege for intake-api (jinni-intake-api):
# - raw bucket: objectViewer only (reads manifests, streams originals to hash them; cannot write, change
#   or delete an upload);
# - Firestore datastore.user (uploads/, upload_events/, videos/, runs/, orchestrations/);
# - run.invoker on callback-api only (to start the run now; the sweep starts it otherwise).
# No access to the work, library or output buckets, Cloud Run Jobs, Secret Manager or Vertex AI.
# Nobody can invoke intake-api yet: the Eventarc trigger's account gets run.invoker with #37.

locals {
  enabled = var.intake_image != null
  intake  = "serviceAccount:${var.intake_service_account}"
}

resource "google_storage_bucket_iam_member" "intake_raw_read" {
  bucket = var.raw_bucket
  role   = "roles/storage.objectViewer"
  member = local.intake
}

resource "google_project_iam_member" "intake_firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = local.intake
}

resource "google_cloud_run_v2_service_iam_member" "intake_calls_callback" {
  count = var.callback_service == null ? 0 : 1

  project  = var.project_id
  location = var.region
  name     = var.callback_service
  role     = "roles/run.invoker"
  member   = local.intake
}

resource "google_cloud_run_v2_service" "intake" {
  count = local.enabled ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = "intake-api"
  ingress  = "INGRESS_TRAFFIC_ALL" # Eventarc calls from Google's network; IAM decides who
  labels   = { app = "jinni-editor", component = "intake-api" }

  template {
    service_account                  = var.intake_service_account
    timeout                          = "1800s" # hashing an original of up to ~2 GB, streamed
    max_instance_request_concurrency = 1

    scaling {
      min_instance_count = 0
      max_instance_count = var.max_instances
    }

    containers {
      image = var.intake_image

      resources {
        limits   = { cpu = "1", memory = "1Gi" }
        cpu_idle = true
      }

      env {
        name  = "SHREE_PROJECT"
        value = var.project_id
      }
      dynamic "env" {
        for_each = var.callback_url == null ? [] : [var.callback_url]
        content {
          name  = "SHREE_CALLBACK_URL"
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

  depends_on = [google_storage_bucket_iam_member.intake_raw_read, google_project_iam_member.intake_firestore]
}
