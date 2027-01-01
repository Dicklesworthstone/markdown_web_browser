"""Entry point for the FastAPI application."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import re
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from threading import BoundedSemaphore, Event
from typing import Annotated, Any, AsyncIterator, Literal, Mapping, cast

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.requests import ClientDisconnect
from prometheus_client import start_http_server
from prometheus_fastapi_instrumentator import Instrumentator

from app import metrics
from app.citations import (
    CitationError,
    PublishedArticleSource,
    SpanCitation,
    cite_span,
    consume_published_article,
    _source_evidence,
    strip_markdown_comments,
)
from app.auth import AUTH_CONTEXT, authenticate, current_owner, owns_resource
from app.capture_warnings import describe_failures
from app.comparison import ComparisonCapture, compare_captures
from app.rate_limit import consume_shared
from app.queue import JobQueue
from app.crawler import CrawlStatus, get_crawler
from app.crawl_store import CrawlNotFoundError, CrawlResumeError
from app.crawl_export import CrawlExportDownload, CrawlExportError, export_crawl
from app.dom_links import (
    _http_source_url,
    blend_dom_with_ocr,
    demo_dom_links,
    demo_ocr_links,
    is_hash_route,
    serialize_links,
    source_identity,
)
from app.egress import validate_network_url
from app.extraction import (
    TextExtraction,
    extract_code_page,
    extract_markdown,
    extract_source_todos,
    extract_table_page,
    extract_value_page,
    summarize_source,
)
from app.profiles import (
    MAX_PROFILE_STATE_BYTES,
    ProfileError,
    import_profile,
    list_profiles,
    profile_metadata,
)
from app.rendering import (
    HTML_CSP,
    ExportDownload,
    ExportError,
    ExportFormat,
    ExportRequest,
    ExportResponse,
    export_job,
    download_export,
)
from app.jobs import (
    EventHistoryGap,
    EventPersistenceError,
    GlobalEventHistoryGap,
    JobCapacityError,
    JobManager,
    JobShutdownTimeout,
    JobSnapshot,
    JobState,
    _await_admitted_task,
    _await_thread_write,
    _parse_markdown_sections,
    build_signed_webhook_sender,
    request_from_manifest,
    validate_idempotency_key,
)
from app.schemas import (
    BatchJobItem,
    BatchJobRequest,
    CapturePriority,
    BatchJobResponse,
    BatchListResponse,
    BundleImportResponse,
    CitationRequest,
    ArticleReadPage,
    ArticleReadRequest,
    FindRequest,
    FindResponse,
    CrawlListResponse,
    CrawlRequest,
    CrawlResumeRequest,
    CrawlResponse,
    CrawlStatusResponse,
    CrawlUrlResult,
    EmbeddingSearchRequest,
    EmbeddingTextRequest,
    EmbeddingTextResponse,
    EmbeddingSearchResponse,
    JobCreateRequest,
    JobSubmissionRequest,
    JobDiffRequest,
    JobDiffResponse,
    JobListItem,
    JobListResponse,
    JobRerunResponse,
    JobSearchRequest,
    JobSearchResponse,
    JobSnapshotResponse,
    JobTagMultiRequest,
    ReplayRequest,
    SectionEmbeddingMatch,
    Slosummary,
    StructuredResult,
    JobTagRequest,
    JobSharePublicResponse,
    JobShareResponse,
    JobTocResponse,
    TocEntry,
    JobSummaryResponse,
    JobTodosResponse,
    JobSearchTextRequest,
    EmbeddingBatchRequest,
    EmbeddingBatchItem,
    EmbeddingBatchResponse,
    JobCountsResponse,
    EmbedderStatsResponse,
    JobReplayRequest,
    JobReplayResponse,
    JobReprocessRequest,
    JobReprocessResponse,
    JobDeleteResponse,
    JobSectionsResponse,
    CodePage,
    ExtractedLink,
    ExtractResponse,
    TablePage,
    ValuePage,
    LinkLookupResponse,
    LinkPage,
    LinkSource,
    NavigationLink,
    AdminStatsResponse,
    AdminPruneRequest,
    AdminPruneResponse,
    AdminCacheClearResponse,
    JobTagResponse,
    EmbeddingStoreRequest,
    EmbeddingStoreResponse,
    EmbeddingRebuildRequest,
    EmbeddingRebuildItem,
    EmbeddingRebuildResponse,
    SourceIndexRebuildRequest,
    SourceIndexRebuildItem,
    SourceIndexRebuildResponse,
    BatchStatusItem,
    BatchStatusRequest,
    BatchStatusResponse,
    JobArtifactsResponse,
    JobEventsJsonResponse,
    HeadingBodyResponse,
    FollowResponse,
    ExportMdResponse,
    BatchQueryRequest,
    BatchQueryResponse,
    CacheMetricsResponse,
    QueueMetricsResponse,
    JobLinksResponse,
    WebhookRegistrationRequest,
    WebhookSubscription,
    WebhookDeleteRequest,
    WebhookDeliveryList,
    WebhookDeliveryReceipt,
    heading_matches,
)
from app import bundled_path
from app.settings import settings
from app.store import (
    BundleNotReadyError,
    CaptureAdmissionConflict,
    CaptureAdmissionGone,
    RunPaths,
    build_store,
    WebhookRegistrationUnavailableError,
    MAX_SEARCH_WINDOW,
    SearchCursorError,
    SearchPage,
)
from app.retrieval import (
    RetrievalRequest,
    RetrievalResponse,
    find_occurrences,
    read_article_page,
    retrieve,
)
from app.warning_log import summarize_dom_assists

WEB_ROOT = bundled_path("web")

LOGGER = logging.getLogger(__name__)
_PROMETHEUS_EXPORTER_STARTED = False


async def _start_prometheus_exporter() -> None:
    """Expose Prometheus metrics on the configured auxiliary port."""

    global _PROMETHEUS_EXPORTER_STARTED
    if _PROMETHEUS_EXPORTER_STARTED:
        return
    port = settings.telemetry.prometheus_port
    if port <= 0:
        return
    try:
        start_http_server(port)
    except OSError as exc:  # pragma: no cover - system dependent
        LOGGER.warning("Prometheus exporter failed to bind on port %s: %s", port, exc)
        return
    _PROMETHEUS_EXPORTER_STARTED = True
    LOGGER.info("Prometheus exporter listening on port %s", port)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    await _start_prometheus_exporter()
    _crawler.startup()
    try:
        await _crawler.recover_pending()
        # Start the job watchdog to monitor for stuck jobs
        JOB_MANAGER.start_watchdog()
        yield
    finally:
        # Traversals own child admission, so stop them before closing the manager
        # and database used to acknowledge and cancel their capture jobs.
        try:
            await _crawler.shutdown()
        finally:
            try:
                await JOB_MANAGER.shutdown()
            except (JobShutdownTimeout, asyncio.CancelledError):
                # A deadline bounds the caller's wait, not an admitted native
                # write. Keep the owning lifespan and Store alive until the
                # writer releases its fence, then propagate the interruption.
                LOGGER.warning("Application shutdown is waiting for admitted capture cleanup")
                await _await_admitted_task(asyncio.create_task(JOB_MANAGER.wait_closed()))
                raise
            finally:
                active_store = _active_store()
                if hasattr(active_store, "aclose"):
                    try:
                        await active_store.aclose()
                    except Exception:
                        pass


app = FastAPI(title="Markdown Web Browser", lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=WEB_ROOT), name="static")
instrumentator = Instrumentator(should_instrument_requests_inprogress=True)
instrumentator.instrument(app)
try:
    instrumentator.expose(app, include_in_schema=False, should_gzip=True)
except ValueError:  # pragma: no cover - already registered
    LOGGER.debug("Prometheus /metrics endpoint already exposed")

JOB_MANAGER = JobManager(
    webhook_sender=build_signed_webhook_sender(settings.webhook_secret),
    dispatch_queue=JobQueue.for_api(settings),
)
store = build_store()
_DEFAULT_STORE = store
JOB_MANAGER.store = store
_crawler = get_crawler(store=store, job_manager=JOB_MANAGER)
_EMBEDDER_SEMAPHORE = asyncio.Semaphore(8)
_EMBEDDER_TASKS: set[asyncio.Task[tuple[int, list[list[float]], str]]] = set()
_BUNDLE_IMPORT_SLOTS = BoundedSemaphore(2)
BUNDLE_IMPORT_TIMEOUT_SECONDS = 120.0


async def _embed_texts(model: str, texts: list[str]) -> tuple[int, list[list[float]], str]:
    """Load and run an embedder off-loop, retaining admission until work finishes."""
    from app.embedders import get_embedder
    from app.embeddings import embedding_space_id

    def _compute() -> tuple[int, list[list[float]], str]:
        embedder = get_embedder(model)
        vectors = embedder.embed_batch(texts)
        dim = len(vectors[0]) if vectors else embedder.dim
        # Bind vectors to the instance that produced them. A second lookup can
        # load on the event loop or identify a different configured backend.
        return dim, vectors, embedding_space_id(model, embedder, dim=dim)

    # Cancelling a request cannot stop an already running Python thread. Shield
    # its task and release the permit only on completion, so disconnected callers
    # cannot create unbounded model loads or provider requests.
    semaphore = _EMBEDDER_SEMAPHORE
    await semaphore.acquire()
    try:
        worker = asyncio.create_task(asyncio.to_thread(_compute))
    except BaseException:
        semaphore.release()
        raise
    _EMBEDDER_TASKS.add(worker)

    def _finished(task: asyncio.Task[tuple[int, list[list[float]], str]]) -> None:
        _EMBEDDER_TASKS.discard(task)
        semaphore.release()
        if not task.cancelled():
            task.exception()  # Consume failures if the HTTP request was cancelled.

    worker.add_done_callback(_finished)
    return await asyncio.shield(worker)


def _active_store():
    if store is not _DEFAULT_STORE:
        return store
    jm_store = getattr(JOB_MANAGER, "store", None)
    if jm_store is not None and jm_store is not _DEFAULT_STORE:
        return jm_store
    return store


async def _async_read_markdown(active_store: Any, job_id: str) -> str:
    if hasattr(active_store, "aread_markdown"):
        return await active_store.aread_markdown(job_id)
    return await asyncio.to_thread(active_store.read_markdown, job_id)


async def _async_read_manifest(active_store: Any, job_id: str) -> dict[str, Any]:
    if hasattr(active_store, "aread_manifest"):
        return await active_store.aread_manifest(job_id)
    return await asyncio.to_thread(active_store.read_manifest, job_id)


async def _async_read_links(active_store: Any, job_id: str) -> Any:
    if hasattr(active_store, "aread_links"):
        return await active_store.aread_links(job_id)
    return await asyncio.to_thread(active_store.read_links, job_id)


async def _async_fetch_run(active_store: Any, job_id: str) -> Any:
    if hasattr(active_store, "afetch_run"):
        return await active_store.afetch_run(job_id)
    return await asyncio.to_thread(active_store.fetch_run, job_id)


async def _async_get_snapshot(job_id: str) -> JobSnapshot | None:
    return await asyncio.to_thread(JOB_MANAGER.get_snapshot, job_id)


async def _async_get_structured(job_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(JOB_MANAGER.get_structured_result, job_id)


async def _async_list_jobs(**kwargs: Any) -> tuple[list[dict[str, Any]], int]:
    def _call() -> tuple[list[dict[str, Any]], int]:
        try:
            return JOB_MANAGER.list_jobs(**kwargs)
        except TypeError:
            fallback_kwargs = dict(kwargs)
            fallback_kwargs.pop("owner", None)
            fallback_kwargs.pop("enforce_owner", None)
            return JOB_MANAGER.list_jobs(**fallback_kwargs)

    return await asyncio.to_thread(_call)


def _normalize_links_anchors(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, Mapping):
        anchors = payload.get("anchors") or payload.get("links") or []
    elif isinstance(payload, (list, tuple)):
        anchors = payload
    else:
        return []
    return [dict(a) for a in anchors if isinstance(a, Mapping)]


_SESSION_COOKIE = "mdwb_session"
_PUBLIC_PATHS = {"/", "/browser", "/health", "/health/live", "/health/ready", "/auth/config"}
_JOB_COLLECTIONS = {"batch", "crawl", "search", "stream", "demo", "import"}


@app.exception_handler(JobCapacityError)
async def capture_queue_full(request: Request, exc: JobCapacityError) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": "1"},
        content={"detail": {"code": "capture-queue-full"}},
    )


@app.exception_handler(EventPersistenceError)
async def event_journal_unavailable(request: Request, exc: EventPersistenceError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": {"code": "event-journal-unavailable"}})


@app.exception_handler(CaptureAdmissionConflict)
async def capture_admission_conflict(
    request: Request, exc: CaptureAdmissionConflict
) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        headers={"Cache-Control": "private, no-store"},
        content={"detail": {"code": "idempotency-key-conflict", "message": str(exc)}},
    )


@app.exception_handler(CaptureAdmissionGone)
async def capture_admission_gone(request: Request, exc: CaptureAdmissionGone) -> JSONResponse:
    return JSONResponse(
        status_code=410,
        headers={"Cache-Control": "private, no-store"},
        content={"detail": {"code": "idempotency-result-unavailable", "message": str(exc)}},
    )


def _request_idempotency_key(request: Request) -> str | None:
    values = request.headers.getlist("Idempotency-Key")
    if not values:
        return None
    try:
        if len(values) != 1:
            raise ValueError("Send exactly one Idempotency-Key header")
        return validate_idempotency_key(values[0])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.middleware("http")
async def access_control(request: Request, call_next):
    """Authenticate before route admission and confine all job surfaces to owners."""
    path = request.url.path
    public = (
        path in _PUBLIC_PATHS
        or path.startswith("/static/")
        or bool(re.fullmatch(r"/jobs/share/[^/]+", path))
    )
    if public or (path == "/auth/session" and request.method == "DELETE"):
        response = await call_next(request)
        if path.startswith("/jobs/share/"):
            response.headers["Cache-Control"] = "no-store"
        return response
    key = request.headers.get(settings.API_KEY_HEADER)
    authorization = request.headers.get("Authorization", "")
    if key is None and authorization.startswith("Bearer "):
        key = authorization[7:]
    cookie_auth = settings.REQUIRE_API_KEY and key is None and _SESSION_COOKIE in request.cookies
    if cookie_auth:
        key = request.cookies[_SESSION_COOKIE]
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = str(request.url.replace(path="", query="")).rstrip("/")
            if request.headers.get("Origin") != origin:
                return JSONResponse({"detail": "Same-origin request required"}, status_code=403)
    try:
        context = await asyncio.to_thread(authenticate, key, store, settings)
    except HTTPException as exc:
        return JSONResponse(
            {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
        )
    request.state.auth_context = context
    token = AUTH_CONTEXT.set(context)
    try:
        if context.owner_key is not None:
            if path.startswith("/admin/") and not context.is_admin:
                return JSONResponse({"detail": "Administrator key required"}, status_code=403)
            match = re.match(r"^/jobs/([^/]+)", path)
            resource = None
            if match and match.group(1) not in _JOB_COLLECTIONS and match.group(1) != "share":
                resource = f"job:{match.group(1)}"
            if path.startswith("/crawl/"):
                resource = f"crawl:{path.split('/')[2]}"
            if path.startswith("/batches/"):
                resource = f"batch:{path.split('/')[2]}"
            # A keyed continuation retry authorizes its independently owned target
            # receipt even if the original source has since been pruned. New
            # admission checks the source grant before copying and at commit.
            keyed_continuation = (
                request.method == "POST"
                and (
                    re.fullmatch(r"/jobs/[^/]+/reprocess", path) is not None
                    or re.fullmatch(r"/crawl/[^/]+/resume", path) is not None
                )
                and bool(request.headers.getlist("Idempotency-Key"))
            )
            if (
                resource is not None
                and not keyed_continuation
                and not await asyncio.to_thread(
                    owns_resource,
                    store,
                    resource,
                    context.owner_key,
                )
            ):
                return JSONResponse({"detail": "Resource not found"}, status_code=404)
            # Demo routes expose fixtures, never a tenant's artifacts.
            allowed, quota = await asyncio.to_thread(
                consume_shared,
                store.engine,
                f"api_key:{context.api_key_id}",
                context.rate_limit or settings.RATE_LIMIT_PER_MINUTE,
            )
            headers = {
                "Cache-Control": "private, no-store",
                "X-RateLimit-Limit": str(quota["limit"]),
                "X-RateLimit-Remaining": str(quota["remaining"]),
                "X-RateLimit-Reset": str(quota["reset"]),
            }
            if not allowed:
                headers["Retry-After"] = str(quota["retry_after"])
                return JSONResponse(
                    {"detail": "Rate limit exceeded"}, status_code=429, headers=headers
                )
        else:
            headers = {}
        response = await call_next(request)
        response.headers.update(headers)
        return response
    finally:
        AUTH_CONTEXT.reset(token)


@app.get("/auth/config")
async def auth_config() -> dict[str, Any]:
    return {"required": settings.REQUIRE_API_KEY, "header": settings.API_KEY_HEADER}


@app.exception_handler(ProfileError)
async def profile_error_response(request: Request, exc: ProfileError) -> JSONResponse:
    codes = {"not_found": 404, "conflict": 409, "too_large": 413, "unavailable": 503}
    return JSONResponse(
        status_code=codes.get(exc.code, 422),
        content={"detail": {"code": exc.code, "message": exc.message}},
        headers={"Cache-Control": "private, no-store"},
    )


@app.get("/profiles")
async def browser_profiles(response: Response) -> dict[str, Any]:
    """List only the authenticated owner's saved login metadata."""
    profiles = await asyncio.to_thread(list_profiles, settings.storage.profiles_root)
    response.headers["Cache-Control"] = "private, no-store"
    return {"profiles": [asdict(profile) for profile in profiles]}


@app.get("/profiles/{profile_id}")
async def browser_profile(profile_id: str, response: Response) -> dict[str, Any]:
    profile = await asyncio.to_thread(profile_metadata, settings.storage.profiles_root, profile_id)
    response.headers["Cache-Control"] = "private, no-store"
    return asdict(profile)


