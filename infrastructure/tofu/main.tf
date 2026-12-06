# ── Artifact Registry ────────────────────────────────────────────────────────
resource "google_artifact_registry_repository" "nicu_repo" {
  location      = var.region
  repository_id = var.artifact_repo
  description   = "Container registry for NICU HomeCare AI web & backend services"
  format        = "DOCKER"
}

# ── Event-Driven Streaming Bus (GCP Free Tier Pub/Sub) ───────────────────────
resource "google_pubsub_topic" "nicu_events_dlq" {
  name = "nicu-care-events-dlq"
}

resource "google_pubsub_topic" "nicu_events" {
  name = "nicu-care-events"
}

resource "google_pubsub_subscription" "nicu_events_sub" {
  name  = "nicu-care-events-medallion-sub"
  topic = google_pubsub_topic.nicu_events.id

  ack_deadline_seconds       = 30
  message_retention_duration = "86400s"

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.nicu_events_dlq.id
    max_delivery_attempts = 5
  }
}

# ── Firestore Native Databases (Environment Isolation) ───────────────────────
resource "google_firestore_database" "staging_db" {
  project     = var.project_id
  name        = "staging-db"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"
}

# ── Cloud Run v2 Services (Staging & Production) ─────────────────────────────
resource "google_cloud_run_v2_service" "backend_staging" {
  name     = "nicu-care-backend-staging"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    max_instance_request_concurrency = 80
    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }
    containers {
      image = "${var.region}-docker.pkg.dev/${var.project_id}/${var.artifact_repo}/nicu-care-backend-staging:${var.backend_image_tag}"
      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }
      env {
        name  = "ENVIRONMENT"
        value = "staging"
      }
      env {
        name  = "FIRESTORE_DATABASE_ID"
        value = "staging-db"
      }
      env {
        name  = "USE_CLOUD_FIRESTORE"
        value = "true"
      }
      env {
        name  = "LOG_LEVEL"
        value = "DEBUG"
      }
      env {
        name  = "GCP_PUBSUB_TOPIC"
        value = google_pubsub_topic.nicu_events.id
      }
    }
  }
}

resource "google_cloud_run_v2_service" "web_staging" {
  name     = "nicu-care-web-staging"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }
    containers {
      image = "${var.region}-docker.pkg.dev/${var.project_id}/${var.artifact_repo}/nicu-care-web-staging:${var.web_image_tag}"
      ports {
        container_port = 8080
      }
      resources {
        limits = {
          cpu    = "1"
          memory = "256Mi"
        }
      }
    }
  }
}

# ── Cloud Scheduler Cron Jobs (IST Timezone) ─────────────────────────────────
resource "google_cloud_scheduler_job" "reminders_staging" {
  name        = "nicu-reminders-staging-job"
  description = "Every-2-min reminder, sterilization & medication sweep across staging babies"
  schedule    = "*/2 * * * *"
  time_zone   = "Asia/Kolkata"
  region      = var.region

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.backend_staging.uri}/api/v1/reminders/trigger-check"
  }
}
