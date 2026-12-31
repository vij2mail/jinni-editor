output "review_url" {
  description = "review-ui URL (null until review_image is set); open it in a browser, IAP asks for sign-in"
  value       = one(google_cloud_run_v2_service.review[*].uri)
}

output "iap_audience" {
  description = "The audience review-ui checks in the IAP assertion"
  value       = local.audience
}
