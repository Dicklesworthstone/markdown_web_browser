"""Job queue infrastructure using Arq for async task processing."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Optional

from arq import Retry, create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.jobs import Job, JobStatus
from arq.worker import Worker, create_worker, func

from app.settings import Settings, load_config

LOGGER = logging.getLogger(__name__)


class JobPriority(int, Enum):
    """Job priority levels (lower number = higher priority)."""

    CRITICAL = 0
    HIGH = 1
    NORMAL = 2
    LOW = 3


@dataclass
class QueueConfig:
    """Configuration for the job queue."""

    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_database: int = 0
    redis_password: Optional[str] = None
    redis_username: str | None = None
    redis_ssl: bool = False

    # Worker configuration
    max_jobs: int = 10  # Max concurrent jobs per worker
    job_timeout: int = 3600  # Default job timeout in seconds (1 hour)
    keep_result: int = 3600  # How long to keep results in Redis (1 hour)

    # Retry configuration
    max_retries: int = 3
    retry_delay: int = 60  # Seconds between retries

    @classmethod
    def from_env(cls, settings: Settings | None = None) -> QueueConfig:
        """Load configuration from environment variables."""

        from urllib.parse import urlsplit, unquote

        config = load_config(settings.env_path if settings else ".env")
        url = urlsplit(config("REDIS_URL", default="redis://localhost:6379/0"))
        if url.scheme not in {"redis", "rediss"} or not url.hostname or url.query or url.fragment:
            raise ValueError(
                "REDIS_URL must be a redis:// or rediss:// URL with a host and no query/fragment"
            )
        result = cls(
            redis_host=url.hostname,
            redis_port=url.port or 6379,
            redis_database=int(url.path.lstrip("/") or "0"),
            redis_password=unquote(url.password) if url.password else None,
            redis_username=unquote(url.username) if url.username else None,
            redis_ssl=url.scheme == "rediss",
            max_jobs=config("QUEUE_MAX_JOBS", cast=int, default=10),
            job_timeout=config("QUEUE_JOB_TIMEOUT", cast=int, default=3600),
            keep_result=config("QUEUE_KEEP_RESULT", cast=int, default=3600),
            max_retries=config("QUEUE_MAX_RETRIES", cast=int, default=3),
            retry_delay=config("QUEUE_RETRY_DELAY", cast=int, default=60),
        )
        if (
            result.redis_database < 0
            or result.max_jobs < 1
            or result.job_timeout < 1
            or result.keep_result < 0
            or result.max_retries < 0
            or result.retry_delay < 0
        ):
            raise ValueError(
                "Queue limits must be nonnegative and job concurrency/timeout positive"
            )
        return result


def get_redis_settings(config: QueueConfig | None = None) -> RedisSettings:
    """Get Redis settings for Arq."""
    config = config or QueueConfig.from_env()

    return RedisSettings(
        host=config.redis_host,
        port=config.redis_port,
        database=config.redis_database,
        password=config.redis_password,
        username=config.redis_username,
        ssl=config.redis_ssl,
        ssl_check_hostname=config.redis_ssl,
    )


@contextmanager
def capture_writer_lock(db_path: Path, job_id: str, *, retry_delay: int) -> Iterator[None]:
    """Fence capture writers across worker processes sharing a run database.

    Keep the lock file's inode stable across attempts. Closing its descriptor,
    including on process death, releases the OS lock without a lease timeout.
    """
    directory = db_path.parent / (db_path.name + ".capture-locks")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()
    with (directory / digest).open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                raise
            raise Retry(defer=max(1, retry_delay)) from exc
        yield


async def process_capture_job(
    ctx: Dict[str, Any],
    job_id: str,
    url: str,
    profile_id: Optional[str] = None,
    cache_key: Optional[str] = None,
    *,
    request_options: dict[str, Any] | None = None,
    owner: str | None = None,
) -> Dict[str, Any]:
    """Process a web page capture job.

    This is an Arq worker function that will be executed asynchronously.

    Args:
        ctx: Arq worker context
        job_id: Unique job identifier
        url: URL to capture
        profile_id: Optional browser profile ID
        cache_key: Optional cache key for deduplication

    Returns:
        dict: Job result with status and output paths
    """
    from app.auth import queued_owner
    from app.jobs import JobManager
    from app.schemas import JobCreateRequest

    if ctx["job_id"] != job_id:
        raise ValueError("Arq identity does not match the capture job ID")
    options = dict(request_options or {})
    if options.setdefault("url", url) != url:
        raise ValueError("Capture URL disagrees with request_options")
    if profile_id is not None and options.setdefault("profile_id", profile_id) != profile_id:
        raise ValueError("Capture profile disagrees with request_options")
    request = JobCreateRequest.model_validate(options)
    store = ctx["capture_store"]
    with (
        queued_owner(owner),
        capture_writer_lock(store.db_path, job_id, retry_delay=ctx.get("capture_retry_delay", 60)),
    ):
        manager = JobManager(store=store, job_timeout_seconds=ctx["capture_timeout"])
        admitted = await asyncio.to_thread(store.has_dispatch, job_id)
        try:
            async with asyncio.timeout(ctx["capture_timeout"] if admitted else None):
                snapshot = await manager.run_queued_capture(
                    job_id,
                    request,
                    retry=ctx["job_try"] > 1,
                    cache_key=cache_key,
                    recover_interrupted=True,
                )
        except TimeoutError as exc:
            message = f"Job timeout after {ctx['capture_timeout']}s"
            if admitted:
                await asyncio.to_thread(
                    store.fail_dispatch_setup,
                    job_id=job_id,
                    owner=owner,
                    request=request.model_dump(mode="json"),
                    error=message,
                )
            raise TimeoutError(message) from exc
        if snapshot["state"] != "DONE":
            raise RuntimeError(snapshot.get("error") or f"Capture ended in {snapshot['state']}")
        # Keep the result small; screenshot bytes and manifests live with the run.
        return {
            "status": "success",
            "job_id": job_id,
            "url": url,
            "manifest_path": snapshot["manifest_path"],
        }


async def process_crawl_job(
    ctx: Dict[str, Any],
    job_id: str,
    seed_url: str,
    max_depth: int = 1,
    domain_allowlist: Optional[list[str]] = None,
    *,
    max_pages: int = 100,
    owner: str | None = None,
) -> Dict[str, Any]:
    """Capture the seed and its allowed descendants inside the worker's slot."""
    from app.auth import queued_owner
    from app.crawler import run_crawl
    from app.jobs import JobManager

    if ctx["job_id"] != job_id:
        raise ValueError("Arq identity does not match the crawl job ID")
    with queued_owner(owner):
        manager = JobManager(store=ctx["capture_store"], job_timeout_seconds=ctx["capture_timeout"])
        try:
            result = await run_crawl(
                seed_url=seed_url,
                max_depth=max_depth,
                domain_allowlist=domain_allowlist,
                max_pages=max_pages,
                job_manager=manager,
            )
        finally:
            await manager.shutdown()
    if result["status"] == "failed" or (result["failed"] and not result["completed"]):
        raise RuntimeError(f"Crawl {job_id} failed after {result['failed']} failed captures")
    return {"status": "success", "job_id": job_id, "seed_url": seed_url, "result": result}


