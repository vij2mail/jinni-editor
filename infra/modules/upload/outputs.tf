output "upload_url" {
  description = "upload-api URL to open on the phone (null until upload_image is set)"
  value       = one(google_cloud_run_v2_service.upload[*].uri)
}

output "service_account" {
  description = "upload-api service account"
  value       = google_service_account.upload.email
}

output "iap_audience" {
  description = "Audience of IAP's signed header for upload-api (the app verifies it)"
  value       = local.audience
}
