"""Depth-1 web crawler for link expansion and site capture."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from dataclasses import asdict, dataclass, field
from contextvars import Context
from datetime import datetime, timezone
from enum import Enum
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import json
from pathlib import Path
import httpcore
import httpx
from pydantic import AnyHttpUrl, ValidationError

from app.auth import current_owner, queued_owner
from app.crawl_store import (
    CrawlCapacityError,
    CrawlStore,
    PersistedCrawl,
    PersistedPage,
    matches_crawl_child,
)
from app.dom_links import is_hash_route, source_identity
from app.egress import (
    EgressDenied,
    NetworkPolicy,
    PinnedNetworkBackend,
    network_policy,
    validate_network_url,
)
from app.settings import get_settings

if TYPE_CHECKING:
    from app.jobs import JobManager
    from app.schemas import CaptureMode, CapturePriority, CrawlRequest, CrawlResumeRequest
    from app.store import CaptureAdmission, RunRecord

LOGGER = logging.getLogger(__name__)
_ROBOTS_TIMEOUT_S = 5.0
_ROBOTS_MAX_REDIRECTS = 5
_ROBOTS_MAX_BYTES = 512 * 1024


class CrawlCleanupError(RuntimeError):
    """Traversal cannot safely continue after child cancellation failed."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"Could not finish cancelling capture job {job_id}")
        self.job_id = job_id


class _CrawlAdmissionError(ValueError):
    """A permanent refusal with a safe reason suitable for the crawl journal."""


class CrawlStatus(str, Enum):
    """Status of a crawl job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def _crawl_child_outcome(snapshot: Any) -> tuple[str, str | None]:
    """A completed capture can contain an HTTP error page retained for diagnostics."""
    get = snapshot.get if isinstance(snapshot, dict) else lambda key: getattr(snapshot, key, None)
    raw = get("state")
    state = str(getattr(raw, "value", raw) or "").upper()
    error = get("error")
    if state == "DONE":
        manifest = get("manifest")
        navigation = manifest.get("navigation") if isinstance(manifest, dict) else None
        status = navigation.get("status") if isinstance(navigation, dict) else None
        if isinstance(status, int) and 400 <= status <= 599:
            return "FAILED", f"Main document navigation returned HTTP {status}"
    return state, str(error) if error else None


def _log_url(url: str) -> str:
    """A URL for the server log, without the query, where signed links hold secrets."""
    return urlparse(url)._replace(params="", query="", fragment="").geturl()


def _crawl_hostname(url: str) -> str:
    """Use capture admission's URL parser without granting network access."""
    validate_network_url(url)
    if "\\" in urlparse(url).netloc:
        raise ValueError("Ambiguous crawl URL authority")
    parsed = AnyHttpUrl(url)
    host = (parsed.host or "").removesuffix(".")
    if not host or "*" in host or any(not label for label in host.split(".")):
        raise ValueError("Invalid crawl hostname")
    return host


def normalize_crawl_domains(domains: list[str]) -> list[str]:
    """Canonicalize domain scopes; IP literals match exactly and ports do not scope.

    Accept hostnames and IP addresses with an optional port, never URLs or
    credentials. Persist the canonical hosts so API, local and recovered
    crawls share the same IDNA, IPv6 and terminal-dot interpretation.
    """
    if not isinstance(domains, list):
        raise ValueError("Crawl domain allowlist must be a list of hostnames or IP addresses")
    normalized: list[str] = []
    for raw in domains:
        if not isinstance(raw, str):
            raise ValueError("Crawl domain allowlist entries must be hostnames or IP addresses")
        authority = raw.strip()
        try:
            if (
                not authority
                or any(char in authority for char in "/?#@\\%*")
                or any(ord(char) <= 32 or ord(char) == 127 for char in authority)
            ):
                raise ValueError("Invalid crawl domain authority")
            try:
                address = ipaddress.ip_address(authority)
            except ValueError:
                if authority.endswith(":"):
                    raise ValueError("An explicit crawl domain port must not be empty") from None
            else:
                if address.version == 6:
                    authority = f"[{address}]"
            host = _crawl_hostname(f"http://{authority}")
        except (ValueError, EgressDenied) as exc:
            raise ValueError(
                "Crawl domain allowlist entries must be hostnames or IP addresses, "
                "optionally with a valid port"
            ) from exc
        if host not in normalized:
            normalized.append(host)
    return normalized


def _matches_crawl_domain(host: str, allowed: str) -> bool:
    if host == allowed:
        return True
    if not host.endswith(f".{allowed}"):
        return False
    try:
        ipaddress.ip_address(allowed.strip("[]"))
    except ValueError:
        return True
    return False


@dataclass
class CrawlConfig:
    """Configuration for a crawl job."""

    seed_url: str
    max_depth: int = 1
    domain_allowlist: List[str] = field(default_factory=list)
    max_pages: int = 100
    respect_robots_txt: bool = True
    crawl_delay_ms: int = 1000  # Delay between requests
    user_agent: str = "MarkdownWebBrowser/0.1.0"
    max_concurrency: int = 1

    def __post_init__(self) -> None:
        if type(self.max_concurrency) is not int or not 1 <= self.max_concurrency <= 16:
            raise ValueError("Crawl max_concurrency must be an integer between 1 and 16")
        if self.max_pages < 1 or self.max_depth < 0 or self.crawl_delay_ms < 0:
            raise ValueError("Invalid crawl limits")
        self.domain_allowlist = normalize_crawl_domains(self.domain_allowlist)


@dataclass
class CrawlResult:
    """Result of a single page crawl."""

    url: str
    status: str  # "success", "failed", "skipped"
    job_id: Optional[str] = None
    error: Optional[str] = None
    discovered_links: List[str] = field(default_factory=list)
    depth: int = 0


@dataclass
class CrawlState:
    """State of an ongoing crawl."""

    crawl_id: str
    config: CrawlConfig
    status: CrawlStatus
    started_at: datetime
    finished_at: Optional[datetime] = None
    error: str | None = None
    cancel_requested: bool = False

    # URL tracking
    visited: Set[str] = field(default_factory=set)
    pending: Set[str] = field(default_factory=set)
    failed: Set[str] = field(default_factory=set)

    # Results
    results: List[CrawlResult] = field(default_factory=list)

    # Depth tracking
    url_depths: Dict[str, int] = field(default_factory=dict)


