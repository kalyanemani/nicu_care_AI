"""
FastAPI Asynchronous Job Manager:
Provides non-blocking asyncio worker queues for heavy tasks (reminder sweeps,
benchmark harnesses, batch evaluations, and async clinical reasoning jobs).
"""
import asyncio
import inspect
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from .logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("async_jobs")


class AsyncJobManager:
    """In-process asyncio worker pool for non-blocking background API jobs."""

    def __init__(self, num_workers: int = 4):
        self.num_workers = num_workers
        self.queue: Optional[asyncio.Queue] = None
        self.workers: List[asyncio.Task] = []
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.is_running = False

    async def start(self) -> None:
        if self.is_running:
            return
        self.queue = asyncio.Queue(maxsize=200)
        self.is_running = True
        self.workers = [
            asyncio.create_task(self._worker_loop(i), name=f"async_job_worker_{i}")
            for i in range(self.num_workers)
        ]
        log_stage_debug(logger, "ASYNC_JOBS", f"Started {self.num_workers} asyncio background workers")

    async def stop(self) -> None:
        if not self.is_running:
            return
        self.is_running = False
        for w in self.workers:
            w.cancel()
        if self.workers:
            await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers = []
        self.queue = None
        log_stage_debug(logger, "ASYNC_JOBS", "Stopped asyncio background workers")

    async def _worker_loop(self, worker_id: int) -> None:
        while self.is_running and self.queue is not None:
            try:
                job_id, fn, args, kwargs = await self.queue.get()
                job = self.jobs.get(job_id)
                if job:
                    job["status"] = "RUNNING"
                    job["started_at"] = time.time()
                log_stage_debug(logger, "ASYNC_JOBS", f"Worker {worker_id} picked up job {job_id} ({job['job_type'] if job else ''})")

                try:
                    if inspect.iscoroutinefunction(fn):
                        result = await fn(*args, **kwargs)
                    else:
                        result = await asyncio.to_thread(fn, *args, **kwargs)

                    if job:
                        job["status"] = "COMPLETED"
                        job["completed_at"] = time.time()
                        job["duration_ms"] = round((job["completed_at"] - job["started_at"]) * 1000.0, 2)
                        job["result"] = result
                    log_stage_debug(logger, "ASYNC_JOBS", f"Job {job_id} completed successfully")
                except Exception as e:
                    if job:
                        job["status"] = "FAILED"
                        job["completed_at"] = time.time()
                        job["error"] = str(e)
                    log_stage_debug(logger, "ASYNC_JOBS", f"Job {job_id} failed: {e}")
                finally:
                    self.queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log_stage_debug(logger, "ASYNC_JOBS", f"Worker {worker_id} loop notice: {e}")

    async def submit(self, job_type: str, fn: Callable, *args, **kwargs) -> Dict[str, Any]:
        """Enqueues an async or sync callable and returns an immediate job handle."""
        if not self.is_running or self.queue is None:
            await self.start()

        job_id = f"job_{uuid.uuid4().hex[:10]}"
        job_record = {
            "job_id": job_id,
            "job_type": job_type,
            "status": "QUEUED",
            "queued_at": time.time(),
            "started_at": None,
            "completed_at": None,
            "duration_ms": None,
            "result": None,
            "error": None,
        }
        self.jobs[job_id] = job_record

        # Prune oldest jobs if > 200
        if len(self.jobs) > 200:
            oldest_keys = sorted(self.jobs.keys(), key=lambda k: self.jobs[k]["queued_at"])[:50]
            for k in oldest_keys:
                self.jobs.pop(k, None)

        await self.queue.put((job_id, fn, args, kwargs))
        log_stage_debug(logger, "ASYNC_JOBS", f"Enqueued job {job_id} ({job_type}), queue_depth={self.queue.qsize()}")
        return {
            "job_id": job_id,
            "job_type": job_type,
            "status": "QUEUED",
            "poll_url": f"/api/v1/jobs/{job_id}",
        }

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        return self.jobs.get(job_id)

    def get_queue_stats(self) -> Dict[str, Any]:
        return {
            "is_running": self.is_running,
            "workers": len(self.workers),
            "queue_depth": self.queue.qsize() if self.queue else 0,
            "total_tracked_jobs": len(self.jobs),
            "recent_jobs": [
                {
                    "job_id": j["job_id"],
                    "job_type": j["job_type"],
                    "status": j["status"],
                    "duration_ms": j["duration_ms"],
                }
                for j in list(self.jobs.values())[-10:]
            ],
        }


async_job_manager = AsyncJobManager(num_workers=4)
