output "intake_url" {
  description = "intake-api URL (null until intake_image is set)"
  value       = one(google_cloud_run_v2_service.intake[*].uri)
}
