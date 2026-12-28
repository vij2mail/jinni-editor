variable "project_id" {
  description = "GCP project id"
  type        = string
}

variable "region" {
  description = "Region for the Cloud Run Jobs"
  type        = string
}

variable "image" {
  description = <<-EOT
    shree-media image for the first create only. Terraform ignores later image changes: the deploy
    step (CI on merge to dev; manual for prd) rolls new images with `gcloud run jobs update --image`.
    The default is Google's public placeholder so a plan/apply never depends on a pushed image.
  EOT
  type        = string
  default     = "us-docker.pkg.dev/cloudrun/container/job:latest"
}

variable "jobs_service_account" {
  description = "Email of the shared jinni-jobs service account (core module) used by every job except analyze"
  type        = string
}

variable "library_bucket" {
  description = "Name of the library bucket; its models/ folder is mounted read-only into analyze-job"
  type        = string
}

variable "job_events_topic" {
  description = "Pub/Sub topic id the jobs publish their events to (core module)"
  type        = string
}

variable "work_bucket" {
  description = "Name of the work bucket: jobs read earlier phases' files and create their own there"
  type        = string
}

variable "raw_bucket" {
  description = "Name of the raw bucket: intake-job reads Jinni's upload (original, proxy, manifest)"
  type        = string
}

variable "transcribe_secret_id" {
  description = "Secret Manager secret holding the transcribe.so API key (core module); analyze-job reads it"
  type        = string
}

variable "analyze_timeout_s" {
  description = "analyze-job task timeout. Whisper medium on 4 vCPU takes about 2.3x the audio length, and the ASR may wait for another video's transcription (one job at a time on the account)."
  type        = number
  default     = 3600
}

variable "qc_gcs_mounts" {
  description = <<-EOT
    Buckets mounted read-only into qc-job at /mnt/gcs/<bucket> (Cloud Storage FUSE): its final QC reads the
    original recording and the render in place (they do not fit in the in-memory disk). qc-job's account
    already reads these buckets; a read-only mount adds no permission. [] = no mounts.
  EOT
  type        = list(string)
  default     = []
}

variable "render_memory" {
  description = <<-EOT
    render-job memory per task (8 vCPU). Cloud Run's disk is in memory and counts against this limit: a
    Shimmer task holds the original recording plus its own 4:4:4 chunks until upload, a pro task holds every
    Shimmer chunk plus their join. 8 vCPU allows up to 32 GiB. More memory per task can lower how many tasks
    the project's regional quota runs at once.
  EOT
  type        = string
  default     = "16Gi"

  validation {
    condition     = contains(["16Gi", "24Gi", "32Gi"], var.render_memory)
    error_message = "render_memory must be 16Gi, 24Gi or 32Gi (8 vCPU)."
  }
}
