"""
API Router for Telemetry, RAGAS Quality Metrics, Multi-Agent Memory, and Benchmark Harness.
"""
from typing import Optional, List, Dict, Any
from fastapi import APIRouter
from ..telemetry.tracer import tracer
from ..telemetry.metrics_store import metrics_store
from ..harness.agent_harness import agent_harness, BENCHMARK_OUTPUT_FILE
from app.memory.short_term_memory import short_term_memory
from app.memory.long_term_memory import long_term_memory
from ..services.llm_service import llm_service
from ..services.graph_rag_service import graph_rag_service
from ..core.async_jobs import async_job_manager
from ..core.concurrency import semaphore_pool
from ..core.logging_config import get_recent_debug_logs
from fastapi import HTTPException
import json

router = APIRouter(prefix="/api/v1", tags=["Telemetry & Observability"])


@router.get("/telemetry/llm-status")
def get_llm_status():
    """Returns the operational status of local Ollama models, embedding model, and fallbacks."""
    return llm_service.check_ollama_status()


@router.post("/telemetry/select-model")
def select_model(payload: Dict[str, str]):
    """
    Dynamically select the model for a task (e.g. {"model": "medgemma1.5:latest", "task_type": "clinical_synthesis"}).
    """
    model = payload.get("model", "medgemma1.5:latest")
    task_type = payload.get("task_type", "clinical_synthesis")
    llm_service.set_task_model(task_type, model)
    return {
        "status": "UPDATED",
        "task_type": task_type,
        "active_model": model,
        "routing_table": llm_service.TASK_ROUTING_TABLE,
        "timeouts_disabled": True,
    }


@router.post("/telemetry/enable-medgemma")
def enable_medgemma():
    """
    Activates MedGemma 1.5 as the primary pediatric reasoning model for clinical synthesis.
    """
    llm_service.enable_medgemma("medgemma1.5:latest")
    return {
        "status": "MEDGEMMA_ACTIVATED",
        "active_model": "medgemma1.5:latest",
        "role": "Primary Pediatric Clinical Reasoning & Synthesis",
        "timeouts_disabled": True,
        "routing_table": llm_service.TASK_ROUTING_TABLE,
    }


@router.get("/telemetry/summary")
def get_telemetry_summary():
    """Returns rolling p50/p95 latency, token savings, and average RAGAS scores."""
    return metrics_store.compute_summary()


@router.get("/telemetry/traces")
def get_recent_traces(limit: int = 50):
    """Returns recent OpenTelemetry-compatible agent traces."""
    return tracer.get_recent_traces(limit=limit)


@router.get("/telemetry/benchmark/latest")
def get_latest_benchmark():
    """Returns the latest benchmark scorecard from disk or runs a fresh one if missing."""
    if BENCHMARK_OUTPUT_FILE.exists():
        try:
            return json.loads(BENCHMARK_OUTPUT_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return agent_harness.run_benchmark()


@router.post("/telemetry/benchmark/run")
def trigger_benchmark(baby_id: str = "baby_liam_01"):
    """Triggers on-demand execution of the 10-case clinical evaluation benchmark harness."""
    return agent_harness.run_benchmark(baby_id=baby_id)


@router.get("/memory/short-term/keys")
def get_short_term_keys():
    """Returns all active keys in the Redis / In-Memory Short-Term store."""
    return short_term_memory.get_all_keys()


@router.get("/memory/short-term/turns/{baby_id}")
def get_short_term_turns(baby_id: str):
    """Returns the active session turn buffer for an infant."""
    return short_term_memory.get_turn_buffer(baby_id)


@router.get("/memory/long-term/timeline/{baby_id}")
def get_long_term_timeline(baby_id: str):
    """Returns the durable episodic memory timeline for an infant."""
    return long_term_memory.get_episodic_timeline(baby_id)


@router.post("/telemetry/benchmark/run-async", status_code=202)
async def trigger_benchmark_async(baby_id: str = "baby_liam_01"):
    """Runs the benchmark harness asynchronously via the asyncio worker pool."""
    return await async_job_manager.submit("benchmark_harness", agent_harness.run_benchmark, baby_id)


@router.get("/jobs")
def list_async_jobs():
    """Returns asyncio worker queue stats and recent background jobs."""
    return async_job_manager.get_queue_stats()


@router.get("/jobs/{job_id}")
def get_async_job_status(job_id: str):
    """Polls status and result of a submitted async job."""
    job = async_job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    return job


@router.get("/debug/logs")
def fetch_stage_debug_logs(limit: int = 100, stage: Optional[str] = None, trace_id: Optional[str] = None):
    """Backend diagnostics: inspect detailed stage-by-stage debug logs."""
    return {"count": limit, "logs": get_recent_debug_logs(limit=limit, stage=stage, trace_id=trace_id)}


@router.post("/debug/triage-logs")
def triage_incident_logs(payload: Optional[Dict[str, Any]] = None):
    """Runs the AI Log & Stack-Trace Triage Agent across backend debug logs or submitted stack traces."""
    from ..agent.log_triage_agent import LogTriageAgent
    data = payload or {}
    return LogTriageAgent.analyze_logs(
        raw_log_lines=data.get("raw_log_lines"),
        limit=int(data.get("limit", 100)),
        environment=str(data.get("environment", "staging")),
    )


@router.get("/debug/events")
def fetch_event_stream(limit: int = 30):
    """Inspects recent domain events published to the streaming EventBus."""
    from ..services.event_bus import event_bus
    return {"count": limit, "events": event_bus.get_recent_events(limit=limit)}


@router.get("/debug/system-health")
def get_backend_system_health():
    """Checks Neo4j AuraDB live connectivity, concurrency semaphore pools, Langfuse exporter, and async worker queue."""
    return {
        "neo4j": graph_rag_service.get_connection_status(),
        "concurrency_semaphores": semaphore_pool.get_snapshot(),
        "async_jobs": async_job_manager.get_queue_stats(),
        "langfuse": {
            "enabled": tracer.langfuse.enabled,
            "host": tracer.langfuse.host,
        },
    }
