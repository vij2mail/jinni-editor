output "service_account_emails" {
  description = "Service account email per component"
  value       = { for k, sa in google_service_account.this : k => sa.email }
}

output "job_events_topic" {
  description = "Pub/Sub topic that resumes the orchestrator"
  value       = google_pubsub_topic.job_events.id
}

output "secret_ids" {
  description = "Secret Manager secret id per secret (values are added by hand, never by Terraform)"
  value       = { for k, s in google_secret_manager_secret.this : k => s.secret_id }
}

output "job_events_dead_letter_topic" {
  description = "Pub/Sub topic that receives job events the orchestrator could not handle after 10 attempts"
  value       = google_pubsub_topic.job_events_dead_letter.id
}
