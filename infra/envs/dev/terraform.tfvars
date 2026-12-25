project_id = "jinni-editor-dev"
region     = "us-central1"

# callback-api (M3-02) first create: an image published by .github/workflows/dev-callback-image.yml,
# pinned by digest. Terraform ignores later image changes (scripts\deploy\roll_dev_callback.cmd rolls them).
callback_image = "us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/callback-api@sha256:e19ffded1458f24e61e4cc4830bbcf9c437efb3309d63f436f7fbfd1ff0aeebe"
