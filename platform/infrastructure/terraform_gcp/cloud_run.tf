locals {
  registry_base = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.services.name}"
}

# ------------------------------------------------------------------------------
# 1. API Service (FastAPI)
# ------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "api" {
  name     = "${var.project_name}-api"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  depends_on = [
    google_secret_manager_secret_version.database_url,
    google_secret_manager_secret_version.async_database_url,
    google_secret_manager_secret_version.jwt_secret,
    google_secret_manager_secret_version.openrouter_api_key,
    google_secret_manager_secret_version.gemini_api_key,
    google_secret_manager_secret_version.vault_master_key,
    google_secret_manager_secret_version.gcs_hmac_access_id,
    google_secret_manager_secret_version.gcs_hmac_secret,
  ]

  template {
    service_account = google_service_account.workload_sa.email

    vpc_access {
      connector = google_vpc_access_connector.serverless_connector.id
      egress    = "PRIVATE_RANGES_ONLY"
    }

    volumes {
      name = "data-volume"
      gcs {
        bucket    = google_storage_bucket.data_drop.name
        read_only = false
      }
    }

    containers {
      image = "${local.registry_base}/api:latest"

      volume_mounts {
        name       = "data-volume"
        mount_path = "/data"
      }

      ports {
        container_port = 8000
      }

      resources {
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
      }

      env {
        name  = "ENVIRONMENT"
        value = var.environment
      }
      env {
        name  = "SIMULATORS_ENABLED"
        value = "true"
      }
      env {
        name  = "CORS_ALLOWED_ORIGINS"
        value = "https://reo-web-959025068914.asia-south1.run.app,https://reo-web-d7ix5rx7bq-el.a.run.app,${google_cloud_run_v2_service.web.uri}"
      }
      env {
        name  = "REDIS_URL"
        value = "redis://${google_redis_instance.redis.host}:${google_redis_instance.redis.port}/0"
      }
      env {
        name  = "MODEL_PROVIDER"
        value = var.model_provider
      }
      env {
        name  = "OPENROUTER_MODEL"
        value = var.openrouter_model
      }
      env {
        name  = "GEMINI_MODEL"
        value = var.gemini_model
      }
      env {
        name  = "OT_GATEWAY_URL"
        value = google_cloud_run_v2_service.ot_gateway.uri
      }
      env {
        name  = "S3_ENDPOINT_URL"
        value = "https://storage.googleapis.com"
      }
      env {
        name  = "S3_REGION"
        value = var.region
      }
      env {
        name  = "S3_BUCKET_EXPORTS"
        value = google_storage_bucket.exports.name
      }
      env {
        name  = "S3_BUCKET_LAKEHOUSE"
        value = google_storage_bucket.lakehouse.name
      }
      env {
        name  = "S3_BUCKET_QUARANTINE"
        value = google_storage_bucket.quarantine.name
      }

      # Secrets mounted from Secret Manager
      env {
        name = "DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.database_url.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "ASYNC_DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.async_database_url.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "JWT_SECRET"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.jwt_secret.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "VAULT_MASTER_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.vault_master_key.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "S3_ACCESS_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gcs_hmac_access_id.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "S3_SECRET_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gcs_hmac_secret.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "GEMINI_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gemini_api_key.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "OPENROUTER_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.openrouter_api_key.secret_id
            version = "latest"
          }
        }
      }

      startup_probe {
        http_get {
          path = "/health"
          port = 8000
        }
        initial_delay_seconds = 10
        period_seconds        = 10
        failure_threshold     = 5
      }
    }
  }
}

resource "google_cloud_run_v2_service_iam_member" "api_public" {
  name     = google_cloud_run_v2_service.api.name
  location = google_cloud_run_v2_service.api.location
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ------------------------------------------------------------------------------
# 2. Frontend Web Service
# ------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "web" {
  name     = "${var.project_name}-web"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.workload_sa.email

    containers {
      image = "${local.registry_base}/web:latest"

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
      }
    }
  }
}

