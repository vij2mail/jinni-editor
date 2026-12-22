variable "project_id" {
  description = "GCP project id"
  type        = string
}

variable "region" {
  description = "Region of the Artifact Registry repository"
  type        = string
}

variable "repository_id" {
  description = "Artifact Registry repository the image is pushed to"
  type        = string
  default     = "jinni-editor"
}

variable "wif_pool" {
  description = "Workload Identity pool created by infra/bootstrap (GitHub Actions)"
  type        = string
  default     = "github"
}

variable "git_ref" {
  description = "Only GitHub Actions runs on this ref may use the push account"
  type        = string
  default     = "refs/heads/main"
}
