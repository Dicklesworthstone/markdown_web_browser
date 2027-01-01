"""Job queue infrastructure using Arq for async task processing."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from types import CoroutineType
from typing import TYPE_CHECKING, Any, BinaryIO, Dict, Optional
from uuid import uuid4

from arq import Retry, create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.constants import abort_jobs_ss, in_progress_key_prefix, retry_key_prefix
from arq.jobs import DeserializationError, Job, JobStatus, deserialize_result
from arq.utils import timestamp_ms
from arq.worker import JobExecutionFailed, Worker, func, get_kwargs
from redis.exceptions import ResponseError, WatchError

from app.settings import Settings, get_settings, load_config
from app.worker_capacity import CapacityLease, SharedResourceCapacity

if TYPE_CHECKING:
    from arq.jobs import JobResult

    from app.jobs import JobManager
    from app.schemas import CrawlRequest
    from app.store import Store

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

    # Workers sharing a run database share the smaller of these two limits.
    max_jobs: int = 10
    max_browsers: int = 4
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
            max_browsers=config("MAX_CONCURRENT_BROWSERS", cast=int, default=4),
            job_timeout=config("QUEUE_JOB_TIMEOUT", cast=int, default=3600),
            keep_result=config("QUEUE_KEEP_RESULT", cast=int, default=3600),
            max_retries=config("QUEUE_MAX_RETRIES", cast=int, default=3),
            retry_delay=config("QUEUE_RETRY_DELAY", cast=int, default=60),
        )
        if (
            result.redis_database < 0
            or result.max_jobs < 1
            or result.max_browsers < 1
            or result.job_timeout < 1
            or result.keep_result < 0
            or result.max_retries < 0
            or result.retry_delay < 0
        ):
            raise ValueError(
                "Queue limits must be nonnegative and execution limits/timeout positive"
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
def capture_writer_lock(
    db_path: Path,
    job_id: str,
    *,
    retry_delay: int,
    transport: bool = False,
) -> Generator[BinaryIO]:
    """Fence capture writers across worker processes sharing a run database.

    Keep the lock file's inode stable across attempts. Closing its descriptor,
    including on process death, releases the OS lock without a lease timeout.
    """
    # Match shared capacity's database identity: a symlinked RUNS_DB_PATH must
    # not give a second worker a different fence for the same durable capture.
    db_path = db_path.resolve()
    suffix = ".arq-locks" if transport else ".capture-locks"
    directory = db_path.parent / (db_path.name + suffix)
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
        yield handle


_ATTEMPT_PREFIX = b"mdwb-attempt:"  # writer-stamped claims from older workers
_DELIVERY_PREFIX = b"mdwb-delivery:"


def _abandoned_capture_attempt(store: Store, job_id: str, token: bytes) -> bool:
    try:
        with capture_writer_lock(store.db_path, job_id, retry_delay=1) as handle:
            handle.seek(0)
            if handle.read(len(token) + 1) != token:
                return False
            if store.dispatch_backend(job_id) != "redis":
                return False
            return store.reconcile_dispatch(job_id, delivery_error=None) is not None
    except Retry:
        return False


def _reconcile_idle_dispatch(
    store: Store, job_id: str, *, delivery_error: str | None
) -> tuple[str | None, dict[str, Any], str] | None:
    # Redis can restart while a worker still owns the browser and artifact tree.
    # Its missing queue identity alone cannot establish that its writer has exited.
    try:
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            return store.reconcile_dispatch(job_id, delivery_error=delivery_error)
    except Retry:
        return None


async def _finalize_job_manager(manager: JobManager) -> None:
    """Keep the worker's slot until callbacks and capture cleanup have drained."""
    from app.jobs import JobShutdownTimeout, _await_admitted_task

    async def finalize() -> None:
        try:
            await manager.wait_for_webhooks()
        finally:
            try:
                await manager.shutdown()
            except JobShutdownTimeout:
                LOGGER.warning("Worker shutdown deadline exceeded; retaining capture ownership")
                await manager.wait_closed()
            finally:
                await manager.flush_events()

    await _await_admitted_task(asyncio.create_task(finalize()))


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
    """Execute one durable capture and drain its admitted terminal callbacks."""
    from app.auth import queued_owner
    from app.jobs import JobManager, _await_thread_write, build_signed_webhook_sender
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
        manager = JobManager(
            store=store,
            job_timeout_seconds=ctx["capture_timeout"],
            worker_writer_job_id=job_id,
            webhook_sender=build_signed_webhook_sender(get_settings().webhook_secret),
        )
        try:
            admitted = await asyncio.to_thread(store.has_dispatch, job_id)
            try:
                async with asyncio.timeout(ctx["capture_timeout"] if admitted else None):
                    snapshot = await manager.run_queued_capture(
                        job_id,
                        request,
                        retry=ctx["job_try"] > 1,
                        cache_key=cache_key,
                        recover_interrupted=True,
                        expected_backend="redis",
                    )
            except TimeoutError as exc:
                message = f"Job timeout after {ctx['capture_timeout']}s"
                if admitted:
                    await _await_thread_write(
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
        finally:
            await _finalize_job_manager(manager)


def _queued_crawl_request(
    seed_url: str,
    max_depth: int | None = None,
    domain_allowlist: Optional[list[str]] = None,
    *,
    max_pages: int | None = None,
    request_options: dict[str, Any] | None = None,
) -> CrawlRequest:
    """Canonicalize the same delivery for execution and pre-start cancellation."""
    from urllib.parse import urlsplit

    from app.schemas import CrawlRequest

    options = dict(request_options or {})
    if options.setdefault("url", seed_url) != seed_url:
        raise ValueError("Crawl URL disagrees with request_options")
    for field, value in (
        ("max_depth", max_depth),
        ("max_pages", max_pages),
        ("domain_allowlist", domain_allowlist),
    ):
        if value is not None and options.setdefault(field, value) != value:
            raise ValueError(f"Crawl {field} disagrees with request_options")
    options.setdefault("max_depth", 1)
    options.setdefault("max_pages", 100)
    # Preserve the simple queue entry point's seed-domain default. A complete
    # CrawlRequest can still explicitly select an empty expansion allowlist.
    options.setdefault("domain_allowlist", [urlsplit(seed_url).netloc])
    return CrawlRequest.model_validate(options)


def _queued_crawl_key(job_id: str) -> str:
    return "arq-crawl:" + hashlib.sha256(job_id.encode("utf-8")).hexdigest()


async def process_crawl_job(
    ctx: Dict[str, Any],
    job_id: str,
    seed_url: str,
    max_depth: int | None = None,
    domain_allowlist: Optional[list[str]] = None,
    *,
    max_pages: int | None = None,
    request_options: dict[str, Any] | None = None,
    owner: str | None = None,
) -> Dict[str, Any]:
    """Resume one owner-scoped crawl across retries of the same queue delivery."""
    from app.auth import queued_owner
    from app.crawler import CrawlOrchestrator
    from app.jobs import (
        JobManager,
        _await_admitted_task,
        _await_thread_write,
        _capture_admission,
        build_signed_webhook_sender,
    )

    if not isinstance(job_id, str) or not job_id or ctx["job_id"] != job_id:
        raise ValueError("Arq identity does not match the crawl job ID")
    request = _queued_crawl_request(
        seed_url,
        max_depth,
        domain_allowlist,
        max_pages=max_pages,
        request_options=request_options,
    )
    key = _queued_crawl_key(job_id)
    with queued_owner(owner):
        manager = JobManager(
            store=ctx["capture_store"],
            job_timeout_seconds=ctx["capture_timeout"],
            webhook_sender=build_signed_webhook_sender(get_settings().webhook_secret),
        )
        crawler = CrawlOrchestrator(job_manager=manager)
        try:
            crawl_id = await crawler.start_crawl_request(request, idempotency_key=key)
            while True:
                result = await crawler.aget_crawl_status(crawl_id)
                if result is None:
                    raise LookupError("The queued crawl is no longer available")
                if result["status"] not in {"pending", "running"}:
                    break
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            if job_id in ctx.get("_capture_aborting_jobs", ()):

                async def abort() -> None:
                    # Admission can have committed before cancellation prevented
                    # its return. Recover its key instead of losing that parent.
                    receipt = await _await_thread_write(
                        manager.store.fetch_capture_admission,
                        owner=owner,
                        admission=_capture_admission(key, "crawl", request),
                    )
                    if receipt is not None:
                        await crawler.cancel_crawl(receipt.job_id)

                await _await_admitted_task(asyncio.create_task(abort()))
            raise
        finally:
            try:
                # A worker interruption pauses durable traversal and children.
                # wait_for_crawl intentionally cancels the parent when its caller
                # is interrupted, which would turn a queue retry into user intent.
                await crawler.shutdown()
            finally:
                await _finalize_job_manager(manager)
    if result["status"] != "completed" or (result["failed"] and not result["completed"]):
        raise RuntimeError(
            f"Crawl {job_id} ended as {result['status']} after {result['failed']} failed captures"
        )
    return {
        "status": "success",
        "job_id": job_id,
        "crawl_id": crawl_id,
        "seed_url": seed_url,
        "result": result,
    }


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

    async def needs_redelivery(self, store: Store, job_id: str) -> bool:
        # Cancellation is durable even when Redis is offline or its stale
        # in-progress lease has expired. A live writer keeps its OS fence
        # until its native work drains; a dead writer releases it immediately.
        if await asyncio.to_thread(store.dispatch_cancel_reason, job_id=job_id) is not None:
            await asyncio.to_thread(_reconcile_idle_dispatch, store, job_id, delivery_error=None)
            return False
        status = await self.get_job_status(job_id)
        if status not in {None, JobStatus.not_found, JobStatus.complete}:
            return False
        error = (
            "Queue delivery ended without a durable capture outcome"
            if status == JobStatus.complete
            else None
        )
        saved = await asyncio.to_thread(
            _reconcile_idle_dispatch, store, job_id, delivery_error=error
        )
        return saved is not None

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


class _PriorityRotation:
    """Round-robin admission among ready consumers in one supervisor."""

    def __init__(self, queues: Sequence[str]) -> None:
        self.queues = tuple(queues)
        self.waiting: set[str] = set()
        self.next_index = 0

    def update(self, queue_name: str, waiting: bool) -> None:
        if waiting:
            self.waiting.add(queue_name)
        else:
            self.waiting.discard(queue_name)

    def can_start(self, queue_name: str) -> bool:
        for offset in range(len(self.queues)):
            candidate = self.queues[(self.next_index + offset) % len(self.queues)]
            if candidate in self.waiting:
                return candidate == queue_name
        return False

    def started(self, queue_name: str) -> None:
        self.next_index = (self.queues.index(queue_name) + 1) % len(self.queues)


class SharedCaptureWorker(Worker):
    """Admit work before Arq takes its lease or increments its retry counter."""

    def __init__(
        self,
        *,
        shared_limit: int,
        capacity_db_path: Path | None = None,
        priority_rotation: _PriorityRotation | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._shared_limit = shared_limit
        self._capacity_db_path = capacity_db_path
        self._capacity: SharedResourceCapacity | None = None
        self._priority_rotation = priority_rotation
        self._close_task: asyncio.Task[None] | None = None
        self.ctx["_capture_capacity_worker"] = True
        # Arq marks explicit aborts before its cancelled job can resume. Keep
        # that set shared with the job context so shutdown remains a pause,
        # while a running crawl's queue abort persists cancellation intent.
        self.ctx["_capture_aborting_jobs"] = self.aborting_tasks
        self._receipt_drains: dict[str, asyncio.Future[None]] = {}
        self._transport_releases: set[asyncio.Task[None]] = set()

    async def _start_capture_attempt(self, job_id: str) -> None:
        """Own the transport from before the Redis claim through the receipt."""
        from app.jobs import _try_capture_lease, _await_thread_write

        await self.sem.acquire()
        if self.job_counter >= self.max_jobs:
            self.sem.release()
            return
        self.job_counter += 1
        started = False
        fence = None
        try:
            store = self.ctx["capture_store"]
            fence = await _try_capture_lease(store.db_path, job_id, transport=True)
            if fence is None:
                return
            key = in_progress_key_prefix + job_id
            retry_key = retry_key_prefix + job_id
            async with self.pool.pipeline(transaction=True) as pipe:
                await pipe.watch(key, retry_key)
                previous = await pipe.get(key)
                # Arq increments this counter inside run_job. A killed process
                # may own a claim before the increment reaches Redis.
                tries = int(await pipe.get(retry_key) or 0)
                floor = tries
                receipt_only = False
                if isinstance(previous, bytes) and previous.startswith(_DELIVERY_PREFIX):
                    suffix = previous[len(_DELIVERY_PREFIX) :]
                    if (
                        len(suffix) != 24
                        or await asyncio.to_thread(store.dispatch_backend, job_id) != "redis"
                    ):
                        return
                    floor = max(tries, int.from_bytes(suffix[:8], "big"))
                    if floor >= self.max_tries:
                        # Publishing an already committed result consumes no
                        # capture retry, even after repeated receipt loss.
                        run = await asyncio.to_thread(store.fetch_run, job_id)
                        receipt_only = run is not None and run.status in {
                            "DONE",
                            "FAILED",
                            "CANCELLED",
                        }
                elif previous is not None:
                    if not (
                        isinstance(previous, bytes)
                        and previous.startswith(_ATTEMPT_PREFIX)
                        and len(previous) == len(_ATTEMPT_PREFIX) + 32
                        and await asyncio.to_thread(
                            _abandoned_capture_attempt, store, job_id, previous
                        )
                    ):
                        return
                score = await pipe.zscore(self.queue_name, job_id)
                if score is None or score > timestamp_ms():
                    return
                ordinal = min(floor, self.max_tries + 1) + 1
                token = _DELIVERY_PREFIX + ordinal.to_bytes(8, "big") + uuid4().bytes
                pipe.multi()
                if receipt_only:
                    pipe.setex(retry_key, 88400, self.max_tries - 1)
                elif floor > tries:
                    pipe.setex(retry_key, 88400, min(floor, self.max_tries))
                pipe.psetex(key, int(self.in_progress_timeout_s * 1000), token)
                try:
                    await pipe.execute()
                except (ResponseError, WatchError):
                    return
            task = self.loop.create_task(self.run_job(job_id, int(score)))
            self.tasks[job_id] = task

            def finished(_: asyncio.Task) -> None:
                # Also runs if run_job was cancelled before its first instruction.
                drain = self._receipt_drains.pop(job_id, None)
                release = self.loop.create_task(self._release_transport(fence, drain))
                self._transport_releases.add(release)
                release.add_done_callback(self._transport_releases.discard)
                self._release_sem_dec_counter_on_complete()

            task.add_done_callback(finished)
            started = True
        finally:
            if not started:
                try:
                    if fence is not None:
                        await _await_thread_write(lambda: fence.__exit__(None, None, None))
                finally:
                    self._release_sem_dec_counter_on_complete()

    async def _release_transport(self, fence: Any, drain: asyncio.Future[None] | None) -> None:
        try:
            if drain is not None:
                await drain
        finally:
            await asyncio.to_thread(fence.__exit__, None, None, None)

    def _track_receipt(
        self,
        job_id: str,
        operation: CoroutineType[Any, Any, None],
    ) -> CoroutineType[Any, Any, None]:
        # Arq shields the receipt independently of run_job. Register before
        # returning its coroutine so cancellation cannot miss a pending receipt.
        if not self.ctx.get("handles_capture"):
            return operation
        drain = self.loop.create_future()
        self._receipt_drains[job_id] = drain

        async def finish() -> None:
            try:
                await operation
            finally:
                drain.set_result(None)

        return finish()

    def finish_job(self, job_id: str, *args: Any, **kwargs: Any) -> CoroutineType[Any, Any, None]:
        return self._track_receipt(job_id, super().finish_job(job_id, *args, **kwargs))

    def finish_failed_job(
        self, job_id: str, result_data: bytes | None
    ) -> CoroutineType[Any, Any, None]:
        return self._track_receipt(job_id, self._finish_failed_job(job_id, result_data))

    async def _finish_failed_job(self, job_id: str, result_data: bytes | None) -> None:
        # Arq can reject a delivery before invoking the capture coroutine.
        store = self.ctx.get("capture_store")
        try:
            receipt = (
                deserialize_result(result_data, deserializer=self.job_deserializer)
                if result_data is not None
                else None
            )
        except DeserializationError:
            receipt = None
        if (
            store is not None
            and receipt is not None
            and receipt.success is False
            and receipt.job_id == job_id
            and receipt.queue_name == self.queue_name
            and isinstance(receipt.result, asyncio.CancelledError)
            and isinstance(receipt.function, str)
            and getattr(self.functions.get(receipt.function), "coroutine", None)
            is process_crawl_job
        ):
            from app.jobs import _await_admitted_task

            await _await_admitted_task(
                asyncio.create_task(self._finish_aborted_crawl(job_id, receipt, result_data))
            )
            return
        if store is not None and await asyncio.to_thread(store.dispatch_backend, job_id) == "redis":
            if (
                receipt is not None
                and not receipt.success
                and receipt.job_id == job_id
                and receipt.function == "<unknown>"
                and isinstance(receipt.result, JobExecutionFailed)
                and receipt.result.args == ("job expired",)
            ):
                # The queue member outlives Arq's payload TTL. Release the
                # expired attempt without caching a failure against this ID.
                # A crash after release leaves a missing delivery that the
                # API dispatcher recovers from the same SQLite reservation.
                await super().finish_failed_job(job_id, None)
                saved = await asyncio.to_thread(
                    _reconcile_idle_dispatch, store, job_id, delivery_error=None
                )
                if saved is not None:
                    owner, options, key = saved
                    await self.pool.enqueue_job(
                        "capture",
                        job_id=job_id,
                        url=options["url"],
                        request_options=options,
                        cache_key=key,
                        owner=owner,
                        _job_id=job_id,
                        _queue_name=self.queue_name,
                    )
                    self.jobs_failed -= 1
                    self.jobs_retried += 1
                return
            await asyncio.to_thread(
                _reconcile_idle_dispatch,
                store,
                job_id,
                delivery_error="Queue rejected the capture before execution",
            )
        await super().finish_failed_job(job_id, result_data)

    async def _finish_aborted_crawl(
        self,
        job_id: str,
        receipt: JobResult,
        result_data: bytes | None,
    ) -> None:
        """Commit exact-owner crawl cancellation before acknowledging Arq's abort."""
        from inspect import signature

        from app.auth import queued_owner
        from app.crawler import CrawlOrchestrator
        from app.jobs import (
            JobManager,
            _await_thread_write,
            _capture_admission,
            build_signed_webhook_sender,
        )

        # Arq consumed this marker before calling finish_failed_job. Retain it
        # until both durable cancellation and the Redis receipt succeed; a DB
        # failure or interrupted receipt must not turn the retry into execution.
        await self.pool.zadd(abort_jobs_ss, {job_id: timestamp_ms()})
        bound = signature(process_crawl_job).bind(
            {"job_id": job_id},
            *receipt.args,
            **receipt.kwargs,
        )
        bound.apply_defaults()
        arguments = bound.arguments
        if arguments["job_id"] != job_id:
            raise ValueError("Arq identity does not match the crawl job ID")
        request = _queued_crawl_request(
            arguments["seed_url"],
            arguments["max_depth"],
            arguments["domain_allowlist"],
            max_pages=arguments["max_pages"],
            request_options=arguments["request_options"],
        )
        owner = arguments["owner"]
        store = self.ctx["capture_store"]
        with queued_owner(owner):
            saved = await _await_thread_write(
                store.fetch_capture_admission,
                owner=owner,
                admission=_capture_admission(_queued_crawl_key(job_id), "crawl", request),
            )
            if saved is not None:
                manager = JobManager(
                    store=store,
                    job_timeout_seconds=self.ctx["capture_timeout"],
                    webhook_sender=build_signed_webhook_sender(get_settings().webhook_secret),
                )
                crawler = CrawlOrchestrator(job_manager=manager)
                try:
                    await crawler.cancel_crawl(saved.job_id)
                finally:
                    try:
                        await crawler.shutdown()
                    finally:
                        await _finalize_job_manager(manager)
        await super().finish_failed_job(job_id, result_data)

    def _try_capacity(self) -> CapacityLease | None:
        if self._capacity is None:
            from app.store import StorageConfig

            database = self._capacity_db_path
            active_store = self.ctx.get("capture_store")
            if active_store is not None:
                stored_database = Path(active_store.db_path)
                if database is not None and database.resolve() != stored_database.resolve():
                    raise ValueError("Capture capacity database disagrees with the worker Store")
                database = stored_database
            if database is None:
                database = StorageConfig.from_env().db_path
            self._capacity = SharedResourceCapacity(database, self._shared_limit)
        return self._capacity.try_acquire()

    async def _acquire_capacity(self) -> CapacityLease | None:
        # File operations stay off the event loop. Drain cancellation so an
        # acquired descriptor cannot be orphaned in the executor thread.
        admission = asyncio.create_task(asyncio.to_thread(self._try_capacity))
        try:
            return await asyncio.shield(admission)
        except asyncio.CancelledError:
            while not admission.done():
                try:
                    await asyncio.shield(admission)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not admission.cancelled():
                try:
                    lease = admission.result()
                except Exception:
                    pass
                else:
                    if lease is not None:
                        lease.close()
            raise

    async def start_jobs(self, job_ids: list[bytes]) -> None:
        candidates = [
            job_id
            for job_id in job_ids
            if job_id.decode() not in self.tasks or self.tasks[job_id.decode()].done()
        ]
        rotation = self._priority_rotation
        if rotation is not None:
            rotation.update(self.queue_name, bool(candidates))
        for job_id_b in candidates:
            if not self.allow_pick_jobs or self.job_counter >= self.max_jobs:
                return
            if rotation is not None and not rotation.can_start(self.queue_name):
                return
            lease = await self._acquire_capacity()
            if lease is None:
                # No Arq lease, retry increment, or execution timeout has begun.
                return
            job_id = job_id_b.decode()
            previous = self.tasks.get(job_id)
            try:
                if self.ctx.get("handles_capture"):
                    await self._start_capture_attempt(job_id)
                else:
                    await super().start_jobs([job_id_b])
            finally:
                started = self.tasks.get(job_id)
                if started is not None and started is not previous:
                    started.add_done_callback(lambda _, held=lease: held.close())
                    if rotation is not None:
                        rotation.started(self.queue_name)
                else:
                    # Another worker may already have claimed this candidate.
                    lease.close()
        if rotation is not None:
            rotation.update(self.queue_name, False)

    async def close(self) -> None:
        from app.jobs import _await_admitted_task

        # Multiple callers and repeated signals must join the same cleanup.
        # Cancelling the waiter never releases registration ahead of live work.
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await _await_admitted_task(self._close_task)

    async def _close(self) -> None:
        self.allow_pick_jobs = False
        if self._priority_rotation is not None:
            self._priority_rotation.update(self.queue_name, False)
        if self.main_task is not None:
            if not self.main_task.done():
                self.main_task.cancel()
            # Main may be draining a Store construction or slot acquisition
            # in a thread. It must finish before resources can be disposed.
            await asyncio.gather(self.main_task, return_exceptions=True)
        active = tuple(self.tasks.values())
        for task in active:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*active, return_exceptions=True)
        releases = await asyncio.gather(*self._transport_releases, return_exceptions=True)
        errors = [result for result in (*results, *releases) if isinstance(result, Exception)]
        pool = self._pool
        try:
            try:
                if pool is not None:
                    await pool.delete(self.health_check_key)
            finally:
                if self.on_shutdown is not None and (
                    pool is not None or "capture_store" in self.ctx
                ):
                    await self.on_shutdown(self.ctx)
        finally:
            try:
                if pool is not None:
                    await pool.aclose(close_connection_pool=True)
            finally:
                self._pool = None
                if self._capacity is not None:
                    self._capacity.close()
        if errors:
            raise ExceptionGroup("Arq job finalization failed during shutdown", errors)


def create_arq_worker(
    config: QueueConfig | None = None,
    functions: list[Any] | None = None,
    *,
    priority: JobPriority = JobPriority.NORMAL,
    capacity_db_path: Path | None = None,
    priority_rotation: _PriorityRotation | None = None,
    **worker_options: Any,
) -> SharedCaptureWorker:
    """Create a bounded worker for one named priority queue.

    All workers sharing a run database share the smaller of QUEUE_MAX_JOBS and
    MAX_CONCURRENT_BROWSERS. Use run_arq_workers for the all-priority supervisor.
    """
    config = config or QueueConfig.from_env()
    if config.max_jobs < 1 or config.max_browsers < 1:
        raise ValueError("Queue and browser concurrency must be positive")
    functions = functions or WORKER_FUNCTIONS
    # The capture wrapper owns the execution deadline and records FAILED.
    # Give it time to drain an admitted write before Arq cancels the task.
    functions = [
        replace(fn, timeout_s=config.job_timeout + _CAPTURE_DRAIN_SECONDS)
        if fn is WORKER_FUNCTIONS[0]
        else fn
        for fn in functions
    ]
    options = {
        **get_kwargs(dict(vars(WorkerSettings))),
        "functions": functions,
        "redis_settings": get_redis_settings(config),
        "max_jobs": config.max_jobs,
        "job_timeout": config.job_timeout,
        "keep_result": config.keep_result,
        "max_tries": config.max_retries + 1,
        "queue_name": f"queue:{priority.name.lower()}",
        "allow_abort_jobs": True,
        **worker_options,
    }
    options["ctx"] = {
        **worker_options.get("ctx", {}),
        "capture_retry_delay": config.retry_delay,
        "capture_timeout": config.job_timeout,
        "handles_capture": any(
            getattr(fn, "coroutine", fn) in (process_capture_job, process_crawl_job)
            for fn in functions
        ),
    }
    return SharedCaptureWorker(
        shared_limit=min(config.max_jobs, config.max_browsers),
        capacity_db_path=capacity_db_path,
        priority_rotation=priority_rotation,
        **options,
    )


async def run_arq_workers(
    config: QueueConfig | None = None,
    functions: list[Any] | None = None,
    *,
    priorities: Sequence[JobPriority] | None = None,
    **worker_options: Any,
) -> list[SharedCaptureWorker]:
    """Run and drain all selected consumers under one supervised lifecycle.

    Each queue keeps its own Arq worker and Redis identity. Admission rotates
    among ready queues; OS slots also bound other supervisors on the same DB.
    """
    selected = tuple(JobPriority) if priorities is None else tuple(priorities)
    if not selected or len(set(selected)) != len(selected):
        raise ValueError("Select at least one priority without duplicates")
    if worker_options.get("handle_signals"):
        raise ValueError("The supervisor owns signal handling; child handlers must be disabled")
    worker_options["handle_signals"] = False
    # Store construction runs synchronous schema migrations. Do not let four
    # consumers race check-then-ALTER operations on a fresh or upgraded DB.
    worker_options["ctx"] = {
        **worker_options.get("ctx", {}),
        "_capture_store_startup_lock": asyncio.Lock(),
    }
    config = config or QueueConfig.from_env()
    rotation = _PriorityRotation([f"queue:{priority.name.lower()}" for priority in selected])
    workers = [
        create_arq_worker(
            config,
            functions,
            priority=priority,
            priority_rotation=rotation,
            **worker_options,
        )
        for priority in selected
    ]

    async def run_one(worker: Worker) -> None:
        try:
            await worker.async_run()
        finally:
            await worker.close()

    async with asyncio.TaskGroup() as group:
        for worker in workers:
            group.create_task(run_one(worker))
    return workers


async def worker_startup(ctx: Dict[str, Any]) -> None:
    """Called when worker starts."""
    from app.store import build_store

    if "capture_timeout" not in ctx:
        ctx["capture_timeout"] = QueueConfig.from_env().job_timeout
    if ctx.get("handles_capture", True):
        if not ctx.get("_capture_capacity_worker"):
            raise RuntimeError(
                "Capture workers require create_arq_worker or "
                "uv run --python 3.13 python scripts/run_worker.py "
                "so capacity is reserved before Arq claims a job"
            )
        from app.jobs import JobManager, _await_admitted_task, build_signed_webhook_sender

        async def initialize() -> None:
            ctx["capture_store"] = await asyncio.to_thread(build_store)

        lock = ctx.get("_capture_store_startup_lock")
        if lock is None:
            await _await_admitted_task(asyncio.create_task(initialize()))
        else:
            async with lock:
                await _await_admitted_task(asyncio.create_task(initialize()))
        manager = JobManager(
            store=ctx["capture_store"],
            webhook_sender=build_signed_webhook_sender(get_settings().webhook_secret),
        )
        ctx["webhook_manager"] = manager
        manager.start_webhook_dispatcher()
    LOGGER.info("Arq worker started")


async def worker_shutdown(ctx: Dict[str, Any]) -> None:
    """Called when worker shuts down."""
    try:
        if "webhook_manager" in ctx:
            await ctx["webhook_manager"].stop_webhook_dispatcher()
    finally:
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
    """Defaults used by the bounded worker factory and supervised launcher."""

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
