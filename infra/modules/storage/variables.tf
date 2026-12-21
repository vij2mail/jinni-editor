variable "project_id" {
  description = "GCP project id"
  type        = string
}

variable "region" {
  description = "Bucket location"
  type        = string
}

variable "name_prefix" {
  description = "Globally unique prefix for bucket names, e.g. the project id"
  type        = string
}

variable "work_retention_days" {
  description = "Days before objects in the work bucket are deleted"
  type        = number
  default     = 30
}
