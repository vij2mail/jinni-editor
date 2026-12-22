output "service_account" {
  description = "Email of the image-push service account"
  value       = google_service_account.deploy.email
}
