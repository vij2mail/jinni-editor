# Ingestion (M4-01, M4-02), DEV only: intake-api turns a finished upload (manifest.json in shree-raw)
# into exactly one cloud run; the raw bucket's finalize notifications reach it through raw-uploads (below).
#
# Least privilege for intake-api (jinni-intake-api):
# - raw bucket: objectViewer only (reads manifests, streams originals to hash them; cannot write, change
#   or delete an upload);
# - Firestore datastore.user (uploads/, upload_events/, videos/, runs/, orchestrations/);
# - run.invoker on callback-api only (to start the run now; the sweep starts it otherwise).
# No access to the work, library or output buckets, Cloud Run Jobs, Secret Manager or Vertex AI.
# Only jinni-uploads-push (the push subscription's identity) can invoke intake-api; no public access.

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

# ---- uploads -> intake-api (M4-02) ----------------------------------------------------------------
#
#   shree-raw OBJECT_FINALIZE --bucket notification--> Pub/Sub raw-uploads
#     --push (unwrapped), OIDC as jinni-uploads-push--> intake-api /
#
# Why not an Eventarc trigger: a direct Cloud Storage trigger can neither filter by object name nor
# declare a dead letter (google_eventarc_trigger only has retry_policy.max_attempts). The bucket
# notification + our own subscription is what Eventarc builds underneath, with every part declared:
# retry backoff, a dead-letter topic and a hold subscription, as for job-events.
# Only manifests start anything: intake-api acknowledges and ignores every other object (the original's
# own finalize event arrives first), and a rejected manifest is acknowledged too (a retry cannot fix it).

data "google_project" "this" {
  project_id = var.project_id
}

data "google_storage_project_service_account" "gcs" {
  project = var.project_id
}

locals {
  pubsub_agent = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

resource "google_pubsub_topic" "uploads" {
  project                    = var.project_id
  name                       = "raw-uploads"
  message_retention_duration = "86400s"
  labels                     = { app = "jinni-editor", component = "ingest" }
}

resource "google_pubsub_topic" "uploads_dead_letter" {
  project = var.project_id
  name    = "raw-uploads-dead-letter"
  labels  = { app = "jinni-editor", component = "ingest" }
}

# Dead letters are kept for a week for inspection (a topic without a subscription drops them).
resource "google_pubsub_subscription" "uploads_dead_letter_hold" {
  project                    = var.project_id
  name                       = "raw-uploads-dead-letter-hold"
  topic                      = google_pubsub_topic.uploads_dead_letter.id
  message_retention_duration = "604800s"
  ack_deadline_seconds       = 60

  expiration_policy {
    ttl = ""
  }
}

resource "google_pubsub_topic_iam_member" "gcs_publishes_uploads" {
  project = var.project_id
  topic   = google_pubsub_topic.uploads.id
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${data.google_storage_project_service_account.gcs.email_address}"
}

resource "google_service_account" "uploads_push" {
  project      = var.project_id
  account_id   = "jinni-uploads-push"
  display_name = "jinni-editor raw-uploads push"
  description  = "Pub/Sub push of shree-raw finalize notifications to intake-api (run.invoker on intake-api only)"
}

resource "google_service_account_iam_member" "pubsub_mints_uploads_token" {
  service_account_id = google_service_account.uploads_push.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.pubsub_agent
}

resource "google_pubsub_topic_iam_member" "pubsub_publishes_upload_dead_letters" {
  project = var.project_id
  topic   = google_pubsub_topic.uploads_dead_letter.id
  role    = "roles/pubsub.publisher"
  member  = local.pubsub_agent
}

resource "google_cloud_run_v2_service_iam_member" "uploads_push_invokes_intake" {
  count = local.enabled ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.intake[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.uploads_push.email}"
}

resource "google_pubsub_subscription" "uploads_intake" {
  count = local.enabled ? 1 : 0

  project                    = var.project_id
  name                       = "raw-uploads-intake"
  topic                      = google_pubsub_topic.uploads.id
  ack_deadline_seconds       = 600 # hashing an original of up to ~2 GB
  message_retention_duration = "604800s"
  filter                     = "attributes.eventType = \"OBJECT_FINALIZE\""

  push_config {
    # Unwrapped: the body is the notification's object resource (bucket, name, generation), the attributes
    # arrive as headers; intake-api's "/" route takes it as is (the verified #118 image).
    push_endpoint = "${google_cloud_run_v2_service.intake[0].uri}/"
    no_wrapper {
      write_metadata = true
    }
    oidc_token {
      service_account_email = google_service_account.uploads_push.email
      audience              = google_cloud_run_v2_service.intake[0].uri
    }
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.uploads_dead_letter.id
    max_delivery_attempts = 10
  }

  expiration_policy {
    ttl = ""
  }

  depends_on = [google_cloud_run_v2_service_iam_member.uploads_push_invokes_intake, google_service_account_iam_member.pubsub_mints_uploads_token]
}

resource "google_pubsub_subscription_iam_member" "pubsub_forwards_upload_dead_letters" {
  count = local.enabled ? 1 : 0

  project      = var.project_id
  subscription = google_pubsub_subscription.uploads_intake[0].name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_agent
}

# Created last, once the subscription can deliver: no finalize event is published before intake-api
# can receive it. Existing uploads (approved videos) produce no event: notifications are not back-filled.
resource "google_storage_notification" "raw_finalize" {
  count = local.enabled ? 1 : 0

  bucket         = var.raw_bucket
  payload_format = "JSON_API_V1"
  topic          = google_pubsub_topic.uploads.id
  event_types    = ["OBJECT_FINALIZE"]

  depends_on = [google_pubsub_topic_iam_member.gcs_publishes_uploads, google_pubsub_subscription.uploads_intake]
}
