variable "project_id" {
  description = "GCP Project ID"
  type        = string
  default     = "project-bd847704-1e76-422c-b26"
}

variable "region" {
  description = "Primary GCP Region (Free Tier Eligible)"
  type        = string
  default     = "us-central1"
}

variable "artifact_repo" {
  description = "Artifact Registry Docker repository name"
  type        = string
  default     = "nicu-repo"
}

variable "backend_image_tag" {
  description = "Container tag for backend deployments"
  type        = string
  default     = "latest"
}

variable "web_image_tag" {
  description = "Container tag for web frontend deployments"
  type        = string
  default     = "latest"
}
