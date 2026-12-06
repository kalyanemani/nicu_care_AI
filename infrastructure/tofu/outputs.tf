output "backend_staging_url" {
  value = google_cloud_run_v2_service.backend_staging.uri
}

output "web_staging_url" {
  value = google_cloud_run_v2_service.web_staging.uri
}

output "pubsub_events_topic" {
  value = google_pubsub_topic.nicu_events.id
}
