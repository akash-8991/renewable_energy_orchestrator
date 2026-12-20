resource "google_artifact_registry_repository" "services" {
  location      = var.region
  repository_id = "${var.project_name}-services"
  description   = "Docker repository for Renewable Energy Orchestrator container images"
  format        = "DOCKER"
}
