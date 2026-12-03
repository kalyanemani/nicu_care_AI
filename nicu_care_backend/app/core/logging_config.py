"""
Structured Stage-by-Stage Debug Logging System for NICU HomeCare AI.
Emits detailed debug traces for every pipeline stage (API entry, NLU, Token Analyzer,
Memory, Triage, MCP Gateway, GraphRAG/Neo4j, Clinical Guide, Loops, Safety Critic,
Validator Agent, Wiki Curator, Reminder Scheduler, Notification Dispatch).
"""
import os
import json
import logging
import threading
from collections import deque
from datetime import datetime
from typing import Dict, Any, Optional, List


_DEBUG_BUFFER_LOCK = threading.Lock()
_RECENT_DEBUG_LOGS: deque = deque(maxlen=500)


class StageDebugHandler(logging.Handler):
    """Captures structured debug records into an in-memory ring buffer for backend diagnostics."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "timestamp": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "level": record.levelname,
                "logger": record.name,
                "stage": getattr(record, "stage", record.name),
                "trace_id": getattr(record, "trace_id", "-"),
                "baby_id": getattr(record, "baby_id", "-"),
                "message": record.getMessage(),
            }
            if hasattr(record, "extra_data") and record.extra_data:
                entry["data"] = record.extra_data
            with _DEBUG_BUFFER_LOCK:
                _RECENT_DEBUG_LOGS.append(entry)
        except Exception:
            pass


class StageFormatter(logging.Formatter):
    """Formats logs cleanly for local console and GCP Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        stage = getattr(record, "stage", record.name)
        trace_id = getattr(record, "trace_id", "-")
        baby_id = getattr(record, "baby_id", "-")
        extra_data = getattr(record, "extra_data", None)
        is_cloud_run = bool(os.getenv("K_SERVICE"))

        if is_cloud_run:
            # Structured JSON line for Google Cloud Logging severity parsing
            payload = {
                "severity": record.levelname,
                "logger": record.name,
                "stage": stage,
                "trace_id": trace_id,
                "baby_id": baby_id,
                "message": record.getMessage(),
            }
            if extra_data:
                payload["data"] = extra_data
            return json.dumps(payload, default=str)

        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        suffix = f" | data={json.dumps(extra_data, default=str)}" if extra_data else ""
        return f"[{ts}] [{record.levelname}] [STAGE:{stage}] [TRACE:{trace_id}] [BABY:{baby_id}] {record.getMessage()}{suffix}"


def configure_debug_logging() -> None:
    """Initializes DEBUG-level logging across all NICU Care backend subsystems."""
    log_level_name = os.getenv("LOG_LEVEL", "DEBUG").upper()
    level = getattr(logging, log_level_name, logging.DEBUG)

    root_logger = logging.getLogger("nicu")
    root_logger.setLevel(level)

    if not root_logger.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(StageFormatter())
        root_logger.addHandler(stream_handler)

        ring_handler = StageDebugHandler()
        ring_handler.setLevel(level)
        root_logger.addHandler(ring_handler)

    # Also keep uvicorn/fastapi access clear without silencing nicu debug logs
    root_logger.propagate = False


def get_stage_logger(stage_name: str) -> logging.Logger:
    """Returns a configured stage logger under the `nicu.` namespace."""
    configure_debug_logging()
    return logging.getLogger(f"nicu.{stage_name}")


def log_stage_debug(
    logger: logging.Logger,
    stage: str,
    message: str,
    trace_id: Optional[str] = None,
    baby_id: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None,
    level: int = logging.DEBUG,
) -> None:
    """Emits a rich structured debug log for a specific backend stage."""
    logger.log(
        level,
        message,
        extra={
            "stage": stage,
            "trace_id": trace_id or "-",
            "baby_id": baby_id or "-",
            "extra_data": data,
        },
    )


def get_recent_debug_logs(limit: int = 100, stage: Optional[str] = None, trace_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves recent structured backend debug logs for troubleshooting."""
    with _DEBUG_BUFFER_LOCK:
        items = list(_RECENT_DEBUG_LOGS)
    if stage:
        items = [x for x in items if stage.lower() in str(x.get("stage", "")).lower()]
    if trace_id:
        items = [x for x in items if x.get("trace_id") == trace_id]
    return list(reversed(items[-limit:]))
