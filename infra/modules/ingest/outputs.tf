output "intake_url" {
  description = "intake-api URL (null until intake_image is set)"
  value       = one(google_cloud_run_v2_service.intake[*].uri)
}

output "uploads_topic" {
  description = "Pub/Sub topic receiving shree-raw OBJECT_FINALIZE notifications"
  value       = google_pubsub_topic.uploads.name
}
