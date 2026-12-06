"""
OpenLineage Data Lineage Emitter for NICU Medallion Pipeline.
Emits OpenLineage-compliant RunEvents documenting dataset + column-level lineage
across Bronze -> Silver -> Gold transformations (to local JSONL + Marquez OSS API).
"""
import json
import os
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


DEFAULT_LINEAGE_FILE = (
    Path(__file__).resolve().parent / "lakehouse" / "_lineage" / "openlineage_events.jsonl"
)


def emit_openlineage_event(
    job_name: str,
    inputs: List[Dict[str, Any]],
    outputs: List[Dict[str, Any]],
    event_type: str = "COMPLETE",
    namespace: str = "nicu-medallion-lakehouse",
    lineage_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Emits an OpenLineage RunEvent to disk and optionally to Marquez HTTP API."""
    run_id = str(uuid.uuid4())
    event = {
        "eventType": event_type,
        "eventTime": datetime.now(timezone.utc).isoformat(),
        "run": {"runId": run_id},
        "job": {"namespace": namespace, "name": job_name},
        "inputs": inputs,
        "outputs": outputs,
        "producer": "https://github.com/kalyanemani/nicu_care_AI/data_pipeline",
        "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json",
    }

    target_file = lineage_file or DEFAULT_LINEAGE_FILE
    target_file.parent.mkdir(parents=True, exist_ok=True)
    with open(target_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")

    marquez_url = os.getenv("OPENLINEAGE_URL")
    if marquez_url:
        try:
            req = urllib.request.Request(
                f"{marquez_url.rstrip('/')}/api/v1/lineage",
                data=json.dumps(event).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=3):
                pass
        except Exception:
            pass

    return event
