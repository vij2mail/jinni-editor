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

variable "intake_image" {
  description = "intake-api image (pinned by digest) for the first create; null = not created yet"
  type        = string
  default     = null
}

variable "review_image" {
  description = "review-ui image (pinned by digest) for the first create; null = not created yet"
  type        = string
  default     = null
}

variable "reviewers" {
  description = "Emails allowed to open review-ui (IAP access list + the app's allowlist)"
  type        = list(string)
  default     = []
}
