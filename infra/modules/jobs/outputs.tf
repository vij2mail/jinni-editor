output "job_names" {
  description = "Cloud Run Job name per job"
  value       = { for k, j in google_cloud_run_v2_job.this : k => j.name }
}

output "analyze_service_account" {
  description = "Email of analyze-job's service account (reads the library bucket)"
  value       = google_service_account.analyze.email
}
