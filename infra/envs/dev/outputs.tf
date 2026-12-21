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
