locals {
  service_accounts = {
    orchestrator = "ADK orchestrator on Agent Runtime"
    jobs         = "Cloud Run Jobs (shree-media)"
    intake-api   = "Upload trigger service"
    callback-api = "Job events to orchestrator"
    review-ui    = "Approval web page"
  }
  secrets = ["transcribe-so-api-key", "kling-api-key"]
}

resource "google_firestore_database" "default" {
  project                           = var.project_id
  name                              = "(default)"
  location_id                       = var.region
  type                              = "FIRESTORE_NATIVE"
  delete_protection_state           = "DELETE_PROTECTION_ENABLED"
  point_in_time_recovery_enablement = "POINT_IN_TIME_RECOVERY_ENABLED"
}

resource "google_pubsub_topic" "job_events_dead_letter" {
  project = var.project_id
  name    = "job-events-dead-letter"
}

resource "google_pubsub_topic" "job_events" {
  project                    = var.project_id
  name                       = "job-events"
  message_retention_duration = "604800s"
}

resource "google_service_account" "this" {
  for_each = local.service_accounts

  project      = var.project_id
  account_id   = "jinni-${each.key}"
  display_name = "jinni-editor ${each.key}"
  description  = each.value
}

resource "google_secret_manager_secret" "this" {
  for_each = toset(local.secrets)

  project   = var.project_id
  secret_id = each.value

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }
}

resource "google_secret_manager_secret_iam_member" "jobs_read" {
  for_each = google_secret_manager_secret.this

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.this["jobs"].email}"
}

resource "google_pubsub_topic_iam_member" "jobs_publish" {
  project = var.project_id
  topic   = google_pubsub_topic.job_events.name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${google_service_account.this["jobs"].email}"
}
