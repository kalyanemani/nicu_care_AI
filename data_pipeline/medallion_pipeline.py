"""
Decoupled PySpark Medallion Architecture Pipeline (Bronze -> Silver -> Gold).
Runs outside the lightweight 512Mi Cloud Run FastAPI serving container
(e.g., local Docker worker, Cloud Run Job, or GitHub Actions CI).

Supports real Apache Spark (`pyspark.sql`) when Java + PySpark are installed,
with a schema-identical local Python/JSON engine fallback for lightweight dev runs.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .lineage import emit_openlineage_event

try:
    from pyspark.sql import SparkSession
    from pyspark.sql import functions as F
    from pyspark.sql.types import DoubleType, IntegerType, StringType, StructField, StructType
    PYSPARK_AVAILABLE = True
except Exception:
    PYSPARK_AVAILABLE = False


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = REPO_ROOT / "nicu_care_backend" / "data"
DEFAULT_LAKEHOUSE_DIR = Path(__file__).resolve().parent / "lakehouse"


def _hash_pii(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return hashlib.sha256(str(value).strip().lower().encode("utf-8")).hexdigest()[:16]


def _is_java_11_plus() -> bool:
    """Checks if Java 11+ (required by PySpark 3.5+) is available without blocking."""
    import re
    import shutil
    import subprocess
    if not shutil.which("java"):
        return False
    try:
        proc = subprocess.run(["java", "-version"], capture_output=True, text=True, timeout=3)
        out = (proc.stderr or "") + (proc.stdout or "")
        m = re.search(r'version\s+"(\d+)(?:\.(\d+))?', out)
        if not m:
            return False
        major = int(m.group(1))
        # Java 8 prints "1.8.0_xxx", Java 11/17 prints "11.x" / "17.x"
        if major == 1:
            major = int(m.group(2) or 0)
        return major >= 11
    except Exception:
        return False


def create_spark_session(app_name: str = "NICU-Medallion-ETL") -> Optional[Any]:
    """Creates local SparkSession when PySpark & Java 11+ are available (e.g. Docker / GitHub Actions CI)."""
    if not PYSPARK_AVAILABLE:
        return None
    if os.getenv("DISABLE_PYSPARK_JVM", "false").lower() == "true":
        return None
    # On Windows without HADOOP_HOME/winutils or with Java < 11, cleanly use Python Medallion engine
    if not _is_java_11_plus():
        return None
    if os.name == "nt" and not os.getenv("HADOOP_HOME") and os.getenv("FORCE_WINDOWS_SPARK", "false").lower() != "true":
        return None
    try:
        builder = (
            SparkSession.builder.appName(app_name)
            .master(os.getenv("SPARK_MASTER", "local[*]"))
            .config("spark.driver.host", "127.0.0.1")
            .config("spark.driver.bindAddress", "127.0.0.1")
            .config("spark.sql.shuffle.partitions", "2")
            .config("spark.ui.enabled", "false")
        )
        return builder.getOrCreate()
    except Exception:
        return None


class MedallionPipeline:
    """Orchestrates Bronze -> Silver -> Gold transformations + OpenLineage tracking."""

    def __init__(self, source_data_dir: Optional[Path] = None, lakehouse_dir: Optional[Path] = None):
        self.source_dir = Path(source_data_dir or DEFAULT_DATA_DIR)
        self.lakehouse_dir = Path(lakehouse_dir or DEFAULT_LAKEHOUSE_DIR)
        self.bronze_dir = self.lakehouse_dir / "bronze"
        self.silver_dir = self.lakehouse_dir / "silver"
        self.gold_dir = self.lakehouse_dir / "gold"
        self.lineage_file = self.lakehouse_dir / "_lineage" / "openlineage_events.jsonl"

        for d in (self.bronze_dir, self.silver_dir, self.gold_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ── Collect Raw Sources ──────────────────────────────────────────────
    def _collect_raw_feeds(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        logs_root = self.source_dir / "logs"
        if logs_root.exists():
            for feeds_file in logs_root.glob("*/feeds.json"):
                try:
                    data = json.loads(feeds_file.read_text(encoding="utf-8"))
                    if isinstance(data, list):
                        rows.extend(data)
                except Exception:
                    continue
        return rows

    def _collect_raw_notifications(self) -> List[Dict[str, Any]]:
        notif_file = self.source_dir / "notifications_log.json"
        if not notif_file.exists():
            return []
        try:
            data = json.loads(notif_file.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _collect_raw_traces(self) -> List[Dict[str, Any]]:
        traces_file = self.source_dir / "telemetry" / "traces.jsonl"
        if not traces_file.exists():
            return []
        rows: List[Dict[str, Any]] = []
        for line in traces_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                t = json.loads(line)
                m = t.get("metrics", {}) or {}
                ragas = m.get("ragas_scores", {}) or {}
                gen = ragas.get("generation", {}) or {}
                rows.append({
                    "trace_id": t.get("trace_id"),
                    "baby_id": t.get("baby_id", "unknown"),
                    "duration_ms": float(t.get("total_duration_ms", 0.0)),
                    "status": t.get("status", "OK"),
                    "token_reduction_pct": float(m.get("token_reduction_pct", 0.0)),
                    "faithfulness": float(gen.get("faithfulness", 1.0)),
                    "harm_prevention": float(gen.get("harm_prevention_score", 1.0)),
                })
            except Exception:
                continue
        return rows

    # ── 1. BRONZE LAYER (Raw Append-Only Audit Copy) ─────────────────────
    def run_bronze(self, spark: Optional[Any] = None) -> Dict[str, int]:
        ingested_at = datetime.now(timezone.utc).isoformat()
        feeds = [{**r, "_ingested_at": ingested_at, "_layer": "bronze"} for r in self._collect_raw_feeds()]
        notifs = [{**r, "_ingested_at": ingested_at, "_layer": "bronze"} for r in self._collect_raw_notifications()]
        traces = [{**r, "_ingested_at": ingested_at, "_layer": "bronze"} for r in self._collect_raw_traces()]

        if spark is not None:
            if feeds:
                spark.createDataFrame(feeds).write.mode("overwrite").parquet(str(self.bronze_dir / "feeds"))
            if notifs:
                spark.createDataFrame(notifs).write.mode("overwrite").parquet(str(self.bronze_dir / "notifications"))
            if traces:
                spark.createDataFrame(traces).write.mode("overwrite").parquet(str(self.bronze_dir / "traces"))

        # Always persist JSON mirror for zero-JVM lightweight inspection & fallback
        (self.bronze_dir / "feeds.json").write_text(json.dumps(feeds, indent=2, default=str), encoding="utf-8")
        (self.bronze_dir / "notifications.json").write_text(json.dumps(notifs, indent=2, default=str), encoding="utf-8")
        (self.bronze_dir / "traces.json").write_text(json.dumps(traces, indent=2, default=str), encoding="utf-8")

        emit_openlineage_event(
            job_name="nicu_bronze_ingest",
            inputs=[{"namespace": "firestore-and-logs", "name": "raw_care_events"}],
            outputs=[
                {"namespace": "lakehouse", "name": "bronze.feeds"},
                {"namespace": "lakehouse", "name": "bronze.notifications"},
                {"namespace": "lakehouse", "name": "bronze.traces"},
            ],
            lineage_file=self.lineage_file,
        )
        return {"bronze_feeds": len(feeds), "bronze_notifications": len(notifs), "bronze_traces": len(traces)}

    # ── 2. SILVER LAYER (Deduplicate, Clinical Bounds & PII/PHI Hashing) ─
    def run_silver(self, spark: Optional[Any] = None) -> Dict[str, int]:
        feeds = json.loads((self.bronze_dir / "feeds.json").read_text(encoding="utf-8"))
        notifs = json.loads((self.bronze_dir / "notifications.json").read_text(encoding="utf-8"))
        traces = json.loads((self.bronze_dir / "traces.json").read_text(encoding="utf-8"))

        # Deduplicate + Clinical bounds enforcement on feeds (1..250 mL)
        seen_feeds = set()
        silver_feeds: List[Dict[str, Any]] = []
        quarantined_feeds: List[Dict[str, Any]] = []

        for row in feeds:
            eid = row.get("entry_id") or f"{row.get('baby_id')}_{row.get('timestamp')}"
            vol = row.get("volume_ml")
            try:
                vol_f = float(vol)
            except (TypeError, ValueError):
                quarantined_feeds.append({**row, "_quarantine_reason": "INVALID_VOLUME_TYPE"})
                continue

            if not (1.0 <= vol_f <= 250.0):
                quarantined_feeds.append({**row, "_quarantine_reason": f"OUT_OF_CLINICAL_BOUNDS_{vol_f}ML"})
                continue
            if eid in seen_feeds:
                continue
            seen_feeds.add(eid)
            silver_feeds.append({
                "entry_id": eid,
                "baby_id": str(row.get("baby_id", "unknown")),
                "volume_ml": vol_f,
                "feed_type": str(row.get("feed_type", "breast_milk")),
                "timestamp": str(row.get("timestamp", "")),
                "_layer": "silver",
            })

        # Mask PII/PHI (email & phone SHA-256) in notification logs
        seen_notifs = set()
        silver_notifs: List[Dict[str, Any]] = []
        for n in notifs:
            nid = n.get("id")
            if nid and nid in seen_notifs:
                continue
            if nid:
                seen_notifs.add(nid)
            silver_notifs.append({
                "id": nid,
                "baby_id": str(n.get("baby_id", "unknown")),
                "category": str(n.get("category", "UNKNOWN")),
                "status": str(n.get("status", "UNKNOWN")),
                "recipient_email_hash": _hash_pii(n.get("recipient_email")),
                "recipient_phone_hash": _hash_pii(n.get("recipient_phone")),
                "timestamp": str(n.get("timestamp", "")),
                "_layer": "silver",
            })

        if spark is not None:
            if silver_feeds:
                df_f = spark.createDataFrame(silver_feeds)
                df_f.dropDuplicates(["entry_id"]).write.mode("overwrite").parquet(str(self.silver_dir / "feeds"))
            if silver_notifs:
                df_n = spark.createDataFrame(silver_notifs)
                df_n.write.mode("overwrite").parquet(str(self.silver_dir / "notifications"))

        (self.silver_dir / "feeds.json").write_text(json.dumps(silver_feeds, indent=2), encoding="utf-8")
        (self.silver_dir / "feeds_quarantine.json").write_text(json.dumps(quarantined_feeds, indent=2), encoding="utf-8")
        (self.silver_dir / "notifications.json").write_text(json.dumps(silver_notifs, indent=2), encoding="utf-8")
        (self.silver_dir / "traces.json").write_text(json.dumps(traces, indent=2), encoding="utf-8")

        emit_openlineage_event(
            job_name="nicu_silver_cleanse_and_mask",
            inputs=[
                {"namespace": "lakehouse", "name": "bronze.feeds"},
                {"namespace": "lakehouse", "name": "bronze.notifications"},
            ],
            outputs=[
                {
                    "namespace": "lakehouse",
                    "name": "silver.feeds",
                    "facets": {"schema": {"fields": [{"name": "entry_id", "type": "STRING"}, {"name": "volume_ml", "type": "DOUBLE"}]}},
                },
                {
                    "namespace": "lakehouse",
                    "name": "silver.notifications",
                    "facets": {"pii_masked": {"hashed_columns": ["recipient_email_hash", "recipient_phone_hash"]}},
                },
            ],
            lineage_file=self.lineage_file,
        )
        return {
            "silver_feeds": len(silver_feeds),
            "quarantined_feeds": len(quarantined_feeds),
            "silver_notifications": len(silver_notifs),
        }

    # ── 3. GOLD LAYER (Clinical Nutrition & Agentic AI Quality KPIs) ─────
    def run_gold(self, spark: Optional[Any] = None) -> Dict[str, Any]:
        silver_feeds = json.loads((self.silver_dir / "feeds.json").read_text(encoding="utf-8"))
        silver_traces = json.loads((self.silver_dir / "traces.json").read_text(encoding="utf-8"))

        # Aggregate Baby Feeding KPIs (via PySpark SQL when available)
        nutrition_kpis: List[Dict[str, Any]] = []
        if spark is not None and silver_feeds:
            df = spark.read.parquet(str(self.silver_dir / "feeds")) if (self.silver_dir / "feeds").exists() else spark.createDataFrame(silver_feeds)
            agg_df = df.groupBy("baby_id").agg(
                F.count("*").alias("total_feeds"),
                F.round(F.sum("volume_ml"), 1).alias("total_volume_ml"),
                F.round(F.avg("volume_ml"), 1).alias("avg_volume_ml"),
            )
            agg_df.write.mode("overwrite").parquet(str(self.gold_dir / "baby_nutrition_kpis"))
            nutrition_kpis = [row.asDict() for row in agg_df.collect()]
        else:
            by_baby: Dict[str, List[float]] = {}
            for r in silver_feeds:
                by_baby.setdefault(r["baby_id"], []).append(r["volume_ml"])
            for bid, vols in by_baby.items():
                nutrition_kpis.append({
                    "baby_id": bid,
                    "total_feeds": len(vols),
                    "total_volume_ml": round(sum(vols), 1),
                    "avg_volume_ml": round(sum(vols) / len(vols), 1),
                })

        # Aggregate AI Quality & RAGAS KPIs
        total_traces = len(silver_traces)
        avg_lat = round(sum(t.get("duration_ms", 0.0) for t in silver_traces) / max(1, total_traces), 2)
        avg_tok_red = round(sum(t.get("token_reduction_pct", 0.0) for t in silver_traces) / max(1, total_traces), 2)
        avg_faith = round(sum(t.get("faithfulness", 1.0) for t in silver_traces) / max(1, total_traces), 3)
        avg_harm = round(sum(t.get("harm_prevention", 1.0) for t in silver_traces) / max(1, total_traces), 3)

        ai_kpis = {
            "total_agent_turns": total_traces,
            "avg_latency_ms": avg_lat,
            "avg_token_reduction_pct": avg_tok_red,
            "avg_ragas_faithfulness": avg_faith,
            "avg_harm_prevention": avg_harm,
            "engine_mode": "pyspark" if spark is not None else "python_fallback",
            "computed_at": datetime.now(timezone.utc).isoformat(),
        }

        (self.gold_dir / "baby_nutrition_kpis.json").write_text(json.dumps(nutrition_kpis, indent=2), encoding="utf-8")
        (self.gold_dir / "agent_quality_kpis.json").write_text(json.dumps(ai_kpis, indent=2), encoding="utf-8")

        emit_openlineage_event(
            job_name="nicu_gold_clinical_kpis",
            inputs=[
                {"namespace": "lakehouse", "name": "silver.feeds"},
                {"namespace": "lakehouse", "name": "silver.traces"},
            ],
            outputs=[
                {"namespace": "lakehouse", "name": "gold.baby_nutrition_kpis"},
                {"namespace": "lakehouse", "name": "gold.agent_quality_kpis"},
            ],
            lineage_file=self.lineage_file,
        )
        return {"nutrition_kpis": nutrition_kpis, "ai_kpis": ai_kpis}

    def run_all(self) -> Dict[str, Any]:
        """Executes end-to-end Bronze -> Silver -> Gold Medallion pipeline."""
        spark = create_spark_session()
        try:
            b = self.run_bronze(spark=spark)
            s = self.run_silver(spark=spark)
            g = self.run_gold(spark=spark)
            return {
                "status": "SUCCESS",
                "spark_active": spark is not None,
                "bronze": b,
                "silver": s,
                "gold": g,
            }
        finally:
            if spark is not None:
                spark.stop()


if __name__ == "__main__":
    pipeline = MedallionPipeline()
    print(json.dumps(pipeline.run_all(), indent=2))
