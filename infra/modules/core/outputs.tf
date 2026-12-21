output "service_account_emails" {
  description = "Service account email per component"
  value       = { for k, sa in google_service_account.this : k => sa.email }
}

output "job_events_topic" {
  description = "Pub/Sub topic that resumes the orchestrator"
  value       = google_pubsub_topic.job_events.id
}
