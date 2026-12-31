"""Transactional crawl frontiers, results and cancellation in the run database."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import text

from app.auth import ResourceOwner, current_owner
from app.cache import normalize_capture_url

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, RowMapping
    from sqlalchemy.sql.elements import TextClause
    from app.store import CaptureAdmission, Store


CRAWL_ADMISSION_MAX_BYTES = 1024 * 1024
_RESUME_SLOTS = threading.BoundedSemaphore(2)
# ResourceOwner is SQLModel's existing resourceowner table. Keep this predicate
# inside every bounded parent selection, so revoked parents cannot fill a page.
_CRAWL_GRANTED = (
    "((crawl_runs.owner_key IS NULL AND NOT EXISTS ("
    "SELECT 1 FROM resourceowner AS grant_row WHERE grant_row.resource='crawl:'||crawl_runs.crawl_id)) "
    "OR EXISTS (SELECT 1 FROM resourceowner AS grant_row "
    "WHERE grant_row.resource='crawl:'||crawl_runs.crawl_id "
    "AND grant_row.owner_key=crawl_runs.owner_key))"
)


class CrawlCapacityError(RuntimeError):
    """The shared crawl admission limit has been reached."""


class CrawlNotFoundError(LookupError):
    """The requested crawl is absent or unavailable to this owner."""


class CrawlResumeError(RuntimeError):
    """A safe, actionable refusal to continue a saved crawl."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class PersistedCrawl:
    crawl_id: str
    owner: str | None
    config: dict[str, Any]
    options: dict[str, Any]
    status: str
    started_at: str
    finished_at: str | None
    error: str | None
    cancel_requested: bool
    source_crawl_id: str | None = None
    reused_pages: int = 0


@dataclass(frozen=True)
class PersistedPage:
    url: str
    depth: int
    status: str
    job_id: str | None
    started_at: str | None
    error: str | None
    discovered_links: int


