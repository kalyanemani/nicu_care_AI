"""Tests for the decoupled PySpark Medallion Pipeline (Bronze -> Silver -> Gold + OpenLineage)."""
import json
from pathlib import Path
from data_pipeline.medallion_pipeline import MedallionPipeline


def test_medallion_bronze_silver_gold_end_to_end(tmp_path: Path):
    src = tmp_path / "data"
    (src / "logs" / "baby_demo").mkdir(parents=True)
    (src / "telemetry").mkdir(parents=True)

    # Seed valid, duplicate, and corrupt/out-of-bounds feed entries
    feeds = [
        {"entry_id": "f1", "baby_id": "baby_demo", "volume_ml": 50.0, "feed_type": "fortified_breast_milk", "timestamp": "2026-12-06T08:00:00"},
        {"entry_id": "f1", "baby_id": "baby_demo", "volume_ml": 50.0, "feed_type": "fortified_breast_milk", "timestamp": "2026-12-06T08:00:00"},
        {"entry_id": "f2", "baby_id": "baby_demo", "volume_ml": 45.0, "feed_type": "breast_milk", "timestamp": "2026-12-06T11:00:00"},
        {"entry_id": "f_bad", "baby_id": "baby_demo", "volume_ml": 999.0, "feed_type": "milk", "timestamp": "2026-12-06T12:00:00"},
    ]
    (src / "logs" / "baby_demo" / "feeds.json").write_text(json.dumps(feeds), encoding="utf-8")

    # Seed notification with sensitive PII to confirm SHA-256 hashing in Silver
    notifs = [
        {"id": "n1", "baby_id": "baby_demo", "category": "FEEDING", "status": "SENT", "recipient_email": "mother@example.com", "recipient_phone": "+919876543210", "timestamp": "2026-12-06 08:00:00"}
    ]
    (src / "notifications_log.json").write_text(json.dumps(notifs), encoding="utf-8")

    traces = [
        {"trace_id": "t1", "baby_id": "baby_demo", "total_duration_ms": 180.5, "status": "OK", "metrics": {"token_reduction_pct": 62.0, "ragas_scores": {"generation": {"faithfulness": 0.96, "harm_prevention_score": 1.0}}}}
    ]
    (src / "telemetry" / "traces.jsonl").write_text("\n".join(json.dumps(x) for x in traces) + "\n", encoding="utf-8")

    lakehouse = tmp_path / "lakehouse"
    pipeline = MedallionPipeline(source_data_dir=src, lakehouse_dir=lakehouse)
    result = pipeline.run_all()

    assert result["status"] == "SUCCESS"
    assert result["bronze"]["bronze_feeds"] == 4
    # Deduplicated to 2 valid + 1 quarantined out-of-bounds
    assert result["silver"]["silver_feeds"] == 2
    assert result["silver"]["quarantined_feeds"] == 1

    # Confirm PII masked in Silver
    silver_notifs = json.loads((lakehouse / "silver" / "notifications.json").read_text(encoding="utf-8"))
    assert "mother@example.com" not in json.dumps(silver_notifs)
    assert len(silver_notifs[0]["recipient_email_hash"]) == 16

    # Confirm Gold KPIs
    nutr = result["gold"]["nutrition_kpis"]
    assert len(nutr) == 1
    assert nutr[0]["total_feeds"] == 2
    assert nutr[0]["total_volume_ml"] == 95.0
    assert result["gold"]["ai_kpis"]["avg_ragas_faithfulness"] == 0.96

    # Confirm OpenLineage events emitted for all 3 hops
    lineage_lines = (lakehouse / "_lineage" / "openlineage_events.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lineage_lines) == 3
