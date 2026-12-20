#!/usr/bin/env bash
# ==============================================================================
# Renewable Energy Orchestrator (REO) — Google Cloud Deployment Automation Script
#
# Builds container images, pushes to Google Artifact Registry, runs database
# migrations against Cloud SQL, and deploys to Google Cloud Run.
#
# Usage:
#   export GCP_PROJECT_ID="gen-lang-client-0978198910"
#   ./deploy_gcp.sh all
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Source .env file if available
if [[ -f "${ROOT_DIR}/platform/.env" ]]; then
  echo "==> Loading configuration from ${ROOT_DIR}/platform/.env..."
  while IFS='=' read -r key value || [ -n "$key" ]; do
    [[ "$key" =~ ^#.*$ ]] && continue
    [[ -z "$key" ]] && continue
    # remove surrounding quotes if present
    value="${value%\"}"
    value="${value#\"}"
    value="${value%\'}"
    value="${value#\'}"
    export "$key"="$value"
  done < "${ROOT_DIR}/platform/.env"
fi

GCP_PROJECT_ID="${GCP_PROJECT_ID:-${PROJECT_ID:-gen-lang-client-0978198910}}"
GCP_REGION="${GCP_REGION:-asia-south1}"
ACTION="${1:-all}"
REPO_NAME="reo-services"
MODEL_PROVIDER="${MODEL_PROVIDER:-openrouter}"
OPENROUTER_MODEL="${OPENROUTER_MODEL:-openai/gpt-4o-mini}"
OPENROUTER_API_KEY="${OPENROUTER_API_KEY:-}"

if [[ -z "$GCP_PROJECT_ID" ]]; then
  echo "Error: GCP_PROJECT_ID environment variable is not set." >&2
  echo "Usage: GCP_PROJECT_ID=my-project-id $0 [build-push|terraform|migrate|deploy-run|all]" >&2
  exit 1
fi

REGISTRY_BASE="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT_ID}/${REPO_NAME}"

echo "================================================================================"
echo " Renewable Energy Orchestrator (REO) — GCP Deployment"
echo " Project:  $GCP_PROJECT_ID"
echo " Region:   $GCP_REGION"
echo " Action:   $ACTION"
echo " Registry: $REGISTRY_BASE"
echo " AI Model: $MODEL_PROVIDER / $OPENROUTER_MODEL"
echo "================================================================================"

# Authenticate Docker with Artifact Registry
auth_docker() {
  echo "==> Configuring Docker authentication for Artifact Registry in ${GCP_REGION}..."
  gcloud auth configure-docker "${GCP_REGION}-docker.pkg.dev" --quiet
}

# Pre-provision Artifact Registry so build_and_push has a target repository
pre_provision_registry() {
  echo "==> Ensuring Artifact Registry repository '${REPO_NAME}' exists..."
  cd "${SCRIPT_DIR}/terraform_gcp"
  terraform init
  terraform apply -auto-approve \
    -target=google_artifact_registry_repository.services \
    -var="project_id=${GCP_PROJECT_ID}" \
    -var="region=${GCP_REGION}" \
    -var="enable_gke=false"
}

# Build and Push container images
build_and_push() {
  auth_docker
  cd "$ROOT_DIR"

  echo "==> Building and pushing API image..."
  docker build --platform linux/amd64 -f platform/backend/Dockerfile -t "${REGISTRY_BASE}/api:latest" .
  docker push "${REGISTRY_BASE}/api:latest"

  echo "==> Fetching Cloud Run API endpoint for frontend build..."
  API_URL=$(gcloud run services describe reo-api --region="${GCP_REGION}" --format="value(status.url)" 2>/dev/null || echo "")

  echo "==> Building and pushing Frontend Web image (VITE_API_BASE_URL=${API_URL:-empty})..."
  docker build --platform linux/amd64 -f platform/frontend/Dockerfile.prod \
    --build-arg "VITE_API_BASE_URL=${API_URL}" \
    -t "${REGISTRY_BASE}/web:latest" platform/frontend
  docker push "${REGISTRY_BASE}/web:latest"

  echo "==> Building and pushing Optimizer Worker image..."
  docker build --platform linux/amd64 -f platform/policy/Dockerfile -t "${REGISTRY_BASE}/optimizer-worker:latest" .
  docker push "${REGISTRY_BASE}/optimizer-worker:latest"

  echo "==> Building and pushing Agent Worker image..."
  docker build --platform linux/amd64 -f platform/agent/Dockerfile -t "${REGISTRY_BASE}/agent-worker:latest" .
  docker push "${REGISTRY_BASE}/agent-worker:latest"

  echo "==> Building and pushing Export Worker image..."
  docker build --platform linux/amd64 -f platform/output/export-worker/Dockerfile -t "${REGISTRY_BASE}/export-worker:latest" .
  docker push "${REGISTRY_BASE}/export-worker:latest"

  echo "==> Building and pushing Edge Simulator image..."
  docker build --platform linux/amd64 -f platform/infrastructure/edge-simulator/Dockerfile -t "${REGISTRY_BASE}/edge-simulator:latest" .
  docker push "${REGISTRY_BASE}/edge-simulator:latest"

  echo "==> Building and pushing OT Gateway Simulator image..."
  docker build --platform linux/amd64 -f platform/guardrails/ot-gateway-sim/Dockerfile -t "${REGISTRY_BASE}/ot-gateway-sim:latest" .
  docker push "${REGISTRY_BASE}/ot-gateway-sim:latest"

  echo "==> All 7 images built and pushed successfully to Artifact Registry."
}

# Apply Full Terraform Infrastructure
apply_terraform() {
  echo "==> Applying full GCP Terraform infrastructure in ${SCRIPT_DIR}/terraform_gcp..."
  cd "${SCRIPT_DIR}/terraform_gcp"
  terraform init
  terraform apply -auto-approve \
    -var="project_id=${GCP_PROJECT_ID}" \
    -var="region=${GCP_REGION}" \
    -var="openrouter_api_key=${OPENROUTER_API_KEY}" \
    -var="openrouter_model=${OPENROUTER_MODEL}" \
    -var="model_provider=${MODEL_PROVIDER}" \
    -var="enable_gke=false"
}

# Run Alembic migrations and demo seed against Cloud SQL
run_migrations() {
  echo "==> Running database migrations via Cloud Run Job..."
  gcloud run jobs deploy reo-migrate \
    --image="${REGISTRY_BASE}/api:latest" \
    --region="${GCP_REGION}" \
    --command="python" \
    --args="/app/platform/database/migrate.py" \
    --set-secrets="DATABASE_URL=reo-database-url:latest,ASYNC_DATABASE_URL=reo-async-database-url:latest" \
    --vpc-connector="reo-connector" \
    --service-account="reo-workload-sa@${GCP_PROJECT_ID}.iam.gserviceaccount.com" \
    --quiet || true

  echo "==> Executing migration job..."
  gcloud run jobs execute reo-migrate --region="${GCP_REGION}" --wait

  echo "==> Seeding database via Cloud Run Job..."
  gcloud run jobs deploy reo-seed \
    --image="${REGISTRY_BASE}/api:latest" \
    --region="${GCP_REGION}" \
    --command="python" \
    --args="/app/platform/database/seed.py" \
    --set-secrets="DATABASE_URL=reo-database-url:latest,ASYNC_DATABASE_URL=reo-async-database-url:latest" \
    --vpc-connector="reo-connector" \
    --service-account="reo-workload-sa@${GCP_PROJECT_ID}.iam.gserviceaccount.com" \
    --quiet || true

  echo "==> Executing seed job..."
  gcloud run jobs execute reo-seed --region="${GCP_REGION}" --wait
  echo "==> Migrations and seeding applied successfully."
}

# Update Cloud Run Web with correct backend URL
update_web_with_api_url() {
  echo "==> Updating Web frontend with live backend API URL..."
  cd "$ROOT_DIR"
  API_URL=$(gcloud run services describe reo-api --region="${GCP_REGION}" --format="value(status.url)" 2>/dev/null || echo "")
  if [[ -n "$API_URL" ]]; then
    echo "Live API URL discovered: $API_URL"
    docker build --platform linux/amd64 -f platform/frontend/Dockerfile.prod \
      --build-arg "VITE_API_BASE_URL=${API_URL}" \
      -t "${REGISTRY_BASE}/web:latest" platform/frontend
    docker push "${REGISTRY_BASE}/web:latest"
    gcloud run services update reo-web --region="${GCP_REGION}" --image="${REGISTRY_BASE}/web:latest" --quiet
  fi
}

case "$ACTION" in
  pre-registry)
    pre_provision_registry
    ;;
  build-push)
    build_and_push
    ;;
  terraform)
    apply_terraform
    ;;
  migrate)
    run_migrations
    ;;
  deploy-run)
    update_web_with_api_url
    ;;
  all)
    pre_provision_registry
    build_and_push
    apply_terraform
    run_migrations
    update_web_with_api_url
    ;;
  *)
    echo "Unknown action: $ACTION" >&2
    echo "Valid actions: pre-registry | build-push | terraform | migrate | deploy-run | all" >&2
    exit 1
    ;;
esac

echo "================================================================================"
echo " ==> REO GCP Deployment completed successfully!"
echo "================================================================================"
cd "${SCRIPT_DIR}/terraform_gcp"
terraform output
