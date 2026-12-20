# GKE Autopilot Cluster — accommodates Kubernetes workloads alongside or in lieu of Cloud Run
resource "google_container_cluster" "autopilot" {
  count = var.enable_gke ? 1 : 0

  name             = "${var.project_name}-autopilot-cluster"
  location         = var.region
  enable_autopilot = true

  network    = google_compute_network.vpc.id
  subnetwork = google_compute_subnetwork.subnet.id

  ip_allocation_policy {
    cluster_secondary_range_name  = "gke-pods"
    services_secondary_range_name = "gke-services"
  }

  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = false
    master_ipv4_cidr_block  = "172.16.0.0/28"
  }

  release_channel {
    channel = "REGULAR"
  }

  depends_on = [
    google_compute_subnetwork.subnet,
    google_service_networking_connection.private_vpc_connection
  ]
}