# Arq worker function registry
# These functions will be available to the worker
_CAPTURE_DRAIN_SECONDS = 30
WORKER_FUNCTIONS = [
    func(process_capture_job, name="capture", timeout=3600 + _CAPTURE_DRAIN_SECONDS),  # type: ignore[arg-type]
    func(process_crawl_job, name="crawl"),  # type: ignore[arg-type]
]


class JobQueue:
    """High-level interface for job queue operations."""

    @classmethod
    def for_api(cls, settings: Settings) -> JobQueue | None:
        mode = load_config(settings.env_path)("MDWB_JOB_BACKEND", default="local").strip().lower()
        if mode == "redis":
            return cls(QueueConfig.from_env(settings))
        if mode != "local":
            raise ValueError("MDWB_JOB_BACKEND must be local or redis")
        return None

    def __init__(self, config: QueueConfig | None = None):
        """Initialize job queue.

        Args:
            config: Queue configuration (uses defaults if not provided)
        """
        self.config = config or QueueConfig.from_env()
        self.redis_settings = get_redis_settings(self.config)
        self._pool: Optional[ArqRedis] = None
        self._pool_lock = asyncio.Lock()

    async def get_pool(self) -> ArqRedis:
        """Get or create Redis connection pool."""
        if self._pool is None:
            async with self._pool_lock:
                if self._pool is None:
                    self._pool = await create_pool(self.redis_settings)
        return self._pool

    async def enqueue(
        self,
        function: str,
        *args,
        priority: JobPriority = JobPriority.NORMAL,
        existing_ok: bool = False,
        **kwargs,
    ) -> Job:
        """Enqueue a job for processing.

        Args:
            function: Name of the worker function to execute
            *args: Positional arguments for the function
            priority: Job priority (affects queue order)
            **kwargs: Keyword arguments for the function

        Returns:
            Job: Arq job object for tracking

        Example:
            job = await queue.enqueue(
                "capture",
                job_id="abc123",
                url="https://example.com",
                priority=JobPriority.HIGH,
            )
        """
        pool = await self.get_pool()

        # Convert priority to queue name (Arq supports multiple queues)
        queue_name = f"queue:{priority.name.lower()}"

        # Arq reserves _job_id and _queue_name. Timeouts and retry limits
        # belong to Worker; other underscored kwargs go straight to the job.
        job_id = kwargs.get("job_id") or (args[0] if args else None)
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("A capture or crawl job requires a nonempty job_id")
        if function in {"capture", "crawl"}:
            from app.auth import current_owner

            kwargs["owner"] = current_owner()
        job = await pool.enqueue_job(
            function,
            *args,
            _job_id=job_id,
            _queue_name=queue_name,
            **kwargs,
        )

        if job is None:
            if existing_ok:
                return Job(job_id, pool, _queue_name=queue_name)
            raise ValueError(f"Job ID already enqueued: {job_id}")

        LOGGER.info(f"Enqueued job {job.job_id} to {queue_name} (function={function})")

        return job

    async def get_job(self, job_id: str) -> Optional[Job]:
        """Get job by ID.

        Args:
            job_id: Job identifier

        Returns:
            Job object if found, None otherwise
        """
        pool = await self.get_pool()
        # Arq's Job.status/result/abort inspect the named sorted set. A Job
        # built with its default 'arq:queue' cannot see our pending jobs.
        priorities = list(JobPriority)
        async with pool.pipeline(transaction=False) as pipe:
            for priority in priorities:
                pipe.zscore(f"queue:{priority.name.lower()}", job_id)
            scores = await pipe.execute()
        for priority, score in zip(priorities, scores):
            if score is not None:
                return Job(job_id, pool, _queue_name=f"queue:{priority.name.lower()}")
        job = Job(job_id, pool)
        return job if await job.status() != JobStatus.not_found else None

    async def get_job_status(self, job_id: str) -> Optional[JobStatus]:
        """Get status of a job.

        Args:
            job_id: Job identifier

        Returns:
            JobStatus if job exists, None otherwise
        """
        job = await self.get_job(job_id)
        if job:
            return await job.status()
        return None

    async def get_job_result(self, job_id: str, timeout: int = 60) -> Any:
        """Wait for job completion and get result.

        Args:
            job_id: Job identifier
            timeout: Maximum time to wait in seconds

        Returns:
            Job result if successful

        Raises:
            TimeoutError: If job doesn't complete in time
            Exception: If job failed
        """
        job = await self.get_job(job_id)
        if not job:
            raise ValueError(f"Job {job_id} not found")

        result = await job.result(timeout=timeout, poll_delay=0.5)
        return result

    async def cancel_job(self, job_id: str) -> bool:
        """Cancel a pending or running job.

        Args:
            job_id: Job identifier

        Returns:
            True if job was cancelled, False otherwise
        """
        job = await self.get_job(job_id)
        if job:
            return await job.abort(timeout=5)
        return False

    async def get_queue_stats(self) -> Dict[str, Any]:
        """Get queue statistics.

        Returns:
            dict: Statistics about queues and jobs
        """
        pool = await self.get_pool()

        queues: Dict[str, Any] = {}

        # Get stats for each priority queue
        for priority in JobPriority:
            queue_name = f"queue:{priority.name.lower()}"
            queue_length = await pool.zcard(queue_name)
            queues[priority.name] = {
                "pending": queue_length,
                "priority": priority.value,
            }

        return {"queues": queues}

    async def close(self) -> None:
        """Close Redis connection pool."""
        if self._pool:
            await self._pool.aclose()
            self._pool = None


