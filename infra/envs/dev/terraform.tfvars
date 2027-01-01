project_id = "jinni-editor-dev"
region     = "us-central1"

# callback-api (M3-02) first create: an image published by .github/workflows/dev-callback-image.yml,
# pinned by digest. Terraform ignores later image changes (scripts\deploy\roll_dev_callback.cmd rolls them).
callback_image = "us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/callback-api@sha256:741b516323eda2b229871d75c9171d3a71b768ee39f81872fadcec9ad171bc36"

# intake-api (M4-01/M4-02) first create: the image published from #118 (2b76f45), pinned by digest.
intake_image = "us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/intake-api@sha256:158f3126a8818f0ebd2035f0f59ac0085db18cf264a8894d6e417d9cbb8aa799"

# review-ui (M5-02, #41) first create: the image published from b81dd1c (main after #173), pinned by digest.
# Reviewer emails are NOT here (public repo): they live in the git-ignored reviewers.auto.tfvars on the laptop.
review_image = "us-central1-docker.pkg.dev/jinni-editor-dev/jinni-editor/review-ui@sha256:92cd06b8b190b3d3dabcde82fb65967068b058519d7f24efea1b627a55b091a4"