class RobotsChecker:
    """Read robots.txt through the same owner-scoped network boundary as capture."""

    def __init__(self, user_agent: str = "MarkdownWebBrowser/0.1.0"):
        self.user_agent = user_agent
        self._parsers: dict[tuple[str, str | None, NetworkPolicy], RobotFileParser] = {}

    async def can_fetch(self, url: str) -> bool:
        """Check if URL can be crawled according to robots.txt.

        Args:
            url: URL to check

        Returns:
            True if crawling is allowed, False otherwise
        """
        try:
            validate_network_url(url)
            normalized = httpx.URL(url)
            if normalized.scheme not in {"http", "https"}:
                raise EgressDenied("robots-requires-http-url")
            domain = f"{normalized.scheme}://{normalized.netloc.decode('ascii')}"
            owner = current_owner()
            policy = network_policy(get_settings(), owner=owner)
            cache_key = (domain, owner, policy)
            parser = self._parsers.get(cache_key)
            if parser is None:
                parser = await self._read_robots(f"{domain}/robots.txt", policy)
                if parser is None:
                    return False
                self._parsers[cache_key] = parser
            return parser.can_fetch(self.user_agent, str(normalized))
        except Exception as exc:
            # Network failures must not grant permission or poison the cache.
            # Do not include URLs, credentials, or resolved addresses in logs.
            LOGGER.warning("Robots fetch failed: error=%s", type(exc).__name__)
            return False

    async def _read_robots(self, robots_url: str, policy: NetworkPolicy) -> RobotFileParser | None:
        parser = RobotFileParser(robots_url)
        backend = PinnedNetworkBackend(policy)
        # This deadline includes DNS, every redirect, and the complete body.
        async with asyncio.timeout(_ROBOTS_TIMEOUT_S):
            async with httpcore.AsyncConnectionPool(network_backend=backend) as client:
                for _ in range(_ROBOTS_MAX_REDIRECTS + 1):
                    validate_network_url(robots_url)
                    normalized = httpx.URL(robots_url)
                    if normalized.scheme not in {"http", "https"}:
                        raise EgressDenied("robots-requires-http-url")
                    # Keep the original authority for Host/TLS SNI; the backend
                    # validates every DNS answer and pins the numeric TCP peer.
                    headers = {
                        "Host": normalized.netloc.decode("ascii"),
                        "User-Agent": self.user_agent,
                        "Accept": "text/plain",
                        "Accept-Encoding": "identity",
                    }
                    async with client.stream(
                        "GET",
                        str(normalized),
                        headers=list(headers.items()),
                        extensions={
                            "timeout": dict.fromkeys(
                                ("connect", "read", "write", "pool"), _ROBOTS_TIMEOUT_S
                            )
                        },
                    ) as response:
                        response_headers = {name.lower(): value for name, value in response.headers}
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response_headers.get(b"location")
                            if not location:
                                return None
                            robots_url = urljoin(str(normalized), location.decode("latin-1"))
                            continue
                        if response.status in {401, 403}:
                            parser.parse(["User-agent: *", "Disallow: /"])
                            return parser
                        if response.status == 429:
                            return None
                        if 400 <= response.status < 500:
                            parser.parse([])
                            return parser
                        if not 200 <= response.status < 300:
                            return None
                        encoding = response_headers.get(b"content-encoding", b"identity")
                        if encoding.strip().lower() != b"identity":
                            return None
                        chunks: list[bytes] = []
                        size = 0
                        async for chunk in response.aiter_stream():
                            size += len(chunk)
                            if size > _ROBOTS_MAX_BYTES:
                                return None
                            chunks.append(chunk)
                        parser.parse(
                            b"".join(chunks).decode("utf-8", errors="replace").splitlines()
                        )
                        return parser
        return None


