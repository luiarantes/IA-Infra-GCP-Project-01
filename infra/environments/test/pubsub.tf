# Fila do fluxo de microsservicos da fase 8 (gateway -> service-api ->
# fila -> service-worker -> service-downstream) com Dead Letter Queue (DLQ)
# e permissoes IAM granulares por recurso (impedindo acesso a budget-alerts).
resource "google_pubsub_topic" "microservices_queue" {
  project = var.project_id
  name    = "microservices-queue"

  depends_on = [google_project_service.apis]
}

resource "google_pubsub_topic" "microservices_queue_dlq" {
  project = var.project_id
  name    = "microservices-queue-dlq"

  depends_on = [google_project_service.apis]
}

# Pull (nao push): o service-worker consome via streaming pull da
# biblioteca cliente, sem precisar expor endpoint HTTP nenhum para o
# Pub/Sub empurrar mensagens.
resource "google_pubsub_subscription" "microservices_queue_worker" {
  project = var.project_id
  name    = "microservices-queue-worker-pull"
  topic   = google_pubsub_topic.microservices_queue.id

  ack_deadline_seconds = 30

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.microservices_queue_dlq.id
    max_delivery_attempts = 5
  }

  depends_on = [
    google_pubsub_topic.microservices_queue,
    google_pubsub_topic.microservices_queue_dlq,
  ]
}

resource "google_pubsub_subscription" "microservices_queue_dlq" {
  project              = var.project_id
  name                 = "microservices-queue-dlq-sub"
  topic                = google_pubsub_topic.microservices_queue_dlq.id
  ack_deadline_seconds = 60

  depends_on = [google_pubsub_topic.microservices_queue_dlq]
}

resource "google_pubsub_topic_iam_member" "microservices_dlq_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.microservices_queue_dlq.name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:service-${var.project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

resource "google_pubsub_subscription_iam_member" "microservices_dlq_subscriber" {
  project      = var.project_id
  subscription = google_pubsub_subscription.microservices_queue_worker.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:service-${var.project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

# Least privilege: a GSA dos microsservicos so acessa esta fila especifica.
resource "google_pubsub_topic_iam_member" "microservices_queue_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.microservices_queue.name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${module.microservices_workload_identity.gsa_email}"
}

resource "google_pubsub_subscription_iam_member" "microservices_queue_subscriber" {
  project      = var.project_id
  subscription = google_pubsub_subscription.microservices_queue_worker.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${module.microservices_workload_identity.gsa_email}"
}
