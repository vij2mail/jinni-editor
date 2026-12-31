variable "project_id" {
  description = "GCP project id"
  type        = string
}

variable "region" {
  description = "Region for review-ui"
  type        = string
}

variable "review_service_account" {
  description = "Email of jinni-review-ui (core module): the identity review-ui runs as"
  type        = string
}

variable "review_image" {
  description = <<-EOT
    review-ui image for the first create (published by .github/workflows/dev-review-image.yml, pinned by
    digest). null = the service is not created yet. Later images: scripts\deploy\roll_dev_review.cmd;
    Terraform ignores image changes after the create.
  EOT
  type        = string
  default     = null
}

variable "work_bucket" {
  description = "Work bucket: review-ui reads manifests, QC reports and stills and signs GET URLs there (read-only)"
  type        = string
}

variable "output_bucket" {
  description = "Output bucket: review-ui signs GET URLs for delivered renders there (read-only, M5-05)"
  type        = string
}

variable "max_cost_usd" {
  description = "Per-run spend cap, the same value as callback-api's (orchestration module): review-ui shows reprocess estimates against it and refuses one over it; null = no cap"
  type        = number
  default     = 5
}

variable "reviewers" {
  description = "Emails allowed through IAP (roles/iap.httpsResourceAccessor on review-ui); also the app's own allowlist"
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for e in var.reviewers : can(regex("^[^@\\s]+@[^@\\s]+$", e))])
    error_message = "reviewers are plain email addresses."
  }
}
