"""
Event-Driven Streaming Bus for NICU HomeCare AI.
Publishes real-time clinical and agent telemetry events to:
  1. Redpanda / Apache Kafka (when KAFKA_BOOTSTRAP_SERVERS configured)
  2. GCP Cloud Pub/Sub (when GCP_PUBSUB_TOPIC + GCP credentials active)
  3. Local JSONL append-only Event Stream (data/telemetry/event_stream.jsonl fallback)
Feeds the decoupled PySpark Medallion Bronze ingestion layer.
"""
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..core.logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("event_bus")

EVENT_STREAM_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "telemetry" / "event_stream.jsonl"
EVENT_STREAM_FILE.parent.mkdir(parents=True, exist_ok=True)


class EventBusService:
    """Unified event publisher bridging FastAPI microservices to Kafka/Redpanda and GCP Pub/Sub."""

    def __init__(self, stream_file: Path = EVENT_STREAM_FILE):
        self.stream_file = stream_file
        self.kafka_servers = os.getenv("KAFKA_BOOTSTRAP_SERVERS")
        self.kafka_topic = os.getenv("KAFKA_EVENTS_TOPIC", "nicu.care.events")
        self.pubsub_topic = os.getenv("GCP_PUBSUB_TOPIC")
        self._kafka_producer = None

    def _publish_kafka(self, payload: Dict[str, Any]) -> bool:
        if not self.kafka_servers or os.getenv("TESTING", "false").lower() == "true":
            return False
        try:
            from kafka import KafkaProducer
            if self._kafka_producer is None:
                self._kafka_producer = KafkaProducer(
                    bootstrap_servers=self.kafka_servers,
                    value_serializer=lambda v: json.dumps(v).encode("utf-8"),
                    request_timeout_ms=2000,
                )
            self._kafka_producer.send(self.kafka_topic, payload)
            return True
        except Exception as e:
            log_stage_debug(logger, "EVENT_BUS", f"Kafka/Redpanda publish notice: {e}")
            return False

    def _publish_pubsub(self, payload: Dict[str, Any]) -> bool:
        if not self.pubsub_topic or os.getenv("TESTING", "false").lower() == "true":
            return False
        try:
            from google.cloud import pubsub_v1
            publisher = pubsub_v1.PublisherClient()
            publisher.publish(self.pubsub_topic, json.dumps(payload).encode("utf-8"))
            return True
        except Exception as e:
            log_stage_debug(logger, "EVENT_BUS", f"Pub/Sub publish notice: {e}")
            return False

    def publish(self, event_type: str, baby_id: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Publishes a normalized domain event and records audit copy to local stream."""
        event = {
            "event_id": f"evt_{uuid.uuid4().hex[:12]}",
            "event_type": event_type,
            "baby_id": baby_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data or {},
        }

        sent_kafka = self._publish_kafka(event)
        sent_pubsub = self._publish_pubsub(event)
        event["transport"] = (
            "kafka" if sent_kafka else ("gcp_pubsub" if sent_pubsub else "local_jsonl_stream")
        )

        try:
            with open(self.stream_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(event, default=str) + "\n")
        except Exception:
            pass

        log_stage_debug(
            logger,
            "EVENT_BUS",
            f"Published {event_type} ({event['event_id']}) via {event['transport']}",
            baby_id=baby_id,
        )
        return event

    def get_recent_events(self, limit: int = 30) -> List[Dict[str, Any]]:
        if not self.stream_file.exists():
            return []
        try:
            lines = [ln for ln in self.stream_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            return [json.loads(ln) for ln in reversed(lines[-limit:])]
        except Exception:
            return []


event_bus = EventBusService()
