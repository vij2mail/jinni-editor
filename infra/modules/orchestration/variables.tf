variable "project_id" {
  description = "GCP project id"
  type        = string
}

variable "region" {
  description = "Region for callback-api and the sweep"
  type        = string
}

variable "callback_service_account" {
  description = "Email of jinni-callback-api (core module): the identity callback-api runs as"
  type        = string
}

variable "callback_image" {
  description = <<-EOT
    callback-api image for the first create, e.g.
    us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/callback-api:<commit sha>.
    null = the service, its push subscription and the sweep are not created yet (nothing receives
    job events, so none is acknowledged and lost). Later images are rolled with
    scripts\deploy\roll_dev_callback.cmd; Terraform ignores image changes after the create.
  EOT
  type        = string
  default     = null
}

variable "job_names" {
  description = "Cloud Run Job name per job (jobs module): callback-api may run these, and only these"
  type        = map(string)
}

variable "work_bucket" {
  description = "Work bucket: callback-api reads manifests and creates its attempt claims there"
  type        = string
}

variable "output_bucket" {
  description = "Output bucket: callback-api delivers approved renders there (M5-05), create-only, and reads them back to verify the SHA-256"
  type        = string
}

variable "job_events_topic" {
  description = "Pub/Sub topic id of job-events (core module)"
  type        = string
}

variable "dead_letter_topic" {
  description = "Pub/Sub topic id of job-events-dead-letter (core module)"
  type        = string
}

variable "render_tasks" {
  description = "Parallel render tasks per stage"
  type        = number
  default     = 8
}

variable "max_cost_usd" {
  description = "Per-run cap on recorded spend (transcribe.so, Gemini); null = no cap"
  type        = number
  default     = 5
}

variable "sweep_schedule" {
  description = "Cron (UTC) of the sweep that advances active runs (a job killed before its event)"
  type        = string
  default     = "*/10 * * * *"
}

variable "cloud_checks" {
  description = <<-EOT
    Run the preflight and final QC checks as qc-job in the cloud (SHREE_CLOUD_CHECKS=on). Turn it on only
    after a shree-media image with qc-job's preflight and final stages is rolled into qc-job and qc-job
    has its read-only bucket mounts (jobs module qc_gcs_mounts). Off: the checks wait for the laptop.
  EOT
  type        = bool
  default     = false
}
