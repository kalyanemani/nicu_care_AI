"""
NICU Care Backend — FastAPI Application Entry Point

Registers all routers and configures middleware.
Run locally: python -m uvicorn app.main:app --reload --port 8000
"""

import os
import time
import uuid
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .core.logging_config import configure_debug_logging, get_stage_logger, log_stage_debug
from .core.async_jobs import async_job_manager
from .core.concurrency import semaphore_pool
from .routers import baby, wiki, care_logs, hospitals, agent, telemetry, mcp, timeline, obsidian, auth, neonatal_bert, reminders

configure_debug_logging()
app_logger = get_stage_logger("api_gateway")

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "Backend service for the Post-NICU Baby Care Companion. "
        "Provides baby profile management, corrected age calculation, "
        "clinical care logging, hospital emergency lookup, "
        "LangGraph multi-agent voice/text reasoning, and regular interval reminders."
    ),
)

@app.on_event("startup")
async def startup_event():
    """Starts the autonomous background reminder scheduler and async job worker pool."""
    if os.getenv("TESTING", "false").lower() != "true":
        from .services.reminder_scheduler import reminder_scheduler
        reminder_scheduler.start()
        await async_job_manager.start()
        # Verify Neo4j Aura connection at startup
        from .services.graph_rag_service import graph_rag_service
        graph_rag_service.ensure_connected()
        log_stage_debug(app_logger, "STARTUP", "Scheduler, AsyncJobManager, and GraphRAG initialized")

@app.on_event("shutdown")
async def shutdown_event():
    """Stops background workers gracefully."""
    if os.getenv("TESTING", "false").lower() != "true":
        from .services.reminder_scheduler import reminder_scheduler
        reminder_scheduler.stop()
        await async_job_manager.stop()

@app.middleware("http")
async def debug_and_timing_middleware(request: Request, call_next):
    """Attaches trace request ID, stage debug logs, and API timing headers for Gateway observability."""
    req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    t0 = time.time()
    response = await call_next(request)
    dur_ms = round((time.time() - t0) * 1000.0, 2)
    response.headers["X-Request-ID"] = req_id
    response.headers["X-Process-Time-Ms"] = str(dur_ms)
    if not request.url.path.endswith("/health"):
        log_stage_debug(
            app_logger,
            "HTTP_ACCESS",
            f"{request.method} {request.url.path} -> {response.status_code} ({dur_ms}ms)",
            trace_id=req_id,
        )
    return response

# CORS — configured for local development and production cloud deployment
allowed_origins_env = os.getenv("ALLOWED_ORIGINS")
allowed_origins = [o.strip() for o in allowed_origins_env.split(",")] if allowed_origins_env else ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
)

# ── Register Routers ─────────────────────────────────────────────────
app.include_router(baby.router)
app.include_router(wiki.router)
app.include_router(care_logs.router)
app.include_router(hospitals.router)
app.include_router(agent.router)
app.include_router(telemetry.router)
app.include_router(mcp.router)
app.include_router(timeline.router)
app.include_router(obsidian.router)
app.include_router(auth.router)
app.include_router(auth.memory_router)
app.include_router(neonatal_bert.router)
app.include_router(reminders.router)


# ── Health Check ─────────────────────────────────────────────────────
@app.get("/", tags=["Health"])
@app.get("/health", tags=["Health"])
def root():
    env = os.getenv("ENVIRONMENT", settings.environment).lower()
    k_service = os.getenv("K_SERVICE", "").lower()
    db_id = os.getenv("FIRESTORE_DATABASE_ID", "staging-db" if (env == "staging" or "staging" in k_service) else "(default)")
    from .services.graph_rag_service import graph_rag_service
    neo4j_status = graph_rag_service.get_connection_status()
    return {
        "status": "online",
        "service": settings.app_name,
        "version": settings.app_version,
        "environment": env,
        "database_id": db_id if (settings.use_cloud_firestore or os.getenv("K_SERVICE")) else "local_disk_json",
        "features": {
            "cloud_firestore": settings.use_cloud_firestore or bool(os.getenv("K_SERVICE")),
            "cloud_speech": settings.use_cloud_speech,
            "redis_cache": settings.use_redis_cache,
            "langgraph_agent": True,
            "neo4j_auradb": neo4j_status.get("status") == "CONNECTED",
            "async_jobs_queue": async_job_manager.is_running,
        },
        "neo4j": {
            "status": neo4j_status.get("status"),
            "total_nodes": neo4j_status.get("total_nodes"),
        },
        "concurrency": semaphore_pool.get_snapshot(),
        "endpoints": [
            "/api/v1/baby/register",
            "/api/v1/baby/{baby_id}/profile",
            "/api/v1/baby/{baby_id}/corrected-age",
            "/api/v1/baby/{baby_id}/feeding-targets",
            "/api/v1/baby/{baby_id}/feeds",
            "/api/v1/baby/{baby_id}/diapers",
            "/api/v1/baby/{baby_id}/summary/48h",
            "/api/v1/baby/{baby_id}/wiki/{section}",
            "/api/v1/hospitals/search",
            "/api/v1/agent/text-query",
            "/api/v1/agent/voice-query",
            "/docs",
        ],
    }
