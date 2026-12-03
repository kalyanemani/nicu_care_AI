"""
Concurrency Semaphores, Tiered Rate Guards, and Backpressure Controller.
Protects upstream LLM APIs, Neo4j AuraDB connection pools, SMS gateways,
and LangGraph worker threads from overload under high concurrency.
"""
import asyncio
import os
import time
import threading
from contextlib import asynccontextmanager, contextmanager
from typing import Dict, Any

from .logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("concurrency")


class SemaphorePool:
    """Manages both asyncio semaphores (for async endpoints) and thread semaphores (for sync nodes)."""

    def __init__(self):
        # Configurable limits tuned for GCP Cloud Run Free Tier (512Mi-1Gi, 1 vCPU)
        self.limits = {
            "agent_workflow": int(os.getenv("MAX_CONCURRENT_AGENTS", "12")),
            "llm_api": int(os.getenv("MAX_CONCURRENT_LLM", "6")),
            "neo4j_db": int(os.getenv("MAX_CONCURRENT_NEO4J", "8")),
            "notification_dispatch": int(os.getenv("MAX_CONCURRENT_NOTIFS", "10")),
            "mcp_tool": int(os.getenv("MAX_CONCURRENT_MCP", "16")),
        }

        self._async_sems: Dict[str, asyncio.Semaphore] = {}
        self._thread_sems: Dict[str, threading.BoundedSemaphore] = {
            k: threading.BoundedSemaphore(v) for k, v in self.limits.items()
        }
        self._lock = threading.Lock()
        self.stats: Dict[str, Dict[str, Any]] = {
            k: {"active": 0, "total_acquired": 0, "total_timeouts": 0, "avg_wait_ms": 0.0}
            for k in self.limits
        }

    def _get_async_sem(self, key: str) -> asyncio.Semaphore:
        # Lazily bind semaphore to the running event loop
        if key not in self._async_sems:
            self._async_sems[key] = asyncio.Semaphore(self.limits[key])
        return self._async_sems[key]

    @asynccontextmanager
    async def acquire_async(self, key: str, timeout: float = 15.0, trace_id: str = "-"):
        """Asyncio semaphore context manager with bounded wait timeout and debug instrumentation."""
        sem = self._get_async_sem(key)
        t0 = time.time()
        try:
            await asyncio.wait_for(sem.acquire(), timeout=timeout)
        except asyncio.TimeoutError:
            with self._lock:
                self.stats[key]["total_timeouts"] += 1
            log_stage_debug(logger, "CONCURRENCY", f"Async semaphore timeout on '{key}' after {timeout}s", trace_id=trace_id)
            raise RuntimeError(f"Service busy: concurrency limit reached for {key}")

        wait_ms = round((time.time() - t0) * 1000.0, 2)
        with self._lock:
            s = self.stats[key]
            s["active"] += 1
            s["total_acquired"] += 1
            n = s["total_acquired"]
            s["avg_wait_ms"] = round(((s["avg_wait_ms"] * (n - 1)) + wait_ms) / n, 2)

        log_stage_debug(
            logger,
            "CONCURRENCY",
            f"Acquired async semaphore '{key}' (active={self.stats[key]['active']}/{self.limits[key]}, wait={wait_ms}ms)",
            trace_id=trace_id,
        )
        try:
            yield
        finally:
            sem.release()
            with self._lock:
                self.stats[key]["active"] = max(0, self.stats[key]["active"] - 1)
            log_stage_debug(logger, "CONCURRENCY", f"Released async semaphore '{key}'", trace_id=trace_id)

    @contextmanager
    def acquire_sync(self, key: str, timeout: float = 15.0, trace_id: str = "-"):
        """Thread-safe semaphore context manager for synchronous LangGraph nodes & Neo4j calls."""
        sem = self._thread_sems[key]
        t0 = time.time()
        acquired = sem.acquire(timeout=timeout)
        if not acquired:
            with self._lock:
                self.stats[key]["total_timeouts"] += 1
            log_stage_debug(logger, "CONCURRENCY", f"Thread semaphore timeout on '{key}' after {timeout}s", trace_id=trace_id)
            raise RuntimeError(f"Concurrency limit reached for {key}")

        wait_ms = round((time.time() - t0) * 1000.0, 2)
        with self._lock:
            s = self.stats[key]
            s["active"] += 1
            s["total_acquired"] += 1
            n = s["total_acquired"]
            s["avg_wait_ms"] = round(((s["avg_wait_ms"] * (n - 1)) + wait_ms) / n, 2)

        try:
            yield
        finally:
            sem.release()
            with self._lock:
                self.stats[key]["active"] = max(0, self.stats[key]["active"] - 1)

    def get_snapshot(self) -> Dict[str, Any]:
        """Returns current concurrency pool limits and utilization."""
        with self._lock:
            return {
                "limits": dict(self.limits),
                "utilization": {k: dict(v) for k, v in self.stats.items()},
            }


semaphore_pool = SemaphorePool()