resource "google_cloud_run_v2_service_iam_member" "web_public" {
  name     = google_cloud_run_v2_service.web.name
  location = google_cloud_run_v2_service.web.location
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ------------------------------------------------------------------------------
# 3. OT Gateway Simulator
# ------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "ot_gateway" {
  name     = "${var.project_name}-ot-gateway-sim"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  depends_on = [
    google_secret_manager_secret_version.database_url,
    google_secret_manager_secret_version.async_database_url,
  ]

  template {
    service_account = google_service_account.workload_sa.email

    vpc_access {
      connector = google_vpc_access_connector.serverless_connector.id
      egress    = "PRIVATE_RANGES_ONLY"
    }

    containers {
      image = "${local.registry_base}/ot-gateway-sim:latest"

      ports {
        container_port = 8010
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
      }

      env {
        name  = "ENVIRONMENT"
        value = var.environment
      }
      env {
        name  = "SIMULATORS_ENABLED"
        value = "true"
      }
      env {
        name  = "REDIS_URL"
        value = "redis://${google_redis_instance.redis.host}:${google_redis_instance.redis.port}/0"
      }
      env {
        name = "DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.database_url.secret_id
            version = "latest"
          }
        }
      }
    }
  }
}

resource "google_cloud_run_v2_service_iam_member" "ot_gateway_public" {
  name     = google_cloud_run_v2_service.ot_gateway.name
  location = google_cloud_run_v2_service.ot_gateway.location
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ------------------------------------------------------------------------------
# 4. Continuous Background Workers (Always-Allocated CPU)
# ------------------------------------------------------------------------------
locals {
  workers = {
    optimizer-worker = { cpu = "2", memory = "4Gi" }
    agent-worker     = { cpu = "1", memory = "2Gi" }
    export-worker    = { cpu = "1", memory = "1Gi" }
    edge-simulator   = { cpu = "1", memory = "1Gi" }
  }
}

resource "google_cloud_run_v2_service" "workers" {
  for_each = local.workers

  name     = "${var.project_name}-${each.key}"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_INTERNAL_ONLY"

  depends_on = [
    google_secret_manager_secret_version.database_url,
    google_secret_manager_secret_version.async_database_url,
    google_secret_manager_secret_version.jwt_secret,
    google_secret_manager_secret_version.openrouter_api_key,
    google_secret_manager_secret_version.gemini_api_key,
    google_secret_manager_secret_version.vault_master_key,
    google_secret_manager_secret_version.gcs_hmac_access_id,
    google_secret_manager_secret_version.gcs_hmac_secret,
  ]

  template {
    service_account = google_service_account.workload_sa.email

    scaling {
      min_instance_count = 1
      max_instance_count = 3
    }

    vpc_access {
      connector = google_vpc_access_connector.serverless_connector.id
      egress    = "PRIVATE_RANGES_ONLY"
    }

    containers {
      image = "${local.registry_base}/${each.key}:latest"

      resources {
        cpu_idle = false # Continuous background CPU allocation for workers
        limits = {
          cpu    = each.value.cpu
          memory = each.value.memory
        }
      }

      env {
        name  = "ENVIRONMENT"
        value = var.environment
      }
      env {
        name  = "SIMULATORS_ENABLED"
        value = "true"
      }
      env {
        name  = "REDIS_URL"
        value = "redis://${google_redis_instance.redis.host}:${google_redis_instance.redis.port}/0"
      }
      env {
        name  = "MODEL_PROVIDER"
        value = var.model_provider
      }
      env {
        name  = "OPENROUTER_MODEL"
        value = var.openrouter_model
      }
      env {
        name  = "GEMINI_MODEL"
        value = var.gemini_model
      }
      env {
        name  = "OT_GATEWAY_URL"
        value = google_cloud_run_v2_service.ot_gateway.uri
      }
      env {
        name  = "S3_ENDPOINT_URL"
        value = "https://storage.googleapis.com"
      }
      env {
        name  = "S3_REGION"
        value = var.region
      }
      env {
        name  = "S3_BUCKET_EXPORTS"
        value = google_storage_bucket.exports.name
      }
      env {
        name  = "S3_BUCKET_LAKEHOUSE"
        value = google_storage_bucket.lakehouse.name
      }
      env {
        name  = "S3_BUCKET_QUARANTINE"
        value = google_storage_bucket.quarantine.name
      }

      env {
        name = "DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.database_url.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "ASYNC_DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.async_database_url.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "JWT_SECRET"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.jwt_secret.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "VAULT_MASTER_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.vault_master_key.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "S3_ACCESS_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gcs_hmac_access_id.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "S3_SECRET_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gcs_hmac_secret.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "GEMINI_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.gemini_api_key.secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "OPENROUTER_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.openrouter_api_key.secret_id
            version = "latest"
          }
        }
      }

      startup_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        initial_delay_seconds = 5
        period_seconds        = 10
        failure_threshold     = 3
      }
    }
  }
}
