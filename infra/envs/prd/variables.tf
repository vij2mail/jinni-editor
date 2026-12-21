variable "project_id" {
  description = "GCP project id for prd"
  type        = string
}

variable "region" {
  description = "Region for all regional resources"
  type        = string
  default     = "us-central1"
}
