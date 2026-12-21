variable "project_id" {
  description = "GCP project id for dev"
  type        = string
}

variable "region" {
  description = "Region for all regional resources"
  type        = string
  default     = "us-central1"
}
