terraform {
  required_version = ">= 1.9"

  # Created by infra/bootstrap/bootstrap.ps1 (M0-07).
  backend "gcs" {
    bucket = "jinni-editor-dev-tfstate"
    prefix = "jinni-editor/dev"
  }

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }
}
