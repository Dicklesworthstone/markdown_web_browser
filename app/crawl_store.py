"""Transactional crawl frontiers, results and cancellation in the run database."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import text

from app.auth import ResourceOwner
from app.cache import normalize_capture_url

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, RowMapping
    from sqlalchemy.sql.elements import TextClause
    from app.store import Store


class CrawlCapacityError(RuntimeError):
    """The shared crawl admission limit has been reached."""


class CrawlNotFoundError(LookupError):
    """The requested crawl is absent or unavailable to this owner."""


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
    if not isinstance(crawl.options, dict) or (request is not None and not isinstance(request, dict)):
        return False
    expected_url = normalize_capture_url(page.url)
    if (normalize_capture_url(url), profile_id) != (expected_url, crawl.options.get("profile_id")):
        return False
    if request is None:
        return True
    if not isinstance(request.get("url"), str) or normalize_capture_url(request["url"]) != expected_url:
        return False
    return all(
        request.get(key) == value
        for key, value in crawl.options.items()
        if value is not None and key not in {"url", "reuse_cache", "tags"}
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
                    "finished_at TEXT, error TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0)"
                )
                connection.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS crawl_pages ("
                    "crawl_id TEXT NOT NULL REFERENCES crawl_runs(crawl_id), "
                    "url TEXT NOT NULL, depth INTEGER NOT NULL, status TEXT NOT NULL, "
                    "job_id TEXT UNIQUE, started_at TEXT, error TEXT, "
                    "discovered_links INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(crawl_id,url))"
                )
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
        row = connection.exec_driver_sql(
            "SELECT * FROM crawl_runs WHERE crawl_id=? AND owner_key IS ?",
            (crawl_id, owner),
        ).mappings().first()
        return _crawl(row) if row is not None else None

    @staticmethod
    def validate_search_scope(
        connection: Connection, crawl_id: str, *, owner: str | None,
    ) -> None:
        """Authorize a crawl within the caller's read snapshot, without schema writes."""
        tables = connection.exec_driver_sql(
            "SELECT count(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('crawl_runs','crawl_pages')"
        ).scalar_one()
        if tables != 2:
            raise CrawlNotFoundError("Crawl not found")
        owned = connection.exec_driver_sql(
            "SELECT 1 FROM crawl_runs WHERE crawl_id=? AND owner_key IS ?",
            (crawl_id, owner),
        ).first()
        if owned is None:
            raise CrawlNotFoundError("Crawl not found")

    @classmethod
    def search_predicate(
        cls, connection: Connection, crawl_id: str, *, owner: str | None,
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
    ) -> PersistedCrawl:
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            active = connection.exec_driver_sql(
                "SELECT count(*) FROM crawl_runs WHERE status IN ('pending','running')"
            ).scalar_one()
            if active >= limit:
                raise CrawlCapacityError("Crawl queue unavailable, retry later")
            connection.exec_driver_sql(
                "INSERT INTO crawl_runs "
                "(crawl_id,owner_key,config,options,status,started_at) VALUES (?,?,?,?,?,?)",
                (crawl_id, owner, json.dumps(config), json.dumps(options), "running", _now()),
            )
            connection.exec_driver_sql(
                "INSERT INTO crawl_pages(crawl_id,url,depth,status) VALUES (?,?,0,'pending')",
                (crawl_id, config["seed_url"]),
            )
            if owner is not None:
                session.add(ResourceOwner(resource=f"crawl:{crawl_id}", owner_key=owner))
            result = self._owned(connection, crawl_id, owner)
            assert result is not None
            session.commit()
            return result

    def get(self, crawl_id: str, *, owner: str | None) -> PersistedCrawl | None:
        self._ready()
        with self.store.engine.connect() as connection:
            return self._owned(connection, crawl_id, owner)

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
            "pending", "running", "completed", "failed", "cancelled",
        }:
            raise ValueError("Invalid crawl status")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Crawl catalog limit must be an integer between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise ValueError("Crawl catalog offset must be a nonnegative integer")
        filters = {"limit": str(limit), "offset": str(offset)}
        predicate = "owner_key IS ?"
        parameters: tuple[Any, ...] = (owner,)
        if status is not None:
            filters["status"] = status
            predicate += " AND status=?"
            parameters += (status,)
        result: dict[str, Any] = {
            "items": [], "total": 0, "filtered": 0, "filters": filters,
        }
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
                f"SELECT count(*) FROM crawl_runs WHERE {predicate}", parameters,
            ).scalar_one()
            if offset >= result["total"]:
                return result
            rows = list(connection.exec_driver_sql(
                "SELECT crawl_id,config,status,started_at,finished_at,error,cancel_requested "
                f"FROM crawl_runs WHERE {predicate} "
                "ORDER BY started_at DESC,crawl_id ASC LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).mappings())
            if not rows:
                return result
            page_ids = tuple(row["crawl_id"] for row in rows)
            placeholders = ",".join("?" for _ in page_ids)
            counts = {
                row["crawl_id"]: row for row in connection.exec_driver_sql(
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
            items.append({
                "crawl_id": row["crawl_id"],
                "seed_url": config["seed_url"],
                "status": row["status"],
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "error": row["error"],
                "cancel_requested": bool(row["cancel_requested"]),
                "max_pages": config["max_pages"],
                "max_depth": config["max_depth"],
                "max_concurrency": config.get("max_concurrency", 1),
                **{key: int(page_counts.get(key, 0)) for key in (
                    "visited", "completed", "failed", "active", "pending",
                )},
            })
        result.update(items=items, filtered=len(items))
        return result

    def recoverable(self, *, limit: int) -> list[PersistedCrawl]:
        """Service-only scan; each resumed traversal adopts its persisted owner."""
        self._ready()
        with self.store.engine.connect() as connection:
            rows = connection.exec_driver_sql(
                "SELECT * FROM crawl_runs WHERE status IN ('pending','running') "
                "ORDER BY started_at,crawl_id LIMIT ?", (limit,),
            ).mappings()
            return [_crawl(row) for row in rows]

    def next_page(self, crawl_id: str, *, owner: str | None) -> PersistedPage | None:
        self._ready()
        with self.store.engine.connect() as connection:
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None or crawl.status not in {"pending", "running"}:
                return None
            row = connection.exec_driver_sql(
                "SELECT * FROM crawl_pages WHERE crawl_id=? AND status IN ('active','pending') "
                "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,depth,url LIMIT 1",
                (crawl_id,),
            ).mappings().first()
            if row is not None and row["status"] == "pending" and (
                crawl.cancel_requested or crawl.error is not None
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
            rows = list(connection.exec_driver_sql(
                "SELECT * FROM crawl_pages WHERE crawl_id=? AND status='active' "
                "ORDER BY depth,url LIMIT 17", (crawl_id,),
            ).mappings())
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
                crawl is None or crawl.cancel_requested or crawl.error is not None
                or crawl.status not in {"pending", "running"}
            ):
                return []
            rows = connection.exec_driver_sql(
                "SELECT * FROM crawl_pages WHERE crawl_id=? AND status='pending' "
                "AND depth=(SELECT min(depth) FROM crawl_pages "
                "WHERE crawl_id=? AND status IN ('active','pending')) "
                "ORDER BY url LIMIT ?", (crawl_id, crawl_id, limit),
            ).mappings()
            return [_page(row) for row in rows]

    def activate_page(
        self, crawl_id: str, url: str, *, owner: str | None
    ) -> PersistedPage | None:
        """Commit the child identity before any capture admission can begin."""
        self._ready()
        with self.store.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            crawl = self._owned(connection, crawl_id, owner)
            if (
                crawl is None or crawl.cancel_requested or crawl.error is not None
                or crawl.status not in {"pending", "running"}
            ):
                return None
            row = connection.exec_driver_sql(
                "SELECT * FROM crawl_pages WHERE crawl_id=? AND url=?", (crawl_id, url),
            ).mappings().first()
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
                "WHERE crawl_id=? AND status IN ('active','pending')", (crawl_id,),
            ).scalar_one()
            if row["depth"] != earliest_depth:
                return None
            visited = connection.exec_driver_sql(
                "SELECT count(*) FROM crawl_pages WHERE crawl_id=? "
                "AND status NOT IN ('pending','skipped')", (crawl_id,),
            ).scalar_one()
            if visited >= int(crawl.config["max_pages"]):
                return None
            started_at = _now()
            delay_ms = int(crawl.config.get("crawl_delay_ms", 0))
            if delay_ms > 0:
                last_started_at = connection.exec_driver_sql(
                    "SELECT max(started_at) FROM crawl_pages WHERE crawl_id=?", (crawl_id,),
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
                    "WHERE crawl_id=? AND url=? AND status='pending'", (crawl_id, url),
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
            row = connection.exec_driver_sql(
                "SELECT * FROM crawl_pages WHERE crawl_id=? AND url=?", (crawl_id, page.url),
            ).mappings().first()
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
                        "VALUES (?,?,?,'pending')", (crawl_id, url, page.depth + 1),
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
                str(row[0]): int(row[1]) for row in connection.exec_driver_sql(
                    "SELECT status,count(*) FROM crawl_pages WHERE crawl_id=? GROUP BY status",
                    (crawl_id,),
                )
            }
            if counts.get("active", 0):
                return False
            visited = sum(count for state, count in counts.items() if state not in {"pending", "skipped"})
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
                "UPDATE crawl_runs SET cancel_requested=1 WHERE crawl_id=?", (crawl_id,),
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
                row = connection.exec_driver_sql(
                    "SELECT * FROM crawl_pages WHERE crawl_id=? AND url=?", (crawl_id, page.url),
                ).mappings().first()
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
                        grant is None and owner is None
                        or grant is not None and grant.owner_key == owner
                    )
                    and matches_crawl_child(
                        crawl, page, url=child.url, profile_id=child.profile_id,
                        request=dispatch.request if dispatch is not None else None,
                    )
                ):
                    # A matching child's terminal commit can beat stale admission
                    # validation. An unrelated completed sibling cannot do so.
                    return
            connection.exec_driver_sql(
                "UPDATE crawl_runs SET error=COALESCE(error,?) WHERE crawl_id=?", (error, crawl_id),
            )
            active = connection.exec_driver_sql(
                "SELECT 1 FROM crawl_pages WHERE crawl_id=? AND status='active' LIMIT 1", (crawl_id,),
            ).first()
            if active is None:
                connection.exec_driver_sql(
                    "UPDATE crawl_runs SET status='failed',finished_at=? WHERE crawl_id=?",
                    (_now(), crawl_id),
                )
            session.commit()

    def snapshot(self, crawl_id: str, *, owner: str | None) -> dict[str, Any] | None:
        self._ready()
        with self.store.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            crawl = self._owned(connection, crawl_id, owner)
            if crawl is None:
                return None
            rows = [
                _page(row) for row in connection.exec_driver_sql(
                    "SELECT * FROM crawl_pages WHERE crawl_id=? ORDER BY depth,url", (crawl_id,),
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
