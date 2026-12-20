resource "google_service_account" "workload_sa" {
  account_id   = "${var.project_name}-workload-sa"
  display_name = "REO Platform Workload Service Account"
}

locals {
  workload_roles = [
    "roles/cloudsql.client",
    "roles/secretmanager.secretAccessor",
    "roles/storage.objectAdmin",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ]
}

resource "google_project_iam_member" "workload_permissions" {
  for_each = toset(local.workload_roles)
  project  = var.project_id
  role     = each.key
  member   = "serviceAccount:${google_service_account.workload_sa.email}"
}

# Workload Identity binding for GKE if enabled
resource "google_service_account_iam_member" "gke_workload_identity" {
  count              = var.enable_gke ? 1 : 0
  service_account_id = google_service_account.workload_sa.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project_id}.svc.id.goog[reo/reo-sa]"
}