def create_arq_worker(
    config: QueueConfig | None = None,
    functions: list[Any] | None = None,
    *,
    priority: JobPriority = JobPriority.NORMAL,
    **worker_options: Any,
) -> Worker:
    """Create an Arq worker instance.

    Args:
        config: Queue configuration
        functions: List of worker functions (uses WORKER_FUNCTIONS if not provided)

    Returns:
        Worker: Configured Arq worker

    Example:
        # In a worker script:
        worker = create_arq_worker()
        worker.run()
    """
    config = config or QueueConfig.from_env()
    functions = functions or WORKER_FUNCTIONS
    # The capture wrapper owns the execution deadline and records FAILED.
    # Give it time to drain an admitted write before Arq cancels the task.
    functions = [
        replace(fn, timeout_s=config.job_timeout + _CAPTURE_DRAIN_SECONDS)
        if fn is WORKER_FUNCTIONS[0]
        else fn
        for fn in functions
    ]

    return create_worker(
        dict(vars(WorkerSettings)),
        functions=functions,
        redis_settings=get_redis_settings(config),
        max_jobs=config.max_jobs,
        job_timeout=config.job_timeout,
        keep_result=config.keep_result,
        max_tries=config.max_retries + 1,
        queue_name=f"queue:{priority.name.lower()}",
        allow_abort_jobs=True,
        ctx={
            **worker_options.pop("ctx", {}),
            "capture_retry_delay": config.retry_delay,
            "capture_timeout": config.job_timeout,
            "handles_capture": any(
                getattr(fn, "coroutine", fn) in (process_capture_job, process_crawl_job) for fn in functions
            ),
        },
        **worker_options,
    )