class CrawlOrchestrator:
    """Orchestrates depth-1 web crawling."""

    def __init__(
        self,
        *,
        store: Any | None = None,
        job_manager: JobManager | None = None,
        max_active_crawls: int = 32,
        child_timeout_s: float = 600.0,
    ) -> None:
        self._active_crawls: Dict[str, CrawlState] = {}
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._shutting_down = False
        self._robots_checker: Optional[RobotsChecker] = None
        # Optional JobManager-backed store; lets the crawler read links.json from
        # completed jobs so depth-1 expansion follows real anchors (not stubs).
        self._store = job_manager.store if job_manager is not None else store
        self._job_manager = job_manager
        self._durable = CrawlStore(job_manager.store) if job_manager is not None else None
        self._max_active_crawls = max_active_crawls
        self._child_timeout_s = child_timeout_s
        self._recovery_task: asyncio.Task[None] | None = None
        self._admissions: set[asyncio.Task[PersistedCrawl]] = set()
        self._durable_ids: set[str] = set()
        if max_active_crawls < 1 or child_timeout_s <= 0:
            raise ValueError("Crawl capacity and child timeout must be positive")

    def bind_job_manager(self, manager: JobManager) -> None:
        """Attach the service capture manager before startup or new admission."""
        if self._job_manager is manager:
            return
        if any(not task.done() for task in self._tasks.values()):
            raise RuntimeError("Cannot replace a crawler's active capture manager")
        self._job_manager = manager
        self._store = manager.store
        self._durable = CrawlStore(manager.store)

    def _start_recovery(self) -> None:
        if self._durable is not None and (
            self._recovery_task is None or self._recovery_task.done()
        ):
            # Request authentication must not leak into an all-owner startup scan.
            self._recovery_task = asyncio.create_task(self._recovery_loop(), context=Context())

    async def _recovery_loop(self) -> None:
        while not self._shutting_down:
            try:
                await self.recover_pending()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("Could not reconcile durable crawls")
            await asyncio.sleep(1.0)

    async def recover_pending(self) -> None:
        """Reconcile persisted traversals; per-crawl OS fences elect their writer."""
        from app.jobs import _await_thread_write

        if self._durable is None or self._shutting_down:
            return
        records = await _await_thread_write(
            self._durable.recoverable, limit=self._max_active_crawls
        )
        for record in records:
            self._schedule_durable(record)

    def _schedule_durable(self, record: PersistedCrawl) -> None:
        existing = self._tasks.get(record.crawl_id)
        if self._shutting_down or (existing is not None and not existing.done()):
            return
        self._durable_ids.add(record.crawl_id)

        # A neutral Context ensures queued_owner is authoritative on recovery.
        async def run() -> None:
            with queued_owner(record.owner):
                await self._run_durable(record.crawl_id, record.owner)

        task = asyncio.create_task(run(), context=Context())
        self._tasks[record.crawl_id] = task

        def finished(done: asyncio.Task[None]) -> None:
            if self._tasks.get(record.crawl_id) is done:
                self._tasks.pop(record.crawl_id, None)
            if not done.cancelled() and done.exception() is not None:
                LOGGER.error(
                    "Crawl %s paused after an error: %s", record.crawl_id, done.exception()
                )

        task.add_done_callback(finished)

    async def _durable_child(
        self, crawl_id: str, page: PersistedPage, record: PersistedCrawl
    ) -> dict[str, Any] | None:
        from app.jobs import _await_admitted_task, _await_thread_write

        try:
            return await self._observe_durable_child(crawl_id, page, record)
        except asyncio.CancelledError:

            async def preserve_cancellation() -> None:
                assert self._durable is not None
                latest = await _await_thread_write(
                    self._durable.get, crawl_id=crawl_id, owner=record.owner
                )
                if latest is not None and (latest.cancel_requested or latest.error is not None):
                    # Shielded admission has drained before reaching this
                    # handler. Persist cancellation of that new child before
                    # its coordinator releases the crawl writer fence.
                    await self._cancel_durable_page(
                        page, record=latest, reason=latest.error or "crawl cancelled"
                    )

            await _await_admitted_task(asyncio.create_task(preserve_cancellation()))
            raise

    async def _matching_durable_child(
        self,
        page: PersistedPage,
        record: PersistedCrawl,
    ) -> RunRecord | None:
        """Verify the persisted child before observing or cancelling its writer."""
        from app.jobs import _await_thread_write

        assert self._job_manager is not None and page.job_id is not None
        store = self._job_manager.store
        try:
            child = await _await_thread_write(
                store.fetch_queued_run, job_id=page.job_id, owner=record.owner
            )
            dispatch = (
                await _await_thread_write(
                    store.fetch_dispatch, job_id=page.job_id, owner=record.owner
                )
                if child is not None
                else None
            )
        except (TypeError, ValueError) as exc:
            raise _CrawlAdmissionError(
                "Crawl child identity conflicts with its saved request"
            ) from exc
        if child is not None and not matches_crawl_child(
            record,
            page,
            url=child.url,
            profile_id=child.profile_id,
            request=dispatch[0] if dispatch is not None else None,
        ):
            raise _CrawlAdmissionError("Crawl child identity conflicts with its saved request")
        return child

    async def _cancel_durable_page(
        self,
        page: PersistedPage,
        *,
        record: PersistedCrawl,
        reason: str = "crawl cancelled",
    ) -> None:
        assert self._job_manager is not None and page.job_id is not None
        try:
            child = await self._matching_durable_child(page, record)
        except _CrawlAdmissionError:
            return  # A conflicting capture must never receive this crawl's cancellation.
        if child is not None:
            await self._job_manager.cancel_job(page.job_id, reason=reason)

    async def _observe_durable_child(
        self, crawl_id: str, page: PersistedPage, record: PersistedCrawl
    ) -> dict[str, Any] | None:
        from app.jobs import (
            JobCapacityError,
            _await_admitted_task,
            _await_thread_write,
            _try_capture_lease,
        )
        from app.profiles import ProfileError
        from app.schemas import JobCreateRequest

        assert self._durable is not None and self._job_manager is not None and page.job_id
        manager = self._job_manager
        request = None
        started = datetime.fromisoformat(page.started_at or record.started_at)
        timeout_reason = f"crawl timeout after {self._child_timeout_s:g}s"
        while not self._shutting_down:
            latest = await _await_thread_write(
                self._durable.get, crawl_id=crawl_id, owner=record.owner
            )
            if latest is None:
                return None
            timed_out = (
                datetime.now(timezone.utc) - started
            ).total_seconds() >= self._child_timeout_s
            cancelling = latest.cancel_requested or latest.error is not None or timed_out
            cancel_reason = latest.error or (timeout_reason if timed_out else "crawl cancelled")
            try:
                child = await self._matching_durable_child(page, record)
            except _CrawlAdmissionError as exc:
                if latest.error:
                    return {"state": "FAILED", "error": latest.error}
                if latest.cancel_requested:
                    return {"state": "CANCELLED", "error": str(exc)}
                raise
            snapshot = None
            if child is not None:
                running = manager._tasks.get(page.job_id)
                if running is None or running.done():
                    await manager.restore_job_history(page.job_id)
                snapshot = await _await_thread_write(manager.get_snapshot, job_id=page.job_id)
                if snapshot is None:
                    if latest.error:
                        return {"state": "FAILED", "error": latest.error}
                    if latest.cancel_requested:
                        return {
                            "state": "CANCELLED",
                            "error": "Crawl child ownership conflicts with its saved request",
                        }
                    raise _CrawlAdmissionError(
                        "Crawl child ownership conflicts with its saved request"
                    )
                if child.status in {"DONE", "FAILED", "CANCELLED"}:
                    # A terminal run can commit before a live runner updates its
                    # snapshot. Reconcile without releasing its writer fence.
                    await manager._adopt_committed_terminal(page.job_id)
                    snapshot = await _await_thread_write(manager.get_snapshot, job_id=page.job_id)
            state = (
                str(getattr(snapshot.get("state"), "value", snapshot.get("state"))).upper()
                if snapshot is not None
                else None
            )
            if state in {"DONE", "FAILED", "CANCELLED"}:
                # Always join the verified writer before acknowledging its page:
                # a sibling can persist refusal after our last parent read.
                # Keep this page active until local or remote cleanup releases
                # the shared OS fence, even when its result already committed.
                lease = await _try_capture_lease(manager.store.db_path, page.job_id)
                if lease is None:
                    await asyncio.sleep(0.05)
                    continue
                await _await_thread_write(lambda: lease.__exit__(None, None, None))
                assert snapshot is not None
                result = dict(snapshot)
                if state != "DONE" and not result.get("error"):
                    reason = await _await_thread_write(
                        manager.store.dispatch_cancel_reason, job_id=page.job_id
                    )
                    result["error"] = reason or f"capture {state.lower()}"
                return result
            if cancelling:
                if snapshot is None:
                    return {
                        "state": "FAILED" if latest.error else "CANCELLED",
                        "error": cancel_reason,
                    }
                await manager.cancel_job(page.job_id, reason=cancel_reason)
            else:
                # Terminal outcomes and cancellation remain usable after policy
                # retirement; only new or resumed admission needs validation.
                if request is None:
                    try:
                        request = JobCreateRequest(url=page.url, **record.options)
                    except (TypeError, ValueError) as exc:
                        # An invalid frontier URL with no admitted child fails
                        # only that page. Preserve valid sibling traversal.
                        if (
                            child is None
                            and isinstance(exc, ValidationError)
                            and all(error["loc"] == ("url",) for error in exc.errors())
                        ):
                            return {"state": "FAILED", "error": "Invalid crawl target URL"}
                        raise _CrawlAdmissionError(
                            "Saved crawl request is no longer valid; review its URL, profile and OCR policy"
                        ) from exc
                try:
                    await _await_admitted_task(
                        asyncio.create_task(
                            manager.ensure_crawl_child(page.job_id, request, owner=record.owner)
                        )
                    )
                except JobCapacityError:
                    pass  # Capacity can recover; the persisted page deadline still applies.
                except ProfileError as exc:
                    if exc.code == "unavailable":
                        raise  # Storage can recover without changing the saved request.
                    raise _CrawlAdmissionError(
                        f"Capture profile refused ({exc.code}): {exc.message}"
                    ) from exc
                except ValueError as exc:
                    # Arbitrary admission errors can include private request data.
                    raise _CrawlAdmissionError(
                        "Capture admission refused the saved request or child identity"
                    ) from exc
            await asyncio.sleep(0.25)
        return None

    async def _complete_durable_page(
        self,
        crawl_id: str,
        page: PersistedPage,
        record: PersistedCrawl,
    ) -> None:
        from app.jobs import _await_thread_write

        assert self._durable is not None
        config = None
        if not record.error and not record.cancel_requested:
            try:
                config = CrawlConfig(**record.config)
            except (TypeError, ValueError):
                await _await_thread_write(
                    self._durable.request_failure,
                    crawl_id=crawl_id,
                    owner=record.owner,
                    error="Saved crawl configuration is no longer valid",
                )
        snapshot = None
        while not self._shutting_down:
            try:
                snapshot = await self._durable_child(crawl_id, page, record)
            except _CrawlAdmissionError as exc:
                # Persist refusal before any sibling coordinator is stopped.
                # Reobserve this exact child: admission may already have handed
                # it to a writer, or its terminal commit may beat the refusal.
                await _await_thread_write(
                    self._durable.request_failure,
                    crawl_id=crawl_id,
                    owner=record.owner,
                    error=str(exc),
                    page=page,
                )
            else:
                break
        if snapshot is None:
            return
        child_state, error = _crawl_child_outcome(snapshot)
        links: list[str] = []
        frontier: list[str] = []
        latest = await _await_thread_write(self._durable.get, crawl_id=crawl_id, owner=record.owner)
        if (
            child_state == "DONE"
            and config is not None
            and page.depth < config.max_depth
            and latest is not None
            and not latest.cancel_requested
            and not latest.error
        ):
            links = await self._extract_links(job_id=page.job_id or "", base_url=page.url)
            frontier = [url for url in links if self._should_crawl(url, config, page.depth + 1)]
        status = "success" if child_state == "DONE" else "failed"
        if (
            child_state == "CANCELLED"
            and latest is not None
            and latest.cancel_requested
            and not latest.error
        ):
            status = "cancelled"
        await _await_thread_write(
            self._durable.complete_page,
            crawl_id=crawl_id,
            page=page,
            owner=record.owner,
            status=status,
            error=error,
            discovered_links=len(links),
            frontier=frontier,
        )

    async def _run_durable(self, crawl_id: str, owner: str | None) -> None:
        from app.jobs import _await_admitted_task, _await_thread_write, _try_capture_lease

        assert self._durable is not None
        lease = await _try_capture_lease(self._durable.store.db_path, f"crawl:{crawl_id}")
        if lease is None:
            return
        children: dict[str, asyncio.Task[None]] = {}
        try:
            while not self._shutting_down:
                for job_id, task in tuple(children.items()):
                    if task.done():
                        task.result()
                        children.pop(job_id)
                record = await _await_thread_write(
                    self._durable.get, crawl_id=crawl_id, owner=owner
                )
                if record is None or record.status not in {"pending", "running"}:
                    return
                config = None
                if not record.error and not record.cancel_requested:
                    try:
                        config = CrawlConfig(**record.config)
                    except (TypeError, ValueError):
                        await _await_thread_write(
                            self._durable.request_failure,
                            crawl_id=crawl_id,
                            owner=owner,
                            error="Saved crawl configuration is no longer valid",
                        )
                        continue
                # Recover every committed child identity before admitting any
                # new page. A finished capture may still need its frontier
                # transaction; it must never be recaptured under another ID.
                active = await _await_thread_write(
                    self._durable.active_pages, crawl_id=crawl_id, owner=owner
                )
                for page in active:
                    assert page.job_id is not None
                    if page.job_id not in children:
                        children[page.job_id] = asyncio.create_task(
                            self._complete_durable_page(crawl_id, page, record)
                        )
                if await _await_thread_write(
                    self._durable.finish_if_idle, crawl_id=crawl_id, owner=owner
                ):
                    return
                slots = config.max_concurrency - len(children) if config is not None else 0
                pending = (
                    await _await_thread_write(
                        self._durable.pending_pages, crawl_id=crawl_id, owner=owner, limit=slots
                    )
                    if slots > 0 and not record.cancel_requested and not record.error
                    else []
                )
                for page in pending:
                    assert config is not None
                    allowed = self._should_crawl(page.url, config, page.depth)
                    if allowed and config.respect_robots_txt:
                        checker = self._robots_checker
                        if checker is None or checker.user_agent != config.user_agent:
                            checker = RobotsChecker(config.user_agent)
                            self._robots_checker = checker
                        allowed = await checker.can_fetch(page.url)
                    if not allowed:
                        await _await_thread_write(
                            self._durable.skip_page, crawl_id=crawl_id, url=page.url, owner=owner
                        )
                        continue
                    page = await _await_thread_write(
                        self._durable.activate_page, crawl_id=crawl_id, url=page.url, owner=owner
                    )
                    if page is None:
                        # Atomic admission also checks the durable delay and
                        # depth barrier. Keep URL ordering when it refuses.
                        break
                    assert page.job_id is not None
                    children[page.job_id] = asyncio.create_task(
                        self._complete_durable_page(crawl_id, page, record)
                    )
                if children:
                    await asyncio.wait(
                        children.values(), timeout=0.1, return_when=asyncio.FIRST_COMPLETED
                    )
                else:
                    # A paced or depth-blocked frontier must not busy-spin.
                    await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            # A lifespan interruption pauses the durable parent. Its child has a
            # separate writer lifetime and is resumed/reused with the same ID.
            raise
        except Exception:
            # Keep the active page and its child reachable for the reconciler.
            LOGGER.exception("Durable crawl %s paused; recovery will retry", crawl_id)
        finally:

            async def drain() -> None:
                for task in children.values():
                    if not task.cancelling():
                        task.cancel()
                if children:
                    await asyncio.gather(*children.values(), return_exceptions=True)

            try:
                # Child admission/persistence can already be in a thread.
                # Retain the parent fence until all coordinators have drained.
                await _await_admitted_task(asyncio.create_task(drain()))
            finally:
                await _await_thread_write(lambda: lease.__exit__(None, None, None))

    @staticmethod
    def _should_crawl(url: str, config: CrawlConfig, current_depth: int) -> bool:
        """Determine if a URL should be crawled.

        Args:
            url: URL to check
            config: Crawl configuration
            current_depth: Current depth in crawl tree

        Returns:
            True if URL should be crawled
        """
        # Check depth
        if current_depth > config.max_depth:
            return False
        try:
            host = _crawl_hostname(url)
        except (ValueError, EgressDenied):
            return False

        return not config.domain_allowlist or any(
            _matches_crawl_domain(host, allowed) for allowed in config.domain_allowlist
        )

    async def _extract_links(
        self,
        *,
        job_id: str,
        store: Any | None = None,
        base_url: str | None = None,
    ) -> List[str]:
        from app.jobs import _await_thread_write

        return await _await_thread_write(
            self._extract_links_sync, job_id=job_id, store=store, base_url=base_url
        )

    def _extract_links_sync(
        self,
        *,
        job_id: str,
        store: Any | None = None,
        base_url: str | None = None,
    ) -> List[str]:
        """Extract outbound links from a completed capture job.

        Reads persisted links via ``Store.read_links(job_id)`` or ``Store.fetch_run(job_id)``
        (handling both the canonical ``list[dict]`` shape produced by ``serialize_links``
        and ``{"anchors": [...]}`` mappings) so depth-1 expansion follows harvested anchors.
        """
        active_store = store if store is not None else self._store
        if not job_id or active_store is None:
            return []

        payload: Any = None
        read_links_fn = getattr(active_store, "read_links", None)
        if callable(read_links_fn):
            try:
                payload = read_links_fn(job_id)
            except Exception:
                payload = None

        if payload is None:
            record = None
            for attr_name in ("fetch_run", "get_run_record"):
                fetcher = getattr(active_store, attr_name, None)
                if callable(fetcher):
                    try:
                        record = fetcher(job_id)
                        if record is not None:
                            break
                    except Exception as exc:
                        LOGGER.warning("crawl: could not load run record for %s: %s", job_id, exc)
            if record is None:
                return []
            artifact_dir = getattr(record, "cache_path", None) or getattr(
                record, "artifact_root", None
            )
            if not artifact_dir:
                manifest_path = getattr(record, "manifest_path", None)
                if manifest_path:
                    artifact_dir = str(Path(str(manifest_path)).parent)
            if not artifact_dir:
                return []
            links_path = Path(str(artifact_dir)) / "links.json"
            if not links_path.exists():
                return []
            try:
                payload = json.loads(links_path.read_text(encoding="utf-8"))
            except Exception as exc:
                LOGGER.warning("crawl: failed to parse links.json for %s: %s", job_id, exc)
                return []

        # Older captures may have retained same-document route fragments without
        # their authority/path. Resolve those against the recorded document even
        # when the original request redirected to another URL.
        read_manifest = getattr(active_store, "read_manifest", None)
        if callable(read_manifest):
            try:
                manifest = read_manifest(job_id)
            except (OSError, ValueError, KeyError):
                manifest = None
            if isinstance(manifest, dict):
                recorded = source_identity(base_url or "", manifest).get("document_url")
                if isinstance(recorded, str) and recorded:
                    base_url = recorded
        return self._links_from_payload(payload, base_url=base_url)

    @staticmethod
    def _links_from_payload(payload: Any, *, base_url: str | None) -> list[str]:
        """Share link normalization between live traversal and verified continuation."""
        anchors = payload.get("anchors") if isinstance(payload, dict) else payload
        if not isinstance(anchors, list):
            return []
        base_document = base_url.partition("#")[0] if base_url else None
        current_page = base_url if base_url and is_hash_route(base_url) else base_document
        urls: list[str] = []
        seen: set[str] = set()
        for entry in anchors:
            if not isinstance(entry, dict):
                continue
            raw_href = entry.get("href")
            if not isinstance(raw_href, str):
                continue
            href = raw_href.strip()
            if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:")):
                continue
            if href.startswith("#"):
                if not base_document or not is_hash_route(href):
                    continue
                href = base_document + href
            elif base_url and not href.startswith(("http://", "https://")):
                try:
                    href = urljoin(base_url, href)
                except ValueError:
                    continue
            if not href.startswith(("http://", "https://")):
                continue
            document, delimiter, _ = href.partition("#")
            if delimiter and not is_hash_route(href):
                if document == base_document:
                    continue
                href = document
            if href == current_page:
                continue
            if href not in seen:
                seen.add(href)
                urls.append(href)
        return urls

    async def resume_crawl_request(
        self,
        source_crawl_id: str,
        request: CrawlResumeRequest,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        """Fork terminal work, retaining verified successes and durable operation identity."""
        from uuid import uuid4
        from app.jobs import (
            JobCapacityError,
            _await_admitted_task,
            _await_thread_write,
            _capture_admission,
        )
        from app.store import CaptureAdmissionGone

        durable = self._durable
        if durable is None:
            raise ValueError("Crawl continuation requires a durable capture manager")
        owner = current_owner()
        identity = (
            _capture_admission(
                idempotency_key, "crawl_resume", request, source_job_id=source_crawl_id
            )
            if idempotency_key is not None
            else None
        )
        if identity is not None:
            receipt = await _await_thread_write(
                durable.store.fetch_capture_admission,
                owner=owner,
                admission=identity,
            )
            if receipt is not None:
                record = await _await_thread_write(
                    durable.get, crawl_id=receipt.job_id, owner=owner
                )
                if record is None:
                    raise CaptureAdmissionGone("The continued crawl is no longer available")
                if record.status in {"pending", "running"} and not self._shutting_down:
                    self._start_recovery()
                    self._schedule_durable(record)
                return record.crawl_id
        if self._shutting_down:
            raise JobCapacityError("Crawler is shutting down")
        self._start_recovery()
        creation = asyncio.create_task(
            asyncio.to_thread(
                durable.resume,
                source_crawl_id=source_crawl_id,
                crawl_id=f"crawl_{uuid4().hex}",
                owner=owner,
                max_pages=request.max_pages,
                limit=self._max_active_crawls,
                admission=identity,
            )
        )
        self._admissions.add(creation)
        try:
            record = await _await_admitted_task(creation)
        except CrawlCapacityError as exc:
            raise JobCapacityError(str(exc)) from exc
        finally:
            self._admissions.discard(creation)
        if record.status in {"pending", "running"}:
            self._schedule_durable(record)
        return record.crawl_id

    async def start_crawl_request(
        self,
        request: CrawlRequest,
        *,
        idempotency_key: str | None = None,
    ) -> str:
        """Recover a keyed crawl before applying today's admission settings."""
        from app.jobs import _await_thread_write, _capture_admission
        from app.store import CaptureAdmissionGone

        identity = (
            _capture_admission(idempotency_key, "crawl", request)
            if idempotency_key is not None
            else None
        )
        if identity is not None:
            durable = self._durable
            if durable is None:
                raise ValueError("Keyed crawls require a durable capture manager")
            owner = current_owner()
            receipt = await _await_thread_write(
                durable.store.fetch_capture_admission,
                owner=owner,
                admission=identity,
            )
            if receipt is not None:
                record = await _await_thread_write(
                    durable.get,
                    crawl_id=receipt.job_id,
                    owner=owner,
                )
                if record is None:
                    raise CaptureAdmissionGone("The original crawl is no longer available")
                if record.status in {"pending", "running"} and not self._shutting_down:
                    self._start_recovery()
                    self._schedule_durable(record)
                return record.crawl_id

        config = CrawlConfig(
            seed_url=str(request.url),
            max_pages=request.max_pages,
            max_depth=request.max_depth,
            max_concurrency=request.max_concurrency,
            domain_allowlist=list(request.domain_allowlist),
            respect_robots_txt=request.respect_robots_txt,
            crawl_delay_ms=request.crawl_delay_ms,
        )
        return await self.start_crawl(
            config,
            profile_id=request.profile_id,
            ocr_policy=request.ocr_policy,
            capture_mode=request.capture_mode,
            reuse_cache=request.reuse_cache,
            priority=request.priority,
            admission=identity,
            admission_request=request.model_dump(mode="json") if identity is not None else None,
        )

    async def start_crawl(
        self,
        config: CrawlConfig,
        capture_fn: Callable[[str], Any] | None = None,
        *,
        profile_id: str | None = None,
        ocr_policy: str | None = None,
        capture_mode: CaptureMode = "screenshot",
        reuse_cache: bool = True,
        priority: CapturePriority = "normal",
        admission: CaptureAdmission | None = None,
        admission_request: dict[str, Any] | None = None,
    ) -> str:
        """Start a new crawl job."""
        import uuid
        from app.jobs import JobCapacityError

        if self._shutting_down:
            raise JobCapacityError("Crawler is shutting down")
        if admission is not None and (self._durable is None or capture_fn is not None):
            raise ValueError("Keyed crawls require a durable capture manager")
        if (self._durable is None or capture_fn is not None) and config.max_concurrency != 1:
            raise ValueError("Parallel crawls require a JobManager-backed durable frontier")
        if self._durable is not None and capture_fn is None:
            from app.jobs import _await_admitted_task, _local_ocr_backend
            from app.schemas import JobCreateRequest

            # Validate replayable child options before committing the parent.
            child = JobCreateRequest(
                url=config.seed_url,
                profile_id=profile_id,
                ocr_policy=ocr_policy,
                capture_mode=capture_mode,
                reuse_cache=reuse_cache,
                priority=priority,
            )
            crawl_id = f"crawl_{uuid.uuid4().hex}"
            self._start_recovery()
            creation = asyncio.create_task(
                asyncio.to_thread(
                    self._durable.create,
                    crawl_id=crawl_id,
                    owner=current_owner(),
                    config=asdict(config),
                    options=child.model_dump(
                        mode="json",
                        include={
                            "profile_id",
                            "ocr_policy",
                            "capture_mode",
                            "reuse_cache",
                            "priority",
                        },
                    ),
                    limit=self._max_active_crawls,
                    admission=admission,
                    admission_request=admission_request,
                    local_ocr_backend=_local_ocr_backend(),
                )
            )
            self._admissions.add(creation)
            try:
                record = await _await_admitted_task(creation)
            except CrawlCapacityError as exc:
                raise JobCapacityError(str(exc)) from exc
            finally:
                self._admissions.discard(creation)
            if record.status in {"pending", "running"}:
                self._schedule_durable(record)
            return record.crawl_id
        crawl_id = f"crawl_{uuid.uuid4().hex[:12]}"

        state = CrawlState(
            crawl_id=crawl_id,
            config=config,
            status=CrawlStatus.RUNNING,
            started_at=datetime.now(timezone.utc),
        )

        # Add seed URL to pending
        state.pending.add(config.seed_url)
        state.url_depths[config.seed_url] = 0

        self._active_crawls[crawl_id] = state

        # Start crawl in background
        task = asyncio.create_task(self._run_crawl(crawl_id, capture_fn))
        self._tasks[crawl_id] = task

        LOGGER.info(f"Started crawl {crawl_id} from {_log_url(config.seed_url)}")

        return crawl_id

    async def _run_crawl(
        self,
        crawl_id: str,
        capture_fn: Callable[[str], Any] | None = None,
    ) -> None:
        """Execute traversal without letting late child completion undo cancellation."""
        state = self._active_crawls[crawl_id]
        config = state.config

        robots_checker = self._robots_checker
        if config.respect_robots_txt and (
            robots_checker is None or robots_checker.user_agent != config.user_agent
        ):
            robots_checker = RobotsChecker(config.user_agent)
            self._robots_checker = robots_checker

        try:
            while (
                state.pending
                and len(state.visited) < config.max_pages
                and not state.cancel_requested
            ):
                # Pop lowest-depth URL first for deterministic breadth-first expansion
                url = min(state.pending, key=lambda u: (state.url_depths.get(u, 0), u))
                depth = state.url_depths.get(url, 0)

                LOGGER.info(f"Crawling {_log_url(url)} (depth={depth})")

                # Check if we should crawl
                if not self._should_crawl(url, config, depth):
                    LOGGER.debug(f"Skipping {_log_url(url)} (depth or domain filter)")
                    state.pending.remove(url)
                    continue

                # Check robots.txt
                if config.respect_robots_txt and robots_checker:
                    if not await robots_checker.can_fetch(url):
                        LOGGER.info(f"Skipping {_log_url(url)} (robots.txt)")
                        state.pending.remove(url)
                        continue

                if state.cancel_requested:
                    break
                # Mark as visited
                state.pending.remove(url)
                state.visited.add(url)

                # Capture the page
                result = CrawlResult(
                    url=url,
                    status="pending",
                    depth=depth,
                )
                state.results.append(result)

                if capture_fn:
                    try:
                        job_id = await capture_fn(url)
                        result.job_id = job_id
                        result.status = "success"

                        # Extract links when further depth expansion is permitted
                        if job_id and depth < config.max_depth and not state.cancel_requested:
                            links = await self._extract_links(
                                job_id=job_id,
                                store=self._store,
                                base_url=url,
                            )
                            result.discovered_links = links

                            for link in links:
                                next_depth = depth + 1
                                if (
                                    link not in state.visited
                                    and link not in state.pending
                                    and self._should_crawl(link, config, next_depth)
                                ):
                                    state.pending.add(link)
                                    state.url_depths[link] = next_depth

                    except asyncio.CancelledError as exc:
                        result.job_id = getattr(exc, "job_id", result.job_id)
                        if result.status != "success":
                            child_state = getattr(exc, "job_state", None)
                            if child_state == "DONE":
                                result.status = "success"
                                result.error = None
                            elif child_state == "FAILED":
                                result.status = "failed"
                                result.error = getattr(exc, "job_error", None) or "capture failed"
                                state.failed.add(url)
                            elif child_state == "CANCELLED" or not result.job_id:
                                result.status = "cancelled"
                                result.error = getattr(exc, "job_error", None) or "crawl cancelled"
                            else:
                                result.status = "cancellation_requested"
                                result.error = "child capture cancellation requested"
                        raise
                    except CrawlCleanupError as exc:
                        result.job_id = exc.job_id
                        result.status = "failed"
                        result.error = str(exc)
                        state.failed.add(url)
                        raise
                    except Exception as e:
                        LOGGER.error(f"Failed to capture {_log_url(url)}: {e}")
                        result.job_id = getattr(e, "job_id", result.job_id)
                        result.status = "failed"
                        result.error = str(e)
                        state.failed.add(url)
                else:
                    result.status = "skipped"

                # Delay between requests
                if (
                    config.crawl_delay_ms > 0
                    and state.pending
                    and len(state.visited) < config.max_pages
                    and not state.cancel_requested
                ):
                    await asyncio.sleep(config.crawl_delay_ms / 1000.0)

            # Mark as completed
            if state.status != CrawlStatus.FAILED:
                state.status = (
                    CrawlStatus.CANCELLED if state.cancel_requested else CrawlStatus.COMPLETED
                )
            state.finished_at = state.finished_at or datetime.now(timezone.utc)

            LOGGER.info(
                f"Crawl {crawl_id} completed: "
                f"visited={len(state.visited)}, "
                f"failed={len(state.failed)}"
            )

        except asyncio.CancelledError:
            if state.status != CrawlStatus.FAILED:
                state.status = CrawlStatus.CANCELLED
            state.finished_at = state.finished_at or datetime.now(timezone.utc)
            raise
        except Exception as e:
            LOGGER.error(f"Crawl {crawl_id} failed: {e}")
            state.status = CrawlStatus.FAILED
            state.error = str(e)
            state.finished_at = datetime.now(timezone.utc)
        finally:
            self._tasks.pop(crawl_id, None)

    async def wait_for_crawl(self, crawl_id: str) -> Dict:
        """Wait for this crawl and propagate caller cancellation to its traversal."""
        if self._durable is not None and crawl_id not in self._active_crawls:
            try:
                while True:
                    result = await self.aget_crawl_status(crawl_id)
                    if result is None:
                        raise KeyError(crawl_id)
                    if result["status"] not in {"pending", "running"}:
                        return result
                    await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                from app.jobs import _await_admitted_task

                async def cancel_and_drain() -> None:
                    await self.cancel_crawl(crawl_id)
                    deadline = asyncio.get_running_loop().time() + 6.0
                    while True:
                        final = await self.aget_crawl_status(crawl_id)
                        if final is None or final["status"] not in {"pending", "running"}:
                            return
                        if asyncio.get_running_loop().time() >= deadline:
                            children = [
                                row["job_id"] for row in final["results"] if row.get("job_id")
                            ]
                            raise CrawlCleanupError(children[-1] if children else crawl_id)
                        await asyncio.sleep(0.05)

                await _await_admitted_task(asyncio.create_task(cancel_and_drain()))
                raise
        task = self._tasks.get(crawl_id)
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await self.cancel_crawl(crawl_id)
                raise
        result = self.get_crawl_status(crawl_id)
        if result is None:
            raise KeyError(crawl_id)
        return result

    def get_crawl_status(self, crawl_id: str) -> Optional[Dict]:
        """Get status of a crawl job."""
        state = self._active_crawls.get(crawl_id)
        if not state:
            return (
                self._durable.snapshot(crawl_id, owner=current_owner()) if self._durable else None
            )

        return {
            "crawl_id": crawl_id,
            "seed_url": state.config.seed_url,
            "status": state.status.value,
            "started_at": state.started_at.isoformat(),
            "finished_at": state.finished_at.isoformat() if state.finished_at else None,
            "error": state.error,
            "max_pages": state.config.max_pages,
            "max_depth": state.config.max_depth,
            "max_concurrency": state.config.max_concurrency,
            "active": sum(r.status == "pending" for r in state.results),
            "visited": len(state.visited),
            "discovered": len(state.visited) + len(state.pending),
            "completed": len([r for r in state.results if r.status == "success"]),
            "failed": len(state.failed),
            "pending": len(state.pending),
            "queued_urls": sorted(state.pending),
            "results": [
                {
                    "url": r.url,
                    "status": r.status,
                    "job_id": r.job_id,
                    "error": r.error,
                    "depth": r.depth,
                    "discovered_links": len(r.discovered_links),
                }
                for r in state.results
            ],
        }

    async def aget_crawl_status(self, crawl_id: str) -> Optional[Dict]:
        from app.jobs import _await_thread_write

        return await _await_thread_write(self.get_crawl_status, crawl_id=crawl_id)

    async def alist_crawls(
        self,
        *,
        status: CrawlStatus | str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List durable crawls for the caller, including cold and completed parents."""
        from app.jobs import _await_thread_write

        normalized_status = CrawlStatus(status).value if status is not None else None
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Crawl catalog limit must be an integer between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise ValueError("Crawl catalog offset must be a nonnegative integer")
        if self._durable is None:
            filters = {"limit": str(limit), "offset": str(offset)}
            if normalized_status is not None:
                filters["status"] = normalized_status
            return {"items": [], "total": 0, "filtered": 0, "filters": filters}
        return await _await_thread_write(
            self._durable.list_summaries,
            owner=current_owner(),
            status=normalized_status,
            limit=limit,
            offset=offset,
        )

    async def cancel_crawl(self, crawl_id: str) -> bool:
        """Stop traversal and drain child cancellation before reporting completion."""
        state = self._active_crawls.get(crawl_id)
        if state is None:
            if self._durable is None:
                return False
            from app.jobs import _await_admitted_task, _await_thread_write

            accepted = await _await_thread_write(
                self._durable.request_cancel, crawl_id=crawl_id, owner=current_owner()
            )
            if accepted:
                record = await _await_thread_write(
                    self._durable.get, crawl_id=crawl_id, owner=current_owner()
                )
                if record is not None and record.status in {"pending", "running"}:
                    self._schedule_durable(record)
                    owner = current_owner()

                    async def cancel_active() -> None:
                        assert self._durable is not None and record is not None
                        cancellation_record = record
                        pages = await _await_thread_write(
                            self._durable.active_pages, crawl_id=crawl_id, owner=owner
                        )
                        # Attempt every child even if one cleanup fails. The
                        # persisted parent intent lets recovery retry failures.
                        outcomes = await asyncio.gather(
                            *(
                                self._cancel_durable_page(
                                    page,
                                    record=cancellation_record,
                                    reason=cancellation_record.error or "crawl cancelled",
                                )
                                for page in pages
                            ),
                            return_exceptions=True,
                        )
                        for outcome in outcomes:
                            if isinstance(outcome, BaseException):
                                raise outcome

                    await _await_admitted_task(asyncio.create_task(cancel_active()))
            return accepted
        task = self._tasks.get(crawl_id)
        if state.status not in {CrawlStatus.RUNNING, CrawlStatus.PENDING} and (
            task is None or task.done()
        ):
            return False
        state.cancel_requested = True
        if task is not None and not task.done():
            if not task.cancelling():
                task.cancel()
            from app.jobs import _await_admitted_task

            async def drain() -> None:
                _, pending = await asyncio.wait({task}, timeout=6.0)
                if pending:
                    state.status = CrawlStatus.FAILED
                    state.error = "Crawl cancellation cleanup exceeded its deadline"
                    state.finished_at = datetime.now(timezone.utc)
                elif not task.cancelled():
                    task.result()

            try:
                await _await_admitted_task(asyncio.create_task(drain()))
            finally:
                # A task cancelled before its first instruction never enters the
                # traversal's finally block. Keep tasks still cleaning up tracked.
                if task.done():
                    self._tasks.pop(crawl_id, None)
                    if state.status in {CrawlStatus.RUNNING, CrawlStatus.PENDING}:
                        state.status = CrawlStatus.CANCELLED
                        state.finished_at = datetime.now(timezone.utc)
        elif state.status in {CrawlStatus.RUNNING, CrawlStatus.PENDING}:
            state.status = CrawlStatus.CANCELLED
            state.finished_at = datetime.now(timezone.utc)

        return True

    def startup(self) -> None:
        """Allow a fresh service lifespan only after the previous one drained."""
        if any(not task.done() for task in self._tasks.values()):
            raise RuntimeError("Crawler still has unfinished shutdown tasks")
        self._shutting_down = False
        self._start_recovery()

    async def shutdown(self) -> None:
        """Pause persisted traversals; cancel ephemeral traversals and their children."""
        self._shutting_down = True
        from app.jobs import _await_admitted_task

        async def drain() -> None:
            # Cancellation must not stop between these stages: admission can
            # create a traversal, and each traversal can own an admitted write.
            if self._admissions:
                await asyncio.gather(*self._admissions, return_exceptions=True)
            paused: list[asyncio.Task[None]] = []
            if self._recovery_task is not None:
                if not self._recovery_task.cancelling():
                    self._recovery_task.cancel()
                paused.append(self._recovery_task)
            for crawl_id, task in tuple(self._tasks.items()):
                if crawl_id in self._durable_ids:
                    if not task.cancelling():
                        task.cancel()
                    paused.append(task)
            if paused:
                await asyncio.gather(*paused, return_exceptions=True)
            ephemeral = {
                crawl_id: task
                for crawl_id, task in self._tasks.items()
                if crawl_id not in self._durable_ids
            }
            try:
                async with asyncio.TaskGroup() as group:
                    for crawl_id in ephemeral:
                        group.create_task(self.cancel_crawl(crawl_id))
            finally:
                # Public cancellation has a response deadline. Resource shutdown
                # still owns cleanup that continues beyond that deadline.
                await asyncio.gather(*ephemeral.values(), return_exceptions=True)

        await _await_admitted_task(asyncio.create_task(drain()))


# Global crawler instance
_global_crawler: Optional[CrawlOrchestrator] = None


def get_crawler(
    *, store: Any | None = None, job_manager: JobManager | None = None
) -> CrawlOrchestrator:
    """Get or create the global crawler instance."""
    global _global_crawler

    if _global_crawler is None:
        _global_crawler = CrawlOrchestrator(store=store, job_manager=job_manager)
    elif store is not None and _global_crawler._store is None:
        _global_crawler._store = store

    if job_manager is not None:
        _global_crawler.bind_job_manager(job_manager)

    return _global_crawler


async def submit_and_wait_for_job(
    job_manager: Any,
    *,
    url: str,
    profile_id: str | None = None,
    ocr_policy: str | None = None,
    capture_mode: CaptureMode = "screenshot",
    reuse_cache: bool = True,
    priority: CapturePriority = "normal",
    owner: str | None = None,
    poll_interval_s: float = 0.05,
    timeout_s: float = 600.0,
) -> str:
    """Submit a child and preserve its cancellation through admission and cleanup."""
    from app.jobs import _await_admitted_task
    from app.schemas import JobCreateRequest

    request = JobCreateRequest(
        url=url,
        profile_id=profile_id,
        ocr_policy=ocr_policy,
        capture_mode=capture_mode,
        reuse_cache=reuse_cache,
        priority=priority,
    )

    observed_child_state: str | None = None
    observed_child_error: str | None = None

    async def cancel_child(child_id: str, reason: str) -> None:
        nonlocal observed_child_state, observed_child_error
        try:
            await job_manager.cancel_job(child_id, reason=reason)
            # Local captures drain admitted writes and resources here. A remote
            # worker observes the durable cancellation intent and owns its cleanup.
            await job_manager.wait_for_job_cleanup(child_id, timeout_s=5.0)
            if getattr(job_manager, "dispatch_queue", None) is not None:
                await job_manager.restore_job_history(child_id)
            snapshot = await asyncio.to_thread(job_manager.get_snapshot, child_id)
            if snapshot is None:
                raise RuntimeError("Child capture disappeared during cancellation")
            observed_child_state, observed_child_error = _crawl_child_outcome(snapshot)
        except Exception as exc:
            raise CrawlCleanupError(child_id) from exc

    def annotate_cancellation(exc: asyncio.CancelledError, child_id: str) -> None:
        setattr(exc, "job_id", child_id)
        setattr(exc, "job_state", observed_child_state)
        setattr(exc, "job_error", observed_child_error)

    def submitted_id(snapshot: Any) -> str:
        raw_id = snapshot.get("id") if isinstance(snapshot, dict) else getattr(snapshot, "id", None)
        child_id = str(raw_id or "").strip()
        if not child_id:
            raise ValueError("JobManager.create_job returned a snapshot without canonical 'id'")
        return child_id

    submission = asyncio.create_task(
        job_manager.create_job(request, owner=owner)
        if owner is not None
        else job_manager.create_job(request)
    )
    try:
        snapshot = await asyncio.shield(submission)
    except asyncio.CancelledError as exc:
        admitted_child_id: str | None = None

        async def cancel_admitted() -> None:
            nonlocal admitted_child_id
            try:
                admitted = await submission
            except Exception:
                return
            admitted_child_id = submitted_id(admitted)
            await cancel_child(admitted_child_id, "crawl cancelled during admission")

        try:
            await _await_admitted_task(asyncio.create_task(cancel_admitted()))
        except asyncio.CancelledError as repeated:
            if isinstance(repeated.__cause__, CrawlCleanupError):
                raise repeated.__cause__
            if admitted_child_id is not None:
                annotate_cancellation(repeated, admitted_child_id)
            raise
        finally:
            if admitted_child_id is not None:
                annotate_cancellation(exc, admitted_child_id)
        raise

    job_id = submitted_id(snapshot)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    try:
        while True:
            if getattr(job_manager, "dispatch_queue", None) is not None:
                await job_manager.restore_job_history(job_id)
            snap = await asyncio.to_thread(job_manager.get_snapshot, job_id)
            if snap is None:
                err = RuntimeError(f"Capture job {job_id} disappeared before completion")
                setattr(err, "job_id", job_id)
                raise err
            state, error = _crawl_child_outcome(snap)
            if state == "DONE":
                return job_id
            if state in {"FAILED", "CANCELLED"}:
                detail = error or state.lower()
                err = RuntimeError(f"Capture job {job_id} {state.lower()}: {detail}")
                setattr(err, "job_id", job_id)
                raise err
            if loop.time() >= deadline:
                await _await_admitted_task(
                    asyncio.create_task(cancel_child(job_id, f"crawl timeout after {timeout_s}s"))
                )
                err = TimeoutError(f"Timed out waiting for capture job {job_id} after {timeout_s}s")
                setattr(err, "job_id", job_id)
                raise err
            await asyncio.sleep(poll_interval_s)
    except asyncio.CancelledError as exc:
        try:
            await _await_admitted_task(asyncio.create_task(cancel_child(job_id, "crawl cancelled")))
        except asyncio.CancelledError as repeated:
            if isinstance(repeated.__cause__, CrawlCleanupError):
                raise repeated.__cause__
            annotate_cancellation(repeated, job_id)
            raise
        finally:
            annotate_cancellation(exc, job_id)
        raise


# Convenience function for simple crawls
async def run_crawl(
    seed_url: str,
    max_depth: int = 1,
    domain_allowlist: List[str] | None = None,
    max_pages: int = 100,
    *,
    job_manager: JobManager | None = None,
    max_concurrency: int = 1,
    capture_mode: CaptureMode = "screenshot",
    priority: CapturePriority = "normal",
) -> Dict:
    """Run a simple crawl and wait for completion.

    Args:
        seed_url: Starting URL
        max_depth: Maximum crawl depth (default: 1)
        domain_allowlist: Allowed domains (default: seed domain only)
        max_pages: Maximum pages to crawl
        max_concurrency: Active children; shared capture limits still apply

    Returns:
        Crawl results dictionary

    Example:
        result = await run_crawl("https://example.com", max_depth=1)
        print(f"Crawled {result['completed']} pages")
    """
    # Extract domain from seed URL if no allowlist provided
    if domain_allowlist is None:
        parsed = urlparse(seed_url)
        domain_allowlist = [parsed.netloc]

    config = CrawlConfig(
        seed_url=seed_url,
        max_depth=max_depth,
        domain_allowlist=domain_allowlist,
        max_pages=max_pages,
        max_concurrency=max_concurrency,
    )

    from app.jobs import JobManager, JobShutdownTimeout, _await_admitted_task

    manager = job_manager or JobManager()
    crawler = CrawlOrchestrator(job_manager=manager)

    try:
        crawl_id = await crawler.start_crawl(config, priority=priority, capture_mode=capture_mode)
        return await crawler.wait_for_crawl(crawl_id)
    finally:
        try:
            await crawler.shutdown()
        finally:
            if job_manager is None:
                try:
                    await manager.shutdown()
                except (JobShutdownTimeout, asyncio.CancelledError):
                    # Keep the owned Store alive until admitted writes release
                    # their fences, even after a deadline or caller cancellation.
                    await _await_admitted_task(asyncio.create_task(manager.wait_closed()))
                    raise
                finally:
                    await manager.store.aclose()
