output "bucket_names" {
  description = "Bucket name per purpose (raw, work, library, output, and golden where created)"
  value = merge(
    { for k, b in google_storage_bucket.this : k => b.name },
    { for b in google_storage_bucket.golden : "golden" => b.name },
  )
}
