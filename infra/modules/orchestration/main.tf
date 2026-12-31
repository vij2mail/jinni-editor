# Event-driven orchestration (M3-02), DEV only:
#
#   job-events (Pub/Sub) --push, OIDC as jinni-events-push--> callback-api (Cloud Run service)
#   Cloud Scheduler every 10 min --OIDC as jinni-sweep--> callback-api /sweep
#   callback-api (jinni-callback-api) --> runs the five Cloud Run Jobs with overrides, reads their
#   executions, reads manifests and creates attempt claims in the work bucket, writes Firestore
#   orchestrations/ and job_events/.
#
# Least privilege:
# - callback-api: run-with-overrides + read-only view on the five jobs only (no project-wide Cloud Run
#   role, cannot change or delete jobs); work bucket objectViewer + objectCreator (create-only: it can
#   never overwrite or delete a manifest, an output or an approved file); Firestore datastore.user.
#   Output bucket (M5-05 delivery of an APPROVED render): objectViewer + objectCreator, the same
#   create-only pair: it copies with if-generation-match=0 and reads the copy back to verify its SHA-256;
#   it can never replace, delete or make public anything there (public access prevention is enforced).
#   No access to the raw or library buckets, Secret Manager or Vertex AI.
# - jinni-events-push / jinni-sweep: run.invoker on callback-api and nothing else. The service has no
#   public invoker, so only these two identities reach it.
# - The Pub/Sub service agent: token creator on jinni-events-push only (to mint the push OIDC token),
#   publisher on the dead-letter topic, subscriber on this subscription (to forward dead letters).

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  enabled        = var.callback_image != null
  pubsub_agent   = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
  callback       = "serviceAccount:${var.callback_service_account}"
  job_roles      = ["roles/run.jobsExecutorWithOverrides", "roles/run.viewer"]
  job_grants     = { for p in setproduct(keys(var.job_names), local.job_roles) : "${p[0]}:${p[1]}" => { job = var.job_names[p[0]], role = p[1] } }
  work_roles     = ["roles/storage.objectViewer", "roles/storage.objectCreator"]
  sweep_deadline = "600s"
}

# Cloud Scheduler for the sweep; enabled here (not in project_base) so prd is untouched.
resource "google_project_service" "scheduler" {
  project            = var.project_id
  service            = "cloudscheduler.googleapis.com"
  disable_on_destroy = false
}

resource "google_service_account" "push" {
  project      = var.project_id
  account_id   = "jinni-events-push"
  display_name = "jinni-editor job-events push"
  description  = "Pub/Sub push of job-events to callback-api (run.invoker on callback-api only)"
}

resource "google_service_account" "sweep" {
  project      = var.project_id
  account_id   = "jinni-sweep"
  display_name = "jinni-editor orchestrator sweep"
  description  = "Cloud Scheduler call of callback-api /sweep (run.invoker on callback-api only)"
}

# ---- callback-api's own permissions --------------------------------------------------------------

resource "google_cloud_run_v2_job_iam_member" "callback_jobs" {
  for_each = local.job_grants

  project  = var.project_id
  location = var.region
  name     = each.value.job
  role     = each.value.role
  member   = local.callback
}

resource "google_storage_bucket_iam_member" "callback_work" {
  for_each = toset(local.work_roles)

  bucket = var.work_bucket
  role   = each.value
  member = local.callback
}

resource "google_storage_bucket_iam_member" "callback_output" {
  for_each = toset(local.work_roles) # objectViewer + objectCreator: create-only, no delete or overwrite

  bucket = var.output_bucket
  role   = each.value
  member = local.callback
}

resource "google_project_iam_member" "callback_firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = local.callback
}

# job_events/{message id} documents expire 30 days after they were handled.
resource "google_firestore_field" "job_events_ttl" {
  project    = var.project_id
  database   = "(default)"
  collection = "job_events"
  field      = "expire_at"

  ttl_config {}
  index_config {}
}

# ---- the service (created once its image exists) -------------------------------------------------

