output "api_url" {
  description = "Cloud Run API Service URL"
  value       = google_cloud_run_v2_service.api.uri
}

output "web_url" {
  description = "Cloud Run Web Dashboard URL"
  value       = google_cloud_run_v2_service.web.uri
}

output "cloudsql_instance_name" {
  description = "Cloud SQL Instance Name"
  value       = google_sql_database_instance.postgres.name
}

output "cloudsql_connection_name" {
  description = "Cloud SQL Connection Name for Cloud SQL Auth Proxy"
  value       = google_sql_database_instance.postgres.connection_name
}

output "cloudsql_private_ip" {
  description = "Cloud SQL Internal Private IP Address"
  value       = google_sql_database_instance.postgres.private_ip_address
}

output "redis_host" {
  description = "Google Cloud Memorystore Redis Endpoint IP"
  value       = google_redis_instance.redis.host
}

output "redis_port" {
  description = "Google Cloud Memorystore Redis Port"
  value       = google_redis_instance.redis.port
}

output "artifact_registry_repository" {
  description = "Docker image repository URL"
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.services.name}"
}

output "data_drop_bucket" {
  description = "GCS bucket mounted as /data in Cloud Run for local file drops"
  value       = google_storage_bucket.data_drop.name
}

output "gke_cluster_name" {
  description = "GKE Autopilot cluster name (if enabled)"
  value       = var.enable_gke ? google_container_cluster.autopilot[0].name : "disabled"
}
