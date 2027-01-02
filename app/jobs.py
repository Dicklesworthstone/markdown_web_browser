"""Job orchestration helpers for capture requests."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import partial
from importlib import metadata
from pathlib import Path
import time
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Sequence, TypedDict, cast
from uuid import uuid4
from contextvars import Context, ContextVar

import hashlib
import hmac
import json
import re
from urllib.parse import urlparse, urlunparse
import logging
import math

import httpx
import httpcore

from app import metrics
from app.auth import claim_resource, current_owner, owns_resource, queued_owner
from app.cache import CAPTURE_URL_IDENTITY_VERSION, normalize_capture_url
from app.capture import (
    CAPTURE_PIPELINE_VERSION,
    CaptureConfig,
    CaptureManifest,
    CaptureResult,
    bind_profile_snapshot,
    capture_tiles,
    effective_screenshot_hash,
    resolve_browser_transport,
)
from app.capture_warnings import CaptureWarningEntry
from app.citations import _SourceEvidence
from app.dedup import summarize_dedup_events
from app.dom_links import (
    LinkRecord,
    append_links_appendix,
    blend_dom_with_ocr,
    blend_pdf_with_ocr,
    extract_dom_text_overlays,
    extract_headings_from_html,
    extract_links_from_dom,
    extract_links_from_dom_boxes,
    extract_links_from_markdown,
    overlays_from_dom_boxes,
    parse_dom_snapshot,
    retained_source_metadata,
    source_identity,
    resolve_and_extract_markdown_links,
    serialize_links,
)
from app.hardware import get_host_capabilities
from app.egress import (
    EgressDenied,
    NetworkPolicy,
    PinnedNetworkBackend,
    network_policy,
    validate_network_url,
)
from app.ocr_client import (
    EarlyReader,
    OCRCheckpointError,
    OCRCheckpointStore,
    OCRRequest,
    SubmitTilesResult,
    compatible_ocr_cache_fingerprints,
    resolve_ocr_backend,
    submit_tiles,
)
from app.ocr_policy import (
    resolve_model_policy,
    settings_for_page,
    settings_for_policy,
    settings_for_unsure_lines,
)
from app.profiles import ProfileError, read_profile
from app.schemas import (
    BatchJobRequest,
    CrawlRequest,
    CrawlResumeRequest,
    JobCreateRequest,
    JobReprocessRequest,
    JobSubmissionRequest,
    ManifestMetadata,
    uses_pdf_capture,
)
from app.settings import (
    OCRSettings,
    Settings,
    load_config,
    resolve_semantic_post_settings,
    settings as global_settings,
)
from app.store import (
    PREVIEW_TILE_BYTES,
    PREVIEW_TILE_LIMIT,
    CaptureAdmission,
    CaptureAdmissionGone,
    CaptureAdmissionReceipt,
    DispatchCapacityError,
    PreparedCaptureSourceAdmission,
    SOURCE_IDENTITY_CHANGED,
    Store,
    WEBHOOK_DELIVERY_SLOTS,
    WEBHOOK_REGISTRATIONS_PER_JOB,
    WebhookDelivery,
    WebhookRegistrationUnavailableError,
    build_store,
)
from app.queue import JobPriority, JobQueue
from app.semantic_post import SemanticPostSettings, apply_semantic_post
from app.stitch import DomAssistEntry, StitchResult, read_pdf_text, stitch_markdown
from app.warning_log import append_warning_log, summarize_dom_assists

LOGGER = logging.getLogger(__name__)


class JobShutdownTimeout(TimeoutError):
    """Shutdown stopped waiting while owned cleanup is still draining.

    The manager remains closed to admission. Call ``wait_closed`` before
    disposing its Store or releasing an enclosing worker's execution slot.
    """


WebhookSender = Callable[[str, dict[str, Any]], Awaitable[None]]
_EVENT_HISTORY_LIMIT = 500
_SUBSCRIBER_QUEUE_MAXSIZE = 128
_SUBSCRIBER_BACKLOG = _SUBSCRIBER_QUEUE_MAXSIZE
_PENDING_EVENT_LIMIT = 1024
_WEBHOOK_DELIVERY_TIMEOUT_SECONDS = 10.0
_WEBHOOK_NETWORK_POLICY: ContextVar[NetworkPolicy | None] = ContextVar(
    "webhook_network_policy", default=None
)


class WebhookDeliveryError(RuntimeError):
    """A sanitized callback refusal with an explicit retry classification."""

    def __init__(
        self,
        code: str,
        *,
        retryable: bool,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.status = status
        self.retry_after = retry_after


def _put_bounded(queue: asyncio.Queue[Any], item: Any) -> None:
    """Enqueue an item into a bounded subscriber queue, dropping oldest on overflow."""
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass


def _enqueue_latest(queue: asyncio.Queue, payload: Any) -> None:
    _put_bounded(queue, payload)


async def _await_thread_write[T](write: Callable[..., T], /, **kwargs: Any) -> T:
    """Drain an admitted write before allowing cancellation to reorder writes.

    Cancelling asyncio.to_thread only stops waiting; its SQLite transaction
    continues. Keep waiting even on repeated cancellation, then propagate the
    cancellation so the caller's terminal write happens after this one.
    """
    task = asyncio.create_task(asyncio.to_thread(write, **kwargs))
    return await _await_admitted_task(task)


async def _await_admitted_task[T](task: asyncio.Task[T]) -> T:
    """Drain an admitted operation, then propagate the caller's cancellation."""
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.done():
                try:
                    result = task.result()
                except Exception as exc:
                    raise asyncio.CancelledError from exc
                break
        except Exception as exc:
            if cancelled:
                raise asyncio.CancelledError from exc
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _try_capture_lease(db_path: Path, identity: str, *, transport: bool = False) -> Any:
    """Acquire a nonblocking writer fence without losing it to caller cancellation."""
    from arq import Retry
    from app.queue import capture_writer_lock

    lease = None

    def acquire() -> Any:
        candidate = capture_writer_lock(db_path, identity, retry_delay=1, transport=transport)
        try:
            candidate.__enter__()
        except Retry:
            return None
        return candidate

    async def assign() -> None:
        nonlocal lease
        lease = await asyncio.to_thread(acquire)

    try:
        await _await_admitted_task(asyncio.create_task(assign()))
        return lease
    except asyncio.CancelledError:
        if lease is not None:
            release = lease.__exit__
            await _await_thread_write(lambda: release(None, None, None))
        raise


try:  # Playwright may be missing in some CI environments
    PLAYWRIGHT_VERSION = metadata.version("playwright")
except metadata.PackageNotFoundError:  # pragma: no cover - dev fallback
    PLAYWRIGHT_VERSION = None


class JobState(str, Enum):
    """Enumerated lifecycle states for a capture job."""

    QUEUED = "QUEUED"
    BROWSER_STARTING = "BROWSER_STARTING"
    NAVIGATING = "NAVIGATING"
    SCROLLING = "SCROLLING"
    CAPTURING = "CAPTURING"
    TILING = "TILING"
    OCR_SUBMITTING = "OCR_SUBMITTING"
    OCR_WAITING = "OCR_WAITING"
    STITCHING = "STITCHING"
    PERSISTING = "PERSISTING"
    DONE = "DONE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


type _AdmissionWebhooks = tuple[tuple[str, tuple[str, ...]], ...]


def _webhook_events(url: str, events: Sequence[str] | None) -> tuple[str, ...]:
    validate_network_url(url)
    if urlparse(url).scheme not in {"http", "https"}:
        raise ValueError("Webhook URL scheme must be http or https")
    states = events or (JobState.DONE.value, JobState.FAILED.value)
    for state in states:
        if state not in JobState.__members__:
            raise ValueError(f"Unsupported job state '{state}'")
    return tuple(sorted(set(states)))


class JobCapacityError(RuntimeError):
    """The API process has no remaining capture admission capacity."""


def validate_idempotency_key(value: str) -> str:
    """Keep the public operation key opaque, bounded, and safe for HTTP headers."""
    if not isinstance(value, str) or re.fullmatch(r"[!-~]{1,200}", value) is None:
        raise ValueError(
            "Idempotency-Key must contain 1 to 200 visible ASCII characters without spaces"
        )
    return value