def matches_crawl_child(
    crawl: PersistedCrawl,
    page: PersistedPage,
    *,
    url: str,
    profile_id: str | None,
    request: dict[str, Any] | None,
) -> bool:
    """Compare saved identity without revalidating a retired admission policy."""
    if not isinstance(crawl.options, dict) or (
        request is not None and not isinstance(request, dict)
    ):
        return False
    expected_url = normalize_capture_url(page.url)
    if (normalize_capture_url(url), profile_id) != (expected_url, crawl.options.get("profile_id")):
        return False
    # Legacy child jobs without a dispatch used browser capture exclusively.
    if (request or {}).get("capture_mode", "screenshot") != crawl.options.get(
        "capture_mode", "screenshot"
    ):
        return False
    if request is None:
        return crawl.options.get("priority", "normal") == "normal"
    if (
        not isinstance(request.get("url"), str)
        or normalize_capture_url(request["url"]) != expected_url
    ):
        return False
    if request.get("priority", "normal") != crawl.options.get("priority", "normal"):
        return False
    return all(
        request.get(key) == value
        for key, value in crawl.options.items()
        if value is not None
        and key not in {"url", "reuse_cache", "tags", "priority", "capture_mode"}
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _crawl(row: RowMapping) -> PersistedCrawl:
    return PersistedCrawl(
        crawl_id=row["crawl_id"],
        owner=row["owner_key"],
        config=json.loads(row["config"]),
        options=json.loads(row["options"]),
        status=row["status"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        error=row["error"],
        cancel_requested=bool(row["cancel_requested"]),
        source_crawl_id=row.get("source_crawl_id"),
        reused_pages=row.get("reused_pages", 0),
    )


def _page(row: RowMapping) -> PersistedPage:
    return PersistedPage(
        url=row["url"],
        depth=row["depth"],
        status=row["status"],
        job_id=row["job_id"],
        started_at=row["started_at"],
        error=row["error"],
        discovered_links=row["discovered_links"],
    )


class CrawlStore:
    """Persist traversal decisions independently of any API process or worker."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._schema_ready = False
        self._schema_lock = threading.Lock()

    def _ready(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            with self.store.engine.begin() as connection:
                # Serialize schema upgrades across independent API processes.
                # The former single-active-page index must disappear in the
                # same transaction as the remaining schema is made available.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                connection.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS crawl_runs ("
                    "crawl_id TEXT PRIMARY KEY, owner_key TEXT, config TEXT NOT NULL, "
                    "options TEXT NOT NULL, status TEXT NOT NULL, started_at TEXT NOT NULL, "
                    "finished_at TEXT, error TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0, "
                    "source_crawl_id TEXT, reused_pages INTEGER NOT NULL DEFAULT 0)"
                )
                columns = {
                    row[1] for row in connection.exec_driver_sql("PRAGMA table_info(crawl_runs)")
                }
                if "source_crawl_id" not in columns:
                    connection.exec_driver_sql(
                        "ALTER TABLE crawl_runs ADD COLUMN source_crawl_id TEXT"
                    )
                if "reused_pages" not in columns:
                    connection.exec_driver_sql(
                        "ALTER TABLE crawl_runs ADD COLUMN reused_pages INTEGER NOT NULL DEFAULT 0"
                    )
                page_schema = (
                    "CREATE TABLE IF NOT EXISTS crawl_pages ("
                    "crawl_id TEXT NOT NULL REFERENCES crawl_runs(crawl_id), "
                    "url TEXT NOT NULL, depth INTEGER NOT NULL, status TEXT NOT NULL, "
                    "job_id TEXT, started_at TEXT, error TEXT, "
                    "discovered_links INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(crawl_id,url), "
                    "UNIQUE(crawl_id,job_id))"
                )
                connection.exec_driver_sql(page_schema)
                legacy_unique = any(
                    index["unique"]
                    and [
                        row[0]
                        for row in connection.exec_driver_sql(
                            "SELECT name FROM pragma_index_info(?) ORDER BY seqno",
                            (index["name"],),
                        )
                    ]
                    == ["job_id"]
                    for index in connection.exec_driver_sql(
                        "PRAGMA index_list(crawl_pages)"
                    ).mappings()
                )
                if legacy_unique:
                    # SQLite cannot drop an inline UNIQUE constraint. Rebuild
                    # atomically, keeping every journal row and real child ID.
                    connection.exec_driver_sql(
                        "ALTER TABLE crawl_pages RENAME TO crawl_pages_before_resume"
                    )
                    connection.exec_driver_sql(page_schema)
                    connection.exec_driver_sql(
                        "INSERT INTO crawl_pages(crawl_id,url,depth,status,job_id,started_at,error,discovered_links) "
                        "SELECT crawl_id,url,depth,status,job_id,started_at,error,discovered_links "
                        "FROM crawl_pages_before_resume"
                    )
                    connection.exec_driver_sql("DROP TABLE crawl_pages_before_resume")
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS crawl_runs_active ON crawl_runs(status,started_at)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS crawl_runs_owner_started "
                    "ON crawl_runs(owner_key,started_at DESC,crawl_id)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS crawl_pages_frontier "
                    "ON crawl_pages(crawl_id,status,depth,url)"
                )
                connection.exec_driver_sql("DROP INDEX IF EXISTS crawl_one_active_page")
            self._schema_ready = True

    @staticmethod
    def _owned(connection: Connection, crawl_id: str, owner: str | None) -> PersistedCrawl | None:
        actor = current_owner()
        if actor is not None and actor != owner:
            return None
        row = (
            connection.exec_driver_sql(
                f"SELECT * FROM crawl_runs WHERE crawl_id=? AND owner_key IS ? AND {_CRAWL_GRANTED}",
                (crawl_id, owner),
            )
            .mappings()
            .first()
        )
        return _crawl(row) if row is not None else None

    @staticmethod
    def _admission_json(value: dict[str, Any]) -> bytes:
        """Bound and freeze stored admission inputs without reloading current policy."""
        if not isinstance(value, dict):
            raise ValueError("Crawl admission inputs must be JSON objects")
        try:
            encoded = bytearray()
            for part in json.JSONEncoder(
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).iterencode(value):
                if len(part) > CRAWL_ADMISSION_MAX_BYTES:
                    raise ValueError("Crawl admission input exceeds its limit")
                encoded.extend(part.encode("utf-8"))
                if len(encoded) > CRAWL_ADMISSION_MAX_BYTES:
                    raise ValueError("Crawl admission input exceeds its limit")
            payload = bytes(encoded)
            if json.loads(payload) != value:
                raise ValueError("Crawl admission input must contain only JSON values")
            return payload
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise ValueError("Crawl admission input must be bounded UTF-8 JSON") from None

    @classmethod
    def admission_configuration_digest(
        cls,
        config: dict[str, Any],
        options: dict[str, Any],
    ) -> str:
        if not isinstance(config, dict) or not isinstance(options, dict):
            raise ValueError("Crawl configuration must contain JSON objects")
        return hashlib.sha256(
            cls._admission_json({"config": config, "options": options})
        ).hexdigest()

    @classmethod
    def admission_target(
        cls,
        connection: Connection,
        *,
        crawl_id: str,
        owner: str | None,
    ) -> PersistedCrawl | None:
        """Authorize an intact receipt target without initializing crawl schema."""
        tables = connection.exec_driver_sql(
            "SELECT count(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('crawl_runs','crawl_pages')"
        ).scalar_one()
        if tables != 2:
            return None
        sizes = connection.exec_driver_sql(
            "SELECT typeof(config),typeof(options),length(CAST(config AS BLOB)),"
            "length(CAST(options AS BLOB)),status,started_at,finished_at,cancel_requested "
            "FROM crawl_runs WHERE crawl_id=? AND owner_key IS ?",
            (crawl_id, owner),
        ).first()
        if (
            sizes is None
            or sizes[0] != "text"
            or sizes[1] != "text"
            or type(sizes[2]) is not int
            or type(sizes[3]) is not int
            or sizes[2] + sizes[3] > CRAWL_ADMISSION_MAX_BYTES
            or sizes[4] not in {"pending", "running", "completed", "failed", "cancelled"}
            or type(sizes[7]) is not int
            or sizes[7] not in {0, 1}
            or (sizes[4] in {"completed", "failed", "cancelled"}) != (sizes[6] is not None)
        ):
            return None
        try:
            for stamp in (sizes[5], *(() if sizes[6] is None else (sizes[6],))):
                if not isinstance(stamp, str) or not 1 <= len(stamp) <= 64:
                    return None
                if datetime.fromisoformat(stamp).tzinfo is None:
                    return None
        except ValueError:
            return None
        crawl = cls._owned(connection, crawl_id, owner)
        if (
            crawl is None
            or not isinstance(crawl.config, dict)
            or not isinstance(crawl.options, dict)
            or not isinstance(crawl.config.get("seed_url"), str)
            or type(crawl.reused_pages) is not int
            or not 0 <= crawl.reused_pages <= 200
            or (crawl.source_crawl_id is None and crawl.reused_pages != 0)
            or (
                crawl.source_crawl_id is not None
                and (
                    not isinstance(crawl.source_crawl_id, str)
                    or not crawl.source_crawl_id
                    or crawl.source_crawl_id == crawl.crawl_id
                )
            )
        ):
            return None
        seed = connection.exec_driver_sql(
            "SELECT 1 FROM crawl_pages WHERE crawl_id=? AND url=? AND depth=0",
            (crawl_id, crawl.config["seed_url"]),
        ).first()
        return crawl if seed is not None else None

    @staticmethod
    def validate_search_scope(
        connection: Connection,
        crawl_id: str,
        *,
        owner: str | None,
    ) -> None:
        """Authorize a crawl within the caller's read snapshot, without schema writes."""
        tables = connection.exec_driver_sql(
            "SELECT count(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('crawl_runs','crawl_pages')"
        ).scalar_one()
        if tables != 2:
            raise CrawlNotFoundError("Crawl not found")
        owned = connection.exec_driver_sql(
            f"SELECT 1 FROM crawl_runs WHERE crawl_id=? AND owner_key IS ? AND {_CRAWL_GRANTED}",
            (crawl_id, owner),
        ).first()
        actor = current_owner()
        if owned is None or (actor is not None and actor != owner):
            raise CrawlNotFoundError("Crawl not found")

    @classmethod
    def search_predicate(
        cls,
        connection: Connection,
        crawl_id: str,
        *,
        owner: str | None,
    ) -> TextClause:
        """Select completed captures from reserved children, regardless of parent progress."""
        cls.validate_search_scope(connection, crawl_id, owner=owner)
        return text(
            "runs.status='DONE' AND runs.id IN ("
            "SELECT page.job_id FROM crawl_pages AS page "
            "JOIN crawl_runs AS parent ON parent.crawl_id=page.crawl_id "
            "WHERE page.crawl_id=:search_crawl_id "
            "AND parent.owner_key IS :search_crawl_owner)"
        ).bindparams(search_crawl_id=crawl_id, search_crawl_owner=owner)

    def create(
        self,
        *,
        crawl_id: str,
        owner: str | None,
        config: dict[str, Any],
        options: dict[str, Any],
        limit: int,
        admission: CaptureAdmission | None = None,
        admission_request: dict[str, Any] | None = None,
        local_ocr_backend: str | None = None,
    ) -> PersistedCrawl:
        from app.store import CaptureAdmissionGone, CaptureAdmissionRecord

        actor = current_owner()
        if actor is not None and actor != owner:
            raise CrawlNotFoundError("Crawl not found")
        owner_scope = None
        if admission is not None:
            owner_scope = self.store._capture_admission_scope(owner=owner, admission=admission)
            if admission.operation != "crawl" or admission_request is None:
                raise ValueError("Keyed crawl admission requires its public crawl request")
        elif admission_request is not None:
            raise ValueError("Crawl admission request requires its operation identity")
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if admission is not None and owner_scope is not None:
                receipt = self.store._capture_admission_in_session(
                    session,
                    owner=owner,
                    owner_scope=owner_scope,
                    admission=admission,
                )
                if receipt is not None:
                    original = self.admission_target(
                        connection, crawl_id=receipt.job_id, owner=owner
                    )
                    if original is None:
                        raise CaptureAdmissionGone("The original crawl is no longer available")
                    return original
                # Only genuinely new admission depends on the current caller's
                # prepared configuration. Replays use their persisted parent.
                if not isinstance(config, dict) or not isinstance(options, dict):
                    raise ValueError("Crawl configuration must contain JSON objects")
                expected_request = {
                    "url": config.get("seed_url"),
                    **{
                        key: config.get(key)
                        for key in (
                            "max_pages",
                            "max_depth",
                            "max_concurrency",
                            "domain_allowlist",
                            "respect_robots_txt",
                            "crawl_delay_ms",
                        )
                    },
                    "profile_id": options.get("profile_id"),
                    "ocr_policy": options.get("ocr_policy"),
                    "reuse_cache": options.get("reuse_cache", True),
                }
                priority = options.get("priority", "normal")
                expected_options = {"profile_id", "ocr_policy", "reuse_cache"}
                capture_mode = options.get("capture_mode", "screenshot")
                if capture_mode != "screenshot":
                    expected_options.add("capture_mode")
                    expected_request["capture_mode"] = capture_mode
                if "priority" in options:
                    expected_options.add("priority")
                if priority != "normal":
                    expected_request["priority"] = priority
                request_payload = self._admission_json(
                    {
                        "operation": "crawl",
                        "source_job_id": None,
                        "request": admission_request,
                    }
                )
                if (
                    admission_request != expected_request
                    or hashlib.sha256(request_payload).hexdigest() != admission.request_sha256
                    or set(options) != expected_options
                    or capture_mode not in ("auto", "pdf", "screenshot")
                    or priority not in {"critical", "high", "normal", "low"}
                ):
                    raise ValueError("Crawl configuration conflicts with its admission request")
                frozen = json.loads(self._admission_json({"config": config, "options": options}))
                config, options = frozen["config"], frozen["options"]
            # Keep the public request hash unchanged. The separate configuration
            # digest covers the actual options recovered for every future page.
            options = self.store._bind_child_ocr(options, local_ocr_backend)
            active = connection.exec_driver_sql(
                "SELECT count(*) FROM crawl_runs WHERE status IN ('pending','running') "
                f"AND {_CRAWL_GRANTED}"
            ).scalar_one()
            if active >= limit:
                raise CrawlCapacityError("Crawl queue unavailable, retry later")
            connection.exec_driver_sql(
                "INSERT INTO crawl_runs "
                "(crawl_id,owner_key,config,options,status,started_at) VALUES (?,?,?,?,?,?)",
                (
                    crawl_id,
                    owner,
                    self._admission_json(config).decode("utf-8")
                    if admission is not None
                    else json.dumps(config),
                    self._admission_json(options).decode("utf-8")
                    if admission is not None
                    else json.dumps(options),
                    "running",
                    _now(),
                ),
            )
            connection.exec_driver_sql(
                "INSERT INTO crawl_pages(crawl_id,url,depth,status) VALUES (?,?,0,'pending')",
                (crawl_id, config["seed_url"]),
            )
            if owner is not None:
                session.add(ResourceOwner(resource=f"crawl:{crawl_id}", owner_key=owner))
            if admission is not None and owner_scope is not None:
                receipt_payload = self.store._capture_admission_json(
                    {
                        "crawl_id": crawl_id,
                        "configuration_sha256": self.admission_configuration_digest(
                            config, options
                        ),
                    },
                    job_id=crawl_id,
                )
                session.add(
                    CaptureAdmissionRecord(
                        owner_scope=owner_scope,
                        key_sha256=admission.key_sha256,
                        owner_key=owner,
                        request_sha256=admission.request_sha256,
                        operation="crawl",
                        job_id=crawl_id,
                        result_json=receipt_payload,
                        result_size=len(receipt_payload),
                        result_sha256=hashlib.sha256(receipt_payload).hexdigest(),
                        created_at=datetime.now(timezone.utc),
                    )
                )
            # Raw SQL ownership reads cannot autoflush the ORM grant/receipt.
            session.flush()
            result = self._owned(connection, crawl_id, owner)
            assert result is not None
            session.commit()
            return result

    def get(self, crawl_id: str, *, owner: str | None) -> PersistedCrawl | None:
        with self.store.engine.connect() as connection:
            # A keyed replay already has durable identity; observing it must
            # not require the writer lock just to mark this instance ready.
            if (
                connection.exec_driver_sql(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='crawl_runs'",
                ).first()
                is None
            ):
                return None
            return self._owned(connection, crawl_id, owner)

    def resume(
        self,
        *,
        source_crawl_id: str,
        crawl_id: str,
        owner: str | None,
        max_pages: int | None,
        limit: int,
        admission: CaptureAdmission | None = None,
    ) -> PersistedCrawl:
        """Atomically create an independent continuation of a terminal journal.

        Reusing a child means retaining its original capture identity and files.
        Verification and frontier preparation are bounded, then a writer lock
        fences the final source/grant check and the new parent plus receipt.
        """
        actor = current_owner()
        if actor is not None and actor != owner:
            raise CrawlResumeError(404, "crawl_not_found", "Crawl not found.")
        if max_pages is not None and (type(max_pages) is not int or not 1 <= max_pages <= 200):
            raise ValueError("Continuation max_pages must be an integer between 1 and 200")
        owner_scope = None
        if admission is not None:
            owner_scope = self.store._capture_admission_scope(owner=owner, admission=admission)
            payload = self._admission_json(
                {
                    "operation": "crawl_resume",
                    "source_job_id": source_crawl_id,
                    "request": {"max_pages": max_pages},
                }
            )
            if (
                admission.operation != "crawl_resume"
                or hashlib.sha256(payload).hexdigest() != admission.request_sha256
            ):
                raise ValueError("Crawl continuation conflicts with its admission request")
            # A consumed key remains recoverable even if the source grant or
            # old files are later removed. Only the new target authorizes replay.
            receipt = self.store.fetch_capture_admission(owner=owner, admission=admission)
            if receipt is not None:
                from app.store import CaptureAdmissionGone

                original = self.get(receipt.job_id, owner=owner)
                if original is None:
                    raise CaptureAdmissionGone("The continued crawl is no longer available")
                return original
        if not _RESUME_SLOTS.acquire(blocking=False):
            raise CrawlCapacityError("Crawl continuation is busy, retry later")
        try:
            return self._resume_verified(
                source_crawl_id=source_crawl_id,
                crawl_id=crawl_id,
                owner=owner,
                max_pages=max_pages,
                limit=limit,
                admission=admission,
                owner_scope=owner_scope,
            )
        finally:
            _RESUME_SLOTS.release()

    def _resume_verified(
        self,
        *,
        source_crawl_id: str,
        crawl_id: str,
        owner: str | None,
        max_pages: int | None,
        limit: int,
        admission: CaptureAdmission | None,
        owner_scope: str | None,
    ) -> PersistedCrawl:
        from app.crawl_export import (
            MAX_EXPORT_BYTES,
            MAX_EXPORT_PAGES,
            MAX_METADATA_BYTES,
            CrawlExportError,
            _capture_row,
            _json,
            _read_file,
            _snapshot,
        )
        from app.crawler import CrawlConfig, CrawlOrchestrator
        from app.dom_links import source_identity
        from app.schemas import JobCreateRequest
        from app.store import CaptureAdmissionConflict, CaptureAdmissionGone, CaptureAdmissionRecord

        cancelled = threading.Event()
        try:
            source = _snapshot(self.store, source_crawl_id, owner, cancelled)
            config = CrawlConfig(**source.crawl.config)
            if (
                type(config.max_pages) is not int
                or not 1 <= config.max_pages <= 200
                or type(config.max_depth) is not int
                or not 0 <= config.max_depth <= 2
                or any(page.depth > config.max_depth for page in source.pages)
            ):
                raise ValueError("Invalid source crawl limits")
            target_limit = config.max_pages if max_pages is None else max_pages
            if target_limit < config.max_pages:
                raise CrawlResumeError(
                    409,
                    "crawl_budget_decreased",
                    "Continuation cannot decrease the original page budget.",
                )
            reused = len(source.records)
            if reused > config.max_pages:
                raise ValueError("Source capture count exceeds its budget")
            if reused >= target_limit:
                raise CrawlResumeError(
                    409,
                    "crawl_budget_exhausted",
                    "Increase max_pages above the number of successful pages to continue.",
                )
            pages = {page.url: page for page in source.pages}
            checks = []
            source_bytes = 0
            for page in source.pages:
                if page.status != "success":
                    continue
                assert page.job_id is not None
                capture, bindings = _capture_row(self.store, source.records[page.job_id], cancelled)
                checks.extend(bindings)
                manifest = None
                for path, root, bound, digest in bindings:
                    if digest is None:
                        continue
                    # Count bytes actually consumed, not a racing stat result.
                    # The final recheck binds these same bytes by their hash.
                    content = _read_file(
                        path, root, min(bound, MAX_EXPORT_BYTES - source_bytes), cancelled
                    )
                    if (
                        not isinstance(content, bytes)
                        or hashlib.sha256(content).hexdigest() != digest
                    ):
                        raise ValueError("Source changed")
                    source_bytes += len(content)
                    if path == bindings[0][0]:
                        manifest = _json(content)
                if page.depth >= config.max_depth:
                    continue
                if not isinstance(manifest, dict):
                    raise ValueError("Invalid source manifest")
                recorded_url = source_identity(page.url, manifest).get("document_url")
                base_url = (
                    recorded_url if isinstance(recorded_url, str) and recorded_url else page.url
                )
                links = CrawlOrchestrator._links_from_payload(capture["links"], base_url=base_url)
                for url in links:
                    if url in pages or not CrawlOrchestrator._should_crawl(
                        url, config, page.depth + 1
                    ):
                        continue
                    if len(pages) >= MAX_EXPORT_PAGES:
                        raise CrawlResumeError(
                            413,
                            "crawl_resume_too_large",
                            "Continuation frontier exceeds the 10,000 URL limit.",
                        )
                    pages[url] = PersistedPage(url, page.depth + 1, "pending", None, None, None, 0)
            if not any(
                page.status in {"failed", "cancelled", "pending"} for page in pages.values()
            ):
                raise CrawlResumeError(
                    409,
                    "crawl_no_unfinished_pages",
                    "This crawl has no unfinished pages to continue.",
                )
            try:
                # A continuation admits new work with the frozen options.
                # Retired policies refuse it; consumed receipts bypass this.
                JobCreateRequest(url=config.seed_url, **source.crawl.options)
            except (TypeError, ValueError) as exc:
                raise CrawlResumeError(
                    409,
                    "crawl_request_unavailable",
                    "The saved capture settings are no longer available; create a new crawl with current settings.",
                ) from exc
            metadata_bytes = sum(
                len(page.url.encode("utf-8"))
                + len((page.job_id or "").encode("utf-8"))
                + len((page.error or "").encode("utf-8"))
                for page in pages.values()
            )
            if metadata_bytes > MAX_METADATA_BYTES:
                raise CrawlResumeError(
                    413,
                    "crawl_resume_too_large",
                    "Continuation frontier metadata exceeds its limit.",
                )
            new_config = {**source.crawl.config, "max_pages": target_limit}
            config_json = self._admission_json(new_config).decode("utf-8")
            options_json = self._admission_json(source.crawl.options).decode("utf-8")
            self._ready()
            with self.store.session() as session:
                connection = session.connection()
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                if admission is not None and owner_scope is not None:
                    receipt = self.store._capture_admission_in_session(
                        session,
                        owner=owner,
                        owner_scope=owner_scope,
                        admission=admission,
                    )
                    if receipt is not None:
                        original = self.admission_target(
                            connection, crawl_id=receipt.job_id, owner=owner
                        )
                        if original is None:
                            raise CaptureAdmissionGone("The continued crawl is no longer available")
                        return original
                # This read uses another connection before any inserts. The
                # reserved writer lock prevents source/grant changes until commit.
                latest = _snapshot(self.store, source_crawl_id, owner, cancelled)
                if (latest.crawl, latest.pages, latest.identities) != (
                    source.crawl,
                    source.pages,
                    source.identities,
                ):
                    raise CrawlResumeError(
                        409,
                        "crawl_changed",
                        "The source crawl changed while preparing continuation; retry.",
                    )
                for path, root, bound, digest in checks:
                    if digest is None:
                        if os.path.lexists(path):
                            raise ValueError("Unpublished source appeared")
                    elif _read_file(path, root, bound, cancelled, digest_only=True) != digest:
                        raise ValueError("Source changed")
                active = connection.exec_driver_sql(
                    "SELECT count(*) FROM crawl_runs WHERE status IN ('pending','running') "
                    f"AND {_CRAWL_GRANTED}"
                ).scalar_one()
                if active >= limit:
                    raise CrawlCapacityError("Crawl queue unavailable, retry later")
                connection.exec_driver_sql(
                    "INSERT INTO crawl_runs(crawl_id,owner_key,config,options,status,started_at,source_crawl_id,reused_pages) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        crawl_id,
                        owner,
                        config_json,
                        options_json,
                        "running",
                        _now(),
                        source_crawl_id,
                        reused,
                    ),
                )
                connection.exec_driver_sql(
                    "INSERT INTO crawl_pages(crawl_id,url,depth,status,job_id,started_at,error,discovered_links) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    [
                        (
                            crawl_id,
                            page.url,
                            page.depth,
                            page.status if page.status in {"success", "skipped"} else "pending",
                            page.job_id if page.status in {"success", "skipped"} else None,
                            page.started_at if page.status in {"success", "skipped"} else None,
                            page.error if page.status in {"success", "skipped"} else None,
                            page.discovered_links if page.status in {"success", "skipped"} else 0,
                        )
                        for page in sorted(pages.values(), key=lambda item: (item.depth, item.url))
                    ],
                )
                if owner is not None:
                    session.add(ResourceOwner(resource=f"crawl:{crawl_id}", owner_key=owner))
                if admission is not None and owner_scope is not None:
                    payload = self.store._capture_admission_json(
                        {
                            "crawl_id": crawl_id,
                            "source_crawl_id": source_crawl_id,
                            "reused_pages": reused,
                            "configuration_sha256": self.admission_configuration_digest(
                                new_config, source.crawl.options
                            ),
                        },
                        job_id=crawl_id,
                    )
                    session.add(
                        CaptureAdmissionRecord(
                            owner_scope=owner_scope,
                            key_sha256=admission.key_sha256,
                            owner_key=owner,
                            request_sha256=admission.request_sha256,
                            operation="crawl_resume",
                            job_id=crawl_id,
                            result_json=payload,
                            result_size=len(payload),
                            result_sha256=hashlib.sha256(payload).hexdigest(),
                            created_at=datetime.now(timezone.utc),
                        )
                    )
                session.flush()
                result = self._owned(connection, crawl_id, owner)
                assert result is not None
                session.commit()
                return result
        except (CaptureAdmissionConflict, CaptureAdmissionGone):
            raise
        except CrawlExportError as exc:
            if exc.code == "crawl_not_complete":
                raise CrawlResumeError(
                    409,
                    "crawl_not_terminal",
                    "Wait for the source crawl to finish or stop it before continuing.",
                ) from exc
            raise CrawlResumeError(
                exc.status,
                exc.code,
                "The source crawl or a successful capture is unavailable, unverified, or changed.",
            ) from exc
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            raise CrawlResumeError(
                409,
                "crawl_source_invalid",
                "The saved crawl or its published source evidence is invalid or changed.",
            ) from exc

    def list_summaries(
        self,
        *,
        owner: str | None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Read a bounded owner catalog without loading each crawl's frontier."""
        if status is not None and status not in {
            "pending",
            "running",
            "completed",
            "failed",
            "cancelled",
        }:
            raise ValueError("Invalid crawl status")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Crawl catalog limit must be an integer between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise ValueError("Crawl catalog offset must be a nonnegative integer")
        filters = {"limit": str(limit), "offset": str(offset)}
        predicate = f"owner_key IS ? AND {_CRAWL_GRANTED}"
        parameters: tuple[Any, ...] = (owner,)
        if status is not None:
            filters["status"] = status
            predicate += " AND status=?"
            parameters += (status,)
        result: dict[str, Any] = {
            "items": [],
            "total": 0,
            "filtered": 0,
            "filters": filters,
        }
        actor = current_owner()
        if actor is not None and actor != owner:
            return result
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            # A cold read must not initialize tables, migrate indexes, or take
            # the writer lock when this database has never admitted a crawl.
            tables = connection.exec_driver_sql(
                "SELECT count(*) FROM sqlite_master WHERE type='table' "
                "AND name IN ('crawl_runs','crawl_pages')"
            ).scalar_one()
            if tables != 2:
                return result
            result["total"] = connection.exec_driver_sql(
                f"SELECT count(*) FROM crawl_runs WHERE {predicate}",
                parameters,
            ).scalar_one()
            if offset >= result["total"]:
                return result
            columns = {
                row[1] for row in connection.exec_driver_sql("PRAGMA table_info(crawl_runs)")
            }
            lineage = (
                "source_crawl_id,reused_pages"
                if {"source_crawl_id", "reused_pages"} <= columns
                else "NULL AS source_crawl_id,0 AS reused_pages"
            )
            rows = list(
                connection.exec_driver_sql(
                    f"SELECT crawl_id,config,status,started_at,finished_at,error,cancel_requested,{lineage} "
                    f"FROM crawl_runs WHERE {predicate} "
                    "ORDER BY started_at DESC,crawl_id ASC LIMIT ? OFFSET ?",
                    (*parameters, limit, offset),
                ).mappings()
            )
            if not rows:
                return result
            page_ids = tuple(row["crawl_id"] for row in rows)
            placeholders = ",".join("?" for _ in page_ids)
            counts = {
                row["crawl_id"]: row
                for row in connection.exec_driver_sql(
                    "SELECT crawl_id, "
                    "sum(status NOT IN ('pending','skipped')) AS visited, "
                    "sum(status='success') AS completed, sum(status='failed') AS failed, "
                    "sum(status='active') AS active, sum(status='pending') AS pending "
                    f"FROM crawl_pages WHERE crawl_id IN ({placeholders}) GROUP BY crawl_id",
                    page_ids,
                ).mappings()
            }
        items = []
        for row in rows:
            config = json.loads(row["config"])
            page_counts = counts.get(row["crawl_id"], {})
            items.append(
                {
                    "crawl_id": row["crawl_id"],
                    "seed_url": config["seed_url"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "error": row["error"],
                    "cancel_requested": bool(row["cancel_requested"]),
                    "source_crawl_id": row["source_crawl_id"],
                    "reused_pages": row["reused_pages"],
                    "max_pages": config["max_pages"],
                    "max_depth": config["max_depth"],
                    "max_concurrency": config.get("max_concurrency", 1),
                    **{
                        key: int(page_counts.get(key, 0))
                        for key in (
                            "visited",
                            "completed",
                            "failed",
                            "active",
                            "pending",
                        )
                    },
                }
            )
        result.update(items=items, filtered=len(items))
        return result

    def recoverable(self, *, limit: int) -> list[PersistedCrawl]:
        """Service-only scan; each resumed traversal adopts its persisted owner."""
        self._ready()
        predicate = f"status IN ('pending','running') AND {_CRAWL_GRANTED}"
        parameters: tuple[Any, ...] = ()
        actor = current_owner()
        if actor is not None:
            predicate += " AND owner_key IS ?"
            parameters = (actor,)
        with self.store.engine.connect() as connection:
            rows = connection.exec_driver_sql(
                f"SELECT * FROM crawl_runs WHERE {predicate} ORDER BY started_at,crawl_id LIMIT ?",
                (*parameters, limit),
            ).mappings()
            return [_crawl(row) for row in rows]

    def next_page(self, crawl_id: str, *, owner: str | None) -> PersistedPage | None:
        self._ready()
        with self.store.engine.connect() as connection:
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None or crawl.status not in {"pending", "running"}:
                return None
            row = (
                connection.exec_driver_sql(
                    "SELECT * FROM crawl_pages WHERE crawl_id=? AND status IN ('active','pending') "
                    "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,depth,url LIMIT 1",
                    (crawl_id,),
                )
                .mappings()
                .first()
            )
            if (
                row is not None
                and row["status"] == "pending"
                and (crawl.cancel_requested or crawl.error is not None)
            ):
                return None
            return _page(row) if row is not None else None

    def active_pages(self, crawl_id: str, *, owner: str | None) -> list[PersistedPage]:
        """Recover every admitted child without allocating another identity."""
        self._ready()
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            if self._owned(connection, crawl_id, owner) is None:
                return []
            rows = list(
                connection.exec_driver_sql(
                    "SELECT * FROM crawl_pages WHERE crawl_id=? AND status='active' "
                    "ORDER BY depth,url LIMIT 17",
                    (crawl_id,),
                ).mappings()
            )
            if len(rows) > 16:
                raise ValueError("Persisted crawl exceeds its maximum active-page limit")
            return [_page(row) for row in rows]

    def pending_pages(
        self, crawl_id: str, *, owner: str | None, limit: int = 1
    ) -> list[PersistedPage]:
        """Read a bounded frontier at the earliest unfinished breadth-first level."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 16:
            raise ValueError("Crawl frontier limit must be between 1 and 16")
        self._ready()
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            crawl = self._owned(connection, crawl_id, owner)
            if (
                crawl is None
                or crawl.cancel_requested
                or crawl.error is not None
                or crawl.status not in {"pending", "running"}
            ):
                return []
            rows = connection.exec_driver_sql(
                "SELECT * FROM crawl_pages WHERE crawl_id=? AND status='pending' "
                "AND depth=(SELECT min(depth) FROM crawl_pages "
                "WHERE crawl_id=? AND status IN ('active','pending')) "
                "ORDER BY url LIMIT ?",
                (crawl_id, crawl_id, limit),
            ).mappings()
            return [_page(row) for row in rows]

    def activate_page(self, crawl_id: str, url: str, *, owner: str | None) -> PersistedPage | None:
        """Commit the child identity before any capture admission can begin."""
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            crawl = self._owned(connection, crawl_id, owner)
            if (
                crawl is None
                or crawl.cancel_requested
                or crawl.error is not None
                or crawl.status not in {"pending", "running"}
            ):
                return None
            row = (
                connection.exec_driver_sql(
                    "SELECT * FROM crawl_pages WHERE crawl_id=? AND url=?",
                    (crawl_id, url),
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if row["status"] == "active":
                return _page(row)
            if row["status"] != "pending":
                return None
            max_concurrency = crawl.config.get("max_concurrency", 1)
            if (
                isinstance(max_concurrency, bool)
                or not isinstance(max_concurrency, int)
                or not 1 <= max_concurrency <= 16
            ):
                raise ValueError("Crawl concurrency must be between 1 and 16")
            active = connection.exec_driver_sql(
                "SELECT count(*) FROM crawl_pages WHERE crawl_id=? AND status='active'",
                (crawl_id,),
            ).scalar_one()
            if active >= max_concurrency:
                return None
            earliest_depth = connection.exec_driver_sql(
                "SELECT min(depth) FROM crawl_pages "
                "WHERE crawl_id=? AND status IN ('active','pending')",
                (crawl_id,),
            ).scalar_one()
            if row["depth"] != earliest_depth:
                return None
            visited = connection.exec_driver_sql(
                "SELECT count(*) FROM crawl_pages WHERE crawl_id=? "
                "AND status NOT IN ('pending','skipped')",
                (crawl_id,),
            ).scalar_one()
            if visited >= int(crawl.config["max_pages"]):
                return None
            started_at = _now()
            delay_ms = int(crawl.config.get("crawl_delay_ms", 0))
            if delay_ms > 0:
                last_started_at = connection.exec_driver_sql(
                    "SELECT max(started_at) FROM crawl_pages WHERE crawl_id=?",
                    (crawl_id,),
                ).scalar_one()
                if last_started_at is not None:
                    elapsed_ms = (
                        datetime.fromisoformat(started_at) - datetime.fromisoformat(last_started_at)
                    ).total_seconds() * 1000
                    if elapsed_ms < delay_ms:
                        return None
            child_id = uuid4().hex
            connection.exec_driver_sql(
                "UPDATE crawl_pages SET status='active',job_id=?,started_at=? "
                "WHERE crawl_id=? AND url=?",
                (child_id, started_at, crawl_id, url),
            )
            session.commit()
            return PersistedPage(url, row["depth"], "active", child_id, started_at, None, 0)

    def skip_page(self, crawl_id: str, url: str, *, owner: str | None) -> None:
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is not None and crawl.status in {"pending", "running"}:
                connection.exec_driver_sql(
                    "UPDATE crawl_pages SET status='skipped' "
                    "WHERE crawl_id=? AND url=? AND status='pending'",
                    (crawl_id, url),
                )
                session.commit()

    def complete_page(
        self,
        crawl_id: str,
        page: PersistedPage,
        *,
        owner: str | None,
        status: str,
        error: str | None = None,
        discovered_links: int = 0,
        frontier: list[str] | None = None,
    ) -> None:
        """A page outcome and its newly discovered URLs become visible together."""
        if status not in {"success", "failed", "cancelled"}:
            raise ValueError("Invalid crawl page outcome")
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None:
                raise KeyError(crawl_id)
            row = (
                connection.exec_driver_sql(
                    "SELECT * FROM crawl_pages WHERE crawl_id=? AND url=?",
                    (crawl_id, page.url),
                )
                .mappings()
                .first()
            )
            if row is None or row["job_id"] != page.job_id:
                raise ValueError("Crawl child identity changed")
            if row["status"] != "active":
                # A replacement process may observe an already committed page.
                return
            connection.exec_driver_sql(
                "UPDATE crawl_pages SET status=?,error=?,discovered_links=? "
                "WHERE crawl_id=? AND url=?",
                (status, error, discovered_links, crawl_id, page.url),
            )
            if (
                status == "success"
                and not crawl.cancel_requested
                and crawl.error is None
                and crawl.status in {"pending", "running"}
                and page.depth < int(crawl.config["max_depth"])
            ):
                for url in dict.fromkeys(frontier or []):
                    connection.exec_driver_sql(
                        "INSERT OR IGNORE INTO crawl_pages(crawl_id,url,depth,status) "
                        "VALUES (?,?,?,'pending')",
                        (crawl_id, url, page.depth + 1),
                    )
            session.commit()

    def finish_if_idle(self, crawl_id: str, *, owner: str | None) -> bool:
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None or crawl.status not in {"pending", "running"}:
                return True
            counts = {
                str(row[0]): int(row[1])
                for row in connection.exec_driver_sql(
                    "SELECT status,count(*) FROM crawl_pages WHERE crawl_id=? GROUP BY status",
                    (crawl_id,),
                )
            }
            if counts.get("active", 0):
                return False
            visited = sum(
                count for state, count in counts.items() if state not in {"pending", "skipped"}
            )
            if crawl.error is not None:
                status = "failed"
            elif crawl.cancel_requested:
                status = "cancelled"
            elif counts.get("pending", 0) and visited < int(crawl.config["max_pages"]):
                return False
            else:
                status = "completed"
            connection.exec_driver_sql(
                "UPDATE crawl_runs SET status=?,finished_at=? WHERE crawl_id=?",
                (status, _now(), crawl_id),
            )
            session.commit()
            return True

    def request_cancel(self, crawl_id: str, *, owner: str | None) -> bool:
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None or crawl.status not in {"pending", "running"}:
                return False
            connection.exec_driver_sql(
                "UPDATE crawl_runs SET cancel_requested=1 WHERE crawl_id=?",
                (crawl_id,),
            )
            active = connection.exec_driver_sql(
                "SELECT 1 FROM crawl_pages WHERE crawl_id=? AND status='active' LIMIT 1",
                (crawl_id,),
            ).first()
            if active is None:
                connection.exec_driver_sql(
                    "UPDATE crawl_runs SET status=?,finished_at=? WHERE crawl_id=?",
                    ("failed" if crawl.error is not None else "cancelled", _now(), crawl_id),
                )
            session.commit()
            return True

    def request_failure(
        self,
        crawl_id: str,
        *,
        owner: str | None,
        error: str,
        page: PersistedPage | None = None,
    ) -> None:
        """Stop admission durably, retaining active children until they are drained."""
        from app.store import CaptureDispatch, RunRecord

        if not error:
            raise ValueError("A permanent crawl failure requires a reason")
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None or crawl.status not in {"pending", "running"}:
                return
            if crawl.cancel_requested and crawl.error is None:
                return  # The first persisted parent intent determines its outcome.
            if page is not None and crawl.error is None:
                row = (
                    connection.exec_driver_sql(
                        "SELECT * FROM crawl_pages WHERE crawl_id=? AND url=?",
                        (crawl_id, page.url),
                    )
                    .mappings()
                    .first()
                )
                if row is None or row["status"] != "active" or row["job_id"] != page.job_id:
                    return
                child = session.get(RunRecord, page.job_id) if page.job_id else None
                grant = session.get(ResourceOwner, f"job:{page.job_id}") if page.job_id else None
                dispatch = session.get(CaptureDispatch, page.job_id) if page.job_id else None
                if (
                    child is not None
                    and child.status in {"DONE", "FAILED", "CANCELLED"}
                    and child.owner_key == owner
                    and (dispatch is None or isinstance(dispatch.request, dict))
                    and (
                        grant is None
                        and owner is None
                        or grant is not None
                        and grant.owner_key == owner
                    )
                    and matches_crawl_child(
                        crawl,
                        page,
                        url=child.url,
                        profile_id=child.profile_id,
                        request=dispatch.request if dispatch is not None else None,
                    )
                ):
                    # A matching child's terminal commit can beat stale admission
                    # validation. An unrelated completed sibling cannot do so.
                    return
            connection.exec_driver_sql(
                "UPDATE crawl_runs SET error=COALESCE(error,?) WHERE crawl_id=?",
                (error, crawl_id),
            )
            active = connection.exec_driver_sql(
                "SELECT 1 FROM crawl_pages WHERE crawl_id=? AND status='active' LIMIT 1",
                (crawl_id,),
            ).first()
            if active is None:
                connection.exec_driver_sql(
                    "UPDATE crawl_runs SET status='failed',finished_at=? WHERE crawl_id=?",
                    (_now(), crawl_id),
                )
            session.commit()

    def snapshot(self, crawl_id: str, *, owner: str | None) -> dict[str, Any] | None:
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            tables = connection.exec_driver_sql(
                "SELECT count(*) FROM sqlite_master WHERE type='table' "
                "AND name IN ('crawl_runs','crawl_pages')"
            ).scalar_one()
            if tables != 2:
                return None
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None:
                return None
            rows = [
                _page(row)
                for row in connection.exec_driver_sql(
                    "SELECT * FROM crawl_pages WHERE crawl_id=? ORDER BY depth,url",
                    (crawl_id,),
                ).mappings()
            ]
        attempted = [page for page in rows if page.status not in {"pending", "skipped"}]
        pending = [page.url for page in rows if page.status == "pending"]
        return {
            "crawl_id": crawl.crawl_id,
            "seed_url": crawl.config["seed_url"],
            "status": crawl.status,
            "started_at": crawl.started_at,
            "finished_at": crawl.finished_at,
            "error": crawl.error,
            "cancel_requested": crawl.cancel_requested,
            "source_crawl_id": crawl.source_crawl_id,
            "reused_pages": crawl.reused_pages,
            "max_pages": crawl.config["max_pages"],
            "max_depth": crawl.config["max_depth"],
            "max_concurrency": crawl.config.get("max_concurrency", 1),
            "visited": len(attempted),
            "discovered": len(attempted) + len(pending),
            "completed": sum(page.status == "success" for page in attempted),
            "failed": sum(page.status == "failed" for page in attempted),
            "active": sum(page.status == "active" for page in attempted),
            "pending": len(pending),
            "queued_urls": pending,
            "results": [
                {
                    "url": page.url,
                    "status": "pending" if page.status == "active" else page.status,
                    "job_id": page.job_id,
                    "error": page.error,
                    "depth": page.depth,
                    "discovered_links": page.discovered_links,
                }
                for page in attempted
            ],
        }
