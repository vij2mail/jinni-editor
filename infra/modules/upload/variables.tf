variable "project_id" {
  description = "GCP project id"
  type        = string
}

variable "region" {
  description = "Region for upload-api"
  type        = string
}

variable "upload_image" {
  description = <<-EOT
    upload-api image for the first create (published by .github/workflows/dev-upload-image.yml, pinned by
    digest). null = the service is not created yet (the account and its grants are). Later images:
    scripts\deploy\roll_dev_upload.cmd; Terraform ignores image changes after the create.
  EOT
  type        = string
  default     = null
}

variable "uploaders" {
  description = "Google accounts (e-mail) allowed to upload: IAP admits only these, and the app checks them again"
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for e in var.uploaders : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
    error_message = "uploaders must be plain e-mail addresses."
  }
}

variable "raw_bucket" {
  description = "Raw bucket: upload-api creates new objects there (never replaces one) and reads them"
  type        = string
}

variable "intake_service" {
  description = "intake-api service name; upload-api may call its /manifests. null = no direct start"
  type        = string
  default     = null
}

variable "intake_url" {
  description = "intake-api URL, passed to upload-api as SHREE_INTAKE_URL"
  type        = string
  default     = null
}

variable "max_instances" {
  description = "upload-api instances at most (requests are light: the bytes go to Cloud Storage directly)"
  type        = number
  default     = 2
}
