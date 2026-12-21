locals {
  buckets = {
    raw = {
      versioning  = true
      delete_days = null
      purpose     = "originals and manifests, never overwritten"
    }
    work = {
      versioning  = false
      delete_days = var.work_retention_days
      purpose     = "proxies, analysis, plans, intermediates"
    }
    library = {
      versioning  = true
      delete_days = null
      purpose     = "B-roll, card templates, fonts, presets"
    }
    output = {
      versioning  = true
      delete_days = null
      purpose     = "processing and completed renders"
    }
  }
}

resource "google_storage_bucket" "this" {
  for_each = local.buckets

  project                     = var.project_id
  name                        = "${var.name_prefix}-shree-${each.key}"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  labels = {
    app     = "jinni-editor"
    purpose = each.key
  }

  versioning {
    enabled = each.value.versioning
  }

  soft_delete_policy {
    retention_duration_seconds = 604800
  }

  dynamic "lifecycle_rule" {
    for_each = each.value.delete_days == null ? [] : [each.value.delete_days]
    content {
      condition {
        age = lifecycle_rule.value
      }
      action {
        type = "Delete"
      }
    }
  }
}

# Golden videos (M1-11): the approved edits' proxies, transcripts and assets that the `golden`
# tests run on. Private media - never in the public repo. Written by a person (scripts/golden),
# read by CI through Workload Identity.
resource "google_storage_bucket" "golden" {
  count = var.golden_bucket ? 1 : 0

  project                     = var.project_id
  name                        = "${var.name_prefix}-shree-golden"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  labels = {
    app     = "jinni-editor"
    purpose = "golden"
  }

  versioning {
    enabled = true
  }

  soft_delete_policy {
    retention_duration_seconds = 604800
  }
}

resource "google_storage_bucket_iam_member" "golden_readers" {
  for_each = var.golden_bucket ? toset(var.golden_readers) : toset([])

  bucket = google_storage_bucket.golden[0].name
  role   = "roles/storage.objectViewer"
  member = each.value
}
