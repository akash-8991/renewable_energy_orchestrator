resource "random_id" "db_suffix" {
  byte_length = 4
}

resource "random_password" "db_password" {
  length  = 24
  special = false
}

resource "google_sql_database_instance" "postgres" {
  name                = "${var.project_name}-postgres-${random_id.db_suffix.hex}"
  database_version    = var.db_version
  region              = var.region
  deletion_protection = false # Set true in strict enterprise production

  depends_on = [google_service_networking_connection.private_vpc_connection]

  settings {
    tier              = var.db_tier
    availability_type = var.environment == "production" ? "REGIONAL" : "ZONAL"
    disk_size         = 50
    disk_type         = "PD_SSD"
    disk_autoresize   = true

    ip_configuration {
      ipv4_enabled                                  = false
      private_network                               = google_compute_network.vpc.id
      enable_private_path_for_google_cloud_services = true
    }

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      start_time                     = "02:00"
    }

    maintenance_window {
      day  = 7 # Sunday
      hour = 3
    }

    database_flags {
      name  = "autovacuum"
      value = "on"
    }
  }
}

resource "google_sql_database" "reo" {
  name     = "reo"
  instance = google_sql_database_instance.postgres.name
}

resource "google_sql_user" "reo_app" {
  name     = "reo_app"
  instance = google_sql_database_instance.postgres.name
  password = random_password.db_password.result
}