@app.put(
    "/profiles/{profile_id}",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["storage_state"],
                        "additionalProperties": False,
                        "properties": {
                            "storage_state": {
                                "type": "object",
                                "description": "Playwright storage state; at most 2 MiB.",
                            },
                            "expected_revision": {
                                "anyOf": [
                                    {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                                    {"type": "null"},
                                ],
                                "description": "Omit to create; use the current revision to replace existing state.",
                            },
                        },
                    }
                }
            },
        },
    },
)
async def browser_profile_import(
    profile_id: str, request: Request, response: Response
) -> dict[str, Any]:
    """Import bounded credentials without echoing them in validation errors."""
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(status_code=415, detail="Use application/json for profile imports")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_PROFILE_STATE_BYTES + 1024:
            raise ProfileError("too_large", "Profile import exceeds the 2 MiB limit.")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ProfileError("invalid_state", "Provide a valid JSON storage-state object.") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) - {"storage_state", "expected_revision"}
        or not isinstance(payload.get("storage_state"), dict)
    ):
        raise ProfileError(
            "invalid_state", "Provide storage_state and an optional expected_revision."
        )
    revision = payload.get("expected_revision")
    if revision is not None and (
        not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)
    ):
        raise ProfileError("invalid_state", "expected_revision must be a SHA-256 revision or null.")
    profile = await _await_thread_write(
        import_profile,
        base=settings.storage.profiles_root,
        profile_id=profile_id,
        storage_state=payload["storage_state"],
        expected_revision=revision,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return asdict(profile)


@app.post("/auth/session", status_code=204)
async def browser_session(request: Request):
    # The admission middleware has verified the supplied header credential.
    if not settings.REQUIRE_API_KEY:
        raise HTTPException(status_code=400, detail="API key authentication is disabled")
    key = request.headers.get(settings.API_KEY_HEADER)
    if key is None:
        raise HTTPException(status_code=401, detail="Provide the configured API key header")
    response = PlainTextResponse("", status_code=204)
    response.set_cookie(
        _SESSION_COOKIE,
        key,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.delete("/auth/session", status_code=204)
async def browser_logout():
    response = PlainTextResponse("", status_code=204)
    response.delete_cookie(_SESSION_COOKIE, path="/")
    return response


def _demo_manifest_payload() -> dict:
    warnings = [
        {
            "code": "canvas-heavy",
            "message": "High canvas count may hide chart labels.",
            "count": 6,
            "threshold": 3,
        },
        {
            "code": "video-heavy",
            "message": "Multiple video elements detected; expect motion blur.",
            "count": 3,
            "threshold": 2,
        },
    ]
    return {
        "job_id": "demo",
        "cft_version": "chrome-130.0.6723.69",
        "cft_label": "Stable-1",
        "playwright_version": "1.55.0",
        "device_scale_factor": 2,
        "long_side_px": 1288,
        "tiles_total": 12,
        "capture_ms": 11234,
        "ocr_ms": 20987,
        "stitch_ms": 1289,
        "blocklist_version": "2025-11-07",
        "blocklist_hits": {
            "#onetrust-consent-sdk": 2,
            "[data-testid='cookie-banner']": 1,
        },
        "warnings": warnings,
    }


def _demo_snapshot() -> dict:
    snapshot = {
        "id": "demo",
        "url": "https://example.com/article",
        "state": "CAPTURING",
        "progress": {"done": 4, "total": 12},
        "manifest": _demo_manifest_payload(),
    }
    snapshot["links"] = serialize_links(
        blend_dom_with_ocr(dom_links=demo_dom_links(), ocr_links=demo_ocr_links())
    )
    return snapshot


def _snapshot_to_response(snapshot: JobSnapshot) -> JobSnapshotResponse:
    state = snapshot.get("state")
    if isinstance(state, JobState):
        state_value = state.value
    else:
        state_value = str(state)
    manifest = snapshot.get("manifest")
    return JobSnapshotResponse(
        id=snapshot["id"],
        state=state_value,
        url=snapshot["url"],
        progress=snapshot.get("progress"),
        manifest_path=snapshot.get("manifest_path"),
        manifest=manifest,
        error=snapshot.get("error"),
        profile_id=snapshot.get("profile_id"),
        tags=list(snapshot.get("tags") or []),
        cache_hit=snapshot.get("cache_hit"),
        cache_source_job_id=snapshot.get("cache_source_job_id"),
    )


def _link_anchors(payload: Any) -> list[dict[str, Any]]:
    """Consume the persisted flat links list and structured DOM payloads."""
    values = payload.get("anchors", []) if isinstance(payload, dict) else payload
    if not isinstance(values, list):
        return []
    return [entry for entry in values if isinstance(entry, dict)]


def get_request_owner(request: Request | None = None) -> str | None:
    """Authenticated journal owner. Callers keep the name; identity is current_owner()."""
    del request
    return current_owner()


def ensure_owner_access(request: Request, resource_owner: str | None) -> None:
    """404 when the authenticated owner does not own the resource."""
    del request
    owner = current_owner()
    if owner is None:
        return
    if resource_owner != owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")


def check_job_owner_access(request: Request, job_id: str) -> None:
    """404 unless the authenticated owner holds this job resource."""
    del request
    owner = current_owner()
    if owner is None or not job_id:
        return
    if not owns_resource(store, f"job:{job_id}", owner):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")


def _render_highlight_page(*, job_id: str, tile: str, y0: int, y1: int) -> str:
    image_url = f"/jobs/{job_id}/artifact/{tile}"
    safe_image_url = html.escape(image_url, quote=True)
    safe_tile = html.escape(tile)
    highlight_height = max(1, y1 - y0)
    return f"""
<!DOCTYPE html>
<html lang=\"en\">
  <head>
    <meta charset=\"utf-8\" />
    <title>Tile highlight — {safe_tile}</title>
    <style>
      body {{
        font-family: system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
        margin: 1.5rem;
        background: #0f1115;
        color: #f2f4f8;
      }}
      .viewer {{
        max-width: 960px;
        margin: 0 auto;
      }}
      .tile-wrapper {{
        position: relative;
        display: inline-block;
        border: 1px solid #333a45;
        background: #1b1f27;
      }}
      #tile-image {{
        display: block;
        max-width: 100%;
      }}
      #highlight-box {{
        position: absolute;
        left: 0;
        right: 0;
        border: 2px solid rgba(255, 193, 7, 0.9);
        background: rgba(255, 193, 7, 0.25);
        pointer-events: none;
      }}
      .meta {{
        margin-top: 1rem;
        font-size: 0.9rem;
      }}
      .meta code {{
        background: #272c36;
        padding: 0.15rem 0.35rem;
        border-radius: 0.25rem;
      }}
    </style>
  </head>
  <body>
    <main class=\"viewer\">
      <div class=\"tile-wrapper\">
        <img id=\"tile-image\" src=\"{safe_image_url}\" alt=\"Tile image {safe_tile}\" />
        <div id=\"highlight-box\" data-y0=\"{y0}\" data-height=\"{highlight_height}\"></div>
      </div>
      <section class=\"meta\">
        <p><strong>Tile:</strong> <code>{safe_tile}</code></p>
        <p><strong>Highlight:</strong> y={y0} → y={y1}</p>
      </section>
    </main>
    <script>
      (function() {{
        const img = document.getElementById('tile-image');
        const box = document.getElementById('highlight-box');
        const y0 = Number(box.dataset.y0) || 0;
        const height = Number(box.dataset.height) || 1;
        const update = () => {{
          if (!img.naturalHeight) {{
            return;
          }}
          const scale = img.clientHeight / img.naturalHeight;
          box.style.top = `${{y0 * scale}}px`;
          box.style.height = `${{height * scale}}px`;
        }};
        if (img.complete) {{
          update();
        }} else {{
          img.addEventListener('load', update, {{ once: true }});
        }}
        window.addEventListener('resize', update);
      }})();
    </script>
  </body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    """Serve the current web UI shell."""

    return (WEB_ROOT / "index.html").read_text(encoding="utf-8")


@app.get("/browser", response_class=HTMLResponse)
async def browser() -> str:
    """Serve the browser-like UI for navigating captured pages."""

    return (WEB_ROOT / "browser.html").read_text(encoding="utf-8")


@app.get("/health", tags=["health"])
async def healthcheck() -> dict[str, str]:
    """Return a simple status useful for smoke tests."""

    return {"status": "ok"}


@app.get("/health/beads", tags=["health"])
async def health_beads() -> dict:
    """Return the latest bead-health snapshot (from scripts/bead_health.py)."""
    import importlib
    import sys
    from pathlib import Path as _P

    # Ensure the project root is importable so ``import scripts`` works regardless
    # of the test harness's cwd (e.g. when tmp_path fixtures chdir).
    project_root = str(_P(__file__).resolve().parent.parent)
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    try:
        bead_health = importlib.import_module("scripts.bead_health")
    except Exception as exc:
        return {"status": "error", "detail": f"bead_health module unavailable: {exc}"}

    try:
        # Prefer ops/bead_health.jsonl (committed by ops tooling); fall back to a fresh snapshot.
        candidate = _P("ops/bead_health.jsonl")
        if candidate.exists():
            data = bead_health.read_latest(candidate)
            if data.get("status") != "no-data":
                return data
        return bead_health.snapshot()
    except Exception as exc:  # pragma: no cover - best-effort
        return {"status": "error", "detail": str(exc)}


@app.get("/embedders", tags=["embed"])
async def list_embedders_endpoint() -> dict[str, Any]:
    """List embedding APIs' default and the configured capture/search backend."""
    from app.embedders import list_embedders

    return {
        "embedders": list_embedders(),
        "default": "hash-bucket-v1",
        "capture_default": settings.embedders.default_model,
    }


@app.get("/schema", tags=["observability"])
async def schema_discovery() -> dict[str, Any]:
    """Return a compact, agent-oriented schema discovery payload.

    Unlike the full FastAPI /openapi.json (which is for HTTP clients that
    understand Swagger), this endpoint is optimized for LLM agents:

    - Groups endpoints by their job lifecycle (capture / live / artifacts /
      embed / control / observability).
    - For every endpoint, lists its HTTP method, path, request/response
      schemas (field names + types), and a one-line intent.
    - Includes invariants an agent must respect (cache_key composition,
      supported OCR models, content limits).

    Replaces the need for an LLM to read the entire FastAPI source.
    """
    return {
        "version": "1.0",
        "service": "markdown-web-browser",
        "intent": "Render any URL to clean Markdown via tiled screenshots and a selected OCR/vision model.",
        "invariants": {
            "cache_key": "url + CfT + viewport + DSF + OCR model + profile_id (content-addressed)",
            "ocr_models_default": settings.ocr.model,
            "remote_ocr_policies": {
                "luna": "gpt-6-luna (OpenAI Responses)",
                "haiku": "claude-haiku-5-5 (Anthropic Messages)",
                "hydrogen": "gemini-4-hydrogen (Gemini Interactions)",
            },
            "determinism": "Chrome for Testing pinned, reduced motion, animations frozen.",
            "long_side_px": 1288,
            "viewport_overlap_px": 120,
            "embedding_dim": 1536,
            "rate_limit_429": "Honor Retry-After; back off 2-4 seconds.",
        },
        "endpoints": {
            "capture": {
                "POST /jobs": "Submit a single URL with optional webhooks [{url, events}]. Callbacks are active from QUEUED. Retain Idempotency-Key to retry the whole submission. Returns 202 + JobSnapshot.",
                "POST /jobs/import": "Restore a full tar.zst capture as a new owned DONE job without browsing or OCR. Send application/zstd bytes (128 MiB maximum), retain Idempotency-Key, and verify the bundle SHA-256 in the response. Returns 201 for a new import or 200 for its original receipt.",
                "POST /jobs/batch": "Submit up to 200 ordered URL positions. Include Idempotency-Key for a durable parent that recovers pending work under queue pressure and returns the same child IDs on retry.",
                "GET /batches": "List this owner's durable batches with bounded limit/offset pagination.",
                "GET /batches/{id}": "Observe every ordered batch slot, including pending admissions and current child outcomes.",
                "POST /batches/{id}/cancel": "Persist cancellation for pending slots and active children; cancel_requested acknowledges intent while writers drain.",
                "POST /jobs/crawl": "Start a durable breadth-first crawl with max_depth 0-2 and max_concurrency 1-16. Retain an Idempotency-Key to recover the same parent, frontier, and children after a lost response.",
                "POST /jobs/{id}/reprocess": "Create a new OCR job from verified saved pixels and DOM. Optional OCR/semantic overrides; no browser navigation. Returns 202 + JobReprocessResponse.",
                "POST /replay": "Replay a stored manifest by enqueueing a new capture.",
            },
            "live": {
                "GET /jobs": "List jobs with filters (state, profile_id, url_contains, cache_hit, tag, limit, offset).",
                "GET /jobs/{id}": "Fetch latest job snapshot. Returns JobSnapshotResponse.",
                "GET /jobs/{id}/stream": "SSE: live state + manifest progress events.",
                "GET /jobs/{id}/events": "NDJSON: structured event log; reconnect via ?after=sequence. A missing history range returns 409; ?since=ISO filters timestamps.",
                "GET /crawl": "List this owner's persisted crawl summaries with status, limit, and offset filters, including recovered crawls.",
                "GET /crawl/{id}": "Live crawl status with per-URL outcomes.",
            },
            "artifacts": {
                "GET /crawl/{id}/export.jsonl": "Download a terminal crawl as a verified JSONL corpus: exact Markdown, source hashes, published evidence, and every page outcome.",
                "POST /crawl/{id}/resume": "Continue unfinished pages in a new linked crawl, reusing verified completed captures. Optional max_pages is the total budget including reused pages; an Idempotency-Key recovers the same continuation.",
                "GET /jobs/{id}/links.json": "DOM-harvested anchors/forms/headings.",
                "GET /jobs/{id}/navigation": "Inspect a completed capture's links with q and source filters. Keep links_sha256 for paging and absolute indices for following.",
                "GET /jobs/{id}/manifest.json": "Full CfT + timings + OCR telemetry + autotune + warnings.",
                "GET /jobs/{id}/result.md": "Final Markdown output (raw text/markdown).",
                "GET /jobs/{id}/sections": "List article headings with zero-based occurrences, source ranges and markdown_sha256.",
                "GET /jobs/{id}/toc": "List article headings plus page-wide outbound links.",
                "GET /jobs/{id}/headings/{heading}": "Read a heading's body, direct links and child headings. Pass occurrence and markdown_sha256 from /sections.",
                "GET /jobs/{id}/summary": "Extract first article sentences with Markdown revision and exact source spans; accepts sentences=1..12.",
                "GET /jobs/{id}/tables/{table_index}": "Page through table cells with revision-bound quotes. Accepts offset, limit, and markdown_sha256.",
                "GET /jobs/{id}/code": "Page through whole code blocks. Accepts offset, limit, and markdown_sha256.",
                "GET /jobs/{id}/values": "Page through visible numbers and dates with exact source offsets. Accepts kind, offset, limit, and markdown_sha256.",
                "GET /jobs/{id}/todos": "Extract unfinished source tasks with revision-bound spans; accepts limit=1..200 and reports omitted tasks.",
                "POST /jobs/{id}/find": "Page through literal occurrences in one capture with context, offsets and revision-pinned continuation.",
                "POST /jobs/{id}/diff": "Compare two completed captures by heading occurrence. Send other_job_id, changes_only and limit. Resume with offset and both returned Markdown hashes.",
                "POST /jobs/{id}/cite": "Resolve a unique literal span to its verified tile and available DOM element bounds.",
                "GET /jobs/{id}/result.json": "Structured sections (heading + body) + normalized links. Use this when you want a TOC without re-parsing Markdown.",
                "GET /jobs/{id}/artifacts": "List every artifact with its path.",
                "GET /jobs/{id}/artifact/highlight?tile=...&y0=...&y1=...": "HTML viewer for a tile region referenced by a provenance comment.",
                "GET /jobs/{id}/artifact/{path}": "Read any artifact by its path in GET /jobs/{id}/artifacts, such as links.json, artifact/dom.html or artifact/tiles/tile_0000.png.",
            },
            "embed": {
                "POST /jobs/search": "Lexical, vector, or hybrid retrieval with exact source quotes; optional crawl_id scopes completed captures from one owned crawl.",
                "POST /jobs/search/text": "Lexical retrieval with optional crawl_id and job_id filters.",
                "POST /jobs/{id}/embeddings/search": "Search sqlite-vec section embeddings. Body: {vector: [..], top_k: 5}.",
                "POST /embeddings/rebuild": "Rebuild a bounded page of completed captures selected by job_id, crawl_id, or all=true; resume with next_cursor.",
                "POST /source-index/rebuild": "Rebuild local lexical source indexes without an embedding provider; select job_id, crawl_id, or all=true and resume with next_cursor.",
            },
            "control": {
                "POST /crawl/{id}/cancel": "Persist cancellation intent and stop admitting pages; poll until active child captures have drained.",
                "POST /jobs/{id}/webhooks": "Register a webhook callback. Body: {url, events: ['DONE','FAILED']}.",
                "GET /jobs/{id}/webhooks": "List active webhook subscriptions.",
                "GET /jobs/{id}/webhooks/deliveries": "Inspect durable callback receipts, attempts and failures; paginate with limit and offset.",
                "DELETE /jobs/{id}/webhooks": "Remove a webhook (by id or url).",
            },
            "observability": {
                "GET /health": 'Health check (returns {"status": "ok"}).',
                "GET /metrics": "Prometheus scrape endpoint (text).",
                "GET /metrics/slo": "JSON: latest capture/OCR SLO rollup with per-category p50/p95 + budget breaches.",
                "GET /schema": "This endpoint. Optimized for LLM agents.",
                "GET /openapi.json": "Standard FastAPI OpenAPI 3 schema (for code-gen clients).",
            },
        },
        "cli": {
            "mdwb agent capture <url> [--no-cache]": "Start here: capture a page, wait for it and return its Markdown with a digest and the next commands.",
            "mdwb agent read <job_id>": "Read the next page of a capture's visible Markdown with exact source spans.",
            "mdwb agent watch <job_id>": "Wait for a capture that was still running, or inspect it once.",
            "mdwb fetch <url> [--watch] [--no-cache] [--semantic-post]": "Submit + optionally stream a capture.",
            "mdwb fetch <url> --capture-mode screenshot|auto|pdf": "Capture a web page or render each PDF page for OCR. Auto selects .pdf paths and detects anonymous PDF responses; explicit PDF mode also supports cookie-backed profiles at opaque download URLs. Also available on batch, crawl, agent capture and agent follow.",
            "mdwb crawl <seed_url> [--watch] [--max-pages] [--max-concurrency] [--domain-allowlist]": "Durable bounded parallel crawl.",
            "mdwb crawls list [--status] [--limit] [--offset] [--json]": "Find owned crawls across service restarts without remembering their IDs.",
            "mdwb crawls show <crawl_id> [--json]": "Inspect persisted traversal progress and every page outcome.",
            "mdwb crawls cancel <crawl_id> [--json]": "Request cancellation; inspect the returned state to see whether active children have drained.",
            "mdwb crawls resume <crawl_id> [--max-pages] [--idempotency-key] [--json]": "Continue a terminal partial crawl with its saved settings and reuse completed captures. Returns a new parent without changing the original result.",
            "mdwb search <query> [--crawl-id] [--mode lexical|vector|hybrid]": "Search completed captures in an owned crawl or the matching owned corpus.",
            "mdwb agent search <query> [--crawl-id] [--mode lexical|vector|hybrid]": "Grounded search with revision-bound citation commands and scoped continuations.",
            "mdwb agent reindex (--job-id ID | --crawl-id ID | --all) [--lexical] [--limit 1..5] [--cursor TOKEN]": "Rebuild one page of owned search indexes without recapturing pages; --lexical repairs local source indexes without an embedding provider. Report per-capture failures and resumable actions.",
            "mdwb show <job_id> [--ocr-metrics]": "Dump latest snapshot (table or JSON).",
            "mdwb stream <job_id>": "Tail SSE feed.",
            "mdwb events <job_id>": "Tail NDJSON event log.",
            "mdwb watch <job_id>": "Live progress overlay.",
            "mdwb diag <job_id>": "CfT/Playwright/timings triage.",
            "mdwb dom links --job-id <id>": "Render stored links.json.",
            "mdwb jobs replay manifest <manifest.json>": "Resubmit a stored manifest.",
            "mdwb jobs reprocess <job_id> [--ocr-policy] [--semantic-post/--no-semantic-post] [--no-watch] [--json]": "Reprocess frozen capture evidence as a new job; waits for completion by default.",
            "mdwb jobs ocr-metrics <job_id>": "OCR batch telemetry.",
            "mdwb jobs embeddings search <job_id>": "sqlite-vec section search.",
            "mdwb agent doctor [--ocr-policy]": "Check browser, OCR engine and export on the server's machine and name what to fix.",
            "mdwb agent find <job_id> <query>": "Read each visible literal occurrence with revision-pinned pagination and citation commands.",
            "mdwb agent diff <job_a> <job_b> [--limit 10]": "Find changed sections with exact before and after quotes. Continue, read or cite each revision by its digest.",
            "mdwb agent links <job_id> [--query TEXT] [--source dom|ocr|pdf|both|other]": "Page through stored links and obtain exact follow commands without navigating.",
            "mdwb agent follow <job_id> <index> --links-sha256 DIGEST": "Check the selected link against the saved snapshot before submitting a new capture.",
            "mdwb agent cite <job_id> <span>": "Resolve a Markdown quotation to its source tile.",
            "mdwb agent heading <job_id> <heading> [--occurrence N] [--markdown-sha256 DIGEST]": "Read one section, its outbound links and child headings, with revision-bound continuations.",
            "mdwb agent summarize <job_id> [--sentences 5]": "Source-grounded extractive summary with exact citation continuations.",
            "mdwb agent todos <job_id> [--limit 8]": "Source tasks with exact citation continuations and explicit partial coverage.",
            "mdwb agent extract <job_id> --code [--offset 0] [--limit 25]": "Whole code blocks with revision-pinned paging.",
            "mdwb agent extract <job_id> --values [--kind number|date] [--offset 0] [--limit 25]": "Bounded numeric/date extraction with revision-pinned paging and citation commands.",
            "mdwb jobs bundle <job_id> --out file.tar.zst": "Tar+compress job artifacts.",
            "mdwb artifacts <job_id>": "List every artifact with its path.",
            "mdwb export <job_id>": "Save a capture as a standalone HTML page or PDF.",
            "mdwb warnings tail [--count N]": "Tail ops/warnings.jsonl.",
            "mdwb slo --json": "Latest capture/OCR SLO rollup.",
            "mdwb discover --json": "Static catalog of every endpoint + command (use this for offline discovery).",
            "mdwb demo stream|snapshot|events": "Exercise demo endpoints (no live pipeline).",
            "mdwb resume status --root PATH": "Inspect resume state.",
        },
        "agent_tips": [
            "Always pass reuse_cache=true on retry; the cache_key is content-addressed and stable.",
            "For bulk captures use POST /jobs/batch with a retained Idempotency-Key, then observe /batches/{id}; pending slots do not yet have an accessible individual job.",
            "Prefer GET /jobs/{id}/result.json over /result.md when you need a TOC or outbound link list.",
            "GET /schema gives a 5-KB intent map; GET /openapi.json gives the full type schema (~50 KB).",
            "Webhooks (DONE/FAILED) beat polling for long captures.",
            "Embeddings are 1536-dim float32; send raw vectors in the search body, not text.",
            "For deep research, use mdwb crawl --max-pages 10 + --domain-allowlist to scope.",
        ],
    }


def _compute_live_slo_summary() -> dict[str, Any]:
    """Compute a capture/OCR SLO rollup from the latest manifest index.

    Falls back to an empty rollup when no manifests have been recorded yet, so
    the endpoint is always safe to call (operators use this for dashboards and
    pager health checks).
    """
    import json as _json
    from scripts.compute_slo import (
        compute_slo_summary,
        load_budgets,
    )

    summary: dict[str, Any] = {
        "status": "no-data",
        "categories": {},
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    candidates = [
        Path("benchmarks/production/latest_manifest_index.json"),
        Path("benchmarks/production/weekly_summary.json"),
    ]
    entries: list[dict[str, Any]] = []
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            payload = _json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(payload, list):
            entries = payload
            break
        if isinstance(payload, dict):
            for key in ("entries", "manifests", "items"):
                if isinstance(payload.get(key), list):
                    entries = payload[key]
                    break
            else:
                entries = [payload]
            break
    if entries:
        budgets = load_budgets(None)
        rollup = compute_slo_summary(entries, budget_map=budgets)
        summary = {
            "status": "ok",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "categories": rollup,
            "entry_count": len(entries),
        }
    return summary


@app.get("/metrics/slo", tags=["observability"])
async def metrics_slo() -> dict[str, Any]:
    """Return the latest capture/OCR SLO rollup as JSON.

    Reads the most recent manifest index (production smoke or weekly summary)
    and runs ``compute_slo_summary`` in-process so dashboards and pager checks
    can hit a single stable endpoint instead of running the CLI separately.
    """

    return _compute_live_slo_summary()


@app.get("/jobs/demo")
async def demo_job_snapshot() -> dict:
    """Return a deterministic demo job snapshot."""

    return _demo_snapshot()


async def _call_create_job(
    job_request: JobCreateRequest,
    *,
    tags: list[str] | None = None,
    owner: str | None = None,
) -> JobSnapshot:
    kwargs: dict[str, Any] = {}
    if tags is not None:
        kwargs["tags"] = tags
    if owner is not None:
        kwargs["owner"] = owner
    # Admission can already be durable when a downstream operation raises.
    # A failed invocation must never become another submission.
    return await JOB_MANAGER.create_job(job_request, **kwargs)


@app.post("/jobs", response_model=JobSnapshotResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_job(request: JobSubmissionRequest, http_request: Request) -> JobSnapshotResponse:
    key = _request_idempotency_key(http_request)
    try:
        if key is None:
            snapshot = await JOB_MANAGER.create_job(request)
        else:
            snapshot = await JOB_MANAGER.create_job(request, idempotency_key=key)
    except CaptureAdmissionConflict:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _snapshot_to_response(snapshot)


@app.post(
    "/jobs/import",
    response_model=BundleImportResponse,
    status_code=status.HTTP_201_CREATED,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/zstd": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def import_capture_bundle(request: Request, response: Response) -> BundleImportResponse:
    """Restore a full capture archive without visiting its URL or running OCR."""
    from app.bundle_replay import MAX_BUNDLE_IMPORT_BYTES, BundleImportError, import_bundle

    key = _request_idempotency_key(request)
    media_type = request.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    encoding = request.headers.get("Content-Encoding", "identity").strip().lower()
    if media_type not in {"application/zstd", "application/octet-stream"} or encoding != "identity":
        raise HTTPException(
            status_code=415,
            detail={
                "code": "bundle_media_type",
                "message": "Send a tar.zst archive as application/zstd or application/octet-stream.",
            },
        )
    lengths = request.headers.getlist("Content-Length")
    if len(lengths) > 1 or (lengths and re.fullmatch(r"[0-9]{1,12}", lengths[0]) is None):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "bundle_invalid",
                "message": "Invalid upload length.",
            },
        )
    declared = int(lengths[0]) if lengths else None
    if declared is not None and declared > MAX_BUNDLE_IMPORT_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "bundle_too_large",
                "message": "Capture archives may contain at most 128 MiB of compressed data.",
            },
        )
    slots = _BUNDLE_IMPORT_SLOTS
    if not slots.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            headers={"Retry-After": "1"},
            detail={
                "code": "import_capacity",
                "message": "Capture imports are busy; retry after another import finishes.",
            },
        )
    cancelled = Event()
    try:
        active_store = _active_store()
        owner = get_request_owner(request)
        # The slot covers upload, verification and publication. A cancelled
        # request drains every admitted write before its staging files close.
        async with asyncio.timeout(BUNDLE_IMPORT_TIMEOUT_SECONDS):
            with tempfile.TemporaryDirectory(prefix="mdwb-bundle-import-") as directory:
                bundle = Path(directory) / "capture.tar.zst"
                received = 0
                with bundle.open("xb") as upload:
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > MAX_BUNDLE_IMPORT_BYTES:
                            raise BundleImportError(
                                413,
                                "bundle_too_large",
                                "Capture archive exceeds the compressed upload limit.",
                            )
                        if chunk:
                            await _await_thread_write(partial(upload.write, chunk))
                if not received or (declared is not None and received != declared):
                    raise BundleImportError(
                        400, "bundle_invalid", "The capture archive upload is empty or incomplete."
                    )
                worker = asyncio.create_task(
                    asyncio.to_thread(
                        import_bundle,
                        active_store,
                        bundle,
                        owner=owner,
                        idempotency_key=key,
                        cancelled=cancelled,
                    )
                )
                try:
                    result = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    cancelled.set()
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if not worker.cancelled():
                        worker.exception()
                    raise
        receipt = BundleImportResponse.model_validate(result)
        response.status_code = status.HTTP_200_OK if receipt.reused else status.HTTP_201_CREATED
        response.headers["Cache-Control"] = "private, no-store"
        return receipt
    except BundleImportError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}
        ) from exc
    except TimeoutError as exc:
        cancelled.set()
        raise HTTPException(
            status_code=408,
            detail={
                "code": "import_timeout",
                "message": "The import timed out. Retry the same archive and Idempotency-Key to recover any committed result.",
            },
        ) from exc
    except ClientDisconnect as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "bundle_invalid",
                "message": "The archive upload was interrupted.",
            },
        ) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "import_unavailable",
                "message": "Capture import storage is unavailable; retry the same request.",
            },
        ) from exc
    finally:
        cancelled.set()
        slots.release()