# Worker lifecycle callbacks
async def worker_startup(ctx: Dict[str, Any]) -> None:
    """Called when worker starts."""
    from app.store import build_store

    if "capture_timeout" not in ctx:
        ctx["capture_timeout"] = QueueConfig.from_env().job_timeout
    if ctx.get("handles_capture", True):
        ctx["capture_store"] = await asyncio.to_thread(build_store)
    LOGGER.info("Arq worker started")


async def worker_shutdown(ctx: Dict[str, Any]) -> None:
    """Called when worker shuts down."""
    if "capture_store" in ctx:
        await ctx["capture_store"].aclose()
    LOGGER.info("Arq worker shutdown")


async def worker_job_start(ctx: Dict[str, Any]) -> None:
    """Called when a job starts."""
    job_id = ctx.get("job_id", "unknown")
    LOGGER.info(f"Job started: {job_id}")


async def worker_job_end(ctx: Dict[str, Any]) -> None:
    """Called when a job completes."""
    job_id = ctx.get("job_id", "unknown")
    LOGGER.info(f"Job completed: {job_id}")


class WorkerSettings:
    """Arq worker settings."""

    functions = WORKER_FUNCTIONS

    # Job defaults
    job_timeout = 3600  # 1 hour
    keep_result = 3600  # Keep results for 1 hour

    # Retry configuration
    max_tries = 4  # 1 initial + 3 retries
    retry_jobs = True

    # Worker configuration
    max_jobs = 10  # Max concurrent jobs
    poll_delay = 0.5  # Seconds between queue polls
    queue_name = "queue:normal"  # Default queue

    # Health check
    health_check_interval = 30  # Seconds between health checks

    # Logging callbacks
    on_startup = worker_startup
    on_shutdown = worker_shutdown
    on_job_start = worker_job_start
    on_job_end = worker_job_end


# Global queue instance
_global_queue: Optional[JobQueue] = None


async def get_queue(config: QueueConfig | None = None) -> JobQueue:
    """Get or create the global job queue instance."""
    global _global_queue

    if _global_queue is None:
        _global_queue = JobQueue(config)

    return _global_queue
