"""Depth-1 web crawler for link expansion and site capture."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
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

from app.auth import current_owner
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

LOGGER = logging.getLogger(__name__)
_ROBOTS_TIMEOUT_S = 5.0
_ROBOTS_MAX_REDIRECTS = 5
_ROBOTS_MAX_BYTES = 512 * 1024


class CrawlCleanupError(RuntimeError):
    """Traversal cannot safely continue after child cancellation failed."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"Could not finish cancelling capture job {job_id}")
        self.job_id = job_id


class CrawlStatus(str, Enum):
    """Status of a crawl job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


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

    def __init__(self, *, store: Any | None = None) -> None:
        self._active_crawls: Dict[str, CrawlState] = {}
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._shutting_down = False
        self._robots_checker: Optional[RobotsChecker] = None
        # Optional JobManager-backed store; lets the crawler read links.json from
        # completed jobs so depth-1 expansion follows real anchors (not stubs).
        self._store = store

    def _should_crawl(self, url: str, config: CrawlConfig, current_depth: int) -> bool:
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

        # Check domain allowlist
        if config.domain_allowlist:
            parsed = urlparse(url)
            domain = parsed.netloc.lower()
            if ":" in domain:
                domain = domain.split(":", 1)[0]

            allowed = False
            for raw_allowed in config.domain_allowlist:
                allowed_domain = raw_allowed.lower().strip()
                if ":" in allowed_domain:
                    allowed_domain = allowed_domain.split(":", 1)[0]
                if domain == allowed_domain or domain.endswith(f".{allowed_domain}"):
                    allowed = True
                    break

            if not allowed:
                return False

        # Check scheme (only http/https)
        parsed = urlparse(url)
        if parsed.scheme not in ["http", "https"]:
            return False

        return True

    async def _extract_links(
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
            artifact_dir = (
                getattr(record, "cache_path", None)
                or getattr(record, "artifact_root", None)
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

        if isinstance(payload, dict):
            anchors = payload.get("anchors")
        elif isinstance(payload, list):
            anchors = payload
        else:
            anchors = None
        if not isinstance(anchors, list):
            return []

        urls: list[str] = []
        seen: set[str] = set()
        normalized_base = base_url.split("#", 1)[0] if base_url else None
        for entry in anchors:
            if not isinstance(entry, dict):
                continue
            raw_href = entry.get("href")
            if not isinstance(raw_href, str):
                continue
            href = raw_href.strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
                continue
            if base_url and not href.startswith(("http://", "https://")):
                href = urljoin(base_url, href)
            href = href.split("#", 1)[0]
            if not href.startswith(("http://", "https://")):
                continue
            if normalized_base and href == normalized_base:
                continue
            if href not in seen:
                seen.add(href)
                urls.append(href)
        return urls

    async def start_crawl(
        self,
        config: CrawlConfig,
        capture_fn: Callable[[str], Any] | None = None,
    ) -> str:
        """Start a new crawl job."""
        import uuid

        if self._shutting_down:
            raise RuntimeError("Crawler is shutting down")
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

        LOGGER.info(f"Started crawl {crawl_id} from {config.seed_url}")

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

                LOGGER.info(f"Crawling {url} (depth={depth})")

                # Check if we should crawl
                if not self._should_crawl(url, config, depth):
                    LOGGER.debug(f"Skipping {url} (depth or domain filter)")
                    state.pending.remove(url)
                    continue

                # Check robots.txt
                if config.respect_robots_txt and robots_checker:
                    if not await robots_checker.can_fetch(url):
                        LOGGER.info(f"Skipping {url} (robots.txt)")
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
                        LOGGER.error(f"Failed to capture {url}: {e}")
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
            return None

        return {
            "crawl_id": crawl_id,
            "seed_url": state.config.seed_url,
            "status": state.status.value,
            "started_at": state.started_at.isoformat(),
            "finished_at": state.finished_at.isoformat() if state.finished_at else None,
            "error": state.error,
            "max_pages": state.config.max_pages,
            "max_depth": state.config.max_depth,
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

    async def cancel_crawl(self, crawl_id: str) -> bool:
        """Stop traversal and drain child cancellation before reporting completion."""
        state = self._active_crawls.get(crawl_id)
        if state is None:
            return False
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

    async def shutdown(self) -> None:
        """Stop admission before cancelling all traversals and their children."""
        self._shutting_down = True
        async with asyncio.TaskGroup() as group:
            for crawl_id in tuple(self._tasks):
                group.create_task(self.cancel_crawl(crawl_id))


# Global crawler instance
_global_crawler: Optional[CrawlOrchestrator] = None


def get_crawler(*, store: Any | None = None) -> CrawlOrchestrator:
    """Get or create the global crawler instance."""
    global _global_crawler

    if _global_crawler is None:
        _global_crawler = CrawlOrchestrator(store=store)
    elif store is not None and _global_crawler._store is None:
        _global_crawler._store = store

    return _global_crawler


async def submit_and_wait_for_job(
    job_manager: Any,
    *,
    url: str,
    profile_id: str | None = None,
    ocr_policy: str | None = None,
    reuse_cache: bool = True,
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
        reuse_cache=reuse_cache,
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
            raw_state = (
                snapshot.get("state")
                if isinstance(snapshot, dict)
                else getattr(snapshot, "state", None)
            )
            observed_child_state = str(getattr(raw_state, "value", raw_state) or "").upper()
            raw_error = (
                snapshot.get("error")
                if isinstance(snapshot, dict)
                else getattr(snapshot, "error", None)
            )
            observed_child_error = str(raw_error) if raw_error else None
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
            raw_state = snap.get("state") if isinstance(snap, dict) else getattr(snap, "state", None)
            state = str(getattr(raw_state, "value", raw_state) or "").upper()
            if state == "DONE":
                return job_id
            if state in {"FAILED", "CANCELLED"}:
                detail = (
                    snap.get("error") if isinstance(snap, dict) else getattr(snap, "error", None)
                ) or state.lower()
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
) -> Dict:
    """Run a simple crawl and wait for completion.

    Args:
        seed_url: Starting URL
        max_depth: Maximum crawl depth (default: 1)
        domain_allowlist: Allowed domains (default: seed domain only)
        max_pages: Maximum pages to crawl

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
    )

    from app.jobs import JobManager

    manager = job_manager or JobManager()
    crawler = CrawlOrchestrator(store=manager.store)

    async def capture(url: str) -> str:
        return await submit_and_wait_for_job(manager, url=url, owner=current_owner())

    try:
        crawl_id = await crawler.start_crawl(config, capture_fn=capture)
        return await crawler.wait_for_crawl(crawl_id)
    finally:
        try:
            await crawler.shutdown()
        finally:
            if job_manager is None:
                try:
                    await manager.shutdown()
                finally:
                    await manager.store.aclose()
