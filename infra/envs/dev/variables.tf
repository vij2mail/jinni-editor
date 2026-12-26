variable "project_id" {
  description = "GCP project id for dev"
  type        = string
}

variable "region" {
  description = "Region for all regional resources"
  type        = string
  default     = "us-central1"
}

variable "callback_image" {
  description = "callback-api image (with its commit tag) for the first create; null = not created yet"
  type        = string
  default     = null
}

variable "upload_image" {
  description = "upload-api image (pinned by digest) for the first create; null = not created yet"
  type        = string
  default     = null
}

variable "uploaders" {
  description = "Google accounts allowed to use the phone upload page (IAP allow-list)"
  type        = list(string)
  default     = []
}

variable "intake_image" {
  description = "intake-api image (pinned by digest) for the first create; null = not created yet"
  type        = string
  default     = null
}
