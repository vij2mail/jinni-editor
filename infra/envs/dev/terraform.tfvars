project_id = "jinni-editor-dev"
region     = "us-central1"

# callback-api (M3-02) first create: an image published by .github/workflows/dev-callback-image.yml,
# pinned by digest. Terraform ignores later image changes (scripts\deploy\roll_dev_callback.cmd rolls them).
callback_image = "us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/callback-api@sha256:741b516323eda2b229871d75c9171d3a71b768ee39f81872fadcec9ad171bc36"