def _capture_admission(
    key: str,
    operation: str,
    request: JobCreateRequest
    | JobReprocessRequest
    | BatchJobRequest
    | CrawlRequest
    | CrawlResumeRequest,
    *,
    source_job_id: str | None = None,
    tags: list[str] | None = None,
    webhooks: _AdmissionWebhooks = (),
) -> CaptureAdmission:
    options = request.model_dump(mode="json")
    if isinstance(request, JobCreateRequest):
        options["tags"] = list(dict.fromkeys([*request.tags, *(tags or [])]))
        if webhooks:
            # Only this digest binds the receipt to callback destinations.
            # Hook-free submissions keep their original admission identity.
            options["webhooks"] = webhooks
    payload = json.dumps(
        {"operation": operation, "source_job_id": source_job_id, "request": options},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return CaptureAdmission(
        key_sha256=hashlib.sha256(validate_idempotency_key(key).encode("ascii")).hexdigest(),
        request_sha256=hashlib.sha256(payload).hexdigest(),
        operation=operation,
    )


def _local_ocr_backend() -> str | None:
    """Freeze a local-only server's route before delayed child admission."""
    ocr = global_settings.ocr
    return ocr.backend if ocr.local_engine else None


class EventHistoryGap(ValueError):
    """The requested event cursor cannot be replayed from retained history."""

    def __init__(self, job_id: str, after: int, first: int | None, last: int) -> None:
        super().__init__("Event cursor is outside retained history; reload the job snapshot")
        self.detail = {
            "code": "event-history-gap",
            "after": after,
            "first_available": first,
            "last_available": last,
            "snapshot_url": f"/jobs/{job_id}",
        }


class EventPersistenceError(RuntimeError):
    """Durable event storage is unavailable; no cursor may be acknowledged."""


class GlobalEventHistoryGap(ValueError):
    """An owner-scoped SSE cursor belongs to missing or expired history."""

    def __init__(self, after: str, first: str | None, last: str) -> None:
        super().__init__("Global event history is unavailable; reload the job listing")
        self.detail = {
            "code": "event-history-gap",
            "after": after,
            "first_available": first,
            "last_available": last,
            "snapshot_url": "/jobs",
        }


class JobSnapshot(TypedDict, total=False):
    """Serialized view of a job for API responses and SSE events."""

    id: str
    state: str  # JobState value name; enum coerced on read
    url: str
    progress: dict[str, int]
    manifest_path: str
    manifest: dict[str, object]
    artifacts: list[dict[str, object]]
    error: str | None
    profile_id: str | None
    owner: str | None
    cache_hit: bool
    cache_source_job_id: str | None
    seam_marker_count: int | None
    seam_hash_count: int | None
    seam_markers: list[dict[str, object]]
    tags: list[str]
    sequence: int


def build_initial_snapshot(
    url: str,
    *,
    job_id: str,
    settings: Settings | None = None,
    profile_id: str | None = None,
    owner: str | None = None,
    cache_hit: bool = False,
    capture_config: CaptureConfig | None = None,
) -> JobSnapshot:
    """Construct a baseline snapshot before capture begins."""

    manifest = None
    active_settings = settings or global_settings
    if capture_config is not None:
        active_settings = _effective_settings_for_config(active_settings, capture_config)
    if active_settings:
        capability_snapshot = get_host_capabilities()
        backend = resolve_ocr_backend(active_settings, capabilities=capability_snapshot)
        env = active_settings.manifest_environment(playwright_version=PLAYWRIGHT_VERSION)
        viewport = getattr(env, "viewport", None)
        if capture_config is not None and viewport is not None:
            try:
                viewport.width = capture_config.viewport_width
                viewport.height = capture_config.viewport_height
                viewport.device_scale_factor = capture_config.device_scale_factor
                viewport.color_scheme = capture_config.color_scheme
            except Exception:
                pass
        manifest = ManifestMetadata(
            environment=env,
            backend_id=backend.backend_id,
            backend_mode=backend.backend_mode,
            hardware_path=backend.hardware_path,
            backend_reason_codes=list(backend.reason_codes),
            backend_reevaluate_after_s=backend.reevaluate_after_s,
            fallback_chain=list(backend.fallback_chain),
            hardware_capabilities=capability_snapshot.to_dict(),
            long_side_px=(
                getattr(capture_config, "long_side_px", None)
                if capture_config is not None
                else None
            ),
        )

    snapshot: JobSnapshot = {
        "id": job_id,
        "url": url,
        "state": JobState.BROWSER_STARTING,
        "progress": {"done": 0, "total": 0},
        "manifest_path": "",
        "error": None,
    }
    if profile_id:
        snapshot["profile_id"] = profile_id
    if owner is not None:
        snapshot["owner"] = owner
    snapshot["cache_hit"] = bool(cache_hit)
    snapshot["cache_source_job_id"] = None
    snapshot["seam_marker_count"] = None
    snapshot["seam_hash_count"] = None
    snapshot["seam_markers"] = []
    if manifest:
        manifest.profile_id = profile_id
        manifest.cache_hit = cache_hit
        snapshot["manifest"] = manifest.model_dump()
    return snapshot


RunnerType = Callable[..., Awaitable[tuple[CaptureResult, list[dict[str, object]]]]]


def _recorded_local_ocr(*policies: object) -> str | None:
    """Recover server-default OCR from captures that stored a null public policy."""
    for policy in policies:
        if isinstance(policy, str) and policy.casefold() in ("focr", "tesseract"):
            return policy.casefold()
    return None


def request_from_manifest(manifest: Mapping[str, Any]) -> JobCreateRequest:
    """Rebuild validated capture inputs, including OCR and semantic options."""
    stored_options = manifest.get("request_options")
    if stored_options is not None and not isinstance(stored_options, dict):
        raise ValueError("Manifest request_options must be an object")
    options = dict(stored_options or {})
    if options.get("url", manifest.get("url")) != manifest.get("url"):
        raise ValueError("Manifest URL disagrees with request_options")
    options["url"] = manifest.get("url")
    if manifest.get("browser_transport") == "pdfium":
        options.setdefault("capture_mode", "pdf")
    for name in (
        "profile_id",
        "viewport_width",
        "viewport_height",
        "device_scale_factor",
        "long_side_px",
    ):
        if name not in options and manifest.get(name) is not None:
            options[name] = manifest[name]
    if "ocr_policy" not in options:
        options["ocr_policy"] = manifest.get("requested_ocr_policy")
    if options.get("ocr_policy") is None:
        # Early failures may record the local policy before any backend response.
        options["ocr_policy"] = _recorded_local_ocr(
            manifest.get("backend_id"),
            manifest.get("selected_ocr_policy"),
            manifest.get("requested_ocr_policy"),
        )
    return JobCreateRequest.model_validate(options)


class _JobDeadlineExpired(TimeoutError):
    """The manager's capture deadline expired while the runner was active."""


class JobManager:
    """In-memory job registry backed by Store persistence."""

    def __init__(
        self,
        *,
        store: Store | None = None,
        runner: RunnerType | None = None,
        webhook_sender: WebhookSender | None = None,
        job_timeout_seconds: int = 600,  # 10 minutes default
        shutdown_timeout_seconds: float = 10,
        max_active_jobs: int | None = None,
        max_waiting_jobs: int | None = None,
        dispatch_queue: JobQueue | None = None,
        worker_writer_job_id: str | None = None,
    ) -> None:
        env = load_config(global_settings.env_path)
        if max_active_jobs is None:
            max_active_jobs = env("QUEUE_MAX_JOBS", cast=int, default=10)
        if max_waiting_jobs is None:
            max_waiting_jobs = env("QUEUE_MAX_WAITING", cast=int, default=64)
        if max_active_jobs < 1 or max_waiting_jobs < 0:
            raise ValueError("QUEUE_MAX_JOBS must be positive and QUEUE_MAX_WAITING nonnegative")
        self._capture_slots = asyncio.Semaphore(max_active_jobs)
        self._admission_limit = max_active_jobs + max_waiting_jobs
        self.dispatch_queue = dispatch_queue
        # A single-delivery worker holds this job's OS writer lock until the
        # manager shuts down and all admitted work drains.
        self._worker_writer_job_id = worker_writer_job_id
        self._submitting = 0
        self._admission_tasks: set[asyncio.Task[Any]] = set()
        self._dispatch_tasks: dict[str, asyncio.Task[JobSnapshot]] = {}
        self._dispatch_wakeup = asyncio.Event()
        self._local_recovery_task: asyncio.Task[None] | None = None
        self._batch_recovery_task: asyncio.Task[None] | None = None
        self._batch_wakeup = asyncio.Event()
        self._batch_scan_offset = 0
        self._batch_cancel_scan_offset = 0
        self._local_recovery_lock = asyncio.Lock()
        self._local_scan_offset = 0
        self._redis_scan_offset = 0
        self._resumable_jobs: set[str] = set()
        self._local_writers: set[str] = set()
        self._timed_out_jobs: set[str] = set()
        self._capture_started: dict[str, float] = {}
        self.store = store or build_store()
        self._runner = runner or execute_capture_job
        self._snapshots: Dict[str, JobSnapshot] = {}
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._subscribers: Dict[str, List[asyncio.Queue[JobSnapshot]]] = {}
        self._global_subscribers: dict[asyncio.Queue[dict[str, Any]], str | None] = {}
        self._global_epochs: dict[str | None, str] = {}
        self._global_logs: dict[str | None, list[dict[str, Any]]] = {}
        self._global_sequences: dict[str | None, int] = {}
        self._job_owners: dict[str, str | None] = {}
        self._started_at = datetime.now(timezone.utc)
        self._event_logs: Dict[str, List[dict[str, Any]]] = {}
        self._event_sequences: Dict[str, int] = {}
        self._event_subscribers: Dict[str, List[asyncio.Queue[dict[str, Any]]]] = {}
        self._pending_events: asyncio.Queue[tuple[str, str | None, dict[str, Any]]] = asyncio.Queue(
            maxsize=_PENDING_EVENT_LIMIT
        )
        self._event_writer: asyncio.Task[None] | None = None
        self._event_error: BaseException | None = None
        self._webhooks: Dict[str, List[dict[str, Any]]] = {}
        self._pending_webhooks: Dict[str, List[dict[str, Any]]] = {}
        self._webhook_sender = webhook_sender or _default_webhook_sender
        self._webhook_tasks: set[asyncio.Future[None]] = set()
        self._webhook_dispatcher: asyncio.Task[None] | None = None
        self._webhook_wakeup = asyncio.Event()
        self._webhook_slots: set[int] = set()
        self._webhook_service = False
        self._cache_keys: Dict[str, str | None] = {}
        self._job_timeout_seconds = int(job_timeout_seconds)
        if shutdown_timeout_seconds <= 0:
            raise ValueError("shutdown_timeout_seconds must be positive")
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._job_tags: Dict[str, list[str]] = {}
        self._tag_locks: dict[str, asyncio.Lock] = {}
        self._job_owners: Dict[str, str | None] = {}
        self._watchdog_task: asyncio.Task[None] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._started_at = datetime.now(timezone.utc)
        self._shutdown = False

    def get_owner(self, job_id: str) -> tuple[bool, str | None]:
        """Return (exists, owner) for a job across in-memory snapshots and Store."""
        if job_id in self._job_owners:
            return True, self._job_owners[job_id]
        snap = self._snapshots.get(job_id)
        if snap is not None and "owner" in snap:
            return True, snap.get("owner")
        try:
            record = self.store.fetch_run(job_id)
        except Exception:
            record = None
        if record is not None:
            owner_key = getattr(record, "owner_key", None)
            if owner_key is None:
                owner_key = getattr(record, "owner", None)
            return True, owner_key
        if snap is not None:
            return True, None
        return False, None

    def _occupied_jobs(self) -> int:
        return self._submitting + len(set(self._tasks) | set(self._dispatch_tasks))

    def _state_is(self, job_id: str, state: JobState) -> bool:
        current = (self._snapshots.get(job_id) or {}).get("state")
        return current in {state, state.value}

    def _is_terminal(self, job_id: str) -> bool:
        current = (self._snapshots.get(job_id) or {}).get("state")
        return self._is_terminal_value(current)

    @staticmethod
    def _is_terminal_value(state: Any) -> bool:
        return state in {
            JobState.DONE,
            JobState.FAILED,
            JobState.CANCELLED,
            JobState.DONE.value,
            JobState.FAILED.value,
            JobState.CANCELLED.value,
        }

    def _cache_record_reusable(self, record: Any) -> bool:
        """Reject failed, invalidated, truncated, or expired runs as cache hits."""
        if record is None:
            return False
        status = getattr(record, "status", None)
        if status not in {JobState.DONE.value, "DONE", JobState.DONE}:
            return False
        if bool(getattr(record, "cache_invalidated", False)):
            return False
        if getattr(record, "validation_failure_count", 0) not in (None, 0):
            return False
        ttl = getattr(self.store, "cache_ttl_hours", 24)
        if not isinstance(ttl, (int, float)) or ttl <= 0:
            return False
        finished = getattr(record, "finished_at", None)
        if finished is None:
            return False
        finished_naive = (
            finished.replace(tzinfo=None) if getattr(finished, "tzinfo", None) else finished
        )
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=float(ttl))).replace(tzinfo=None)
        if finished_naive < cutoff:
            return False
        try:
            manifest = self.store.read_manifest(record.id)
        except Exception:
            return False
        if not isinstance(manifest, Mapping):
            dumper = getattr(manifest, "model_dump", None)
            if not callable(dumper):
                return False
            try:
                manifest = dumper()
            except Exception:
                return False
            if not isinstance(manifest, Mapping):
                return False
        if manifest.get("validation_failures") or manifest.get("error"):
            return False
        if manifest.get("embedding_status") == "failed":
            return False
        sweep_stats = manifest.get("sweep_stats")
        if isinstance(sweep_stats, Mapping) and bool(sweep_stats.get("truncated_by_max_steps")):
            return False
        return True

    def _find_reusable_cache(self, *, cache_key: str, owner: str | None) -> Any:
        """Read cache records and their manifests on the calling storage thread."""
        try:
            record = self.store.find_cache_hit(cache_key, owner=owner)
        except TypeError:
            record = self.store.find_cache_hit(cache_key)
        return record if record is not None and self._cache_record_reusable(record) else None

    async def _reusable_capture(
        self, *, cache_key: str, owner: str | None, ocr: OCRSettings
    ) -> Any:
        """Find a saved capture that the engine installed today would read the same way."""
        record = await _await_thread_write(
            self._find_reusable_cache, cache_key=cache_key, owner=owner
        )
        if record is None or ocr.backend != "tesseract":
            return record
        from app.tesseract import TesseractError, probe_identity

        manifest = await _await_thread_write(self.store.read_manifest, job_id=record.id)
        engine = manifest.get("ocr_local_service") or {}
        try:
            _, installed = await probe_identity(
                executable=ocr.tesseract_executable,
                # The languages of that page; the configured ones are part of the cache key.
                language=engine.get("language") or ocr.tesseract_language,
                timeout_seconds=min(ocr.tesseract_timeout_seconds, 5),
            )
        except TesseractError:
            return None
        return record if engine.get("recognizer_sha256") == installed else None

    async def _finish_local_admission_error(
        self,
        job_id: str,
        state: JobState,
        message: str,
        *,
        cancel_dispatch: bool = False,
    ) -> None:
        """Finish an interrupted local admission after its storage work drains."""

        async def finish() -> None:
            snapshot = self._snapshots.get(job_id)
            if snapshot is None:
                return
            reason = await asyncio.to_thread(self.store.local_cancel_reason, job_id)
            if job_id in self._resumable_jobs:
                if cancel_dispatch:
                    # A live caller cancelled its immediate clone. Record that
                    # intent while the writer is still fenced, so another
                    # worker cannot revive it if terminal publication crashes.
                    await asyncio.to_thread(
                        self.store.request_dispatch_cancel,
                        job_id=job_id,
                        owner=self._job_owners.get(job_id),
                        reason=message,
                    )
                durable_reason = await asyncio.to_thread(self.store.dispatch_cancel_reason, job_id)
                if state == JobState.CANCELLED and durable_reason is None:
                    # Shutdown interrupts a durable cache/follower operation;
                    # it does not turn the accepted request into user cancellation.
                    return
                reason = durable_reason or reason
            snapshot["error"] = reason or snapshot.get("error") or message
            terminal = state
            try:
                terminal = await self._persist_terminal_state(job_id, state)
            except KeyError:
                # Initial admission can own a journal without a RunRecord yet.
                pass
            self._set_state(job_id, terminal)
            self._cache_keys.pop(job_id, None)
            await self.flush_events()

        await _await_admitted_task(asyncio.create_task(finish()))

    async def _complete_as_cache_hit(
        self,
        *,
        job_id: str,
        cache_record: Any,
        owner: str | None = None,
        tags: list[str] | None = None,
        immediate_admission: bool = False,
    ) -> None:
        """Commit a cached clone off-loop before publishing its completed snapshot."""

        def persist() -> tuple[dict[str, Any], list[dict[str, object]]]:
            # Load source artifacts before writing the clone, so corrupt source
            # data cannot leave a successful RunRecord with no usable snapshot.
            manifest = self.store.read_manifest(cache_record.id)
            artifacts = self.store.read_artifacts(cache_record.id)
            self.store.register_cached_run(
                job_id=job_id,
                source=cache_record,
                owner=owner,
                tags=list(tags) if tags else None,
                pending=True,
            )
            return manifest, artifacts

        try:
            manifest, artifacts = await _await_thread_write(persist)
            await self._publish_committed_job_events(job_id)
            reason = await _await_thread_write(self.store.local_cancel_reason, job_id=job_id)
            if reason is not None:
                self._snapshots[job_id]["error"] = reason
                raise asyncio.CancelledError
            if self._shutdown or (
                self._is_terminal(job_id) and not self._state_is(job_id, JobState.DONE)
            ):
                raise asyncio.CancelledError
            terminal = await self._persist_terminal_state(job_id, JobState.DONE)
            if terminal != JobState.DONE:
                raise asyncio.CancelledError
        except asyncio.CancelledError:
            await self._finish_local_admission_error(
                job_id,
                JobState.CANCELLED,
                "cancelled during cache admission",
                cancel_dispatch=immediate_admission and not self._shutdown,
            )
            raise
        except Exception as exc:
            await self._finish_local_admission_error(job_id, JobState.FAILED, str(exc))
            raise

        snapshot = self._snapshots[job_id]
        manifest["cache_hit"] = True
        manifest["cache_source_job_id"] = cache_record.id
        snapshot["cache_hit"] = True
        snapshot["cache_source_job_id"] = cache_record.id
        snapshot["manifest"] = manifest
        snapshot["manifest_path"] = cache_record.manifest_path
        total_tiles = cache_record.tiles_total or manifest.get("tiles_total") or 0
        snapshot["progress"] = {"done": total_tiles, "total": total_tiles}
        snapshot["artifacts"] = artifacts
        snapshot["seam_marker_count"] = getattr(cache_record, "seam_marker_count", None)
        snapshot["seam_hash_count"] = getattr(cache_record, "seam_hash_count", None)
        self._snapshots[job_id] = snapshot.copy()
        self._record_custom_event(
            job_id,
            "cache_hit",
            {
                "source_job_id": cache_record.id,
                "cache_key": cache_record.cache_key,
            },
        )
        self._set_state(job_id, JobState.DONE)

    async def _await_inflight_and_clone(
        self,
        *,
        job_id: str,
        source_job_id: str,
        url: str,
        config: CaptureConfig,
        request: JobCreateRequest,
        ocr: OCRSettings,
        owner: str | None = None,
        tags: list[str] | None = None,
        allocated: bool = False,
    ) -> None:
        """Wait for an identical in-flight primary job and reuse its result as a cache hit."""
        try:
            source_task = self._tasks.get(source_job_id)
            if source_task is not None and not source_task.done():
                try:
                    await asyncio.shield(source_task)
                except asyncio.CancelledError:
                    current_task = asyncio.current_task()
                    if current_task is not None and current_task.cancelling():
                        raise
                except Exception:
                    pass
            elif allocated:
                # The source may belong to another API process after restart.
                while True:
                    source_record = await _await_thread_write(
                        self.store.fetch_run, job_id=source_job_id
                    )
                    if source_record is None or self._is_terminal_value(source_record.status):
                        break
                    await asyncio.sleep(0.25)

            snapshot = self._snapshots.get(job_id)
            if snapshot is not None and snapshot.get("state") in (
                JobState.CANCELLED,
                JobState.CANCELLED.value,
                JobState.FAILED,
                JobState.FAILED.value,
            ):
                return

            fallback_key = self._cache_keys.get(job_id) or config.cache_key

            try:
                source_record = await _await_thread_write(
                    self.store.fetch_run, job_id=source_job_id
                )
            except Exception:
                source_record = None
            target_key = getattr(source_record, "cache_key", None) or fallback_key
            cache_record = (
                await self._reusable_capture(cache_key=target_key, owner=owner, ocr=ocr)
                if target_key
                else None
            )
            if cache_record is not None:
                await self._complete_as_cache_hit(
                    job_id=job_id,
                    cache_record=cache_record,
                    owner=owner,
                    tags=tags,
                )
                return

            # Fallback if primary in-flight job failed, cancelled, or was ineligible for cache reuse
            if snapshot is not None:
                snapshot["cache_source_job_id"] = None
            if allocated:
                await _await_thread_write(self.store.clear_capture_cache_source, job_id=job_id)
            await self._run_job(
                job_id=job_id, url=url, config=config, request=request, allocated=allocated
            )
        except asyncio.CancelledError:
            await self._finish_local_admission_error(job_id, JobState.CANCELLED, "cancelled")
            raise
        finally:
            try:
                await self.flush_events()
            finally:
                self._cache_keys.pop(job_id, None)

    async def create_job(
        self,
        request: JobCreateRequest,
        *,
        tags: list[str] | None = None,
        owner: str | None = None,
        idempotency_key: str | None = None,
    ) -> JobSnapshot:
        """Submit a new job (or reuse cache hit).

        ``tags`` are persisted on the underlying RunRecord so agents can scope
        follow-up queries (e.g. all jobs in dataset:2026-q1) via GET /jobs?tag=...
        """
        webhooks: _AdmissionWebhooks = ()
        if isinstance(request, JobSubmissionRequest):
            webhooks = tuple(
                sorted(
                    {
                        (hook.url, _webhook_events(hook.url, hook.events))
                        for hook in request.webhooks
                    }
                )
            )
            # Keep callback secrets out of queue messages, cache keys, capture
            # checkpoints, published manifests and any future replay.
            request = JobCreateRequest.model_validate(request.model_dump(exclude={"webhooks"}))
        if idempotency_key is not None:
            active_owner = current_owner()
            if owner is not None and owner != active_owner:
                raise ValueError("Capture owner does not match the active owner context")
            identity = _capture_admission(
                idempotency_key, "capture", request, tags=tags, webhooks=webhooks
            )

            async def submit() -> JobSnapshot:
                return await self._submit_job(
                    request,
                    tags=tags,
                    owner=active_owner,
                    stable_dispatch_id=uuid4().hex,
                    admission=identity,
                    webhooks=webhooks,
                )

            _, snapshot = await self._idempotent_admission(
                identity, owner=active_owner, submit=submit
            )
            return snapshot
        # Reserve capacity before the first await, including concurrent submissions
        # that are still checking the cache or committing their initial event.
        if self._shutdown or self._occupied_jobs() >= self._admission_limit:
            raise JobCapacityError("Capture queue unavailable, retry later")
        self._submitting += 1
        admission: asyncio.Task[JobSnapshot] | None = None
        try:
            admission = asyncio.create_task(
                self._submit_job(request, tags=tags, owner=owner, webhooks=webhooks)
            )
            self._admission_tasks.add(admission)
            # Cancellation reaches the child, whose admitted storage work drains
            # before it finishes. Shutdown also owns these pre-capture tasks.
            return await admission
        finally:
            if admission is not None:
                self._admission_tasks.discard(admission)
            self._submitting -= 1

    async def create_batch(
        self,
        request: BatchJobRequest,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Persist the whole ordered request before admitting any member capture."""
        identity = _capture_admission(idempotency_key, "batch", request)
        owner = current_owner()
        self.start_batch_dispatcher()

        async def admit() -> dict[str, Any]:
            receipt = await _await_thread_write(
                self.store.fetch_capture_admission,
                owner=owner,
                admission=identity,
            )
            if receipt is not None:
                batch_id = receipt.job_id
            else:
                if self._shutdown:
                    raise JobCapacityError("Batch queue unavailable, retry later")

                def prepare_items() -> list[dict[str, Any]]:
                    items = []
                    for url in request.urls:
                        try:
                            child = JobCreateRequest(
                                url=url,
                                profile_id=request.profile_id,
                                capture_mode=request.capture_mode,
                                reuse_cache=request.reuse_cache,
                                ocr_policy=request.ocr_policy,
                                tags=request.tags,
                                priority=request.priority,
                            )
                        except ValueError:
                            items.append(
                                {
                                    "url": url,
                                    "request": None,
                                    "error": "Invalid capture URL or options",
                                }
                            )
                        else:
                            items.append(
                                {
                                    "url": url,
                                    "request": child.model_dump(mode="json"),
                                    "error": None,
                                }
                            )
                    return items

                items = await _await_thread_write(prepare_items)
                try:
                    batch_id = await _await_thread_write(
                        self.store.reserve_batch,
                        owner=owner,
                        admission=identity,
                        request=request.model_dump(mode="json"),
                        items=items,
                        limit=self._admission_limit,
                        local_ocr_backend=_local_ocr_backend(),
                    )
                except DispatchCapacityError as exc:
                    raise JobCapacityError(str(exc)) from exc
            self._batch_wakeup.set()
            snapshot = await self.get_batch(batch_id)
            if snapshot is None:
                raise CaptureAdmissionGone("The original batch is no longer available")
            return snapshot

        task = asyncio.create_task(admit())
        self._admission_tasks.add(task)
        try:
            return await task
        finally:
            self._admission_tasks.discard(task)

    async def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        return await _await_thread_write(
            self.store.fetch_batch,
            batch_id=batch_id,
            owner=current_owner(),
        )

    async def cancel_batch(self, batch_id: str) -> dict[str, Any] | None:
        """Commit cancellation for pending slots and admitted children together."""
        job_ids = await _await_thread_write(
            self.store.cancel_batch,
            batch_id=batch_id,
            owner=current_owner(),
        )
        # The durable dispatch intent reaches workers in other processes too.
        # Wake local writers immediately, without waiting for provider cleanup.
        for job_id in job_ids:
            await self._stop_batch_child(job_id)
        self._batch_wakeup.set()
        self._dispatch_wakeup.set()
        return await self.get_batch(batch_id)

    def start_batch_dispatcher(self) -> None:
        """Recover pending member admissions independently of the HTTP caller."""
        if self._shutdown:
            return
        if self._batch_recovery_task is None or self._batch_recovery_task.done():
            self._batch_recovery_task = asyncio.create_task(
                self._batch_recovery_loop(),
                context=Context(),
            )

    async def _batch_recovery_loop(self) -> None:
        while not self._shutdown:
            self._batch_wakeup.clear()
            try:
                await self._recover_batch_cancellations()
                await self._recover_batch_members()
                await self._recover_local_dispatches()
            except Exception:
                # Storage and transport failures leave the persisted slot
                # pending. A transient outage must not discard the remainder.
                LOGGER.exception("Bulk captures await durable admission recovery")
            try:
                await asyncio.wait_for(self._batch_wakeup.wait(), timeout=1)
            except TimeoutError:
                pass

    async def _stop_batch_child(self, job_id: str) -> None:
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            if not task.cancelling():
                task.cancel()
            return
        from app.queue import _reconcile_idle_dispatch

        # A dead Redis worker can leave CAPTURING behind. Reconcile only after
        # its OS writer fence proves no capture is still publishing artifacts.
        # This works even when this API replica has no Redis connection.
        await _await_thread_write(
            _reconcile_idle_dispatch,
            store=self.store,
            job_id=job_id,
            delivery_error=None,
        )

    async def _recover_batch_cancellations(self) -> None:
        page_size = min(100, self._admission_limit)
        rows = await _await_thread_write(
            self.store.pending_batch_cancellations,
            limit=page_size,
            offset=self._batch_cancel_scan_offset,
        )
        if not rows:
            self._batch_cancel_scan_offset = 0
            return
        for row in rows:
            if self._shutdown:
                return
            self._batch_cancel_scan_offset += 1
            with queued_owner(row["owner"]):
                await self._stop_batch_child(row["job_id"])
        if len(rows) < page_size:
            self._batch_cancel_scan_offset = 0

    async def _recover_batch_members(self) -> None:
        if self._shutdown or self._occupied_jobs() >= self._admission_limit:
            return
        page_size = min(100, self._admission_limit)
        rows = await _await_thread_write(
            self.store.pending_batch_members,
            limit=page_size,
            offset=self._batch_scan_offset,
        )
        if not rows:
            self._batch_scan_offset = 0
            return
        for row in rows:
            if self._shutdown or self._occupied_jobs() >= self._admission_limit:
                return
            # Rotate past a busy peer fence or temporarily unavailable profile.
            # Removing successfully admitted rows can skip a later row in this
            # pass; the bounded scan wraps and visits it on the next pass.
            self._batch_scan_offset += 1
            self._submitting += 1
            lease = None
            try:
                batch_id, ordinal = row["batch_id"], row["ordinal"]
                lease = await _try_capture_lease(
                    self.store.db_path,
                    f"batch-admission:{batch_id}:{ordinal}",
                )
                if lease is None:
                    continue
                with queued_owner(row["owner"]):
                    # A peer may have admitted or cancelled this slot after our
                    # scan. Read it under the member fence before policy work.
                    parent = await self.get_batch(batch_id)
                    if parent is None or parent["cancel_requested"]:
                        continue
                    member = parent["items"][ordinal]
                    if member["admission_status"] != "pending":
                        continue
                    try:
                        request = JobCreateRequest.model_validate(row["request"])
                        await self._submit_job(
                            request,
                            tags=None,
                            owner=row["owner"],
                            stable_dispatch_id=row["job_id"],
                            batch_member=(batch_id, ordinal),
                        )
                    except JobCapacityError:
                        return
                    except ProfileError as exc:
                        if exc.code == "unavailable":
                            LOGGER.warning("Batch %s awaits profile storage recovery", batch_id)
                            continue
                        await _await_thread_write(
                            self.store.fail_batch_member,
                            batch_id=batch_id,
                            ordinal=ordinal,
                            owner=row["owner"],
                            error="Capture profile is unavailable",
                        )
                    except (ValueError, KeyError, CaptureAdmissionGone):
                        # Refused child options are terminal for this slot;
                        # retries cannot turn the same identity into new work.
                        await _await_thread_write(
                            self.store.fail_batch_member,
                            batch_id=batch_id,
                            ordinal=ordinal,
                            owner=row["owner"],
                            error="Capture URL, profile, or options are unavailable",
                        )
            finally:
                try:
                    if lease is not None:
                        release = lease.__exit__
                        await _await_thread_write(lambda: release(None, None, None))
                finally:
                    self._submitting -= 1
                    self._dispatch_wakeup.set()
        if len(rows) < page_size:
            self._batch_scan_offset = 0

    async def reprocess_job(
        self,
        source_job_id: str,
        request: JobReprocessRequest,
        *,
        owner: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Admit new OCR work over a terminal job's original browser evidence."""
        active_owner = current_owner()
        if owner is not None and owner != active_owner:
            raise KeyError(f"Run {source_job_id} not found")
        if idempotency_key is not None:
            identity = _capture_admission(
                idempotency_key,
                "reprocess",
                request,
                source_job_id=source_job_id,
            )

            async def submit() -> dict[str, Any]:
                return await self._reprocess_job(
                    source_job_id,
                    request,
                    owner=active_owner,
                    admission=identity,
                )

            receipt, snapshot = await self._idempotent_admission(
                identity, owner=active_owner, submit=submit
            )
            return {**receipt.result, "state": snapshot["state"]}
        if self._shutdown or self._occupied_jobs() >= self._admission_limit:
            raise JobCapacityError("Capture queue unavailable, retry later")
        self._submitting += 1
        admission = asyncio.create_task(
            self._reprocess_job(source_job_id, request, owner=active_owner)
        )
        self._admission_tasks.add(admission)
        try:
            return await admission
        finally:
            self._admission_tasks.discard(admission)
            self._submitting -= 1

    async def _idempotent_admission(
        self,
        identity: CaptureAdmission,
        *,
        owner: str | None,
        submit: Callable[[], Awaitable[Any]],
    ) -> tuple[CaptureAdmissionReceipt, JobSnapshot]:
        # Each waiter owns its task. Cancelling one disconnected request cannot
        # cancel another caller's admission or release its native writer fence.
        task = asyncio.create_task(self._admit_with_key(identity, owner=owner, submit=submit))
        self._admission_tasks.add(task)
        try:
            return await task
        finally:
            self._admission_tasks.discard(task)

    async def _admit_with_key(
        self,
        identity: CaptureAdmission,
        *,
        owner: str | None,
        submit: Callable[[], Awaitable[Any]],
    ) -> tuple[CaptureAdmissionReceipt, JobSnapshot]:
        scope = hashlib.sha256(
            json.dumps(
                [owner, identity.key_sha256],
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        lease = None
        while lease is None:
            lease = await _try_capture_lease(self.store.db_path, f"request-admission:{scope}")
            if lease is None:
                await asyncio.sleep(0.05)
        try:
            receipt = await _await_thread_write(
                self.store.fetch_capture_admission,
                owner=owner,
                admission=identity,
            )
            if receipt is None:
                # Existing receipts remain readable under full capacity or
                # changed configuration. Only genuinely new work is admitted.
                if self._shutdown or self._occupied_jobs() >= self._admission_limit:
                    raise JobCapacityError("Capture queue unavailable, retry later")
                self._submitting += 1
                try:
                    await submit()
                finally:
                    self._submitting -= 1
                receipt = await _await_thread_write(
                    self.store.fetch_capture_admission,
                    owner=owner,
                    admission=identity,
                )
                if receipt is None:
                    raise EventPersistenceError("Capture admission receipt is unavailable")
            await self.restore_job_history(receipt.job_id)
            snapshot = await _await_thread_write(self.get_snapshot, job_id=receipt.job_id)
            if snapshot is None:
                raise CaptureAdmissionGone("The original admission is no longer available")
            await self._resume_keyed_local_dispatch(receipt.job_id, owner, snapshot)
            return receipt, snapshot
        finally:
            release = lease.__exit__
            await _await_thread_write(lambda: release(None, None, None))

    async def _resume_keyed_local_dispatch(
        self,
        job_id: str,
        owner: str | None,
        snapshot: JobSnapshot,
    ) -> None:
        if self._shutdown or self._is_terminal_value(snapshot.get("state")):
            return
        running = self._tasks.get(job_id) or self._dispatch_tasks.get(job_id)
        if running is not None and not running.done():
            return
        if self._occupied_jobs() >= self._admission_limit:
            self._dispatch_wakeup.set()
            return
        # Reserve before the next await: retries for different saved jobs must
        # share this process's capacity, including while their writer is acquired.
        self._submitting += 1
        writer = None
        try:
            backend = await _await_thread_write(self.store.dispatch_backend, job_id=job_id)
            if backend != "local":
                # The durable Redis dispatcher owns delivery, including retries
                # after a lost acknowledgement. A replay never changes backend.
                return
            saved = await _await_thread_write(self.store.fetch_dispatch, job_id=job_id, owner=owner)
            if saved is None:
                raise CaptureAdmissionGone("The original capture request is no longer available")
            writer = await _try_capture_lease(self.store.db_path, job_id)
            if writer is not None and not self._shutdown:
                admitted_writer, writer = writer, None
                self._schedule_local_dispatch(job_id, owner, saved[0], saved[1], admitted_writer)
        finally:
            try:
                if writer is not None:
                    release = writer.__exit__
                    await _await_thread_write(lambda: release(None, None, None))
            finally:
                self._submitting -= 1
                self._dispatch_wakeup.set()

    async def _reprocess_job(
        self,
        source_job_id: str,
        overrides: JobReprocessRequest,
        *,
        owner: str | None,
        admission: CaptureAdmission | None = None,
    ) -> dict[str, Any]:
        job_id = uuid4().hex

        def prepare() -> tuple[
            JobCreateRequest, Settings, CaptureConfig, PreparedCaptureSourceAdmission
        ]:
            if (
                admission is not None
                and owner is not None
                and not owns_resource(
                    self.store,
                    f"job:{source_job_id}",
                    owner,
                )
            ):
                raise KeyError(f"Run {source_job_id} not found")
            resolved = self.store.resolve_capture_source(job_id=source_job_id, owner=owner)
            source = resolved.run
            checkpoint_job_id = resolved.checkpoint.job_id
            saved_identity = resolved.checkpoint.request_identity
            source_digest = resolved.checkpoint.descriptor_sha256
            capture = self.store.read_capture_source(
                job_id=checkpoint_job_id,
                owner=owner,
                request_identity=saved_identity,
            )
            if capture is None:
                raise ValueError("Saved capture source lost its durable checkpoint")
            options = dict(resolved.request)
            options.update(overrides.model_dump(exclude_none=True))
            options["reuse_cache"] = False
            options["tags"] = list(source.tags or [])
            if options.get("ocr_policy") is None:
                # Consult only the immutable source, never an edited result manifest.
                options["ocr_policy"] = _recorded_local_ocr(
                    capture.manifest.backend_id,
                    capture.manifest.selected_ocr_policy,
                    capture.manifest.requested_ocr_policy,
                )
            request = JobCreateRequest.model_validate(options)
            settings = settings_for_policy(global_settings, request.ocr_policy)
            if settings.ocr.local_engine and request.ocr_policy is None:
                # Dispatch must exactly match the prepared source identity, so
                # pin this server default before creating either durable record.
                request.ocr_policy = settings.ocr.backend
            config = _build_reprocess_config(request, settings)
            captured_profile = _saved_capture_profile(config=config, identity=saved_identity)
            identity = _capture_source_identity(
                config=config,
                settings=settings,
                request=request,
                captured_profile=captured_profile,
                reprocess_source_sha256=source_digest,
            )
            config.cache_seed = identity["capture_cache_seed"]
            config.cache_key = identity["capture_cache_key"]
            _validate_reprocess_tiles(capture=capture, config=config)
            prepared = self.store.prepare_capture_source_admission(
                job_id=job_id,
                source_job_id=source_job_id,
                owner=owner,
                request_identity=identity,
                limit=self._admission_limit,
                expected_source_reference_sha256=resolved.reference_sha256,
            )
            return request, settings, config, prepared

        try:
            request, settings, config, prepared = await _await_thread_write(prepare)
        except DispatchCapacityError as exc:
            raise JobCapacityError(str(exc)) from exc
        assert config.cache_key is not None
        result = {
            "original_job_id": source_job_id,
            "new_job_id": job_id,
            "url": request.url,
            "source_checkpoint_sha256": prepared.checkpoint.descriptor_sha256,
        }
        snapshot = await self._dispatch_capture(
            request,
            config,
            config.cache_key,
            settings,
            None,
            job_id=job_id,
            prepared_source=prepared,
            admission=admission,
            admission_result=result if admission is not None else None,
        )
        if self.dispatch_queue is None and admission is None:
            writer = await _try_capture_lease(self.store.db_path, job_id)
            if writer is not None:
                self._schedule_local_dispatch(
                    job_id,
                    owner,
                    request.model_dump(mode="json"),
                    config.cache_key,
                    writer,
                )
        return {**result, "state": snapshot["state"]}

    async def _submit_job(
        self,
        request: JobCreateRequest,
        *,
        tags: list[str] | None,
        owner: str | None,
        job_id: str | None = None,
        expected_cache_key: str | None = None,
        preallocated: bool = False,
        stable_dispatch_id: str | None = None,
        local_dispatch: bool = False,
        admission: CaptureAdmission | None = None,
        batch_member: tuple[str, int] | None = None,
        webhooks: _AdmissionWebhooks = (),
    ) -> JobSnapshot:
        def prepare() -> tuple[Settings, CaptureConfig, str, bool]:
            active_settings = settings_for_policy(global_settings, request.ocr_policy)
            saved_identity = (
                self.store.capture_source_identity(job_id=job_id, owner=owner)
                if preallocated and job_id is not None
                else None
            )
            capture_config = (
                _build_reprocess_config(request, active_settings)
                if saved_identity is not None
                and saved_identity.get("reprocess_source_sha256") is not None
                else _build_capture_config(request, active_settings)
            )
            captured_profile = (
                _saved_capture_profile(config=capture_config, identity=saved_identity)
                if saved_identity is not None
                else None
            )
            if saved_identity is None:
                bind_profile_snapshot(capture_config, active_settings.storage.profiles_root)
            current_identity = _capture_source_identity(
                config=capture_config,
                settings=active_settings,
                request=request,
                captured_profile=captured_profile,
                reprocess_source_sha256=(
                    saved_identity.get("reprocess_source_sha256")
                    if saved_identity is not None
                    else None
                ),
            )
            if saved_identity is not None and current_identity != saved_identity:
                raise ValueError(SOURCE_IDENTITY_CHANGED)
            capture_config.cache_seed = current_identity["capture_cache_seed"]
            cache_key = current_identity["capture_cache_key"]
            # The settings or the version of MDWB can change while a claimed capture
            # waits. It then runs like a new request; the stored request keeps every
            # choice of its client. A page that is already captured stays bound to
            # the settings it was captured with.
            if (
                expected_cache_key is not None
                and expected_cache_key != cache_key
                and (not preallocated or saved_identity is not None)
            ):
                raise ValueError("Capture cache key disagrees with the request configuration")
            return active_settings, capture_config, cache_key, saved_identity is not None

        # Profile hashing, policy files and cache manifests are blocking IO too.
        # Keep admission reserved until these workers finish even if callers cancel.
        active_settings, capture_config, cache_key, has_source = await _await_thread_write(prepare)
        if expected_cache_key is not None and expected_cache_key != cache_key:
            assert job_id is not None
            await _await_thread_write(
                self.store.upgrade_dispatch_cache_key,
                job_id=job_id,
                previous_key=expected_cache_key,
                current_key=cache_key,
            )
        capture_config.cache_key = cache_key
        if admission is not None or batch_member is not None:
            # A cache clone also needs an atomic receipt and durable request.
            # Its claimed worker performs the normal cache lookup afterwards.
            return await self._dispatch_capture(
                request,
                capture_config,
                cache_key,
                active_settings,
                tags,
                job_id=stable_dispatch_id,
                admission=admission,
                batch_member=batch_member,
                webhooks=webhooks,
            )
        # An interrupted job must finish the exact page it already captured.
        # A later cache entry or in-flight peer could contain a changed page.
        # Proving that focr's weights are unchanged means hashing gigabytes for
        # every request, so its captures reuse only their own tile receipts.
        reuse_cache = (
            request.reuse_cache and active_settings.ocr.backend != "focr" and not has_source
        )
        is_remote = self.dispatch_queue is not None and job_id is None
        cache_record = None
        # A matching capture may have completed between queue admission and
        # the worker's exclusive claim, including during a delivery outage.
        if reuse_cache:
            cache_record = await self._reusable_capture(
                cache_key=cache_key, owner=owner, ocr=active_settings.ocr
            )
        if (is_remote or stable_dispatch_id is not None) and cache_record is None:
            return await self._dispatch_capture(
                request,
                capture_config,
                cache_key,
                active_settings,
                tags,
                job_id=stable_dispatch_id,
                webhooks=webhooks,
            )
        local_options: dict[str, Any] | None = None
        inflight_job_id: str | None = None
        if job_id is None and (self.dispatch_queue is None or cache_record is not None):
            # Cache clones need their own accepted request too. The shared
            # artifact manifest describes the source capture, not this job's
            # scheduling choice. Keep immediate cache completion local while
            # retaining its durable request for recovery and later replay.
            if reuse_cache and cache_record is None:
                inflight_job_id = self._inflight_cache_source(cache_key, current_owner())
            job_id = stable_dispatch_id or uuid4().hex
            await self._dispatch_capture(
                request,
                capture_config,
                cache_key,
                active_settings,
                tags,
                job_id=job_id,
                backend="local",
                source_job_id=inflight_job_id,
                webhooks=webhooks,
            )
            saved = await _await_thread_write(
                self.store.fetch_dispatch, job_id=job_id, owner=current_owner()
            )
            assert saved is not None
            local_options = saved[0]
            request = JobCreateRequest.model_validate(local_options)
            local_dispatch = True
        elif preallocated and local_dispatch:
            reserved = await _await_thread_write(self.store.fetch_run, job_id=job_id)
            inflight_job_id = reserved.cache_source_job_id if reserved is not None else None
        if job_id is None:
            job_id = stable_dispatch_id or uuid4().hex
            if not owner or not await _await_thread_write(
                owns_resource, store=self.store, resource=f"job:{job_id}", owner=owner
            ):
                await _await_thread_write(
                    claim_resource, store=self.store, resource=f"job:{job_id}"
                )
        elif owner and not await _await_thread_write(
            owns_resource, store=self.store, resource=f"job:{job_id}", owner=owner
        ):
            await _await_thread_write(claim_resource, store=self.store, resource=f"job:{job_id}")
        self._job_owners[job_id] = current_owner()
        tags = tags if tags is not None else list(getattr(request, "tags", None) or [])
        snapshot = build_initial_snapshot(
            url=request.url,
            job_id=job_id,
            settings=active_settings,
            profile_id=capture_config.profile_id,
            owner=self._job_owners.get(job_id),
            cache_hit=False,
            capture_config=capture_config,
        )
        combined_tags: list[str] = []
        for raw_tag in [*(getattr(request, "tags", None) or []), *(tags or [])]:
            t = str(raw_tag).strip()
            if t and t not in combined_tags:
                combined_tags.append(t)
        snapshot["tags"] = list(combined_tags)
        if local_options is not None:
            snapshot["state"] = JobState.QUEUED
        if inflight_job_id is not None:
            snapshot["cache_source_job_id"] = inflight_job_id
        self._snapshots[job_id] = snapshot.copy()
        if job_id not in self._job_owners:
            self._job_owners[job_id] = current_owner()
        self._event_logs[job_id] = []
        self._event_sequences[job_id] = 0
        self._cache_keys[job_id] = cache_key

        def _stage_hook(stage: str, done: int | None = None, total: int | None = None) -> None:
            info: dict[str, Any] | None = None
            if done is not None or total is not None:
                info = {}
                if isinstance(done, int):
                    info["done"] = done
                if isinstance(total, int):
                    info["total"] = total
            self.report_stage(job_id, stage, info)

        capture_config.stage_callback = _stage_hook
        capture_config.preview_callback = lambda event, data: self.report_preview(
            job_id, event, data
        )
        if combined_tags:
            self._job_tags[job_id] = list(combined_tags)
            snapshot["tags"] = list(combined_tags)
        if preallocated or local_options is not None:
            self._resumable_jobs.add(job_id)
        if local_options is None:
            self._append_event_entry(
                job_id,
                {
                    "event": "snapshot",
                    "snapshot": self._snapshot_payload(job_id),
                    "data": {"local_admission": not preallocated},
                },
            )
        try:
            await self._publish_committed_job_events(job_id)
        except asyncio.CancelledError:
            if not preallocated and local_options is None:
                await self._finish_local_admission_error(
                    job_id, JobState.CANCELLED, "cancelled during job admission"
                )
            raise

        if self._shutdown:
            if preallocated or local_options is not None:
                # A service shutdown pauses a claimed durable capture. Its
                # saved request remains available to the next fenced worker.
                raise asyncio.CancelledError
            self._set_state(job_id, JobState.CANCELLED)
            await self.flush_events()
            return self._snapshot_payload(job_id)

        if cache_record:

            async def complete_cache() -> None:
                await self._complete_as_cache_hit(
                    job_id=job_id,
                    cache_record=cache_record,
                    owner=owner,
                    tags=list(combined_tags) if combined_tags else None,
                    immediate_admission=not preallocated and local_options is not None,
                )

            if preallocated:
                self._resumable_jobs.add(job_id)
                await complete_cache()
            else:
                await self._run_local_capture(job_id, complete_cache, durable_request=local_options)
            self._cache_keys.pop(job_id, None)
            await self.flush_events()
            return self._snapshot_payload(job_id)

        if (
            reuse_cache
            and (not preallocated or local_dispatch)
            and cache_key
            and getattr(self.store, "cache_ttl_hours", 24) > 0
        ):
            if inflight_job_id is None and local_options is None and not preallocated:
                inflight_job_id = self._inflight_cache_source(
                    cache_key, self._job_owners.get(job_id)
                )
            if inflight_job_id is not None:
                snapshot = self._snapshots[job_id]
                snapshot["cache_source_job_id"] = inflight_job_id
                self._snapshots[job_id] = snapshot.copy()

                async def follow_source() -> None:
                    await self._await_inflight_and_clone(
                        job_id=job_id,
                        source_job_id=inflight_job_id,
                        url=request.url,
                        config=capture_config,
                        request=request,
                        ocr=active_settings.ocr,
                        owner=owner,
                        tags=list(combined_tags) if combined_tags else None,
                        allocated=preallocated or local_options is not None,
                    )

                task = asyncio.create_task(
                    follow_source()
                    if preallocated
                    else self._run_local_capture(
                        job_id, follow_source, durable_request=local_options
                    )
                )
                self._tasks[job_id] = task
                task.add_done_callback(lambda completed: self._job_finished(job_id, completed))
                return self._snapshot_payload(job_id)

        async def run() -> None:
            await self._run_job(
                job_id=job_id,
                url=request.url,
                config=capture_config,
                request=request,
                allocated=preallocated or local_options is not None,
            )

        task = asyncio.create_task(
            run()
            if preallocated
            else self._run_local_capture(job_id, run, durable_request=local_options)
        )
        self._tasks[job_id] = task
        if preallocated or local_options is not None:
            self._resumable_jobs.add(job_id)
        task.add_done_callback(lambda completed: self._job_finished(job_id, completed))
        return self._snapshot_payload(job_id)

    def _inflight_cache_source(self, cache_key: str, owner: str | None) -> str | None:
        for job_id, task in list(self._tasks.items()):
            if (
                not task.done()
                and self._cache_keys.get(job_id) == cache_key
                and self._job_owners.get(job_id) == owner
                and not (self._snapshots.get(job_id) or {}).get("cache_source_job_id")
            ):
                return job_id
        return None

    async def _run_local_capture(
        self,
        job_id: str,
        operation: Callable[[], Awaitable[None]],
        *,
        durable_request: dict[str, Any] | None = None,
    ) -> None:
        """Own local writes until cleanup drains, including before run allocation.

        Recoverable local requests retain their local execution backend; Redis
        delivery is never used to recover them.
        """
        lease = None
        worker_holds_writer = job_id == self._worker_writer_job_id
        observer: asyncio.Task[None] | None = None
        operation_started = False
        task = asyncio.current_task()
        assert task is not None
        try:
            while lease is None and not worker_holds_writer:
                lease = await _try_capture_lease(self.store.db_path, job_id)
                if lease is None:
                    await asyncio.sleep(0.05)
            self._local_writers.add(job_id)
            if durable_request is not None:
                claimed = await _await_thread_write(
                    self.store.claim_dispatch,
                    job_id=job_id,
                    owner=current_owner(),
                    request=durable_request,
                    recover_interrupted=True,
                    expected_backend="local",
                )
                if not claimed:
                    await _await_thread_write(
                        self.store.recover_terminal_event, job_id=job_id, owner=current_owner()
                    )
                    self._snapshots.pop(job_id, None)
                    await _await_thread_write(self.get_snapshot, job_id=job_id)
                    if self._state_is(job_id, JobState.CANCELLED):
                        raise asyncio.CancelledError
                    return
                self._set_state(job_id, JobState.BROWSER_STARTING)
            read_reason = (
                self.store.dispatch_cancel_reason
                if durable_request is not None
                else self.store.local_cancel_reason
            )
            reason = await _await_thread_write(read_reason, job_id=job_id)
            if reason is not None:
                raise asyncio.CancelledError
            observer = asyncio.create_task(
                self._watch_dispatch_cancellation(job_id, task)
                if durable_request is not None
                else self._watch_local_cancellation(job_id, task)
            )
            operation_started = True
            await operation()
        except asyncio.CancelledError:
            if not operation_started:

                async def finish_admission() -> None:
                    nonlocal lease
                    if durable_request is not None:
                        reason = await asyncio.to_thread(self.store.dispatch_cancel_reason, job_id)
                        if reason is None:
                            return
                        if lease is None and not worker_holds_writer:
                            lease = await _try_capture_lease(self.store.db_path, job_id)
                            if lease is None:
                                # A peer claimed this reservation before our
                                # task started. Only that writer may finalize
                                # while its admitted native work drains.
                                return
                        await self._finish_local_admission_error(job_id, JobState.CANCELLED, reason)
                        return
                    await asyncio.to_thread(
                        self.store.request_local_cancel,
                        job_id=job_id,
                        owner=current_owner(),
                        reason="cancelled during job admission",
                    )
                    if lease is None and not worker_holds_writer:
                        lease = await _try_capture_lease(self.store.db_path, job_id)
                        if lease is None:
                            return
                    reason = await asyncio.to_thread(self.store.local_cancel_reason, job_id)
                    await self._finish_local_admission_error(
                        job_id, JobState.CANCELLED, reason or "cancelled during job admission"
                    )

                await _await_admitted_task(asyncio.create_task(finish_admission()))
            raise
        finally:

            async def release() -> None:
                try:
                    if observer is not None:
                        observer.cancel()
                        await asyncio.gather(observer, return_exceptions=True)
                    await self.flush_events()
                finally:
                    self._local_writers.discard(job_id)
                    self._cache_keys.pop(job_id, None)
                    if lease is not None:
                        await asyncio.to_thread(lease.__exit__, None, None, None)
                    self._resumable_jobs.discard(job_id)
                    self._dispatch_wakeup.set()

            await _await_admitted_task(asyncio.create_task(release()))

    async def _watch_local_cancellation(self, job_id: str, task: asyncio.Task[Any]) -> None:
        while not task.done():
            reason = await _await_thread_write(self.store.local_cancel_reason, job_id=job_id)
            if reason is not None:
                self._snapshots[job_id]["error"] = reason
                if not task.cancelling():
                    task.cancel()
                return
            await asyncio.sleep(0.25)

    def _job_finished(self, job_id: str, task: asyncio.Task[None]) -> None:
        # Keep the actual owner reachable until its outer cleanup releases the
        # writer fence. The pipeline's inner finally can finish before that.
        if self._tasks.get(job_id) is task:
            self._tasks.pop(job_id, None)
            self._cache_keys.pop(job_id, None)
            self._resumable_jobs.discard(job_id)
            self._timed_out_jobs.discard(job_id)
        self._dispatch_wakeup.set()
        self._batch_wakeup.set()
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                LOGGER.error("Capture job task failed: %s", error)

    async def _dispatch_capture(
        self,
        request: JobCreateRequest,
        config: CaptureConfig,
        cache_key: str,
        settings: Settings,
        tags: list[str] | None,
        *,
        job_id: str | None = None,
        backend: str | None = None,
        source_job_id: str | None = None,
        prepared_source: PreparedCaptureSourceAdmission | None = None,
        admission: CaptureAdmission | None = None,
        admission_result: dict[str, Any] | None = None,
        batch_member: tuple[str, int] | None = None,
        webhooks: _AdmissionWebhooks = (),
    ) -> JobSnapshot:
        job_id = job_id or uuid4().hex
        backend = backend or ("redis" if self.dispatch_queue is not None else "local")
        owner = current_owner()
        options = request.model_dump(mode="json")
        if settings.ocr.local_engine and prepared_source is None:
            options["ocr_policy"] = settings.ocr.backend
            options["long_side_px"] = config.long_side_px
        options["tags"] = list(dict.fromkeys([*request.tags, *(tags or [])]))
        snapshot = build_initial_snapshot(
            request.url,
            job_id=job_id,
            owner=owner,
            settings=settings,
            profile_id=config.profile_id,
            capture_config=config,
        )
        snapshot.update(
            state=JobState.QUEUED.value, tags=options["tags"], cache_source_job_id=source_job_id
        )
        try:
            await _await_thread_write(
                self.store.reserve_dispatch,
                job_id=job_id,
                owner=owner,
                request=options,
                cache_key=cache_key,
                snapshot=snapshot,
                limit=self._admission_limit,
                backend=backend,
                source_job_id=source_job_id,
                prepared_source=prepared_source,
                admission=admission,
                admission_result=(admission_result or {}) if admission is not None else None,
                batch_member=batch_member,
                batch_request=request.model_dump(mode="json") if batch_member is not None else None,
                webhooks=webhooks,
            )
        except DispatchCapacityError as exc:
            raise JobCapacityError(str(exc)) from exc
        except (ValueError, KeyError, CaptureAdmissionGone):
            raise
        except Exception as exc:
            raise EventPersistenceError("Capture admission journal is unavailable") from exc
        # SQLite owns admission. A transport interruption leaves the validated
        # request queued for the next dispatcher with the same Arq identity.
        if self.dispatch_queue is not None and backend == "redis":
            try:
                async with asyncio.timeout(2):
                    await self._enqueue_reserved(job_id, options, cache_key)
            except Exception:
                LOGGER.warning("Capture %s awaits Redis delivery", job_id, exc_info=True)
        self._dispatch_wakeup.set()
        return snapshot

    async def ensure_crawl_child(
        self, job_id: str, request: JobCreateRequest, *, owner: str | None = None
    ) -> JobSnapshot:
        """Admit a persisted child identity once and resume an interrupted local writer."""
        if self._shutdown or self._submitting >= self._admission_limit:
            raise JobCapacityError("Capture queue unavailable, retry later")
        if owner != current_owner():
            raise ValueError("Crawl child owner does not match the active owner context")
        self._submitting += 1
        admission = asyncio.create_task(self._ensure_crawl_child(job_id, request, owner=owner))
        self._admission_tasks.add(admission)
        try:
            return await admission
        finally:
            self._admission_tasks.discard(admission)
            self._submitting -= 1

    async def _ensure_crawl_child(
        self, job_id: str, request: JobCreateRequest, *, owner: str | None
    ) -> JobSnapshot:
        # Admission and execution use separate fences. Holding the execution
        # fence while enqueueing Redis would force a fast worker into a retry.
        lease = None
        while lease is None:
            lease = await _try_capture_lease(self.store.db_path, f"admission:{job_id}")
            if lease is None:
                await asyncio.sleep(0.05)
        writer = None
        try:
            record = await _await_thread_write(
                self.store.fetch_queued_run, job_id=job_id, owner=owner
            )
            saved = await _await_thread_write(self.store.fetch_dispatch, job_id=job_id, owner=owner)
            if record is not None:
                if (record.owner_key, record.url, record.profile_id) != (
                    owner,
                    request.url,
                    request.profile_id,
                ):
                    raise ValueError("Crawl child conflicts with the existing run")
                saved_priority = (
                    saved[0].get("priority", "normal") if saved is not None else "normal"
                )
                if saved_priority != request.priority:
                    raise ValueError("Crawl child priority conflicts with the existing run")
                saved_mode = (
                    saved[0].get("capture_mode", "screenshot")
                    if saved is not None
                    else "screenshot"
                )
                if saved_mode != request.capture_mode:
                    raise ValueError("Crawl child capture mode conflicts with the existing run")
                if saved is not None:
                    requested = request.model_dump(
                        mode="json", exclude={"reuse_cache", "tags", "priority"}
                    )
                    if any(
                        value is not None and saved[0].get(key) != value
                        for key, value in requested.items()
                    ):
                        raise ValueError("Crawl child options conflict with the existing run")
                await self.restore_job_history(job_id)
                snapshot = await _await_thread_write(self.get_snapshot, job_id=job_id)
                if snapshot is None:
                    raise ValueError("Crawl child ownership grant is missing")
                if self._is_terminal_value(snapshot.get("state")):
                    return snapshot
            else:
                if self._occupied_jobs() > self._admission_limit:
                    raise JobCapacityError("Capture queue unavailable, retry later")
                snapshot = await self._submit_job(
                    request, tags=None, owner=owner, stable_dispatch_id=job_id
                )
                if self._is_terminal_value(snapshot.get("state")):
                    return snapshot
                saved = await _await_thread_write(
                    self.store.fetch_dispatch, job_id=job_id, owner=owner
                )
            backend = await _await_thread_write(self.store.dispatch_backend, job_id=job_id)
            if self.dispatch_queue is not None and backend != "local":
                return snapshot
            running = self._tasks.get(job_id) or self._dispatch_tasks.get(job_id)
            if running is not None and not running.done():
                return snapshot
            if self._occupied_jobs() > self._admission_limit:
                raise JobCapacityError("Capture queue unavailable, retry later")
            if saved is None:
                raise RuntimeError("Unfinished crawl child has no durable request")
            writer = await _try_capture_lease(self.store.db_path, job_id)
            if writer is None:
                return snapshot
            saved_options, saved_key = saved
            self._schedule_local_dispatch(
                job_id, owner, saved_options, saved_key, writer, expected_backend=backend or "redis"
            )
            writer = None
            return snapshot
        finally:
            if writer is not None:
                await _await_thread_write(lambda: writer.__exit__(None, None, None))
            await _await_thread_write(lambda: lease.__exit__(None, None, None))

    async def _enqueue_reserved(self, job_id: str, options: dict[str, Any], cache_key: str) -> None:
        assert self.dispatch_queue is not None
        await self.dispatch_queue.enqueue(
            "capture",
            job_id=job_id,
            url=options["url"],
            request_options=options,
            cache_key=cache_key,
            priority=JobPriority[options.get("priority", "normal").upper()],
            existing_ok=True,
        )

    async def recover_dispatches(self) -> None:
        # Recovery serves every stored owner, never the identity of the HTTP
        # request that happened to invoke it. AUTH_CONTEXT otherwise overrides
        # queued_owner and can silently misroute cache/profile access.
        await _await_admitted_task(
            asyncio.create_task(self._recover_dispatches(), context=Context())
        )

    async def _recover_dispatches(self) -> None:
        await self._recover_local_dispatches()
        if self.dispatch_queue is None:
            return
        for _ in range(10):
            rows = await _await_thread_write(
                self.store.pending_dispatches,
                backend="redis",
                limit=100,
                offset=self._redis_scan_offset,
            )
            if not rows:
                self._redis_scan_offset = 0
                return
            for job_id, owner, options, cache_key in rows:
                if self._shutdown:
                    return
                self._redis_scan_offset += 1
                if await self.dispatch_queue.needs_redelivery(self.store, job_id):
                    with queued_owner(owner):
                        await self._enqueue_reserved(job_id, options, cache_key)
            if len(rows) < 100:
                self._redis_scan_offset = 0
                return

    def _schedule_local_dispatch(
        self,
        job_id: str,
        owner: str | None,
        options: dict[str, Any],
        cache_key: str,
        writer: Any,
        *,
        expected_backend: str = "local",
    ) -> None:
        execution_started = False

        async def execute() -> JobSnapshot:
            nonlocal execution_started
            execution_started = True
            try:
                with queued_owner(owner):
                    try:
                        return await self.run_queued_capture(
                            job_id,
                            JobCreateRequest.model_validate(options),
                            retry=True,
                            cache_key=cache_key,
                            recover_interrupted=True,
                            expected_backend=expected_backend,
                        )
                    except Exception as exc:
                        await _await_thread_write(
                            self.store.fail_dispatch_setup,
                            job_id=job_id,
                            owner=owner,
                            error=str(exc),
                        )
                        raise
            finally:
                await _await_thread_write(lambda: writer.__exit__(None, None, None))

        try:
            task = asyncio.create_task(execute(), context=Context())
        except BaseException:
            writer.__exit__(None, None, None)
            raise
        self._dispatch_tasks[job_id] = task
        self._resumable_jobs.add(job_id)
        self._admission_tasks.add(task)

        def observe(completed: asyncio.Task[JobSnapshot]) -> None:
            if not execution_started:
                writer.__exit__(None, None, None)
            if self._dispatch_tasks.get(job_id) is completed:
                self._dispatch_tasks.pop(job_id, None)
            self._admission_tasks.discard(completed)
            self._resumable_jobs.discard(job_id)
            self._dispatch_wakeup.set()
            self._batch_wakeup.set()
            if not completed.cancelled() and completed.exception() is not None:
                LOGGER.error("Durable local capture %s failed: %s", job_id, completed.exception())

        task.add_done_callback(observe)

    async def _recover_local_dispatches(self) -> None:
        async with self._local_recovery_lock:
            if self._shutdown or self._submitting:
                return
            page_size = min(100, self._admission_limit)
            # Retain the scan position across bounded passes. A page of live
            # peer writers must not hide later queued captures indefinitely.
            for _ in range(10):
                if self._shutdown or self._occupied_jobs() >= self._admission_limit:
                    return
                rows = await _await_thread_write(
                    self.store.pending_dispatches,
                    backend="local",
                    limit=page_size,
                    offset=self._local_scan_offset,
                )
                if not rows:
                    self._local_scan_offset = 0
                    return
                for job_id, owner, options, cache_key in rows:
                    if self._shutdown or self._occupied_jobs() >= self._admission_limit:
                        return
                    self._local_scan_offset += 1
                    if job_id in self._tasks or job_id in self._dispatch_tasks:
                        continue
                    writer = await _try_capture_lease(self.store.db_path, job_id)
                    if writer is None:
                        continue
                    self._schedule_local_dispatch(job_id, owner, options, cache_key, writer)
                if len(rows) < page_size:
                    self._local_scan_offset = 0
                    return

    async def _local_recovery_loop(self) -> None:
        while not self._shutdown:
            try:
                await self._recover_local_dispatches()
            except Exception:
                LOGGER.exception("Local captures await recovery")
            self._dispatch_wakeup.clear()
            try:
                await asyncio.wait_for(self._dispatch_wakeup.wait(), timeout=1)
            except TimeoutError:
                pass

    async def run_queued_capture(
        self,
        job_id: str,
        request: JobCreateRequest,
        *,
        retry: bool,
        cache_key: str | None,
        recover_interrupted: bool = False,
        expected_backend: str = "redis",
    ) -> JobSnapshot:
        """Run a claimed Arq capture and wait for its durable terminal result."""
        owner = current_owner()
        record = await asyncio.to_thread(self.store.fetch_queued_run, job_id, owner=owner)
        preallocated = False
        if record is not None:
            if (record.owner_key, record.url, record.profile_id) != (
                owner,
                request.url,
                request.profile_id,
            ):
                raise ValueError("Queued capture conflicts with the existing run")
            preallocated = await _await_thread_write(
                self.store.claim_dispatch,
                job_id=job_id,
                owner=owner,
                request=request.model_dump(mode="json"),
                expected_backend=expected_backend,
                # The worker holds the per-capture writer lock. A reconstructed
                # Redis queue starts at try 1 even for an interrupted SQLite run.
                recover_interrupted=recover_interrupted,
            )
        if preallocated:
            claimed = await asyncio.to_thread(self.store.fetch_run, job_id)
            cache_key = claimed.cache_key if claimed else cache_key
        if record is not None and not preallocated:
            has_dispatch = await asyncio.to_thread(self.store.has_dispatch, job_id)
            if not retry and not has_dispatch:
                raise ValueError("Run ID has already been used")
            await self.restore_job_history(job_id)
            previous = await asyncio.to_thread(self.get_snapshot, job_id)
            if previous is None:
                raise ValueError("Queued capture owner grant is missing")
            if self._is_terminal_value(previous.get("state")):
                stored_options = (previous.get("manifest") or {}).get("request_options")
                # claim_dispatch already validated the exact reserved request.
                # A shared manifest can spell the same viewport differently
                # (e.g. an explicit default). Only legacy deliveries need it.
                if not has_dispatch and isinstance(stored_options, dict):
                    saved = JobCreateRequest.model_validate(stored_options)
                    flags = {"reuse_cache", "tags"}
                    if saved.model_dump(exclude=flags) != request.model_dump(exclude=flags):
                        raise ValueError("Queued capture options conflict with the terminal run")
                return previous
            # Redis delivery identity cannot fence a worker still writing the
            # original artifacts. Leave the active run for explicit recovery.
            raise RuntimeError("Cannot resume an unfinished capture without an exclusive claim")

        if retry and not preallocated:
            raise RuntimeError("Cannot confirm the previous capture's allocation")
        try:
            await self._submit_job(
                request,
                job_id=job_id,
                owner=owner,
                tags=None,
                expected_cache_key=cache_key,
                preallocated=preallocated,
                local_dispatch=expected_backend == "local",
            )
        except Exception as exc:
            if preallocated:
                # Claim recovery may have allocated a fresh output directory
                # before settings validation refused execution. Keep the saved
                # evidence inspectable without authorizing OCR or navigation.
                await self._restore_source_artifacts(job_id)
                await _await_thread_write(
                    self.store.fail_dispatch_setup, job_id=job_id, owner=owner, error=str(exc)
                )
            raise
        task = self._tasks.get(job_id)
        if task is not None:
            if preallocated:
                # Redis abort is a wake-up optimization. Durable cancellation
                # must still stop a capture after a lost abort or Redis outage.
                async with asyncio.TaskGroup() as group:
                    monitor = group.create_task(self._watch_dispatch_cancellation(job_id, task))
                    try:
                        await task
                    finally:
                        monitor.cancel()
            else:
                await task
        return self._snapshot_payload(job_id)

    async def _watch_dispatch_cancellation(self, job_id: str, task: asyncio.Task[None]) -> None:
        while not task.done():
            reason = await _await_thread_write(self.store.dispatch_cancel_reason, job_id=job_id)
            if reason is not None:
                snapshot = self._snapshots.get(job_id)
                if snapshot is not None:
                    snapshot["error"] = reason
                if not task.cancelling():
                    task.cancel()
                return
            await asyncio.sleep(0.25)

    async def replay_job(
        self,
        manifest: Mapping[str, Any],
        *,
        owner: str | None = None,
    ) -> JobSnapshot:
        """Re-enqueue a job based on a stored manifest payload."""

        if not isinstance(manifest, Mapping):
            msg = "Manifest payload must be an object"
            raise ValueError(msg)

        # Validate required URL field
        url = manifest.get("url")
        if not isinstance(url, str) or not url.strip():
            msg = "Manifest is missing a valid 'url'"
            raise ValueError(msg)

        # Validate URL format
        try:
            parsed = urlparse(url)
        except Exception as exc:
            msg = f"Manifest URL '{url}' is malformed: {exc}"
            raise ValueError(msg) from exc

        if not parsed.scheme or not parsed.netloc:
            msg = f"Manifest URL '{url}' is not a valid URL"
            raise ValueError(msg)

        # Validate environment metadata if present
        environment = manifest.get("environment")
        if environment is not None and not isinstance(environment, Mapping):
            msg = "Manifest environment field must be an object"
            raise ValueError(msg)

        del owner  # Journal owner is current_owner(); kept for older callers.
        snapshot = await self.create_job(request_from_manifest(manifest))
        metadata = _build_replay_metadata(manifest)
        if metadata:
            # Redis admission persists ownership without populating this
            # process's live snapshot. Restore it before journaling provenance.
            await self.restore_job_history(snapshot["id"])
            self._record_custom_event(snapshot["id"], "replay_request", metadata)
            await self.flush_events()
        return snapshot

    def get_snapshot(self, job_id: str) -> JobSnapshot | None:
        owner = current_owner()
        if owner is not None and not owns_resource(self.store, f"job:{job_id}", owner):
            return None
        try:
            return self._snapshot_payload(job_id)
        except KeyError:
            record = self.store.fetch_run(job_id)
            if record is None:
                admission = self.store.read_local_admission(job_id=job_id, owner=owner)
                if admission is not None:
                    self._snapshots[job_id] = cast(JobSnapshot, admission)
                    self._job_owners[job_id] = owner
                    return self._snapshot_payload(job_id)
                # Allocation may have committed between the two reads.
                record = self.store.fetch_run(job_id)
                if record is None:
                    return None
            snapshot: JobSnapshot = {
                "id": record.id,
                "url": record.url,
                "state": record.status,
                "profile_id": record.profile_id,
                "tags": list(record.tags or []),
                "manifest_path": record.manifest_path,
                "cache_hit": bool(record.cache_hit),
                "cache_source_job_id": record.cache_source_job_id,
                "seam_marker_count": record.seam_marker_count,
                "seam_hash_count": record.seam_hash_count,
                "progress": {
                    "done": record.tiles_total or 0 if record.status == "DONE" else 0,
                    "total": record.tiles_total or 0,
                },
            }
            try:
                snapshot["manifest"] = self.store.read_manifest(job_id)
                snapshot["artifacts"] = self.store.read_artifacts(job_id)
            except FileNotFoundError:
                pass
            self._snapshots[job_id] = snapshot
            self._job_owners[job_id] = record.owner_key
            events = self.store.read_job_events(
                job_id, owner=record.owner_key, limit=_EVENT_HISTORY_LIMIT
            )
            self._event_logs[job_id] = events
            if events:
                self._event_sequences[job_id] = events[-1]["sequence"] + 1
                latest_snapshot = next(
                    (entry.get("snapshot") for entry in reversed(events) if entry.get("snapshot")),
                    None,
                )
                if (
                    latest_snapshot
                    and record.status not in {"DONE", "FAILED", "CANCELLED"}
                    and latest_snapshot.get("state") in {"FAILED", "CANCELLED"}
                ):
                    # An acknowledged cancellation/failure must not resurrect as
                    # CAPTURING if the process exited before its final run write.
                    snapshot.update(latest_snapshot)
            return self._snapshot_payload(job_id)

    async def restore_global_history(self) -> None:
        await self.read_global_history()

    async def read_global_history(self) -> tuple[str, int, list[dict[str, Any]]]:
        # Readers replay the committed prefix; waiting for the writer here
        # couples every poll/subscription to unrelated queued events. Publication
        # still happens only after append_job_event commits in _write_events.
        self.check_event_journal()
        owner = current_owner()
        try:
            epoch, sequence, entries = await asyncio.to_thread(
                self.store.read_global_events, owner=owner, limit=_EVENT_HISTORY_LIMIT
            )
        except Exception as exc:
            raise EventPersistenceError("Event journal is unavailable") from exc
        self.check_event_journal()
        if sequence >= self._global_sequences.get(owner, 0):
            self._global_epochs[owner] = epoch
            self._global_sequences[owner] = sequence
            self._global_logs[owner] = entries
        return epoch, sequence, entries

    async def restore_job_history(self, job_id: str) -> list[dict[str, Any]]:
        self.check_event_journal()
        owner = current_owner()
        if job_id not in self._tasks:
            try:
                recovered = await _await_thread_write(
                    self.store.recover_terminal_event, job_id=job_id, owner=owner
                )
            except Exception as exc:
                raise EventPersistenceError("Event journal is unavailable") from exc
            if recovered is not None:
                self._snapshots[job_id] = cast(JobSnapshot, recovered["snapshot"].copy())
                self._job_owners[job_id] = owner
                await self._publish_event(job_id, owner, recovered)
        try:
            events = await asyncio.to_thread(
                self.store.read_job_events, job_id, owner=owner, limit=_EVENT_HISTORY_LIMIT
            )
        except Exception as exc:
            raise EventPersistenceError("Event journal is unavailable") from exc
        self.check_event_journal()
        if events and events[-1]["sequence"] + 1 >= self._event_sequences.get(job_id, 0):
            self._event_logs[job_id] = events
            self._event_sequences[job_id] = events[-1]["sequence"] + 1
            if job_id not in self._tasks:
                latest = next(
                    (entry.get("snapshot") for entry in reversed(events) if entry.get("snapshot")),
                    None,
                )
                if latest is not None:
                    record = await asyncio.to_thread(self.store.fetch_run, job_id)
                    if record is not None:
                        self._snapshots[job_id] = cast(JobSnapshot, latest.copy())
                        self._snapshots[job_id]["cache_hit"] = bool(record.cache_hit)
                        self._snapshots[job_id]["cache_source_job_id"] = record.cache_source_job_id
                        self._snapshots[job_id]["seam_marker_count"] = record.seam_marker_count
                        self._snapshots[job_id]["seam_hash_count"] = record.seam_hash_count
                        self._job_owners[job_id] = record.owner_key
                        if self._is_terminal_value(record.status) and not (
                            latest.get("manifest") or {}
                        ).get("source_checkpoint_sha256"):
                            # A frozen-source job can be cancelled while still
                            # queued. Its writer never starts, but admission
                            # already owns complete evidence for inspection.
                            await self._restore_source_artifacts(job_id)
                    else:
                        # A marked local admission remains readable before its
                        # first allocation. Once allocated, missing metadata
                        # stays missing even though its journal is retained.
                        admission = await asyncio.to_thread(
                            self.store.read_local_admission, job_id=job_id, owner=owner
                        )
                        if admission is not None:
                            self._snapshots[job_id] = cast(JobSnapshot, admission)
                            self._job_owners[job_id] = owner
        return events

    async def flush_events(self) -> None:
        """Wait for admitted events, including repeated cancellation, to commit."""
        cancelled = False
        while self._event_writer is not None:
            writer = self._event_writer
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                cancelled = True
                if not writer.done():
                    continue
            except Exception as exc:
                raise EventPersistenceError("Event journal is unavailable") from exc
            if writer is self._event_writer:
                break
        if self._event_error is not None:
            raise EventPersistenceError("Event journal is unavailable") from self._event_error
        if cancelled:
            raise asyncio.CancelledError

    def check_event_journal(self) -> None:
        if self._event_error is not None:
            raise EventPersistenceError("Event journal is unavailable") from self._event_error

    def subscribe_all(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_SUBSCRIBER_BACKLOG)
        self._global_subscribers[queue] = current_owner()
        return queue

    def unsubscribe_all(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._global_subscribers.pop(queue, None)

    def global_cursor(self) -> str:
        owner = current_owner()
        epoch = self._global_epochs.setdefault(owner, uuid4().hex)
        return f"{epoch}:{self._global_sequences.get(owner, 0) - 1}"

    def get_global_events(self, *, after: str) -> list[dict[str, Any]]:
        self.check_event_journal()
        owner = current_owner()
        return self.global_events_after(
            after,
            self._global_epochs.get(owner),
            self._global_sequences.get(owner, 0),
            self._global_logs.get(owner, []),
        )

    @staticmethod
    def global_events_after(
        after: str, current_epoch: str | None, next_sequence: int, events: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        try:
            epoch, raw_sequence = after.split(":")
            if (
                len(raw_sequence) > 20
                or not re.fullmatch(r"[0-9a-f]{32}", epoch)
                or not re.fullmatch(r"-1|[0-9]+", raw_sequence)
            ):
                raise ValueError
            sequence = int(raw_sequence)
        except ValueError as exc:
            raise ValueError("Invalid global event cursor") from exc
        last = next_sequence - 1
        first = int(events[0]["cursor"].split(":")[1]) if events else None
        if (
            epoch != current_epoch
            or sequence > last
            or (first is not None and sequence < first - 1)
        ):
            raise GlobalEventHistoryGap(
                after, events[0]["cursor"] if events else None, f"{current_epoch}:{last}"
            )
        return [event.copy() for event in events if int(event["cursor"].split(":")[1]) > sequence]

    def subscribe_global_events(
        self, *, after: str | None = None
    ) -> tuple[list[dict[str, Any]], asyncio.Queue[dict[str, Any]], str]:
        backlog = self.get_global_events(after=after) if after is not None else []
        cursor = after if after is not None else self.global_cursor()
        return backlog, self.subscribe_all(), cursor

    def _ensure_job_exists(self, job_id: str) -> None:
        if job_id in self._snapshots:
            return
        try:
            record = self.store.fetch_run(job_id)
        except Exception:
            record = None
        if record is None:
            raise KeyError(f"Job {job_id} not found")

    async def add_tag(self, job_id: str, tag: str) -> None:
        """Append a tag to the in-memory + persisted run record."""
        await self.add_tags(job_id, [tag])

    async def add_tags(self, job_id: str, tags: list[str]) -> list[str]:
        """Append normalized tags, committing before publishing their snapshot."""
        return await _await_admitted_task(asyncio.create_task(self._mutate_tags(job_id, add=tags)))

    async def remove_tag(self, job_id: str, tag: str) -> list[str]:
        """Remove a tag. Returns the new (deduped) tag set.

        No-op if the tag isn't present. Persists via store.set_tags.
        """
        return await _await_admitted_task(
            asyncio.create_task(self._mutate_tags(job_id, remove=tag))
        )

    async def _mutate_tags(
        self, job_id: str, *, add: Sequence[str] = (), remove: str | None = None
    ) -> list[str]:
        # Serialize hydration too: concurrent cold reads must not overwrite a
        # snapshot whose tags were just committed by another request.
        async with self._tag_locks.setdefault(job_id, asyncio.Lock()):
            snapshot = await asyncio.to_thread(self.get_snapshot, job_id)
            if snapshot is None:
                self._tag_locks.pop(job_id, None)
                raise KeyError(f"Job {job_id} not found")
            current = list(snapshot.get("tags") or [])
            for tag in add:
                tag = str(tag).strip()
                if tag and tag not in current:
                    current.append(tag)
            if remove is not None:
                current = [tag for tag in current if tag != remove]
            if current == list(snapshot.get("tags") or []):
                return current
            await _await_thread_write(self.store.set_tags, job_id=job_id, tags=current)
            self._job_tags[job_id] = list(current)
            self._snapshots[job_id]["tags"] = list(current)
            self._broadcast(job_id)
            await self.flush_events()
            return current

    async def cancel_job(self, job_id: str, *, reason: str = "cancelled by user") -> bool:
        """Acknowledge cancellation durably without waiting for capture cleanup.

        Tasks, queues, and broadcasts belong to this event loop. Only Store
        operations run in threads; the runner drains its admitted writes before
        persisting its terminal status.
        """
        backend = await asyncio.to_thread(self.store.dispatch_backend, job_id)
        if backend is not None:
            await self.restore_job_history(job_id)
            snapshot = await asyncio.to_thread(self.get_snapshot, job_id)
            if snapshot is None or self._is_terminal_value(snapshot.get("state")):
                return False
            accepted = await _await_thread_write(
                self.store.request_dispatch_cancel,
                job_id=job_id,
                owner=current_owner(),
                reason=reason,
            )
            await self.restore_job_history(job_id)
            if not accepted or self._is_terminal(job_id):
                return accepted
            local_task = self._tasks.get(job_id)
            if local_task is not None and not local_task.done():
                if not local_task.cancelling():
                    local_task.cancel()
            else:
                from app.queue import _reconcile_idle_dispatch

                # A crashed worker can leave a long-lived Redis lease. The
                # writer fence proves its artifact writes have actually stopped.
                await _await_thread_write(
                    _reconcile_idle_dispatch,
                    store=self.store,
                    job_id=job_id,
                    delivery_error=None,
                )
            if self.dispatch_queue is not None and backend == "redis":
                try:
                    async with asyncio.timeout(1):
                        await self.dispatch_queue.cancel_job(job_id)
                except Exception:
                    LOGGER.warning(
                        "Capture %s will observe its durable cancellation without Redis abort",
                        job_id,
                        exc_info=True,
                    )
            await self.restore_job_history(job_id)
            return True
        accepted = await _await_thread_write(
            self.store.request_local_cancel, job_id=job_id, owner=current_owner(), reason=reason
        )
        task = self._tasks.get(job_id)
        if accepted and job_id in self._local_writers and task is not None and not task.done():
            if not task.cancelling():
                task.cancel()
        elif job_id not in self._local_writers:
            lease = await _try_capture_lease(self.store.db_path, job_id)
            if lease is not None:
                try:
                    await _await_thread_write(
                        self.store.reconcile_local_cancel, job_id=job_id, owner=current_owner()
                    )
                finally:
                    await _await_thread_write(lambda: lease.__exit__(None, None, None))
        await self.restore_job_history(job_id)
        return accepted

    async def wait_for_job_cleanup(self, job_id: str, *, timeout_s: float = 5.0) -> None:
        """Drain this manager's capture and writer owners after cancellation.

        This does not wait for a separate worker process. Its cancellation is
        durable and can be followed through the persisted job event stream.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_s)

        async def drain() -> None:
            while True:
                # A durable owner exists before its inner capture and remains
                # live until its finally releases the writer fence. Re-scan
                # both registries across handoffs without extending the budget.
                tasks = {
                    task
                    for task in (self._tasks.get(job_id), self._dispatch_tasks.get(job_id))
                    if task is not None and not task.done()
                }
                if not tasks:
                    return
                _, pending = await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
                if pending:
                    raise TimeoutError(f"Capture job {job_id} is still cleaning up")

        await _await_admitted_task(asyncio.create_task(drain()))

    def remove_job_state(self, job_id: str) -> bool:
        """Remove in-memory snapshot and event state for a deleted job."""
        existed = job_id in self._snapshots
        self._snapshots.pop(job_id, None)
        self._event_logs.pop(job_id, None)
        self._subscribers.pop(job_id, None)
        self._job_tags.pop(job_id, None)
        self._tag_locks.pop(job_id, None)
        self._job_owners.pop(job_id, None)
        self._webhooks.pop(job_id, None)
        self._pending_webhooks.pop(job_id, None)
        return existed

    def batch_status(self, job_ids: list[str]) -> list[dict[str, Any]]:
        """Return a compact status record for each id (avoids N HTTP round-trips)."""
        out: list[dict[str, Any]] = []
        for jid in job_ids:
            snap = self.get_snapshot(jid) or {}
            out.append(
                {
                    "job_id": jid,
                    "state": str(snap.get("state", "UNKNOWN")),
                    "cache_hit": bool(snap.get("cache_hit")),
                    "url": str(snap.get("url") or ""),
                    "progress": snap.get("progress"),
                    "error": snap.get("error"),
                    "tags": list(snap.get("tags") or []),
                }
            )
        return out

    def list_jobs(
        self,
        *,
        state: str | None = None,
        profile_id: str | None = None,
        owner: str | None = None,
        enforce_owner: bool = False,
        url_contains: str | None = None,
        cache_hit: bool | None = None,
        tag: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """List jobs from the store with optional filters.

        Returns (items, total_before_pagination). Each item is a flat dict
        ready to be wrapped in JobListItem.
        """
        try:
            rows, total = self.store.list_runs(
                state=state,
                profile_id=profile_id,
                owner=owner,
                enforce_owner=enforce_owner,
                url_contains=url_contains,
                cache_hit=cache_hit,
                tag=tag,
                limit=limit,
                offset=offset,
            )
        except TypeError:
            rows, total = self.store.list_runs(
                state=state,
                profile_id=profile_id,
                url_contains=url_contains,
                cache_hit=cache_hit,
                tag=tag,
                limit=limit,
                offset=offset,
            )
        errors = self.store.run_errors([r.id for r in rows if r.status in {"FAILED", "CANCELLED"}])
        items: list[dict[str, Any]] = []
        for r in rows:
            is_cache_hit = bool(getattr(r, "cache_hit", False))
            items.append(
                {
                    "id": r.id,
                    "url": r.url,
                    "state": r.status or "PENDING",
                    "created_at": r.started_at.isoformat() if r.started_at else None,
                    "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                    "cache_hit": is_cache_hit,
                    "cache_source_job_id": getattr(r, "cache_source_job_id", None),
                    "profile_id": r.profile_id,
                    "tags": list(r.tags or []),
                    "error": errors.get(r.id),
                    "manifest_path": r.manifest_path,
                    "embedding_model": getattr(r, "embedding_model", None),
                    "embedding_dim": getattr(r, "embedding_dim", None),
                }
            )
        return items, total

    def get_structured_result(self, job_id: str) -> dict[str, Any]:
        """Return a parsed view of the job's Markdown for agent consumption.

        Splits the stitched Markdown into a heading + body hierarchy (sections)
        and merges DOM/OCR links into a single normalized list. Falls back to a
        minimal payload if the artifacts have been pruned.
        """
        snap = self.get_snapshot(job_id)
        if snap is None:
            raise KeyError(f"Job {job_id} not found")
        manifest = snap.get("manifest") or {}
        markdown_sha256 = None
        try:
            markdown = self.store.read_markdown(job_id)
            markdown_sha256 = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        except Exception:
            markdown = ""
        source = source_identity(snap.get("url") or "", manifest)
        if not manifest.get("source_metadata") and hasattr(self.store, "resolve_artifact"):
            # Historical captures can still supply their original DOM. Do not mutate their manifest.
            try:
                dom = self.store.resolve_artifact(job_id, "artifact/dom.html").read_bytes()
                source = retained_source_metadata(parse_dom_snapshot(dom), dom, source)
            except (FileNotFoundError, KeyError, OSError):
                pass
        document_url = source.get("document_url") or source.get("requested_url") or ""
        sections = _parse_markdown_sections(markdown, navigation_base=document_url)
        if not any(section["outbound_links"] for section in sections):
            try:
                _add_observed_links(sections, self.store.read_dom_overlay(job_id), document_url)
            except Exception as exc:
                LOGGER.warning("Could not place the links of %s in its sections: %s", job_id, exc)
        links_raw: list[dict[str, Any]] = []
        try:
            links_payload = self.store.read_links(job_id)
        except Exception:
            links_payload = None
        if isinstance(links_payload, (dict, list)):
            anchors = (
                links_payload.get("anchors") or []
                if isinstance(links_payload, dict)
                else links_payload
            )
            for entry in anchors:
                if not isinstance(entry, dict):
                    continue
                links_raw.append(
                    {
                        "href": entry.get("href") or "",
                        "text": entry.get("text"),
                        "title": entry.get("title"),
                        "source": entry.get("source") or "dom",
                        "delta": entry.get("delta"),
                        **({"pdf_pages": entry["pdf_pages"]} if entry.get("pdf_pages") else {}),
                    }
                )
        if not links_raw:
            # Fallback: parse links from the markdown
            for href in _extract_markdown_links(markdown):
                links_raw.append(
                    {"href": href, "text": None, "title": None, "source": "ocr", "delta": None}
                )
        state = snap.get("state") or "UNKNOWN"
        if isinstance(state, JobState):
            state = state.value
        return {
            "job_id": job_id,
            "url": snap.get("url") or (manifest.get("url") if isinstance(manifest, dict) else ""),
            "state": str(state),
            "word_count": len(markdown.split()) if markdown else 0,
            "char_count": len(markdown) if markdown else 0,
            "markdown_sha256": markdown_sha256,
            "source_metadata": source,
            "sections": sections,
            "links": links_raw[:200],  # cap so agent calls stay cheap
            "total_links": len(links_raw),
            "cache_hit": bool(snap.get("cache_hit")),
            "profile_id": snap.get("profile_id"),
        }

    def subscribe(self, job_id: str) -> asyncio.Queue[JobSnapshot]:
        if job_id not in self._snapshots:
            raise KeyError(f"Job {job_id} not found")
        queue: asyncio.Queue[JobSnapshot] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAXSIZE)
        _put_bounded(queue, self._snapshot_payload(job_id))
        self._subscribers.setdefault(job_id, []).append(queue)
        return queue

    def unsubscribe(self, job_id: str, queue: asyncio.Queue[JobSnapshot]) -> None:
        subscribers = self._subscribers.get(job_id)
        if not subscribers:
            return
        if queue in subscribers:
            subscribers.remove(queue)
        if not subscribers:
            self._subscribers.pop(job_id, None)

    def subscribe_events(
        self,
        job_id: str,
        *,
        since: datetime | None = None,
        min_sequence: int | None = None,
    ) -> tuple[list[dict[str, Any]], asyncio.Queue[dict[str, Any]]]:
        # No await separates reading history and registering, so broadcasts
        # cannot race this subscription on the manager's event loop.
        backlog = self.get_events(job_id, since=since, min_sequence=min_sequence)
        return backlog, self.subscribe_live_job_events(job_id)

    def subscribe_live_job_events(self, job_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAXSIZE)
        self._event_subscribers.setdefault(job_id, []).append(queue)
        return queue

    def unsubscribe_events(self, job_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subscribers = self._event_subscribers.get(job_id)
        if not subscribers:
            return
        if queue in subscribers:
            subscribers.remove(queue)
        if not subscribers:
            self._event_subscribers.pop(job_id, None)

    def subscribe_global(self) -> asyncio.Queue[dict[str, Any]]:
        """Owner-scoped journal subscription. Thin alias of ``subscribe_all``."""
        return self.subscribe_all()

    def unsubscribe_global(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self.unsubscribe_all(queue)

    def start_watchdog(self) -> None:
        """Start the background watchdog task to monitor for stuck jobs."""
        if self._shutdown_task is not None:
            if not self._shutdown_task.done():
                raise RuntimeError("Cannot restart a job manager while shutdown is draining")
            self._shutdown_task.result()
            self._shutdown_task = None
        if self._watchdog_task is None or self._watchdog_task.done():
            self._shutdown = False
            self._started_at = datetime.now(timezone.utc)
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())
            self._local_recovery_task = asyncio.create_task(
                self._local_recovery_loop(), context=Context()
            )
            self.start_batch_dispatcher()
            self.start_webhook_dispatcher()
            LOGGER.info("Job watchdog started with %ds timeout", self._job_timeout_seconds)

    def _shutdown_tasks(self) -> set[asyncio.Future[Any]]:
        """Snapshot live owners, including admission and outer writer cleanup."""
        tasks: set[asyncio.Future[Any] | None] = {
            self._watchdog_task,
            self._local_recovery_task,
            self._batch_recovery_task,
            self._webhook_dispatcher,
            *self._tasks.values(),
            *self._dispatch_tasks.values(),
            *self._webhook_tasks,
            *self._admission_tasks,
        }
        return {task for task in tasks if task is not None and not task.done()}

    def _request_shutdown(self, tasks: set[asyncio.Future[Any]]) -> None:
        # Recovered dispatch wrappers await their capture child directly. A
        # cancellation of that wrapper already reaches the child; cancelling
        # both can interrupt the child's first cancellation cleanup.
        delegated = {
            self._tasks.get(job_id)
            for job_id, wrapper in self._dispatch_tasks.items()
            if wrapper in tasks
        }
        for task in tasks:
            if task in delegated:
                continue
            # A second shutdown waiter must not interrupt an earlier caller's
            # cancellation cleanup. The task retains its original drain.
            if not isinstance(task, asyncio.Task) or not task.cancelling():
                task.cancel()

    async def stop_watchdog(self) -> None:
        """Request service shutdown and bound the wait for its current tasks.

        ``shutdown`` reports an incomplete drain explicitly; this helper keeps
        its historical non-raising behavior for callers stopping monitoring.
        """
        self._shutdown = True
        deadline = asyncio.get_running_loop().time() + self._shutdown_timeout_seconds
        active = self._shutdown_tasks()
        self._request_shutdown(active)
        if active:
            _, pending = await asyncio.wait(active, timeout=self._shutdown_timeout_seconds)
            if pending:
                LOGGER.error(
                    "Shutdown deadline exceeded with %s unfinished tasks",
                    len(pending),
                )
        if self._event_writer is not None and not self._event_writer.done():
            remaining = max(0, deadline - asyncio.get_running_loop().time())
            _, pending_events = await asyncio.wait([self._event_writer], timeout=remaining)
            if pending_events:
                LOGGER.error("Shutdown deadline exceeded with pending event commits")

    async def shutdown(self, *, timeout_s: float = 5.0) -> None:
        """Pause captures, raising on a deadline without abandoning their cleanup.

        A timeout bounds this caller's wait, not an already admitted native
        write. That write retains its task, writer fence, and capacity until it
        exits. The Store must stay open until ``wait_closed`` finishes.
        """
        timeout_s = float(timeout_s)
        if not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("shutdown timeout must be finite and nonnegative")
        cleanup = self._begin_shutdown()
        if not cleanup.done():
            done, _ = await asyncio.wait({cleanup}, timeout=timeout_s)
            if not done:
                raise JobShutdownTimeout(
                    f"Job shutdown exceeded {timeout_s:g}s; cleanup retains ownership until wait_closed"
                )
        # A completed drain can be inspected even after its event loop closes.
        cleanup.result()

    def _begin_shutdown(self) -> asyncio.Task[None]:
        self._shutdown = True
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._drain_shutdown(), context=Context())
            self._shutdown_task.add_done_callback(self._observe_shutdown)
        return self._shutdown_task

    async def wait_closed(self) -> None:
        """Wait for the owned drain before closing storage or worker capacity.

        This is the deliberate, unbounded cleanup path. Cancelling a waiter
        does not cancel the drain, so another owner can continue waiting.
        """
        await asyncio.shield(self._begin_shutdown())

    @property
    def shutdown_complete(self) -> bool:
        task = self._shutdown_task
        return (
            task is not None and task.done() and not task.cancelled() and task.exception() is None
        )

    @staticmethod
    def _observe_shutdown(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            LOGGER.error("Job shutdown cleanup failed: %s", type(task.exception()).__name__)

    async def _drain_shutdown(self) -> None:
        while active := self._shutdown_tasks():
            self._request_shutdown(active)
            await asyncio.gather(*active, return_exceptions=True)
            # An admission/recovery operation can finish handing off a child
            # while it drains. Collect those owners before declaring completion.
        await self.flush_events()
        if self.dispatch_queue is not None:
            await self.dispatch_queue.close()

    async def _cleanup_completed_jobs(self, now: datetime, retention_hours: int = 2) -> None:
        """Clean up in-memory data for completed jobs older than retention_hours.

        This prevents memory leaks by removing old snapshots, event logs,
        subscribers, and other data structures for jobs that completed
        more than retention_hours ago.
        """
        cutoff_time = now - timedelta(hours=retention_hours)
        jobs_to_clean = []

        for job_id, snapshot in list(self._snapshots.items()):
            task = self._tasks.get(job_id)
            if task is not None and not task.done():
                continue
            if not self._is_terminal_value(snapshot["state"]):
                continue

            # Check completion time from database
            try:
                record = await asyncio.to_thread(self.store.fetch_run, job_id)
                if not record or not record.finished_at:
                    continue

                # Normalize finished_at to UTC-naive for comparison
                finished_at = record.finished_at
                finished_at_naive = (
                    finished_at.replace(tzinfo=None) if finished_at.tzinfo else finished_at
                )
                cutoff_naive = cutoff_time.replace(tzinfo=None)

                if finished_at_naive < cutoff_naive:
                    jobs_to_clean.append(job_id)
            except Exception as exc:  # pragma: no cover - defensive logging
                LOGGER.warning("Error checking completion time for job %s: %s", job_id, exc)

        # Clean up memory for old jobs
        for job_id in jobs_to_clean:
            self._snapshots.pop(job_id, None)
            self._event_logs.pop(job_id, None)
            self._event_sequences.pop(job_id, None)
            self._subscribers.pop(job_id, None)
            self._event_subscribers.pop(job_id, None)
            self._webhooks.pop(job_id, None)
            self._pending_webhooks.pop(job_id, None)
            self._cache_keys.pop(job_id, None)
            self._tag_locks.pop(job_id, None)

        if jobs_to_clean:
            LOGGER.info("Cleaned up memory for %d completed jobs", len(jobs_to_clean))

    async def _adopt_committed_terminal(self, job_id: str) -> bool:
        """Let a committed outcome win while its writer finishes returning.

        A terminal RunRecord proves publication finished; a cancellation event
        alone does not. Reading it must never release the executing task's
        capacity or writer fence, which remain owned by that task's cleanup.
        """
        owner = self._job_owners.get(job_id)

        def read_terminal():
            record = self.store.fetch_queued_run(job_id, owner=owner)
            if record is None or not self._is_terminal_value(record.status):
                return None
            error = None
            if record.status != JobState.DONE:
                events = self.store.read_job_events(job_id, owner=owner, limit=_EVENT_HISTORY_LIMIT)
                for event in reversed(events):
                    saved = event.get("snapshot")
                    if isinstance(saved, dict) and saved.get("state") == record.status:
                        value = saved.get("error")
                        error = value if isinstance(value, str) else None
                        break
                if record.status == JobState.CANCELLED and error is None:
                    error = self.store.dispatch_cancel_reason(
                        job_id
                    ) or self.store.local_cancel_reason(job_id)
            return record, error

        terminal = await _await_thread_write(read_terminal)
        if terminal is None:
            return False
        record, error = terminal
        snapshot = self._snapshots.get(job_id)
        if snapshot is not None:
            snapshot.update(state=record.status, error=error, manifest_path=record.manifest_path)
            if record.status == JobState.DONE:
                snapshot["progress"] = {
                    "done": record.tiles_total or 0,
                    "total": record.tiles_total or 0,
                }
            self._timed_out_jobs.discard(job_id)
            # This reflects a persisted outcome, rather than declaring a new
            # completion or cancelling a task still draining its final write.
            self._broadcast(job_id)
        return True

    async def _watchdog_loop(self) -> None:
        """Background task that monitors jobs and times out stuck ones.

        Note: Uses asyncio.to_thread() for database operations to avoid blocking
        the event loop during SQLite I/O.
        """
        last_cleanup = datetime.now(timezone.utc)
        while not self._shutdown:
            try:
                self._start_webhook_dispatcher()
                try:
                    await self.recover_dispatches()
                except Exception:
                    LOGGER.warning("Queued captures await Redis delivery", exc_info=True)
                await asyncio.sleep(60)  # Check every minute
                now = datetime.now(timezone.utc)

                # Clean up completed jobs every 30 minutes
                if (now - last_cleanup).total_seconds() > 1800:  # 30 minutes
                    await self._cleanup_completed_jobs(now)
                    last_cleanup = now

                for job_id, snapshot in list(self._snapshots.items()):
                    # Skip already-completed jobs
                    if self._is_terminal_value(snapshot["state"]) or job_id in self._timed_out_jobs:
                        continue

                    # Only the process executing a capture owns its timeout.
                    # Queue residence and hydrated jobs from other processes have
                    # no running clock here.
                    started = self._capture_started.get(job_id)
                    if started is None or self._job_timeout_seconds <= 0:
                        continue
                    elapsed_seconds = time.monotonic() - started
                    if elapsed_seconds > self._job_timeout_seconds:
                        if await self._adopt_committed_terminal(job_id):
                            continue
                        # The runner can finish while the database read is in
                        # flight. Never time out a completed or replaced task.
                        if (
                            self._is_terminal(job_id)
                            or self._capture_started.get(job_id) != started
                        ):
                            continue
                        LOGGER.error(
                            "Job %s timed out after %.1fs in state %s",
                            job_id,
                            elapsed_seconds,
                            snapshot["state"],
                        )

                        error_msg = f"Job timeout after {elapsed_seconds:.1f}s (max: {self._job_timeout_seconds}s)"
                        self._timed_out_jobs.add(job_id)
                        self._set_error(job_id, error_msg)
                        # Timeout intent fences late progress, but only the
                        # runner knows when its native writes have drained.
                        # It owns the final status and event publication.
                        task = self._tasks.get(job_id)
                        if task and not task.done():
                            if not task.cancelling():
                                task.cancel()
                            LOGGER.info("Cancelled task for timed-out job %s", job_id)
            except Exception as exc:  # pragma: no cover
                LOGGER.exception("Watchdog loop error: %s", exc)
                # Continue running despite errors

    def report_stage(
        self,
        job_id: str,
        stage: str | JobState,
        info: Mapping[str, Any] | None = None,
    ) -> None:
        """Update job stage and progress counters and broadcast to subscribers."""
        snapshot = self._snapshots.get(job_id)
        if snapshot is None:
            return
        if self._is_terminal_value(snapshot.get("state")) or job_id in self._timed_out_jobs:
            return
        stage_name = stage.value if isinstance(stage, JobState) else str(stage).upper()
        info_dict = dict(info) if isinstance(info, Mapping) else {}
        done = info_dict.get("done")
        total = info_dict.get("total")
        if isinstance(done, int) and isinstance(total, int) and total >= 0:
            snapshot["progress"] = {"done": max(0, min(done, total)), "total": total}
        try:
            snapshot["state"] = JobState(stage_name)
        except ValueError:
            if stage_name in JobState.__members__:
                snapshot["state"] = JobState[stage_name]
        self._broadcast(job_id)

    def report_preview(self, job_id: str, event: str, data: Mapping[str, Any]) -> None:
        """Journal provisional text through the same ordered writer as progress."""
        snapshot = self._snapshots.get(job_id)
        if snapshot is None or self._is_terminal_value(snapshot.get("state")):
            return
        if event not in {"markdown-reset", "markdown-chunk"}:
            raise ValueError("Unsupported Markdown preview event")
        self._record_custom_event(job_id, event, data)

    async def _run_job(
        self,
        *,
        job_id: str,
        url: str,
        config: CaptureConfig | None = None,
        request: JobCreateRequest | None = None,
        allocated: bool = False,
    ) -> None:
        storage = self.store
        started_at = datetime.now(timezone.utc)
        profile_id = getattr(config, "profile_id", None)
        cache_key = self._cache_keys.get(job_id)
        durable_dispatch = allocated
        cancel_reason = (
            storage.dispatch_cancel_reason if durable_dispatch else storage.local_cancel_reason
        )
        slot_acquired = False
        try:
            try:
                if not allocated:
                    await _await_thread_write(
                        storage.allocate_run,
                        job_id=job_id,
                        url=url,
                        started_at=started_at,
                        profile_id=profile_id,
                        cache_key=cache_key,
                        tags=self._job_tags.get(job_id) or None,
                    )
                allocated = True
                if not durable_dispatch:
                    await self._publish_committed_job_events(job_id)
            except asyncio.CancelledError:
                # The write helper drains allocation even on repeated cancellation.
                allocated = True
                raise
            if self._capture_slots.locked():
                await _await_thread_write(
                    storage.update_status, job_id=job_id, status=JobState.QUEUED
                )
                self._set_state(job_id, JobState.QUEUED)
            await self._capture_slots.acquire()
            slot_acquired = True
            self._capture_started[job_id] = time.monotonic()
            starting_state = await _await_thread_write(
                storage.update_status, job_id=job_id, status=JobState.CAPTURING
            )
            if starting_state == JobState.CANCELLED:
                raise asyncio.CancelledError
            cancellation = await _await_thread_write(cancel_reason, job_id=job_id)
            if cancellation is not None:
                self._snapshots[job_id]["error"] = cancellation
                raise asyncio.CancelledError
            await self._persist_pending_webhooks(job_id)
            self._set_state(job_id, JobState.CAPTURING)
            runner_coro = self._runner(
                job_id=job_id,
                url=url,
                store=self.store,
                config=config,
                request=request,
            )
            deadline = asyncio.timeout(
                self._job_timeout_seconds if self._job_timeout_seconds > 0 else None
            )
            try:
                async with deadline:
                    capture_result, tile_artifacts = await runner_coro
            except TimeoutError as exc:
                if deadline.expired():
                    raise _JobDeadlineExpired from exc
                raise
            # A runner may finish its cleanup and suppress deadline cancellation.
            # Its late result must never be published as a successful capture.
            if deadline.expired():
                raise _JobDeadlineExpired
            cancellation = await _await_thread_write(cancel_reason, job_id=job_id)
            if cancellation is not None:
                self._snapshots[job_id]["error"] = cancellation
                raise asyncio.CancelledError
            if self._shutdown or self._is_terminal(job_id) or job_id in self._timed_out_jobs:
                if self._state_is(job_id, JobState.DONE):
                    return
                raise asyncio.CancelledError
            run_record = await asyncio.to_thread(self.store.fetch_run, job_id)
            manifest_path = str(run_record.manifest_path) if run_record else ""
            snapshot = self._snapshots[job_id]
            total_tiles = int(getattr(capture_result.manifest, "tiles_total", 0) or 0)
            snapshot["manifest_path"] = manifest_path
            snapshot["progress"] = {"done": total_tiles, "total": total_tiles}
            snapshot["manifest"] = asdict(capture_result.manifest)
            if run_record is not None:
                snapshot["seam_marker_count"] = run_record.seam_marker_count
                snapshot["seam_hash_count"] = run_record.seam_hash_count
            if capture_result.manifest.seam_markers:
                snapshot["seam_markers"] = capture_result.manifest.seam_markers
            snapshot["artifacts"] = tile_artifacts
            snapshot["cache_hit"] = bool(capture_result.manifest.cache_hit)
            if self._is_terminal(job_id):
                if self._state_is(job_id, JobState.DONE):
                    return
                raise asyncio.CancelledError
            self._broadcast(job_id)
            self._emit_ocr_event(job_id, capture_result.manifest)
            self._emit_dom_assist_event(job_id, capture_result.manifest)
            terminal = await self._persist_terminal_state(job_id, JobState.DONE)
            if terminal == JobState.CANCELLED:
                raise asyncio.CancelledError
            if terminal == JobState.FAILED:
                self._set_state(job_id, terminal)
                return
            if self._is_terminal(job_id) and not self._state_is(job_id, JobState.DONE):
                raise asyncio.CancelledError
            self._set_state(job_id, JobState.DONE)
        except _JobDeadlineExpired:
            timeout_msg = f"Job timeout after {self._job_timeout_seconds}s"
            await self._restore_source_artifacts(job_id)
            self._set_error(job_id, timeout_msg)
            terminal = JobState.FAILED
            if allocated:
                terminal = await self._persist_terminal_state(job_id, terminal)
            self._set_state(job_id, terminal)
        except asyncio.CancelledError:

            async def finalize_cancellation() -> None:
                await self._restore_source_artifacts(job_id)
                reason = await asyncio.to_thread(cancel_reason, job_id)
                timed_out = job_id in self._timed_out_jobs
                if durable_dispatch and reason is None and not timed_out:
                    # Interruption without accepted cancellation remains
                    # resumable under the persisted request and writer fence.
                    return
                if reason is not None:
                    self._snapshots[job_id]["error"] = reason
                current = (self._snapshots.get(job_id) or {}).get("state")
                terminal = (
                    JobState.FAILED
                    if timed_out or current in {JobState.FAILED, JobState.FAILED.value}
                    else JobState.CANCELLED
                )
                if allocated:
                    terminal = await self._persist_terminal_state(job_id, terminal)
                # Repeated cancellation must not interrupt terminal publication.
                if not self._state_is(job_id, JobState.DONE):
                    self._set_state(job_id, terminal)

            await _await_admitted_task(asyncio.create_task(finalize_cancellation()))
            raise
        except Exception as exc:  # pragma: no cover - surfaced to API callers
            await self._restore_source_artifacts(job_id)
            terminal = JobState.FAILED
            if allocated:
                terminal = await self._persist_terminal_state(job_id, terminal)
            if terminal == JobState.CANCELLED:
                self._set_state(job_id, terminal)
                raise asyncio.CancelledError from exc
            self._set_error(job_id, str(exc))
            self._set_state(job_id, terminal)
            raise
        finally:
            if slot_acquired:
                self._capture_started.pop(job_id, None)
                self._capture_slots.release()
            await self.flush_events()

    async def _restore_source_artifacts(self, job_id: str) -> None:
        """Expose completed browser evidence even when later work cannot run."""

        def read() -> tuple[str, dict[str, Any], list[dict[str, Any]]] | None:
            owner = current_owner()
            identity = self.store.capture_source_identity(job_id=job_id, owner=owner)
            if identity is None:
                return None
            record = self.store.fetch_run(job_id)
            if record is None:
                return None
            try:
                manifest = self.store.read_manifest(job_id)
            except (FileNotFoundError, ValueError):
                manifest = {}
            if not manifest.get("source_checkpoint_sha256"):
                # Cancellation can arrive after the immutable checkpoint is
                # published but before ordinary inspection files are written.
                capture = self.store.read_capture_source(
                    job_id=job_id,
                    owner=owner,
                    request_identity=identity,
                )
                if capture is None:
                    return None
                _apply_reprocess_identity(capture=capture, identity=identity)
                capture.manifest.source_checkpoint_sha256 = self.store.capture_source_digest(
                    job_id=job_id,
                    owner=owner,
                )
                _persist_capture_source_artifacts(
                    storage=self.store,
                    job_id=job_id,
                    capture_result=capture,
                )
                manifest = self.store.read_manifest(job_id)
            return record.manifest_path, manifest, self.store.read_artifacts(job_id)

        try:
            saved = await _await_thread_write(read)
        except (OSError, ValueError, KeyError) as exc:
            # Retain the original failure and allow terminal-state publication.
            LOGGER.warning("Source inspection failed for %s: error=%s", job_id, type(exc).__name__)
            return
        if saved is not None and (snapshot := self._snapshots.get(job_id)) is not None:
            path, manifest, artifacts = saved
            snapshot["manifest_path"] = path
            snapshot["manifest"] = manifest
            snapshot["artifacts"] = artifacts
            snapshot["progress"] = {
                "done": (snapshot.get("progress") or {}).get("done", 0),
                "total": int(manifest.get("tiles_total") or 0),
            }

    async def _persist_terminal_state(self, job_id: str, state: JobState) -> JobState:
        await self._publish_committed_job_events(job_id)
        effective = JobState(
            await _await_thread_write(
                self.store.update_status,
                job_id=job_id,
                status=state,
                finished_at=datetime.now(timezone.utc),
            )
        )
        if effective == JobState.CANCELLED:
            reason = await asyncio.to_thread(self.store.dispatch_cancel_reason, job_id)
            if reason is None:
                reason = await asyncio.to_thread(self.store.local_cancel_reason, job_id)
            if reason is not None:
                self._snapshots[job_id]["error"] = reason
        elif effective == JobState.DONE and state != JobState.DONE:
            self._snapshots[job_id]["error"] = None
        return effective

    async def _publish_committed_job_events(self, job_id: str) -> None:
        """Include Store-committed admission/intent entries in the local stream."""
        await self.flush_events()
        owner = self._job_owners.get(job_id)
        events = await _await_thread_write(
            self.store.read_job_events, job_id=job_id, owner=owner, limit=_EVENT_HISTORY_LIMIT
        )
        for entry in events:
            if entry["sequence"] >= self._event_sequences.get(job_id, 0):
                await self._publish_event(job_id, owner, entry)

    def _set_state(self, job_id: str, state: JobState) -> None:
        snapshot = self._snapshots.get(job_id)
        if snapshot is None:
            return
        current = snapshot.get("state")
        # Cancellation or failure must not be overwritten by a late success.
        if (
            current
            in {
                JobState.CANCELLED,
                JobState.FAILED,
                JobState.CANCELLED.value,
                JobState.FAILED.value,
            }
            and state == JobState.DONE
        ):
            return
        if self._is_terminal_value(current) and state not in {
            JobState.DONE,
            JobState.FAILED,
            JobState.CANCELLED,
        }:
            return
        snapshot["state"] = state
        self._broadcast(job_id)
        normalized_state = state.value if isinstance(state, JobState) else str(state)
        if normalized_state in (JobState.DONE.value, JobState.FAILED.value):
            metrics.record_job_completion(normalized_state)

    def _set_error(self, job_id: str, message: str | None) -> None:
        snapshot = self._snapshots.get(job_id)
        if snapshot is None:
            return
        snapshot["error"] = message
        self._broadcast(job_id)

    def get_events(
        self,
        job_id: str,
        since: datetime | None = None,
        *,
        min_sequence: int | None = None,
    ) -> List[dict[str, Any]]:
        self.check_event_journal()
        if self.get_snapshot(job_id) is None:
            raise KeyError(f"Job {job_id} not found")
        return self._filter_job_events(
            job_id, self._event_logs.get(job_id, []), since, min_sequence
        )

    async def replay_job_events(
        self, job_id: str, *, since: datetime | None = None, min_sequence: int | None = None
    ) -> list[dict[str, Any]]:
        # Another process may commit an intermediate event and a local writer
        # may advance our cache while this read is in flight. Replay the actual
        # SQLite read snapshot, which always contains a contiguous retained page.
        events = await self.restore_job_history(job_id)
        if await asyncio.to_thread(self.get_snapshot, job_id) is None:
            raise KeyError(f"Job {job_id} not found")
        return self._filter_job_events(job_id, events, since, min_sequence)

    def _filter_job_events(
        self,
        job_id: str,
        events: list[dict[str, Any]],
        since: datetime | None,
        min_sequence: int | None,
    ) -> list[dict[str, Any]]:
        if min_sequence is not None:
            if min_sequence < -1:
                raise ValueError("Event cursor must be at least -1")
            first = int(events[0]["sequence"]) if events else None
            last = int(events[-1]["sequence"]) if events else -1
            if min_sequence > last or (first is not None and min_sequence < first - 1):
                raise EventHistoryGap(job_id, min_sequence, first, last)
        if since is None:
            if min_sequence is None:
                return [event.copy() for event in events]
            return [event.copy() for event in events if self._sequence_newer(event, min_sequence)]
        filtered: List[dict[str, Any]] = []
        for event in events:
            parsed_ts = self._parse_timestamp(event.get("timestamp"))
            if parsed_ts and parsed_ts >= since:
                if min_sequence is not None and not self._sequence_newer(event, min_sequence):
                    continue
                filtered.append(event.copy())
        return filtered

    async def aregister_webhook(
        self, job_id: str, *, url: str, events: list[str] | None = None
    ) -> None:
        """Commit a subscription and wake recovery before releasing its caller."""
        if self._shutdown:
            raise WebhookRegistrationUnavailableError("webhook-service-unavailable")

        async def register() -> None:
            await _await_thread_write(self.register_webhook, job_id=job_id, url=url, events=events)
            if not self._shutdown:
                # A cold API has no local snapshots, so it must recover the
                # persisted outbox independently of local capture activity.
                self.start_webhook_dispatcher()

        task = asyncio.create_task(register())
        self._admission_tasks.add(task)
        try:
            await _await_admitted_task(task)
        except asyncio.CancelledError as exc:
            caller = asyncio.current_task()
            if self._shutdown and caller is not None and not caller.cancelling():
                # Service shutdown cancelled the owned write, not the HTTP
                # caller. Its transaction has drained; a retry is idempotent.
                raise WebhookRegistrationUnavailableError("webhook-service-unavailable") from exc
            raise
        finally:
            self._admission_tasks.discard(task)

    def register_webhook(self, job_id: str, *, url: str, events: list[str] | None = None) -> None:
        owner = current_owner()
        if owner is not None and not owns_resource(self.store, f"job:{job_id}", owner):
            raise KeyError(f"Job {job_id} not found")
        normalized = list(_webhook_events(url, events))
        entry = {"url": url, "events": normalized}
        try:
            record = self.store.register_webhook(job_id=job_id, url=url, events=normalized)
            entry["id"] = record.id
        except PermissionError as exc:
            # A revoked grant is not a locally admitted, unallocated capture.
            raise KeyError(f"Job {job_id} not found") from exc
        except KeyError:
            # A cold API can register against a persisted run without loading
            # its snapshot. Only locally admitted, not-yet-allocated jobs need
            # pending registrations; a missing run must not become a phantom job.
            admission = self.store.read_local_admission(job_id=job_id, owner=owner)
            if (
                job_id not in self._snapshots
                or admission is None
                or admission.get("state") in {"DONE", "FAILED", "CANCELLED"}
            ):
                raise
            pending = self._pending_webhooks.setdefault(job_id, [])
            if entry in pending:
                return
            if len(pending) >= WEBHOOK_REGISTRATIONS_PER_JOB:
                raise ValueError("This job has reached its webhook subscription limit")
            pending.append(entry)
        cached = self._webhooks.setdefault(job_id, [])
        if entry not in cached:
            cached.append(entry)

    def delete_webhook(
        self, job_id: str, *, webhook_id: int | None = None, url: str | None = None
    ) -> int:
        """Remove webhook registrations from persistence + in-memory caches."""

        try:
            deleted = self.store.delete_webhooks(job_id=job_id, webhook_id=webhook_id, url=url)
        except KeyError:
            # If the run has not been allocated yet we may still have in-memory registrations.
            if job_id not in self._snapshots:
                raise
            deleted = 0
        removed = self._remove_cached_webhooks(job_id, webhook_id=webhook_id, url=url)
        if deleted or removed:
            return max(deleted, removed)
        return 0

    def _remove_cached_webhooks(
        self,
        job_id: str,
        *,
        webhook_id: int | None = None,
        url: str | None = None,
    ) -> int:
        """Delete webhook entries from in-memory caches and pending queues."""

        removed = self._prune_webhook_entries(
            self._webhooks, job_id, webhook_id=webhook_id, url=url
        )
        pending_removed = self._prune_webhook_entries(
            self._pending_webhooks, job_id, webhook_id=webhook_id, url=url
        )
        return removed or pending_removed

    def _prune_webhook_entries(
        self,
        source: Dict[str, List[dict[str, Any]]],
        job_id: str,
        *,
        webhook_id: int | None = None,
        url: str | None = None,
    ) -> int:
        entries = source.get(job_id)
        if not entries:
            return 0
        remaining = [entry for entry in entries if not _webhook_matches(entry, webhook_id, url)]
        removed = len(entries) - len(remaining)
        if remaining:
            source[job_id] = remaining
        else:
            source.pop(job_id, None)
        return removed

    async def _persist_pending_webhooks(self, job_id: str) -> None:
        pending = self._pending_webhooks.pop(job_id, [])
        if not pending:
            return

        async def persist() -> None:
            registered = await asyncio.to_thread(
                _persist_pending_webhooks, self.store, pending, job_id
            )
            # The database operation owns its session; only the event-loop task
            # updates the registrations shared with this manager's callbacks.
            for entry, webhook_id in registered:
                entry["id"] = webhook_id

        await _await_admitted_task(asyncio.create_task(persist()))

    def _broadcast(self, job_id: str) -> None:
        payload = self._snapshot_payload(job_id)
        self._record_event(job_id, payload)

    def _snapshot_payload(self, job_id: str) -> JobSnapshot:
        snapshot = self._snapshots.get(job_id)
        if snapshot is None:
            raise KeyError(f"Job {job_id} not found")
        payload = snapshot.copy()
        payload["sequence"] = max(0, self._event_sequences.get(job_id, 1) - 1)
        # Completion, cache reuse and cold restoration hydrate persisted
        # metadata. Stage callbacks must never acquire a SQLite connection.
        state = payload.get("state")
        if isinstance(state, JobState):
            payload["state"] = state.value
        return payload

    def _record_event(self, job_id: str, payload: JobSnapshot) -> None:
        self._append_event_entry(job_id, {"event": "snapshot", "snapshot": payload})

    def _record_custom_event(self, job_id: str, event: str, data: Mapping[str, Any]) -> None:
        self._append_event_entry(job_id, {"event": event, "data": dict(data)})

    def _append_event_entry(self, job_id: str, entry: Mapping[str, Any]) -> None:
        if self._event_error is not None:
            raise EventPersistenceError("Event journal is unavailable") from self._event_error
        enriched = dict(entry)
        enriched.setdefault("job_id", job_id)
        enriched.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
        owner = self._job_owners.get(job_id)
        try:
            self._pending_events.put_nowait((job_id, owner, enriched))
        except asyncio.QueueFull as exc:
            raise EventPersistenceError("Pending event backlog is exhausted") from exc
        if self._event_writer is None or self._event_writer.done():
            self._event_writer = asyncio.create_task(self._write_events())
            self._event_writer.add_done_callback(self._observe_event_writer)

    def _observe_event_writer(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            self._event_error = EventPersistenceError("Event writer was cancelled")
        elif task.exception() is not None:
            self._event_error = task.exception()
            LOGGER.error("Durable event writer failed: %s", type(self._event_error).__name__)

    async def _write_events(self) -> None:
        while not self._pending_events.empty():
            job_id, owner, entry = self._pending_events.get_nowait()
            try:
                persisted = await _await_thread_write(
                    self.store.append_job_event, job_id=job_id, owner=owner, entry=entry
                )
                await self._publish_event(job_id, owner, persisted)
            except BaseException as exc:
                self._event_error = exc
                raise
            finally:
                self._pending_events.task_done()

    async def _publish_event(
        self, job_id: str, owner: str | None, enriched: dict[str, Any]
    ) -> None:
        epoch, raw_sequence = enriched["cursor"].split(":")
        global_sequence = int(raw_sequence)
        self._global_epochs[owner] = epoch
        self._global_sequences[owner] = max(
            self._global_sequences.get(owner, 0), global_sequence + 1
        )
        global_log = self._global_logs.setdefault(owner, [])
        if not global_log or int(global_log[-1]["cursor"].split(":")[1]) < global_sequence:
            global_log.append(enriched)
        if len(global_log) > _EVENT_HISTORY_LIMIT:
            del global_log[: len(global_log) - _EVENT_HISTORY_LIMIT]
        self._event_sequences[job_id] = max(
            self._event_sequences.get(job_id, 0), enriched["sequence"] + 1
        )
        log = self._event_logs.setdefault(job_id, [])
        if not log or log[-1]["sequence"] < enriched["sequence"]:
            log.append(enriched)
        if len(log) > _EVENT_HISTORY_LIMIT:
            del log[: len(log) - _EVENT_HISTORY_LIMIT]
        for queue in list(self._event_subscribers.get(job_id, [])):
            _put_bounded(queue, enriched.copy())
        for queue, subscriber_owner in list(self._global_subscribers.items()):
            if subscriber_owner == owner:
                _put_bounded(queue, enriched.copy())
        if enriched["event"] == "snapshot":
            payload = enriched["snapshot"]
            for queue in list(self._subscribers.get(job_id, [])):
                _put_bounded(queue, payload.copy())
            await self._maybe_trigger_webhooks(job_id, payload)

    def _parse_timestamp(self, raw: Any) -> datetime | None:
        if not isinstance(raw, str):
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def _sequence_newer(self, event: Mapping[str, Any], min_sequence: int) -> bool:
        try:
            seq = int(event.get("sequence", -1))
        except (TypeError, ValueError):
            return False
        return seq > min_sequence

    def _emit_ocr_event(self, job_id: str, manifest: CaptureManifest) -> None:
        summary = _summarize_ocr_batches(manifest)
        if not summary:
            return
        self._record_custom_event(job_id, "ocr_telemetry", summary)

    def _emit_dom_assist_event(self, job_id: str, manifest: CaptureManifest) -> None:
        assists = getattr(manifest, "dom_assists", None)
        if not assists:
            return
        summary = summarize_dom_assists(
            assists,
            tiles_total=getattr(manifest, "tiles_total", None),
        )
        if summary:
            self._record_custom_event(job_id, "dom_assist", summary)

    async def _maybe_trigger_webhooks(self, job_id: str, payload: JobSnapshot) -> None:
        # Store committed callback obligations atomically with this snapshot.
        # Publication only wakes the dispatcher; it never waits for the network.
        if isinstance(payload.get("state"), str):
            self._start_webhook_dispatcher()

    def start_webhook_dispatcher(self) -> None:
        """Recover durable callbacks continuously, without starting captures."""
        if self._shutdown:
            raise RuntimeError("Cannot start callbacks on a shut down job manager")
        self._webhook_service = True
        self._start_webhook_dispatcher()

    async def stop_webhook_dispatcher(self) -> None:
        """Release all delivery fences before the associated Store is closed."""
        self._webhook_service = False
        try:
            await self._cancel_webhooks(tuple(self._webhook_tasks))
        finally:
            await self.flush_events()

    def _start_webhook_dispatcher(self) -> None:
        if self._shutdown:
            return
        self._webhook_wakeup.set()
        if self._webhook_dispatcher is None or self._webhook_dispatcher.done():
            # Recovery serves all owners, without inheriting an HTTP identity.
            self._webhook_dispatcher = asyncio.create_task(
                self._dispatch_webhooks(), context=Context()
            )
            self._webhook_dispatcher.add_done_callback(self._observe_webhook_dispatcher)

    def _observe_webhook_dispatcher(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            LOGGER.error("Webhook dispatcher failed: error=%s", type(task.exception()).__name__)

    def _webhook_scope(self) -> tuple[str, ...] | None:
        # Only persistent services recover every job. A transient capture must
        # not occupy worker capacity draining another job's delayed callbacks.
        return None if self._webhook_service else tuple(self._snapshots)

    async def _dispatch_webhooks(self) -> None:
        while not self._shutdown:
            self._webhook_wakeup.clear()
            try:
                pending = await _await_thread_write(
                    self.store.pending_webhook_deliveries, job_ids=self._webhook_scope()
                )
                if not pending:
                    if not self._webhook_service and not self._webhook_tasks:
                        return
                    try:
                        await asyncio.wait_for(self._webhook_wakeup.wait(), timeout=1.0)
                    except TimeoutError:
                        pass
                    continue
                for slot in range(WEBHOOK_DELIVERY_SLOTS):
                    if self._shutdown:
                        return
                    if slot in self._webhook_slots:
                        continue
                    lease = await _try_capture_lease(self.store.db_path, f"webhook-slot:{slot}")
                    if lease is None:
                        continue
                    try:
                        claimed = await _await_thread_write(
                            self.store.claim_webhook_delivery,
                            slot=slot,
                            job_ids=self._webhook_scope(),
                        )
                        if claimed is None or self._shutdown:
                            continue
                        delivery, payload = claimed
                        self._webhook_slots.add(slot)
                        started = asyncio.Event()
                        task = asyncio.create_task(
                            self._deliver_outbox(delivery, payload, lease, started)
                        )
                        self._webhook_tasks.add(task)
                        task.add_done_callback(self._webhook_finished)
                        try:
                            # If shutdown cancels a task before its first turn,
                            # its coroutine's finally block cannot release a lock.
                            # Transfer ownership only after it actually starts.
                            await asyncio.sleep(0)
                        finally:
                            if started.is_set():
                                lease = None
                            else:
                                task.cancel()
                                self._webhook_slots.discard(slot)

                                async def reap_unstarted() -> None:
                                    await asyncio.gather(task, return_exceptions=True)

                                await _await_admitted_task(asyncio.create_task(reap_unstarted()))
                    finally:
                        if lease is not None:
                            release = lease.__exit__
                            await _await_thread_write(lambda: release(None, None, None))
                if not self._webhook_tasks and not self._webhook_service:
                    pending = await _await_thread_write(
                        self.store.pending_webhook_deliveries, job_ids=self._webhook_scope()
                    )
                    if not pending:
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Durable rows remain eligible after a temporary database failure.
                LOGGER.warning("Webhook recovery deferred: error=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._webhook_wakeup.wait(), timeout=1.0)
            except TimeoutError:
                pass

    async def _deliver_outbox(
        self,
        delivery: WebhookDelivery,
        payload: dict[str, Any],
        lease: Any,
        started: asyncio.Event,
    ) -> None:
        started.set()
        error: str | None = None
        retryable = False
        http_status: int | None = None
        retry_after: float | None = None
        try:
            self._job_owners[delivery.job_id] = delivery.owner_key
            try:
                await self._deliver_webhook(
                    self._webhook_sender, delivery.job_id, delivery.url, payload
                )
            except asyncio.CancelledError:
                error, retryable = "delivery_interrupted", True
                raise
            except WebhookDeliveryError as exc:
                error, retryable, http_status = exc.code, exc.retryable, exc.status
                retry_after = exc.retry_after
            except EgressDenied:
                error = "network_policy_denied"
            except (
                TimeoutError,
                httpcore.NetworkError,
                httpcore.TimeoutException,
                httpcore.RemoteProtocolError,
                httpx.TransportError,
                OSError,
            ):
                error, retryable = "network_error", True
            except Exception as exc:
                error = "delivery_error"
                LOGGER.warning("Webhook callback failed: error=%s", type(exc).__name__)
        finally:
            try:
                assert delivery.lease_token is not None
                await _await_thread_write(
                    self.store.finish_webhook_delivery,
                    delivery_id=delivery.id,
                    lease_token=delivery.lease_token,
                    error=error,
                    retryable=retryable,
                    http_status=http_status,
                    retry_after=retry_after,
                )
            finally:
                release = lease.__exit__
                try:
                    await _await_thread_write(lambda: release(None, None, None))
                finally:
                    assert delivery.claimed_slot is not None
                    self._webhook_slots.discard(delivery.claimed_slot)

    async def _deliver_webhook(
        self, sender: WebhookSender, job_id: str, url: str, payload: dict[str, Any]
    ) -> None:
        async with asyncio.timeout(_WEBHOOK_DELIVERY_TIMEOUT_SECONDS):
            owner = self._job_owners.get(job_id)
            if job_id not in self._job_owners:
                record = await self.store.afetch_run(job_id)
                if record is None:
                    raise WebhookDeliveryError("capture_unavailable", retryable=False)
                owner = record.owner_key
            policy = network_policy(global_settings, owner=owner)
            token = _WEBHOOK_NETWORK_POLICY.set(policy)
            try:
                self._record_custom_event(job_id, "webhook_network_policy", policy.summary())
                await self.flush_events()
                await sender(url, payload)
            finally:
                _WEBHOOK_NETWORK_POLICY.reset(token)

    async def wait_for_webhooks(self, *, timeout_s: float = 10.0) -> None:
        """Drain callbacks within a deadline, retaining unfinished durable work."""
        try:
            await self.flush_events()
            self._start_webhook_dispatcher()
            deadline = asyncio.get_running_loop().time() + max(0.0, timeout_s)
            while True:
                pending = await _await_thread_write(
                    self.store.pending_webhook_deliveries, job_ids=self._webhook_scope()
                )
                if not pending and not self._webhook_tasks:
                    return
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await self._cancel_webhooks(tuple(self._webhook_tasks))
                    return
                await asyncio.sleep(min(0.02, remaining))
        except BaseException:
            # Flushing can admit callbacks before propagating cancellation.
            # Reap the current set, not just tasks observed before the flush.
            await self._cancel_webhooks(tuple(self._webhook_tasks))
            raise

    async def _cancel_webhooks(self, tasks: Sequence[asyncio.Future[None]]) -> None:
        async def reap() -> None:
            dispatcher = self._webhook_dispatcher
            if dispatcher is not None and not dispatcher.done():
                dispatcher.cancel()
                await asyncio.gather(dispatcher, return_exceptions=True)
            # Include deliveries admitted while the dispatcher was settling.
            active = {*tasks, *self._webhook_tasks}
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)

        await _await_admitted_task(asyncio.create_task(reap()))

    def _webhook_finished(self, task: asyncio.Future[None]) -> None:
        self._webhook_tasks.discard(task)
        self._webhook_wakeup.set()
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                LOGGER.error("Webhook task failed: error=%s", type(error).__name__)


class _CaptureOCRCheckpointStore:
    """Bind provider receipts to one admitted capture's immutable source tiles."""

    def __init__(
        self,
        *,
        store: Store,
        job_id: str,
        owner: str | None,
        source_sha256: str,
        capture: CaptureResult,
    ) -> None:
        self.store = store
        self.job_id = job_id
        self.owner = owner
        self.source_sha256 = source_sha256
        self.tiles = tuple(
            (tile.index, f"{job_id}-tile-{tile.index:04d}", tile.sha256) for tile in capture.tiles
        )

    def _identity(
        self,
        *,
        request_index: int,
        tile_id: str,
        tile_sha256: str,
        request_fingerprint: str,
    ) -> dict[str, Any]:
        if type(request_index) is not int or not 0 <= request_index < len(self.tiles):
            raise OCRCheckpointError("OCR checkpoint has an invalid tile position")
        index, expected_id, expected_sha256 = self.tiles[request_index]
        if tile_id != expected_id or tile_sha256 != expected_sha256:
            raise OCRCheckpointError("OCR checkpoint does not match its saved source tile")
        return {
            "job_id": self.job_id,
            "owner": self.owner,
            "source_sha256": self.source_sha256,
            "tile_index": index,
            "tile_sha256": tile_sha256,
            "request_sha256": request_fingerprint,
        }

    async def load(
        self,
        *,
        request_index: int,
        tile_id: str,
        tile_sha256: str,
        request_fingerprint: str,
    ) -> dict[str, Any] | None:
        identity = self._identity(
            request_index=request_index,
            tile_id=tile_id,
            tile_sha256=tile_sha256,
            request_fingerprint=request_fingerprint,
        )
        try:
            return await self.store._run_file_io(
                partial(
                    self.store.read_ocr_tile_checkpoint,
                    **identity,
                )
            )
        except Exception as exc:
            raise OCRCheckpointError("Saved tile OCR could not be verified") from exc

    async def save(
        self,
        *,
        request_index: int,
        tile_id: str,
        tile_sha256: str,
        request_fingerprint: str,
        result: dict[str, Any],
    ) -> None:
        identity = self._identity(
            request_index=request_index,
            tile_id=tile_id,
            tile_sha256=tile_sha256,
            request_fingerprint=request_fingerprint,
        )
        try:
            await self.store._run_file_io(
                partial(
                    self.store.write_ocr_tile_checkpoint,
                    **identity,
                    result=result,
                )
            )
        except Exception as exc:
            raise OCRCheckpointError("Completed tile OCR could not be saved durably") from exc


async def execute_capture_job(
    *,
    job_id: str,
    url: str,
    store: Store | None = None,
    config: CaptureConfig | None = None,
    request: JobCreateRequest | None = None,
) -> tuple[CaptureResult, list[dict[str, object]]]:
    """Run the capture pipeline, persisting artifacts + manifest via ``Store``."""

    storage = store or build_store()
    capture_config = replace(
        config
        or CaptureConfig(url=url, capture_mode=request.capture_mode if request else "screenshot"),
        capacity_db_path=storage.db_path,
    )
    early: EarlyReader | None = None
    try:
        capture_settings = settings_for_policy(
            global_settings, request.ocr_policy if request else None
        )
        owner = capture_config.owner if capture_config.owner is not None else current_owner()
        saved_identity = await _await_thread_write(
            storage.capture_source_identity,
            job_id=job_id,
            owner=owner,
        )
        captured_profile = (
            _saved_capture_profile(config=capture_config, identity=saved_identity)
            if saved_identity is not None
            else None
        )
        if saved_identity is None:
            await _await_thread_write(
                bind_profile_snapshot,
                config=capture_config,
                profiles_root=capture_settings.storage.profiles_root,
            )
        source_identity = await _await_thread_write(
            _capture_source_identity,
            config=capture_config,
            settings=capture_settings,
            request=request,
            captured_profile=captured_profile,
            reprocess_source_sha256=(
                saved_identity.get("reprocess_source_sha256")
                if saved_identity is not None
                else None
            ),
        )
        if saved_identity is not None and source_identity != saved_identity:
            raise ValueError(SOURCE_IDENTITY_CHANGED)
        capture_result = await _await_thread_write(
            storage.read_capture_source,
            job_id=job_id,
            request_identity=source_identity,
            owner=owner,
        )
        if saved_identity is not None and capture_result is None:
            raise ValueError("Saved capture source lost its durable checkpoint")
        if capture_result is None:
            if EarlyReader.helps(capture_settings):
                early = EarlyReader(
                    replace(
                        capture_settings,
                        storage=replace(capture_settings.storage, db_path=storage.db_path),
                    )
                )
                capture_config.tiles_callback = early.offer
            capture_result = await capture_tiles(capture_config)
            # Observed browser builds still define final result-cache identity.
            # Recovery independently checks the requested identity above.
            observed_settings = replace(
                capture_settings,
                # Auto capture can discover a PDF behind an extensionless URL.
                # No browser build was observed in that case; preserve the
                # request's dual-engine cache identity for subsequent hits.
                browser=(
                    capture_settings.browser
                    if capture_result.manifest.browser_transport == "pdfium"
                    else replace(
                        capture_settings.browser,
                        cft_version=capture_result.manifest.cft_version,
                        browser_transport=capture_result.manifest.browser_transport,
                    )
                ),
            )
            capture_result.manifest.cache_seed = await _await_thread_write(
                _build_cache_seed,
                config=capture_config,
                settings=observed_settings,
            )
            capture_result.manifest.request_options = source_identity["request"]
            capture_result.manifest.source_capture_job_id = job_id
            capture_result.manifest.capture_reused = False
            checkpoint_sha256 = await _await_thread_write(
                storage.write_capture_source,
                job_id=job_id,
                capture=capture_result,
                request_identity=source_identity,
            )
        else:
            capture_result.manifest.capture_reused = True
            checkpoint_sha256 = await _await_thread_write(
                storage.capture_source_digest,
                job_id=job_id,
                owner=owner,
            )
            if checkpoint_sha256 is None:
                raise ValueError("Saved capture source lost its durable checkpoint")
        if source_identity.get("reprocess_source_sha256") is not None:
            _validate_reprocess_tiles(capture=capture_result, config=capture_config)
            _apply_reprocess_identity(capture=capture_result, identity=source_identity)
        capture_result.manifest.source_checkpoint_sha256 = checkpoint_sha256
        source_artifacts = await _await_thread_write(
            _persist_capture_source_artifacts,
            storage=storage,
            job_id=job_id,
            capture_result=capture_result,
        )
        capture_config.report_stage("OCR_SUBMITTING", 0, len(capture_result.tiles))
        markdown, ocr_ms, stitch_ms, ocr_links = await _run_ocr_pipeline(
            job_id=job_id,
            capture_result=capture_result,
            request=request,
            config=capture_config,
            capacity_db_path=storage.db_path,
            checkpoint_store=_CaptureOCRCheckpointStore(
                store=storage,
                job_id=job_id,
                owner=owner,
                source_sha256=checkpoint_sha256,
                capture=capture_result,
            ),
            early=early,
        )
        capture_result.manifest.ocr_ms = ocr_ms
        capture_result.manifest.stitch_ms = stitch_ms
        capture_config.report_stage("PERSISTING")
        _refresh_manifest_cache_key(capture_result.manifest)
        tile_artifacts = await _await_thread_write(
            _persist_capture_artifacts,
            storage=storage,
            job_id=job_id,
            url=url,
            capture_result=capture_result,
            markdown=markdown,
            ocr_links=ocr_links,
            source_artifacts=source_artifacts,
        )
        metrics.observe_manifest_metrics(capture_result.manifest)
    finally:
        if early is not None:
            await _await_admitted_task(asyncio.create_task(early.aclose()))

    return capture_result, tile_artifacts


def _saved_capture_profile(
    *,
    config: CaptureConfig,
    identity: Mapping[str, Any],
) -> tuple[str, str | None] | None:
    """Use a verified captured revision without reconstructing credentials."""
    if identity["request"].get("profile_id") != config.profile_id:
        raise ValueError("Capture source checkpoint profile changed")
    return (config.profile_id, identity["profile_state_sha256"]) if config.profile_id else None


def _capture_source_identity(
    *,
    config: CaptureConfig,
    settings: Settings,
    request: JobCreateRequest | None,
    captured_profile: tuple[str, str | None] | None = None,
    reprocess_source_sha256: str | None = None,
) -> dict[str, Any]:
    """Bind source pixels to their public request and original login revision."""
    if request is None:
        request = JobCreateRequest(
            **{
                name: getattr(config, name)
                for name in (
                    "url",
                    "profile_id",
                    "viewport_width",
                    "viewport_height",
                    "device_scale_factor",
                    "capture_mode",
                    "color_scheme",
                    "long_side_px",
                    "ocr_policy",
                    "semantic_post_enabled",
                    "semantic_post_max_chars",
                )
            }
        )
    seed = _build_cache_seed(
        config=config,
        settings=settings,
        captured_profile=captured_profile,
        reprocess_source_sha256=reprocess_source_sha256,
    )
    revision = (
        captured_profile[1]
        if captured_profile is not None
        else config.profile_snapshot.revision
        if config.profile_snapshot is not None
        else None
    )
    identity = {
        "schema_version": 1,
        "request": request.model_dump(mode="json"),
        "capture_cache_seed": seed,
        "capture_cache_key": _build_cache_key(
            config=replace(config, cache_seed=seed),
            settings=settings,
        ),
        "profile_state_sha256": revision,
    }
    if reprocess_source_sha256 is not None:
        identity["reprocess_source_sha256"] = reprocess_source_sha256
    return identity


def _validate_reprocess_tiles(*, capture: CaptureResult, config: CaptureConfig) -> None:
    """Reject incompatible frozen pixels without resizing or recapturing them."""
    assert config.long_side_px is not None
    if any(max(tile.width, tile.height) > config.long_side_px for tile in capture.tiles):
        raise ValueError(
            f"Saved capture tiles exceed the selected OCR policy limit {config.long_side_px}; "
            "choose a compatible policy or create a new capture"
        )


def _apply_reprocess_identity(*, capture: CaptureResult, identity: Mapping[str, Any]) -> None:
    """Describe this OCR attempt without changing its immutable browser source."""
    if identity.get("reprocess_source_sha256") is None:
        return
    capture.manifest.request_options = dict(identity["request"])
    capture.manifest.cache_seed = identity["capture_cache_seed"]
    capture.manifest.cache_key = identity["capture_cache_key"]
    capture.manifest.requested_ocr_policy = identity["request"].get("ocr_policy")
    capture.manifest.capture_reused = True
    capture.manifest.cache_hit = False
    capture.manifest.ocr_reused_tiles = 0
    # The immutable source describes the original browser capture. Only this
    # hydrated attempt may claim the new OCR result and its actual backend.
    for name in (
        "backend_id",
        "backend_mode",
        "hardware_path",
        "backend_reevaluate_after_s",
        "hardware_capabilities",
        "selected_ocr_policy",
        "selected_ocr_model",
        "ocr_model",
        "served_ocr_model",
        "ocr_use_fp8",
        "ocr_prompt_template",
        "ocr_max_tiles_in_flight",
        "ocr_global_max_concurrency",
        "ocr_ms",
        "stitch_ms",
        "ocr_quota",
        "ocr_local_service",
        "ocr_autotune",
        "dom_assist_summary",
        "dedup_summary",
        "semantic_post_summary",
        "semantic_post_ms",
        "embedding_model",
        "embedding_dim",
        "sections_embedded",
        "embedding_requested_model",
        "embedding_status",
    ):
        setattr(capture.manifest, name, None)
    for name in (
        "backend_reason_codes",
        "fallback_chain",
        "served_ocr_models",
        "ocr_batches",
        "ocr_failover_events",
        "dom_assists",
        "seam_marker_events",
        "dedup_events",
    ):
        setattr(capture.manifest, name, [])


def _persist_capture_artifacts(
    *,
    storage: Store,
    job_id: str,
    url: str,
    capture_result: CaptureResult,
    markdown: str,
    ocr_links: Sequence[LinkRecord],
    source_artifacts: list[dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    """Write one capture's artifacts in order outside the API event loop."""
    tile_artifacts = (
        source_artifacts
        if source_artifacts is not None
        else (
            _persist_capture_source_artifacts(
                storage=storage,
                job_id=job_id,
                capture_result=capture_result,
            )
        )
    )
    dom_snapshot = getattr(capture_result, "dom_snapshot", None)
    dom_path = None
    dom_links: Sequence[LinkRecord] = []
    base_url = (
        getattr(capture_result, "document_url", None)
        or getattr(capture_result.manifest, "url", None)
        or url
    )
    navigation = dict(getattr(capture_result.manifest, "navigation", {}) or {})
    if getattr(capture_result, "document_url", None):
        navigation["document_url"] = capture_result.document_url
    capture_result.manifest.source_metadata = source_identity(url, {"navigation": navigation})
    if dom_snapshot:
        dom_path = storage.dom_snapshot_path(job_id=job_id)
    dom_overlay = getattr(capture_result, "dom_overlay", None)
    dom_source: Any = dom_path if dom_path is not None else dom_snapshot
    if dom_source is not None:
        try:
            retained = dom_path.read_bytes() if isinstance(dom_path, Path) else None
            soup = parse_dom_snapshot(retained if retained is not None else dom_source)
            if retained is not None:
                capture_result.manifest.source_metadata = retained_source_metadata(
                    soup,
                    retained,
                    capture_result.manifest.source_metadata,
                )
            dom_links = list(extract_links_from_dom(soup, base_url=base_url))
        except Exception as exc:  # pragma: no cover - log and continue
            LOGGER.warning("Failed to extract DOM links for %s: %s", job_id, exc)
    if dom_overlay:
        # The final DOM can have recycled earlier visible anchors. Keep those
        # observed targets; let the final snapshot supply fuller metadata for
        # duplicate URLs when the existing blend deduplicates them.
        dom_links = [
            *extract_links_from_dom_boxes(dom_overlay, base_url=base_url),
            *dom_links,
        ]
    if markdown and (dom_links or base_url):
        try:
            markdown, ocr_links = resolve_and_extract_markdown_links(
                markdown,
                base_url=base_url,
                dom_links=dom_links,
            )
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.warning("Failed to normalize markdown links for %s: %s", job_id, exc)
    blended_links: Sequence[LinkRecord] = []
    if navigation.get("renderer") == "pdfium" and navigation.get("pdf_links"):
        blended_links = blend_pdf_with_ocr(dict(navigation["pdf_links"]), ocr_links)
    elif dom_links or ocr_links:
        blended_links = list(blend_dom_with_ocr(dom_links=dom_links, ocr_links=ocr_links))
    if markdown and blended_links:
        markdown = append_links_appendix(markdown, blended_links)
    manifest = capture_result.manifest
    manifest.embedding_requested_model = global_settings.embedders.default_model
    manifest.embedding_model = None
    manifest.embedding_dim = None
    manifest.sections_embedded = 0
    manifest.embedding_status = "empty"
    # Persist even an empty document: result.md and bundles still need their
    # canonical artifact. An empty index clears old vectors without loading a
    # model or contacting a provider.
    storage.write_markdown(job_id=job_id, content=markdown, index_sections=False)
    if isinstance(storage, Store):
        # Word positions have done their work; citations only claim whole lines.
        storage.write_ocr_layout(
            job_id=job_id,
            layout=[
                {
                    **row,
                    "lines": [
                        {key: value for key, value in line.items() if key != "words"}
                        for line in row["lines"]
                    ],
                }
                for row in capture_result.ocr_layout
            ],
        )
    try:
        count = storage.index_markdown(
            job_id=job_id,
            markdown=markdown,
            model=manifest.embedding_requested_model,
            tiles_total=manifest.tiles_total,
        )
        if count:
            run = storage.fetch_run(job_id)
            if run is None or run.embedding_model is None or run.embedding_dim is None:
                raise RuntimeError("Committed embedding metadata is missing")
            manifest.embedding_model = run.embedding_model
            manifest.embedding_dim = run.embedding_dim
            manifest.sections_embedded = count
            manifest.embedding_status = "indexed"
    except Exception as exc:
        # Provider exception text can contain credentials or captured input.
        LOGGER.warning("Capture indexing failed for %s: error=%s", job_id, type(exc).__name__)
        manifest.embedding_status = "failed"
        manifest.warnings.append(
            CaptureWarningEntry(
                code="embedding-failed",
                message="Markdown was saved, but automatic section indexing failed; retry indexing.",
                count=1,
                threshold=1,
            )
        )
    append_warning_log(job_id=job_id, url=url, manifest=manifest)
    if blended_links:
        serialized_links = serialize_links(blended_links)
        write_links = getattr(storage, "write_links", None)
        if callable(write_links):
            storage.write_links(job_id=job_id, links=serialized_links)
        insert_links = getattr(storage, "insert_links", None)
        if callable(insert_links) and not isinstance(storage, Store):
            try:
                insert_links(job_id=job_id, links=serialized_links)
            except Exception as exc:  # pragma: no cover - defensive logging
                LOGGER.warning("Failed to insert LinkRecord rows for %s: %s", job_id, exc)
    if isinstance(storage, Store):
        manifest.artifact_sha256 = storage.capture_file_hashes(job_id)
    storage.write_manifest(job_id=job_id, manifest=manifest)
    return tile_artifacts


def _persist_capture_source_artifacts(
    *,
    storage: Store,
    job_id: str,
    capture_result: CaptureResult,
) -> list[dict[str, object]]:
    """Publish the captured-source inspection view without requiring Markdown."""
    manifest = capture_result.manifest
    navigation = dict(manifest.navigation)
    if capture_result.document_url:
        navigation["document_url"] = capture_result.document_url
    manifest.source_metadata = source_identity(manifest.url, {"navigation": navigation})
    if capture_result.dom_snapshot is not None:
        path = storage.write_dom_snapshot(job_id=job_id, html=capture_result.dom_snapshot)
        if path is not None:
            retained = path.read_bytes()
            manifest.source_metadata = retained_source_metadata(
                parse_dom_snapshot(retained),
                retained,
                manifest.source_metadata,
            )
    storage.write_dom_overlay(
        job_id=job_id,
        overlay=[
            # Plain blocks, icons and the lines of links only helped with reading. Citations need the
            # elements with a meaning.
            {key: value for key, value in box.items() if key != "lines"}
            if box.get("source") in ("a", "code")
            else box
            for box in capture_result.dom_overlay
            if box.get("source") not in ("block", "icon")
        ],
    )
    if capture_result.abandoned_tiles:
        artifacts = storage.write_tiles(
            job_id=job_id,
            tiles=capture_result.tiles,
            abandoned_tiles=capture_result.abandoned_tiles,
        )
    else:
        artifacts = storage.write_tiles(job_id=job_id, tiles=capture_result.tiles)
    # A completed publication receipt also requires out.md and links.json.
    # Those hashes belong to final persistence, not this source-only view.
    manifest.artifact_sha256 = {}
    storage.write_manifest(job_id=job_id, manifest=manifest)
    return artifacts


async def _default_webhook_sender(url: str, payload: dict[str, Any]) -> None:
    """Webhook HTTP POST without signing; delivery failures propagate."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if isinstance(payload.get("delivery_id"), str):
        headers["X-MDWB-Delivery-ID"] = payload["delivery_id"]
    await _post_webhook(url, body, headers)


async def _post_webhook(url: str, body: bytes, headers: dict[str, str]) -> None:
    policy = _WEBHOOK_NETWORK_POLICY.get() or network_policy(global_settings, owner=current_owner())
    backend = PinnedNetworkBackend(policy)
    try:
        validate_network_url(url)
        normalized = httpx.URL(url)
        headers = {**headers, "Host": normalized.netloc.decode("ascii")}
        # The original URL remains HTTP Host/TLS SNI; only the TCP destination
        # is pinned by the backend. No ambient proxy or redirect is consulted.
        # Per-read timeouts do not bound a peer trickling response headers.
        # DNS, connection, request and response headers share one deadline.
        async with (
            asyncio.timeout(_WEBHOOK_DELIVERY_TIMEOUT_SECONDS),
            httpcore.AsyncConnectionPool(network_backend=backend, http2=True) as client,
        ):
            async with client.stream(
                "POST",
                str(normalized),
                content=body,
                headers=list(headers.items()),
                extensions={"timeout": {"connect": 10, "read": 10, "write": 10, "pool": 10}},
            ) as response:
                if not 200 <= response.status < 300:
                    retryable = response.status in {408, 425, 429} or 500 <= response.status < 600
                    retry_after = None
                    for name, value in response.headers:
                        if name.lower() == b"retry-after" and value.isdigit():
                            retry_after = min(300.0, float(value[:10]))
                    raise WebhookDeliveryError(
                        "http_status",
                        retryable=retryable,
                        status=response.status,
                        retry_after=retry_after,
                    )
    except Exception as exc:
        LOGGER.warning(
            "Webhook delivery failed: error=%s policy=%s reasons=%s",
            type(exc).__name__,
            backend.summary(),
            backend.denials,
        )
        raise


def build_signed_webhook_sender(secret: str, *, version: str = "v1") -> WebhookSender:
    """Return a webhook sender that signs payloads using HMAC-SHA256."""

    secret_bytes = secret.encode("utf-8")

    async def _sender(url: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        signature = hmac.new(secret_bytes, body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-MDWB-Signature": f"{version}={signature}",
        }
        if isinstance(payload.get("delivery_id"), str):
            headers["X-MDWB-Delivery-ID"] = payload["delivery_id"]
        await _post_webhook(url, body, headers)

    return _sender


def _stitch_capture_markdown(
    *, capture_result: CaptureResult, chunks: Sequence[str], job_id: str
) -> StitchResult:
    """Prepare DOM evidence and stitch OCR output without mutating job state."""
    dom_headings = None
    dom_overlays = None
    dom_snapshot = capture_result.dom_snapshot
    pdf = capture_result.manifest.browser_transport == "pdfium"
    tesseract_text = (
        getattr(capture_result.manifest, "selected_ocr_policy", None) == "tesseract" and not pdf
    )
    # For plain text, only the boxes actually observed in each captured
    # viewport can support a heading. The final HTML may have changed.
    if dom_snapshot and not tesseract_text:
        try:
            dom_headings = extract_headings_from_html(dom_snapshot)
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.warning("Failed to parse DOM headings for %s: %s", job_id, exc)
        try:
            dom_overlays = list(extract_dom_text_overlays(dom_snapshot))
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.warning("Failed to parse DOM overlays for %s: %s", job_id, exc)
    raw_dom_boxes = getattr(capture_result, "dom_overlay", None)
    if raw_dom_boxes:
        try:
            box_overlays = overlays_from_dom_boxes(raw_dom_boxes)
            if dom_overlays:
                dom_overlays = box_overlays + list(dom_overlays)
            else:
                dom_overlays = box_overlays
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.warning("Failed to parse DOM overlay boxes for %s: %s", job_id, exc)
    rows = {row["tile_index"]: row for row in getattr(capture_result, "ocr_layout", None) or ()}
    layouts = [rows.get(tile.index) for tile in capture_result.tiles]
    corrected: list[DomAssistEntry] = []
    if pdf:
        # A PDF has lines instead of elements, and only Tesseract says where the words were.
        chunks, corrected = read_pdf_text(chunks, capture_result.tiles, layouts, dom_overlays or ())
        dom_overlays = None
    stitched = stitch_markdown(
        chunks,
        capture_result.tiles,
        ocr_layouts=layouts if tesseract_text else None,
        deduplicate_overlaps=False if pdf else None,
        tesseract_text=tesseract_text,
        dom_headings=dom_headings,
        dom_overlays=dom_overlays,
        job_id=job_id,
    )
    stitched.dom_assists[:0] = corrected
    return stitched


async def _in_page_language(settings: Settings, capture: CaptureResult) -> Settings:
    """Choose Tesseract's languages by the page's text, and note in the manifest what it can't read."""
    from app.tesseract import TesseractError, scripts_of

    manifest = capture.manifest
    try:
        if manifest.browser_transport == "pdfium":
            found: Any = manifest.navigation.get("pdf_scripts") or []
            visible: Any = manifest.navigation.get("pdf_visible_text") or 0
            settings, unreadable = await settings_for_page(
                settings,
                [(script, share, language) for script, share, language in found],
                pdf=[tile.png_bytes for tile in capture.tiles],
                corrected=visible >= 0.9,
            )
        else:
            text = "\n".join(str(box.get("text") or "") for box in capture.dom_overlay)
            settings, unreadable = await settings_for_page(
                settings, scripts_of(text, manifest.source_metadata.get("language"))
            )
    except TesseractError:
        return settings  # Reading the first picture tells what is wrong.
    _note_unreadable(manifest, unreadable)
    return settings


async def _in_more_languages(
    settings: Settings, capture: CaptureResult, layouts: Sequence[dict[str, Any] | None]
) -> Settings:
    """Add the languages of the lines of a scan that Tesseract was unsure of."""
    from app.tesseract import TesseractError

    manifest = capture.manifest
    visible: Any = manifest.navigation.get("pdf_visible_text") or 0
    # The text of other PDFs and of web pages tells all their languages.
    if (
        manifest.browser_transport != "pdfium"
        or visible >= 0.9
        or any(warning.code == "ocr-language-missing" for warning in manifest.warnings)
    ):
        return settings
    try:
        settings, unreadable = await settings_for_unsure_lines(
            settings, [tile.png_bytes for tile in capture.tiles], layouts
        )
    except TesseractError:
        return settings
    _note_unreadable(manifest, unreadable)
    return settings


def _note_unreadable(manifest: CaptureManifest, unreadable: list[tuple[str, float]]) -> None:
    for failure, share in unreadable:
        if failure not in manifest.validation_failures:
            manifest.validation_failures.append(failure)
            manifest.warnings.append(
                CaptureWarningEntry("ocr-language-missing", failure, round(100 * share, 1), 10.0)
            )


def _note_uncertain_pdf(
    manifest: CaptureManifest, layouts: Sequence[dict[str, Any] | None]
) -> None:
    """Say so if Tesseract could hardly read a PDF. A web page's own text corrects what it misread."""
    from app.tesseract import LEAST_CERTAINTY, certainty

    sure = certainty(layouts)
    if (
        manifest.browser_transport != "pdfium"
        or sure >= LEAST_CERTAINTY
        or any(warning.code == "ocr-language-missing" for warning in manifest.warnings)
    ):
        return
    failure = (
        f"Tesseract was unsure of most words in this PDF ({sure:.0f} of 100 on average), so much of "
        "the text is wrong. Either the scan is hard to read, or it is in a language that wasn't "
        "recognized: then set MDWB_TESSERACT_LANGUAGE to it and capture the PDF again."
    )
    if failure not in manifest.validation_failures:
        manifest.validation_failures.append(failure)
        manifest.warnings.append(
            CaptureWarningEntry("ocr-uncertain", failure, round(sure, 1), LEAST_CERTAINTY)
        )


async def _run_ocr_pipeline(
    *,
    job_id: str,
    capture_result: CaptureResult,
    request: JobCreateRequest | None = None,
    config: CaptureConfig | None = None,
    capacity_db_path: Path | None = None,
    checkpoint_store: OCRCheckpointStore | None = None,
    early: EarlyReader | None = None,
) -> tuple[str, int | None, int | None, Sequence[LinkRecord]]:
    """Submit tiles to the selected OCR/vision API and stitch the Markdown."""

    tiles = capture_result.tiles
    if not tiles:
        return "", None, None, []

    total_tiles = len(tiles)
    requests: list[OCRRequest] = [
        OCRRequest(tile_id=f"{job_id}-tile-{tile.index:04d}", tile_bytes=tile.png_bytes)
        for tile in tiles
    ]
    ocr_start = time.perf_counter()
    effective_settings = settings_for_policy(
        global_settings, request.ocr_policy if request else None
    )
    if capacity_db_path is not None:
        # The executing Store defines the worker namespace, including isolated
        # deployments and tests. A global/default database would split capacity
        # from the capture workers that actually own this job.
        effective_settings = replace(
            effective_settings,
            storage=replace(effective_settings.storage, db_path=capacity_db_path),
        )

    effective_settings = await _in_page_language(effective_settings, capture_result)

    def report_progress(done: int, total: int) -> None:
        if config:
            config.report_stage("OCR_WAITING", done, total)

    preview_generation: str | None = None
    preview_attempt: int | None = None
    previewed: set[int] = set()

    def report_preview(event: str, data: dict[str, Any]) -> None:
        nonlocal preview_generation, preview_attempt
        if config is None or config.preview_callback is None:
            return
        if event == "markdown-reset":
            preview_generation = uuid4().hex
            preview_attempt = data["backend_attempt"]
            previewed.clear()
            config.preview_callback(
                event,
                {
                    "generation": preview_generation,
                    "backend_attempt": preview_attempt,
                    "backend_id": data["backend_id"],
                    "total_tiles": total_tiles,
                    "incomplete": True,
                    "max_tiles": PREVIEW_TILE_LIMIT,
                    "max_tile_bytes": PREVIEW_TILE_BYTES,
                },
            )
            return
        index = data.get("request_index")
        if (
            event != "markdown-chunk"
            or preview_generation is None
            or data.get("backend_attempt") != preview_attempt
            or not isinstance(index, int)
            or not 0 <= index < min(total_tiles, PREVIEW_TILE_LIMIT)
            or index in previewed
            or data.get("tile_id") != requests[index].tile_id
            or not isinstance(data.get("markdown"), str)
        ):
            return
        tile = tiles[index]
        original = data["markdown"]
        markdown = (
            original[:PREVIEW_TILE_BYTES]
            .encode("utf-8", errors="replace")[:PREVIEW_TILE_BYTES]
            .decode("utf-8", errors="ignore")
        )
        previewed.add(index)
        config.preview_callback(
            event,
            {
                "generation": preview_generation,
                "backend_attempt": preview_attempt,
                "index": index,
                "tile_index": tile.index,
                "tile_id": requests[index].tile_id,
                "source_sha256": tile.sha256,
                "source_y_offset": tile.source_y_offset,
                "viewport_y_offset": tile.viewport_y_offset,
                "width": tile.width,
                "height": tile.height,
                "scale": tile.scale,
                "markdown": markdown,
                "incomplete": True,
                "truncated": bool(data.get("truncated")) or markdown != original,
            },
        )

    if config:
        config.report_stage("OCR_WAITING", 0, total_tiles)
    submission_options: dict[str, Any] = {}
    if config is not None and config.preview_callback is not None:
        submission_options["on_preview"] = report_preview
    if checkpoint_store is not None:
        submission_options["checkpoint_store"] = checkpoint_store
    if early is not None:
        submission_options["early"] = early
    for last in (False, True):
        ocr_output = await submit_tiles(
            requests=requests,
            settings=effective_settings,
            on_progress=report_progress,
            **submission_options,
        )
        if last or not ocr_output.ocr_layouts:
            break
        more = await _in_more_languages(effective_settings, capture_result, ocr_output.ocr_layouts)
        if more.ocr.tesseract_language == effective_settings.ocr.tesseract_language:
            break
        effective_settings = more
    capture_result.ocr_layout = []
    if ocr_output.ocr_layouts:
        if len(ocr_output.ocr_layouts) != len(tiles):
            raise ValueError("OCR line evidence does not match the captured tiles")
        for tile, layout in zip(tiles, ocr_output.ocr_layouts, strict=True):
            if layout is None:
                continue
            if (layout["width"], layout["height"]) != (tile.width, tile.height):
                raise ValueError("OCR line geometry disagrees with the captured tile")
            capture_result.ocr_layout.append(
                {
                    "tile_index": tile.index,
                    "tile_sha256": tile.sha256,
                    **layout,
                }
            )
        _note_uncertain_pdf(capture_result.manifest, ocr_output.ocr_layouts)
    capture_result.manifest.requested_ocr_policy = request.ocr_policy if request else None
    capture_result.manifest.selected_ocr_model = effective_settings.ocr.model
    capture_result.manifest.selected_ocr_policy = (
        effective_settings.ocr.backend
        if effective_settings.ocr.local_engine
        else effective_settings.ocr.model
    )
    capture_result.manifest.ocr_model = effective_settings.ocr.model
    capture_result.manifest.ocr_use_fp8 = effective_settings.ocr.use_fp8
    capture_result.manifest.ocr_global_max_concurrency = (
        effective_settings.ocr.global_max_concurrency
    )
    capture_result.manifest.ocr_prompt_template = ocr_output.prompt_template
    capture_result.manifest.served_ocr_models = sorted(
        {batch.served_model for batch in ocr_output.batches if batch.served_model}
    )
    ocr_ms = int((time.perf_counter() - ocr_start) * 1000)
    _apply_ocr_metadata(capture_result.manifest, ocr_output)

    stitch_start = time.perf_counter()
    if config:
        config.report_stage("STITCHING")
    # Drain the CPU task before propagating cancellation. The owning capture
    # retains its admission slot until the thread exits, so repeated cancels
    # cannot accumulate untracked DOM parsers or stitchers in the executor.
    stitch_result = await _await_admitted_task(
        asyncio.create_task(
            asyncio.to_thread(
                _stitch_capture_markdown,
                capture_result=capture_result,
                chunks=ocr_output.markdown_chunks,
                job_id=job_id,
            )
        )
    )
    markdown = stitch_result.markdown
    dom_assists = stitch_result.dom_assists
    seam_events = stitch_result.seam_marker_events
    dedup_events = getattr(stitch_result, "dedup_events", None) or []
    if dom_assists:
        capture_result.manifest.dom_assists = [
            {
                "tile_index": entry.tile_index,
                "line": entry.line,
                "reason": entry.reason,
                "dom_text": entry.dom_text,
                "original_text": entry.original_text,
            }
            for entry in dom_assists
        ]
        summary = summarize_dom_assists(
            capture_result.manifest.dom_assists,
            tiles_total=getattr(capture_result.manifest, "tiles_total", None),
        )
        if summary:
            manifest_any = cast(Any, capture_result.manifest)
            manifest_any.dom_assist_summary = summary
    if seam_events:
        capture_result.manifest.seam_marker_events = [
            {
                "prev_tile_index": event.prev_tile_index,
                "curr_tile_index": event.curr_tile_index,
                "seam_hash": event.seam_hash,
                "prev_overlap_hash": event.prev_overlap_hash,
                "curr_overlap_hash": event.curr_overlap_hash,
            }
            for event in seam_events
        ]
    if dedup_events:
        manifest_any = cast(Any, capture_result.manifest)
        manifest_any.dedup_events = [
            event.to_dict() if hasattr(event, "to_dict") else asdict(event)
            for event in dedup_events
        ]
        manifest_any.dedup_summary = summarize_dedup_events(dedup_events)
    stitch_ms = int((time.perf_counter() - stitch_start) * 1000)

    # Honors request-level semantic_post_enabled + max_chars; decouple provides endpoint/model/key.
    sem_cfg = resolve_semantic_post_settings(
        enabled_override=bool(getattr(request, "semantic_post_enabled", False)),
        max_chars_override=getattr(request, "semantic_post_max_chars", None),
    )
    semantic_settings = SemanticPostSettings(
        enabled=sem_cfg.enabled,
        endpoint=sem_cfg.endpoint,
        model=sem_cfg.model,
        api_key=sem_cfg.api_key,
        timeout_ms=sem_cfg.timeout_ms,
        max_chars=sem_cfg.max_chars,
    )
    stitched = markdown
    if semantic_settings.enabled:
        sem_start = time.perf_counter()
        sem_result = await apply_semantic_post(
            markdown=markdown,
            manifest=capture_result.manifest,
            job_id=job_id,
            settings=semantic_settings,
        )
        markdown = sem_result.markdown
        capture_result.manifest.semantic_post_summary = sem_result.summary
        capture_result.manifest.semantic_post_ms = int((time.perf_counter() - sem_start) * 1000)

    base_url = getattr(capture_result.manifest, "url", None)
    # Links that the page itself gave to recognized text weren't read from its picture.
    read = stitched if "<!-- inline: " in stitched else markdown
    ocr_links = await _await_admitted_task(
        asyncio.create_task(asyncio.to_thread(extract_links_from_markdown, read, base_url=base_url))
    )
    return markdown, ocr_ms, stitch_ms, ocr_links


def _apply_ocr_metadata(manifest: CaptureManifest, result: SubmitTilesResult) -> None:
    """Embed OCR telemetry + quota data into the capture manifest."""

    manifest.ocr_reused_tiles = result.reused_tiles
    manifest.ocr_batches = [
        {
            "tile_ids": list(batch.tile_ids),
            "latency_ms": batch.latency_ms,
            "status_code": batch.status_code,
            "request_id": batch.request_id,
            "payload_bytes": batch.payload_bytes,
            "attempts": batch.attempts,
            "requested_model": batch.requested_model,
            "served_model": batch.served_model,
            "usage": dict(batch.usage),
            "reused": batch.reused,
        }
        for batch in result.batches
    ]
    substitutions = [
        batch
        for batch in result.batches
        if batch.requested_model
        and batch.served_model
        and batch.requested_model != batch.served_model
    ]
    for batch in substitutions:
        manifest.warnings.append(
            CaptureWarningEntry(
                code="ocr-model-substitution",
                message=(
                    f"Provider reported {batch.served_model} for requested {batch.requested_model}; "
                    "this output does not establish availability or quality of the requested model."
                ),
                count=len(batch.tile_ids),
                threshold=0,
            )
        )
    manifest.backend_id = result.backend.backend_id
    manifest.backend_mode = result.backend.backend_mode
    manifest.hardware_path = result.backend.hardware_path
    manifest.backend_reason_codes = list(result.backend.reason_codes)
    manifest.backend_reevaluate_after_s = result.backend.reevaluate_after_s
    manifest.fallback_chain = list(result.backend.fallback_chain)
    manifest.hardware_capabilities = result.host_capabilities
    manifest.ocr_local_service = result.local_service
    manifest.ocr_failover_events = [event.to_dict() for event in result.failover_events]
    manifest.served_ocr_model = result.served_model
    manifest.ocr_quota = {
        "limit": result.quota.limit,
        "used": result.quota.used,
        "threshold_ratio": result.quota.threshold_ratio,
        "warning_triggered": result.quota.warning_triggered,
    }
    if result.autotune:
        manifest.ocr_autotune = result.autotune.to_dict()
    if result.quota.warning_triggered and result.quota.limit and result.quota.used is not None:
        manifest.warnings.append(
            CaptureWarningEntry(
                code="ocr-quota",
                message="Hosted OCR usage exceeded 70% of configured daily quota.",
                count=float(result.quota.used),
                threshold=float(result.quota.limit),
            )
        )


def _build_replay_metadata(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize a replay request for event logs/webhooks."""

    summary: dict[str, Any] = {
        "source_job_id": manifest.get("job_id"),
        "source_url": manifest.get("url"),
        "source_profile_id": manifest.get("profile_id"),
    }
    environment = manifest.get("environment")
    if isinstance(environment, Mapping):
        summary["source_cft_version"] = environment.get("cft_version")
        summary["source_cft_label"] = environment.get("cft_label")
        summary["source_playwright_version"] = environment.get("playwright_version")
    try:
        digest = hashlib.sha1(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()
    except Exception:  # pragma: no cover - defensive guard for unexpected payloads
        digest = None
    if digest:
        summary["manifest_sha1"] = digest[:12]
    return {key: value for key, value in summary.items() if value not in (None, "", [])}


def _effective_settings_for_config(
    settings: Settings,
    config: CaptureConfig | None,
) -> Settings:
    """Apply a capture-level OCR override when the config still carries one.

    Origin selects the model through ``settings_for_policy`` before the config
    is built. Configs without those fields return ``settings`` unchanged.
    """
    if config is None:
        return settings
    policy_name = getattr(config, "ocr_policy", None)
    if isinstance(policy_name, str) and policy_name.strip():
        try:
            return settings_for_policy(settings, policy_name)
        except Exception:
            pass
    effective_model = getattr(config, "ocr_model", None) or settings.ocr.model
    effective_fp8 = getattr(config, "ocr_use_fp8", None)
    if effective_fp8 is None:
        effective_fp8 = settings.ocr.use_fp8
    max_tiles = getattr(config, "ocr_max_tiles_in_flight", None)
    effective_max = (
        max(settings.ocr.min_concurrency, int(max_tiles))
        if max_tiles is not None
        else settings.ocr.max_concurrency
    )
    if (
        effective_model == settings.ocr.model
        and bool(effective_fp8) == bool(settings.ocr.use_fp8)
        and effective_max == settings.ocr.max_concurrency
    ):
        return settings
    return replace(
        settings,
        ocr=replace(
            settings.ocr,
            model=str(effective_model),
            use_fp8=bool(effective_fp8),
            max_concurrency=effective_max,
        ),
    )


def _build_capture_config(request: JobCreateRequest, settings: Settings) -> CaptureConfig:
    pdf = uses_pdf_capture(request.url, request.capture_mode)
    if not pdf:
        resolve_browser_transport(settings.browser.browser_transport)
    if settings.ocr.remote_provider:
        from app.remote_ocr import remote_endpoint, remote_headers
        from app.settings import resolve_ocr_backend_defaults

        _, backend_mode, _, _, _ = resolve_ocr_backend_defaults(settings.ocr)
        # Configuration failures must be reported before scheduling a browser.
        # The runtime binary is resolved on the eventual execution host.
        remote_endpoint(settings=settings.ocr, backend_mode=backend_mode)
        remote_headers(settings=settings.ocr, backend_mode=backend_mode)
    viewport_width = request.viewport_width or settings.browser.viewport_width
    viewport_height = request.viewport_height or settings.browser.viewport_height
    device_scale_factor = request.device_scale_factor or settings.browser.device_scale_factor
    color_scheme = (request.color_scheme or settings.browser.color_scheme or "light").lower()
    if color_scheme not in {"light", "dark"}:
        color_scheme = "light"
    policy_name = settings.ocr.backend if settings.ocr.local_engine else request.ocr_policy
    policy = resolve_model_policy(policy_name) if policy_name else None
    limit = policy.long_side_px if policy else settings.browser.long_side_px
    default_size = min(settings.browser.long_side_px, limit) if settings.ocr.local_engine else limit
    if settings.ocr.backend == "tesseract":
        # Vision models want tiles shrunk to their input size; Tesseract misreads shrunken text.
        default_size = min(max(default_size, viewport_width * device_scale_factor), limit)
    if pdf or (request.capture_mode == "auto" and not request.profile_id):
        from app.pdf_raster import MAX_PDF_LONG_SIDE

        limit = min(limit, MAX_PDF_LONG_SIDE)
        default_size = min(default_size, limit)
    long_side_px = request.long_side_px or default_size
    if long_side_px > limit:
        raise ValueError(f"long_side_px exceeds selected model policy limit {limit}")
    if not pdf and long_side_px <= settings.browser.tile_overlap_px:
        raise ValueError("long_side_px must exceed the configured tile overlap")
    return CaptureConfig(
        url=request.url,
        capture_mode=request.capture_mode,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        device_scale_factor=device_scale_factor,
        color_scheme=color_scheme,
        reduced_motion=True,
        profile_id=request.profile_id,
        long_side_px=long_side_px,
        ocr_policy=policy_name or settings.ocr.model,
        ocr_model=settings.ocr.model,
        ocr_use_fp8=settings.ocr.use_fp8,
        ocr_max_tiles_in_flight=settings.ocr.max_concurrency,
        semantic_post_enabled=request.semantic_post_enabled,
        semantic_post_max_chars=request.semantic_post_max_chars,
    )


def _build_reprocess_config(request: JobCreateRequest, settings: Settings) -> CaptureConfig:
    """Select OCR for fixed pixels without applying browser tiling constraints."""
    if settings.ocr.remote_provider:
        from app.remote_ocr import remote_endpoint, remote_headers
        from app.settings import resolve_ocr_backend_defaults

        _, backend_mode, _, _, _ = resolve_ocr_backend_defaults(settings.ocr)
        remote_endpoint(settings=settings.ocr, backend_mode=backend_mode)
        remote_headers(settings=settings.ocr, backend_mode=backend_mode)
    policy_name = settings.ocr.backend if settings.ocr.local_engine else request.ocr_policy
    policy = resolve_model_policy(policy_name) if policy_name else None
    # Saved render options describe the original capture. The selected model
    # limit is checked against actual PNG dimensions; no tile is rescaled.
    limit = policy.long_side_px if policy else settings.browser.long_side_px
    return CaptureConfig(
        url=request.url,
        capture_mode=request.capture_mode,
        viewport_width=request.viewport_width or settings.browser.viewport_width,
        viewport_height=request.viewport_height or settings.browser.viewport_height,
        device_scale_factor=request.device_scale_factor or settings.browser.device_scale_factor,
        color_scheme=request.color_scheme or settings.browser.color_scheme or "light",
        reduced_motion=True,
        profile_id=request.profile_id,
        long_side_px=limit,
        ocr_policy=policy_name or settings.ocr.model,
        ocr_model=settings.ocr.model,
        ocr_use_fp8=settings.ocr.use_fp8,
        ocr_max_tiles_in_flight=settings.ocr.max_concurrency,
        semantic_post_enabled=request.semantic_post_enabled,
        semantic_post_max_chars=request.semantic_post_max_chars,
    )


_OCR_PROMPT_VERSION = "v8_plain_text_accepted"


def _build_cache_seed(
    *,
    config: CaptureConfig,
    settings: Settings,
    captured_profile: tuple[str, str | None] | None = None,
    reprocess_source_sha256: str | None = None,
) -> str:
    """Build the capture and requested OCR configuration identity."""

    owner = config.owner if config.owner is not None else current_owner()
    pdf = uses_pdf_capture(config.url, config.capture_mode)
    payload: dict[str, Any] = {
        "url": normalize_capture_url(config.url),
        "url_identity_version": CAPTURE_URL_IDENTITY_VERSION,
        "capture_pipeline_version": CAPTURE_PIPELINE_VERSION,
        "long_side_px": config.long_side_px or settings.browser.long_side_px,
        "ocr_model": settings.ocr.model,
        "ocr_use_fp8": settings.ocr.use_fp8,
        "ocr_prompt_version": _OCR_PROMPT_VERSION,  # Bump when OCR prompt/model changes
        "embedding_backend": settings.embedders.default_model,
        "semantic_post": {
            "enabled": config.semantic_post_enabled,
            "max_chars": config.semantic_post_max_chars,
        },
        "profile_id": config.profile_id or "",
        "owner_key": owner,
        "network_policy": network_policy(settings, owner=owner).summary(),
    }
    if config.capture_mode != "screenshot":
        payload["capture_mode"] = config.capture_mode
    from app.pdf_capture import AUTO_DETECT_VERSION, renderer_version

    # The live response selects the renderer. Keep both versions even for a web page, so an entry
    # from before can't hide a PDF, or reuse pages from another PDFium build.
    payload["pypdfium2_version"] = renderer_version()
    if config.capture_mode == "auto" and not pdf and not config.profile_id:
        payload["pdf_detection"] = AUTO_DETECT_VERSION
    if pdf:
        payload["browser_transport"] = "pdfium"
    else:
        payload.update(
            {
                "cft_version": settings.browser.cft_version,
                "browser_transport": resolve_browser_transport(settings.browser.browser_transport),
                "browser_channel_preferences": settings.browser.playwright_channel,
                "cft_executable": str(settings.browser.cft_executable)
                if settings.browser.cft_executable
                else None,
                "viewport": {
                    "width": config.viewport_width,
                    "height": config.viewport_height,
                    "device_scale_factor": config.device_scale_factor,
                    "color_scheme": config.color_scheme,
                },
                "viewport_overlap_px": settings.browser.viewport_overlap_px,
                "tile_overlap_px": settings.browser.tile_overlap_px,
                "scroll_settle_ms": getattr(settings.browser, "scroll_settle_ms", 350),
                "screenshot_style_hash": effective_screenshot_hash(config, settings.browser),
                "mask_selectors": list(settings.browser.screenshot_mask_selectors),
            }
        )
    if reprocess_source_sha256 is not None:
        payload["reprocess_source_sha256"] = reprocess_source_sha256
    if settings.embedders.default_model == "openai-compatible":
        # Credentials do not define a vector space. Model and endpoint changes
        # do, so they must not reuse a capture with the old semantic index.
        endpoint = urlparse(settings.embedders.openai_base_url)
        payload["embedding_provider"] = {
            "model": settings.embedders.openai_embedding_model,
            "endpoint": urlunparse(
                (
                    endpoint.scheme,
                    endpoint.netloc.rsplit("@", 1)[-1],
                    endpoint.path.rstrip("/"),
                    "",
                    "",
                    "",
                )
            ),
        }
    if settings.ocr.backend == "focr":
        payload["focr_executable"] = settings.ocr.focr_executable
        payload["focr_model"] = settings.ocr.focr_model
    elif settings.ocr.backend == "tesseract":
        payload["tesseract"] = {
            "executable": settings.ocr.tesseract_executable,
            "language": settings.ocr.tesseract_language,
            "protocol": "tesseract-tsv-v8",
        }
    elif not settings.ocr.remote_provider:
        payload["compatible_ocr_routes"] = compatible_ocr_cache_fingerprints(settings)
    if settings.ocr.remote_provider:
        from app.remote_ocr import OCR_PROMPT, remote_endpoint
        from app.settings import resolve_ocr_backend_defaults

        _, backend_mode, _, _, provider = resolve_ocr_backend_defaults(settings.ocr)
        payload["native_ocr"] = {
            "provider": provider,
            "protocol": backend_mode,
            "endpoint": remote_endpoint(settings=settings.ocr, backend_mode=backend_mode),
            "prompt_sha256": hashlib.sha256(OCR_PROMPT.encode("utf-8")).hexdigest(),
            "max_output_tokens": settings.ocr.remote.max_output_tokens,
            "reasoning_effort": settings.ocr.remote.reasoning_effort,
            "transport": settings.ocr.remote.transport,
        }
    try:
        from app.blocklist import cached_blocklist

        bl_path = getattr(settings.browser, "blocklist_path", None)
        if bl_path and not pdf:
            blocklist = cached_blocklist(str(bl_path))
            payload["blocklist_version"] = str(blocklist.version or "")
            payload["blocklist_selectors"] = list(blocklist.selectors_for_url(config.url))
    except Exception:
        pass
    if config.profile_id:
        # Admission and capture bind one immutable authentication revision.
        # Finalization adds the observed browser build without rereading state
        # refreshed by this capture, another worker, or a concurrent import.
        if captured_profile is not None:
            if captured_profile[0] != config.profile_id:
                raise ValueError("Captured profile does not match the request")
            payload["profile_state_sha256"] = captured_profile[1]
        else:
            snapshot = (
                bind_profile_snapshot(config, settings.storage.profiles_root)
                if config.profile_snapshot is not None
                else read_profile(settings.storage.profiles_root, config.profile_id, owner=owner)
            )
            assert snapshot is not None
            payload["profile_state_sha256"] = snapshot.revision
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _build_runtime_cache_key(
    *,
    cache_seed: str,
    backend_id: str,
    backend_mode: str,
    hardware_path: str,
    fallback_chain: Sequence[str],
    served_ocr_model: str | None = None,
    ocr_model: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "cache_seed": cache_seed,
        "ocr_backend_id": backend_id,
        "ocr_backend_mode": backend_mode,
        "ocr_hardware_path": hardware_path,
        "ocr_fallback_chain": [entry for entry in fallback_chain if entry],
    }
    if (
        served_ocr_model
        and ocr_model
        and str(served_ocr_model).strip()
        and str(ocr_model).strip()
        and str(served_ocr_model).strip() != str(ocr_model).strip()
    ):
        payload["served_ocr_model"] = str(served_ocr_model).strip()
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _build_cache_key(*, config: CaptureConfig, settings: Settings) -> str:
    cache_seed = config.cache_seed or _build_cache_seed(config=config, settings=settings)
    effective_settings = _effective_settings_for_config(settings, config)
    backend = resolve_ocr_backend(effective_settings, capabilities=get_host_capabilities())
    return _build_runtime_cache_key(
        cache_seed=cache_seed,
        backend_id=backend.backend_id,
        backend_mode=backend.backend_mode,
        hardware_path=backend.hardware_path,
        fallback_chain=backend.fallback_chain,
    )


def _refresh_manifest_cache_key(manifest: CaptureManifest) -> None:
    """Recompute cache key from runtime backend so failover outputs do not poison cache."""

    cache_seed = getattr(manifest, "cache_seed", None)
    backend_id = getattr(manifest, "backend_id", None)
    backend_mode = getattr(manifest, "backend_mode", None)
    hardware_path = getattr(manifest, "hardware_path", None)
    fallback_chain = list(getattr(manifest, "fallback_chain", []) or [])
    if not (cache_seed and backend_id and backend_mode and hardware_path):
        return
    if not fallback_chain:
        fallback_chain = [backend_id]
    served_ocr_model = getattr(manifest, "served_ocr_model", None)
    ocr_model = getattr(manifest, "ocr_model", None)
    manifest.cache_key = _build_runtime_cache_key(
        cache_seed=cache_seed,
        backend_id=backend_id,
        backend_mode=backend_mode,
        hardware_path=hardware_path,
        fallback_chain=fallback_chain,
        served_ocr_model=str(served_ocr_model) if isinstance(served_ocr_model, str) else None,
        ocr_model=str(ocr_model) if isinstance(ocr_model, str) else None,
    )


def _summarize_ocr_batches(manifest: CaptureManifest) -> dict[str, Any] | None:
    batches = getattr(manifest, "ocr_batches", None)
    if not batches:
        return None
    reused = [batch for batch in batches if batch.get("reused") is True]
    batches = [batch for batch in batches if batch.get("reused") is not True]
    latencies = [
        batch.get("latency_ms")
        for batch in batches
        if isinstance(batch.get("latency_ms"), (int, float))
    ]
    payloads = [
        batch.get("payload_bytes")
        for batch in batches
        if isinstance(batch.get("payload_bytes"), (int, float))
    ]
    non_2xx = sum(
        1
        for batch in batches
        if isinstance(batch.get("status_code"), int) and batch["status_code"] >= 400
    )
    summary: dict[str, Any] = {
        "total_batches": len(batches),
        "reused_batches": len(reused),
        "reused_tiles": sum(len(batch.get("tile_ids", [])) for batch in reused),
        "non_2xx_batches": non_2xx,
        "backend_id": getattr(manifest, "backend_id", None),
        "backend_mode": getattr(manifest, "backend_mode", None),
        "hardware_path": getattr(manifest, "hardware_path", None),
        "backend_reason_codes": getattr(manifest, "backend_reason_codes", None),
        "backend_reevaluate_after_s": getattr(manifest, "backend_reevaluate_after_s", None),
    }
    hardware = getattr(manifest, "hardware_capabilities", None) or {}
    if isinstance(hardware, Mapping):
        summary["has_gpu"] = hardware.get("has_gpu")
        summary["gpu_count"] = hardware.get("gpu_count")
    if latencies:
        summary["avg_latency_ms"] = int(sum(latencies) / len(latencies))
        summary["max_latency_ms"] = int(max(latencies))
    if payloads:
        summary["total_payload_bytes"] = int(sum(payloads))
    last_request_id = next(
        (batch.get("request_id") for batch in reversed(batches) if batch.get("request_id")), None
    )
    if last_request_id:
        summary["last_request_id"] = last_request_id
    quota = getattr(manifest, "ocr_quota", None) or {}
    if quota:
        summary["quota_used"] = quota.get("used")
        summary["quota_limit"] = quota.get("limit")
        summary["quota_warning"] = bool(quota.get("warning_triggered"))
    autotune = getattr(manifest, "ocr_autotune", None) or {}
    if autotune:
        events = autotune.get("events") or []
        summary["autotune"] = {
            "initial_limit": autotune.get("initial_limit"),
            "final_limit": autotune.get("final_limit"),
            "peak_limit": autotune.get("peak_limit"),
            "event_count": len(events),
            "reevaluate_policy": autotune.get("reevaluate_policy"),
            "reevaluation_reason_code": autotune.get("reevaluation_reason_code"),
            "policy_suppression_count": autotune.get("policy_suppression_count"),
            "policy_cooldown_suppression_count": autotune.get("policy_cooldown_suppression_count"),
            "policy_flap_suppression_count": autotune.get("policy_flap_suppression_count"),
            "policy_switch_count_window": autotune.get("policy_switch_count_window"),
        }
        if events:
            summary["autotune"]["last_event"] = events[-1]
    local_service = getattr(manifest, "ocr_local_service", None) or {}
    if isinstance(local_service, Mapping) and local_service:
        summary["local_service"] = {
            "action": local_service.get("action"),
            "healthy": local_service.get("healthy"),
            "reason": local_service.get("reason"),
            "managed": local_service.get("managed"),
            "restart_count": local_service.get("restart_count"),
            "launch_attempts": local_service.get("launch_attempts"),
        }
    failover_events = getattr(manifest, "ocr_failover_events", None) or []
    if isinstance(failover_events, Sequence) and failover_events:
        summary["failover"] = {
            "event_count": len(failover_events),
            "backend_failures": sum(
                1
                for event in failover_events
                if isinstance(event, Mapping) and event.get("event") == "backend_failed"
            ),
            "backend_skips": sum(
                1
                for event in failover_events
                if isinstance(event, Mapping) and event.get("event") == "backend_skipped"
            ),
        }
        last_event = failover_events[-1]
        if isinstance(last_event, Mapping):
            summary["failover"]["last_reason_code"] = last_event.get("reason_code")
    return summary


def _persist_pending_webhooks(
    store: Store, pending: Sequence[dict[str, Any]], job_id: str
) -> list[tuple[dict[str, Any], int | None]]:
    registered = []
    for entry in pending:
        try:
            record = store.register_webhook(job_id=job_id, url=entry["url"], events=entry["events"])
            registered.append((entry, record.id))
        except KeyError:  # pragma: no cover - should not happen after allocation
            LOGGER.warning("Skipping webhook persistence for %s; run missing", job_id)
    return registered


def _webhook_matches(entry: dict[str, Any], webhook_id: int | None, url: str | None) -> bool:
    """Return True when the entry satisfies the selector passed by the caller.

    When both ``webhook_id`` and ``url`` are provided we require *both* to match,
    mirroring the SQL filters in :meth:`Store.delete_webhooks`. This prevents
    removing cached entries that the persistence layer rejected (keeping the
    in-memory view and database in sync).
    """

    entry_id = entry.get("id")
    entry_url = entry.get("url")
    if webhook_id is not None and url:
        return entry_id == webhook_id and entry_url == url
    if webhook_id is not None:
        return entry_id == webhook_id
    if url:
        return entry_url == url
    return False


# ---------------------------------------------------------------------------
# Structured-result helpers (for /jobs/{id}/result.json)
# ---------------------------------------------------------------------------

_PROVENANCE_COMMENT_RE = re.compile(r"<!--\s*source:\s*tile_(\d+)[^>]*-->", re.IGNORECASE)
_SLUG_RE = re.compile(r"[\W_]+")


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.lower()).strip("-")
    return slug or "section"


def _parse_markdown_sections(
    markdown: str,
    *,
    include_preamble: bool = False,
    navigation_base: str | None = None,
    source_evidence: _SourceEvidence | None = None,
) -> list[dict[str, Any]]:
    """Split a stitched Markdown into heading + body sections.

    Keep Markdown links and literal code in bodies, but use the same parsed
    visibility/provenance as retrieval to distinguish real headings and source
    comments from examples. Comparisons reuse the canonical evidence to locate
    their sections, including the text before the first heading.
    """
    if not markdown:
        return []
    import bisect

    from app.citations import MarkdownHeading, _source_evidence, inline_markdown_links
    from app.dom_links import _http_source_url, is_hash_route

    evidence = source_evidence or _source_evidence(markdown)
    headings: dict[int, MarkdownHeading] = {}
    links = inline_markdown_links(markdown, headings=headings)
    document_end = evidence.regions[-1][1]
    occurrences: dict[str, int] = {}
    anchors: set[str] = set()
    suffixes: dict[str, int] = {}
    sections: list[dict[str, Any]] = []
    body_lines: list[str] = []
    current: dict[str, Any] | None = None
    offset = region_index = visible_index = body_start = 0
    for raw_line in markdown.splitlines(keepends=True):
        line_start = offset
        if line_start >= document_end:
            break
        offset += len(raw_line)
        while (
            region_index < len(evidence.regions) and evidence.regions[region_index][1] <= line_start
        ):
            region_index += 1
        fragments: list[str] = []
        index = region_index
        while index < len(evidence.regions) and evidence.regions[index][0] < offset:
            left, right, _, _ = evidence.regions[index]
            fragments.append(markdown[max(left, line_start) : min(right, offset)])
            index += 1
        line = "".join(fragments).rstrip("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029")
        if not line.strip() and raw_line.strip():
            continue

        while (
            visible_index < len(evidence.visible)
            and evidence.visible[visible_index][1] <= line_start
        ):
            visible_index += 1
        tiles: list[int] = []
        index = visible_index
        while index < len(evidence.visible) and evidence.visible[index][0] < offset:
            left, right = evidence.visible[index]
            left, right = max(left, line_start), min(right, offset)
            if markdown[left:right].strip():
                source_index = (
                    bisect.bisect_right(
                        evidence.regions,
                        left,
                        key=lambda region: region[0],
                    )
                    - 1
                )
                marker = evidence.regions[source_index][2] if source_index >= 0 else ""
                if prov_match := _PROVENANCE_COMMENT_RE.match(marker):
                    tile = int(prov_match[1])
                    if tile not in tiles:
                        tiles.append(tile)
            index += 1
        heading_visible = (
            visible_index < len(evidence.visible)
            and evidence.visible[visible_index][0] <= line_start
        )
        code_index = bisect.bisect_right(evidence.code, line_start, key=lambda span: span[0])
        in_code = (
            code_index > 0
            and evidence.code[code_index - 1][0] < line_start < evidence.code[code_index - 1][1]
        )
        heading = headings.get(line_start)
        if heading and heading_visible and not in_code:
            if current is not None:
                current["body"] = "\n".join(body_lines)
                body_lines.clear()
                if "end_char" in current:
                    current["end_char"] = line_start
                sections.append(current)
            body_start = heading.body_start
            slug = anchor = _slugify(heading.text)
            while anchor in anchors:
                suffixes[slug] = suffixes.get(slug, 1) + 1
                anchor = f"{slug}-{suffixes[slug]}"
            anchors.add(anchor)
            current = {
                "level": heading.level,
                "heading": heading.text,
                "body": "",
                "anchor": anchor,
                "tile_indices": tiles,
            }
            if navigation_base is not None or source_evidence is not None:
                key = heading.text.casefold()
                occurrence = occurrences.get(key, 0)
                occurrences[key] = occurrence + 1
                current.update(
                    occurrence=occurrence,
                    start_char=line_start,
                    body_start_char=body_start,
                    end_char=document_end,
                    outbound_links=[],
                )
        else:
            if current is None:
                if not include_preamble or not line.strip():
                    continue
                current = {
                    "level": 0,
                    "heading": "",
                    "anchor": None,
                    "body": "",
                    "tile_indices": [],
                }
                if source_evidence is not None:
                    current.update(
                        occurrence=0, start_char=0, body_start_char=0, end_char=document_end
                    )
            current["tile_indices"].extend(
                tile for tile in tiles if tile not in current["tile_indices"]
            )
            if line_start < body_start:  # Setext continuation or underline
                continue
            if line or body_lines:
                body_lines.append(line)
    if current is not None:
        current["body"] = "\n".join(body_lines)
        sections.append(current)
    if navigation_base is not None and sections:
        starts = [s.get("start_char", -1) for s in sections]
        for link in links:
            # Use the label in this article, never a remote reference definition.
            # Stitched multiline examples can span multiple Markdown blocks.
            position = link.use_offset
            visible = bisect.bisect_right(evidence.visible, position, key=lambda span: span[0]) - 1
            code = bisect.bisect_right(evidence.code, position, key=lambda span: span[0]) - 1
            if visible < 0 or position >= evidence.visible[visible][1]:
                continue
            if code >= 0 and position < evidence.code[code][1]:
                continue
            section_index = bisect.bisect_right(starts, position) - 1
            if section_index < 0 or starts[section_index] < 0:
                continue
            if link.href.startswith("#") and not is_hash_route(link.href):
                continue
            targets = sections[section_index]["outbound_links"]
            if len(targets) < 200 and (href := _http_source_url(link.href, navigation_base)):
                if href not in targets:
                    targets.append(href)
    return sections


def _add_observed_links(
    sections: list[dict[str, Any]],
    boxes: Sequence[Mapping[str, Any]],
    base: str,
) -> None:
    """Give sections without Markdown links the ones seen on the page.

    Plain text recognition returns no links, but the visible text of a link tells its
    section. Text that occurs several times counts only if the page shows it as often
    as the article; a link that can't be placed stays in the list for the whole page.
    """
    import bisect

    from app.dom_links import _http_source_url, is_hash_route
    from app.stitch import _literal

    if not sections or not boxes:
        return
    texts = [" ".join(f"{section['heading']} {section['body']}".split()) for section in sections]
    starts, position = [], 0
    for text in texts:
        starts.append(position)
        position += len(text) + 1
    article = "\n".join(texts)
    seen: dict[str, list[tuple[float, float, str | None]]] = {}
    for box in boxes:
        css, raw = box.get("css_box"), box.get("href")
        if box.get("tag") != "a" or not isinstance(css, Mapping) or not isinstance(raw, str):
            continue
        if box.get("repeated"):  # It stays on screen and is written once.
            continue
        label = _literal(str(box.get("text") or ""))
        if not any(char.isalnum() for char in label):
            continue
        page_only = raw.strip().startswith("#") and not is_hash_route(raw.strip())
        target = None if page_only else _http_source_url(box.get("resolved_href"), base)
        seen.setdefault(label, []).append(
            (float(css.get("y") or 0), float(css.get("x") or 0), target)
        )
    for label, found in seen.items():
        places: list[int] = []
        start = article.find(label)
        while start >= 0:
            end = start + len(label)
            if not (article[start - 1 : start].isalnum() or article[end : end + 1].isalnum()):
                places.append(bisect.bisect_right(starts, start) - 1)
            start = article.find(label, end)
        if len(set(places)) == 1:
            places = places[:1] * len(found)
        if len(places) != len(found):
            continue
        for index, (_, _, target) in zip(
            places, sorted(found, key=lambda entry: entry[:2]), strict=True
        ):
            targets = sections[index]["outbound_links"]
            if target and target not in targets and len(targets) < 200:
                targets.append(target)


def _extract_markdown_links(markdown: str) -> list[str]:
    """Use the same article anchors as the capture's canonical links artifact."""
    return list(
        dict.fromkeys(
            record.href
            for record in extract_links_from_markdown(markdown)
            if record.href.startswith(("http://", "https://"))
        )
    )