resource "google_cloud_run_v2_service" "callback" {
  count = local.enabled ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = "callback-api"
  ingress  = "INGRESS_TRAFFIC_ALL" # Pub/Sub and Scheduler call from Google's network; IAM decides who
  labels   = { app = "jinni-editor", component = "callback-api" }

  template {
    service_account                  = var.callback_service_account
    timeout                          = "600s"
    max_instance_request_concurrency = 1 # events are handled one at a time, in order

    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }

    containers {
      image = var.callback_image

      resources {
        limits   = { cpu = "1", memory = "1Gi" }
        cpu_idle = true
      }

      env {
        name  = "SHREE_PROJECT"
        value = var.project_id
      }
      env {
        name  = "SHREE_REGION"
        value = var.region
      }
      env {
        name  = "SHREE_RENDER_TASKS"
        value = tostring(var.render_tasks)
      }
      dynamic "env" {
        for_each = var.cloud_checks ? ["on"] : []
        content {
          name  = "SHREE_CLOUD_CHECKS"
          value = env.value
        }
      }
      dynamic "env" {
        for_each = var.max_cost_usd == null ? [] : [var.max_cost_usd]
        content {
          name  = "SHREE_MAX_COST_USD"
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
    # Images are rolled by scripts\deploy\roll_dev_callback.cmd, not by Terraform (see var.callback_image).
    ignore_changes = [template[0].containers[0].image, client, client_version]
  }

  depends_on = [google_cloud_run_v2_job_iam_member.callback_jobs, google_storage_bucket_iam_member.callback_work, google_storage_bucket_iam_member.callback_output]
}

resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = local.enabled ? {
    push  = "serviceAccount:${google_service_account.push.email}"
    sweep = "serviceAccount:${google_service_account.sweep.email}"
  } : {}

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.callback[0].name
  role     = "roles/run.invoker"
  member   = each.value
}

# ---- job-events -> callback-api ------------------------------------------------------------------

resource "google_service_account_iam_member" "pubsub_mints_push_token" {
  service_account_id = google_service_account.push.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.pubsub_agent
}

resource "google_pubsub_subscription" "callback" {
  count = local.enabled ? 1 : 0

  project                    = var.project_id
  name                       = "job-events-callback"
  topic                      = var.job_events_topic
  ack_deadline_seconds       = 600
  message_retention_duration = "604800s"

  push_config {
    push_endpoint = "${google_cloud_run_v2_service.callback[0].uri}/pubsub/job-events"
    oidc_token {
      service_account_email = google_service_account.push.email
      audience              = google_cloud_run_v2_service.callback[0].uri
    }
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }

  dead_letter_policy {
    dead_letter_topic     = var.dead_letter_topic
    max_delivery_attempts = 10
  }

  expiration_policy {
    ttl = "" # never expires
  }

  depends_on = [google_cloud_run_v2_service_iam_member.invokers, google_service_account_iam_member.pubsub_mints_push_token]
}

resource "google_pubsub_subscription_iam_member" "pubsub_forwards_dead_letters" {
  count = local.enabled ? 1 : 0

  project      = var.project_id
  subscription = google_pubsub_subscription.callback[0].name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_agent
}

resource "google_pubsub_topic_iam_member" "pubsub_publishes_dead_letters" {
  project = var.project_id
  topic   = var.dead_letter_topic
  role    = "roles/pubsub.publisher"
  member  = local.pubsub_agent
}

# Dead letters are kept for a week for inspection (a topic without a subscription drops them).
resource "google_pubsub_subscription" "dead_letter_hold" {
  project                    = var.project_id
  name                       = "job-events-dead-letter-hold"
  topic                      = var.dead_letter_topic
  message_retention_duration = "604800s"
  ack_deadline_seconds       = 60

  expiration_policy {
    ttl = ""
  }
}

# ---- the sweep ------------------------------------------------------------------------------------

resource "google_cloud_scheduler_job" "sweep" {
  count = local.enabled ? 1 : 0

  project          = var.project_id
  region           = var.region
  name             = "orchestrator-sweep"
  description      = "Advance active runs (a job that ended without its event, decisions committed from the laptop)"
  schedule         = var.sweep_schedule
  time_zone        = "Etc/UTC"
  attempt_deadline = local.sweep_deadline

  # No retry_config: Cloud Scheduler's default is no retries (the next sweep comes in 10 minutes). The API
  # returns no retry_config when everything is at its default, so `retry_config { retry_count = 0 }`
  # showed as a change on every plan (deployed state: none).

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.callback[0].uri}/sweep"
    oidc_token {
      service_account_email = google_service_account.sweep.email
      audience              = google_cloud_run_v2_service.callback[0].uri
    }
  }

  depends_on = [google_project_service.scheduler, google_cloud_run_v2_service_iam_member.invokers]
}
