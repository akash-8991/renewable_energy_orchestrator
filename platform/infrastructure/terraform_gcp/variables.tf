variable "project_id" {
  description = "The Google Cloud Project ID"
  type        = string
}

variable "region" {
  description = "Default Google Cloud Region"
  type        = string
  default     = "asia-south1"
}

variable "environment" {
  description = "Environment name (e.g. production, staging, dev)"
  type        = string
  default     = "production"
}

variable "project_name" {
  description = "Prefix for all resource names"
  type        = string
  default     = "reo"
}

variable "db_tier" {
  description = "Cloud SQL machine tier"
  type        = string
  default     = "db-custom-2-7680" # 2 vCPU, 7.5GB RAM
}

variable "db_version" {
  description = "Cloud SQL database version"
  type        = string
  default     = "POSTGRES_16"
}

variable "redis_memory_size_gb" {
  description = "Memorystore for Redis capacity in GB"
  type        = number
  default     = 2
}

variable "enable_gke" {
  description = "Whether to provision a GKE Autopilot cluster alongside Cloud Run"
  type        = bool
  default     = false
}

variable "model_provider" {
  description = "Default AI model provider for agents"
  type        = string
  default     = "openrouter"
}

variable "openrouter_api_key" {
  description = "OpenRouter API Key (stored securely in Secret Manager)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "openrouter_model" {
  description = "OpenRouter model identifier"
  type        = string
  default     = "openai/gpt-4o-mini"
}

variable "gemini_model" {
  description = "Gemini model identifier"
  type        = string
  default     = "gemini-2.5-flash"
}

variable "gemini_api_key" {
  description = "Google Gemini API Key (stored securely in Secret Manager)"
  type        = string
  sensitive   = true
  default     = ""
}

variable "jwt_secret" {
  description = "JWT Signing Secret (stored securely in Secret Manager)"
  type        = string
  sensitive   = true
  default     = ""
}
