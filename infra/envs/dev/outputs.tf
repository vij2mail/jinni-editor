output "buckets" {
  description = "Bucket names"
  value       = module.storage.bucket_names
}

output "artifact_registry" {
  description = "Docker repository path"
  value       = module.project_base.artifact_registry
}

output "service_accounts" {
  description = "Service account emails"
  value       = module.core.service_account_emails
}

output "jobs" {
  description = "Cloud Run Job names"
  value       = module.jobs.job_names
}

output "analyze_service_account" {
  description = "analyze-job service account (reads the library bucket)"
  value       = module.jobs.analyze_service_account
}

output "ci_deploy_service_account" {
  description = "GitHub Actions image-push service account (main only)"
  value       = module.ci_deploy.service_account
}

output "callback_url" {
  description = "callback-api URL (null until callback_image is set)"
  value       = module.orchestration.callback_url
}

output "intake_url" {
  description = "intake-api URL (null until intake_image is set)"
  value       = module.ingest.intake_url
}

output "upload_url" {
  description = "Phone upload page (null until upload_image is set)"
  value       = module.upload.upload_url
}

output "upload_service_account" {
  description = "upload-api service account"
  value       = module.upload.service_account
}
