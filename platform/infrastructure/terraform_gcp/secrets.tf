resource "random_password" "jwt_secret" {
  length  = 48
  special = false
}

locals {
  effective_jwt_secret = var.jwt_secret != "" ? var.jwt_secret : random_password.jwt_secret.result
  db_url               = "postgresql+psycopg2://reo_app:${random_password.db_password.result}@${google_sql_database_instance.postgres.private_ip_address}:5432/reo"
  async_db_url         = "postgresql+asyncpg://reo_app:${random_password.db_password.result}@${google_sql_database_instance.postgres.private_ip_address}:5432/reo"
}

# Database URL Secret
resource "google_secret_manager_secret" "database_url" {
  secret_id = "${var.project_name}-database-url"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "database_url" {
  secret      = google_secret_manager_secret.database_url.id
  secret_data = local.db_url
}

# Async Database URL Secret
resource "google_secret_manager_secret" "async_database_url" {
  secret_id = "${var.project_name}-async-database-url"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "async_database_url" {
  secret      = google_secret_manager_secret.async_database_url.id
  secret_data = local.async_db_url
}

# JWT Secret
resource "google_secret_manager_secret" "jwt_secret" {
  secret_id = "${var.project_name}-jwt-secret"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "jwt_secret" {
  secret      = google_secret_manager_secret.jwt_secret.id
  secret_data = local.effective_jwt_secret
}

# Gemini API Key Secret
resource "google_secret_manager_secret" "gemini_api_key" {
  secret_id = "${var.project_name}-gemini-api-key"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "gemini_api_key" {
  secret      = google_secret_manager_secret.gemini_api_key.id
  secret_data = var.gemini_api_key != "" ? var.gemini_api_key : "placeholder-set-live-key"
}

# OpenRouter API Key Secret
resource "google_secret_manager_secret" "openrouter_api_key" {
  secret_id = "${var.project_name}-openrouter-api-key"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "openrouter_api_key" {
  secret      = google_secret_manager_secret.openrouter_api_key.id
  secret_data = var.openrouter_api_key != "" ? var.openrouter_api_key : (fileexists("${path.module}/../.env") ? (can(regex("OPENROUTER_API_KEY=(.*)", file("${path.module}/../.env"))) ? trimspace(regex("OPENROUTER_API_KEY=(.*)", file("${path.module}/../.env"))[0]) : "placeholder-set-live-key") : "placeholder-set-live-key")
}

# Vault Master Key (Fernet / Connector credentials encryption)
resource "random_id" "vault_master_key_bytes" {
  byte_length = 32
}

resource "google_secret_manager_secret" "vault_master_key" {
  secret_id = "${var.project_name}-vault-master-key"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "vault_master_key" {
  secret      = google_secret_manager_secret.vault_master_key.id
  secret_data = random_id.vault_master_key_bytes.b64_url
}

# GCS S3-compatibility HMAC Access ID Secret
resource "google_secret_manager_secret" "gcs_hmac_access_id" {
  secret_id = "${var.project_name}-gcs-hmac-access-id"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "gcs_hmac_access_id" {
  secret      = google_secret_manager_secret.gcs_hmac_access_id.id
  secret_data = google_storage_hmac_key.gcs_s3_compat.access_id
}

# GCS S3-compatibility HMAC Secret Key
resource "google_secret_manager_secret" "gcs_hmac_secret" {
  secret_id = "${var.project_name}-gcs-hmac-secret"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "gcs_hmac_secret" {
  secret      = google_secret_manager_secret.gcs_hmac_secret.id
  secret_data = google_storage_hmac_key.gcs_s3_compat.secret
}

