output "callback_service_name" {
  description = "callback-api Cloud Run service name (null until callback_image is set). Use it instead of a module-wide depends_on: it ties a caller to this one service only."
  value       = one(google_cloud_run_v2_service.callback[*].name)
}

output "callback_url" {
  description = "callback-api URL (null until callback_image is set)"
  value       = one(google_cloud_run_v2_service.callback[*].uri)
}

output "push_service_account" {
  description = "Identity Pub/Sub uses to call callback-api"
  value       = google_service_account.push.email
}

output "sweep_service_account" {
  description = "Identity Cloud Scheduler uses to call callback-api's /sweep"
  value       = google_service_account.sweep.email
}
