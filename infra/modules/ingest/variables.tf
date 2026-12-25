variable "project_id" {
  description = "GCP project id"
  type        = string
}

variable "region" {
  description = "Region for intake-api"
  type        = string
}

variable "intake_service_account" {
  description = "Email of jinni-intake-api (core module): the identity intake-api runs as"
  type        = string
}

variable "intake_image" {
  description = <<-EOT
    intake-api image for the first create (published by .github/workflows/dev-intake-image.yml, pinned by
    digest). null = the service is not created yet. Later images: scripts\deploy\roll_dev_intake.cmd;
    Terraform ignores image changes after the create.
  EOT
  type        = string
  default     = null
}

variable "raw_bucket" {
  description = "Raw bucket: intake-api reads manifests and hashes originals there (read-only)"
  type        = string
}

variable "callback_service" {
  description = "callback-api service name (orchestration module); intake-api may call its /runs. null = no call (the sweep starts runs)"
  type        = string
  default     = null
}

variable "callback_url" {
  description = "callback-api URL, passed to intake-api as SHREE_CALLBACK_URL"
  type        = string
  default     = null
}

variable "max_instances" {
  description = "Parallel uploads verified at once (one request per instance: hashing is CPU-bound)"
  type        = number
  default     = 4
}
