# Cloud Run Jobs (M2-07): one shree-media image, five jobs. Every task stays under 1 h (render is split
# into parallel tasks; the task count is set per execution by the orchestrator).
#
# analyze-job runs as its own service account, the only one that can read the library bucket today:
# it mounts the bucket's models/ folder read-only at /mnt/models (Cloud Storage FUSE, M2-08) so
# Whisper medium is read from Cloud Storage without a 1.5 GB copy in the in-memory /tmp. The other
# jobs keep the shared jinni-jobs account.
#
# Job runtime access (M2-03): both accounts read and CREATE objects in the work bucket. objectCreator
# cannot overwrite or delete (replacing an object needs delete), which backs the runtime's create-only
# writes (if-generation-match: 0). Phase status goes to Firestore (datastore.user). Only the shared
# account (intake-job) reads the raw bucket; only analyze-job reads the transcribe.so key.

locals {
  models_mount = "/mnt/models"
  gcs_mount    = "/mnt/gcs" # qc-job: read-only bucket mounts (var.qc_gcs_mounts)

  jobs = {
    intake = {
      description = "Proxy, probe, audio extraction from the original"
      cpu         = "4"
      memory      = "8Gi"
      timeout     = "3600s"
      max_retries = 1
    }
    analyze = {
      description = "Pauses, transcript, Whisper, alignment, section boundaries"
      cpu         = "4"
      memory      = "8Gi"
      timeout     = "${var.analyze_timeout_s}s"
      max_retries = 1
    }
    assets = {
      description = "Graphics, plan, effects-plan, EDL, validation"
      cpu         = "2"
      memory      = "4Gi"
      timeout     = "1800s"
      max_retries = 1
    }
    render = {
      description = "Stages: shimmer, pro (N tasks, 60 s chunks), then the final overlay encode + verify (1 task)"
      cpu         = "8"               # the final overlay encode is one task (M2-05); Shimmer/pro chunks use it too
      memory      = var.render_memory # the in-memory disk counts against it (original + chunks)
      timeout     = "3600s"
      max_retries = 1
    }
    qc = {
      description = "Frame count, A/V sync, stills for review"
      cpu         = "2"
      memory      = "4Gi"
      timeout     = "1800s"
      max_retries = 1
    }
  }
}

resource "google_service_account" "analyze" {
  project      = var.project_id
  account_id   = "jinni-job-analyze"
  display_name = "jinni-editor analyze-job"
  description  = "analyze-job only: reads the library bucket (Whisper model mount)"
}

# Read-only: objectViewer lists and reads objects; it cannot create, overwrite or delete them.
resource "google_storage_bucket_iam_member" "analyze_library_read" {
  bucket = var.library_bucket
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.analyze.email}"
}

resource "google_pubsub_topic_iam_member" "analyze_publish" {
  project = var.project_id
  topic   = var.job_events_topic
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${google_service_account.analyze.email}"
}

locals {
  runtime_accounts = {
    jobs    = "serviceAccount:${var.jobs_service_account}"
    analyze = "serviceAccount:${google_service_account.analyze.email}"
  }
  work_roles = ["roles/storage.objectViewer", "roles/storage.objectCreator"]
  work_grants = {
    for pair in setproduct(keys(local.runtime_accounts), local.work_roles) :
    "${pair[0]}:${pair[1]}" => { member = local.runtime_accounts[pair[0]], role = pair[1] }
  }
}

resource "google_storage_bucket_iam_member" "work" {
  for_each = local.work_grants

  bucket = var.work_bucket
  role   = each.value.role
  member = each.value.member
}

resource "google_storage_bucket_iam_member" "intake_raw_read" {
  bucket = var.raw_bucket
  role   = "roles/storage.objectViewer"
  member = local.runtime_accounts["jobs"]
}

# assets-job (shared account) reads presets, the channel reference, logo, emblems and B-roll (M2-04).
resource "google_storage_bucket_iam_member" "jobs_library_read" {
  bucket = var.library_bucket
  role   = "roles/storage.objectViewer"
  member = local.runtime_accounts["jobs"]
}

resource "google_project_iam_member" "firestore" {
  for_each = local.runtime_accounts

  project = var.project_id
  role    = "roles/datastore.user"
  member  = each.value
}

resource "google_secret_manager_secret_iam_member" "analyze_transcribe_key" {
  project   = var.project_id
  secret_id = var.transcribe_secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.runtime_accounts["analyze"]
}

resource "google_cloud_run_v2_job" "this" {
  for_each = local.jobs

  project             = var.project_id
  location            = var.region
  name                = "${each.key}-job"
  deletion_protection = true

  labels = {
    app = "jinni-editor"
    job = each.key
  }

  template {
    labels = {
      app = "jinni-editor"
      job = each.key
    }

    template {
      service_account       = each.key == "analyze" ? google_service_account.analyze.email : var.jobs_service_account
      timeout               = each.value.timeout
      max_retries           = each.value.max_retries
      execution_environment = "EXECUTION_ENVIRONMENT_GEN2" # needed for Cloud Storage volume mounts

      containers {
        image = var.image
        args  = [each.key]

        resources {
          limits = {
            cpu    = each.value.cpu
            memory = each.value.memory
          }
        }

        env {
          name  = "SHREE_JOB"
          value = each.key
        }

        env {
          name  = "GOOGLE_CLOUD_PROJECT"
          value = var.project_id
        }

        dynamic "env" {
          for_each = each.key == "analyze" ? [local.models_mount] : []
          content {
            name  = "SHREE_MODELS_DIR"
            value = env.value
          }
        }

        dynamic "volume_mounts" {
          for_each = each.key == "analyze" ? ["models"] : []
          content {
            name       = volume_mounts.value
            mount_path = local.models_mount
          }
        }

        dynamic "env" {
          for_each = each.key == "qc" && length(var.qc_gcs_mounts) > 0 ? [local.gcs_mount] : []
          content {
            name  = "SHREE_GCS_MOUNT"
            value = env.value
          }
        }

        dynamic "volume_mounts" {
          for_each = each.key == "qc" ? var.qc_gcs_mounts : []
          content {
            name       = "gcs-${volume_mounts.value}"
            mount_path = "${local.gcs_mount}/${volume_mounts.value}"
          }
        }
      }

      dynamic "volumes" {
        for_each = each.key == "qc" ? var.qc_gcs_mounts : []
        content {
          name = "gcs-${volumes.value}"
          gcs {
            bucket    = volumes.value
            read_only = true
          }
        }
      }

      dynamic "volumes" {
        for_each = each.key == "analyze" ? ["models"] : []
        content {
          name = volumes.value
          gcs {
            bucket    = var.library_bucket
            read_only = true
            # Only the models/ folder. No file cache: Whisper reads
            # model.bin once and keeps it in memory, so a cache copy would only cost job memory.
            mount_options = ["only-dir=models", "implicit-dirs"]
          }
        }
      }
    }
  }

  lifecycle {
    # Images are rolled by the deploy step, not by Terraform (see var.image).
    ignore_changes = [
      template[0].template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [google_storage_bucket_iam_member.analyze_library_read]
}