@app.get("/jobs", response_model=JobListResponse)
async def list_jobs(
    http_request: Request,
    state: str | None = None,
    profile_id: str | None = None,
    url_contains: str | None = None,
    cache_hit: bool | None = None,
    tag: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> JobListResponse:
    """List jobs with filters for agent inspection.

    Filters are AND-combined. Tags are stored on RunRecord.metadata; jobs
    submitted via /jobs/batch carry the request's tags automatically so an
    agent can scope a follow-up query (e.g. all jobs in dataset:2026-q1).
    """
    owner = get_request_owner(http_request)
    items, total = await _async_list_jobs(
        state=state,
        profile_id=profile_id,
        owner=owner,
        enforce_owner=True,
        url_contains=url_contains,
        cache_hit=cache_hit,
        tag=tag,
        limit=limit,
        offset=offset,
    )
    applied = {
        k: v
        for k, v in {
            "state": state,
            "profile_id": profile_id,
            "url_contains": url_contains,
            "cache_hit": str(cache_hit) if cache_hit is not None else None,
            "tag": tag,
            "limit": str(limit),
            "offset": str(offset),
        }.items()
        if v is not None
    }
    return JobListResponse(
        items=[JobListItem(**i) for i in items],
        total=total,
        filtered=len(items),
        filters=applied,
    )


@app.post("/jobs/batch", response_model=BatchJobResponse, status_code=status.HTTP_202_ACCEPTED)
async def batch_create_jobs(request: BatchJobRequest, http_request: Request) -> BatchJobResponse:
    """Submit many URLs in one round-trip; each becomes its own job.

    Agents use this for "process this list of pages" workflows so they don't
    pay N×RTT overhead. The response is a list of per-URL outcomes mirroring
    the single-URL POST /jobs contract (id, state, cache_hit, etc.).
    """
    key = _request_idempotency_key(http_request)
    if key is not None:
        try:
            return BatchJobResponse(**await JOB_MANAGER.create_batch(request, idempotency_key=key))
        except CaptureAdmissionConflict:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    owner = get_request_owner(http_request)
    items: list[BatchJobItem] = []
    cache_hits = 0
    queued = 0
    failed = 0
    for url in request.urls:
        try:
            job_request = JobCreateRequest(
                url=url,
                capture_mode=request.capture_mode,
                profile_id=request.profile_id,
                reuse_cache=request.reuse_cache,
                ocr_policy=request.ocr_policy,
                priority=request.priority,
            )
            snapshot = await _call_create_job(job_request, tags=request.tags, owner=owner)
            cache_hit_flag = bool(snapshot.get("cache_hit"))
            if cache_hit_flag:
                cache_hits += 1
            else:
                queued += 1
            items.append(
                BatchJobItem(
                    url=url,
                    job_id=str(snapshot.get("job_id") or snapshot.get("id")),
                    state=str(snapshot.get("state", "PENDING")),
                    cache_hit=cache_hit_flag,
                )
            )
        except Exception as exc:  # pragma: no cover - defensive
            failed += 1
            items.append(BatchJobItem(url=url, error=str(exc)))
    return BatchJobResponse(
        submitted=len(request.urls),
        cache_hits=cache_hits,
        queued=queued,
        failed=failed,
        items=items,
    )


@app.get("/batches", response_model=BatchListResponse)
async def list_batches(limit: int = 50, offset: int = 0) -> BatchListResponse:
    if not 1 <= limit <= 100 or offset < 0:
        raise HTTPException(status_code=422, detail="Invalid batch catalog bounds")
    items, total = await _await_thread_write(
        JOB_MANAGER.store.list_batches,
        owner=current_owner(),
        limit=limit,
        offset=offset,
    )
    return BatchListResponse(
        items=[BatchJobResponse(**item) for item in items],
        total=total,
        filtered=len(items),
        limit=limit,
        offset=offset,
    )


@app.get("/batches/{batch_id}", response_model=BatchJobResponse)
async def batch_status(batch_id: str) -> BatchJobResponse:
    snapshot = await JOB_MANAGER.get_batch(batch_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return BatchJobResponse(**snapshot)


@app.post("/batches/{batch_id}/cancel", response_model=BatchJobResponse)
async def cancel_batch(batch_id: str) -> BatchJobResponse:
    try:
        snapshot = await JOB_MANAGER.cancel_batch(batch_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Batch not found") from None
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return BatchJobResponse(**snapshot)


@app.post("/jobs/crawl", response_model=CrawlResponse, status_code=status.HTTP_202_ACCEPTED)
async def start_crawl(request: CrawlRequest, http_request: Request) -> CrawlResponse:
    """Kick off a multi-URL crawl that reuses the capture pipeline."""
    key = _request_idempotency_key(http_request)
    try:
        crawl_id = await _crawler.start_crawl_request(request, idempotency_key=key)
    except CaptureAdmissionConflict:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    snapshot = await _crawler.aget_crawl_status(crawl_id)
    if snapshot is None:
        if key is not None:
            raise CaptureAdmissionGone("The original crawl is no longer available")
        raise HTTPException(status_code=404, detail="Crawl not found")
    return CrawlResponse(
        crawl_id=crawl_id,
        seed_url=snapshot["seed_url"],
        status=snapshot["status"],
        started_at=snapshot["started_at"],
        max_concurrency=snapshot.get("max_concurrency", 1),
        child_job_ids=[r.get("job_id") for r in snapshot.get("results", []) if r.get("job_id")],
        queued_urls=list(snapshot.get("queued_urls", [])),
    )


@app.get("/crawl", response_model=CrawlListResponse)
async def list_crawls(
    http_request: Request,
    status_filter: CrawlStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> CrawlListResponse:
    """Find owned durable crawls with bounded summaries, including after restart."""
    catalog = await _crawler.alist_crawls(status=status_filter, limit=limit, offset=offset)
    return CrawlListResponse.model_validate(catalog)


@app.get("/crawl/{crawl_id}", response_model=CrawlStatusResponse)
async def get_crawl_status(crawl_id: str, http_request: Request) -> CrawlStatusResponse:
    snapshot = await _crawler.aget_crawl_status(crawl_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Crawl not found")
    return CrawlStatusResponse(
        crawl_id=snapshot["crawl_id"],
        source_crawl_id=snapshot.get("source_crawl_id"),
        reused_pages=snapshot.get("reused_pages", 0),
        seed_url=snapshot["seed_url"],
        status=snapshot["status"],
        started_at=snapshot["started_at"],
        finished_at=snapshot["finished_at"],
        error=snapshot.get("error"),
        cancel_requested=snapshot.get("cancel_requested", False),
        max_pages=snapshot["max_pages"],
        max_depth=snapshot["max_depth"],
        max_concurrency=snapshot.get("max_concurrency", 1),
        visited=snapshot["visited"],
        completed=snapshot["completed"],
        failed=snapshot["failed"],
        active=snapshot.get("active", 0),
        pending=snapshot["pending"],
        queued_urls=snapshot.get("queued_urls", []),
        results=[CrawlUrlResult(**r) for r in snapshot.get("results", [])],
    )


@app.post("/crawl/{crawl_id}/cancel", response_model=CrawlStatusResponse)
async def cancel_crawl(crawl_id: str, http_request: Request) -> CrawlStatusResponse:
    """Stop traversal and all active children; completed crawls remain unchanged."""
    await get_crawl_status(crawl_id, http_request)
    await _crawler.cancel_crawl(crawl_id)
    return await get_crawl_status(crawl_id, http_request)


@app.post(
    "/crawl/{crawl_id}/resume",
    response_model=CrawlStatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def resume_crawl(
    crawl_id: str,
    request: CrawlResumeRequest,
    http_request: Request,
) -> CrawlStatusResponse:
    """Continue a terminal crawl in a new parent, reusing its completed captures."""
    key = _request_idempotency_key(http_request)
    try:
        resumed_id = await _crawler.resume_crawl_request(crawl_id, request, idempotency_key=key)
    except CrawlResumeError as exc:
        raise HTTPException(
            status_code=exc.status,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except CaptureAdmissionConflict:
        raise
    except CrawlNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail="Crawl or a captured page is unavailable"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await get_crawl_status(resumed_id, http_request)


@app.exception_handler(CrawlExportError)
async def crawl_export_failed(request: Request, exc: CrawlExportError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": str(exc)}},
        headers={
            "Cache-Control": "private, no-store",
            **({"Retry-After": "1"} if exc.status == 429 else {}),
        },
    )


@app.get("/crawl/{crawl_id}/export.jsonl")
async def crawl_export_document(crawl_id: str) -> Response:
    """Verify an entire terminal crawl before sending its portable source corpus."""
    document = await export_crawl(_active_store(), crawl_id)
    try:
        return ExportDocumentResponse(
            document,
            media_type="application/x-ndjson",
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "Content-Disposition": 'attachment; filename="crawl.jsonl"',
                "Content-Length": str(len(document.content)),
                "ETag": f'"{document.sha256}"',
                "X-Content-SHA256": document.sha256,
            },
        )
    except BaseException:
        document.release()
        raise


async def _request_for_recapture(
    job_id: str,
    snapshot: JobSnapshot,
    *,
    owner: str | None,
    reuse_cache: bool,
) -> JobCreateRequest:
    """Reconstruct the admitted request even if the job never produced a manifest."""
    url = snapshot.get("url")
    if not url:
        raise ValueError("Original job has no URL")
    raw_manifest = snapshot.get("manifest")
    manifest = dict(raw_manifest) if isinstance(raw_manifest, Mapping) else {}
    manifest.update(url=url, profile_id=snapshot.get("profile_id"))
    active_store = _active_store()
    saved = await asyncio.to_thread(active_store.fetch_dispatch, job_id, owner=owner)
    if saved is not None:
        # A cache clone shares its source's manifest but owns its admission.
        manifest["request_options"] = saved[0]
    request = request_from_manifest(manifest)
    request.reuse_cache = reuse_cache
    # A different API process may have edited the tags after this snapshot.
    record = await _async_fetch_run(active_store, job_id)
    tags = record.tags if record is not None else snapshot.get("tags")
    request.tags = list(tags or [])
    return request


@app.post(
    "/jobs/{job_id}/rerun", response_model=JobRerunResponse, status_code=status.HTTP_202_ACCEPTED
)
async def rerun_job(
    job_id: str,
    http_request: Request,
    reuse_cache: bool = False,
    priority: CapturePriority | None = Query(
        None, description="Queue override; omitted inherits the source request"
    ),
) -> JobRerunResponse:
    """Re-capture the same URL with the same profile/OCR/tags.

    A new job_id is created; the original is unchanged. Tags persist so a
    follow-up GET /jobs?tag=X query can find both. Use this instead of
    re-posting the URL when the agent only knows the existing job_id.
    """
    owner = get_request_owner(http_request)
    snapshot = await _async_get_snapshot(job_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        new_request = await _request_for_recapture(
            job_id,
            snapshot,
            owner=owner,
            reuse_cache=reuse_cache,
        )
        if priority is not None:
            new_request.priority = priority
        new_snapshot = await _call_create_job(new_request, tags=new_request.tags, owner=owner)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    new_id = str(new_snapshot.get("job_id") or new_snapshot.get("id") or "")
    return JobRerunResponse(
        original_job_id=job_id,
        new_job_id=new_id,
        url=new_request.url,
        reuse_cache=reuse_cache,
    )


@app.post("/jobs/{job_id}/diff", response_model=JobDiffResponse)
async def diff_jobs(job_id: str, request: JobDiffRequest, http_request: Request) -> JobDiffResponse:
    """Compare saved revisions. Continue a page with next_offset and both returned Markdown hashes."""
    await asyncio.to_thread(check_job_owner_access, http_request, request.other_job_id)
    active_store = _active_store()

    async def read_capture(identifier: str, pin: str | None) -> ComparisonCapture:
        snapshot = await _async_get_snapshot(identifier)
        if snapshot is None:
            raise HTTPException(status_code=404, detail=f"Job {identifier} not found")
        if snapshot.get("state") != JobState.DONE:
            # A separate worker may have committed after this API cached its snapshot.
            run = await _async_fetch_run(active_store, identifier)
            if run is None or run.status != JobState.DONE:
                raise HTTPException(
                    status_code=409, detail=f"Job {identifier} has no completed capture"
                )
        try:
            return await asyncio.to_thread(
                ComparisonCapture,
                active_store,
                identifier,
                str(snapshot.get("url") or ""),
                pin,
                request.include_links,
                _normalize_links_anchors,
            )
        except CitationError as exc:
            raise HTTPException(
                status_code=exc.status, detail={"code": exc.code, "message": str(exc)}
            ) from exc
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPException(
                status_code=404, detail=f"Capture artifacts missing for {identifier}"
            ) from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "source_mismatch",
                    "message": f"Unreadable capture evidence for {identifier}",
                },
            ) from exc

    before = await read_capture(job_id, request.a_markdown_sha256)
    after = await read_capture(request.other_job_id, request.b_markdown_sha256)
    result = await asyncio.to_thread(compare_captures, before, after, request)
    for capture in (before, after):
        start = len(result.warnings)
        _article_capture_warnings(result, capture.manifest)
        result.warnings[start:] = [
            f"{capture.job_id}: {warning}" for warning in result.warnings[start:]
        ]
    return result


def _search_cursor_error(error: SearchCursorError) -> HTTPException:
    return HTTPException(
        status_code=409 if error.stale else 400,
        detail={"code": "stale_search" if error.stale else "invalid_cursor", "message": str(error)},
    )


@app.post("/jobs/search", response_model=JobSearchResponse | RetrievalResponse)
async def search_jobs(
    request: JobSearchRequest,
    http_request: Request,
) -> JobSearchResponse | RetrievalResponse:
    """Search the complete owned corpus with exact, revision-bound excerpts."""
    active_store = _active_store()
    owner = get_request_owner(http_request)
    scope = request.model_dump(exclude={"cursor"})
    if request.mode != "lexical":
        scope["model"] = request.model or settings.embedders.default_model
        scope["state"] = request.state or "DONE"
    try:
        page = SearchPage(owner=owner, scope=scope, cursor=request.cursor)
    except SearchCursorError as exc:
        raise _search_cursor_error(exc) from exc
    if request.crawl_id is not None:
        try:
            # Refuse inaccessible collections before asking an embedding backend
            # to process the query. The scan rechecks scope in its own snapshot.
            await asyncio.to_thread(
                active_store.validate_crawl_scope,
                request.crawl_id,
                owner=owner,
            )
        except CrawlNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Crawl not found") from exc
    if request.mode != "lexical":
        from app.embedders import list_embedders

        model = request.model or settings.embedders.default_model
        if model not in list_embedders():
            raise HTTPException(status_code=400, detail="Unknown embedding model")
        try:
            _, vectors, space = await _embed_texts(model, [request.query])
            vector = vectors[0]
        except Exception as exc:
            LOGGER.warning("Search query embedding failed: %s", type(exc).__name__)
            raise HTTPException(
                status_code=503,
                detail={"code": "embedding-unavailable", "model": model},
            ) from exc
        try:
            return await retrieve(
                active_store,
                RetrievalRequest.model_validate(scope),
                owner=owner,
                query_vector=vector,
                embedding_space=space,
                page=page,
            )
        except CrawlNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Crawl not found") from exc
        except SearchCursorError as exc:
            raise _search_cursor_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid-retrieval", "message": str(exc)}
            ) from exc
    try:
        result = await active_store.asearch_markdown(
            query=request.query,
            job_id=request.job_id,
            crawl_id=request.crawl_id,
            state=request.state,
            owner=owner,
            url_contains=request.url_contains,
            tag=request.tag,
            limit=request.limit,
            context_chars=request.context_chars,
            distinct_revisions=request.distinct_revisions,
            page=page,
            rank_window=request.rank_window or MAX_SEARCH_WINDOW,
        )
    except CrawlNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Crawl not found") from exc
    except SearchCursorError as exc:
        raise _search_cursor_error(exc) from exc
    return JobSearchResponse.model_validate(result)


@app.post("/embeddings/text", response_model=EmbeddingTextResponse)
async def embed_text(request: EmbeddingTextRequest) -> EmbeddingTextResponse:
    """Compute a vector for ``request.text`` using the named embedder.

    Supported embedders (see :func:`app.embedders.list_embedders`):
    - ``hash-bucket-v1`` (default): deterministic 1536-dim projection, no model weights
    - ``openai-compatible``: proxies to any OpenAI-compatible /v1/embeddings endpoint
      (reads ``OPENAI_BASE_URL`` / ``OPENAI_API_KEY`` / ``OPENAI_EMBEDDING_MODEL``)
    - ``sentence-transformers``: local model, requires the optional ``local-ocr`` extras
    """
    from app.embedders import list_embedders

    known = list_embedders()
    if request.model not in known:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown embedder {request.model!r}; known: {known}",
        )
    try:
        _, vectors, _ = await _embed_texts(request.model, [request.text])
        vector = vectors[0]
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"embedder {request.model!r} failed: {exc}",
        ) from exc
    return EmbeddingTextResponse(
        model=request.model,
        dim=len(vector),
        vector=vector,
        text_chars=len(request.text),
    )


@app.get("/metrics/slo.json", response_model=dict)
async def metrics_slo_json() -> dict:
    """JSON variant of /metrics/slo (identical content, .json suffix for clarity).

    Some agents prefer explicit .json extensions; this route exists purely
    for that convention.
    """

    return _compute_live_slo_summary()


@app.get("/schema.json", response_model=dict)
async def schema_json() -> dict:
    """Machine-readable version of /schema.

    Identical payload; the .json suffix matches the convention many
    code-gen clients use to discover typed specs.
    """

    return await schema_discovery()


@app.get("/jobs/stream")
async def jobs_global_stream(request: Request, after: str | None = None) -> StreamingResponse:
    """Stream this owner's job events with the per-job sequence contract."""
    after = request.headers.get("last-event-id") or after
    epoch, next_sequence, entries = await JOB_MANAGER.read_global_history()
    try:
        cursor = after if after is not None else f"{epoch}:{next_sequence - 1}"
        backlog = JOB_MANAGER.global_events_after(cursor, epoch, next_sequence, entries)
    except GlobalEventHistoryGap as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    queue = JOB_MANAGER.subscribe_all()

    async def event_generator() -> AsyncIterator[str]:
        last_cursor = cursor
        try:
            # Establish the tail before live delivery, even for an empty owner.
            # Replays commit their own cursors below, without skipping backlog.
            if not backlog:
                yield f'id: {cursor}\ndata: {{"event":"subscribed"}}\n\n'
            for entry in backlog:
                last_cursor = entry["cursor"]
                yield f"id: {last_cursor}\ndata: {_serialize_log_entry(entry)}\n\n"
            while not await request.is_disconnected():
                try:
                    JOB_MANAGER.check_event_journal()
                except EventPersistenceError:
                    yield 'event: error\ndata: {"code":"event-journal-unavailable"}\n\n'
                    break
                try:
                    entry = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    entry = None
                previous = int(last_cursor.split(":")[1])
                sequence = int(entry["cursor"].split(":")[1]) if entry else None
                if sequence is not None and sequence <= previous:
                    continue
                if entry is None or sequence != previous + 1:
                    try:
                        page = await JOB_MANAGER.read_global_history()
                        missed = JOB_MANAGER.global_events_after(last_cursor, *page)
                    except GlobalEventHistoryGap as exc:
                        yield f"event: gap\ndata: {json.dumps(exc.detail)}\n\n"
                        break
                    except EventPersistenceError:
                        yield 'event: error\ndata: {"code":"event-journal-unavailable"}\n\n'
                        break
                else:
                    missed = [entry]
                if not missed:
                    yield ": heartbeat\n\n"
                for event in missed:
                    last_cursor = event["cursor"]
                    yield f"id: {last_cursor}\ndata: {_serialize_log_entry(event)}\n\n"
        finally:
            JOB_MANAGER.unsubscribe_all(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/jobs/{job_id}", response_model=JobSnapshotResponse)
async def fetch_job(job_id: str) -> JobSnapshotResponse:
    await JOB_MANAGER.restore_job_history(job_id)
    try:
        snapshot = await _async_get_snapshot(job_id)
    except KeyError as exc:  # pragma: no cover - runtime only
        raise HTTPException(status_code=404, detail="Job not found") from exc
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return _snapshot_to_response(snapshot)


@app.get("/jobs/{job_id}/preview")
async def job_markdown_preview(
    job_id: str, after: int | None = Query(default=None, ge=-1)
) -> Response:
    """Return provisional tile text without publishing an unfinished result."""
    try:
        payload = await asyncio.to_thread(_active_store().read_markdown_preview, job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    headers = {"Cache-Control": "no-store"}
    if after is not None and after == payload["sequence"]:
        return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
    return JSONResponse(payload, headers=headers)


@app.post("/replay", response_model=JobSnapshotResponse, status_code=status.HTTP_202_ACCEPTED)
async def replay_job(request: ReplayRequest, http_request: Request) -> JobSnapshotResponse:
    """Replay a stored manifest by enqueueing a new capture with the same URL/profile."""
    owner = get_request_owner(http_request)
    try:
        manifest = request.manifest
        if request.priority is not None:
            options = request_from_manifest(manifest)
            options.priority = request.priority
            manifest = {**manifest, "request_options": options.model_dump(mode="json")}
        if owner is not None:
            try:
                snapshot = await JOB_MANAGER.replay_job(manifest, owner=owner)
            except TypeError:
                snapshot = await JOB_MANAGER.replay_job(manifest)
        else:
            snapshot = await JOB_MANAGER.replay_job(manifest)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _snapshot_to_response(snapshot)


@app.get("/jobs/{job_id}/stream")
async def job_stream(job_id: str, request: Request, after: int | None = None) -> StreamingResponse:
    header_cursor = request.headers.get("last-event-id")
    if header_cursor is not None:
        if len(header_cursor) > 20 or not re.fullmatch(r"-1|[0-9]+", header_cursor):
            raise HTTPException(status_code=400, detail="Invalid job event cursor")
        after = int(header_cursor)
    if after is not None and after < -1:
        raise HTTPException(status_code=400, detail="Event cursor must be at least -1")
    if job_id == "demo":
        queue = asyncio.Queue()
        backlog = [{"event": "snapshot", "snapshot": _demo_snapshot()}]
    else:
        try:
            backlog = await JOB_MANAGER.replay_job_events(job_id, min_sequence=after)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        except EventHistoryGap as exc:
            raise HTTPException(status_code=409, detail=exc.detail) from exc
        if not backlog and after is None:
            # A pre-journal run has a current persisted result, but no replayable
            # history. Show that result without manufacturing a sequence/ID.
            backlog = [{"event": "snapshot", "snapshot": await _async_get_snapshot(job_id)}]
        queue = JOB_MANAGER.subscribe_live_job_events(job_id)

    async def event_generator() -> AsyncIterator[str]:
        try:
            async for entry in _job_event_feed(job_id, request, backlog, queue, after):
                if entry["event"] == "heartbeat":
                    yield ": heartbeat\n\n"
                    continue
                if entry["event"] in {"gap", "error"}:
                    yield f"event: {entry['event']}\ndata: {_serialize_log_entry(entry)}\n\n"
                    break
                snapshot = entry.get("snapshot", {})
                for event_name, payload in _snapshot_events(snapshot):
                    yield _sse_frame(event_name, payload)
                if entry["event"] != "snapshot":
                    payload = json.dumps(entry.get("data", {}))
                    yield _sse_frame(entry["event"], payload)
                if snapshot.get("state") == "DONE" and job_id != "demo":
                    try:
                        markdown = await asyncio.to_thread(JOB_MANAGER.store.read_markdown, job_id)
                    except (KeyError, FileNotFoundError):
                        markdown = ""
                    if markdown:
                        yield _sse_frame("raw", markdown)
                # Commit the ID only AFTER the complete HTML/raw group. A
                # disconnect halfway through safely replays the whole group.
                sequence = _extract_sequence(entry)
                if sequence is not None:
                    yield f"event: job-event\nid: {sequence}\ndata: {_serialize_log_entry(entry)}\n\n"
        finally:
            if job_id != "demo":
                JOB_MANAGER.unsubscribe_events(job_id, queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


async def _job_event_feed(
    job_id: str,
    request: Request,
    backlog: list[dict[str, Any]],
    queue: asyncio.Queue[dict[str, Any]],
    after: int | None,
) -> AsyncIterator[dict[str, Any]]:
    """Replay retained events and repair bounded queue drops for both transports."""
    last_sequence = _extract_sequence(backlog[-1]) if backlog else after
    if last_sequence is None:
        last_sequence = -1
    for entry in backlog:
        yield entry
    heartbeat = 0
    while not await request.is_disconnected():
        try:
            JOB_MANAGER.check_event_journal()
        except EventPersistenceError:
            yield {"event": "error", "code": "event-journal-unavailable"}
            return
        try:
            entry = await asyncio.wait_for(queue.get(), timeout=1)
        except asyncio.TimeoutError:
            entry = None
        sequence = _extract_sequence(entry) if entry is not None else None
        if sequence is not None and sequence <= last_sequence:
            continue
        if job_id != "demo" and (entry is None or sequence != last_sequence + 1):
            try:
                missed = await JOB_MANAGER.replay_job_events(job_id, min_sequence=last_sequence)
            except EventHistoryGap as exc:
                yield {"event": "gap", **exc.detail}
                return
            except EventPersistenceError:
                yield {"event": "error", "code": "event-journal-unavailable"}
                return
            except KeyError:
                yield {"event": "error", "code": "job-not-found"}
                return
        else:
            missed = [entry] if entry is not None else []
        if not missed:
            heartbeat += 1
            metrics.increment_sse_heartbeat()
            yield {
                "event": "heartbeat",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data": {"count": heartbeat},
            }
            continue
        heartbeat = 0
        for event in missed:
            last_sequence = event["sequence"]
            yield event


@app.get("/jobs/{job_id}/events")
async def job_events(
    job_id: str, request: Request, since: str | None = None, after: int | None = None
) -> StreamingResponse:
    parsed_since = _parse_since(since)
    if after is not None and after < -1:
        raise HTTPException(status_code=400, detail="Event cursor must be at least -1")
    try:
        backlog = await JOB_MANAGER.replay_job_events(job_id, min_sequence=after)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except EventHistoryGap as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    queue = JOB_MANAGER.subscribe_live_job_events(job_id)

    async def event_generator() -> AsyncIterator[str]:

        try:
            async for entry in _job_event_feed(job_id, request, backlog, queue, after):
                if parsed_since is not None and "sequence" in entry:
                    timestamp = _parse_since(entry.get("timestamp"))
                    if timestamp is None or timestamp < parsed_since:
                        continue
                yield _serialize_log_entry(entry) + "\n"

        finally:
            JOB_MANAGER.unsubscribe_events(job_id, queue)

    return StreamingResponse(event_generator(), media_type="application/x-ndjson")


@app.get("/jobs/{job_id}/links.json")
async def job_links(job_id: str) -> list[dict[str, object]]:
    """Return stored links for a job, falling back to demo data when requested."""

    if job_id == "demo":
        blended = blend_dom_with_ocr(dom_links=demo_dom_links(), ocr_links=demo_ocr_links())
        return serialize_links(blended)
    active_store = _active_store()
    try:
        payload = await _async_read_links(active_store, job_id)
        return _normalize_links_anchors(payload)
    except (json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Corrupt links.json: {exc}",
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@app.get("/jobs/{job_id}/manifest.json")
async def job_manifest(job_id: str) -> JSONResponse:
    active_store = _active_store()
    try:
        manifest = await _async_read_manifest(active_store, job_id)
    except (json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Corrupt manifest.json: {exc}") from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Manifest not available yet") from None
    return JSONResponse(manifest)


@app.get("/jobs/{job_id}/slo", response_model=Slosummary)
async def job_slo(job_id: str) -> Slosummary:
    """Per-job SLO summary for a single capture.

    Reads the manifest from the store and returns p50/p95 capture/OCR/total
    timings, plus budget breach count if a budget file is configured.
    """
    active_store = _active_store()
    try:
        manifest = await _async_read_manifest(active_store, job_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Manifest not found: {exc}") from exc
    if not isinstance(manifest, dict):
        raise HTTPException(status_code=404, detail="Manifest is empty")
    timings = manifest.get("timings") or {}
    p50_total = timings.get("total_ms")
    p95_total = p50_total  # single sample
    p50_cap = timings.get("capture_ms")
    p95_cap = p50_cap
    p50_ocr = timings.get("ocr_ms")
    p95_ocr = p50_ocr
    budget_ms: int | None = None
    breaches = 0
    try:
        from scripts.compute_slo import load_budgets

        budgets = load_budgets(None)
        # Use a category key fallback: profile_id or "default"
        category = (manifest.get("environment") or {}).get("profile_id") or "default"
        budget_ms = budgets.get(category) or budgets.get("default")
    except Exception:
        budget_ms = None
    if budget_ms and p95_total is not None and int(p95_total) > int(budget_ms):
        breaches = 1
    return Slosummary(
        p50_total_ms=p50_total,
        p95_total_ms=p95_total,
        p50_capture_ms=p50_cap,
        p95_capture_ms=p95_cap,
        p50_ocr_ms=p50_ocr,
        p95_ocr_ms=p95_ocr,
        budget_ms=budget_ms,
        budget_breaches=breaches,
        status="within_budget" if breaches == 0 else "breach",
        count=1,
    )


@app.post("/jobs/{job_id}/tag", response_model=JobTagResponse)
async def job_add_tag(job_id: str, request: JobTagRequest) -> JobTagResponse:
    """Append a tag to a job so it shows up in `GET /jobs?tag=...` queries."""
    try:
        await JOB_MANAGER.add_tag(job_id, request.tag)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    snap = await _async_get_snapshot(job_id) or {}
    return JobTagResponse(job_id=job_id, tags=list(snap.get("tags") or []))


@app.post("/jobs/{job_id}/tags", response_model=JobTagResponse)
async def job_add_tags(job_id: str, request: JobTagMultiRequest) -> JobTagResponse:
    """Append multiple tags to a job in one call.

    Idempotent: existing tags are not duplicated. Returns the final tag set so
    agents don't have to follow up with GET /jobs/{id}/tag.
    """
    try:
        tags = await JOB_MANAGER.add_tags(job_id, list(request.tags))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    return JobTagResponse(job_id=job_id, tags=tags)


@app.delete("/jobs/{job_id}/tag/{tag}", response_model=JobTagResponse)
async def job_remove_tag(job_id: str, tag: str) -> JobTagResponse:
    """Remove a single tag by value.

    Path-encoded so ``/`` in tag names is escaped as ``%2F`` (rare but supported).
    """
    try:
        tags = await JOB_MANAGER.remove_tag(job_id, tag)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    return JobTagResponse(job_id=job_id, tags=tags)


@app.post("/jobs/{job_id}/cancel", response_model=JobSnapshotResponse)
async def job_cancel(job_id: str, reason: str = "cancelled by user") -> JobSnapshotResponse:
    """Accept cancellation and return current state while an active worker drains."""
    await JOB_MANAGER.cancel_job(job_id, reason=reason)
    snapshot = await _async_get_snapshot(job_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return _snapshot_to_response(snapshot)


@app.post("/jobs/{job_id}/share", response_model=JobShareResponse)
async def share_job(
    job_id: str,
    ttl_seconds: int = 86_400,
) -> JobShareResponse:
    """Mint a signed share token (HMAC-SHA256, WEBHOOK_SECRET-bound)."""
    import time
    import hmac
    import hashlib
    import base64
    import json as _json
    from datetime import datetime, timezone

    if await _async_get_snapshot(job_id) is None:
        raise HTTPException(status_code=404, detail="Job not found")
    secret = (settings.webhook_secret or "mdwb-dev-webhook").encode("utf-8")
    if settings.REQUIRE_API_KEY and (
        settings.webhook_secret == "mdwb-dev-webhook" or len(secret) < 32
    ):
        raise HTTPException(
            status_code=503, detail="Configure a private WEBHOOK_SECRET before sharing"
        )
    if JOB_MANAGER.get_snapshot(job_id) is None:
        raise HTTPException(status_code=404, detail="Job not found")
    expires_at = int(time.time()) + max(60, ttl_seconds)
    payload = {"job_id": job_id, "exp": expires_at}
    body = _json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret, body, hashlib.sha256).digest()
    token = base64.urlsafe_b64encode(body + b"." + sig).decode("ascii").rstrip("=")
    return JobShareResponse(
        job_id=job_id,
        token=token,
        expires_at=datetime.fromtimestamp(expires_at, tz=timezone.utc).isoformat(),
        share_url=f"/jobs/share/{token}",
    )


def _redact_public_manifest(manifest: Any) -> dict[str, Any] | None:
    if not isinstance(manifest, Mapping):
        return None
    redacted: dict[str, Any] = {}
    sensitive_keys = {
        "profile_id",
        "owner",
        "api_key",
        "webhook_secret",
        "cache_seed",
        "cache_key",
        "manifest_path",
        "storage_state_path",
        "cache_path",
        "artifact_root",
    }
    storage_cfg = getattr(settings, "storage", None)
    cache_root_str = str(
        getattr(storage_cfg, "cache_root", getattr(settings, "cache_root", "/tmp"))
    )
    profiles_root_str = str(
        getattr(storage_cfg, "profiles_root", getattr(settings, "profiles_root", "/tmp"))
    )

    def _clean_val(val: Any) -> Any:
        if isinstance(val, Mapping):
            return _redact_public_manifest(val)
        if isinstance(val, list):
            return [_clean_val(v) for v in val if not (isinstance(v, str) and "mdwb_" in v)]
        return val

    for key, value in manifest.items():
        if str(key).lower() in sensitive_keys:
            continue
        if isinstance(value, str):
            if "mdwb_" in value:
                continue
            if value.startswith(
                ("/tmp/", "/var/", "/home/", "/data/", cache_root_str, profiles_root_str)
            ):
                continue
        redacted[str(key)] = _clean_val(value)
    return redacted


@app.get("/jobs/share/{token}", response_model=JobSharePublicResponse)
async def public_share_view(token: str) -> JobSharePublicResponse:
    """Resolve a share token; return redacted public snapshot (no API key needed)."""
    import hmac
    import hashlib
    import base64
    import json as _json
    import time as _time

    secret = (settings.webhook_secret or "mdwb-dev-webhook").encode("utf-8")
    if settings.REQUIRE_API_KEY and (
        settings.webhook_secret == "mdwb-dev-webhook" or len(secret) < 32
    ):
        raise HTTPException(status_code=404, detail="Invalid share token")
    pad = "=" * ((4 - len(token) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(token + pad)
    except Exception:
        raise HTTPException(status_code=404, detail="Invalid share token") from None
    if len(decoded) < 34 or decoded[-33:-32] != b".":
        raise HTTPException(status_code=404, detail="Invalid share token")
    body, sig = decoded[:-33], decoded[-32:]
    expected = hmac.new(secret, body, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=404, detail="Invalid share token")
    try:
        payload = _json.loads(body)
    except Exception:
        raise HTTPException(status_code=404, detail="Invalid share token") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("exp"), int):
        raise HTTPException(status_code=404, detail="Invalid share token")
    if payload["exp"] < _time.time():
        raise HTTPException(status_code=404, detail="Share token expired")
    target_job = payload.get("job_id")
    if not isinstance(target_job, str):
        raise HTTPException(status_code=404, detail="Invalid share token")
    snap = await _async_get_snapshot(target_job)
    if snap is None:
        raise HTTPException(status_code=404, detail="Job not found")
    raw_manifest = snap.get("manifest") or {}
    public_fields = {
        "tiles_total",
        "capture_ms",
        "ocr_ms",
        "stitch_ms",
        "cft_label",
        "cft_version",
        "playwright_version",
        "browser_transport",
        "screenshot_style_hash",
        "long_side_px",
        "selected_ocr_model",
    }
    manifest = {key: value for key, value in raw_manifest.items() if key in public_fields}
    from urllib.parse import urlsplit, urlunsplit

    source_url = urlsplit(str(snap.get("url") or ""))
    public_url = urlunsplit(
        (source_url.scheme, source_url.netloc.rsplit("@", 1)[-1], source_url.path, "", "")
    )
    return JobSharePublicResponse(
        job_id=target_job,
        url=public_url,
        state=str(snap.get("state", "UNKNOWN")),
        cache_hit=bool(snap.get("cache_hit")),
        created_at=str(snap.get("started_at") or "") or None,
        finished_at=str(snap.get("finished_at") or "") or None,
        manifest=manifest,
        share_expires_at=str(payload.get("exp") or ""),
    )


@app.post("/jobs/{job_id}/embeddings/store", response_model=EmbeddingStoreResponse)
async def store_embeddings(job_id: str, request: EmbeddingStoreRequest) -> EmbeddingStoreResponse:
    """Re-compute and persist section embeddings (any model in /embedders)."""
    from app.embedders import list_embedders
    from app.retrieval import IndexRebuildError, build_rebuild_embeddings, read_index_source

    model = request.model or settings.embedders.default_model
    if model not in list_embedders():
        raise HTTPException(
            status_code=400,
            detail=f"Unknown embedder {model!r}; known: {list_embedders()}",
        )
    active_store = _active_store()
    owner = current_owner()
    try:
        source = await active_store._run_file_io(
            partial(
                read_index_source,
                active_store,
                job_id,
                owner=owner,
                sections=request.sections,
            )
        )
    except IndexRebuildError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": exc.message}
        ) from exc
    except (KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="Capture Markdown not found") from exc
    except UnicodeError as exc:
        raise HTTPException(status_code=422, detail="Capture Markdown is not UTF-8") from exc
    except ValueError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    try:
        dim, vectors, space = await _embed_texts(model, [spec["text"] for spec in source.sections])
        sections = await active_store._run_file_io(
            partial(
                build_rebuild_embeddings,
                source,
                model=model,
                vectors=vectors,
                embedding_space=space,
            )
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"embedder {model} failed") from exc

    try:
        removed = await active_store._run_file_io(
            partial(
                active_store.publish_index_embeddings,
                source,
                owner=owner,
                sections=sections,
                model=model,
                replace_run=request.replace,
            )
        )
    except IndexRebuildError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": exc.message}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Failed to persist embeddings") from exc

    return EmbeddingStoreResponse(
        job_id=job_id,
        model=model,
        stored=len(sections),
        # The single-job endpoint counts replacement writes, or removals for an empty source.
        replaced=(len(sections) or removed) if request.replace else 0,
        dim=dim,
    )


def _rebuild_continuation(
    request: EmbeddingRebuildRequest | SourceIndexRebuildRequest,
    owner: str | None,
    *,
    source_index_version: int | None = None,
) -> tuple[str, datetime, tuple[datetime, str] | None, dict[str, Any]]:
    """Validate continuation as untrusted input; every page separately authorizes its scope."""
    scope = request.model_dump(include={"job_id", "crawl_id", "all"})
    owner_binding = hashlib.sha256(json.dumps(owner).encode("utf-8")).hexdigest()
    identity_key = "source_index" if source_index_version is not None else "model"
    requested_identity = (
        f"source-index-v{source_index_version}"
        if source_index_version is not None
        else request.model
        if isinstance(request, EmbeddingRebuildRequest)
        else None
    )
    now = datetime.now(timezone.utc)
    if request.cursor is None:
        model = requested_identity or settings.embedders.default_model
        return (
            model,
            now,
            None,
            {
                "version": 1,
                "scope": scope,
                "owner": owner_binding,
                identity_key: model,
                "cutoff": now.isoformat(),
            },
        )
    try:
        encoded = request.cursor + "=" * (-len(request.cursor) % 4)
        saved = json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True))
        if (
            not isinstance(saved, dict)
            or set(saved) != {"version", "scope", "owner", identity_key, "cutoff", "after"}
            or type(saved["version"]) is not int
            or saved["version"] != 1
            or saved["scope"] != scope
            or saved["owner"] != owner_binding
            or not isinstance(saved[identity_key], str)
            or not 1 <= len(saved[identity_key]) <= 128
            or requested_identity is not None
            and saved[identity_key] != requested_identity
            or not isinstance(saved["after"], list)
            or len(saved["after"]) != 2
            or not isinstance(saved["after"][1], str)
            or not 1 <= len(saved["after"][1]) <= 128
        ):
            raise ValueError("Invalid continuation identity")
        cutoff = datetime.fromisoformat(saved["cutoff"])
        after = datetime.fromisoformat(saved["after"][0])
        if cutoff.tzinfo is None or after.tzinfo is None or cutoff > now or after > cutoff:
            raise ValueError("Invalid continuation timestamps")
        return saved[identity_key], cutoff, (after, saved["after"][1]), saved
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise HTTPException(
            400,
            detail={
                "code": "invalid_cursor",
                "message": "Rebuild cursor is invalid for this owner, scope or index",
            },
        ) from exc


def _encode_rebuild_cursor(continuation: dict[str, Any], started: datetime, job_id: str) -> str:
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    continuation["after"] = [started.isoformat(), job_id]
    return (
        base64.urlsafe_b64encode(
            json.dumps(continuation, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )


@app.post("/source-index/rebuild", response_model=SourceIndexRebuildResponse)
async def rebuild_local_source_index(
    request: SourceIndexRebuildRequest,
) -> SourceIndexRebuildResponse:
    """Rebuild one bounded page of local indexes without an embedding provider."""
    from app.retrieval import IndexRebuildError
    from app.source_index import SOURCE_INDEX_VERSION, rebuild_source_index

    owner = current_owner()
    _, cutoff, after, continuation = _rebuild_continuation(
        request,
        owner,
        source_index_version=SOURCE_INDEX_VERSION,
    )
    active_store = _active_store()
    try:
        records, has_more = await active_store._run_file_io(
            partial(
                active_store.index_rebuild_page,
                owner=owner,
                cutoff=cutoff,
                after=after,
                limit=request.limit,
                job_id=request.job_id,
                crawl_id=request.crawl_id,
            )
        )
    except CrawlNotFoundError as exc:
        raise HTTPException(404, detail="Crawl not found") from exc
    except IndexRebuildError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if request.job_id is not None and not records and request.cursor is None:
        raise HTTPException(
            404, detail={"code": "capture_not_found", "message": "Capture not found"}
        )

    result = SourceIndexRebuildResponse(version=SOURCE_INDEX_VERSION)
    for record in records:
        item = SourceIndexRebuildItem(
            job_id=record.id,
            url=record.url,
            version=SOURCE_INDEX_VERSION,
            status="failed",
        )
        try:
            rebuilt = await active_store._run_file_io(
                partial(
                    rebuild_source_index,
                    active_store,
                    job_id=record.id,
                    owner=owner,
                    crawl_id=request.crawl_id,
                )
            )
            if rebuilt["job_id"] != record.id or rebuilt["version"] != SOURCE_INDEX_VERSION:
                raise ValueError("Source index returned an inconsistent capture identity")
            item = SourceIndexRebuildItem(status="rebuilt", **rebuilt)
        except IndexRebuildError as exc:
            item.error_code, item.error = exc.code, exc.message
        except Exception:
            item.error_code = "persistence_failed"
            item.error = "Source index publication failed; retry this capture."
        result.items.append(item)
    if has_more and records:
        last = records[-1]
        result.next_cursor = _encode_rebuild_cursor(continuation, last.started_at, last.id)
    return result


@app.post("/embeddings/rebuild", response_model=EmbeddingRebuildResponse)
async def rebuild_embeddings(request: EmbeddingRebuildRequest) -> EmbeddingRebuildResponse:
    """Repair existing captures' search indexes without changing their capture artifacts."""
    from app.embedders import list_embedders
    from app.retrieval import (
        IndexRebuildError,
        build_rebuild_embeddings,
        read_rebuild_source,
    )

    owner = current_owner()
    model, cutoff, after, continuation = _rebuild_continuation(request, owner)
    if model not in list_embedders():
        raise HTTPException(
            400, detail={"code": "unknown_embedder", "message": "Unknown embedding backend"}
        )
    active_store = _active_store()
    try:
        records, has_more = await active_store._run_file_io(
            partial(
                active_store.index_rebuild_page,
                owner=owner,
                cutoff=cutoff,
                after=after,
                limit=request.limit,
                job_id=request.job_id,
                crawl_id=request.crawl_id,
            )
        )
    except CrawlNotFoundError as exc:
        raise HTTPException(404, detail="Crawl not found") from exc
    except IndexRebuildError as exc:
        raise HTTPException(
            exc.status_code, detail={"code": exc.code, "message": exc.message}
        ) from exc
    if request.job_id is not None and not records and request.cursor is None:
        raise HTTPException(
            404, detail={"code": "capture_not_found", "message": "Capture not found"}
        )

    result = EmbeddingRebuildResponse(model=model)
    for record in records:
        item = EmbeddingRebuildItem(job_id=record.id, url=record.url, model=model, status="failed")
        try:
            source = await active_store._run_file_io(
                partial(
                    read_rebuild_source,
                    active_store,
                    job_id=record.id,
                    owner=owner,
                    crawl_id=request.crawl_id,
                )
            )
            item.markdown_sha256 = source.markdown_sha256
        except IndexRebuildError as exc:
            item.error_code, item.error = exc.code, exc.message
            result.items.append(item)
            continue
        try:
            if source.sections:
                _dim, vectors, space = await _embed_texts(
                    model, [spec["text"] for spec in source.sections]
                )
                sections = await active_store._run_file_io(
                    partial(
                        build_rebuild_embeddings,
                        source,
                        model=model,
                        vectors=vectors,
                        embedding_space=space,
                    )
                )
            else:
                sections = []
        except Exception:
            item.error_code = "embedding_failed"
            item.error = "Embedding generation failed; the previous index was preserved"
            result.items.append(item)
            continue
        try:
            replaced = await active_store._run_file_io(
                partial(
                    active_store.replace_rebuilt_embeddings,
                    job_id=record.id,
                    owner=owner,
                    markdown_sha256=source.markdown_sha256,
                    sections=sections,
                    model=model,
                    crawl_id=request.crawl_id,
                )
            )
        except IndexRebuildError as exc:
            item.error_code, item.error = exc.code, exc.message
        except Exception:
            item.error_code = "persistence_failed"
            item.error = "Index publication failed; retry this capture"
        else:
            item.status, item.stored, item.replaced = "rebuilt", len(sections), replaced
        result.items.append(item)
    if has_more and records:
        last = records[-1]
        result.next_cursor = _encode_rebuild_cursor(continuation, last.started_at, last.id)
    return result


@app.get("/jobs/{job_id}/raw")
async def job_raw_events(job_id: str, min_sequence: int | None = None) -> dict:
    """JSON array of the entire event log (single-shot, vs. the streaming NDJSON at /events)."""
    if min_sequence is not None and min_sequence < -1:
        raise HTTPException(status_code=400, detail="Event cursor must be at least -1")
    try:
        events = await JOB_MANAGER.replay_job_events(job_id, min_sequence=min_sequence)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except EventHistoryGap as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    return {"job_id": job_id, "count": len(events), "events": events}


def _toc_entry(section: dict[str, Any]) -> TocEntry:
    return TocEntry.model_validate({**section, "body_chars": len(section.get("body") or "")})


@app.get("/jobs/{job_id}/headings/{heading:path}", response_model=HeadingBodyResponse)
async def job_heading(
    job_id: str,
    heading: str,
    occurrence: Annotated[int, Query(ge=0)] = 0,
    markdown_sha256: Annotated[str | None, Query(pattern=r"^[a-fA-F0-9]{64}$")] = None,
) -> HeadingBodyResponse:
    """Read one case-insensitive heading match, its own body and links, and descendant headings.

    If no heading has exactly this text, a number in front of it may be missing.
    """
    try:
        structured = await _async_get_structured(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    digest = structured.get("markdown_sha256")
    if markdown_sha256 is not None and markdown_sha256.lower() != digest:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "stale_capture",
                "message": "Captured Markdown changed. Read the new revision first.",
            },
        )
    sections = structured.get("sections", []) or []
    target = heading.casefold()
    matches = [i for i, s in enumerate(sections) if s["heading"].casefold() == target] or [
        i for i, s in enumerate(sections) if heading_matches(s["heading"], heading)
    ]
    if occurrence >= len(matches):
        raise HTTPException(
            status_code=404, detail=f"Heading {heading!r} occurrence {occurrence} not found"
        )
    match_idx = matches[occurrence]
    matched = sections[match_idx]
    # "Results" can be both "3 Results" and "5 Results", each the first of its own text.
    entry = _toc_entry(matched).model_copy(update={"occurrence": occurrence})
    subsections: list[TocEntry] = []
    for s in sections[match_idx + 1 :]:
        if s["level"] <= entry.level:
            break
        subsections.append(_toc_entry(s))
    return HeadingBodyResponse(
        **entry.model_dump(),
        job_id=job_id,
        url=structured.get("url", ""),
        markdown_sha256=digest,
        match_count=len(matches),
        body=matched.get("body") or "",
        subsections=subsections,
        outbound_links=matched.get("outbound_links") or [],
    )


@app.get("/jobs/{job_id}/follow", response_model=FollowResponse)
async def job_follow(
    job_id: str,
    anchor: Annotated[str, Query(min_length=1, max_length=8192)],
    markdown_sha256: Annotated[str | None, Query(pattern=r"^[a-fA-F0-9]{64}$")] = None,
) -> FollowResponse:
    """Resolve a fragment in article links without navigating or executing forms."""
    from urllib.parse import unquote, urlsplit

    from app.citations import inline_markdown_links

    fragment = unquote(anchor.removeprefix("#"))
    if not fragment:
        raise HTTPException(status_code=422, detail="Expected a non-empty link fragment")
    active_store = _active_store()
    try:
        md = (await _async_read_markdown(active_store, job_id)) or ""
    except KeyError as exc:
        if await _async_get_snapshot(job_id) is None:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        md = ""
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Captured Markdown is not available") from exc

    def resolve() -> FollowResponse:
        digest = hashlib.sha256(md.encode("utf-8")).hexdigest()
        if markdown_sha256 is not None and markdown_sha256.lower() != digest:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "stale_capture",
                    "message": "Captured Markdown changed. Read the new revision first.",
                },
            )
        result = FollowResponse(job_id=job_id, anchor=anchor, markdown_sha256=digest)
        seen: set[str] = set()
        for link in inline_markdown_links(md):
            if link.href in seen or "#" not in link.href:
                continue
            try:
                parts = urlsplit(link.href)
            except ValueError:
                continue
            if parts.scheme not in {"", "http", "https"} or parts.username is not None:
                continue
            target = unquote(parts.fragment)
            if not target.startswith(fragment):
                continue
            seen.add(link.href)
            if target == fragment and result.resolved_href is None:
                result.resolved_href, result.resolved_text = link.href, link.label
            else:
                result.candidates.append(link.href)
        return result

    return await asyncio.to_thread(resolve)


@app.get("/jobs/{job_id}/export.md", response_model=ExportMdResponse)
async def job_export_md(
    job_id: str,
    max_chars: int | None = None,
    strip_provenance: bool = True,
) -> ExportMdResponse:
    """Single-shot JSON export of the (optionally cleaned) Markdown.

    Stream-chunked variant lives at GET /jobs/{id}/export.md.stream (future work).
    """
    active_store = _active_store()
    try:
        md = (await _async_read_markdown(active_store, job_id)) or ""
    except Exception:
        md = ""
    if not md:
        raise HTTPException(status_code=404, detail="Markdown not available")
    if strip_provenance:
        md = await asyncio.to_thread(strip_markdown_comments, md)
    truncated = False
    if max_chars is not None and len(md) > max_chars:
        md = md[:max_chars]
        truncated = True
    return ExportMdResponse(
        job_id=job_id,
        char_count=len(md),
        truncated=truncated,
        markdown=md,
    )


@app.post("/jobs/{job_id}/queries", response_model=BatchQueryResponse)
async def batch_queries(job_id: str, request: BatchQueryRequest) -> BatchQueryResponse:
    """Answer multiple queries in one HTTP call.

    Each query in ``request.queries`` is one of:
    ``sections``, ``links``, ``headings``, ``summary``, ``toc``.
    """
    qset = {q.lower() for q in request.queries}

    def query(source: PublishedArticleSource) -> BatchQueryResponse:
        results: dict[str, Any] = {}
        sections: list[dict[str, Any]] = []
        if qset & {"sections", "headings", "toc", "summary"}:
            evidence = _source_evidence(source.markdown, known_sources=source.known_sources)
            sections = _parse_markdown_sections(source.markdown, source_evidence=evidence)
        if qset & {"sections", "headings", "toc"}:
            entries = [_toc_entry(section).model_dump() for section in sections]
            results["markdown_sha256"] = source.markdown_sha256
            if qset & {"sections", "headings"}:
                results["sections"] = entries
            if "toc" in qset:
                anchors = _normalize_links_anchors(source.links)
                outbound = sorted({str(a.get("href")) for a in anchors if a.get("href")})
                results["toc"] = {
                    "sections": entries,
                    "markdown_sha256": source.markdown_sha256,
                    "outbound_links": outbound[:200],
                    "total_outbound_links": len(outbound),
                }
        if "links" in qset:
            links = _normalize_links_anchors(source.links)
            results["links"] = [
                {"href": a.get("href"), "text": a.get("text"), "source": a.get("source")}
                for a in links[:200]
            ]
            results["total_links"] = len(links)
        if "summary" in qset:
            results["summary"] = {
                "headings": [section["heading"] for section in sections if section.get("heading")],
                **_summarize_article_source(source, sentences=5).model_dump(mode="json"),
            }
        return BatchQueryResponse(job_id=job_id, results=results)

    return await _article_extraction_input(job_id, query)


@app.get("/metrics/cache", response_model=CacheMetricsResponse)
async def metrics_cache() -> CacheMetricsResponse:
    """Report cache hit rate, entry count, TTL config.

    Best-effort: if the store doesn't expose a cache, returns the report
    with ``enabled=False`` and zeroes.
    """
    entries = 0
    hits = 0
    misses = 0
    enabled = False
    ttl: int | None = None
    active_store = _active_store()
    try:
        if hasattr(active_store, "acache_stats"):
            stats = await active_store.acache_stats()
            entries = int(stats.get("entries", 0))
            hits = int(stats.get("hits", 0))
            misses = int(stats.get("misses", 0))
            enabled = bool(stats.get("enabled", True))
            ttl = stats.get("ttl_seconds")
        elif hasattr(active_store, "cache_stats"):
            stats = await asyncio.to_thread(active_store.cache_stats)
            entries = int(stats.get("entries", 0))
            hits = int(stats.get("hits", 0))
            misses = int(stats.get("misses", 0))
            enabled = bool(stats.get("enabled", True))
            ttl = stats.get("ttl_seconds")
    except Exception:
        pass
    total = hits + misses
    hit_rate = (hits / total) if total else 0.0
    return CacheMetricsResponse(
        cache_name="capture",
        entries=entries,
        hit_rate=hit_rate,
        hits=hits,
        misses=misses,
        ttl_seconds=ttl,
        enabled=enabled,
    )


@app.get("/metrics/queue", response_model=QueueMetricsResponse)
async def metrics_queue() -> QueueMetricsResponse:
    """Per-state queue depth + watchdog uptime + last run timestamp."""
    from datetime import datetime, timezone

    by_state: dict = {}
    in_flight = 0
    try:
        for job_id, task in (JOB_MANAGER._tasks or {}).items():
            if task and not task.done():
                in_flight += 1
                snap = await _async_get_snapshot(job_id) or {}
                state = str(snap.get("state", "UNKNOWN"))
                by_state[state] = by_state.get(state, 0) + 1
    except Exception:
        pass
    watchdog_running = bool(
        JOB_MANAGER._watchdog_task is not None and not JOB_MANAGER._watchdog_task.done()
    )
    # Approximate watchdog uptime via the task's start time
    uptime: float | None = None
    try:
        if JOB_MANAGER._watchdog_task is not None:
            uptime = (datetime.now(timezone.utc) - JOB_MANAGER._started_at).total_seconds()
    except Exception:
        pass
    last_run = None
    try:
        rows, _ = await _async_list_jobs(limit=1)
        if rows:
            last_run = str(rows[0].get("created_at"))
    except Exception:
        pass
    total = 0
    try:
        _, total = await _async_list_jobs(limit=100_000)
    except Exception:
        pass
    return QueueMetricsResponse(
        by_state=by_state,
        watchdog_running=watchdog_running,
        watchdog_uptime_seconds=uptime,
        last_run_at=last_run,
        in_flight=in_flight,
        total_completed=total,
    )


@app.post("/admin/cache/invalidate")
async def admin_cache_invalidate(
    request: Request,
    url: str | None = None,
    cache_key: str | None = None,
) -> dict:
    """Drop a specific URL or cache_key from the capture cache (vs. clear-all).

    Body: ``{"url": "https://example.com"}`` (or use the ``url`` query param).
    """
    from datetime import datetime, timezone

    target = (url or cache_key or "").strip()
    if not target:
        try:
            body = await request.json()
            if isinstance(body, Mapping):
                target = str(body.get("url") or body.get("cache_key") or "").strip()
        except Exception:
            target = ""
    if not target:
        raise HTTPException(status_code=400, detail="url is required")
    removed_count = 0
    active_store = _active_store()
    try:
        if hasattr(active_store, "ainvalidate_cache_key"):
            res = await active_store.ainvalidate_cache_key(target)
            removed_count = int(res) if isinstance(res, int) else (1 if res else 0)
        elif hasattr(active_store, "invalidate_cache_key"):
            res = await asyncio.to_thread(active_store.invalidate_cache_key, target)
            removed_count = int(res) if isinstance(res, int) else (1 if res else 0)
    except Exception:
        pass
    return {
        "url": target,
        "removed": removed_count > 0,
        "invalidated_entries": removed_count,
        "invalidated_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/jobs/{job_id}/sections", response_model=JobSectionsResponse)
async def job_sections(job_id: str) -> JobSectionsResponse:
    """Flat list of sections for fast TOC + jump-to-anchor navigation.

    Cheaper than /jobs/{id}/toc because it doesn't include outbound links.
    Agents can pair this with /jobs/{id}/links/{query} to drill down.
    """
    structured: dict[str, Any]
    try:
        structured = await _async_get_structured(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except Exception:
        structured = {"sections": [], "url": ""}
    sections = structured.get("sections", []) or []
    return JobSectionsResponse(
        job_id=job_id,
        url=structured.get("url", ""),
        markdown_sha256=structured.get("markdown_sha256"),
        sections=[_toc_entry(s) for s in sections],
        total_chars=sum(len(s.get("body") or "") for s in sections),
    )


@app.get("/jobs/{job_id}/extract", response_model=ExtractResponse)
async def job_extract(
    job_id: str,
    table_preview_rows: Annotated[int | None, Query(ge=0, le=200)] = None,
) -> ExtractResponse:
    """Extract links, tables, code and literal numeric or date spans from one capture."""

    def extract(source: PublishedArticleSource) -> ExtractResponse:
        anchors = [a for a in _normalize_links_anchors(source.links) if a.get("href")]
        links = [
            ExtractedLink(
                href=a["href"],
                text=a.get("text"),
                title=a.get("title"),
                source=a.get("source"),
            )
            for a in anchors[:200]
        ]
        result = extract_markdown(
            source.markdown,
            job_id=job_id,
            url=source.url,
            links=links,
            table_preview_rows=table_preview_rows,
            known_sources=source.known_sources,
        )
        result.total_links = len(anchors)
        return result

    return await _article_extraction_input(job_id, extract)


@app.get("/jobs/{job_id}/tables/{table_index}", response_model=TablePage)
async def job_table_page(
    job_id: str,
    table_index: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=200),
    markdown_sha256: str | None = Query(None, pattern=r"^[a-fA-F0-9]{64}$"),
) -> TablePage:
    """Return headers and a page of source-bound cells from a zero-based table index."""
    if table_index < 0:
        raise HTTPException(status_code=422, detail="Table index must be nonnegative")

    def extract(source: PublishedArticleSource) -> TablePage:
        return extract_table_page(
            source.markdown,
            job_id=job_id,
            url=source.url,
            table_index=table_index,
            offset=offset,
            limit=limit,
            markdown_sha256=markdown_sha256,
            known_sources=source.known_sources,
        )

    return await _article_extraction_input(job_id, extract)


@app.get("/jobs/{job_id}/code", response_model=CodePage)
async def job_code_page(
    job_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=200),
    markdown_sha256: str | None = Query(None, pattern=r"^[a-fA-F0-9]{64}$"),
) -> CodePage:
    """Return whole code blocks from a zero-based block on, with an optional revision pin."""

    def extract(source: PublishedArticleSource) -> CodePage:
        return extract_code_page(
            source.markdown,
            job_id=job_id,
            url=source.url,
            offset=offset,
            limit=limit,
            markdown_sha256=markdown_sha256,
            known_sources=source.known_sources,
        )

    return await _article_extraction_input(job_id, extract)


@app.get("/jobs/{job_id}/values", response_model=ValuePage)
async def job_value_page(
    job_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=200),
    kind: Literal["number", "date"] | None = Query(None),
    markdown_sha256: str | None = Query(None, pattern=r"^[a-fA-F0-9]{64}$"),
) -> ValuePage:
    """Page through visible values with exact offsets and an optional revision pin."""

    def extract(source: PublishedArticleSource) -> ValuePage:
        page = extract_value_page(
            source.markdown,
            job_id=job_id,
            url=source.url,
            offset=offset,
            limit=limit,
            kind=kind,
            markdown_sha256=markdown_sha256,
            known_sources=source.known_sources,
        )
        _article_capture_warnings(page, source.manifest)
        return page

    return await _article_extraction_input(job_id, extract)


def _link_source(raw: object) -> LinkSource:
    value = str(raw or "").strip().lower()
    if value == "dom":
        return "dom"
    if value == "ocr":
        return "ocr"
    if value in {"pdf", "pdf+ocr"}:
        return "pdf"
    if value in {"both", "dom+ocr", "hybrid"}:
        return "both"
    return "other"


def _navigation_target(href: str, base: str) -> str | None:
    """Resolve recorded HTTP links without DNS, network access or capture admission."""
    raw = href.strip()
    if raw.startswith("///") or (raw.startswith("#") and not is_hash_route(raw)):
        return None
    target = _http_source_url(raw, base)
    if not target:
        return None
    # A section of this same document is already in the captured article.
    if (
        "#" in target
        and not is_hash_route(target)
        and target.partition("#")[0] == base.partition("#")[0]
    ):
        return None
    try:
        validate_network_url(target)
    except ValueError:
        return None
    return target


def _link_page(
    job_id: str,
    url: str,
    manifest: dict[str, Any],
    payload: Any,
    *,
    offset: int,
    limit: int,
    q: str | None,
    source: LinkSource | None,
    links_sha256: str | None,
) -> LinkPage:
    recorded = source_identity(url, manifest).get("document_url")
    base = _http_source_url(recorded) or url
    # Include the complete, unfiltered stored payload. A change to a hidden
    # row, a capture alias or the redirect base must invalidate every selection.
    canonical = json.dumps(
        [job_id, url, base, payload],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    if links_sha256 is not None and links_sha256.lower() != digest:
        raise HTTPException(
            409,
            detail={
                "code": "stale_links",
                "message": "Captured links changed. List them again before following.",
            },
        )
    rows = payload
    if isinstance(payload, dict):
        rows = payload.get("anchors") or payload.get("links") or []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid captured links")
    selected: list[NavigationLink] = []
    total = 0
    needle = q.strip().casefold() if q is not None else None
    for index, entry in enumerate(_normalize_links_anchors(payload)):
        origin = _link_source(entry.get("source"))
        if source is not None and origin != source:
            continue
        href = entry.get("href")
        text = entry.get("text")
        if not isinstance(href, str):
            href = ""
        if not isinstance(text, str):
            text = None
        # Links and their labels can contain the same credential-bearing URL.
        # Withhold both before matching to avoid exposing credentials via q.
        if re.search(r"//[^/?#]*@", href):
            href, text = "", None
        elif text and re.search(r"//[^/?#]*@", text):
            text = None
        if needle and needle not in href.casefold() and needle not in (text or "").casefold():
            continue
        if offset <= total < offset + limit:
            is_form = str(entry.get("kind") or "").strip().casefold() == "form"
            selected.append(
                NavigationLink(
                    index=index,
                    href=href,
                    text=text,
                    source=origin,
                    pdf_pages=entry.get("pdf_pages", []) if origin == "pdf" else [],
                    target_url=None if is_form else _navigation_target(href, base),
                )
            )
        total += 1
    after = offset + len(selected)
    page = LinkPage(
        job_id=job_id,
        url=url,
        links_sha256=digest,
        offset=offset,
        limit=limit,
        total=total,
        next_offset=after if after < total else None,
        links=selected,
    )
    _article_capture_warnings(page, manifest)
    return page


@app.get("/jobs/{job_id}/navigation", response_model=LinkPage)
async def job_links_page(
    job_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    q: str | None = Query(None, min_length=1, max_length=512, pattern=r"\S"),
    source: LinkSource | None = Query(None),
    links_sha256: str | None = Query(None, pattern=r"^[a-fA-F0-9]{64}$"),
) -> LinkPage:
    """List stored links in capture order without accessing any destination."""
    if offset and links_sha256 is None:
        raise HTTPException(
            422,
            detail={
                "code": "missing_links_sha256",
                "message": "Supply links_sha256 to resume a link list.",
            },
        )
    active_store = _active_store()
    record = await _async_fetch_run(active_store, job_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if record.status != "DONE":
        raise HTTPException(
            409,
            detail={
                "code": "capture_incomplete",
                "message": "Links require a completed capture.",
            },
        )
    try:
        payload = await _async_read_links(active_store, job_id)
        try:
            manifest = await _async_read_manifest(active_store, job_id)
        except FileNotFoundError:
            manifest = {}
        if not isinstance(manifest, dict):
            raise ValueError("Invalid capture manifest")
        return await asyncio.to_thread(
            _link_page,
            job_id,
            record.url,
            manifest,
            payload,
            offset=offset,
            limit=limit,
            q=q,
            source=source,
            links_sha256=links_sha256,
        )
    except (KeyError, FileNotFoundError) as exc:
        raise HTTPException(404, detail="Capture links not found") from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(
            422,
            detail={
                "code": "invalid_links",
                "message": "Stored links or capture metadata are invalid.",
            },
        ) from exc


@app.get("/jobs/{job_id}/links/{query:path}", response_model=LinkLookupResponse)
async def job_links_lookup(job_id: str, query: str) -> LinkLookupResponse:
    """Fuzzy link lookup by text or anchor substring.

    Useful for agents that need to resolve "what URL is behind this heading?"
    without re-parsing the full links.json.
    """
    active_store = _active_store()
    try:
        payload = await _async_read_links(active_store, job_id)
    except KeyError as exc:
        if await _async_get_snapshot(job_id) is None:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        payload = None
    except Exception:
        payload = None
    anchors = _normalize_links_anchors(payload)
    q = query.lower()
    matches: list = []
    for a in anchors:
        text = (a.get("text") or "").lower()
        href = a.get("href") or ""
        if q in text or q in href.lower():
            matches.append(
                ExtractedLink(
                    href=href,
                    text=a.get("text"),
                    title=a.get("title"),
                    source=a.get("source"),
                )
            )
        if len(matches) >= 50:
            break
    return LinkLookupResponse(job_id=job_id, query=query, matches=matches)


@app.get("/admin/stats", response_model=AdminStatsResponse)
async def admin_stats() -> AdminStatsResponse:
    """Per-day counts (last 90 days) + per-state + per-embedder.

    Walks up to 50k jobs in memory. Intended for ops dashboards.
    """
    from datetime import datetime, timedelta, timezone

    rows, _ = await _async_list_jobs(limit=50_000)
    by_state: dict = {}
    by_day: dict = {}
    today = datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=90)
    cache_hits = 0
    embedder_counts: dict = {}
    for r in rows:
        st = r.get("state") or "UNKNOWN"
        by_state[st] = by_state.get(st, 0) + 1
        if r.get("cache_hit"):
            cache_hits += 1
        em = r.get("embedding_model")
        if em:
            embedder_counts[em] = embedder_counts.get(em, 0) + 1
        ts = r.get("created_at")
        if not ts:
            continue
        try:
            d = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
        except Exception:
            continue
        if d < cutoff:
            continue
        by_day[d.isoformat()] = by_day.get(d.isoformat(), 0) + 1
    return AdminStatsResponse(
        total=len(rows),
        by_state=by_state,
        by_day=by_day,
        embedder_default=settings.embedders.default_model,
        embedder_counts=embedder_counts,
        cache_hits=cache_hits,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


@app.post("/admin/jobs/prune", response_model=AdminPruneResponse)
async def admin_jobs_prune(request: AdminPruneRequest) -> AdminPruneResponse:
    """Bulk-delete jobs older than N days (DONE/FAILED states only)."""
    from datetime import datetime, timedelta, timezone

    cutoff_ts = datetime.now(timezone.utc) - timedelta(days=request.older_than_days)
    cutoff_iso = cutoff_ts.isoformat()

    rows, _ = await _async_list_jobs(limit=50_000, state=request.state)
    candidates: list[str] = []
    for r in rows:
        if r.get("state") not in ("DONE", "FAILED", "CANCELLED"):
            continue
        ts = r.get("finished_at") or r.get("created_at")
        if not ts:
            continue
        try:
            d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if d >= cutoff_ts:
            continue
        candidates.append(str(r["id"]))

    active_store = _active_store()
    candidate_set = set(candidates)
    shared_protected: list[str] = []
    if hasattr(active_store, "acache_path_references"):
        for jid in candidates:
            try:
                refs = await active_store.acache_path_references(jid)
                if any(ref not in candidate_set for ref in refs):
                    shared_protected.append(jid)
            except Exception:
                pass
    elif hasattr(active_store, "cache_path_references"):
        for jid in candidates:
            try:
                refs = await asyncio.to_thread(active_store.cache_path_references, jid)
                if any(ref not in candidate_set for ref in refs):
                    shared_protected.append(jid)
            except Exception:
                pass

    deleted = 0
    if not request.dry_run:
        for jid in candidates:
            try:
                resp = await job_delete(jid)
                if resp.deleted:
                    deleted += 1
            except Exception:
                pass

    return AdminPruneResponse(
        candidates=len(candidates),
        deleted=deleted,
        dry_run=request.dry_run,
        cutoff=cutoff_iso,
        candidate_job_ids=candidates,
        shared_protected_job_ids=shared_protected,
    )


@app.post("/admin/cache/clear", response_model=AdminCacheClearResponse)
async def admin_cache_clear() -> AdminCacheClearResponse:
    """Clear the capture cache metadata (non-destructive)."""
    from datetime import datetime, timezone

    cleared = 0
    active_store = _active_store()
    try:
        if hasattr(active_store, "aclear_cache"):
            res = await active_store.aclear_cache()
            cleared = int(res) if isinstance(res, int) else (1 if res else 0)
        elif hasattr(active_store, "clear_cache"):
            res = await asyncio.to_thread(active_store.clear_cache)
            cleared = int(res) if isinstance(res, int) else (1 if res else 0)
    except Exception:
        pass
    return AdminCacheClearResponse(
        cache_name="capture",
        cleared_entries=cleared,
        cleared_at=datetime.now(timezone.utc).isoformat(),
    )


@app.get("/jobs/{job_id}/toc", response_model=JobTocResponse)
async def job_toc(
    job_id: str,
    max_links: Annotated[int, Query(ge=0, le=200)] = 50,
) -> JobTocResponse:
    """Text-only table of contents: headings + a bounded outbound link list.

    Designed for agents that want a quick overview of a captured page without
    fetching the full Markdown. Sections are derived from ``/jobs/{id}/result.json``;
    outbound links from ``/jobs/{id}/links.json``.
    """
    structured: dict[str, Any]
    try:
        structured = await _async_get_structured(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except Exception:
        structured = {"sections": [], "url": ""}
    active_store = _active_store()
    try:
        links_payload = await _async_read_links(active_store, job_id)
    except Exception:
        links_payload = None
    anchors = _normalize_links_anchors(links_payload)
    outbound = sorted(
        {
            str(a.get("href"))
            for a in anchors
            if str(a.get("href") or "").startswith(("http://", "https://"))
        }
    )
    return JobTocResponse(
        job_id=job_id,
        url=structured.get("url", ""),
        markdown_sha256=structured.get("markdown_sha256"),
        sections=[_toc_entry(s) for s in structured.get("sections", [])],
        outbound_links=outbound[:max_links],
        total_outbound_links=len(outbound),
    )


async def _article_extraction_input[T](
    job_id: str,
    consume: Callable[[PublishedArticleSource], T],
) -> T:
    """Process one bounded publication and recheck it before exposing its facts."""
    try:
        return await consume_published_article(_active_store(), job_id, consume)
    except CitationError as exc:
        raise HTTPException(
            exc.status,
            detail={"code": exc.code, "message": str(exc)},
            headers={"Retry-After": "1"} if exc.status == 429 else None,
        ) from exc


def _article_capture_warnings(
    result: TextExtraction
    | FindResponse
    | ArticleReadPage
    | ValuePage
    | LinkPage
    | JobDiffResponse,
    manifest: dict[str, Any],
) -> None:
    sweeps = manifest.get("sweep_stats")
    if isinstance(sweeps, dict) and sweeps.get("truncated_by_max_steps"):
        result.partial = True
        result.warnings.append(
            "Capture reached its viewport-sweep limit; the document may be incomplete."
        )
    if failures := manifest.get("validation_failures"):
        result.partial = True
        result.warnings.append(describe_failures(failures))


@app.post("/jobs/{job_id}/read", response_model=ArticleReadPage)
async def read_in_capture(job_id: str, request: ArticleReadRequest) -> ArticleReadPage:
    """Read one bounded page of visible article text with exact source offsets."""

    def read(source: PublishedArticleSource) -> ArticleReadPage:
        page = read_article_page(
            source.markdown,
            job_id=job_id,
            url=source.url,
            request=request,
            known_sources=source.known_sources,
        )
        _article_capture_warnings(page, source.manifest)
        return page

    return await _article_extraction_input(job_id, read)


@app.post("/jobs/{job_id}/find", response_model=FindResponse)
async def find_in_capture(job_id: str, request: FindRequest) -> FindResponse:
    """Find each visible occurrence in capture order and return its exact source offsets."""

    def find(source: PublishedArticleSource) -> FindResponse:
        result = find_occurrences(
            source.markdown,
            job_id=job_id,
            url=source.url,
            request=request,
            known_sources=source.known_sources,
        )
        _article_capture_warnings(result, source.manifest)
        return result

    return await _article_extraction_input(job_id, find)


def _summarize_article_source(
    source: PublishedArticleSource,
    *,
    sentences: int,
) -> JobSummaryResponse:
    result = summarize_source(
        source.markdown, sentences=sentences, known_sources=source.known_sources
    )
    _article_capture_warnings(result, source.manifest)
    return JobSummaryResponse(
        job_id=source.job_id,
        url=source.url,
        summary=" ".join(result.texts),
        section_count=result.section_count,
        char_count=result.char_count,
        outbound_link_count=len(_normalize_links_anchors(source.links)),
        embedding_model=source.manifest.get("embedding_model"),
        markdown_sha256=result.markdown_sha256,
        sources=result.sources,
        partial=result.partial,
        warnings=result.warnings,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


@app.get("/jobs/{job_id}/summary", response_model=JobSummaryResponse)
async def job_summary(
    job_id: str,
    sentences: int = Query(default=5, ge=1, le=12),
) -> JobSummaryResponse:
    """Return first article sentences with exact revision-bound source quotations."""
    return await _article_extraction_input(
        job_id,
        lambda source: _summarize_article_source(source, sentences=sentences),
    )


@app.get("/jobs/{job_id}/todos", response_model=JobTodosResponse)
async def job_todos(
    job_id: str,
    limit: int = Query(default=8, ge=1, le=200),
) -> JobTodosResponse:
    """Extract unfinished tasks already present in the captured source."""

    def extract(source: PublishedArticleSource) -> JobTodosResponse:
        result = extract_source_todos(
            source.markdown, max_tasks=limit, known_sources=source.known_sources
        )
        _article_capture_warnings(result, source.manifest)
        return JobTodosResponse(
            job_id=job_id,
            url=source.url,
            todos=result.texts,
            markdown_sha256=result.markdown_sha256,
            sources=result.sources,
            partial=result.partial,
            warnings=result.warnings,
            generated_at=datetime.now(timezone.utc).isoformat(),
        )

    return await _article_extraction_input(job_id, extract)


@app.post("/jobs/search/text", response_model=JobSearchResponse)
async def search_jobs_text(
    request: JobSearchTextRequest,
    http_request: Request,
) -> JobSearchResponse:
    """Alias of POST /jobs/search kept for text-search UX clarity."""
    from app.schemas import JobSearchRequest

    inner = JobSearchRequest(**request.model_dump())
    return cast(JobSearchResponse, await search_jobs(inner, http_request=http_request))


@app.post("/embeddings/text/batch", response_model=EmbeddingBatchResponse)
async def embed_text_batch(request: EmbeddingBatchRequest) -> EmbeddingBatchResponse:
    """Compute embeddings for N texts in one call."""
    from app.embedders import list_embedders

    if request.model not in list_embedders():
        raise HTTPException(
            status_code=400,
            detail=f"Unknown embedder {request.model!r}; known: {list_embedders()}",
        )
    try:
        dim, raw_vectors, _ = await _embed_texts(request.model, request.texts)
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail=f"embedder {request.model} failed: {exc}"
        ) from exc
    vectors = [
        EmbeddingBatchItem(text=text, dim=len(vector), vector=vector)
        for text, vector in zip(request.texts, raw_vectors, strict=True)
    ]
    return EmbeddingBatchResponse(
        model=request.model,
        dim=dim,
        count=len(vectors),
        vectors=vectors,
    )


@app.get("/metrics/job-counts", response_model=JobCountsResponse)
async def metrics_job_counts() -> JobCountsResponse:
    """Per-state + per-day counts for dashboards / alerts."""
    from datetime import datetime, timedelta, timezone

    rows, total = await _async_list_jobs(limit=10_000)
    by_state: dict = {}
    for r in rows:
        st = r.get("state") or "UNKNOWN"
        by_state[st] = by_state.get(st, 0) + 1

    by_day: dict = {}
    today = datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=30)
    for r in rows:
        ts = r.get("created_at")
        if not ts:
            continue
        try:
            d = datetime.fromisoformat(ts.replace("Z", "+00:00")).date()
        except Exception:
            continue
        if d < cutoff:
            continue
        by_day[d.isoformat()] = by_day.get(d.isoformat(), 0) + 1

    return JobCountsResponse(
        total=total,
        by_state=by_state,
        by_issue={},
        by_day=by_day,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


@app.get("/metrics/embedders", response_model=EmbedderStatsResponse)
async def metrics_embedders() -> EmbedderStatsResponse:
    """Counts per embedder based on what captures have persisted."""
    from app.embedders import list_embedders

    rows, _ = await _async_list_jobs(limit=10_000)
    counts: dict = {}
    for r in rows:
        m = r.get("embedding_model")
        if m:
            counts[m] = counts.get(m, 0) + 1
    return EmbedderStatsResponse(
        available=list_embedders(),
        default=settings.embedders.default_model,
        counts=counts,
    )


@app.post(
    "/jobs/{job_id}/reprocess",
    response_model=JobReprocessResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def job_reprocess(
    job_id: str,
    request: JobReprocessRequest,
    http_request: Request,
) -> JobReprocessResponse:
    """Create a new OCR job from this owner's verified, completed browser capture."""
    key = _request_idempotency_key(http_request)
    try:
        receipt = await JOB_MANAGER.reprocess_job(
            job_id,
            request,
            owner=get_request_owner(http_request),
            **({"idempotency_key": key} if key is not None else {}),
        )
    except CaptureAdmissionConflict:
        raise
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JobReprocessResponse.model_validate(receipt)


@app.post(
    "/jobs/{job_id}/replay", response_model=JobReplayResponse, status_code=status.HTTP_202_ACCEPTED
)
async def job_replay(
    job_id: str,
    request: JobReplayRequest,
    http_request: Request,
) -> JobReplayResponse:
    """Re-emit the same job as a fresh run with the same URL + profile + tags."""
    owner = get_request_owner(http_request)
    snap = await _async_get_snapshot(job_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Job not found")
    try:
        new_request = await _request_for_recapture(
            job_id,
            snap,
            owner=owner,
            reuse_cache=request.reuse_cache,
        )
        if request.profile_id is not None:
            new_request.profile_id = request.profile_id
        if request.ocr_policy is not None:
            new_request.ocr_policy = request.ocr_policy
        if request.priority is not None:
            new_request.priority = request.priority
        new_snapshot = await _call_create_job(new_request, tags=new_request.tags, owner=owner)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JobReplayResponse(
        original_job_id=job_id,
        new_job_id=str(new_snapshot.get("job_id") or new_snapshot.get("id") or ""),
        url=new_request.url,
    )


@app.delete("/jobs/{job_id}", response_model=JobDeleteResponse)
async def job_delete(
    job_id: str, purge_artifacts: bool = False, dry_run: bool = False
) -> JobDeleteResponse:
    """Preview or remove a stopped run; filesystem purging is explicit."""
    import shutil

    task = JOB_MANAGER._tasks.get(job_id)
    if task is not None and not task.done():
        raise HTTPException(status_code=409, detail="Cancel the active job before removing its run")

    active_store = _active_store()

    def inspect_and_delete() -> JobDeleteResponse:
        record = active_store.fetch_run(job_id)
        result = JobDeleteResponse(
            job_id=job_id, deleted=False, dry_run=dry_run, artifacts_removed=0, bytes_freed=0
        )
        if record is None:
            return result
        if record.status not in {"DONE", "FAILED", "CANCELLED"}:
            raise HTTPException(
                status_code=409, detail="Cancel the active job before removing its run"
            )
        result.shared_with_job_ids = active_store.cache_path_references(job_id)
        if purge_artifacts and result.shared_with_job_ids:
            raise HTTPException(status_code=409, detail="Artifacts are shared with another run")
        purge_at = getattr(record, "purge_at", None)
        if isinstance(purge_at, datetime):
            if purge_at.tzinfo is None:
                purge_at = purge_at.replace(tzinfo=timezone.utc)
            result.purge_at = purge_at.isoformat()
        artifact_root = None
        try:
            candidate_root = RunPaths.from_record(record).root.resolve()
            cache_root = active_store.config.cache_root.resolve()
            if not candidate_root.is_relative_to(cache_root) or candidate_root == cache_root:
                if purge_artifacts:
                    raise HTTPException(
                        status_code=409, detail="Artifact root is outside the cache"
                    )
                result.inventory_complete = False
            else:
                artifact_root = candidate_root
                if artifact_root.exists():
                    for path in artifact_root.rglob("*"):
                        # Symlink targets are not part of the capture.
                        if path.is_symlink() or not path.is_file():
                            continue
                        result.candidate_files += 1
                        result.candidate_bytes += path.stat().st_size
        except OSError:
            if purge_artifacts:
                raise
            # Metadata-only cleanup remains available after cache relocation
            # or file loss. An incomplete preview must say it is incomplete.
            result.inventory_complete = False
        if dry_run:
            return result
        try:
            if purge_artifacts and artifact_root is not None and artifact_root.exists():
                shutil.rmtree(artifact_root)
                result.artifacts_removed = 1
                result.bytes_freed = result.candidate_bytes
                result.artifacts_preserved = False
        except OSError as exc:
            raise HTTPException(
                status_code=500, detail="Artifact purge failed; run metadata retained"
            ) from exc
        result.deleted = bool(active_store.delete_run(job_id))
        return result

    try:
        result = await asyncio.to_thread(inspect_and_delete)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Run removal is unavailable") from exc
    if result.deleted:
        if hasattr(JOB_MANAGER, "remove_job_state"):
            try:
                JOB_MANAGER.remove_job_state(job_id)
            except Exception:
                pass
        JOB_MANAGER._snapshots.pop(job_id, None)
        JOB_MANAGER._job_tags.pop(job_id, None)
        JOB_MANAGER._job_owners.pop(job_id, None)
    return result


@app.get("/health/live", tags=["health"])
async def health_live() -> dict:
    """Liveness probe: 200 as long as the process is alive."""
    return {"status": "ok"}


@app.get("/health/ready", tags=["health"])
async def health_ready() -> dict:
    """Readiness probe: 200 only if the JobManager watchdog is running."""
    if JOB_MANAGER._watchdog_task is None or JOB_MANAGER._watchdog_task.done():
        raise HTTPException(status_code=503, detail="watchdog not running")
    return {"status": "ok", "watchdog": "running"}


@app.get("/jobs/{job_id}/slo.json", response_model=Slosummary)
async def job_slo_json(job_id: str) -> Slosummary:
    """Explicit .json alias for /jobs/{id}/slo (identical content)."""
    return await job_slo(job_id)


@app.get("/jobs/{job_id}/events.json", response_model=JobEventsJsonResponse)
async def job_events_json(
    job_id: str, since: str | None = None, after: int | None = None
) -> JobEventsJsonResponse:
    """Single-shot JSON dump of the event log (vs. the streaming NDJSON at /events)."""
    parsed = _parse_since(since)
    if after is not None and after < -1:
        raise HTTPException(status_code=400, detail="Event cursor must be at least -1")
    try:
        events = await JOB_MANAGER.replay_job_events(job_id, since=parsed, min_sequence=after)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except EventHistoryGap as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    return JobEventsJsonResponse(job_id=job_id, count=len(events), events=events)


@app.get("/jobs/{job_id}/links", response_model=JobLinksResponse)
async def job_links_structured(job_id: str) -> JobLinksResponse:
    """Per-source breakdown of links (dom / ocr / both / unknown).

    Agents use this to filter "trusted" links (dom only) vs "all" links.
    """
    active_store = _active_store()
    try:
        payload = await _async_read_links(active_store, job_id)
    except KeyError as exc:
        if await _async_get_snapshot(job_id) is None:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        payload = None
    except Exception:
        payload = None
    anchors = _normalize_links_anchors(payload)
    by_source: dict[str, list] = {"dom": [], "ocr": [], "both": [], "other": []}
    if not anchors:
        return JobLinksResponse(
            job_id=job_id,
            by_source={},
            counts={k: 0 for k in by_source},
            total=0,
            anchors=[],
        )
    for entry in anchors:
        if not isinstance(entry, dict):
            continue
        src = _link_source(entry.get("source"))
        by_source.setdefault(src, []).append(
            {
                "href": entry.get("href") or "",
                "text": entry.get("text"),
                "delta": entry.get("delta"),
                **(
                    {"pdf_pages": entry["pdf_pages"]}
                    if src == "pdf" and entry.get("pdf_pages")
                    else {}
                ),
            }
        )
    return JobLinksResponse(
        job_id=job_id,
        by_source={k: v for k, v in by_source.items() if v},
        counts={k: len(v) for k, v in by_source.items()},
        total=len(anchors),
        anchors=anchors,
    )


@app.get("/jobs/{job_id}/artifacts", response_model=JobArtifactsResponse)
async def job_artifacts(
    job_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> JobArtifactsResponse:
    """Enumerate every artifact file produced for a capture.

    Resolves ``RunPaths`` from ``Store`` as authority, verifies SHA256 digests,
    paginates inventory, and emits relative URLs without leaking host paths.
    """
    active_store = _active_store()
    try:
        if hasattr(active_store, "ainventory_artifacts"):
            inventory = await active_store.ainventory_artifacts(job_id)
        else:
            inventory = await asyncio.to_thread(active_store.inventory_artifacts, job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artifact files are unavailable") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail="Artifact root is outside the cache") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Artifact inventory is unavailable") from exc
    files = inventory["files"]
    return JobArtifactsResponse.model_validate(
        {
            **inventory,
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < len(files),
            "files": files[offset : offset + limit],
            "synthetic": {
                "structured_result": f"/jobs/{job_id}/result.json",
                "per_job_slo": f"/jobs/{job_id}/slo",
                "raw_markdown": f"/jobs/{job_id}/result.md?raw=true",
            },
        }
    )


@app.post("/jobs/batch/status", response_model=BatchStatusResponse)
async def jobs_batch_status(
    request: BatchStatusRequest,
    http_request: Request,
) -> BatchStatusResponse:
    """Return compact status for many jobs in one call.

    Body: ``{"job_ids": ["abc", "def", ...]}``. Useful for dashboards that
    want to refresh N tiles without N HTTP round-trips.
    """
    if not request.job_ids:
        raise HTTPException(status_code=400, detail="job_ids must be a non-empty list")
    job_ids = [str(jid) for jid in request.job_ids]
    for jid in dict.fromkeys(job_ids):
        await asyncio.to_thread(check_job_owner_access, http_request, str(jid))
    # Workers and other API processes publish to the durable journal. A prior
    # batch poll may have cached QUEUED forever unless this route refreshes the
    # same committed state that the single-job endpoint reads.
    for jid in dict.fromkeys(job_ids):
        await JOB_MANAGER.restore_job_history(jid)
    statuses = await asyncio.to_thread(JOB_MANAGER.batch_status, job_ids)
    return BatchStatusResponse(
        count=len(statuses),
        statuses=[BatchStatusItem(**s) for s in statuses],
    )


@app.get("/jobs/{job_id}/result.json", response_model=StructuredResult)
async def job_result_json(job_id: str) -> StructuredResult:
    """Machine-friendly, parsed result for /jobs/{id}.

    Returns the stitched Markdown split into a heading + body hierarchy plus
    the normalized outbound links. Agents can answer "give me the headings"
    or "give me the outbound links" without re-parsing the raw Markdown.
    """
    snapshot = await _async_get_snapshot(job_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Job not found")
    structured = await _async_get_structured(job_id)
    return StructuredResult(**structured)


@app.post("/jobs/{job_id}/cite", response_model=SpanCitation)
async def job_citation(job_id: str, request: CitationRequest) -> SpanCitation:
    """Cite literal evidence, with optional revision and exact occurrence checks."""
    active_store = _active_store()

    def cite(source: PublishedArticleSource) -> SpanCitation:
        return cite_span(
            active_store,
            job_id,
            request.span,
            start_char=request.start_char,
            markdown_sha256=request.markdown_sha256,
            publication=source,
        )

    return await _article_extraction_input(job_id, cite)


@app.get("/jobs/{job_id}/result.md")
async def job_markdown(job_id: str, raw: bool = False) -> PlainTextResponse:
    """Return the stitched Markdown.

    With ``?raw=true`` we strip provenance comments
    (``<!-- source: tile_i, y=..., sha256=..., scale=... -->``) so the agent
    gets a clean input. The default keeps provenance for audit/UI.
    """
    active_store = _active_store()
    try:
        markdown = await _async_read_markdown(active_store, job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Markdown not available yet") from None
    if raw:
        markdown = await asyncio.to_thread(strip_markdown_comments, markdown)
    return PlainTextResponse(markdown, media_type="text/markdown")


@app.get("/jobs/{job_id}/result.md/raw", response_class=PlainTextResponse)
async def job_markdown_raw(job_id: str) -> PlainTextResponse:
    """Convenience alias: GET /jobs/{id}/result.md/raw = result.md?raw=true."""
    return await job_markdown(job_id, raw=True)


@app.get("/jobs/{job_id}/artifact/highlight", response_class=HTMLResponse)
async def job_artifact_highlight(
    job_id: str, tile: str, y0: int = 0, y1: int | None = None
) -> HTMLResponse:
    active_store = _active_store()
    try:
        if hasattr(active_store, "aresolve_artifact"):
            await active_store.aresolve_artifact(job_id, tile)
        else:
            await asyncio.to_thread(active_store.resolve_artifact, job_id, tile)
    except (KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="Artifact not found") from exc
    start = max(0, y0)
    end = max(start + 1, y1 if y1 is not None else start + 1)
    content = _render_highlight_page(job_id=job_id, tile=tile, y0=start, y1=end)
    return HTMLResponse(content)


@app.exception_handler(ExportError)
async def export_failed(request: Request, exc: ExportError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"detail": {"code": exc.code, "message": str(exc)}},
        headers={"Retry-After": "1"} if exc.status == 429 else None,
    )


@app.post("/jobs/{job_id}/exports", response_model=ExportResponse)
async def job_export(job_id: str, request: ExportRequest) -> ExportResponse:
    """Render a completed capture into a verified HTML or PDF artifact."""
    return await export_job(_active_store(), job_id, request, settings.rendering)


class ExportDocumentResponse(StreamingResponse):
    """Hold verified download capacity through success, disconnect and send errors."""

    def __init__(
        self,
        document: ExportDownload | CrawlExportDownload,
        *,
        media_type: str,
        headers: dict[str, str],
    ) -> None:
        self.document = document
        super().__init__(self.chunks(), media_type=media_type, headers=headers)

    async def chunks(self):
        for start in range(0, len(self.document.content), 64 * 1024):
            yield self.document.content[start : start + 64 * 1024]

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.document.release()


@app.get("/jobs/{job_id}/exports/{format}")
async def job_export_document(
    job_id: str,
    format: ExportFormat,
    markdown_sha256: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    download: bool = False,
) -> Response:
    """Read a source-bound export after verifying its stored receipt and digest."""
    document = await download_export(_active_store(), job_id, format, markdown_sha256)
    try:
        receipt = document.receipt
        headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "ETag": f'"{receipt.sha256}"',
            "X-MDWB-Source-SHA256": receipt.source_sha256,
            "Content-Security-Policy": "sandbox; " + HTML_CSP,
            "Content-Disposition": f'{"attachment" if download or format == "pdf" else "inline"}; filename="out.{format}"',
            "Content-Length": str(receipt.size_bytes),
        }
        return ExportDocumentResponse(
            document,
            media_type="text/html" if format == "html" else "application/pdf",
            headers=headers,
        )
    except BaseException:
        document.release()
        raise


@app.get("/jobs/{job_id}/artifact/{artifact_path:path}")
async def job_artifact(job_id: str, artifact_path: str) -> FileResponse:
    active_store = _active_store()
    try:
        if hasattr(active_store, "aresolve_artifact"):
            target = await active_store.aresolve_artifact(job_id, artifact_path)
        else:
            target = await asyncio.to_thread(active_store.resolve_artifact, job_id, artifact_path)
    except BundleNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="Artifact not found") from exc
    return FileResponse(
        target,
        media_type="application/x-ndjson" if target.name == "tiles.manifest.jsonl" else None,
        headers={
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/jobs/{job_id}/embeddings/search", response_model=EmbeddingSearchResponse)
async def embeddings_search(
    job_id: str, payload: EmbeddingSearchRequest
) -> EmbeddingSearchResponse:
    """Search sections, verifying generated queries against the saved index's source and space.

    Callers supplying vectors are responsible for their own embedding-space compatibility.
    """
    from app.embeddings import EmbeddingIndexConflict

    active_store = _active_store()
    query_vector = payload.vector
    target_model = payload.model
    embedding_space: str | None = None
    if query_vector is None:
        if not payload.query or not payload.query.strip():
            raise HTTPException(
                status_code=400,
                detail="Provide either 'vector' or 'query' for embedding search",
            )
        from app.embedders import list_embedders

        if not target_model:
            try:
                rec = await _async_fetch_run(active_store, job_id)
            except Exception as exc:
                raise HTTPException(
                    status_code=503, detail="Capture embedding metadata is unavailable"
                ) from exc
            if rec is None:
                raise HTTPException(status_code=404, detail="Job not found")
            if getattr(rec, "embedding_model", None):
                target_model = str(rec.embedding_model)
        target_model = target_model or "hash-bucket-v1"
        if target_model not in list_embedders():
            raise HTTPException(
                status_code=400,
                detail=f"Unknown embedder {target_model!r}; known: {list_embedders()}",
            )
        try:
            _, vectors, embedding_space = await _embed_texts(target_model, [payload.query])
            query_vector = vectors[0]
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"embedder {target_model!r} failed: {exc}",
            ) from exc

    def _run_search():
        if embedding_space is not None:
            # Never fall back to an unguarded search for a generated vector.
            return active_store.search_section_embeddings(
                job_id=job_id,
                vector=query_vector,
                top_k=payload.top_k,
                model=target_model,
                embedding_space=embedding_space,
            )
        if target_model is not None:
            try:
                return active_store.search_section_embeddings(
                    job_id=job_id,
                    vector=query_vector,
                    top_k=payload.top_k,
                    model=target_model,
                )
            except TypeError:
                pass
        return active_store.search_section_embeddings(
            job_id=job_id,
            vector=query_vector,
            top_k=payload.top_k,
        )

    try:
        source_options = {"embedding_space": embedding_space} if embedding_space is not None else {}
        if (
            hasattr(active_store, "asearch_section_embeddings")
            and "search_section_embeddings" not in active_store.__dict__
        ):
            total, matches = await active_store.asearch_section_embeddings(
                job_id=job_id,
                vector=query_vector,
                top_k=payload.top_k,
                model=target_model,
                **source_options,
            )
        else:
            total, matches = await asyncio.to_thread(_run_search)
    except KeyError as exc:  # pragma: no cover - run not found
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EmbeddingIndexConflict as exc:
        raise HTTPException(
            status_code=409, detail={"code": "embedding-index-conflict", "message": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return EmbeddingSearchResponse(
        total_sections=total,
        matches=[
            SectionEmbeddingMatch(
                section_id=match.section_id,
                tile_start=match.tile_start,
                tile_end=match.tile_end,
                similarity=match.similarity,
                distance=match.distance,
            )
            for match in matches
        ],
    )


@app.post("/jobs/{job_id}/webhooks", status_code=status.HTTP_202_ACCEPTED)
async def register_webhook(job_id: str, payload: WebhookRegistrationRequest) -> dict[str, Any]:
    try:
        await JOB_MANAGER.aregister_webhook(job_id, url=payload.url, events=payload.events)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WebhookRegistrationUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "1"}) from exc
    return {"job_id": job_id, "registered": True}


@app.get("/jobs/{job_id}/webhooks", response_model=list[WebhookSubscription])
async def list_webhooks(job_id: str) -> list[WebhookSubscription]:
    active_store = _active_store()
    try:
        if hasattr(active_store, "alist_webhooks"):
            records = await active_store.alist_webhooks(job_id)
        else:
            records = await asyncio.to_thread(active_store.list_webhooks, job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    return [
        WebhookSubscription(url=record.url, events=record.events, created_at=record.created_at)
        for record in records
    ]


@app.delete("/jobs/{job_id}/webhooks")
async def delete_webhook(job_id: str, payload: WebhookDeleteRequest) -> dict[str, Any]:
    if payload.id is None and not payload.url:
        raise HTTPException(status_code=400, detail="Provide an id or url to delete a webhook")
    try:
        deleted = await asyncio.to_thread(
            JOB_MANAGER.delete_webhook, job_id, webhook_id=payload.id, url=payload.url
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Webhook not found")
    return {"job_id": job_id, "deleted": deleted}


@app.get("/jobs/{job_id}/webhooks/deliveries", response_model=WebhookDeliveryList)
async def webhook_deliveries(
    job_id: str,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> WebhookDeliveryList:
    """Inspect durable callback attempts, retries and permanent refusals."""
    try:
        records, total = await asyncio.to_thread(
            _active_store().list_webhook_deliveries, job_id, limit=limit, offset=offset
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc
    return WebhookDeliveryList(
        job_id=job_id,
        total=total,
        limit=limit,
        offset=offset,
        deliveries=[
            WebhookDeliveryReceipt.model_validate(record, from_attributes=True)
            for record in records
        ],
    )


def _snapshot_events(snapshot: JobSnapshot) -> list[tuple[str, str]]:
    events: list[tuple[str, str]] = []
    state = snapshot.get("state")
    if state:
        state_value = state if isinstance(state, str) else str(state)
        events.append(("state", state_value))
    progress = snapshot.get("progress")
    if isinstance(progress, dict):
        done = progress.get("done", 0)
        total = progress.get("total", 0)
        events.append(("progress", f"{done} / {total} tiles"))
    profile_id = snapshot.get("profile_id")
    if profile_id:
        events.append(("profile", str(profile_id)))
    manifest = snapshot.get("manifest")
    if manifest:
        events.append(("manifest", json.dumps(manifest)))
        if isinstance(manifest, dict):
            warnings = manifest.get("warnings")
            if warnings:
                events.append(("warnings", json.dumps(warnings)))
            blocklist_hits = manifest.get("blocklist_hits")
            if blocklist_hits:
                events.append(("blocklist", json.dumps(blocklist_hits)))
            sweep_stats = manifest.get("sweep_stats")
            overlap_ratio = manifest.get("overlap_match_ratio")
            if sweep_stats or overlap_ratio is not None:
                events.append(
                    (
                        "sweep",
                        json.dumps(
                            {
                                "sweep_stats": sweep_stats,
                                "overlap_match_ratio": overlap_ratio,
                            }
                        ),
                    )
                )
            validation_failures = manifest.get("validation_failures")
            if validation_failures:
                events.append(("validation", json.dumps(validation_failures)))
            dom_summary = None
            dom_assists = manifest.get("dom_assists")
            if isinstance(dom_assists, list) and dom_assists:
                tiles_total = manifest.get("tiles_total")
                tiles_total_int = tiles_total if isinstance(tiles_total, int) else None
                dom_summary = summarize_dom_assists(dom_assists, tiles_total=tiles_total_int) or {
                    "count": len(dom_assists)
                }
            if not dom_summary:
                raw_summary = manifest.get("dom_assist_summary")
                if isinstance(raw_summary, Mapping):
                    dom_summary = dict(raw_summary)
                elif raw_summary:
                    dom_summary = raw_summary
            if dom_summary:
                events.append(("dom_assist", json.dumps(dom_summary)))
            environment = manifest.get("environment")
            if isinstance(environment, dict):
                env_data = cast(dict[str, Any], environment)
                cft_label = str(env_data.get("cft_label") or env_data.get("cft_version") or "CfT")
                playwright_version = str(env_data.get("playwright_version") or "?")
                events.append(("runtime", f"{cft_label} · Playwright {playwright_version}"))
    artifacts = snapshot.get("artifacts")
    if artifacts:
        events.append(("artifacts", json.dumps(artifacts)))
    error = snapshot.get("error")
    if error:
        events.append(("log", f'<li class="text-red-500">{html.escape(str(error))}</li>'))
    return events


def _serialize_log_entry(entry: dict[str, Any]) -> str:
    payload = entry.copy()
    payload.setdefault("event", "snapshot")
    return json.dumps(payload)


def _sse_frame(event: str, payload: str) -> str:
    # Bare lines are SSE protocol fields. Keep provider error text inside data.
    normalized = payload.replace("\r\n", "\n").replace("\r", "\n")
    lines = "\n".join(f"data: {line}" for line in normalized.split("\n"))
    return f"event: {event}\n{lines}\n\n"


def _extract_sequence(entry: Mapping[str, Any]) -> int | None:
    try:
        raw = entry.get("sequence") if isinstance(entry, Mapping) else None
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid since timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed
