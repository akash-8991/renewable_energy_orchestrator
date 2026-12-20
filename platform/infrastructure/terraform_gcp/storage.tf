resource "google_storage_bucket" "lakehouse" {
  name                        = "${var.project_name}-lakehouse-${var.project_id}"
  location                    = var.region
  uniform_bucket_level_access = true

  versioning {
    enabled = true
  }
}

resource "google_storage_bucket" "exports" {
  name                        = "${var.project_name}-exports-${var.project_id}"
  location                    = var.region
  uniform_bucket_level_access = true

  lifecycle_rule {
    condition {
      age = 90
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket" "quarantine" {
  name                        = "${var.project_name}-quarantine-${var.project_id}"
  location                    = var.region
  uniform_bucket_level_access = true
}

resource "google_storage_bucket" "audit_vault" {
  name                        = "${var.project_name}-audit-vault-${var.project_id}"
  location                    = var.region
  uniform_bucket_level_access = true

  versioning {
    enabled = true
  }
}

# Dedicated drop bucket for local data ingestion — mounted as /data in Cloud Run
resource "google_storage_bucket" "data_drop" {
  name                        = "${var.project_name}-data-${var.project_id}"
  location                    = var.region
  uniform_bucket_level_access = true
}

# GCS S3-compatibility HMAC key for Boto3 presigned URLs & export uploads
resource "google_storage_hmac_key" "gcs_s3_compat" {
  service_account_email = google_service_account.workload_sa.email
}


