output "bucket_names" {
  description = "Bucket name per purpose (raw, work, library, output)"
  value       = { for k, b in google_storage_bucket.this : k => b.name }
}
