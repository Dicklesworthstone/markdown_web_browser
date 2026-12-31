"""Persistence helpers for artifacts, manifests, and sqlite-vec metadata."""

from __future__ import annotations

import asyncio
import bisect
from concurrent.futures import CancelledError
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
from enum import Enum
from pathlib import Path, PurePosixPath
import tempfile
from uuid import UUID, uuid4, uuid5
import tarfile
import threading
import time
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    BinaryIO,
    Callable,
    Generator,
    Iterable,
    Mapping,
    Sequence,
    cast,
)

import aiosqlite
import sqlite_vec
import zstandard as zstd
from sqlalchemy import (
    Column,
    LargeBinary,
    String,
    UniqueConstraint,
    and_,
    event,
    func,
    literal,
    or_,
    text,
    update,
)
from sqlalchemy.dialects.sqlite import JSON as SQLITE_JSON
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import Field, Session, SQLModel, col, create_engine, select
from sqlmodel.sql.expression import SelectOfScalar

from app import config_root
from app.cache import normalize_capture_url
from app.tiler import TileSlice

if TYPE_CHECKING:
    from app.capture import CaptureResult
    from app.citations import _SourceEvidence
    from app.embeddings import SectionEmbedding
    from app.retrieval import IndexWriteSource

LOGGER = logging.getLogger(__name__)

try:  # pragma: no cover - imported for typing/runtime parity
    from app.warning_log import summarize_seam_markers
except ImportError:  # pragma: no cover - typing fallback

    def summarize_seam_markers(
        markers: Any,
        *,
        events: Any = None,
        sample_limit: int = 3,
    ) -> dict[str, Any] | None:
        return None


from .embeddings import EmbeddingMatch, search_embeddings  # noqa: E402
from .settings import load_config  # noqa: E402

# Import models so they're registered with SQLModel.metadata
from app.auth import APIKey, ResourceOwner, current_owner  # noqa: E402, F401
from app.rate_limit import RateLimitBucket  # noqa: E402, F401 - table registration

DEFAULT_JOB_STATE = "BROWSER_STARTING"
SOURCE_IDENTITY_CHANGED = (
    "Capture source checkpoint request identity changed: the server's settings or the saved login"
    " are not those this page was captured with. Submit the page again."
)

# Provisional OCR text has its own bounded read contract. It is never a result
# artifact and must not be used for exports, retrieval, citations, or cache hits.
PREVIEW_TILE_LIMIT = 64
PREVIEW_TILE_BYTES = 8192
OCR_TILE_CHECKPOINT_MAX_BYTES = 20 * 1024 * 1024
CAPTURE_ADMISSION_RESULT_MAX_BYTES = 64 * 1024
CAPTURE_MANIFEST_MAX_BYTES = 4 * 1024 * 1024
BATCH_REQUEST_MAX_BYTES = 1024 * 1024
BATCH_MEMBER_LIMIT = 200
BATCH_ERROR_MAX_CHARS = 512

# Outstanding deliveries are bounded independently of the retained delivery
# receipts. Overflow is a durable, inspectable failure, never a hidden drop.
WEBHOOK_BACKLOG_LIMIT = 1024
WEBHOOK_REGISTRATIONS_PER_JOB = 32
WEBHOOK_MAX_ATTEMPTS = 5
WEBHOOK_DELIVERY_SLOTS = 4
BUNDLE_SOURCE_FINGERPRINT_HEADER = "mdwb.source-fingerprint.v1"
BUNDLE_TILE_MODE_HEADER = "mdwb.tile-mode.v1"
TILE_MANIFEST = "tiles.manifest.jsonl"
MAX_BUNDLE_IMPORT_BYTES = 128 * 1024 * 1024
MAX_BUNDLE_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_BUNDLE_METADATA_BYTES = 4 * 1024 * 1024
MAX_BUNDLE_TILE_BYTES = 64 * 1024 * 1024
MAX_BUNDLE_MEMBERS = 8192


class BundleLimitError(ValueError):
    """An archive exceeds the bounded import contract."""


class _BundleReadLimit:
    """Account for archive headers and padding, not just visible file payloads."""

    def __init__(self, stream: Any, *, limit: int, cancelled: threading.Event | None) -> None:
        self.stream, self.limit, self.cancelled = stream, limit, cancelled
        self.consumed = 0

    def read(self, size: int = -1) -> bytes:
        if self.cancelled is not None and self.cancelled.is_set():
            raise CancelledError("Bundle import cancelled")
        amount = self.limit - self.consumed + 1
        payload = self.stream.read(min(size, amount) if size >= 0 else amount)
        self.consumed += len(payload)
        if self.consumed > self.limit:
            raise BundleLimitError("Expanded archive exceeds the 256 MiB import limit")
        return payload


class _BundleTarInfo(tarfile.TarInfo):
    """Bound extension headers before tarfile materializes their metadata."""

    def _proc_member(self, archive: tarfile.TarFile):
        count = getattr(archive, "_mdwb_import_headers", 0) + 1
        if count > MAX_BUNDLE_MEMBERS:
            raise BundleLimitError("Archive exceeds the 8192-header import limit")
        setattr(archive, "_mdwb_import_headers", count)
        return getattr(super(), "_proc_member")(archive)

    def _proc_pax(self, archive: tarfile.TarFile):
        if self.size > MAX_BUNDLE_METADATA_BYTES:
            raise BundleLimitError("Archive extension header exceeds the 4 MiB metadata limit")
        return getattr(super(), "_proc_pax")(archive)

    def _proc_gnulong(self, archive: tarfile.TarFile):
        if self.size > MAX_BUNDLE_METADATA_BYTES:
            raise BundleLimitError("Archive extension header exceeds the 4 MiB metadata limit")
        return getattr(super(), "_proc_gnulong")(archive)


_TIMESTAMP_FORMAT = "%Y-%m-%d_%H%M%S"
_SLUG_PATTERN = re.compile(r"[^a-z0-9]+")


type _SearchRank = tuple[float, int, str, str, int]
type _HitGroup = tuple[str, str, str, int]


MAX_SEARCH_WINDOW = 2000


class SearchCursorError(ValueError):
    """An invalid continuation or a changed search snapshot."""

    def __init__(self, *, stale: bool = False) -> None:
        self.stale = stale
        super().__init__(
            "Search sources or rankings changed. Restart the search without a cursor."
            if stale
            else "Invalid search cursor for this owner, query, filters or ranking options."
        )


class SearchPage:
    """Stateless pagination over a freshly authorized, fully rescanned search.

    The cursor is a consistency check, never a grant. Nothing from it chooses
    the scope or the model. Offsets are bounded even for fabricated inputs.
    """

    def __init__(
        self,
        *,
        owner: str | None,
        scope: Mapping[str, Any],
        cursor: str | None,
    ) -> None:
        self.offset = 0
        self._expected: str | None = None
        self._scope = hashlib.sha256(
            json.dumps([owner, scope], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        self._snapshot = hashlib.sha256()
        if cursor is None:
            return
        match = re.fullmatch(r"s1\.([1-9][0-9]{0,3})\.([0-9a-f]{64})\.([0-9a-f]{64})", cursor)
        if not match:
            raise SearchCursorError()
        self.offset = int(match[1])
        self._expected = match[2]
        # Hybrid results can contain the union of two independent rank windows.
        if self.offset >= MAX_SEARCH_WINDOW * 2 or self._token(self.offset, match[2]) != cursor:
            raise SearchCursorError()

    def _token(self, offset: int, snapshot: str) -> str:
        binding = hashlib.sha256(f"{self._scope}:{offset}:{snapshot}".encode()).hexdigest()
        return f"s1.{offset}.{snapshot}.{binding}"

    def observe(self, *values: Any) -> None:
        """Hash rows in stable order, including any source skipped by retrieval."""
        self._snapshot.update(json.dumps(values, separators=(",", ":"), sort_keys=True).encode())
        self._snapshot.update(b"\n")

    def finish(self, *, returned: int, has_more: bool) -> str | None:
        digest = self._snapshot.hexdigest()
        if self._expected is not None and digest != self._expected:
            raise SearchCursorError(stale=True)
        if self.offset and not returned:
            raise SearchCursorError()
        return self._token(self.offset + returned, digest) if has_more else None


class _SearchWindow[T]:
    """Keep the best concrete hit per group, using memory bounded by the rank window."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.entries: list[tuple[_SearchRank, _HitGroup, T]] = []
        self._ranks: dict[_HitGroup, _SearchRank] = {}

    def offer(self, group: _HitGroup, rank: _SearchRank, hit: T) -> None:
        if len(self.entries) == self.limit and rank >= self.entries[-1][0]:
            return
        previous = self._ranks.get(group)
        if previous is not None:
            if rank >= previous:
                return
            index = bisect.bisect_left(self.entries, previous, key=lambda item: item[0])
            self.entries.pop(index)
        elif len(self.entries) == self.limit:
            _, evicted, _ = self.entries.pop()
            del self._ranks[evicted]
        bisect.insort(self.entries, (rank, group, hit), key=lambda item: item[0])
        self._ranks[group] = rank


class BundleNotReadyError(RuntimeError):
    """The capture can still change the files that would be archived."""


class WebhookRegistrationUnavailableError(RuntimeError):
    """A terminal subscription cannot yet own a durable callback obligation."""


class EmbeddingSectionLimitError(ValueError):
    """Canonical extraction exceeded an explicitly requested passage budget."""


class RunRecord(SQLModel, table=True):
    """Metadata for each capture run tracked in SQLite."""

    __tablename__ = "runs"

    id: str = Field(primary_key=True)
    url: str
    started_at: datetime
    finished_at: datetime | None = None
    status: str = Field(default=DEFAULT_JOB_STATE)
    cache_path: str
    manifest_path: str
    manifest_sha256: str | None = None
    ocr_provider: str | None = None
    ocr_model: str | None = None
    backend_id: str | None = None
    backend_mode: str | None = None
    hardware_path: str | None = None
    fallback_chain: list[str] | None = Field(default=None, sa_column=Column(SQLITE_JSON))
    cft_label: str | None = None
    cft_version: str | None = None
    playwright_version: str | None = None
    browser_transport: str | None = None
    server_runtime: str | None = None
    screenshot_style_hash: str | None = None
    long_side_px: int | None = None
    device_scale_factor: int | None = None
    tiles_total: int | None = None
    capture_ms: int | None = None
    ocr_ms: int | None = None
    stitch_ms: int | None = None
    sweep_shrink_events: int | None = None
    sweep_retry_attempts: int | None = None
    sweep_overlap_pairs: int | None = None
    overlap_match_ratio: float | None = None
    validation_failure_count: int | None = None
    profile_id: str | None = None
    owner_key: str | None = Field(default=None, index=True)
    cache_key: str | None = None
    cache_hit: bool = Field(default=False)
    cache_source_job_id: str | None = None
    cache_invalidated: bool = Field(default=False)
    seam_marker_count: int | None = None
    seam_hash_count: int | None = None
    seam_markers_summary: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(SQLITE_JSON),
    )
    tags: list[str] | None = Field(
        default=None,
        sa_column=Column(SQLITE_JSON),
        description="Free-form labels (e.g. 'dataset:2026-q1') for agent queries",
    )
    embedding_model: str | None = None
    embedding_dim: int | None = None
    purge_at: datetime | None = None


class CaptureSourceCheckpoint(SQLModel, table=True):
    """Immutable browser evidence retained independently of an attempt's outputs."""

    __tablename__ = "capture_source_checkpoints"
    job_id: str = Field(primary_key=True, foreign_key="runs.id")
    owner_key: str | None = None
    url: str
    profile_id: str | None = None
    request_identity: dict[str, Any] = Field(sa_column=Column(SQLITE_JSON, nullable=False))
    request_sha256: str
    artifact_root: str
    descriptor_sha256: str
    descriptor_size: int
    created_at: datetime


class OCRTileCheckpoint(SQLModel, table=True):
    """One complete OCR response bound to immutable pixels and an exact request."""

    __tablename__ = "ocr_tile_checkpoints"
    job_id: str = Field(primary_key=True, foreign_key="runs.id")
    source_sha256: str = Field(primary_key=True)
    request_sha256: str = Field(primary_key=True)
    tile_index: int = Field(primary_key=True)
    owner_key: str | None = None
    tile_sha256: str
    result_sha256: str
    result_size: int
    result_json: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    created_at: datetime


@dataclass(frozen=True)
class ResolvedCaptureSource:
    """A terminal job's accepted request and verified capture provenance."""

    run: RunRecord
    checkpoint: CaptureSourceCheckpoint
    request: dict[str, Any]
    reference_sha256: str


@dataclass(frozen=True)
class PreparedCaptureSourceAdmission:
    """Complete private source files awaiting atomic job admission."""

    run: RunRecord
    checkpoint: CaptureSourceCheckpoint
    source_job_id: str
    source_descriptor_sha256: str
    source_request_sha256: str
    source_reference_sha256: str


class LinkRecord(SQLModel, table=True):
    """Persisted DOM/OCR links for quick agent retrieval."""

    __tablename__ = "links"

    id: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(foreign_key="runs.id")
    href: str
    text: str
    rel: str | None = None
    source: str = Field(default="dom", description="dom|ocr|hybrid")


class WebhookRecord(SQLModel, table=True):
    """Webhook registrations stored alongside run metadata."""

    __tablename__ = "webhooks"

    id: int | None = Field(default=None, primary_key=True)
    job_id: str = Field(foreign_key="runs.id")
    url: str
    events: list[str] = Field(default_factory=list, sa_column=Column(SQLITE_JSON))
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WebhookDelivery(SQLModel, table=True):
    """Durable callback receipt referencing an immutable canonical event.

    A sending row belongs to one OS-fenced slot. Only the process holding that
    slot may reclaim it, including after a crash; wall-clock lease expiry never
    permits a second healthy process to send concurrently.
    """

    __tablename__ = "webhook_deliveries"
    __table_args__ = (UniqueConstraint("webhook_id", "job_id", "event_sequence"),)
    id: str = Field(primary_key=True)
    webhook_id: int = Field(index=True)
    job_id: str = Field(index=True)
    event_sequence: int
    owner_key: str | None = None
    url: str
    state: str
    status: str = "pending"
    attempts: int = 0
    next_attempt_at: float = 0.0
    claimed_slot: int | None = None
    lease_token: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    last_error: str | None = None
    http_status: int | None = None


class EventCursorRecord(SQLModel, table=True):
    """Durable namespace and dense sequence for one owner's global feed."""

    __tablename__ = "event_cursors"
    scope_key: str = Field(primary_key=True)
    epoch: str
    sequence: int = -1


class CaptureDispatch(SQLModel, table=True):
    """Validated request retained for its explicitly selected execution backend."""

    __tablename__ = "capture_dispatch"
    job_id: str = Field(primary_key=True, foreign_key="runs.id")
    request: dict[str, Any] = Field(sa_column=Column(SQLITE_JSON, nullable=False))
    cancel_reason: str | None = None
    cache_key: str
    reprocess_source_sha256: str | None = None
    backend: str = Field(
        default="redis",
        sa_column=Column(String, nullable=False, server_default="redis", index=True),
    )


class BatchRunRecord(SQLModel, table=True):
    """An immutable ordered submission whose unadmitted members survive restart."""

    __tablename__ = "batch_runs"
    id: str = Field(primary_key=True)
    owner_key: str | None = Field(default=None, index=True)
    request: dict[str, Any] = Field(sa_column=Column(SQLITE_JSON, nullable=False))
    created_at: datetime
    cancel_requested: bool = False


class BatchMemberRecord(SQLModel, table=True):
    """One occurrence in the input list; repeated URLs retain separate identities."""

    __tablename__ = "batch_members"
    batch_id: str = Field(primary_key=True, foreign_key="batch_runs.id")
    ordinal: int = Field(primary_key=True)
    url: str
    request: dict[str, Any] | None = Field(default=None, sa_column=Column(SQLITE_JSON))
    # No runs foreign key: deleting a child cannot release its consumed slot.
    job_id: str | None = Field(default=None, unique=True, index=True)
    admission_status: str = Field(default="pending", index=True)
    error: str | None = None


@dataclass(frozen=True)
class CaptureAdmission:
    """Public request identity without retaining a caller's idempotency key."""

    key_sha256: str
    request_sha256: str
    operation: str


@dataclass(frozen=True)
class CaptureAdmissionReceipt:
    """The original admitted target and its immutable public response metadata."""

    job_id: str
    result: dict[str, Any]


class CaptureAdmissionConflict(ValueError):
    """An owner's key has already admitted a different operation or request."""


class CaptureAdmissionGone(LookupError):
    """A consumed key no longer has an accessible, intact target receipt."""


class CaptureAdmissionRecord(SQLModel, table=True):
    """Durable key consumption; deliberately retained after run deletion."""

    __tablename__ = "capture_admission_receipts"
    owner_scope: str = Field(primary_key=True)
    key_sha256: str = Field(primary_key=True)
    owner_key: str | None = None
    request_sha256: str
    operation: str
    # No runs foreign key: deleting or pruning a target must never free its key.
    job_id: str = Field(index=True)
    result_sha256: str
    result_size: int
    result_json: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    created_at: datetime


class DispatchCapacityError(RuntimeError):
    """The shared capture queue has reached its configured limit."""


class JobEventRecord(SQLModel, table=True):
    """Append-only canonical events; initial admission can precede run allocation."""

    __tablename__ = "job_events"
    __table_args__ = (
        UniqueConstraint("job_id", "sequence"),
        UniqueConstraint("scope_key", "global_sequence"),
    )
    id: int | None = Field(default=None, primary_key=True)
    job_id: str = Field(index=True)
    sequence: int
    scope_key: str = Field(index=True)
    global_sequence: int
    payload: dict[str, Any] = Field(sa_column=Column(SQLITE_JSON, nullable=False))


@dataclass(frozen=True)
class StorageConfig:
    """Resolved filesystem + database locations."""

    cache_root: Path
    db_path: Path

    @classmethod
    def from_env(cls) -> StorageConfig:
        cfg = load_config()
        root = config_root()
        return cls(
            cache_root=root / cfg("CACHE_ROOT", default=".cache"),
            db_path=root / cfg("RUNS_DB_PATH", default="runs.db"),
        )


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous receipts rather than silently taking the last field."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def _tile_manifest_lines(artifacts: Sequence[Mapping[str, Any]]) -> Iterable[bytes]:
    """One canonical UTF-8 line per retained tile, in published capture order."""
    for row in artifacts:
        yield (
            json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode()


def _tile_manifest_digest(artifacts: Sequence[Mapping[str, Any]]) -> str:
    digest = hashlib.sha256()
    for line in _tile_manifest_lines(artifacts):
        digest.update(line)
    return digest.hexdigest()


def _verify_tile_manifest(artifacts: object, digest: str) -> None:
    # Check every field and row boundary without loading a second inventory.
    if not isinstance(artifacts, list) or _tile_manifest_digest(artifacts) != digest:
        raise ValueError(f"{TILE_MANIFEST} disagrees with artifact/artifacts.json")


def _verify_capture_hashes(manifest: Mapping[str, Any], hashes: Mapping[str, str]) -> None:
    bindings = manifest.get("artifact_sha256", {})
    if not isinstance(bindings, dict):
        raise ValueError("Invalid capture file hashes in manifest")
    if not bindings:
        return  # Legacy or source-only capture.
    evidence_paths = {
        "out.md",
        "links.json",
        "artifact/artifacts.json",
        TILE_MANIFEST,
        "artifact/dom.html",
        "artifact/dom_overlay.json",
    }
    if "out.md" not in bindings or (evidence_paths & hashes.keys()) - bindings.keys():
        raise ValueError("Incomplete capture file hashes in manifest")
    for path, expected in bindings.items():
        if path not in hashes or hashes[path] != expected:
            raise ValueError(f"Capture file missing or SHA256 mismatch: {path}")


@dataclass(frozen=True)
class RunPaths:
    """Filesystem locations for a specific capture run."""

    root: Path
    artifacts_dir: Path
    tiles_dir: Path
    manifest_path: Path
    markdown_path: Path
    links_path: Path
    dom_snapshot_path: Path
    artifacts_manifest_path: Path
    cache_key: str | None = None

    @classmethod
    def from_url(
        cls,
        *,
        url: str,
        started_at: datetime,
        config: StorageConfig,
        cache_key: str | None = None,
    ) -> RunPaths:
        host, slug = _split_url(url)
        timestamp = started_at.astimezone(timezone.utc).strftime(_TIMESTAMP_FORMAT)
        if cache_key:
            bucket, normalized_key = _cache_segments(cache_key)
            run_root = (
                config.cache_root / host / slug / "cache" / bucket / normalized_key / timestamp
            )
        else:
            run_root = config.cache_root / host / slug / timestamp
        return cls.from_root(run_root, cache_key=cache_key)

    @classmethod
    def from_root(
        cls, run_root: Path, *, cache_key: str | None, manifest_path: Path | None = None
    ) -> RunPaths:
        artifacts = run_root / "artifact"
        tiles = artifacts / "tiles"
        return cls(
            root=run_root,
            artifacts_dir=artifacts,
            tiles_dir=tiles,
            manifest_path=manifest_path or run_root / "manifest.json",
            markdown_path=run_root / "out.md",
            links_path=run_root / "links.json",
            dom_snapshot_path=artifacts / "dom.html",
            artifacts_manifest_path=artifacts / "artifacts.json",
            cache_key=cache_key,
        )

    def ensure_directories(self) -> None:
        self.tiles_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_manifest_path.parent.mkdir(parents=True, exist_ok=True)

    def bundle_path(self) -> Path:
        return self.root / "bundle.tar.zst"

    @property
    def tile_manifest_path(self) -> Path:
        return self.root / TILE_MANIFEST

    @property
    def dom_overlay_path(self) -> Path:
        return self.artifacts_dir / "dom_overlay.json"

    @property
    def ocr_layout_path(self) -> Path:
        return self.artifacts_dir / "ocr_layout.json"

    @classmethod
    def from_record(cls, record: RunRecord | Any) -> RunPaths:
        raw_root = getattr(record, "cache_path", None) or getattr(record, "artifact_root", None)
        raw_manifest = getattr(record, "manifest_path", None)
        if not raw_root and raw_manifest:
            raw_root = str(Path(raw_manifest).parent)
        root = Path(raw_root or ".")
        return cls.from_root(
            root,
            cache_key=getattr(record, "cache_key", None),
            manifest_path=Path(raw_manifest) if raw_manifest else None,
        )


class Store:
    """Facade around SQLite + filesystem persistence."""

    def __init__(self, config: StorageConfig | None = None, cache_ttl_hours: int = 24) -> None:
        self.config = config or StorageConfig.from_env()
        self.cache_ttl_hours = cache_ttl_hours
        self.config.cache_root.mkdir(parents=True, exist_ok=True)
        self.engine = _create_engine(self.config.db_path)
        self.async_engine = _create_async_engine(self.config.db_path)
        self._async_sessionmaker = async_sessionmaker(
            self.async_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._io_semaphore = asyncio.Semaphore(32)
        # Searches mostly compute in Python, so more at once take just as long together. They
        # would only keep everyone waiting who opens a capture.
        self._search_slots = asyncio.Semaphore(4)
        self._active_task_sessions: dict[int, int] = {}
        self.session_sharing_violations: int = 0
        from app.source_index import ensure_source_index

        with self.engine.begin() as conn:
            # API replicas and workers can open the same new or legacy database
            # at once. Acquire SQLite's writer lock before inspecting any schema,
            # and publish the tables, migrations and cursor namespace together.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            SQLModel.metadata.create_all(conn)
            self._ensure_vec_table(conn)
            self._ensure_run_columns(conn)
            self._ensure_dispatch_columns(conn)
            self._ensure_indexes(conn)
            self._source_index_fts = ensure_source_index(conn)
            columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(api_keys)")}
            if "is_admin" not in columns:
                conn.exec_driver_sql(
                    "ALTER TABLE api_keys ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT 0"
                )
            # A durable database namespace lets empty owner feeds choose their
            # eventual epoch without taking SQLite's writer lock on a read.
            # Existing owner cursors keep their already-published epochs.
            conn.exec_driver_sql(
                "INSERT OR IGNORE INTO event_cursors (scope_key, epoch, sequence) "
                "VALUES ('', :epoch, -1)",
                {"epoch": uuid4().hex},
            )
            self._event_namespace = UUID(
                str(
                    conn.exec_driver_sql(
                        "SELECT epoch FROM event_cursors WHERE scope_key = ''"
                    ).scalar_one()
                )
            )

    def _event_epoch_for_scope(self, scope_key: str) -> str:
        if not scope_key:
            return self._event_namespace.hex
        return uuid5(self._event_namespace, scope_key).hex

    def _ensure_indexes(self, conn: Connection) -> None:
        """Create workload-driven indexes on runs, links, webhooks, and embedding metadata."""
        index_ddls = (
            "CREATE INDEX IF NOT EXISTS idx_runs_status_started_at ON runs (status, started_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_runs_cache_lookup ON runs (cache_key, status, started_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_runs_owner_started_at ON runs (owner_key, started_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_runs_profile_started_at ON runs (profile_id, started_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_runs_cache_path ON runs (cache_path)",
            "CREATE INDEX IF NOT EXISTS idx_links_run_id ON links (run_id)",
            "CREATE INDEX IF NOT EXISTS idx_webhooks_job_id ON webhooks (job_id)",
            "CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_due ON webhook_deliveries (status, next_attempt_at)",
            "CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_slot ON webhook_deliveries (status, claimed_slot)",
            "CREATE INDEX IF NOT EXISTS idx_section_embeddings_run ON section_embeddings (run_id, section_id)",
            "CREATE INDEX IF NOT EXISTS idx_section_embedding_meta_run_model ON section_embedding_meta (run_id, model)",
            "CREATE INDEX IF NOT EXISTS idx_section_embedding_meta_model_dim ON section_embedding_meta (model, dim)",
            "CREATE INDEX IF NOT EXISTS idx_batch_runs_owner_created ON batch_runs (owner_key, created_at, id)",
            "CREATE INDEX IF NOT EXISTS idx_batch_members_pending ON batch_members (admission_status, batch_id, ordinal)",
        )
        for ddl in index_ddls:
            conn.exec_driver_sql(ddl)

    def _ensure_vec_table(self, conn: Connection) -> None:
        # sqlite-vec only computes distances. Its vec0 tables keep 1,024 vectors in one
        # six-megabyte value and walk through it again for every vector they return,
        # so a search over 4,000 sections took 6 seconds instead of 30 milliseconds.
        existing = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'section_embeddings'"
        ).scalar()
        if existing is None or existing.upper().startswith("CREATE VIRTUAL"):
            conn.exec_driver_sql(
                "CREATE TABLE section_embeddings_new (run_id TEXT NOT NULL, section_id TEXT NOT NULL, "
                "tile_start INTEGER, tile_end INTEGER, embedding BLOB NOT NULL)"
            )
            if existing is not None:
                LOGGER.info("Moving saved embeddings to a table that can be searched faster")
                conn.exec_driver_sql(
                    "INSERT INTO section_embeddings_new "
                    "SELECT run_id, section_id, tile_start, tile_end, embedding FROM section_embeddings"
                )
                conn.exec_driver_sql("DROP TABLE section_embeddings")
            conn.exec_driver_sql("ALTER TABLE section_embeddings_new RENAME TO section_embeddings")
        from .embeddings import ensure_embedding_sources

        ensure_embedding_sources(conn)
        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS section_embedding_meta (
                run_id TEXT NOT NULL,
                section_id TEXT NOT NULL,
                model TEXT NOT NULL,
                dim INTEGER NOT NULL,
                PRIMARY KEY (run_id, section_id)
            )
            """
        )

    def _ensure_run_columns(self, conn: Connection) -> None:
        """Add newly introduced run columns when upgrading existing databases."""

        expected_types = {
            "manifest_sha256": "TEXT",
            "backend_id": "TEXT",
            "backend_mode": "TEXT",
            "hardware_path": "TEXT",
            "fallback_chain": "JSON",
            "sweep_shrink_events": "INTEGER",
            "sweep_retry_attempts": "INTEGER",
            "sweep_overlap_pairs": "INTEGER",
            "overlap_match_ratio": "REAL",
            "validation_failure_count": "INTEGER",
            "profile_id": "TEXT",
            "owner_key": "TEXT",
            "cache_key": "TEXT",
            "cache_hit": "INTEGER",
            "cache_source_job_id": "TEXT",
            "cache_invalidated": "INTEGER",
            "server_runtime": "TEXT",
            "seam_marker_count": "INTEGER",
            "seam_hash_count": "INTEGER",
            "seam_markers_summary": "JSON",
            "tags": "JSON",
            "embedding_model": "TEXT",
            "embedding_dim": "INTEGER",
            "purge_at": "TEXT",
        }
        # Valid SQLite column types for validation
        valid_types = {"INTEGER", "TEXT", "REAL", "JSON", "BLOB", "NUMERIC"}

        existing = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(runs)")}
        for column, ddl in expected_types.items():
            if column not in existing:
                # Validate column name and type to prevent SQL injection
                if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", column):
                    raise ValueError(f"Invalid column name: {column}")
                if ddl not in valid_types:
                    raise ValueError(f"Invalid column type: {ddl}")

                conn.exec_driver_sql(f"ALTER TABLE runs ADD COLUMN {column} {ddl}")

    def _ensure_dispatch_columns(self, conn: Connection) -> None:
        """Retain existing Redis admissions when adding explicit local delivery."""
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(capture_dispatch)")}
        if "backend" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE capture_dispatch ADD COLUMN backend TEXT NOT NULL DEFAULT 'redis'"
            )
        if "reprocess_source_sha256" not in columns:
            conn.exec_driver_sql(
                "ALTER TABLE capture_dispatch ADD COLUMN reprocess_source_sha256 TEXT"
            )
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_capture_dispatch_backend ON capture_dispatch (backend)"
        )

    @contextmanager
    def session(self) -> Generator[Session, None, None]:
        with Session(self.engine) as session:
            yield session

    @asynccontextmanager
    async def async_session(self) -> AsyncGenerator[AsyncSession, None]:
        """Yield a task-owned AsyncSession that never shares state across coroutines."""
        current_task = asyncio.current_task()
        task_id = id(current_task) if current_task is not None else threading.get_ident()
        async with self._async_sessionmaker() as session:
            sess_id = id(session)
            existing_owner = self._active_task_sessions.get(sess_id)
            if existing_owner is not None and existing_owner != task_id:
                self.session_sharing_violations += 1
                raise RuntimeError("Concurrent tasks must not share an AsyncSession")
            self._active_task_sessions[sess_id] = task_id
            try:
                yield session
            except BaseException:
                try:
                    await session.rollback()
                except Exception:
                    pass
                raise
            finally:
                self._active_task_sessions.pop(sess_id, None)

    @property
    def db_path(self) -> Path:
        return self.config.db_path

    async def aclose(self) -> None:
        """Await async engine teardown and dispose synchronous connection pool."""
        await self.async_engine.dispose()
        self.engine.dispose()

    async def dispose(self) -> None:
        """Alias for aclose()."""
        await self.aclose()

    def allocate_run(
        self,
        *,
        job_id: str,
        url: str,
        started_at: datetime,
        profile_id: str | None = None,
        owner: str | None = None,
        cache_key: str | None = None,
        tags: list[str] | None = None,
        purge_at: datetime | None = None,
    ) -> RunPaths:
        record, paths = self._new_run(
            job_id, url, started_at, profile_id, owner, cache_key, tags, purge_at
        )
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            session.add(record)
            self._record_local_allocation(session, record)
            session.commit()
        return paths

    def _record_local_allocation(self, session: Session, run: RunRecord) -> None:
        first = session.exec(
            select(JobEventRecord).where(
                JobEventRecord.job_id == run.id, JobEventRecord.sequence == 0
            )
        ).first()
        if first is not None and first.payload.get("data", {}).get("local_admission"):
            self._append_event_in_session(
                session,
                job_id=run.id,
                owner=run.owner_key,
                payload={
                    "event": "run_allocated",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "data": {},
                },
            )

    @staticmethod
    def _local_admission_snapshot(
        session: Session, *, job_id: str, owner: str | None
    ) -> dict[str, Any] | None:
        first = session.exec(
            select(JobEventRecord).where(
                JobEventRecord.job_id == job_id,
                JobEventRecord.sequence == 0,
                JobEventRecord.scope_key == (owner or ""),
            )
        ).first()
        if first is None or not first.payload.get("data", {}).get("local_admission"):
            return None
        allocated = session.exec(
            select(JobEventRecord.id)
            .where(
                JobEventRecord.job_id == job_id,
                col(JobEventRecord.payload)["event"].as_string() == "run_allocated",
            )
            .limit(1)
        ).first()
        if allocated is not None:
            return None
        latest = session.exec(
            select(JobEventRecord)
            .where(
                JobEventRecord.job_id == job_id,
                col(JobEventRecord.payload)["event"].as_string() == "snapshot",
            )
            .order_by(col(JobEventRecord.sequence).desc())
            .limit(1)
        ).first()
        return dict(latest.payload["snapshot"]) if latest is not None else None

    def read_local_admission(self, *, job_id: str, owner: str | None) -> dict[str, Any] | None:
        """Expose an admitted job before allocation, without reviving purged runs.

        Allocation closes admission in the same transaction that creates the
        RunRecord. Its append-only marker survives later metadata deletion.
        """
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            return self._local_admission_snapshot(session, job_id=job_id, owner=owner)

    def _new_run(
        self,
        job_id: str,
        url: str,
        started_at: datetime,
        profile_id: str | None,
        owner: str | None,
        cache_key: str | None,
        tags: list[str] | None,
        purge_at: datetime | None,
    ) -> tuple[RunRecord, RunPaths]:
        paths = RunPaths.from_url(
            url=url, started_at=started_at, config=self.config, cache_key=cache_key
        )
        # Capture roots belong to a single writer. Only an explicit cache hit
        # may share artifacts, even when workers allocate in the same second.
        try:
            paths.root.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            root = tempfile.mkdtemp(dir=paths.root.parent, prefix=f"{paths.root.name}-")
            paths = RunPaths.from_root(Path(root), cache_key=cache_key)
        paths.ensure_directories()
        effective_purge_at = purge_at
        if effective_purge_at is None and self.cache_ttl_hours > 0:
            effective_purge_at = started_at.astimezone(timezone.utc) + timedelta(
                hours=self.cache_ttl_hours
            )
        record = RunRecord(
            id=job_id,
            url=url,
            started_at=started_at,
            cache_path=str(paths.root),
            manifest_path=str(paths.manifest_path),
            profile_id=profile_id,
            owner_key=current_owner() if current_owner() is not None else owner,
            cache_key=cache_key,
            cache_hit=False,
            tags=list(tags) if tags else None,
            purge_at=effective_purge_at,
        )
        return record, paths

    @staticmethod
    def _capture_source_json(value: Mapping[str, Any]) -> bytes:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")

    @classmethod
    def _validate_capture_source_identity(cls, identity: Mapping[str, Any]) -> dict[str, Any]:
        """Retain public request inputs and revision hashes, never login state."""
        from app.schemas import JobCreateRequest

        required = {
            "schema_version",
            "request",
            "capture_cache_seed",
            "capture_cache_key",
            "profile_state_sha256",
        }
        if (
            not isinstance(identity, Mapping)
            or not required <= set(identity)
            or set(identity) - required - {"reprocess_source_sha256"}
            or type(identity["schema_version"]) is not int
            or identity["schema_version"] != 1
        ):
            raise ValueError("Invalid capture source request identity")
        request = identity["request"]
        if not isinstance(request, dict) or set(request) - set(JobCreateRequest.model_fields):
            raise ValueError("Capture source identity must contain only public request fields")
        try:
            JobCreateRequest.model_validate(request, strict=True)
        except ValueError:
            raise ValueError("Invalid capture source public request") from None
        for name in ("capture_cache_seed", "capture_cache_key"):
            value = identity[name]
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError("Invalid capture source requested fingerprint")
        revision = identity["profile_state_sha256"]
        if revision is not None and (
            not isinstance(revision, str)
            or not re.fullmatch(r"[0-9a-f]{64}", revision)
            or request.get("profile_id") is None
        ):
            raise ValueError("Invalid capture source profile revision")
        if "reprocess_source_sha256" in identity:
            parent_digest = identity["reprocess_source_sha256"]
            if (
                not isinstance(parent_digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", parent_digest)
                or request.get("reuse_cache", True)
            ):
                raise ValueError("Invalid capture source reprocessing identity")
        try:
            return json.loads(cls._capture_source_json(identity))
        except (TypeError, ValueError):
            raise ValueError(
                "Capture source request identity must contain finite JSON values"
            ) from None

    @staticmethod
    def _capture_source_file(root: Path, relative: str) -> Path:
        """Confine checkpoint reads to regular files without following symlinks."""
        if not isinstance(relative, str) or not relative or "\\" in relative:
            raise ValueError("Invalid capture source artifact path")
        suffix = PurePosixPath(relative)
        if (
            not suffix.parts
            or suffix.is_absolute()
            or suffix.as_posix() != relative
            or any(part in {".", ".."} or ":" in part for part in suffix.parts)
        ):
            raise ValueError("Capture source artifact escapes its checkpoint")
        path = root
        for part in suffix.parts:
            path = path / part
            if path.is_symlink():
                raise ValueError("Capture source artifacts must not be symbolic links")
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("Capture source artifact escapes its checkpoint")
        return path

    @staticmethod
    def _sync_capture_source_directory(path: Path) -> None:
        if os.name == "nt":  # pragma: no cover - Windows cannot open directory descriptors
            return
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _read_capture_source_file(path: Path, *, size: int, sha256: str) -> bytes:
        if (
            type(size) is not int
            or size < 0
            or not isinstance(sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha256)
        ):
            raise ValueError("Invalid capture source artifact receipt")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != size:
                raise ValueError("Capture source artifact size changed")
            payload = stream.read(size + 1)
        if len(payload) != size or hashlib.sha256(payload).hexdigest() != sha256:
            raise ValueError("Capture source artifact digest changed")
        return payload

    def _capture_source_checkpoint(
        self,
        *,
        job_id: str,
        owner: str | None,
    ) -> CaptureSourceCheckpoint | None:
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            return self._capture_source_checkpoint_in_session(session, job_id=job_id, owner=owner)

    def _capture_source_checkpoint_in_session(
        self,
        session: Session,
        *,
        job_id: str,
        owner: str | None,
    ) -> CaptureSourceCheckpoint | None:
        """Check a source pointer within the caller's read or write transaction."""
        scope = current_owner()
        if scope is not None and scope != owner:
            raise KeyError(f"Run {job_id} not found")
        run = session.get(RunRecord, job_id)
        if run is None or run.owner_key != owner:
            raise KeyError(f"Run {job_id} not found")
        checkpoint = session.get(CaptureSourceCheckpoint, job_id)
        if checkpoint is not None and (
            checkpoint.owner_key != owner
            or checkpoint.url != run.url
            or checkpoint.profile_id != run.profile_id
        ):
            raise ValueError("Capture source checkpoint conflicts with its admitted run")
        identity = self._capture_source_identity_from_checkpoint(checkpoint) if checkpoint else None
        dispatch = session.get(CaptureDispatch, job_id)
        reprocess_digest = dispatch.reprocess_source_sha256 if dispatch is not None else None
        if reprocess_digest is not None and (
            checkpoint is None
            or checkpoint.descriptor_sha256 != reprocess_digest
            or identity is None
            or identity.get("reprocess_source_sha256") != reprocess_digest
        ):
            raise ValueError("Reprocessing requires its admitted capture source checkpoint")
        if (
            identity is not None
            and "reprocess_source_sha256" in identity
            and reprocess_digest is None
        ):
            raise ValueError("Capture source reprocessing admission is missing")
        return checkpoint

    @staticmethod
    def _ocr_checkpoint_json(result: Mapping[str, Any], *, tile_id: str) -> bytes:
        """Validate complete provider output before retaining bounded canonical bytes."""
        expected_fields = {"markdown", "telemetry", "served_model", "prompt_template"}
        if isinstance(result, Mapping) and result.get("prompt_template") == "tesseract-tsv":
            expected_fields.add("ocr_layout")
        if isinstance(result, Mapping) and result.get("prompt_template") == "focr-batch":
            expected_fields.add("local_diagnostics")
        if not isinstance(result, Mapping) or set(result) != expected_fields:
            raise ValueError("Invalid OCR checkpoint result fields")
        markdown, telemetry = result["markdown"], result["telemetry"]
        if not isinstance(markdown, str):
            raise ValueError("OCR checkpoint Markdown must be a complete string")
        if len(markdown) > OCR_TILE_CHECKPOINT_MAX_BYTES:
            raise ValueError("OCR checkpoint result exceeds the 20 MiB limit")
        if "ocr_layout" in result:
            from app.tesseract import TesseractError, validate_layout

            try:
                validate_layout(result["ocr_layout"], markdown)
            except TesseractError as exc:
                raise ValueError("Invalid OCR checkpoint line evidence") from exc
        if not isinstance(telemetry, Mapping) or set(telemetry) != {
            "tile_ids",
            "latency_ms",
            "status_code",
            "request_id",
            "payload_bytes",
            "attempts",
            "requested_model",
            "served_model",
            "usage",
            "reused",
        }:
            raise ValueError("Invalid OCR checkpoint telemetry fields")
        if (
            not isinstance(telemetry["tile_ids"], (list, tuple))
            or list(telemetry["tile_ids"]) != [tile_id]
            or telemetry["reused"] is not False
        ):
            raise ValueError("OCR checkpoint telemetry does not describe this original request")
        for name, minimum in (("latency_ms", 0), ("payload_bytes", 0), ("attempts", 1)):
            if type(telemetry[name]) is not int or telemetry[name] < minimum:
                raise ValueError("Invalid OCR checkpoint request counters")
        requested = telemetry["requested_model"]
        if not isinstance(requested, str) or not requested.strip():
            raise ValueError("OCR checkpoint requires the requested model")
        status = telemetry["status_code"]
        if type(status) is not int:
            raise ValueError("Invalid OCR checkpoint status")
        if result["prompt_template"] in ("tesseract-text", "tesseract-tsv"):
            if (
                status != 0
                or not requested.startswith("tesseract:")
                or result["served_model"] != requested
                or telemetry["served_model"] != requested
                or telemetry["request_id"] is not None
                or telemetry["usage"]
            ):
                raise ValueError("OCR checkpoint requires a successful local Tesseract receipt")
        elif result["prompt_template"] == "focr-batch":
            from app.focr import FocrError, validate_tile_diagnostics

            try:
                validate_tile_diagnostics(result["local_diagnostics"], tile_id)
            except FocrError as exc:
                raise ValueError("Invalid focr checkpoint diagnostics") from exc
            if (
                status != 0
                or result["served_model"] is not None
                or telemetry["served_model"] is not None
                or telemetry["request_id"] is not None
                or telemetry["usage"]
            ):
                raise ValueError("OCR checkpoint requires a complete local focr receipt")
        elif not 200 <= status < 300:
            raise ValueError("OCR checkpoint requires a successful provider response")
        for value in (
            result["served_model"],
            result["prompt_template"],
            telemetry["served_model"],
            telemetry["request_id"],
        ):
            if value is not None and not isinstance(value, str):
                raise ValueError("Invalid OCR checkpoint provider metadata")
        usage = telemetry["usage"]
        if not isinstance(usage, Mapping) or any(
            not isinstance(key, str) or type(value) is not int or value < 0
            for key, value in usage.items()
        ):
            raise ValueError("Invalid OCR checkpoint usage metadata")
        try:
            encoded = bytearray()
            for part in json.JSONEncoder(
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).iterencode(dict(result)):
                encoded.extend(part.encode("utf-8"))
                if len(encoded) > OCR_TILE_CHECKPOINT_MAX_BYTES:
                    raise ValueError("OCR checkpoint result exceeds the 20 MiB limit")
            return bytes(encoded)
        except (TypeError, UnicodeError, RecursionError):
            raise ValueError("OCR checkpoint must contain bounded UTF-8 JSON") from None

    def _validate_ocr_checkpoint_source(
        self,
        session: Session,
        *,
        job_id: str,
        owner: str | None,
        source_sha256: str,
        tile_index: int,
        tile_sha256: str,
        request_sha256: str,
        writing: bool = False,
    ) -> None:
        if (
            type(tile_index) is not int
            or tile_index < 0
            or any(
                not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None
                for value in (source_sha256, tile_sha256, request_sha256)
            )
        ):
            raise ValueError("Invalid OCR checkpoint identity")
        checkpoint = self._capture_source_checkpoint_in_session(session, job_id=job_id, owner=owner)
        grant = session.get(ResourceOwner, f"job:{job_id}")
        if (grant is None and owner is not None) or (
            grant is not None and grant.owner_key != owner
        ):
            raise KeyError(f"Run {job_id} not found")
        if checkpoint is None or checkpoint.descriptor_sha256 != source_sha256:
            raise ValueError("OCR checkpoint does not match the saved capture source")
        if (
            type(checkpoint.descriptor_size) is not int
            or not 0 < checkpoint.descriptor_size <= OCR_TILE_CHECKPOINT_MAX_BYTES
        ):
            raise ValueError("OCR checkpoint source descriptor exceeds the 20 MiB limit")
        if writing:
            run = session.get(RunRecord, job_id)
            dispatch = session.get(CaptureDispatch, job_id)
            cancellation = (
                dispatch.cancel_reason
                if dispatch is not None
                else self._local_cancel_reason(session, job_id)
            )
            if (
                run is None
                or run.status in {"DONE", "FAILED", "CANCELLED"}
                or cancellation is not None
            ):
                raise ValueError("OCR checkpoint publication lost its active capture")
        try:
            root = self._capture_source_file(
                self.config.cache_root.resolve(), checkpoint.artifact_root
            )
            payload = self._read_capture_source_file(
                self._capture_source_file(root, "capture.json"),
                size=checkpoint.descriptor_size,
                sha256=source_sha256,
            )
            descriptor = json.loads(payload)
            tiles = descriptor["capture"]["tiles"]
            tile = tiles[tile_index]
            relative = f"tiles/{tile_index:06d}.png"
            if (
                not isinstance(tiles, list)
                or type(tile["index"]) is not int
                or tile["index"] != tile_index
                or tile["sha256"] != tile_sha256
                or tile["png_path"] != relative
            ):
                raise ValueError("OCR checkpoint does not match its captured tile")
            receipts = [row for row in descriptor["artifacts"] if row["path"] == relative]
            if len(receipts) != 1 or receipts[0]["sha256"] != tile_sha256:
                raise ValueError("OCR checkpoint captured tile receipt disagrees")
        except (OSError, KeyError, IndexError, TypeError, UnicodeError, RecursionError):
            raise ValueError("OCR checkpoint capture source is unavailable or invalid") from None

    def _read_ocr_checkpoint_result(
        self,
        session: Session,
        *,
        job_id: str,
        owner: str | None,
        source_sha256: str,
        tile_index: int,
        tile_sha256: str,
        request_sha256: str,
    ) -> tuple[dict[str, Any], bytes] | None:
        """Check the stored byte count before fetching or parsing the result blob."""
        params = (job_id, source_sha256, request_sha256, tile_index)
        connection = session.connection()
        row = connection.exec_driver_sql(
            "SELECT owner_key, tile_sha256, result_sha256, result_size, length(result_json), typeof(result_json) "
            "FROM ocr_tile_checkpoints WHERE job_id = ? AND source_sha256 = ? "
            "AND request_sha256 = ? AND tile_index = ?",
            params,
        ).first()
        if row is None:
            return None
        saved_owner, saved_tile, digest, size, actual_size, storage_type = row
        if (
            saved_owner != owner
            or saved_tile != tile_sha256
            or not isinstance(digest, str)
            or re.fullmatch(r"[a-f0-9]{64}", digest) is None
            or type(size) is not int
            or not 0 < size <= OCR_TILE_CHECKPOINT_MAX_BYTES
            or storage_type != "blob"
            or type(actual_size) is not int
            or actual_size != size
        ):
            raise ValueError("OCR checkpoint receipt changed")
        payload = connection.exec_driver_sql(
            "SELECT result_json FROM ocr_tile_checkpoints WHERE job_id = ? AND source_sha256 = ? "
            "AND request_sha256 = ? AND tile_index = ?",
            params,
        ).scalar_one()
        if not isinstance(payload, bytes) or hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError("OCR checkpoint result digest changed")
        try:
            result = json.loads(payload)
            if (
                self._ocr_checkpoint_json(result, tile_id=f"{job_id}-tile-{tile_index:04d}")
                != payload
            ):
                raise ValueError("OCR checkpoint result is not canonical")
        except (TypeError, UnicodeError, RecursionError):
            raise ValueError("OCR checkpoint result is invalid") from None
        return result, payload

    def read_ocr_tile_checkpoint(
        self,
        *,
        job_id: str,
        owner: str | None,
        source_sha256: str,
        tile_index: int,
        tile_sha256: str,
        request_sha256: str,
    ) -> dict[str, Any] | None:
        """Restore one complete matching response; published corruption is not a miss."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            identity: dict[str, Any] = {
                "job_id": job_id,
                "owner": owner,
                "source_sha256": source_sha256,
                "tile_index": tile_index,
                "tile_sha256": tile_sha256,
                "request_sha256": request_sha256,
            }
            self._validate_ocr_checkpoint_source(session, **identity)
            saved = self._read_ocr_checkpoint_result(session, **identity)
            return saved[0] if saved is not None else None

    def write_ocr_tile_checkpoint(
        self,
        *,
        job_id: str,
        owner: str | None,
        source_sha256: str,
        tile_index: int,
        tile_sha256: str,
        request_sha256: str,
        result: Mapping[str, Any],
    ) -> None:
        """Commit a validated immutable response before its progress is acknowledged."""
        payload = self._ocr_checkpoint_json(result, tile_id=f"{job_id}-tile-{tile_index:04d}")
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            identity: dict[str, Any] = {
                "job_id": job_id,
                "owner": owner,
                "source_sha256": source_sha256,
                "tile_index": tile_index,
                "tile_sha256": tile_sha256,
                "request_sha256": request_sha256,
            }
            self._validate_ocr_checkpoint_source(session, **identity, writing=True)
            saved = self._read_ocr_checkpoint_result(session, **identity)
            if saved is not None:
                if saved[1] != payload:
                    raise ValueError("A published OCR tile checkpoint cannot be replaced")
                return
            session.add(
                OCRTileCheckpoint(
                    job_id=job_id,
                    owner_key=owner,
                    source_sha256=source_sha256,
                    request_sha256=request_sha256,
                    tile_index=tile_index,
                    tile_sha256=tile_sha256,
                    result_sha256=hashlib.sha256(payload).hexdigest(),
                    result_size=len(payload),
                    result_json=payload,
                    created_at=datetime.now(timezone.utc),
                )
            )
            session.commit()

    def has_capture_source(self, *, job_id: str, owner: str | None) -> bool:
        """Presence prevents a later cache result from replacing the captured page."""
        return self._capture_source_checkpoint(job_id=job_id, owner=owner) is not None

    def capture_source_digest(self, *, job_id: str, owner: str | None) -> str | None:
        checkpoint = self._capture_source_checkpoint(job_id=job_id, owner=owner)
        return checkpoint.descriptor_sha256 if checkpoint is not None else None

    def capture_source_identity(self, *, job_id: str, owner: str | None) -> dict[str, Any] | None:
        """Verify original inputs without reopening a mutable browser profile."""
        checkpoint = self._capture_source_checkpoint(job_id=job_id, owner=owner)
        return self._capture_source_identity_from_checkpoint(checkpoint) if checkpoint else None

    @classmethod
    def _capture_source_identity_from_checkpoint(
        cls,
        checkpoint: CaptureSourceCheckpoint,
    ) -> dict[str, Any]:
        identity = cls._validate_capture_source_identity(checkpoint.request_identity)
        if (
            hashlib.sha256(cls._capture_source_json(identity)).hexdigest()
            != checkpoint.request_sha256
        ):
            raise ValueError("Capture source request identity receipt changed")
        request = identity["request"]
        if (
            normalize_capture_url(request["url"]) != normalize_capture_url(checkpoint.url)
            or request.get("profile_id") != checkpoint.profile_id
            or (
                "reprocess_source_sha256" in identity
                and identity["reprocess_source_sha256"] != checkpoint.descriptor_sha256
            )
        ):
            raise ValueError("Capture source request receipt conflicts with its admitted run")
        return identity

    def resolve_capture_source(self, *, job_id: str, owner: str | None) -> ResolvedCaptureSource:
        """Resolve retained evidence for reprocessing without changing cache recovery."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            return self._resolve_capture_source_in_session(session, job_id=job_id, owner=owner)

    def _resolve_capture_source_in_session(
        self,
        session: Session,
        *,
        job_id: str,
        owner: str | None,
    ) -> ResolvedCaptureSource:
        from app.schemas import JobCreateRequest

        requested: RunRecord | None = None
        accepted_request: dict[str, Any] | None = None
        previous: RunRecord | None = None
        references: list[dict[str, Any]] = []
        visited: set[str] = set()
        current_id = job_id
        while True:
            if current_id in visited:
                raise ValueError("Capture cache source provenance contains a cycle")
            visited.add(current_id)
            checkpoint = self._capture_source_checkpoint_in_session(
                session,
                job_id=current_id,
                owner=owner,
            )
            run = session.get(RunRecord, current_id)
            assert run is not None  # The scoped checkpoint lookup verified its run.
            grant = session.get(ResourceOwner, f"job:{current_id}")
            if previous is not None and (
                (owner is not None and grant is None)
                or (grant is not None and grant.owner_key != owner)
            ):
                raise KeyError(f"Run {current_id} not found")
            if run.status not in {"DONE", "FAILED", "CANCELLED"}:
                raise ValueError("Reprocessing requires a finished, terminal source job")
            if requested is None:
                requested = run
            if previous is not None and (
                run.status != "DONE"
                or normalize_capture_url(previous.url) != normalize_capture_url(run.url)
                or previous.profile_id != run.profile_id
                or previous.cache_path != run.cache_path
                or previous.manifest_path != run.manifest_path
                or not previous.cache_key
                or previous.cache_key != run.cache_key
            ):
                raise ValueError(
                    "Capture cache source provenance conflicts with its retained artifacts"
                )
            dispatch = session.get(CaptureDispatch, current_id)
            references.append(
                {
                    name: getattr(run, name)
                    for name in (
                        "id",
                        "owner_key",
                        "url",
                        "profile_id",
                        "status",
                        "cache_path",
                        "manifest_path",
                        "cache_key",
                        "cache_hit",
                        "cache_source_job_id",
                    )
                }
                | {
                    "dispatch_request": dispatch.request if dispatch is not None else None,
                    "dispatch_cache_key": dispatch.cache_key if dispatch is not None else None,
                    "dispatch_source_sha256": dispatch.reprocess_source_sha256
                    if dispatch is not None
                    else None,
                    "grant_present": grant is not None,
                    "grant_owner": grant.owner_key if grant is not None else None,
                }
            )
            if checkpoint is not None:
                identity = self._capture_source_identity_from_checkpoint(checkpoint)
                receipt = {
                    "runs": references,
                    "checkpoint": {
                        name: getattr(checkpoint, name)
                        for name in (
                            "job_id",
                            "owner_key",
                            "url",
                            "profile_id",
                            "request_sha256",
                            "artifact_root",
                            "descriptor_sha256",
                            "descriptor_size",
                        )
                    },
                }
                return ResolvedCaptureSource(
                    run=requested,
                    checkpoint=checkpoint,
                    request=json.loads(
                        self._capture_source_json(
                            accepted_request
                            if accepted_request is not None
                            else identity["request"],
                        )
                    ),
                    reference_sha256=hashlib.sha256(self._capture_source_json(receipt)).hexdigest(),
                )
            if (
                not run.cache_hit
                or not isinstance(run.cache_source_job_id, str)
                or not run.cache_source_job_id
            ):
                raise ValueError("Reprocessing requires a published capture source checkpoint")
            if dispatch is None:
                raise ValueError("Reprocessing a cache hit requires its retained accepted request")
            options = dispatch.request
            if not isinstance(options, dict) or set(options) - set(JobCreateRequest.model_fields):
                raise ValueError("Capture cache source has an invalid accepted request")
            try:
                request = JobCreateRequest.model_validate(options, strict=True)
            except ValueError:
                raise ValueError("Capture cache source has an invalid accepted request") from None
            if (
                request.url != run.url
                or request.profile_id != run.profile_id
                or not request.reuse_cache
                or dispatch.cache_key != run.cache_key
                or dispatch.reprocess_source_sha256 is not None
            ):
                raise ValueError("Capture cache source conflicts with its accepted request")
            if accepted_request is None:
                accepted_request = options
            previous = run
            current_id = run.cache_source_job_id

    def _persist_capture_source_files(
        self,
        *,
        run: RunRecord,
        descriptor: bytes,
        artifacts: Mapping[str, bytes],
    ) -> str:
        """Make an independent immutable source durable before publishing its pointer."""
        paths = self._paths_for_record(run)
        checkpoint_parent = self._capture_source_file(paths.root.resolve(), "capture-source")
        checkpoint_parent.mkdir(mode=0o700, exist_ok=True)
        root = checkpoint_parent / uuid4().hex
        root.mkdir(mode=0o700)
        directories = {root, checkpoint_parent, paths.root.resolve()}
        for relative, payload in sorted(artifacts.items()):
            if relative == "capture.json" or not isinstance(payload, bytes):
                raise ValueError("Invalid capture source artifact")
            path = self._capture_source_file(root, relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            parent = path.parent
            while parent != root:
                directories.add(parent)
                parent = parent.parent
            with path.open("xb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        with (root / "capture.json").open("xb") as stream:
            stream.write(descriptor)
            stream.flush()
            os.fsync(stream.fileno())
        cache_root = self.config.cache_root.resolve()
        parent = root.parent
        while parent.is_relative_to(cache_root):
            directories.add(parent)
            if parent == cache_root:
                break
            parent = parent.parent
        for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
            self._sync_capture_source_directory(directory)
        return root.relative_to(cache_root).as_posix()

    def write_capture_source(
        self,
        *,
        job_id: str,
        capture: CaptureResult,
        request_identity: Mapping[str, Any],
    ) -> str:
        """Durably publish complete source evidence before any OCR provider IO.

        The SQL pointer is independent of the current attempt's cache_path.
        Files from an interrupted publication remain retained but unpublished;
        recovery reads only a fully committed descriptor and matching receipts.
        """
        from app.capture import serialize_capture_source

        identity = self._validate_capture_source_identity(request_identity)
        run = self.fetch_run(job_id)
        if run is None:
            raise KeyError(f"Run {job_id} not found")
        if (
            normalize_capture_url(capture.manifest.url) != normalize_capture_url(run.url)
            or normalize_capture_url(identity["request"]["url"]) != normalize_capture_url(run.url)
            or capture.manifest.profile_id != run.profile_id
            or identity["request"].get("profile_id") != run.profile_id
            or capture.manifest.profile_state_sha256 != identity["profile_state_sha256"]
        ):
            raise ValueError("Capture source does not match its admitted URL or profile revision")
        metadata, artifacts = serialize_capture_source(capture)
        request_sha256 = hashlib.sha256(self._capture_source_json(identity)).hexdigest()
        receipts = [
            {"path": relative, "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
            for relative, payload in sorted(artifacts.items())
        ]
        descriptor = self._capture_source_json(
            {
                "schema_version": 1,
                "capture": metadata,
                "artifacts": receipts,
            }
        )
        digest = hashlib.sha256(descriptor).hexdigest()
        existing = self._capture_source_checkpoint(job_id=job_id, owner=run.owner_key)
        if existing is not None:
            if existing.request_sha256 != request_sha256 or existing.descriptor_sha256 != digest:
                raise ValueError("A published capture source checkpoint cannot be replaced")
            self.read_capture_source(job_id=job_id, owner=run.owner_key, request_identity=identity)
            return digest

        artifact_root = self._persist_capture_source_files(
            run=run,
            descriptor=descriptor,
            artifacts=artifacts,
        )

        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            current = session.get(RunRecord, job_id)
            if current is None or (
                current.owner_key != run.owner_key
                or current.url != run.url
                or current.profile_id != run.profile_id
                or current.cache_path != run.cache_path
                or current.status in {"DONE", "FAILED", "CANCELLED"}
            ):
                raise ValueError("Capture source publication lost its active run")
            dispatch = session.get(CaptureDispatch, job_id)
            if dispatch is not None and (
                dispatch.request != identity["request"]
                or dispatch.cache_key != identity["capture_cache_key"]
            ):
                raise ValueError("Capture source request identity conflicts with its admission")
            existing = session.get(CaptureSourceCheckpoint, job_id)
            if existing is not None:
                if (
                    existing.owner_key != run.owner_key
                    or existing.url != run.url
                    or existing.profile_id != run.profile_id
                    or existing.request_sha256 != request_sha256
                    or existing.descriptor_sha256 != digest
                ):
                    raise ValueError("A published capture source checkpoint cannot be replaced")
                return digest
            session.add(
                CaptureSourceCheckpoint(
                    job_id=job_id,
                    owner_key=run.owner_key,
                    url=run.url,
                    profile_id=run.profile_id,
                    request_identity=identity,
                    request_sha256=request_sha256,
                    artifact_root=artifact_root,
                    descriptor_sha256=digest,
                    descriptor_size=len(descriptor),
                    created_at=datetime.now(timezone.utc),
                )
            )
            session.commit()
        return digest

    def read_capture_source(
        self,
        *,
        job_id: str,
        request_identity: Mapping[str, Any],
        owner: str | None,
    ) -> CaptureResult | None:
        """Restore exact browser evidence; published corruption never becomes a cache miss."""
        checkpoint = self._capture_source_checkpoint(job_id=job_id, owner=owner)
        if checkpoint is None:
            return None
        identity = self._capture_source_identity_from_checkpoint(checkpoint)
        if self._validate_capture_source_identity(request_identity) != identity:
            raise ValueError(SOURCE_IDENTITY_CHANGED)
        capture, _, _ = self._read_capture_source_payload(checkpoint=checkpoint, identity=identity)
        return capture

    def _read_capture_source_payload(
        self,
        *,
        checkpoint: CaptureSourceCheckpoint,
        identity: Mapping[str, Any],
    ) -> tuple[CaptureResult, bytes, dict[str, bytes]]:
        from app.capture import hydrate_capture_source

        try:
            cache_root = self.config.cache_root.resolve()
            root = self._capture_source_file(cache_root, checkpoint.artifact_root)
            if not root.is_dir():
                raise ValueError("Capture source checkpoint directory is missing")
            payload = self._read_capture_source_file(
                self._capture_source_file(root, "capture.json"),
                size=checkpoint.descriptor_size,
                sha256=checkpoint.descriptor_sha256,
            )
            descriptor = json.loads(payload)
            if (
                not isinstance(descriptor, dict)
                or set(descriptor) != {"schema_version", "capture", "artifacts"}
                or type(descriptor["schema_version"]) is not int
                or descriptor["schema_version"] != 1
                or not isinstance(descriptor["capture"], dict)
                or not isinstance(descriptor["artifacts"], list)
            ):
                raise ValueError("Invalid capture source checkpoint descriptor")
            artifacts: dict[str, bytes] = {}
            for receipt in descriptor["artifacts"]:
                if not isinstance(receipt, dict) or set(receipt) != {"path", "size", "sha256"}:
                    raise ValueError("Invalid capture source artifact receipt")
                relative = receipt["path"]
                if (
                    not isinstance(relative, str)
                    or relative in artifacts
                    or relative == "capture.json"
                ):
                    raise ValueError("Invalid or duplicate capture source artifact")
                artifacts[relative] = self._read_capture_source_file(
                    self._capture_source_file(root, relative),
                    size=receipt["size"],
                    sha256=receipt["sha256"],
                )
            capture = hydrate_capture_source(descriptor["capture"], artifacts)
            if (
                normalize_capture_url(capture.manifest.url) != normalize_capture_url(checkpoint.url)
                or capture.manifest.profile_id != checkpoint.profile_id
                or capture.manifest.profile_state_sha256 != identity["profile_state_sha256"]
            ):
                raise ValueError(
                    "Capture source does not match its admitted URL or profile revision"
                )
            return capture, payload, artifacts
        except (OSError, TypeError, KeyError, ValueError) as exc:
            raise ValueError(f"Invalid published capture source checkpoint: {exc}") from exc

    def prepare_capture_source_admission(
        self,
        *,
        job_id: str,
        source_job_id: str,
        owner: str | None,
        request_identity: Mapping[str, Any],
        limit: int | None = None,
        expected_source_reference_sha256: str | None = None,
    ) -> PreparedCaptureSourceAdmission:
        """Copy a terminal job's verified source without admitting runnable work yet."""
        resolved = self.resolve_capture_source(job_id=source_job_id, owner=owner)
        checkpoint = resolved.checkpoint
        if (
            expected_source_reference_sha256 is not None
            and resolved.reference_sha256 != expected_source_reference_sha256
        ):
            raise ValueError("Reprocessing source provenance changed before preparation")
        if job_id == source_job_id:
            raise ValueError("Reprocessing requires a new job ID")
        source_identity = self._capture_source_identity_from_checkpoint(checkpoint)
        identity = self._validate_capture_source_identity(request_identity)
        request = identity["request"]
        if (
            identity.get("reprocess_source_sha256") != checkpoint.descriptor_sha256
            or normalize_capture_url(request["url"]) != normalize_capture_url(checkpoint.url)
            or request.get("profile_id") != checkpoint.profile_id
            or identity["profile_state_sha256"] != source_identity["profile_state_sha256"]
        ):
            raise ValueError("Reprocessing request conflicts with its frozen source")
        if limit is not None:
            # Avoid retaining a full copy for ordinary retries against a full
            # durable queue. Admission repeats this check under its writer lock.
            with self.session() as session:
                count = (
                    session.connection()
                    .exec_driver_sql(
                        "SELECT count(*) FROM capture_dispatch d JOIN runs r ON r.id=d.job_id "
                        "WHERE r.status NOT IN ('DONE','FAILED','CANCELLED')"
                    )
                    .scalar_one()
                )
            if count >= limit:
                raise DispatchCapacityError("Capture queue unavailable, retry later")
        _, descriptor, artifacts = self._read_capture_source_payload(
            checkpoint=checkpoint,
            identity=source_identity,
        )
        now = datetime.now(timezone.utc)
        run, _ = self._new_run(
            job_id,
            request["url"],
            now,
            request.get("profile_id"),
            owner,
            identity["capture_cache_key"],
            request.get("tags"),
            None,
        )
        run.status = "QUEUED"
        artifact_root = self._persist_capture_source_files(
            run=run,
            descriptor=descriptor,
            artifacts=artifacts,
        )
        return PreparedCaptureSourceAdmission(
            run=run,
            checkpoint=CaptureSourceCheckpoint(
                job_id=job_id,
                owner_key=owner,
                url=run.url,
                profile_id=run.profile_id,
                request_identity=identity,
                request_sha256=hashlib.sha256(self._capture_source_json(identity)).hexdigest(),
                artifact_root=artifact_root,
                descriptor_sha256=checkpoint.descriptor_sha256,
                descriptor_size=checkpoint.descriptor_size,
                created_at=now,
            ),
            source_job_id=source_job_id,
            source_descriptor_sha256=checkpoint.descriptor_sha256,
            source_request_sha256=checkpoint.request_sha256,
            source_reference_sha256=resolved.reference_sha256,
        )

    @staticmethod
    def _capture_admission_scope(*, owner: str | None, admission: CaptureAdmission) -> str:
        if owner is not None and (not isinstance(owner, str) or not owner):
            raise ValueError("Invalid capture admission owner")
        if (
            not isinstance(admission, CaptureAdmission)
            or not isinstance(admission.operation, str)
            or admission.operation
            not in {"capture", "reprocess", "batch", "crawl", "crawl_resume", "bundle_import"}
            or any(
                not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None
                for value in (admission.key_sha256, admission.request_sha256)
            )
        ):
            raise ValueError("Invalid capture admission identity")
        actor = current_owner()
        if actor is not None and actor != owner:
            raise CaptureAdmissionGone("Capture admission is unavailable for this owner")
        # JSON distinguishes the anonymous namespace from every possible owner
        # string, including literal "null" and strings containing delimiters.
        return json.dumps(owner, ensure_ascii=True, separators=(",", ":"))

    @staticmethod
    def _capture_admission_json(result: dict[str, Any], *, job_id: str) -> bytes:
        if (
            not isinstance(job_id, str)
            or not job_id
            or not isinstance(result, dict)
            or ("job_id" in result and result["job_id"] != job_id)
            or ("new_job_id" in result and result["new_job_id"] != job_id)
            or ("batch_id" in result and result["batch_id"] != job_id)
            or ("crawl_id" in result and result["crawl_id"] != job_id)
        ):
            raise ValueError("Capture admission result conflicts with its target")
        try:
            encoded = bytearray()
            for part in json.JSONEncoder(
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).iterencode(result):
                if len(part) > CAPTURE_ADMISSION_RESULT_MAX_BYTES:
                    raise ValueError("Capture admission result exceeds its limit")
                encoded.extend(part.encode("utf-8"))
                if len(encoded) > CAPTURE_ADMISSION_RESULT_MAX_BYTES:
                    raise ValueError("Capture admission result exceeds its limit")
            payload = bytes(encoded)
            if json.loads(payload) != result:
                raise ValueError("Capture admission result must contain only JSON values")
            return payload
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise ValueError("Capture admission result must be bounded UTF-8 JSON") from None

    def _capture_admission_in_session(
        self,
        session: Session,
        *,
        owner: str | None,
        owner_scope: str,
        admission: CaptureAdmission,
    ) -> CaptureAdmissionReceipt | None:
        connection = session.connection()
        params = (owner_scope, admission.key_sha256)
        row = connection.exec_driver_sql(
            "SELECT owner_key, request_sha256, operation, job_id, result_sha256, result_size, "
            "length(result_json), typeof(result_json) FROM capture_admission_receipts "
            "WHERE owner_scope = ? AND key_sha256 = ?",
            params,
        ).first()
        if row is None:
            return None
        saved_owner, request_digest, operation, job_id, digest, size, actual_size, storage_type = (
            row
        )
        if saved_owner != owner:
            raise CaptureAdmissionGone("Capture admission owner is unavailable")
        if request_digest != admission.request_sha256 or operation != admission.operation:
            raise CaptureAdmissionConflict("Idempotency key already belongs to a different request")
        if not isinstance(job_id, str) or not job_id:
            raise CaptureAdmissionGone("Capture admission target is unavailable")
        crawl = None
        if operation in {"crawl", "crawl_resume"}:
            from app.crawl_store import CrawlStore

            try:
                crawl = CrawlStore.admission_target(connection, crawl_id=job_id, owner=owner)
            except (TypeError, ValueError, UnicodeError, RecursionError):
                raise CaptureAdmissionGone("Crawl admission target is unavailable") from None
            if crawl is None:
                raise CaptureAdmissionGone("Crawl admission target is unavailable")
        else:
            run = (
                session.get(BatchRunRecord, job_id)
                if operation == "batch"
                else session.get(RunRecord, job_id)
            )
            resource_kind = "batch" if operation == "batch" else "job"
            grant = session.get(ResourceOwner, f"{resource_kind}:{job_id}")
            if (
                run is None
                or run.owner_key != owner
                or (grant is None and owner is not None)
                or (grant is not None and grant.owner_key != owner)
            ):
                raise CaptureAdmissionGone("Capture admission target is unavailable")
            if operation == "batch":
                try:
                    if (
                        not isinstance(run, BatchRunRecord)
                        or self._batch_request_digest(run.request) != request_digest
                    ):
                        raise ValueError("Batch request identity changed")
                except (TypeError, ValueError, UnicodeError, RecursionError):
                    raise CaptureAdmissionGone("Batch admission request is unavailable") from None
        if (
            not isinstance(digest, str)
            or re.fullmatch(r"[a-f0-9]{64}", digest) is None
            or type(size) is not int
            or not 0 < size <= CAPTURE_ADMISSION_RESULT_MAX_BYTES
            or storage_type != "blob"
            or type(actual_size) is not int
            or actual_size != size
        ):
            raise CaptureAdmissionGone("Capture admission result is unavailable")
        # Size is checked before fetching the blob, within the same SQLite
        # snapshot. A damaged receipt is consumed, never treated as a cache miss.
        payload = connection.exec_driver_sql(
            "SELECT result_json FROM capture_admission_receipts "
            "WHERE owner_scope = ? AND key_sha256 = ?",
            params,
        ).scalar_one()
        if not isinstance(payload, bytes) or hashlib.sha256(payload).hexdigest() != digest:
            raise CaptureAdmissionGone("Capture admission result is unavailable")
        try:
            result = json.loads(payload)
            if self._capture_admission_json(result, job_id=job_id) != payload:
                raise ValueError("Capture admission result is not canonical")
            if operation == "batch" and result != {"batch_id": job_id}:
                raise ValueError("Batch admission result conflicts with its parent")
            if operation == "bundle_import":
                if (
                    not isinstance(run, RunRecord)
                    or run.status != "DONE"
                    or result.get("schema") != "mdwb.bundle-import.v1"
                    or result.get("job_id") != job_id
                    or result.get("url") != run.url
                    or result.get("bundle_sha256") != request_digest
                    or not isinstance(run.manifest_sha256, str)
                ):
                    raise ValueError("Imported capture receipt conflicts with its run")
                path = self._paths_for_record(run).manifest_path
                size = path.stat().st_size
                if size > CAPTURE_MANIFEST_MAX_BYTES:
                    raise ValueError("Imported capture publication exceeds its limit")
                manifest = json.loads(
                    self._read_capture_source_file(
                        path,
                        size=size,
                        sha256=run.manifest_sha256,
                    ),
                    object_pairs_hook=_unique_fields,
                )
                provenance = manifest.get("bundle_import") if isinstance(manifest, dict) else None
                if (
                    not isinstance(provenance, dict)
                    or provenance.get("bundle_sha256") != request_digest
                ):
                    raise ValueError("Imported capture publication is unavailable")
            if operation in {"crawl", "crawl_resume"}:
                from app.crawl_store import CrawlStore

                expected_crawl = {
                    "crawl_id": job_id,
                    "configuration_sha256": (
                        CrawlStore.admission_configuration_digest(crawl.config, crawl.options)
                        if crawl is not None
                        else None
                    ),
                }
                if operation == "crawl_resume" and crawl is not None:
                    expected_crawl.update(
                        source_crawl_id=crawl.source_crawl_id, reused_pages=crawl.reused_pages
                    )
                    if not crawl.source_crawl_id or type(result.get("reused_pages")) is not int:
                        raise ValueError("Crawl continuation lineage is invalid")
                if crawl is None or result != expected_crawl:
                    raise ValueError("Crawl admission result conflicts with its parent")
        except (TypeError, ValueError, UnicodeError, RecursionError, OSError):
            raise CaptureAdmissionGone("Capture admission result is unavailable") from None
        return CaptureAdmissionReceipt(job_id=job_id, result=result)

    def fetch_capture_admission(
        self,
        *,
        owner: str | None,
        admission: CaptureAdmission,
    ) -> CaptureAdmissionReceipt | None:
        """Replay only an intact receipt whose original target is still owned."""
        owner_scope = self._capture_admission_scope(owner=owner, admission=admission)
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            return self._capture_admission_in_session(
                session,
                owner=owner,
                owner_scope=owner_scope,
                admission=admission,
            )

    @staticmethod
    def _batch_request_digest(request: dict[str, Any]) -> str:
        """Use the public operation fingerprint without importing the job manager."""
        digest = hashlib.sha256()
        size = 0
        for part in json.JSONEncoder(
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).iterencode({"operation": "batch", "source_job_id": None, "request": request}):
            if len(part) > BATCH_REQUEST_MAX_BYTES:
                raise ValueError("Batch request exceeds its limit")
            encoded = part.encode("utf-8")
            size += len(encoded)
            if size > BATCH_REQUEST_MAX_BYTES:
                raise ValueError("Batch request exceeds its limit")
            digest.update(encoded)
        return digest.hexdigest()

    @staticmethod
    def _batch_error(error: str) -> str:
        """Bound caller-supplied safe diagnostics; never stringify provider errors."""
        if not isinstance(error, str):
            raise ValueError("Batch errors must be strings")
        value = " ".join(
            "".join(
                character if character.isprintable() else " "
                for character in error[:BATCH_ERROR_MAX_CHARS]
            ).split()
        )
        return value or "Capture admission failed"

    @staticmethod
    def _bind_child_ocr(options: dict[str, Any], local_backend: str | None) -> dict[str, Any]:
        """Pin a deferred child after validating its original public request."""
        policy = options.get("ocr_policy")
        selected = policy.casefold() if isinstance(policy, str) else None
        if local_backend is not None:
            if local_backend not in ("tesseract", "focr") or (
                policy is not None and selected != local_backend
            ):
                raise ValueError(
                    f"The server is configured for local {local_backend} captures only"
                )
            selected = local_backend
        if selected in ("tesseract", "focr"):
            return {**options, "ocr_policy": selected}
        return options

    @staticmethod
    def _batch_submission(
        request: dict[str, Any],
        items: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Freeze a bounded ledger, including expanded per-member requests."""
        from app.schemas import JobCreateRequest

        if (
            not isinstance(request, dict)
            or not isinstance(items, list)
            or not 1 <= len(items) <= BATCH_MEMBER_LIMIT
        ):
            raise ValueError("A batch requires between 1 and 200 members")
        try:
            encoded = bytearray()
            for part in json.JSONEncoder(
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).iterencode({"request": request, "items": items}):
                if len(part) > BATCH_REQUEST_MAX_BYTES:
                    raise ValueError("Batch request exceeds its limit")
                encoded.extend(part.encode("utf-8"))
                if len(encoded) > BATCH_REQUEST_MAX_BYTES:
                    raise ValueError("Batch request exceeds its limit")
            frozen = json.loads(encoded)
            if frozen != {"request": request, "items": items}:
                raise ValueError("Batch request must contain only JSON values")
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise ValueError("Batch request must be bounded UTF-8 JSON") from None
        saved_request, saved_items = frozen["request"], frozen["items"]
        if saved_request.get("urls") != [
            item.get("url") for item in saved_items if isinstance(item, dict)
        ]:
            raise ValueError("Batch members must preserve the requested URL order")
        for item in saved_items:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                raise ValueError("Batch members must contain a URL")
            child = item.get("request")
            if child is None:
                if not isinstance(item.get("error"), str) or not item["error"].strip():
                    raise ValueError("Invalid batch members require an admission error")
                item["error"] = "Invalid capture URL or options"
            elif (
                not isinstance(child, dict)
                or item.get("error") is not None
                or JobCreateRequest.model_validate(child).model_dump(mode="json") != child
                or child["url"] != item["url"].strip()
                or any(
                    child.get(key) != value for key, value in saved_request.items() if key != "urls"
                )
            ):
                raise ValueError("Batch member conflicts with its validated request")
        return saved_request, saved_items

    @staticmethod
    def _batch_granted_statement() -> SelectOfScalar[BatchRunRecord]:
        grants = select(ResourceOwner.resource).where(
            col(ResourceOwner.resource) == "batch:" + col(BatchRunRecord.id),
        )
        return select(BatchRunRecord).where(
            or_(
                col(BatchRunRecord.owner_key).is_(None) & ~grants.exists(),
                grants.where(
                    col(ResourceOwner.owner_key) == col(BatchRunRecord.owner_key)
                ).exists(),
            )
        )

    @staticmethod
    def _batch_parent_in_session(
        session: Session,
        *,
        batch_id: str,
        owner: str | None,
    ) -> BatchRunRecord | None:
        actor = current_owner()
        if actor is not None and actor != owner:
            return None
        record = session.get(BatchRunRecord, batch_id)
        grant = session.get(ResourceOwner, f"batch:{batch_id}")
        if (
            record is None
            or record.owner_key != owner
            or (grant is None and owner is not None)
            or (grant is not None and grant.owner_key != owner)
        ):
            return None
        return record

    def reserve_batch(
        self,
        *,
        owner: str | None,
        admission: CaptureAdmission,
        request: dict[str, Any],
        items: list[dict[str, Any]],
        limit: int,
        local_ocr_backend: str | None = None,
    ) -> str:
        """Commit the complete ordered frontier and consume its caller key once."""
        owner_scope = self._capture_admission_scope(owner=owner, admission=admission)
        if admission.operation != "batch":
            raise ValueError("Batch admission requires a batch identity")
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            receipt = self._capture_admission_in_session(
                session,
                owner=owner,
                owner_scope=owner_scope,
                admission=admission,
            )
            if receipt is not None:
                parent = session.get(BatchRunRecord, receipt.job_id)
                if parent is None or parent.request != request:
                    raise CaptureAdmissionConflict(
                        "Idempotency key already belongs to a different batch"
                    )
                return receipt.job_id
            if type(limit) is not int or limit < 1:
                raise ValueError("Batch admission limit must be a positive integer")
            saved_request, saved_items = self._batch_submission(request, items)
            if self._batch_request_digest(saved_request) != admission.request_sha256:
                raise ValueError("Batch request conflicts with its admission identity")
            # The parent keeps its exact public fingerprint for retries. Pending
            # members carry the effective route across capacity waits and restarts.
            for item in saved_items:
                if item.get("request") is not None:
                    item["request"] = self._bind_child_ocr(item["request"], local_ocr_backend)
            if local_ocr_backend is not None and saved_request.get("ocr_policy") is None:
                # The pinned string takes more space than JSON null in each slot.
                expanded = json.dumps(
                    {"request": saved_request, "items": saved_items},
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                if len(expanded.encode("utf-8")) > BATCH_REQUEST_MAX_BYTES:
                    raise ValueError("Batch request exceeds its limit")
            pending = (
                select(BatchMemberRecord.batch_id)
                .where(
                    col(BatchMemberRecord.batch_id) == col(BatchRunRecord.id),
                    col(BatchMemberRecord.admission_status) == "pending",
                )
                .exists()
            )
            active = self._batch_granted_statement().where(
                col(BatchRunRecord.cancel_requested).is_(False),
                pending,
            )
            count = session.exec(select(func.count()).select_from(active.subquery())).one()
            if count >= limit:
                raise DispatchCapacityError("Batch admission queue unavailable, retry later")
            batch_id = f"batch_{uuid4().hex}"
            now = datetime.now(timezone.utc)
            session.add(
                BatchRunRecord(
                    id=batch_id,
                    owner_key=owner,
                    request=saved_request,
                    created_at=now,
                )
            )
            session.flush()
            for ordinal, item in enumerate(saved_items):
                valid = item.get("request") is not None
                session.add(
                    BatchMemberRecord(
                        batch_id=batch_id,
                        ordinal=ordinal,
                        url=item["url"],
                        request=item.get("request"),
                        job_id=uuid4().hex if valid else None,
                        admission_status="pending" if valid else "failed",
                        error=None if valid else item["error"],
                    )
                )
            if owner is not None:
                session.add(ResourceOwner(resource=f"batch:{batch_id}", owner_key=owner))
            payload = self._capture_admission_json({"batch_id": batch_id}, job_id=batch_id)
            session.add(
                CaptureAdmissionRecord(
                    owner_scope=owner_scope,
                    key_sha256=admission.key_sha256,
                    owner_key=owner,
                    request_sha256=admission.request_sha256,
                    operation="batch",
                    job_id=batch_id,
                    result_json=payload,
                    result_size=len(payload),
                    result_sha256=hashlib.sha256(payload).hexdigest(),
                    created_at=now,
                )
            )
            session.commit()
            return batch_id

    def _batch_snapshot_in_session(
        self,
        session: Session,
        record: BatchRunRecord,
    ) -> dict[str, Any]:
        rows = session.exec(
            select(BatchMemberRecord, RunRecord, ResourceOwner)
            .outerjoin(RunRecord, col(RunRecord.id) == col(BatchMemberRecord.job_id))
            .outerjoin(
                ResourceOwner,
                col(ResourceOwner.resource)
                == literal("job:").concat(col(BatchMemberRecord.job_id)),
            )
            .where(col(BatchMemberRecord.batch_id) == record.id)
            .order_by(col(BatchMemberRecord.ordinal))
        ).all()
        items: list[dict[str, Any]] = []
        counts = dict.fromkeys(
            (
                "pending",
                "admitted",
                "failed",
                "cancelled",
                "unavailable",
                "cache_hits",
                "queued",
                "completed",
                "active",
            ),
            0,
        )
        for member, run, grant in rows:
            admission_status = member.admission_status
            state = {"pending": "PENDING", "failed": "FAILED", "cancelled": "CANCELLED"}.get(
                admission_status
            )
            error = member.error
            cache_hit = False
            if admission_status == "admitted":
                counts["admitted"] += 1
                if (
                    run is None
                    or run.owner_key != record.owner_key
                    or (grant is None and record.owner_key is not None)
                    or (grant is not None and grant.owner_key != record.owner_key)
                ):
                    admission_status, state = "unavailable", "UNAVAILABLE"
                    error = "The original capture is no longer available"
                    counts["unavailable"] += 1
                    counts["failed"] += 1
                else:
                    state = run.status
                    cache_hit = bool(run.cache_hit)
                    if state == "DONE":
                        counts["completed"] += 1
                    elif state == "FAILED":
                        counts["failed"] += 1
                        error = "Capture failed; inspect the owned job for details"
                    elif state == "CANCELLED":
                        counts["cancelled"] += 1
                        error = "Capture was cancelled"
                    else:
                        counts["active"] += 1
                counts["cache_hits" if cache_hit else "queued"] += 1
            elif admission_status in {"pending", "failed", "cancelled"}:
                counts[admission_status] += 1
            else:
                admission_status, state = "unavailable", "UNAVAILABLE"
                error = "Batch member admission is unavailable"
                counts["unavailable"] += 1
                counts["failed"] += 1
            items.append(
                {
                    "index": member.ordinal,
                    "url": member.url,
                    "job_id": member.job_id,
                    "admission_status": admission_status,
                    "state": state,
                    "cache_hit": cache_hit,
                    "error": error,
                }
            )
        if counts["pending"] or counts["active"]:
            state = "running"
        elif record.cancel_requested or (items and counts["cancelled"] == len(items)):
            state = "cancelled"
        elif counts["failed"] or counts["cancelled"] or not items:
            state = "failed"
        else:
            state = "completed"
        created = record.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return {
            "batch_id": record.id,
            "created_at": created.isoformat(),
            "state": state,
            "cancel_requested": record.cancel_requested,
            "submitted": len(items),
            **counts,
            "items": items,
        }

    def fetch_batch(self, *, batch_id: str, owner: str | None) -> dict[str, Any] | None:
        """Read the ordered parent and child states in one ownership-scoped snapshot."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            record = self._batch_parent_in_session(session, batch_id=batch_id, owner=owner)
            return self._batch_snapshot_in_session(session, record) if record is not None else None

    def list_batches(
        self,
        *,
        owner: str | None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Batch page limit must be between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise ValueError("Batch page offset must be nonnegative")
        actor = current_owner()
        if actor is not None and actor != owner:
            return [], 0
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            statement = self._batch_granted_statement().where(
                col(BatchRunRecord.owner_key) == owner
            )
            count = session.exec(select(func.count()).select_from(statement.subquery())).one()
            rows = session.exec(
                statement.order_by(
                    col(BatchRunRecord.created_at).desc(),
                    col(BatchRunRecord.id),
                )
                .offset(offset)
                .limit(limit)
            ).all()
            return [self._batch_snapshot_in_session(session, row) for row in rows], count

    def pending_batch_members(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """Read bounded service candidates; revoked parents never admit more work."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Batch scan limit must be between 1 and 1000")
        if type(offset) is not int or offset < 0:
            raise ValueError("Batch scan offset must be nonnegative")
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            parents = self._batch_granted_statement().where(
                col(BatchRunRecord.cancel_requested).is_(False)
            )
            actor = current_owner()
            if actor is not None:
                parents = parents.where(col(BatchRunRecord.owner_key) == actor)
            parent_ids = parents.with_only_columns(col(BatchRunRecord.id))
            rows = session.exec(
                select(BatchMemberRecord, BatchRunRecord.owner_key)
                .join(BatchRunRecord, col(BatchRunRecord.id) == col(BatchMemberRecord.batch_id))
                .where(
                    col(BatchMemberRecord.batch_id).in_(parent_ids),
                    col(BatchMemberRecord.admission_status) == "pending",
                )
                .order_by(
                    col(BatchRunRecord.created_at),
                    col(BatchRunRecord.id),
                    col(BatchMemberRecord.ordinal),
                )
                .offset(offset)
                .limit(limit)
            ).all()
            return [
                {
                    "batch_id": member.batch_id,
                    "ordinal": member.ordinal,
                    "job_id": member.job_id,
                    "owner": owner,
                    "request": member.request,
                }
                for member, owner in rows
            ]

    def pending_batch_cancellations(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Recover committed cancellation intent independently of the dispatch backend."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Batch cancellation scan limit must be between 1 and 1000")
        if type(offset) is not int or offset < 0:
            raise ValueError("Batch cancellation scan offset must be nonnegative")
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            parents = self._batch_granted_statement().where(
                col(BatchRunRecord.cancel_requested).is_(True)
            )
            actor = current_owner()
            if actor is not None:
                parents = parents.where(col(BatchRunRecord.owner_key) == actor)
            parent_ids = parents.with_only_columns(col(BatchRunRecord.id))
            grants = select(ResourceOwner.resource).where(
                col(ResourceOwner.resource) == "job:" + col(RunRecord.id),
            )
            rows = session.exec(
                select(BatchMemberRecord.job_id, BatchRunRecord.owner_key)
                .join(BatchRunRecord, col(BatchRunRecord.id) == col(BatchMemberRecord.batch_id))
                .join(RunRecord, col(RunRecord.id) == col(BatchMemberRecord.job_id))
                .join(CaptureDispatch, col(CaptureDispatch.job_id) == col(RunRecord.id))
                .where(
                    col(BatchMemberRecord.batch_id).in_(parent_ids),
                    col(BatchMemberRecord.admission_status) == "admitted",
                    col(RunRecord.owner_key).is_not_distinct_from(col(BatchRunRecord.owner_key)),
                    col(RunRecord.status).not_in(("DONE", "FAILED", "CANCELLED")),
                    col(CaptureDispatch.cancel_reason).is_not(None),
                    or_(
                        col(RunRecord.owner_key).is_(None) & ~grants.exists(),
                        grants.where(
                            col(ResourceOwner.owner_key) == col(RunRecord.owner_key)
                        ).exists(),
                    ),
                )
                .order_by(
                    col(BatchRunRecord.created_at),
                    col(BatchRunRecord.id),
                    col(BatchMemberRecord.ordinal),
                )
                .offset(offset)
                .limit(limit)
            ).all()
            return [{"job_id": job_id, "owner": owner} for job_id, owner in rows]

    def fail_batch_member(
        self,
        *,
        batch_id: str,
        ordinal: int,
        owner: str | None,
        error: str,
    ) -> None:
        safe_error = self._batch_error(error)
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            parent = self._batch_parent_in_session(session, batch_id=batch_id, owner=owner)
            if parent is None:
                raise KeyError("Batch not found")
            member = session.get(BatchMemberRecord, (batch_id, ordinal))
            if member is None:
                raise KeyError("Batch member not found")
            if member.admission_status == "pending" and not parent.cancel_requested:
                member.admission_status, member.error = "failed", safe_error
                session.add(member)
                session.commit()

    def cancel_batch(self, *, batch_id: str, owner: str | None) -> list[str]:
        """Cancel pending slots and persist admitted children's cancellation together."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            parent = self._batch_parent_in_session(session, batch_id=batch_id, owner=owner)
            if parent is None:
                raise KeyError("Batch not found")
            members = session.exec(
                select(BatchMemberRecord)
                .where(
                    col(BatchMemberRecord.batch_id) == batch_id,
                )
                .order_by(col(BatchMemberRecord.ordinal))
            ).all()
            job_ids: list[str] = []
            changed = False
            for member in members:
                if member.admission_status == "pending":
                    member.admission_status, member.error = "cancelled", "Cancelled with batch"
                    session.add(member)
                    changed = True
                elif member.admission_status == "admitted" and member.job_id is not None:
                    run = session.get(RunRecord, member.job_id)
                    grant = session.get(ResourceOwner, f"job:{member.job_id}")
                    if (
                        run is None
                        or run.owner_key != owner
                        or (grant is None and owner is not None)
                        or (grant is not None and grant.owner_key != owner)
                        or run.status in {"DONE", "FAILED", "CANCELLED"}
                    ):
                        continue
                    job_ids.append(member.job_id)
                    changed = True
                    dispatch = session.get(CaptureDispatch, member.job_id)
                    if dispatch is not None and dispatch.cancel_reason is None:
                        dispatch.cancel_reason = "cancelled with batch"
                        session.add(dispatch)
                        if run.status == "QUEUED":
                            self._finish_dispatch(session, run, "CANCELLED", dispatch.cancel_reason)
                        else:
                            self._append_event_in_session(
                                session,
                                job_id=member.job_id,
                                owner=owner,
                                payload={
                                    "event": "cancellation_requested",
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                    "data": {"reason": dispatch.cancel_reason},
                                },
                            )
            if changed:
                parent.cancel_requested = True
                session.add(parent)
                session.commit()
            return job_ids

    def reserve_dispatch(
        self,
        *,
        job_id: str,
        owner: str | None,
        request: dict[str, Any],
        cache_key: str,
        snapshot: dict[str, Any],
        limit: int,
        backend: str = "redis",
        source_job_id: str | None = None,
        prepared_source: PreparedCaptureSourceAdmission | None = None,
        admission: CaptureAdmission | None = None,
        admission_result: dict[str, Any] | None = None,
        batch_member: tuple[str, int] | None = None,
        batch_request: dict[str, Any] | None = None,
        webhooks: Sequence[tuple[str, Sequence[str]]] = (),
    ) -> bool:
        """Commit admission once, or reuse an identical stable child reservation."""
        if len(webhooks) > WEBHOOK_REGISTRATIONS_PER_JOB:
            raise ValueError("This job has reached its webhook subscription limit")
        if backend not in {"local", "redis"}:
            raise ValueError("Capture backend must be local or redis")
        owner_scope = None
        admission_payload = None
        if admission is not None:
            owner_scope = self._capture_admission_scope(owner=owner, admission=admission)
            if admission.operation in {"batch", "crawl"}:
                raise ValueError("A collection receipt must target its collection parent")
            if admission_result is None:
                raise ValueError("Capture admission requires its response metadata")
            admission_payload = self._capture_admission_json(admission_result, job_id=job_id)
        elif admission_result is not None:
            raise ValueError("Capture admission metadata requires an admission identity")
        if batch_member is None:
            if batch_request is not None:
                raise ValueError("Batch request requires its member identity")
        elif (
            not isinstance(batch_member, tuple)
            or len(batch_member) != 2
            or not isinstance(batch_member[0], str)
            or not batch_member[0]
            or type(batch_member[1]) is not int
            or not 0 <= batch_member[1] < BATCH_MEMBER_LIMIT
            or not isinstance(batch_request, dict)
            or admission is not None
            or prepared_source is not None
        ):
            raise ValueError("Invalid batch member admission")
        identity = None
        reprocess_digest = None
        if prepared_source is not None:
            checkpoint = prepared_source.checkpoint
            record = prepared_source.run
            identity = self._capture_source_identity_from_checkpoint(checkpoint)
            reprocess_digest = prepared_source.source_descriptor_sha256
            if (
                source_job_id is not None
                or prepared_source.source_job_id == job_id
                or record.id != job_id
                or checkpoint.job_id != job_id
                or record.owner_key != owner
                or checkpoint.owner_key != owner
                or record.url != request["url"]
                or checkpoint.url != record.url
                or record.profile_id != request.get("profile_id")
                or checkpoint.profile_id != record.profile_id
                or record.cache_key != cache_key
                or identity["capture_cache_key"] != cache_key
                or identity["request"] != request
                or identity.get("reprocess_source_sha256") != reprocess_digest
                or record.status != "QUEUED"
                or record.finished_at is not None
                or record.cache_hit
                or record.cache_source_job_id is not None
                or record.cache_invalidated
                or list(record.tags or []) != request.get("tags", [])
            ):
                raise ValueError("Prepared capture source conflicts with its admission")
            root = self._capture_source_file(
                self.config.cache_root.resolve(),
                checkpoint.artifact_root,
            )
            target_root = self._paths_for_record(record).root.resolve()
            if not root.resolve().is_relative_to(target_root / "capture-source"):
                raise ValueError("Prepared capture source must have independent target artifacts")
            self._read_capture_source_payload(checkpoint=checkpoint, identity=identity)
        now = datetime.now(timezone.utc)
        with self.session() as session:
            conn = session.connection()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            receipt = None
            if admission is not None and owner_scope is not None:
                receipt = self._capture_admission_in_session(
                    session,
                    owner=owner,
                    owner_scope=owner_scope,
                    admission=admission,
                )
                if receipt is not None and (
                    receipt.job_id != job_id or receipt.result != admission_result
                ):
                    raise CaptureAdmissionConflict(
                        "Idempotency key already belongs to another admission"
                    )
            existing = session.get(RunRecord, job_id)
            dispatch = session.get(CaptureDispatch, job_id)
            member = None
            if batch_member is not None:
                batch_id, ordinal = batch_member
                parent = self._batch_parent_in_session(session, batch_id=batch_id, owner=owner)
                if parent is None:
                    raise CaptureAdmissionGone("The batch is no longer available")
                if parent.cancel_requested:
                    raise ValueError("The batch was cancelled")
                member = session.get(BatchMemberRecord, (batch_id, ordinal))
                if (
                    member is None
                    or member.job_id != job_id
                    or member.request != batch_request
                    or member.admission_status not in {"pending", "admitted"}
                    or batch_request is None
                    or set(request) != set(batch_request)
                    or any(
                        request[key] != value
                        for key, value in batch_request.items()
                        if key not in {"ocr_policy", "long_side_px", "tags"}
                    )
                    or request.get("tags") != list(dict.fromkeys(batch_request.get("tags", [])))
                    or (
                        not (
                            request.get("ocr_policy") in ("focr", "tesseract")
                            and (
                                batch_request.get("ocr_policy") is None
                                or str(batch_request["ocr_policy"]).casefold()
                                == request["ocr_policy"]
                            )
                            and batch_request.get("long_side_px")
                            in (None, request.get("long_side_px"))
                        )
                        and any(
                            request.get(key) != batch_request.get(key)
                            for key in ("ocr_policy", "long_side_px")
                        )
                    )
                ):
                    raise ValueError("Capture conflicts with its saved batch member")
                if member.admission_status == "pending" and (
                    existing is not None or dispatch is not None
                ):
                    raise ValueError("Pending batch member conflicts with an existing capture")
                if member.admission_status == "admitted":
                    grant = session.get(ResourceOwner, f"job:{job_id}")
                    if (
                        existing is None
                        or existing.owner_key != owner
                        or (grant is None and owner is not None)
                        or (grant is not None and grant.owner_key != owner)
                    ):
                        raise CaptureAdmissionGone(
                            "The original batch capture is no longer available"
                        )
            if existing is not None or dispatch is not None:
                if admission is not None and receipt is None:
                    raise CaptureAdmissionConflict(
                        "Capture target already belongs to another admission"
                    )
                if (
                    existing is None
                    or dispatch is None
                    or existing.owner_key != owner
                    or dispatch.request != request
                    or dispatch.backend != backend
                    or (prepared_source is not None and dispatch.cache_key != cache_key)
                    or dispatch.reprocess_source_sha256 != reprocess_digest
                ):
                    raise ValueError("Stable capture ID conflicts with an existing run")
                if prepared_source is not None:
                    checkpoint = session.get(CaptureSourceCheckpoint, job_id)
                    if (
                        checkpoint is None
                        or checkpoint.owner_key != owner
                        or checkpoint.request_sha256 != prepared_source.checkpoint.request_sha256
                        or checkpoint.descriptor_sha256 != reprocess_digest
                    ):
                        raise ValueError(
                            "Stable reprocessing ID conflicts with its source checkpoint"
                        )
                snapshot["manifest_path"] = existing.manifest_path
                snapshot["state"] = existing.status
                return False
            count = conn.exec_driver_sql(
                "SELECT count(*) FROM capture_dispatch d JOIN runs r ON r.id=d.job_id "
                "WHERE r.status NOT IN ('DONE','FAILED','CANCELLED')"
            ).scalar_one()
            if count >= limit:
                raise DispatchCapacityError("Capture queue unavailable, retry later")
            if source_job_id is not None:
                source = session.get(RunRecord, source_job_id)
                if (
                    backend != "local"
                    or source_job_id == job_id
                    or source is None
                    or source.owner_key != owner
                    or not request.get("reuse_cache", True)
                ):
                    raise ValueError("Capture cache source conflicts with its admission")
            if prepared_source is not None:
                if admission is not None and owner is not None:
                    source_grant = session.get(
                        ResourceOwner, f"job:{prepared_source.source_job_id}"
                    )
                    if source_grant is None or source_grant.owner_key != owner:
                        raise KeyError("Reprocessing source is unavailable")
                try:
                    resolved = self._resolve_capture_source_in_session(
                        session,
                        job_id=prepared_source.source_job_id,
                        owner=owner,
                    )
                except KeyError:
                    raise ValueError(
                        "Reprocessing admission lost its terminal source job"
                    ) from None
                source, checkpoint = resolved.run, resolved.checkpoint
                if (
                    resolved.reference_sha256 != prepared_source.source_reference_sha256
                    or checkpoint.descriptor_sha256 != reprocess_digest
                    or checkpoint.request_sha256 != prepared_source.source_request_sha256
                    or checkpoint.artifact_root == prepared_source.checkpoint.artifact_root
                ):
                    raise ValueError("Reprocessing admission lost its terminal source job")
                source_identity = self._capture_source_identity_from_checkpoint(checkpoint)
                if (
                    identity is None
                    or identity["profile_state_sha256"] != source_identity["profile_state_sha256"]
                    or normalize_capture_url(request["url"]) != normalize_capture_url(source.url)
                    or request.get("profile_id") != source.profile_id
                ):
                    raise ValueError("Reprocessing request conflicts with its frozen source")
                # Keep the caller's prepared models detached and usable after commit.
                record = RunRecord(**prepared_source.run.model_dump())
                paths = self._paths_for_record(record)
            else:
                record, paths = self._new_run(
                    job_id,
                    request["url"],
                    now,
                    request.get("profile_id"),
                    owner,
                    cache_key,
                    request["tags"],
                    None,
                )
            record.status = "QUEUED"
            record.cache_source_job_id = source_job_id
            session.add(record)
            session.flush()
            session.add(
                CaptureDispatch(
                    job_id=job_id,
                    request=request,
                    cache_key=cache_key,
                    backend=backend,
                    reprocess_source_sha256=reprocess_digest,
                )
            )
            if prepared_source is not None:
                session.add(CaptureSourceCheckpoint(**prepared_source.checkpoint.model_dump()))
            if owner:
                session.add(ResourceOwner(resource=f"job:{job_id}", owner_key=owner))
            if admission is not None and owner_scope is not None and admission_payload is not None:
                session.add(
                    CaptureAdmissionRecord(
                        owner_scope=owner_scope,
                        key_sha256=admission.key_sha256,
                        owner_key=owner,
                        request_sha256=admission.request_sha256,
                        operation=admission.operation,
                        job_id=job_id,
                        result_json=admission_payload,
                        result_size=len(admission_payload),
                        result_sha256=hashlib.sha256(admission_payload).hexdigest(),
                        created_at=now,
                    )
                )
            if member is not None:
                member.admission_status, member.error = "admitted", None
                session.add(member)
            # Registration, the job receipt, and any QUEUED deliveries share
            # the very first commit, even for an immediate cache hit. Existing
            # admissions return above, so retries never add subscriptions.
            if webhooks:
                first_id = self._next_webhook_id(session)
                for offset, (url, events) in enumerate(webhooks):
                    session.add(
                        WebhookRecord(
                            id=first_id + offset,
                            job_id=job_id,
                            url=url,
                            events=list(events),
                        )
                    )
            session.flush()
            snapshot["manifest_path"] = str(paths.manifest_path)
            self._append_event_in_session(
                session,
                job_id=job_id,
                owner=owner,
                payload={
                    "event": "snapshot",
                    "snapshot": dict(snapshot),
                    "timestamp": now.isoformat(),
                },
            )
            session.commit()

        return True

    def pending_dispatches(
        self, *, backend: str = "redis", limit: int = 100, offset: int = 0
    ) -> list[tuple[str, str | None, dict[str, Any], str]]:
        """Read a bounded, oldest-first page for exactly one execution backend."""
        if backend not in {"local", "redis"}:
            raise ValueError("Capture backend must be local or redis")
        if not 1 <= limit <= 1000:
            raise ValueError("Dispatch scan limit must be between 1 and 1000")
        if offset < 0:
            raise ValueError("Dispatch scan offset must be nonnegative")
        with self.session() as session:
            rows = session.exec(
                select(
                    CaptureDispatch.job_id,
                    RunRecord.owner_key,
                    CaptureDispatch.request,
                    CaptureDispatch.cache_key,
                )
                .join(RunRecord, col(RunRecord.id) == CaptureDispatch.job_id)
                .where(
                    CaptureDispatch.backend == backend,
                    col(RunRecord.status).in_(("QUEUED", "CAPTURING")),
                )
                .order_by(col(RunRecord.started_at), col(CaptureDispatch.job_id))
                .limit(limit)
                .offset(offset)
            )
            return [(job_id, owner, options, key) for job_id, owner, options, key in rows]

    def has_dispatch(self, job_id: str) -> bool:
        with self.session() as session:
            return session.get(CaptureDispatch, job_id) is not None

    def dispatch_backend(self, job_id: str) -> str | None:
        with self.session() as session:
            dispatch = session.get(CaptureDispatch, job_id)
            return dispatch.backend if dispatch is not None else None

    def fetch_dispatch(
        self, job_id: str, *, owner: str | None
    ) -> tuple[dict[str, Any], str] | None:
        """Load the normalized request only for the exact durable run owner."""
        with self.session() as session:
            record = session.get(RunRecord, job_id)
            dispatch = session.get(CaptureDispatch, job_id)
            if record is None or record.owner_key != owner or dispatch is None:
                return None
            return dict(dispatch.request), dispatch.cache_key

    def reconcile_dispatch(
        self, job_id: str, *, delivery_error: str | None
    ) -> tuple[str | None, dict[str, Any], str] | None:
        """With the writer fenced, return the saved request or settle a terminal outcome."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            dispatch = session.get(CaptureDispatch, job_id)
            if not dispatch or not run or run.status not in {"QUEUED", "CAPTURING"}:
                return None
            if dispatch.cancel_reason is not None:
                self._finish_dispatch(session, run, "CANCELLED", dispatch.cancel_reason)
            elif delivery_error is not None:
                self._finish_dispatch(session, run, "FAILED", delivery_error)
            else:
                return run.owner_key, dict(dispatch.request), dispatch.cache_key
            session.commit()
            return None

    def request_dispatch_cancel(self, *, job_id: str, owner: str | None, reason: str) -> bool:
        """Accept durable cancellation atomically with terminal status changes.

        Active workers observe this intent even when Redis abort delivery is
        unavailable. Their run stays active until capture and admitted writes
        drain; a waiting dispatch can finish immediately.
        """
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            dispatch = session.get(CaptureDispatch, job_id)
            if (
                not run
                or not dispatch
                or run.owner_key != owner
                or run.status in {"DONE", "FAILED", "CANCELLED"}
            ):
                return False
            if dispatch.cancel_reason is not None:
                return True
            dispatch.cancel_reason = reason
            session.add(dispatch)
            waiting = run.status == "QUEUED"
            if waiting:
                self._finish_dispatch(session, run, "CANCELLED", reason)
            else:
                self._append_event_in_session(
                    session,
                    job_id=job_id,
                    owner=owner,
                    payload={
                        "event": "cancellation_requested",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "data": {"reason": reason},
                    },
                )
            session.commit()
            return True

    def dispatch_cancel_reason(self, job_id: str) -> str | None:
        with self.session() as session:
            dispatch = session.get(CaptureDispatch, job_id)
            return dispatch.cancel_reason if dispatch is not None else None

    @staticmethod
    def _local_cancel_reason(session: Session, job_id: str) -> str | None:
        event = session.exec(
            select(JobEventRecord)
            .where(
                JobEventRecord.job_id == job_id,
                col(JobEventRecord.payload)["event"].as_string() == "cancellation_requested",
            )
            .order_by(col(JobEventRecord.sequence))
            .limit(1)
        ).first()
        return event.payload["data"]["reason"] if event is not None else None

    def local_cancel_reason(self, job_id: str) -> str | None:
        """Read local cancellation from the canonical journal, without a queue dispatch."""
        with self.session() as session:
            return self._local_cancel_reason(session, job_id)

    def request_local_cancel(self, *, job_id: str, owner: str | None, reason: str) -> bool:
        """Accept local intent without claiming that its artifact writer has stopped.

        An initial snapshot also identifies an admitted capture while allocation
        or an in-flight cache source is pending. Terminal journal entries prevent
        a metadata-purged job from being mistaken for such an admission.
        """
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            previous = session.exec(
                select(JobEventRecord)
                .where(
                    JobEventRecord.job_id == job_id,
                    col(JobEventRecord.payload)["event"].as_string() == "snapshot",
                )
                .order_by(col(JobEventRecord.sequence).desc())
                .limit(1)
            ).first()
            terminal = {"DONE", "FAILED", "CANCELLED"}
            if (
                session.get(CaptureDispatch, job_id) is not None
                or (run is not None and (run.owner_key != owner or run.status in terminal))
                or (
                    run is None
                    and (
                        previous is None
                        or previous.scope_key != (owner or "")
                        or previous.payload["snapshot"].get("state") in terminal
                        or self._local_admission_snapshot(session, job_id=job_id, owner=owner)
                        is None
                    )
                )
                or self._local_cancel_reason(session, job_id) is not None
            ):
                return False
            self._append_event_in_session(
                session,
                job_id=job_id,
                owner=owner,
                payload={
                    "event": "cancellation_requested",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "data": {"reason": reason},
                },
            )
            session.commit()
            return True

    def reconcile_local_cancel(self, *, job_id: str, owner: str | None) -> bool:
        """Finalize accepted intent only while the caller owns the OS writer fence."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            previous = session.exec(
                select(JobEventRecord)
                .where(
                    JobEventRecord.job_id == job_id,
                    col(JobEventRecord.payload)["event"].as_string() == "snapshot",
                )
                .order_by(col(JobEventRecord.sequence).desc())
                .limit(1)
            ).first()
            if (
                session.get(CaptureDispatch, job_id) is not None
                or (
                    run is not None
                    and (run.owner_key != owner or run.status in {"DONE", "FAILED", "CANCELLED"})
                )
                or previous is None
                or previous.scope_key != (owner or "")
                or previous.payload["snapshot"].get("state") in {"DONE", "FAILED", "CANCELLED"}
                or (
                    run is None
                    and self._local_admission_snapshot(session, job_id=job_id, owner=owner) is None
                )
            ):
                return False
            reason = self._local_cancel_reason(session, job_id)
            if reason is None:
                return False
            now = datetime.now(timezone.utc)
            if run is not None:
                run.status = "CANCELLED"
                run.finished_at = now
                session.add(run)
            self._append_event_in_session(
                session,
                job_id=job_id,
                owner=owner,
                payload={
                    "event": "snapshot",
                    "timestamp": now.isoformat(),
                    "snapshot": {
                        **previous.payload["snapshot"],
                        "state": "CANCELLED",
                        "error": reason,
                    },
                },
            )
            session.commit()
            return True

    def _finish_dispatch(self, session: Session, run: RunRecord, state: str, error: str) -> None:
        previous = session.exec(
            select(JobEventRecord)
            .where(JobEventRecord.job_id == run.id)
            .where(col(JobEventRecord.payload)["event"].as_string() == "snapshot")
            .order_by(col(JobEventRecord.sequence).desc())
            .limit(1)
        ).one()
        now = datetime.now(timezone.utc)
        run.status = state
        run.finished_at = now
        session.add(run)
        self._append_event_in_session(
            session,
            job_id=run.id,
            owner=run.owner_key,
            payload={
                "event": "snapshot",
                "timestamp": now.isoformat(),
                "snapshot": {**previous.payload["snapshot"], "state": state, "error": error},
            },
        )

    def fail_dispatch_setup(
        self, *, job_id: str, owner: str | None, error: str, request: dict[str, Any] | None = None
    ) -> None:
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            dispatch = session.get(CaptureDispatch, job_id)
            if (
                run
                and dispatch
                and run.owner_key == owner
                and run.status in {"CAPTURING", "QUEUED"}
                and (request is None or dispatch.request == request)
            ):
                self._finish_dispatch(
                    session,
                    run,
                    "CANCELLED" if dispatch.cancel_reason is not None else "FAILED",
                    dispatch.cancel_reason if dispatch.cancel_reason is not None else error,
                )
                session.commit()

    def claim_dispatch(
        self,
        *,
        job_id: str,
        owner: str | None,
        request: dict[str, Any],
        recover_interrupted: bool,
        expected_backend: str = "redis",
    ) -> bool:
        if expected_backend not in {"local", "redis"}:
            raise ValueError("Capture backend must be local or redis")
        with self.session() as session:
            conn = session.connection()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            dispatch = session.get(CaptureDispatch, job_id)
            if not dispatch:
                return False
            run = session.get(RunRecord, job_id)
            if (
                run is None
                or run.owner_key != owner
                or dispatch.request != request
                or dispatch.backend != expected_backend
            ):
                raise ValueError("Queued capture conflicts with its admission")
            if run.status not in {"QUEUED", "CAPTURING"}:
                return False
            if dispatch.cancel_reason is not None:
                self._finish_dispatch(session, run, "CANCELLED", dispatch.cancel_reason)
                session.commit()
                return False
            if run.status == "CAPTURING" and recover_interrupted:
                fresh, _ = self._new_run(
                    job_id,
                    run.url,
                    datetime.now(timezone.utc),
                    run.profile_id,
                    owner,
                    dispatch.cache_key,
                    run.tags,
                    run.purge_at,
                )
                for field in RunRecord.model_fields:
                    if field not in {"id", "owner_key", "started_at", "cache_source_job_id"}:
                        setattr(run, field, getattr(fresh, field))
                if dispatch.backend == "redis":
                    # A partial worker clone may have pointed at a source that
                    # has since expired. The new claim selects its own source.
                    run.cache_source_job_id = None
                for table in (
                    "section_embeddings",
                    "section_embedding_meta",
                    "section_embedding_sources",
                    "links",
                ):
                    conn.exec_driver_sql(f"DELETE FROM {table} WHERE run_id = ?", (job_id,))
            elif run.status != "QUEUED":
                return False
            run.status = "CAPTURING"
            run.cache_key = dispatch.cache_key
            session.add(run)
            session.commit()
            return True

    def upgrade_dispatch_cache_key(
        self, *, job_id: str, previous_key: str, current_key: str
    ) -> None:
        """Move an exclusively claimed reservation to its worker's artifact identity."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            dispatch = session.get(CaptureDispatch, job_id)
            if (
                run is None
                or run.status != "CAPTURING"
                or dispatch is None
                or (run.cache_key != previous_key or dispatch.cache_key != previous_key)
            ):
                raise ValueError("Capture cache key conflicts with its durable claim")
            dispatch.cache_key = current_key
            run.cache_key = current_key
            # A local follower admitted under the old pipeline cannot reuse
            # that source's output. Current-key cache lookup runs after this.
            run.cache_source_job_id = None
            session.commit()

    def set_tags(self, *, job_id: str, tags: list[str]) -> None:
        """Replace the tag set on a run (idempotent)."""
        with self.session() as session:
            run = session.get(RunRecord, job_id)
            if run is None:
                return
            run.tags = list(tags)
            session.add(run)
            session.commit()

    def clear_capture_cache_source(self, *, job_id: str) -> None:
        """A fenced follower falling back to capture no longer reuses its source."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            if run is None or run.status in {"DONE", "FAILED", "CANCELLED"}:
                return
            run.cache_source_job_id = None
            run.cache_hit = False
            session.add(run)
            session.commit()

    def add_tag(self, *, job_id: str, tag: str) -> None:
        """Append a single tag to a run's tag set."""
        with self.session() as session:
            run = session.get(RunRecord, job_id)
            if run is None:
                return
            current = list(run.tags or [])
            if tag not in current:
                current.append(tag)
            run.tags = current
            session.add(run)
            session.commit()

    @staticmethod
    def _run_listing_statement(
        *,
        state: str | None,
        profile_id: str | None,
        owner: str | None,
        enforce_owner: bool,
        url_contains: str | None,
        cache_hit: bool | None,
        tag: str | None,
    ) -> SelectOfScalar[RunRecord]:
        """Keep synchronous and asynchronous listing filters identical."""
        statement = select(RunRecord)
        scoped_owner = current_owner()
        if scoped_owner is None:
            scoped_owner = owner
        if scoped_owner is not None:
            statement = statement.where(col(RunRecord.owner_key) == scoped_owner)
        elif enforce_owner:
            statement = statement.where(col(RunRecord.owner_key).is_(None))
        if state:
            statement = statement.where(col(RunRecord.status) == state)
        if profile_id is not None:
            statement = statement.where(col(RunRecord.profile_id) == profile_id)
        if url_contains:
            statement = statement.where(col(RunRecord.url).contains(url_contains, autoescape=True))
        if tag:
            statement = statement.where(
                text(
                    "EXISTS (SELECT 1 FROM json_each(runs.tags) WHERE json_each.value = :tag)"
                ).bindparams(tag=tag)
            )
        if cache_hit is not None:
            statement = statement.where(col(RunRecord.cache_hit) == cache_hit)
        return statement

    def validate_crawl_scope(self, crawl_id: str, *, owner: str | None) -> None:
        """Read-only preflight for callers that must authorize before remote embedding."""
        from app.crawl_store import CrawlStore

        scoped_owner = current_owner()
        if scoped_owner is None:
            scoped_owner = owner
        with self.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN")
            CrawlStore.validate_search_scope(connection, crawl_id, owner=scoped_owner)

    @staticmethod
    def _owned_index_record(
        session: Session,
        *,
        job_id: str,
        owner: str | None,
    ) -> RunRecord:
        """Check both the capture and its current access grant in this transaction."""
        from app.retrieval import IndexRebuildError

        scoped_owner = current_owner()
        if scoped_owner is None:
            scoped_owner = owner
        record = session.get(RunRecord, job_id)
        grant = session.get(ResourceOwner, f"job:{job_id}")
        if (
            record is None
            or record.owner_key != scoped_owner
            or (grant is None and scoped_owner is not None)
            or (grant is not None and grant.owner_key != scoped_owner)
        ):
            raise IndexRebuildError("capture_not_found", "Capture not found", 404)
        return record

    def _index_rebuild_record(
        self,
        session: Session,
        *,
        job_id: str,
        owner: str | None,
        crawl_id: str | None = None,
    ) -> RunRecord:
        """Authorize the current completed source in the caller's transaction."""
        from app.crawl_store import CrawlNotFoundError, CrawlStore
        from app.retrieval import IndexRebuildError

        record = self._owned_index_record(session, job_id=job_id, owner=owner)
        if crawl_id is not None:
            connection = session.connection()
            try:
                CrawlStore.validate_search_scope(connection, crawl_id, owner=record.owner_key)
            except CrawlNotFoundError as exc:
                raise IndexRebuildError(
                    "capture_not_found", "Capture not found in this crawl", 404
                ) from exc
            if (
                connection.exec_driver_sql(
                    "SELECT 1 FROM crawl_pages WHERE crawl_id = ? AND job_id = ? LIMIT 1",
                    (crawl_id, job_id),
                ).first()
                is None
            ):
                raise IndexRebuildError("capture_not_found", "Capture not found in this crawl", 404)
        if record.status != "DONE":
            raise IndexRebuildError("capture_not_ready", "Capture is not completed", 409)
        return record

    def index_rebuild_page(
        self,
        *,
        owner: str | None,
        cutoff: datetime,
        after: tuple[datetime, str] | None = None,
        limit: int = 1,
        job_id: str | None = None,
        crawl_id: str | None = None,
    ) -> tuple[list[RunRecord], bool]:
        """Select a stable, bounded page independently of mutable index state."""
        from app.crawl_store import CrawlStore

        if type(limit) is not int or not 1 <= limit <= 5:
            raise ValueError("Rebuild page limit must be an integer between 1 and 5")
        if not isinstance(cutoff, datetime):
            raise ValueError("Rebuild cutoff must be a datetime")
        if after is not None and (
            not isinstance(after, tuple)
            or len(after) != 2
            or not isinstance(after[0], datetime)
            or not isinstance(after[1], str)
        ):
            raise ValueError("Rebuild cursor must contain a timestamp and capture ID")

        def in_utc(value: datetime) -> datetime:
            return (
                value.replace(tzinfo=timezone.utc)
                if value.tzinfo is None
                else value.astimezone(timezone.utc)
            )

        scoped_owner = current_owner()
        if scoped_owner is None:
            scoped_owner = owner
        with self.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN")
            if crawl_id is not None:
                CrawlStore.validate_search_scope(connection, crawl_id, owner=scoped_owner)
            if job_id is not None:
                self._index_rebuild_record(
                    session, job_id=job_id, owner=scoped_owner, crawl_id=crawl_id
                )
            statement = self._search_run_statement(
                session,
                owner=scoped_owner,
                job_id=job_id,
                crawl_id=crawl_id,
                state="DONE",
                url_contains=None,
                tag=None,
            ).where(
                func.coalesce(col(RunRecord.finished_at), col(RunRecord.started_at))
                <= in_utc(cutoff),
            )
            grants = select(ResourceOwner.resource).where(
                col(ResourceOwner.resource) == "job:" + col(RunRecord.id),
            )
            if scoped_owner is None:
                statement = statement.where(
                    ~grants.where(col(ResourceOwner.owner_key).is_not(None)).exists()
                )
            else:
                statement = statement.where(
                    grants.where(col(ResourceOwner.owner_key) == scoped_owner).exists()
                )
            if after is not None:
                stamp, last_id = in_utc(after[0]), after[1]
                statement = statement.where(
                    or_(
                        col(RunRecord.started_at) > stamp,
                        (col(RunRecord.started_at) == stamp) & (col(RunRecord.id) > last_id),
                    )
                )
            rows = list(
                session.exec(
                    statement.order_by(col(RunRecord.started_at), col(RunRecord.id)).limit(
                        limit + 1
                    ),
                )
            )
            return rows[:limit], len(rows) > limit

    def _search_run_statement(
        self,
        session: Session,
        *,
        owner: str | None,
        job_id: str | None,
        crawl_id: str | None,
        state: str | None,
        url_contains: str | None,
        tag: str | None,
    ) -> SelectOfScalar[RunRecord]:
        """Use one scope and one read snapshot for lexical and grounded retrieval."""
        statement = self._run_listing_statement(
            state=state,
            profile_id=None,
            owner=owner,
            enforce_owner=True,
            url_contains=url_contains,
            cache_hit=None,
            tag=tag,
        )
        scoped_owner = current_owner()
        if scoped_owner is None:
            scoped_owner = owner
        grants = select(ResourceOwner.resource).where(
            col(ResourceOwner.resource) == "job:" + col(RunRecord.id),
        )
        if scoped_owner is None:
            # Direct anonymous allocations have no grant. A later private
            # grant must remove their text from anonymous search immediately.
            statement = statement.where(
                ~grants.where(col(ResourceOwner.owner_key).is_not(None)).exists()
            )
        else:
            # The run's original owner alone is not an access grant: revoking
            # or reassigning a job must also exclude its quotes and counts.
            statement = statement.where(
                grants.where(col(ResourceOwner.owner_key) == scoped_owner).exists()
            )
        if job_id is not None:
            statement = statement.where(col(RunRecord.id) == job_id)
        if crawl_id is not None:
            from app.crawl_store import CrawlStore

            statement = statement.where(
                CrawlStore.search_predicate(
                    session.connection(),
                    crawl_id,
                    owner=scoped_owner,
                )
            )
        return statement

    def list_runs(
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
    ) -> tuple[list[RunRecord], int]:
        """Filter runs by any combination of (state, profile, owner, url substring, tag)."""
        statement = self._run_listing_statement(
            state=state,
            profile_id=profile_id,
            owner=owner,
            enforce_owner=enforce_owner,
            url_contains=url_contains,
            cache_hit=cache_hit,
            tag=tag,
        )
        with self.session() as session:
            total = session.exec(select(func.count()).select_from(statement.subquery())).one()
            page = (
                statement.order_by(col(RunRecord.started_at).desc(), col(RunRecord.id))
                .offset(max(0, offset))
                .limit(max(1, limit))
            )
            return list(session.exec(page)), total

    def run_errors(self, job_ids: Sequence[str]) -> dict[str, str]:
        """Why each of these runs failed or was cancelled, from its last journaled snapshot."""
        errors = {}
        with self.session() as session:
            for start in range(0, len(job_ids), 500):
                last = (
                    select(
                        JobEventRecord.job_id, func.max(JobEventRecord.sequence).label("sequence")
                    )
                    .where(
                        col(JobEventRecord.job_id).in_(job_ids[start : start + 500]),
                        col(JobEventRecord.payload)["event"].as_string() == "snapshot",
                    )
                    .group_by(col(JobEventRecord.job_id))
                    .subquery()
                )
                for row in session.exec(
                    select(JobEventRecord).join(
                        last,
                        and_(
                            col(JobEventRecord.job_id) == last.c.job_id,
                            col(JobEventRecord.sequence) == last.c.sequence,
                        ),
                    )
                ):
                    if error := row.payload["snapshot"].get("error"):
                        errors[row.job_id] = str(error)
        return errors

    @staticmethod
    def _capture_file_hashes(paths: RunPaths) -> dict[str, str]:
        """Bind the article and its lookup evidence to a completed capture."""
        files = [paths.markdown_path]
        for path in (
            paths.artifacts_manifest_path,
            paths.tile_manifest_path,
            paths.links_path,
            paths.dom_snapshot_path,
            paths.dom_overlay_path,
            paths.ocr_layout_path,
        ):
            if path.is_file():
                files.append(path)
        hashes = {}
        for path in files:
            with path.open("rb") as source:
                hashes[path.relative_to(paths.root).as_posix()] = hashlib.file_digest(
                    source, "sha256"
                ).hexdigest()
        return hashes

    def capture_file_hashes(self, job_id: str) -> dict[str, str]:
        return self._capture_file_hashes(self._paths_for_job(job_id))

    def _cache_artifacts_intact(self, record: RunRecord) -> bool:
        paths = self._paths_for_record(record)
        if not isinstance(record.manifest_sha256, str) or not re.fullmatch(
            r"[a-f0-9]{64}", record.manifest_sha256
        ):
            return False
        with paths.manifest_path.open("rb") as source:
            manifest_bytes = source.read(CAPTURE_MANIFEST_MAX_BYTES + 1)
        if (
            len(manifest_bytes) > CAPTURE_MANIFEST_MAX_BYTES
            or hashlib.sha256(manifest_bytes).hexdigest() != record.manifest_sha256
        ):
            return False
        manifest = json.loads(manifest_bytes)
        if (
            not isinstance(manifest, dict)
            or manifest.get("error")
            or manifest.get("validation_failures")
        ):
            return False
        sweep = manifest.get("sweep_stats") or {}
        if (
            not isinstance(sweep, dict)
            or sweep.get("truncated_by_max_steps")
            or manifest.get("embedding_status") == "failed"
        ):
            return False
        if not paths.markdown_path.is_file():
            return False
        hashes = (
            self._capture_file_hashes(paths)
            if manifest.get("artifact_sha256") or paths.tile_manifest_path.exists()
            else {}
        )
        if manifest.get("artifact_sha256") and hashes != manifest["artifact_sha256"]:
            return False
        expected = manifest.get("tiles_total", record.tiles_total)
        if not paths.artifacts_manifest_path.is_file():
            return expected in (0, None) and TILE_MANIFEST not in hashes
        tiles = json.loads(paths.artifacts_manifest_path.read_text(encoding="utf-8"))
        if not isinstance(tiles, list) or (expected is not None and len(tiles) != expected):
            return False
        if TILE_MANIFEST in hashes and _tile_manifest_digest(tiles) != hashes[TILE_MANIFEST]:
            return False
        root = paths.root.resolve()
        for index, item in enumerate(tiles):
            if not isinstance(item, dict) or item.get("index") != index:
                return False
            tile = paths.tiles_dir / f"tile_{index:04d}.png"
            if item.get("path") != tile.relative_to(paths.root).as_posix():
                return False
            if not tile.resolve().is_relative_to(root) or not tile.is_file():
                return False
            with tile.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != item.get("sha256"):
                    return False
        return True

    def find_cache_hit(
        self,
        cache_key: str | None,
        *,
        owner: str | None = None,
    ) -> RunRecord | None:
        if not cache_key or self.cache_ttl_hours <= 0:
            return None

        now = datetime.now(timezone.utc)
        cutoff_time = now - timedelta(hours=self.cache_ttl_hours)

        with self.session() as session:
            statement = (
                select(RunRecord)
                .where(
                    col(RunRecord.cache_key) == cache_key,
                    col(RunRecord.status) == "DONE",
                    col(RunRecord.finished_at).is_not(None),
                    # Only return cache hits within TTL window
                    col(RunRecord.finished_at) >= cutoff_time,
                    or_(
                        col(RunRecord.purge_at).is_(None),
                        col(RunRecord.purge_at) > now,
                    ),
                )
                .order_by(col(RunRecord.finished_at).desc())
            )
            scoped_owner = current_owner()
            if scoped_owner is None:
                scoped_owner = owner
            # NULL identifies anonymous runs; it must also constrain cache reuse.
            statement = statement.where(col(RunRecord.owner_key) == scoped_owner)
            candidates = list(session.exec(statement))
        # Release the database connection before reading or hashing capture files.
        checked: set[tuple[str, str]] = set()
        for record in candidates:
            if record.cache_invalidated or record.validation_failure_count not in (None, 0):
                continue
            source = record.cache_path, record.manifest_path
            if source in checked:
                continue
            checked.add(source)
            try:
                if self._cache_artifacts_intact(record):
                    return record
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                # An unreadable candidate cannot prevent reuse of an older intact capture.
                continue
        return None

    def register_cached_run(
        self,
        *,
        job_id: str,
        source: RunRecord,
        owner: str | None = None,
        tags: list[str] | None = None,
        pending: bool = False,
    ) -> None:
        finished_at = datetime.now(timezone.utc)
        source_finished = source.finished_at or source.started_at
        source_finished = (
            source_finished.replace(tzinfo=timezone.utc)
            if source_finished.tzinfo is None
            else source_finished.astimezone(timezone.utc)
        )
        cloned = RunRecord(
            id=job_id,
            url=source.url,
            started_at=finished_at,
            finished_at=None if pending else finished_at,
            status="PERSISTING" if pending else "DONE",
            cache_path=source.cache_path,
            manifest_path=source.manifest_path,
            manifest_sha256=source.manifest_sha256,
            ocr_provider=source.ocr_provider,
            ocr_model=source.ocr_model,
            backend_id=source.backend_id,
            backend_mode=source.backend_mode,
            hardware_path=source.hardware_path,
            fallback_chain=list(source.fallback_chain) if source.fallback_chain else None,
            cft_label=source.cft_label,
            cft_version=source.cft_version,
            playwright_version=source.playwright_version,
            browser_transport=source.browser_transport,
            server_runtime=source.server_runtime,
            screenshot_style_hash=source.screenshot_style_hash,
            long_side_px=source.long_side_px,
            device_scale_factor=source.device_scale_factor,
            tiles_total=source.tiles_total,
            capture_ms=source.capture_ms,
            ocr_ms=source.ocr_ms,
            stitch_ms=source.stitch_ms,
            sweep_shrink_events=source.sweep_shrink_events,
            sweep_retry_attempts=source.sweep_retry_attempts,
            sweep_overlap_pairs=source.sweep_overlap_pairs,
            overlap_match_ratio=source.overlap_match_ratio,
            validation_failure_count=source.validation_failure_count,
            profile_id=source.profile_id,
            owner_key=owner if owner is not None else source.owner_key,
            cache_key=source.cache_key,
            cache_hit=True,
            cache_source_job_id=source.id,
            cache_invalidated=False,
            seam_marker_count=source.seam_marker_count,
            seam_hash_count=source.seam_hash_count,
            seam_markers_summary=(
                dict(source.seam_markers_summary)
                if isinstance(source.seam_markers_summary, Mapping)
                else None
            ),
            tags=list(tags) if tags is not None else (list(source.tags) if source.tags else None),
            embedding_model=source.embedding_model,
            embedding_dim=source.embedding_dim,
            purge_at=source.purge_at
            or (
                source_finished + timedelta(hours=self.cache_ttl_hours)
                if self.cache_ttl_hours > 0
                else None
            ),
        )
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            existing = session.get(RunRecord, job_id)
            if existing is not None and existing.status in {"DONE", "FAILED", "CANCELLED"}:
                return
            dispatch = session.get(CaptureDispatch, job_id)
            if existing is not None:
                if existing.owner_key != cloned.owner_key:
                    raise ValueError("Capture cache source conflicts with its reserved run")
                for field in RunRecord.model_fields:
                    if field not in {"id", "url", "owner_key", "started_at", "tags"}:
                        setattr(existing, field, getattr(cloned, field))
                if tags is not None:
                    existing.tags = list(tags)
                cloned = existing
                if pending and dispatch is not None:
                    # A durable clone remains claimable after interruption;
                    # PERSISTING is an event stage, not a completed delivery.
                    cloned.status = "CAPTURING"
            if not pending and self._local_cancel_reason(session, job_id) is not None:
                cloned.status = "CANCELLED"
            session.add(cloned)
            conn = session.connection()
            conn.exec_driver_sql(
                "DELETE FROM section_embeddings WHERE run_id = :job_id",
                {"job_id": job_id},
            )
            conn.exec_driver_sql(
                "DELETE FROM section_embedding_meta WHERE run_id = :job_id",
                {"job_id": job_id},
            )
            conn.exec_driver_sql(
                "DELETE FROM section_embedding_sources WHERE run_id = :job_id",
                {"job_id": job_id},
            )
            conn.exec_driver_sql(
                "INSERT INTO section_embedding_sources "
                "(run_id, section_id, markdown_sha256, start_char, end_char, "
                "text_sha256, embedding_space) "
                "SELECT :job_id, section_id, markdown_sha256, start_char, end_char, "
                "text_sha256, embedding_space FROM section_embedding_sources "
                "WHERE run_id = :source_id",
                {"job_id": job_id, "source_id": source.id},
            )
            source_rows = conn.exec_driver_sql(
                "SELECT section_id, tile_start, tile_end, embedding "
                "FROM section_embeddings WHERE run_id = :source_id",
                {"source_id": source.id},
            ).fetchall()
            for section_id, tile_start, tile_end, embedding in source_rows:
                conn.exec_driver_sql(
                    "INSERT INTO section_embeddings "
                    "(run_id, section_id, tile_start, tile_end, embedding) "
                    "VALUES (:run_id, :section_id, :tile_start, :tile_end, :embedding)",
                    {
                        "run_id": job_id,
                        "section_id": section_id,
                        "tile_start": tile_start,
                        "tile_end": tile_end,
                        "embedding": embedding,
                    },
                )
            meta_rows = conn.exec_driver_sql(
                "SELECT section_id, model, dim "
                "FROM section_embedding_meta WHERE run_id = :source_id",
                {"source_id": source.id},
            ).fetchall()
            for section_id, model, dim in meta_rows:
                conn.exec_driver_sql(
                    "INSERT OR REPLACE INTO section_embedding_meta "
                    "(run_id, section_id, model, dim) "
                    "VALUES (:run_id, :section_id, :model, :dim)",
                    {
                        "run_id": job_id,
                        "section_id": section_id,
                        "model": model,
                        "dim": dim,
                    },
                )
            conn.exec_driver_sql(
                "DELETE FROM links WHERE run_id = :job_id",
                {"job_id": job_id},
            )
            conn.exec_driver_sql(
                "INSERT INTO links (run_id, href, text, rel, source) "
                "SELECT :job_id, href, text, rel, source FROM links WHERE run_id = :source_id",
                {"job_id": job_id, "source_id": source.id},
            )
            self._record_local_allocation(session, cloned)
            session.commit()

    def invalidate_cache_key(self, target: str) -> int:
        """Invalidate cached runs matching a URL or cache_key without deleting artifact files."""
        raw = str(target or "").strip()
        if not raw:
            return 0
        normalized_target = normalize_capture_url(raw)
        invalidated = 0
        with self.session() as session:
            rows = list(session.exec(select(RunRecord)))
            for record in rows:
                if bool(getattr(record, "cache_invalidated", False)):
                    continue
                matched = (
                    record.cache_key == raw
                    or record.url == raw
                    or normalize_capture_url(record.url) == normalized_target
                )
                if not matched:
                    continue
                record.cache_invalidated = True
                session.add(record)
                invalidated += 1
            if invalidated > 0:
                session.commit()
        return invalidated

    def clear_cache(self) -> int:
        """Mark all cached runs as invalidated without deleting artifact files."""
        cleared = 0
        with self.session() as session:
            rows = list(session.exec(select(RunRecord)))
            for record in rows:
                if bool(getattr(record, "cache_invalidated", False)):
                    continue
                record.cache_invalidated = True
                session.add(record)
                cleared += 1
            if cleared > 0:
                session.commit()
        return cleared

    def cache_stats(self) -> dict[str, Any]:
        """Compute live cache statistics across persisted runs."""
        enabled = bool(self.cache_ttl_hours > 0)
        ttl_seconds = max(0, int(self.cache_ttl_hours * 3600))
        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=max(0, self.cache_ttl_hours))
        active_keys: set[str] = set()
        with self.session() as session:
            hits, misses, invalidated = session.exec(
                select(
                    func.count().filter(
                        col(RunRecord.status) == "DONE", col(RunRecord.cache_hit).is_(True)
                    ),
                    func.count().filter(
                        col(RunRecord.status) == "DONE", col(RunRecord.cache_hit).is_not(True)
                    ),
                    func.count().filter(col(RunRecord.cache_invalidated).is_(True)),
                ).select_from(RunRecord)
            ).one()
            if enabled:
                candidates = (
                    select(RunRecord.cache_key, RunRecord.manifest_path)
                    .where(
                        col(RunRecord.status) == "DONE",
                        col(RunRecord.cache_hit).is_not(True),
                        col(RunRecord.cache_invalidated).is_not(True),
                        col(RunRecord.cache_key).is_not(None),
                        col(RunRecord.cache_key) != "",
                        or_(
                            col(RunRecord.validation_failure_count).is_(None),
                            col(RunRecord.validation_failure_count) == 0,
                        ),
                        col(RunRecord.finished_at) >= cutoff_time,
                    )
                    .execution_options(yield_per=128)
                )
                for key, manifest_path in session.exec(candidates):
                    if key and Path(manifest_path).is_file():
                        active_keys.add(key)
        return {
            "entries": len(active_keys),
            "hits": hits,
            "misses": misses,
            "invalidated": invalidated,
            "ttl_seconds": ttl_seconds,
            "enabled": enabled,
        }

    @staticmethod
    def _next_webhook_id(session: Session) -> int:
        # Deleted subscriptions retain delivery receipts. Both registration
        # paths hold BEGIN IMMEDIATE through allocation and commit.
        last_hook = session.exec(select(func.max(WebhookRecord.id))).one() or 0
        last_delivery = session.exec(select(func.max(WebhookDelivery.webhook_id))).one() or 0
        return max(last_hook, last_delivery) + 1

    def register_webhook(self, *, job_id: str, url: str, events: Sequence[str]) -> WebhookRecord:
        normalized_events = sorted(set(events))
        owner = current_owner()
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            run = session.get(RunRecord, job_id)
            if not run:
                raise KeyError(f"Run {job_id} not found")
            if owner is not None:
                grant = session.get(ResourceOwner, f"job:{job_id}")
                if run.owner_key != owner or grant is None or grant.owner_key != owner:
                    raise PermissionError(f"Run {job_id} not found")
            hooks = list(session.exec(select(WebhookRecord).where(WebhookRecord.job_id == job_id)))
            record = next(
                (
                    hook
                    for hook in hooks
                    if hook.url == url and sorted(set(hook.events)) == normalized_events
                ),
                None,
            )
            if record is None:
                if len(hooks) >= WEBHOOK_REGISTRATIONS_PER_JOB:
                    raise ValueError("This job has reached its webhook subscription limit")
                record = WebhookRecord(
                    id=self._next_webhook_id(session),
                    job_id=job_id,
                    url=url,
                    events=normalized_events,
                )
                session.add(record)
                session.flush()
            if run.status in {"DONE", "FAILED", "CANCELLED"} and run.status in normalized_events:
                # Cache hits and fast captures can finish before the client can
                # subscribe. Bind the original completion, not a later metadata
                # snapshot, while holding the same write fence as event append.
                terminal = session.exec(
                    select(JobEventRecord)
                    .where(
                        JobEventRecord.job_id == job_id,
                        JobEventRecord.scope_key == (run.owner_key or ""),
                        col(JobEventRecord.payload)["event"].as_string() == "snapshot",
                        col(JobEventRecord.payload)["snapshot"]["state"].as_string() == run.status,
                    )
                    .order_by(col(JobEventRecord.sequence))
                    .limit(1)
                ).first()
                if terminal is None or not isinstance(terminal.payload.get("timestamp"), str):
                    # A terminal run whose journal has not committed (or legacy
                    # history cannot be recovered) must remain retryable.
                    raise WebhookRegistrationUnavailableError("terminal-event-unavailable")
                self._enqueue_webhooks_in_session(
                    session,
                    job_id=job_id,
                    owner=run.owner_key,
                    payload=terminal.payload,
                    subscriptions=[record],
                    require_capacity=True,
                )
            session.commit()
            session.refresh(record)
            return record

    def list_webhooks(self, job_id: str) -> list[WebhookRecord]:
        with self.session() as session:
            run = session.get(RunRecord, job_id)
            if not run:
                raise KeyError(f"Run {job_id} not found")
            statement = (
                select(WebhookRecord)
                .where(col(WebhookRecord.job_id) == job_id)
                .order_by(col(WebhookRecord.created_at))
            )
            return list(session.exec(statement).all())

    def _enqueue_webhooks_in_session(
        self,
        session: Session,
        *,
        job_id: str,
        owner: str | None,
        payload: dict[str, Any],
        subscriptions: Sequence[WebhookRecord] | None = None,
        require_capacity: bool = False,
    ) -> None:
        """Commit callback obligations in the same transaction as their event."""
        snapshot = payload.get("snapshot")
        if payload.get("event") != "snapshot" or not isinstance(snapshot, dict):
            return
        state = snapshot.get("state")
        if not isinstance(state, str):
            return
        hooks = (
            list(subscriptions)
            if subscriptions is not None
            else list(session.exec(select(WebhookRecord).where(WebhookRecord.job_id == job_id)))
        )
        hooks = [hook for hook in hooks if state in hook.events]
        if not hooks:
            return
        pending = session.exec(
            select(func.count())
            .select_from(WebhookDelivery)
            .where(col(WebhookDelivery.status).in_(("pending", "sending")))
        ).one()
        for hook in hooks:
            assert hook.id is not None
            if state in {"DONE", "FAILED", "CANCELLED"}:
                previous = session.exec(
                    select(WebhookDelivery.id)
                    .where(
                        WebhookDelivery.webhook_id == hook.id,
                        WebhookDelivery.job_id == job_id,
                        WebhookDelivery.state == state,
                    )
                    .limit(1)
                ).first()
                if previous is not None:
                    # Tag edits and other later snapshots retain the terminal
                    # state; they must not redeliver an existing completion.
                    continue
            delivery_id = uuid5(
                self._event_namespace, f"webhook:{hook.id}:{job_id}:{payload['sequence']}"
            ).hex
            if session.get(WebhookDelivery, delivery_id) is not None:
                continue
            overflow = pending >= WEBHOOK_BACKLOG_LIMIT
            if overflow and require_capacity:
                raise WebhookRegistrationUnavailableError("webhook-backlog-full")
            session.add(
                WebhookDelivery(
                    id=delivery_id,
                    webhook_id=hook.id,
                    job_id=job_id,
                    event_sequence=payload["sequence"],
                    owner_key=owner,
                    url=hook.url,
                    state=state,
                    status="failed" if overflow else "pending",
                    last_error="backlog_full" if overflow else None,
                    finished_at=datetime.now(timezone.utc) if overflow else None,
                )
            )
            pending += int(not overflow)

    def claim_webhook_delivery(
        self,
        *,
        slot: int,
        now: float | None = None,
        job_ids: Sequence[str] | None = None,
    ) -> tuple[WebhookDelivery, dict[str, Any]] | None:
        """Claim one due callback while the caller owns the named OS slot."""
        if not 0 <= slot < WEBHOOK_DELIVERY_SLOTS:
            raise ValueError("Invalid webhook delivery slot")
        current = time.time() if now is None else now
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            # A sending row in this slot can only outlive its former owner after
            # that owner's OS lock has been released. Recover it before new work.
            statement = select(WebhookDelivery).where(
                or_(
                    (col(WebhookDelivery.status) == "sending")
                    & (col(WebhookDelivery.claimed_slot) == slot),
                    (col(WebhookDelivery.status) == "pending")
                    & (col(WebhookDelivery.next_attempt_at) <= current),
                )
            )
            if job_ids is not None:
                statement = statement.where(col(WebhookDelivery.job_id).in_(job_ids))
            delivery = session.exec(
                statement.order_by(
                    col(WebhookDelivery.claimed_slot).desc(),
                    col(WebhookDelivery.created_at),
                    col(WebhookDelivery.id),
                ).limit(1)
            ).first()
            if delivery is None:
                return None
            run = session.get(RunRecord, delivery.job_id)
            hook = session.get(WebhookRecord, delivery.webhook_id)
            event_record = session.exec(
                select(JobEventRecord).where(
                    JobEventRecord.job_id == delivery.job_id,
                    JobEventRecord.sequence == delivery.event_sequence,
                )
            ).first()
            event_payload = event_record.payload if event_record else {}
            event_snapshot = event_payload.get("snapshot")
            if (
                run is None
                or run.owner_key != delivery.owner_key
                or hook is None
                or hook.job_id != delivery.job_id
                or hook.url != delivery.url
                or delivery.state not in hook.events
                or event_record is None
                or event_record.scope_key != (delivery.owner_key or "")
                or not isinstance(event_payload.get("timestamp"), str)
                or not isinstance(event_snapshot, dict)
                or event_snapshot.get("state") != delivery.state
            ):
                delivery.status = "cancelled"
                delivery.last_error = "subscription_or_capture_unavailable"
                delivery.finished_at = datetime.now(timezone.utc)
                delivery.claimed_slot = None
                delivery.lease_token = None
                session.add(delivery)
                session.commit()
                return None
            if delivery.attempts >= WEBHOOK_MAX_ATTEMPTS:
                delivery.status = "failed"
                delivery.last_error = "attempts_exhausted"
                delivery.finished_at = datetime.now(timezone.utc)
                delivery.claimed_slot = None
                delivery.lease_token = None
                session.add(delivery)
                session.commit()
                return None
            delivery.status = "sending"
            delivery.attempts += 1
            delivery.claimed_slot = slot
            delivery.lease_token = uuid4().hex
            session.add(delivery)
            body = {
                "delivery_id": delivery.id,
                "job_id": delivery.job_id,
                "state": delivery.state,
                "event_sequence": delivery.event_sequence,
                "timestamp": event_payload["timestamp"],
                "snapshot": event_payload["snapshot"],
            }
            session.commit()
            session.refresh(delivery)
            return delivery, body

    def finish_webhook_delivery(
        self,
        *,
        delivery_id: str,
        lease_token: str,
        error: str | None = None,
        retryable: bool = False,
        http_status: int | None = None,
        retry_after: float | None = None,
        now: float | None = None,
    ) -> None:
        """Acknowledge only the current attempt, or retain its bounded retry."""
        current = time.time() if now is None else now
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            delivery = session.get(WebhookDelivery, delivery_id)
            if (
                delivery is None
                or delivery.status != "sending"
                or delivery.lease_token != lease_token
            ):
                return
            delivery.last_error = error
            delivery.http_status = http_status
            delivery.claimed_slot = None
            delivery.lease_token = None
            if error is None:
                delivery.status = "delivered"
                delivery.finished_at = datetime.now(timezone.utc)
            elif retryable and delivery.attempts < WEBHOOK_MAX_ATTEMPTS:
                delivery.status = "pending"
                delay = min(300.0, max(2.0 ** (delivery.attempts - 1), retry_after or 0.0))
                delivery.next_attempt_at = current + delay
            else:
                delivery.status = "failed"
                delivery.finished_at = datetime.now(timezone.utc)
            session.add(delivery)
            session.commit()

    def pending_webhook_deliveries(self, *, job_ids: Sequence[str] | None = None) -> int:
        with self.session() as session:
            statement = (
                select(func.count())
                .select_from(WebhookDelivery)
                .where(col(WebhookDelivery.status).in_(("pending", "sending")))
            )
            if job_ids is not None:
                statement = statement.where(col(WebhookDelivery.job_id).in_(job_ids))
            return session.exec(statement).one()

    def list_webhook_deliveries(
        self, job_id: str, *, limit: int = 100, offset: int = 0
    ) -> tuple[list[WebhookDelivery], int]:
        if not 1 <= limit <= 1000 or offset < 0:
            raise ValueError("Invalid webhook delivery pagination")
        with self.session() as session:
            run = session.get(RunRecord, job_id)
            if run is None or (current_owner() is not None and run.owner_key != current_owner()):
                raise KeyError(f"Run {job_id} not found")
            scope = WebhookDelivery.job_id == job_id
            total = session.exec(
                select(func.count()).select_from(WebhookDelivery).where(scope)
            ).one()
            rows = session.exec(
                select(WebhookDelivery)
                .where(scope)
                .order_by(col(WebhookDelivery.created_at).desc(), col(WebhookDelivery.id).desc())
                .offset(offset)
                .limit(limit)
            ).all()
            return list(rows), total

    def _cancel_webhook_deliveries_in_session(
        self, session: Session, *, job_id: str, webhook_ids: Sequence[int]
    ) -> None:
        if not webhook_ids:
            return
        session.connection().execute(
            update(WebhookDelivery)
            .where(
                col(WebhookDelivery.job_id) == job_id,
                col(WebhookDelivery.webhook_id).in_(webhook_ids),
                col(WebhookDelivery.status).in_(("pending", "sending")),
            )
            .values(
                status="cancelled",
                last_error="subscription_removed",
                finished_at=datetime.now(timezone.utc),
                claimed_slot=None,
                lease_token=None,
            )
        )

    def delete_webhooks(
        self,
        *,
        job_id: str,
        webhook_id: int | None = None,
        url: str | None = None,
    ) -> int:
        if webhook_id is None and not url:
            raise ValueError("Provide webhook_id or url for deletion")
        with self.session() as session:
            run = session.get(RunRecord, job_id)
            if not run:
                raise KeyError(f"Run {job_id} not found")
            statement = select(WebhookRecord).where(col(WebhookRecord.job_id) == job_id)
            if webhook_id is not None:
                statement = statement.where(col(WebhookRecord.id) == webhook_id)
            if url:
                statement = statement.where(col(WebhookRecord.url) == url)
            records = list(session.exec(statement))
            if not records:
                return 0
            self._cancel_webhook_deliveries_in_session(
                session,
                job_id=job_id,
                webhook_ids=[record.id for record in records if record.id is not None],
            )
            for record in records:
                session.delete(record)
            session.commit()
            return len(records)

    def delete_webhook(
        self,
        job_id: str,
        *,
        webhook_id: int | None = None,
        url: str | None = None,
    ) -> int:
        if webhook_id is None and not url:
            raise ValueError("Provide a webhook id or url to delete")
        with self.session() as session:
            run = session.get(RunRecord, job_id)
            if not run:
                raise KeyError(f"Run {job_id} not found")
            statement = select(WebhookRecord).where(col(WebhookRecord.job_id) == job_id)
            if webhook_id is not None:
                statement = statement.where(col(WebhookRecord.id) == webhook_id)
            if url:
                statement = statement.where(col(WebhookRecord.url) == url)
            records = session.exec(statement).all()
            self._cancel_webhook_deliveries_in_session(
                session,
                job_id=job_id,
                webhook_ids=[record.id for record in records if record.id is not None],
            )
            for record in records:
                session.delete(record)
            session.commit()
            return len(records)

    def dom_snapshot_path(self, *, job_id: str) -> Path:
        """Return the filesystem path for a run's DOM snapshot."""

        with self.session() as session:
            record = session.get(RunRecord, job_id)
            if not record:
                raise KeyError(f"Run {job_id} not found")
            return RunPaths.from_record(record).dom_snapshot_path

    def update_status(
        self,
        *,
        job_id: str,
        status: str | Enum,
        finished_at: datetime | None = None,
    ) -> str:
        with self.session() as session:
            # Serialize with cancellation before reading either value. Checking
            # intent outside this transaction can lose a cancellation between
            # the last OCR result and the final DONE write.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            record = session.get(RunRecord, job_id)
            if not record:
                raise KeyError(f"Run {job_id} not found")
            effective = _coerce_state(status)
            dispatch = session.get(CaptureDispatch, job_id)
            terminal = {"DONE", "FAILED", "CANCELLED"}
            if record.status in terminal:
                return record.status
            if effective in terminal:
                reason = (
                    dispatch.cancel_reason
                    if dispatch is not None
                    else self._local_cancel_reason(session, job_id)
                )
                if reason is not None:
                    effective = "CANCELLED"
            record.status = effective
            if finished_at:
                record.finished_at = finished_at
            session.add(record)
            session.commit()
            return effective

    def write_manifest(self, *, job_id: str, manifest: Mapping[str, object] | Any) -> Path:
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            record = session.get(RunRecord, job_id)
            if not record:
                raise KeyError(f"Run {job_id} not found")
            manifest_dict = _manifest_to_dict(manifest)
            _normalize_manifest_cache_key(manifest_dict)
            manifest_path = Path(record.manifest_path)
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_bytes = json.dumps(manifest_dict, indent=2).encode("utf-8")
            manifest_path.write_bytes(manifest_bytes)
            record.manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
            _apply_manifest_metadata(record, manifest_dict)
            session.add(record)
            session.commit()
            return manifest_path

    def write_dom_snapshot(self, *, job_id: str, html: bytes | None) -> Path | None:
        if not html:
            return None
        record = self.fetch_run(job_id)
        if not record:
            raise KeyError(f"Run {job_id} not found")
        paths = RunPaths.from_record(record)
        snapshot_path = paths.dom_snapshot_path
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_bytes(html)
        return snapshot_path

    def write_dom_overlay(
        self, *, job_id: str, overlay: Sequence[Mapping[str, object]] | None
    ) -> Path | None:
        if overlay is None:
            return None
        record = self.fetch_run(job_id)
        if not record:
            raise KeyError(f"Run {job_id} not found")
        paths = RunPaths.from_record(record)
        overlay_path = paths.dom_overlay_path
        overlay_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [dict(item) for item in overlay]
        overlay_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return overlay_path

    def read_dom_overlay(self, job_id: str) -> list[dict[str, Any]]:
        record = self.fetch_run(job_id)
        if not record:
            raise KeyError(f"Run {job_id} not found")
        paths = RunPaths.from_record(record)
        overlay_path = paths.dom_overlay_path
        if not overlay_path.exists():
            return []
        try:
            raw = json.loads(overlay_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        return (
            [dict(item) for item in raw if isinstance(item, Mapping)]
            if isinstance(raw, list)
            else []
        )

    def write_ocr_layout(self, *, job_id: str, layout: list[dict[str, Any]]) -> Path | None:
        """Persist this attempt's derived evidence before publishing its manifest hashes."""
        paths = self._paths_for_job(job_id)
        path = paths.ocr_layout_path
        if path.is_symlink():
            raise ValueError("OCR evidence must not be a symbolic link")
        if not layout and not path.exists():
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(layout, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        return path

    def write_tiles(
        self,
        *,
        job_id: str,
        tiles: Sequence[TileSlice],
        abandoned_tiles: Sequence[TileSlice] | None = None,
    ) -> list[dict[str, Any]]:
        if not tiles and not abandoned_tiles:
            return []
        record = self.fetch_run(job_id)
        if not record:
            raise KeyError(f"Run {job_id} not found")
        paths = self._paths_for_record(record)
        paths.ensure_directories()
        if abandoned_tiles:
            abandoned_dir = paths.artifacts_dir / "abandoned"
            abandoned_dir.mkdir(parents=True, exist_ok=True)
            for idx, ab_tile in enumerate(abandoned_tiles):
                ab_path = abandoned_dir / f"abandoned_{idx:04d}_tile_{ab_tile.index:04d}.png"
                ab_path.write_bytes(ab_tile.png_bytes)
        if not tiles:
            return []
        artifacts: list[dict[str, Any]] = []
        for tile in tiles:
            tile_path = paths.tiles_dir / f"tile_{tile.index:04d}.png"
            tile_path.write_bytes(tile.png_bytes)
            artifacts.append(
                {
                    "index": tile.index,
                    "path": tile_path.relative_to(paths.root).as_posix(),
                    "sha256": tile.sha256,
                    "width": tile.width,
                    "height": tile.height,
                    "scale": tile.scale,
                    "scale_x": tile.scale_x,
                    "scale_y": tile.scale_y,
                    "device_scale_factor": tile.device_scale_factor,
                    "source_rect": tile.source_rect,
                    "source_y_offset": tile.source_y_offset,
                    "viewport_y_offset": tile.viewport_y_offset,
                    "css_y_offset": tile.css_y_offset,
                    "css_height": tile.css_height,
                    "source_crop_box": list(tile.source_crop_box),
                    "source_width": tile.source_width,
                    "source_height": tile.source_height,
                    "coordinate_space": tile.coordinate_space,
                    "overlap_px": tile.overlap_px,
                    "top_overlap_px": tile.top_overlap_px,
                    "bottom_overlap_px": tile.bottom_overlap_px,
                    "top_overlap_sha256": tile.top_overlap_sha256,
                    "bottom_overlap_sha256": tile.bottom_overlap_sha256,
                    "seam_top_hash": tile.seam_top_hash,
                    "seam_bottom_hash": tile.seam_bottom_hash,
                }
            )

        self._write_artifacts_manifest(paths, artifacts)
        return artifacts

    def _write_artifacts_manifest(
        self, paths: RunPaths, artifacts: Sequence[Mapping[str, Any]]
    ) -> None:
        payload = [dict(item) for item in artifacts]
        paths.artifacts_manifest_path.parent.mkdir(parents=True, exist_ok=True)
        # Stage outside the run so downloads and bundles never see partial lines.
        with tempfile.TemporaryDirectory(dir=paths.root.parent) as staging:
            legacy = Path(staging) / "artifacts.json"
            stream = Path(staging) / TILE_MANIFEST
            legacy.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
            with stream.open("wb") as output:
                output.writelines(_tile_manifest_lines(payload))
            legacy.replace(paths.artifacts_manifest_path)
            stream.replace(paths.tile_manifest_path)

    def write_links(
        self,
        *,
        job_id: str,
        links: Sequence[Mapping[str, object]] | Mapping[str, object],
    ) -> Path:
        paths = self._paths_for_job(job_id)
        payload = dict(links) if isinstance(links, Mapping) else [dict(link) for link in links]
        paths.links_path.parent.mkdir(parents=True, exist_ok=True)
        paths.links_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        try:
            anchors = (
                payload.get("anchors", payload.get("links", []))
                if isinstance(payload, dict)
                else payload
            )
            records = (
                [entry for entry in anchors if isinstance(entry, Mapping)]
                if isinstance(anchors, list)
                else []
            )
            self.insert_links(job_id=job_id, links=records, replace=True)
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.warning("Persisting LinkRecord rows for %s failed: %s", job_id, exc)
        return paths.links_path

    def write_markdown(
        self,
        *,
        job_id: str,
        content: str,
        embed_model: str | None = None,
        index_sections: bool = True,
    ) -> Path:
        paths = self._paths_for_job(job_id)
        paths.markdown_path.parent.mkdir(parents=True, exist_ok=True)
        paths.markdown_path.write_text(content, encoding="utf-8")
        from app.retrieval import IndexRebuildError
        from app.source_index import index_saved_source

        try:
            # The source index is local and useful without an embedding
            # provider, including captures that defer vector indexing.
            index_saved_source(self, job_id=job_id)
        except (IndexRebuildError, SQLAlchemyError, OSError, ValueError, KeyError) as exc:
            LOGGER.warning("Indexing captured source for %s failed: %s", job_id, type(exc).__name__)
        if not index_sections:
            return paths.markdown_path
        try:
            self.index_markdown(job_id=job_id, markdown=content, model=embed_model)
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.warning("Auto-indexing markdown for %s failed: %s", job_id, type(exc).__name__)
        return paths.markdown_path

    def index_markdown(
        self,
        *,
        job_id: str,
        markdown: str,
        model: str | None = None,
        tiles_total: int | None = None,
    ) -> int:
        """Embed the saved capture without holding a transaction during inference."""
        from app.embedders import get_embedder
        from app.embeddings import DEFAULT_EMBEDDING_MODEL, embedding_space_id
        from app.retrieval import IndexRebuildError, IndexWriteSource, build_rebuild_embeddings

        def capture(session: Session) -> tuple[RunRecord, str | None]:
            # A worker may be indexing an internally allocated run without
            # an HTTP owner context. Pin its actual owner and any existing
            # grant, including when the same ID is allocated a second time.
            record = session.get(RunRecord, job_id)
            grant = session.get(ResourceOwner, f"job:{job_id}")
            actor = current_owner()
            # Direct allocations can publish the first index before the
            # grant exists. A durable dispatch already committed its grant.
            if (
                record is None
                or (actor is not None and record.owner_key != actor)
                or (grant is not None and grant.owner_key != record.owner_key)
                or (
                    grant is None
                    and record.owner_key is not None
                    and session.get(CaptureDispatch, job_id) is not None
                )
            ):
                raise IndexRebuildError("capture_not_found", "Capture not found", 404)
            return record, grant.owner_key if grant else None

        encoded = markdown.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        size = len(encoded)
        del encoded
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            record, grant = capture(session)
            owner = record.owner_key
            self._check_index_markdown(record, digest, size)
            started_at, cache_path, manifest_path = (
                record.started_at,
                record.cache_path,
                record.manifest_path,
            )
        source = IndexWriteSource(
            job_id=job_id,
            started_at=started_at,
            cache_path=cache_path,
            manifest_path=manifest_path,
            markdown_sha256=digest,
            markdown_bytes=size,
            sections=_extract_sections_for_embedding(
                markdown, job_id=job_id, tiles_total=tiles_total
            ),
        )
        target_model = model or DEFAULT_EMBEDDING_MODEL
        sections = []
        if source.sections:
            embedder = get_embedder(target_model)
            vectors = embedder.embed_batch([entry["text"] for entry in source.sections])
            if not vectors:
                raise ValueError("Embedding provider returned no vectors")
            sections = build_rebuild_embeddings(
                source,
                model=target_model,
                vectors=vectors,
                embedding_space=embedding_space_id(target_model, embedder, dim=len(vectors[0])),
            )
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            record, current_grant = capture(session)
            if owner != record.owner_key or grant != current_grant:
                raise IndexRebuildError("capture_not_found", "Capture not found", 404)
            self._check_index_source(record, source)
            self._write_index(session, record, sections, model=target_model, replace_run=True)
            session.commit()
        return len(sections)

    def read_artifacts(self, job_id: str) -> list[dict[str, Any]]:
        paths = self._paths_for_job(job_id)
        manifest_path = paths.artifacts_manifest_path
        if manifest_path.exists():
            try:
                return json.loads(manifest_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        artifacts: list[dict[str, Any]] = []
        if paths.tiles_dir.exists():
            for tile_path in sorted(paths.tiles_dir.glob("tile_*.png")):
                index = _parse_tile_index(tile_path.name)
                artifacts.append(
                    {
                        "index": index,
                        "path": str(tile_path.relative_to(paths.root)),
                    }
                )
        return artifacts

    def read_manifest(self, job_id: str) -> dict[str, Any]:
        manifest_path = self._paths_for_job(job_id).manifest_path
        if not manifest_path.exists():
            raise FileNotFoundError(manifest_path)
        return json.loads(manifest_path.read_text(encoding="utf-8"))

    def read_markdown(self, job_id: str) -> str:
        paths = self._paths_for_job(job_id)
        if not paths.markdown_path.exists():
            raise FileNotFoundError(paths.markdown_path)
        return paths.markdown_path.read_text(encoding="utf-8", newline="")

    def search_markdown(
        self,
        *,
        query: str,
        owner: str | None,
        job_id: str | None = None,
        crawl_id: str | None = None,
        state: str | None = None,
        url_contains: str | None = None,
        tag: str | None = None,
        limit: int = 25,
        context_chars: int = 80,
        distinct_revisions: bool = False,
        page: SearchPage | None = None,
        rank_window: int = MAX_SEARCH_WINDOW,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Search every owned capture, retaining only the requested rank prefix.

        A single streaming SQL result avoids offset-pagination gaps while new
        captures arrive. Disk reads and matching run off the event loop through
        asearch_markdown. Cancellation stops the scan between documents.
        """
        # Imports stay local because retrieval also uses Store's SQL scope.
        from app.citations import shown_pattern
        from app.retrieval import _MarkdownTooLargeError
        from app.source_index import SourceRepairs, read_source

        raw = query.strip()
        quoted = re.findall(r'"([^"]+)"', raw)
        terms = re.sub(r'"[^"]+"', " ", raw).split() + quoted
        patterns = [shown_pattern(term, ignore_case=True) for term in terms if term.strip()]
        response: dict[str, Any] = {
            "query": raw,
            "matches": [],
            "total_scanned": 0,
            "returned": 0,
            "total_matched": 0,
            "unreadable": 0,
            "oversized": 0,
        }
        if limit < 1 or context_chars < 0:
            raise ValueError("Search limit must be positive and context nonnegative")
        if not patterns and crawl_id is None:
            return response

        offset = page.offset if page is not None else 0
        end = min(offset + limit, rank_window)
        # The extra distinct hit proves another page exists after grouping.
        best = _SearchWindow[dict[str, Any]](end + 1)
        repairs = SourceRepairs()
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            statement = (
                self._search_run_statement(
                    session,
                    owner=owner,
                    job_id=job_id,
                    crawl_id=crawl_id,
                    state=state,
                    url_contains=url_contains,
                    tag=tag,
                )
                .order_by(col(RunRecord.id))
                .execution_options(yield_per=128)
            )
            if not patterns:
                return response
            rows = session.exec(statement)
            try:
                for record in rows:
                    if cancelled is not None and cancelled.is_set():
                        break
                    response["total_scanned"] += 1
                    try:
                        source = read_source(self, session, record, query=raw, allow_skip=True)
                    except (OSError, UnicodeError, ValueError, KeyError) as exc:
                        response["unreadable"] += 1
                        response["oversized"] += int(isinstance(exc, _MarkdownTooLargeError))
                        if page is not None:
                            page.observe(record.id, record.url, record.status, None)
                        continue
                    repairs.add(record, source)
                    if page is not None:
                        page.observe(record.id, record.url, record.status, source.markdown_sha256)
                    if source.markdown is None:
                        continue
                    hit = _markdown_search_hit(
                        source.markdown,
                        patterns,
                        context_chars,
                        segments=source.evidence.visible if source.evidence is not None else None,
                    )
                    if hit is None:
                        continue
                    response["total_matched"] += 1
                    hit.update(
                        job_id=record.id,
                        url=record.url,
                        state=record.status or "UNKNOWN",
                    )
                    group = (
                        (record.url, hit["markdown_sha256"], "", 0)
                        if distinct_revisions
                        else (record.id, "", "", 0)
                    )
                    # Prefer a citable completed copy when all-state searches tie.
                    incomplete = int(distinct_revisions and record.status != "DONE")
                    best.offer(group, (-hit["score"], incomplete, record.id, "", 0), hit)
            finally:
                rows.close()
        # Repairs use a separate write transaction after this reader releases
        # its snapshot, and recheck the owner's grant and canonical revision.
        repairs.publish(self, cancelled=cancelled)
        response["matches"] = [hit for _, _, hit in best.entries[offset:end]]
        response["returned"] = len(response["matches"])
        if page is not None:
            page.observe(response["unreadable"], response["oversized"])
            response["rank_window_exhausted"] = end == rank_window and len(best.entries) > end
            response["next_cursor"] = page.finish(
                returned=response["returned"],
                has_more=end < rank_window and len(best.entries) > end,
            )
        return response

    async def asearch_markdown(self, **options: Any) -> dict[str, Any]:
        """Keep admission until a cancelled scan has actually stopped its worker."""
        async with self._search_slots, self._io_semaphore:
            cancelled = threading.Event()
            task = asyncio.create_task(
                asyncio.to_thread(self.search_markdown, **options, cancelled=cancelled)
            )
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled.set()
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not task.cancelled():
                    task.exception()
                raise

    def read_links(self, job_id: str) -> list[dict[str, Any]] | dict[str, Any]:
        paths = self._paths_for_job(job_id)
        if not paths.links_path.exists():
            with self.session() as session:
                stmt = (
                    select(LinkRecord)
                    .where(LinkRecord.run_id == job_id)
                    .order_by(col(LinkRecord.id).asc())
                )
                rows = list(session.exec(stmt))
                if not rows:
                    return []
                return [
                    {
                        "href": row.href,
                        "text": row.text,
                        "rel": row.rel.split()
                        if isinstance(row.rel, str) and row.rel.strip()
                        else [],
                        "source": row.source,
                    }
                    for row in rows
                ]
        payload = json.loads(paths.links_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, list) and all(isinstance(link, dict) for link in payload):
            return payload
        raise ValueError(
            f"Invalid links payload in {paths.links_path}: expected an object or object list"
        )

    def resolve_artifact(self, job_id: str, relative_path: str) -> Path:
        paths = self._paths_for_job(job_id)
        root = paths.root.resolve()
        clean_rel = str(relative_path or "").lstrip("/")
        if clean_rel in {"bundle.tar.zst", "bundle-no-tiles.tar.zst"}:
            record = self.fetch_run(job_id)
            if record is None:
                raise KeyError(job_id)
            if record.status not in {"DONE", "FAILED", "CANCELLED"}:
                raise BundleNotReadyError("The capture is still writing artifacts")
            if paths.manifest_path.exists():
                include_tiles = clean_rel == "bundle.tar.zst"
                bundle = paths.root / clean_rel
                fingerprint = self._bundle_source_fingerprint(
                    paths.root, include_tiles=include_tiles
                )
                if self._bundle_recorded_fingerprint(bundle) != fingerprint:
                    return self.build_bundle(job_id=job_id, include_tiles=include_tiles)
        for base in (paths.root, paths.artifacts_dir):
            target = (base / clean_rel).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                raise FileNotFoundError(relative_path)
            if target.exists() and target.is_file():
                return target
        raise FileNotFoundError(paths.root / clean_rel)

    def insert_links(
        self,
        *,
        job_id: str,
        links: Iterable[Mapping[str, object]],
        replace: bool = True,
    ) -> None:
        def _coerce_rel(value: object | None) -> str | None:
            if value is None:
                return None
            if isinstance(value, str):
                return value
            if isinstance(value, (list, tuple, set)):
                tokens = [str(token).strip() for token in value if token]
                return " ".join(token for token in tokens if token)
            return str(value)

        records = [
            LinkRecord(
                run_id=job_id,
                href=str(item.get("href", "")),
                text=str(item.get("text") or ""),
                rel=_coerce_rel(item.get("rel")),
                source=str(item.get("source") or "dom"),
            )
            for item in links
            if isinstance(item, Mapping)
        ]
        with self.session() as session:
            if replace:
                session.connection().exec_driver_sql(
                    "DELETE FROM links WHERE run_id = :job_id",
                    {"job_id": job_id},
                )
            if records:
                session.add_all(records)
            session.commit()

    def cache_path_references(self, job_id: str) -> list[str]:
        """Return other job IDs that share the same cache_path or manifest_path."""
        with self.session() as session:
            record = session.get(RunRecord, job_id)
            if record is None:
                return []
            stmt = select(RunRecord.id).where(
                col(RunRecord.id) != job_id,
                or_(
                    col(RunRecord.cache_path) == record.cache_path,
                    col(RunRecord.manifest_path) == record.manifest_path,
                    col(RunRecord.cache_source_job_id) == job_id,
                ),
            )
            return sorted(str(jid) for jid in session.exec(stmt) if jid)

    def inventory_artifacts(self, job_id: str) -> dict[str, Any]:
        """Enumerate and verify on-disk artifacts for ``job_id`` using RunPaths as authority."""
        from urllib.parse import quote

        record = self.fetch_run(job_id)
        if record is None:
            raise KeyError(f"Run {job_id} not found")
        resolved_root = RunPaths.from_record(record).root.resolve()
        cache_root = self.config.cache_root.resolve()
        if resolved_root == cache_root or not resolved_root.is_relative_to(cache_root):
            raise PermissionError("Artifact root is outside the cache")
        paths = self._paths_for_job(job_id)
        root = paths.root
        if not paths.manifest_path.exists():
            raise FileNotFoundError(paths.manifest_path)
        try:
            manifest_data = json.loads(paths.manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Corrupt manifest JSON for {job_id}: {exc}") from exc
        if not isinstance(manifest_data, Mapping):
            raise ValueError(f"Corrupt manifest payload for {job_id}: expected JSON object")

        expected_tile_shas: dict[str, str] = {}
        raw_artifacts = None
        if paths.artifacts_manifest_path.exists():
            try:
                raw_artifacts = json.loads(
                    paths.artifacts_manifest_path.read_text(encoding="utf-8")
                )
            except json.JSONDecodeError as exc:
                raise ValueError(f"Corrupt artifacts.json for {job_id}: {exc}") from exc
            if isinstance(raw_artifacts, list):
                for item in raw_artifacts:
                    if not isinstance(item, Mapping):
                        continue
                    rel = str(item.get("path") or "").replace("\\", "/").strip()
                    if not rel:
                        continue
                    tile_file = root / rel
                    if (
                        Path(rel).is_absolute()
                        or ".." in Path(rel).parts
                        or not tile_file.resolve().is_relative_to(resolved_root)
                    ):
                        raise ValueError("Artifact path escapes its run directory")
                    if not tile_file.is_file():
                        raise FileNotFoundError(f"Missing expected tile artifact: {rel}")
                    sha = str(item.get("sha256") or "").strip()
                    if sha:
                        expected_tile_shas[rel] = sha

        if paths.links_path.exists():
            try:
                json.loads(paths.links_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Corrupt links.json for {job_id}: {exc}") from exc

        files: list[dict[str, Any]] = []
        for p in sorted(root.rglob("*")) if root.exists() else []:
            if not p.resolve().is_relative_to(resolved_root):
                # Unlisted external links are not capture artifacts. Declared
                # artifacts were checked above and still fail closed.
                continue
            if not p.is_file():
                continue
            rel_path = p.relative_to(root).as_posix()
            size = p.stat().st_size
            with p.open("rb") as artifact_file:
                sha256 = hashlib.file_digest(artifact_file, "sha256").hexdigest()
            if rel_path in expected_tile_shas and expected_tile_shas[rel_path] != sha256:
                raise ValueError(
                    f"Corrupt artifact SHA256 mismatch for {rel_path}: "
                    f"expected {expected_tile_shas[rel_path]}, got {sha256}"
                )
            if "tile" in p.parts or p.name.startswith("tile_"):
                kind = "tile"
            elif rel_path == "manifest.json":
                kind = "manifest"
            elif rel_path == TILE_MANIFEST:
                kind = "tile_manifest"
            elif rel_path == "out.md":
                kind = "markdown"
            elif rel_path == "links.json":
                kind = "links"
            elif rel_path.endswith("dom.html"):
                kind = "dom_snapshot"
            elif rel_path.endswith("dom_overlay.json"):
                kind = "dom_overlay"
            elif rel_path.endswith("bundle.tar.zst"):
                kind = "bundle"
            else:
                kind = p.suffix.lstrip(".") or "file"

            # Hashes describe exact file bytes, so downloads must bypass JSON
            # reserialization and other presentation-only endpoint transforms.
            rel_url = f"/jobs/{quote(job_id, safe='')}/artifact/{quote(rel_path, safe='/')}"

            files.append(
                {
                    "path": rel_path,
                    "url": rel_url,
                    "absolute": rel_url,
                    "size": size,
                    "sha256": sha256,
                    "kind": kind,
                }
            )

        hashes = {row["path"]: row["sha256"] for row in files}
        _verify_capture_hashes(manifest_data, hashes)
        if TILE_MANIFEST in hashes:
            _verify_tile_manifest(raw_artifacts, hashes[TILE_MANIFEST])

        purge_at_raw = getattr(record, "purge_at", None)
        if isinstance(purge_at_raw, datetime):
            if purge_at_raw.tzinfo is None:
                purge_at_raw = purge_at_raw.replace(tzinfo=timezone.utc)
            purge_at_iso: str | None = purge_at_raw.astimezone(timezone.utc).isoformat()
        elif isinstance(purge_at_raw, str) and purge_at_raw.strip():
            purge_at_iso = purge_at_raw.strip()
        else:
            base_dt = getattr(record, "finished_at", None) or getattr(record, "started_at", None)
            if isinstance(base_dt, datetime) and self.cache_ttl_hours > 0:
                if base_dt.tzinfo is None:
                    base_dt = base_dt.replace(tzinfo=timezone.utc)
                purge_at_iso = (
                    base_dt.astimezone(timezone.utc) + timedelta(hours=self.cache_ttl_hours)
                ).isoformat()
            else:
                purge_at_iso = None

        return {
            "job_id": job_id,
            "artifact_root": f"/jobs/{job_id}/artifact",
            "file_count": len(files),
            "total_bytes": sum(f["size"] for f in files),
            "files": files,
            "cache_hit": bool(getattr(record, "cache_hit", False)),
            "cache_source_job_id": getattr(record, "cache_source_job_id", None),
            "shared_with_job_ids": self.cache_path_references(job_id),
            "purge_at": purge_at_iso,
        }

    def fetch_run(self, job_id: str) -> RunRecord | None:
        return self._fetch_run(job_id)

    def fetch_queued_run(self, job_id: str, *, owner: str | None) -> RunRecord | None:
        """Distinguish an unused queue ID from a collision without disclosing another run."""
        with self.session() as session:
            grant = session.get(ResourceOwner, f"job:{job_id}")
            record = session.get(RunRecord, job_id)
            if (grant and grant.owner_key != owner) or (record and record.owner_key != owner):
                raise ValueError("Queued capture conflicts with the existing run")
            return record

    def append_job_event(
        self, *, job_id: str, owner: str | None, entry: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Allocate both cursors and commit the complete entry in one transaction.

        Called by the manager's bounded writer outside the API event loop.
        BEGIN IMMEDIATE serializes competing managers before reading counters.
        """
        # Freeze nested input and reject non-JSON/nonfinite values before a write.
        payload = json.loads(json.dumps(entry, allow_nan=False))
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            self._append_event_in_session(session, job_id=job_id, owner=owner, payload=payload)
            session.commit()
        return payload

    def _append_event_in_session(
        self, session: Session, *, job_id: str, owner: str | None, payload: dict[str, Any]
    ) -> None:
        scope_key = owner or ""
        grant = session.get(ResourceOwner, f"job:{job_id}")
        run = session.get(RunRecord, job_id)
        expected_owner = grant.owner_key if grant else run.owner_key if run else None
        if owner != expected_owner:
            raise PermissionError("Event owner does not match the durable job owner")
        previous = session.exec(
            select(JobEventRecord)
            .where(JobEventRecord.job_id == job_id)
            .order_by(col(JobEventRecord.sequence).desc())
            .limit(1)
        ).first()
        if previous is not None and previous.scope_key != scope_key:
            raise PermissionError("Event history owner cannot change")
        sequence = previous.sequence + 1 if previous else 0
        cursor = session.get(EventCursorRecord, scope_key)
        if cursor is None:
            cursor = EventCursorRecord(
                scope_key=scope_key, epoch=self._event_epoch_for_scope(scope_key)
            )
        cursor.sequence += 1
        payload.update(job_id=job_id, sequence=sequence, cursor=f"{cursor.epoch}:{cursor.sequence}")
        if isinstance(payload.get("snapshot"), dict):
            payload["snapshot"]["sequence"] = sequence
        session.add(cursor)
        session.add(
            JobEventRecord(
                job_id=job_id,
                sequence=sequence,
                scope_key=scope_key,
                global_sequence=cursor.sequence,
                payload=payload,
            )
        )
        self._enqueue_webhooks_in_session(session, job_id=job_id, owner=owner, payload=payload)

    def recover_terminal_event(self, *, job_id: str, owner: str | None) -> dict[str, Any] | None:
        """Reconcile a terminal run/event crash window without inventing past stages."""
        # A normal status poll is a read, including while another capture owns
        # SQLite's writer lock. Only enter a write transaction if the committed
        # run and its latest snapshot actually require reconciliation.
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            if self._terminal_event_recovery_state(session, job_id=job_id, owner=owner) is None:
                return None
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            # Another reader may have repaired the crash window after our
            # read. Recheck atomically so recovery cannot append it twice.
            recovery = self._terminal_event_recovery_state(session, job_id=job_id, owner=owner)
            if recovery is None:
                return None
            run, latest = recovery
            snapshot = dict(latest.payload["snapshot"])
            recorded_state = snapshot.get("state")
            terminal = {"DONE", "FAILED", "CANCELLED"}
            if run.status not in terminal and recorded_state in {"FAILED", "CANCELLED"}:
                run.status = str(recorded_state)
                run.finished_at = run.finished_at or datetime.now(timezone.utc)
                session.add(run)
                session.commit()
                return None
            if run.status not in terminal or recorded_state == run.status:
                return None
            snapshot.update(
                id=run.id,
                url=run.url,
                state=run.status,
                manifest_path=run.manifest_path,
                cache_hit=bool(run.cache_hit),
                cache_source_job_id=run.cache_source_job_id,
            )
            if run.status == "DONE":
                snapshot["progress"] = {"done": run.tiles_total or 0, "total": run.tiles_total or 0}
            payload = {
                "event": "snapshot",
                "snapshot": snapshot,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data": {
                    "reason": "terminal-record-recovery",
                    "previous_sequence": latest.sequence,
                },
            }
            self._append_event_in_session(session, job_id=job_id, owner=owner, payload=payload)
            session.commit()
            return payload

    def _terminal_event_recovery_state(
        self, session: Session, *, job_id: str, owner: str | None
    ) -> tuple[RunRecord, JobEventRecord] | None:
        run = session.get(RunRecord, job_id)
        if run is None or run.owner_key != owner:
            return None
        latest = session.exec(
            select(JobEventRecord)
            .where(
                JobEventRecord.job_id == job_id,
                col(JobEventRecord.payload)["event"].as_string() == "snapshot",
            )
            .order_by(col(JobEventRecord.sequence).desc())
            .limit(1)
        ).first()
        if latest is None:
            return None
        recorded_state = latest.payload["snapshot"].get("state")
        terminal = {"DONE", "FAILED", "CANCELLED"}
        if run.status not in terminal and recorded_state in {"FAILED", "CANCELLED"}:
            return run, latest
        if run.status in terminal and recorded_state != run.status:
            return run, latest
        return None

    def read_job_events(
        self, job_id: str, *, owner: str | None, limit: int = 500
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("Event history limit must be between 1 and 500")
        with self.session() as session:
            records = session.exec(
                select(JobEventRecord)
                .where(JobEventRecord.job_id == job_id, JobEventRecord.scope_key == (owner or ""))
                .order_by(col(JobEventRecord.sequence).desc())
                .limit(limit)
            ).all()
            return [record.payload for record in reversed(records)]

    def read_markdown_preview(self, job_id: str) -> dict[str, Any]:
        """Read one attempt's durable, bounded OCR preview in a WAL snapshot.

        Preview events are append-only, so reconnecting readers can recover the
        first tiles even when ordinary event replay has moved past them.
        """
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            run = session.get(RunRecord, job_id)
            grant = session.get(ResourceOwner, f"job:{job_id}")
            if run is None and grant is None:
                raise KeyError(f"Job {job_id} not found")
            owner = grant.owner_key if grant else run.owner_key if run else None
            if current_owner() is not None and owner != current_owner():
                raise KeyError(f"Job {job_id} not found")
            scope = (JobEventRecord.job_id == job_id, JobEventRecord.scope_key == (owner or ""))
            latest = session.exec(
                select(JobEventRecord)
                .where(*scope, col(JobEventRecord.payload)["event"].as_string() == "snapshot")
                .order_by(col(JobEventRecord.sequence).desc())
                .limit(1)
            ).first()
            state = latest.payload.get("snapshot", {}).get("state") if latest else None
            if run is not None and run.status in {"DONE", "FAILED", "CANCELLED"}:
                state = run.status
            state = str(state or (run.status if run else "QUEUED"))
            reset = session.exec(
                select(JobEventRecord)
                .where(*scope, col(JobEventRecord.payload)["event"].as_string() == "markdown-reset")
                .order_by(col(JobEventRecord.sequence).desc())
                .limit(1)
            ).first()
            payload: dict[str, Any] = {
                "job_id": job_id,
                "state": state,
                "incomplete": True,
                "generation": None,
                "sequence": latest.sequence if latest else -1,
                "total_tiles": 0,
                "completed_tiles": 0,
                "truncated": False,
                "chunks": [],
                "markdown": "",
                "final_url": f"/jobs/{job_id}/result.md" if state == "DONE" else None,
            }
            if reset is None:
                return payload
            header = reset.payload.get("data", {})
            generation = header.get("generation")
            total = header.get("total_tiles", 0)
            if not isinstance(generation, str) or not isinstance(total, int) or total < 0:
                return payload
            rows = session.exec(
                select(JobEventRecord)
                .where(
                    *scope,
                    JobEventRecord.sequence > reset.sequence,
                    col(JobEventRecord.payload)["event"].as_string() == "markdown-chunk",
                )
                .order_by(col(JobEventRecord.sequence))
                .limit(PREVIEW_TILE_LIMIT)
            ).all()
            chunks: dict[int, dict[str, Any]] = {}
            sequence = max(payload["sequence"], reset.sequence)
            truncated = total > PREVIEW_TILE_LIMIT
            for row in rows:
                data = row.payload.get("data", {})
                index = data.get("index")
                markdown = data.get("markdown")
                if (
                    data.get("generation") != generation
                    or not isinstance(index, int)
                    or not 0 <= index < min(total, PREVIEW_TILE_LIMIT)
                    or not isinstance(markdown, str)
                ):
                    continue
                # Repeat the publication bound at the read boundary so an old
                # or malformed journal row cannot inflate a response.
                limited = markdown[:PREVIEW_TILE_BYTES].encode("utf-8", errors="replace")[
                    :PREVIEW_TILE_BYTES
                ]
                content = limited.decode("utf-8", errors="ignore")
                chunk = {**data, "markdown": content}
                chunk["truncated"] = bool(data.get("truncated")) or content != markdown
                chunks[index] = chunk
                truncated = truncated or chunk["truncated"]
                sequence = max(sequence, row.sequence)
            ordered = [chunks[index] for index in sorted(chunks)]
            payload.update(
                generation=generation,
                sequence=sequence,
                total_tiles=total,
                completed_tiles=len(ordered),
                truncated=truncated,
                chunks=ordered,
                markdown="\n\n".join(chunk["markdown"] for chunk in ordered),
            )
            return payload

    def read_global_events(
        self, *, owner: str | None, limit: int = 500
    ) -> tuple[str, int, list[dict[str, Any]]]:
        if not 1 <= limit <= 500:
            raise ValueError("Event history limit must be between 1 and 500")
        scope_key = owner or ""
        with self.session() as session:
            # Keep the cursor and its page in one WAL read snapshot. Even a
            # brand-new owner's empty feed must not wait for a capture writer.
            session.connection().exec_driver_sql("BEGIN")
            cursor = session.get(EventCursorRecord, scope_key)
            records = session.exec(
                select(JobEventRecord)
                .where(JobEventRecord.scope_key == scope_key)
                .order_by(col(JobEventRecord.global_sequence).desc())
                .limit(limit)
            ).all()
            return (
                cursor.epoch if cursor else self._event_epoch_for_scope(scope_key),
                cursor.sequence + 1 if cursor else 0,
                [record.payload for record in reversed(records)],
            )

    def _fetch_run(self, job_id: str) -> RunRecord | None:
        with self.session() as session:
            record = session.get(RunRecord, job_id)
            owner = current_owner()
            if record is not None and owner is not None and record.owner_key != owner:
                return None
            return record

    def delete_run(self, job_id: str) -> bool:
        """Delete the RunRecord (and any related rows) for a job.

        Returns True if a row was deleted, False if there was nothing to delete.
        Cached artifacts on disk are NOT removed by this method; this only
        cleans up the SQLite rows (embeddings across all dims, links, webhooks, runs).
        """
        from sqlalchemy import delete as _delete

        with self.session() as session:
            row = session.get(RunRecord, job_id)
            if row is None:
                return False
            owner = current_owner()
            if owner is not None and row.owner_key != owner:
                return False
            session.connection().exec_driver_sql(
                "DELETE FROM section_embeddings WHERE run_id = :id",
                {"id": job_id},
            )
            session.connection().exec_driver_sql(
                "DELETE FROM section_embedding_meta WHERE run_id = :id",
                {"id": job_id},
            )
            session.connection().exec_driver_sql(
                "DELETE FROM section_embedding_sources WHERE run_id = :id",
                {"id": job_id},
            )
            session.exec(_delete(LinkRecord).where(col(LinkRecord.run_id) == job_id))
            session.connection().execute(
                update(WebhookDelivery)
                .where(
                    col(WebhookDelivery.job_id) == job_id,
                    col(WebhookDelivery.status).in_(("pending", "sending")),
                )
                .values(
                    status="cancelled",
                    last_error="capture_removed",
                    finished_at=datetime.now(timezone.utc),
                    claimed_slot=None,
                    lease_token=None,
                )
            )
            session.exec(_delete(WebhookRecord).where(col(WebhookRecord.job_id) == job_id))
            session.exec(_delete(CaptureDispatch).where(col(CaptureDispatch.job_id) == job_id))
            session.exec(_delete(OCRTileCheckpoint).where(col(OCRTileCheckpoint.job_id) == job_id))
            session.exec(
                _delete(CaptureSourceCheckpoint).where(
                    col(CaptureSourceCheckpoint.job_id) == job_id
                )
            )
            # CaptureAdmissionRecord is an enduring consumed-key receipt. Its
            # target becoming unavailable must never admit another paid capture.
            session.exec(
                _delete(ResourceOwner).where(col(ResourceOwner.resource) == f"job:{job_id}")
            )
            session.exec(_delete(RunRecord).where(col(RunRecord.id) == job_id))
            session.commit()
        from app.source_index import prune_source_index

        prune_source_index(self)
        return True

    def path_reference_count(self, cache_path: str) -> int:
        with self.session() as session:
            return len(
                list(session.exec(select(RunRecord).where(col(RunRecord.cache_path) == cache_path)))
            )

    def _paths_for_job(self, job_id: str) -> RunPaths:
        record = self.fetch_run(job_id)
        if not record:
            raise KeyError(f"Run {job_id} not found")
        return self._paths_for_record(record)

    def _confined_root(self, record: RunRecord) -> tuple[RunPaths, Path]:
        owner = current_owner()
        if owner is not None and record.owner_key != owner:
            raise KeyError(f"Run {record.id} not found")
        paths = RunPaths.from_record(record)
        root = paths.root.resolve()
        if not root.is_relative_to(self.config.cache_root.resolve()):
            raise FileNotFoundError("Run root is outside configured cache")
        return paths, root

    def _markdown_path_for_record(self, record: RunRecord) -> Path:
        """Like _paths_for_record for this one file, as a search asks for it in every capture."""
        paths, root = self._confined_root(record)
        if not paths.markdown_path.resolve().is_relative_to(root):
            raise FileNotFoundError("Run artifact path escapes its root")
        return paths.markdown_path

    def _paths_for_record(self, record: RunRecord) -> RunPaths:
        """Confine an already scoped run without acquiring another DB connection."""
        paths, root = self._confined_root(record)
        for path in (
            paths.manifest_path,
            paths.markdown_path,
            paths.links_path,
            paths.dom_snapshot_path,
            paths.dom_overlay_path,
            paths.ocr_layout_path,
            paths.artifacts_manifest_path,
            paths.tile_manifest_path,
            paths.tiles_dir,
        ):
            if not path.resolve().is_relative_to(root):
                raise FileNotFoundError("Run artifact path escapes its root")
        return paths

    @staticmethod
    def _bundle_includes(relative_path: Path, *, include_tiles: bool) -> bool:
        return (
            relative_path.name not in {"bundle.tar.zst", "bundle-no-tiles.tar.zst"}
            and relative_path.parts[:1] != ("capture-source",)
            and (
                include_tiles
                or relative_path.parts[:2] not in {("artifact", "tiles"), ("artifact", "abandoned")}
            )
        )

    @classmethod
    def _bundle_source_fingerprint(cls, root: Path, *, include_tiles: bool) -> str:
        return cls._bundle_source_fingerprints(root, include_tiles=include_tiles)[0]

    @classmethod
    def _bundle_source_fingerprints(cls, root: Path, *, include_tiles: bool) -> tuple[str, str]:
        """Identify archived sources without relying on wall-clock ordering."""
        digest = hashlib.sha256(b"mdwb.bundle-source.v2\0" + bytes([include_tiles]))
        capture = digest.copy()
        pending = [root]
        while pending:
            path = pending.pop()
            relative = path.relative_to(root)
            if not cls._bundle_includes(relative, include_tiles=include_tiles):
                continue
            metadata = path.lstat()
            entry = [relative.as_posix(), metadata.st_mode]
            if stat.S_ISDIR(metadata.st_mode):
                # Publishing either bundle changes the root's timestamps. Only
                # directory membership and modes belong to source freshness.
                pending.extend(sorted(path.iterdir(), reverse=True))
            else:
                entry.extend(
                    [
                        metadata.st_dev,
                        metadata.st_ino,
                        metadata.st_size,
                        metadata.st_mtime_ns,
                        metadata.st_ctime_ns,
                    ]
                )
                if stat.S_ISLNK(metadata.st_mode):
                    entry.append(os.readlink(path))
            encoded = json.dumps(entry, separators=(",", ":")).encode("utf-8") + b"\n"
            digest.update(encoded)
            if relative.parts[:1] != ("exports",):
                capture.update(encoded)
        return digest.hexdigest(), capture.hexdigest()

    @staticmethod
    def _bundle_recorded_fingerprint(bundle: Path) -> str | None:
        try:
            with bundle.open("rb") as handle:
                with zstd.ZstdDecompressor().stream_reader(handle) as reader:
                    with tarfile.open(mode="r|", fileobj=cast(BinaryIO, reader)) as archive:
                        value = archive.pax_headers.get(BUNDLE_SOURCE_FINGERPRINT_HEADER)
                        return (
                            value
                            if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
                            else None
                        )
        except (OSError, EOFError, tarfile.TarError, zstd.ZstdError):
            # Older bundles and unreadable receipts cannot establish freshness.
            return None

    def build_bundle(
        self,
        *,
        job_id: str,
        include_tiles: bool = True,
        compression_level: int = 7,
    ) -> Path:
        paths = self._paths_for_job(job_id)
        bundle_path = (
            paths.bundle_path() if include_tiles else paths.root / "bundle-no-tiles.tar.zst"
        )
        arcname = str(paths.root.relative_to(paths.root.parent))

        def _filter(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
            relative = Path(member.name).relative_to(arcname)
            if not member.isfile() and not member.isdir():
                return None
            return member if self._bundle_includes(relative, include_tiles=include_tiles) else None

        compressor = zstd.ZstdCompressor(level=compression_level)
        fingerprint, capture = self._bundle_source_fingerprints(
            paths.root, include_tiles=include_tiles
        )
        # Stage beside the run, outside the directory being archived. Readers
        # keep the last complete archive until compression and close succeed.
        with tempfile.TemporaryDirectory(dir=paths.root.parent) as staging:
            staged = Path(staging) / bundle_path.name
            with staged.open("wb") as bundle_handle:
                with compressor.stream_writer(bundle_handle) as zstd_stream:
                    with tarfile.open(
                        mode="w|",
                        fileobj=cast(BinaryIO, zstd_stream),
                        format=tarfile.PAX_FORMAT,
                        pax_headers={
                            BUNDLE_SOURCE_FINGERPRINT_HEADER: fingerprint,
                            BUNDLE_TILE_MODE_HEADER: "full" if include_tiles else "compact",
                        },
                    ) as tar:
                        tar.add(paths.root, arcname=arcname, filter=_filter)
            # Independent exports can arrive late and trigger a refresh on the
            # next download. Never publish a mixture of two capture revisions.
            _, after = self._bundle_source_fingerprints(paths.root, include_tiles=include_tiles)
            if capture != after:
                raise BundleNotReadyError("The capture changed during bundle creation")
            staged.replace(bundle_path)
        return bundle_path

    def publish_imported_bundle(
        self,
        *,
        staged_root: Path,
        manifest: dict[str, Any],
        result: dict[str, Any],
        owner: str | None,
        admission: CaptureAdmission | None,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Commit an already verified archive as one new terminal publication.

        Files become durable before the single transaction publishes the run,
        grant, event, and retry receipt. A failed transaction can leave only an
        unreferenced directory, never a partially visible imported capture.
        """
        actor = current_owner()
        if actor is not None and actor != owner:
            raise CaptureAdmissionGone("Import is unavailable for this owner")
        owner_scope = (
            self._capture_admission_scope(owner=owner, admission=admission) if admission else None
        )
        job_id, url = result["job_id"], result["url"]
        if not isinstance(job_id, str) or re.fullmatch(r"[a-f0-9]{32}", job_id) is None:
            raise ValueError("Imported capture requires a fresh local job identity")
        if (
            manifest.get("url") != url
            or result.get("state") != "DONE"
            or result.get("reused") is not False
        ):
            raise ValueError("Imported capture publication conflicts with its result")
        payload = self._capture_admission_json(result, job_id=job_id)
        manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
        if len(manifest_bytes) > CAPTURE_MANIFEST_MAX_BYTES:
            raise BundleLimitError("Imported manifest exceeds the 4 MiB metadata limit")
        imports_root = self.config.cache_root.resolve() / "imports"
        imports_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if staged_root.parent.resolve() != imports_root or staged_root.is_symlink():
            raise ValueError("Import staging must belong to the configured cache")
        destination = imports_root / job_id
        paths = RunPaths.from_root(destination, cache_key=None)
        (staged_root / "manifest.json").write_bytes(manifest_bytes)
        # No arbitrary archive paths reach this tree. Make the exact retained
        # bytes durable before making any SQLite row refer to them.
        directories = []
        for directory, _, names in os.walk(staged_root):
            directories.append(Path(directory))
            for name in names:
                if cancelled is not None and cancelled.is_set():
                    raise CancelledError("Bundle import cancelled")
                with (Path(directory) / name).open("rb") as stream:
                    os.fsync(stream.fileno())
        for directory in reversed(directories):
            self._sync_capture_source_directory(directory)
        now = datetime.fromisoformat(result["imported_at"])
        record = RunRecord(
            id=job_id,
            url=url,
            started_at=now,
            finished_at=now,
            status="DONE",
            owner_key=owner,
            cache_path=str(destination),
            manifest_path=str(paths.manifest_path),
            manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
            tiles_total=result["tiles_verified"],
            tags=[],
            purge_at=now + timedelta(hours=self.cache_ttl_hours)
            if self.cache_ttl_hours > 0
            else None,
        )
        # Keep recorded capture metadata useful in listings without adopting
        # archived cache/profile/index claims or fabricating a local backend.
        for field in (
            "backend_id",
            "backend_mode",
            "hardware_path",
            "cft_label",
            "cft_version",
            "playwright_version",
            "browser_transport",
            "screenshot_style_hash",
        ):
            value = manifest.get(field)
            if isinstance(value, str):
                setattr(record, field, value)
        model = manifest.get("selected_ocr_model") or manifest.get("ocr_model")
        if isinstance(model, str):
            record.ocr_model = model
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if admission is not None and owner_scope is not None:
                previous = self._capture_admission_in_session(
                    session,
                    owner=owner,
                    owner_scope=owner_scope,
                    admission=admission,
                )
                if previous is not None:
                    return {**previous.result, "reused": True}
            if cancelled is not None and cancelled.is_set():
                raise CancelledError("Bundle import cancelled")
            if destination.exists() or session.get(RunRecord, job_id) is not None:
                raise ValueError("Import target identity already exists")
            staged_root.rename(destination)
            self._sync_capture_source_directory(imports_root)
            session.add(record)
            if owner is not None:
                session.add(ResourceOwner(resource=f"job:{job_id}", owner_key=owner))
            if admission is not None and owner_scope is not None:
                session.add(
                    CaptureAdmissionRecord(
                        owner_scope=owner_scope,
                        key_sha256=admission.key_sha256,
                        owner_key=owner,
                        request_sha256=admission.request_sha256,
                        operation=admission.operation,
                        job_id=job_id,
                        result_json=payload,
                        result_size=len(payload),
                        result_sha256=hashlib.sha256(payload).hexdigest(),
                        created_at=now,
                    )
                )
            session.flush()
            self._append_event_in_session(
                session,
                job_id=job_id,
                owner=owner,
                payload={
                    "event": "snapshot",
                    "timestamp": now.isoformat(),
                    "snapshot": {
                        "id": job_id,
                        "state": "DONE",
                        "url": url,
                        "progress": {"done": record.tiles_total, "total": record.tiles_total},
                        "manifest_path": str(paths.manifest_path),
                        "profile_id": None,
                        "cache_hit": False,
                        "tags": [],
                    },
                    "data": {"reason": "bundle-import", "bundle_sha256": result["bundle_sha256"]},
                },
            )
            if cancelled is not None and cancelled.is_set():
                raise CancelledError("Bundle import cancelled")
            session.commit()
        return result

    @staticmethod
    def load_bundle(
        bundle_path: Path,
        *,
        require_tiles: bool = False,
        replay_pixels: bool = False,
        restore_root: Path | None = None,
        cancelled: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Verify an archive, optionally staging bounded public source evidence.

        ``restore_root`` must be a private empty directory. Its staged files
        are not published runs. Permissions, owners, links, exports, and
        database state are never restored from the archive.
        """
        if not bundle_path.exists():
            raise FileNotFoundError(bundle_path)
        restoring = restore_root is not None
        if restoring and bundle_path.stat().st_size > MAX_BUNDLE_IMPORT_BYTES:
            raise BundleLimitError("Compressed archive exceeds the 128 MiB import limit")
        if restore_root is not None:
            if not restore_root.is_dir() or any(restore_root.iterdir()):
                raise ValueError("Bundle restore requires a private empty staging directory")
        documents: dict[str, bytes] = {}
        inventory: dict[str, dict[str, Any]] = {}
        pixels: dict[str, bytes] = {}
        restored: set[str] = set()
        member_paths: set[str] = set()
        root: str | None = None
        retained_bytes = 0
        require_tiles = require_tiles or replay_pixels or restoring
        evidence_paths = {
            "out.md",
            "links.json",
            "artifact/artifacts.json",
            TILE_MANIFEST,
            "artifact/dom.html",
            "artifact/dom_overlay.json",
            "artifact/ocr_layout.json",
        }
        try:
            dctx = zstd.ZstdDecompressor()
            with open(bundle_path, "rb") as fh:
                with dctx.stream_reader(fh) as reader:
                    bounded = (
                        _BundleReadLimit(
                            reader,
                            limit=MAX_BUNDLE_EXPANDED_BYTES,
                            cancelled=cancelled,
                        )
                        if restoring
                        else reader
                    )
                    with tarfile.open(
                        mode="r|",
                        fileobj=cast(BinaryIO, bounded),
                        tarinfo=_BundleTarInfo if restoring else tarfile.TarInfo,
                    ) as tar:
                        # Paths above are sufficient for duplicate detection. Do
                        # not retain TarInfo objects for every screenshot.
                        tar.stream = True
                        mode = tar.pax_headers.get(BUNDLE_TILE_MODE_HEADER)
                        if mode not in {None, "full", "compact"}:
                            raise ValueError("Invalid bundle tile mode")
                        if restoring and mode == "compact":
                            raise ValueError(
                                "Import requires a full bundle with screenshot tiles; compact bundles cannot be restored"
                            )
                        for member in tar:
                            if cancelled is not None and cancelled.is_set():
                                raise CancelledError("Bundle import cancelled")
                            if restoring and len(member_paths) >= MAX_BUNDLE_MEMBERS:
                                raise BundleLimitError(
                                    "Archive exceeds the 8192-member import limit"
                                )
                            path = PurePosixPath(member.name)
                            if (
                                not path.parts
                                or path.is_absolute()
                                or ".." in path.parts
                                or "\\" in member.name
                                or path.as_posix() != member.name
                                or (
                                    restoring
                                    and (
                                        len(member.name) > 4096
                                        or any(":" in part for part in path.parts)
                                    )
                                )
                            ):
                                raise ValueError(f"Invalid bundle path: {member.name}")
                            if root is None:
                                # Legacy flat bundles may open with manifest.json.
                                root = (
                                    ""
                                    if len(path.parts) == 1 and member.isfile()
                                    else path.parts[0]
                                )
                            if root and path.parts[0] != root:
                                raise ValueError("Bundle combines multiple capture roots")
                            rel = path.relative_to(root).as_posix() if root else path.as_posix()
                            if rel in member_paths:
                                raise ValueError(f"Duplicate bundle member: {rel}")
                            member_paths.add(rel)
                            if member.isdir():
                                continue
                            if (
                                not member.isfile()
                                or rel == "."
                                or (restoring and member.sparse is not None)
                            ):
                                raise ValueError(f"Unsupported bundle member: {rel}")
                            tile_path = re.fullmatch(r"artifact/tiles/tile_[0-9]{4,}\.png", rel)
                            keep_file = restoring and (rel in evidence_paths or bool(tile_path))
                            if restoring:
                                limit = (
                                    MAX_BUNDLE_TILE_BYTES
                                    if tile_path
                                    else MAX_BUNDLE_METADATA_BYTES
                                    if rel in evidence_paths | {"manifest.json"}
                                    else MAX_BUNDLE_EXPANDED_BYTES
                                )
                                if member.size < 0 or member.size > limit:
                                    raise BundleLimitError(
                                        f"Archive member exceeds its import limit: {rel}"
                                    )
                            extracted = tar.extractfile(member)
                            if extracted is None:
                                raise ValueError(f"Unreadable bundle member: {rel}")
                            keep_tile = replay_pixels and tile_path
                            if keep_tile or rel in {
                                "manifest.json",
                                "out.md",
                                "links.json",
                                "artifact/artifacts.json",
                            }:
                                retained_bytes += member.size
                                if replay_pixels and retained_bytes > 256 * 1024 * 1024:
                                    raise ValueError(
                                        "Archived OCR inputs exceed the 256 MiB replay limit"
                                    )
                                data = extracted.read()
                                if len(data) != member.size:
                                    raise ValueError(f"Truncated bundle member: {rel}")
                                (pixels if keep_tile else documents)[rel] = data
                                digest = hashlib.sha256(data).hexdigest()
                                if keep_file and restore_root is not None:
                                    destination = restore_root / rel
                                    destination.parent.mkdir(parents=True, exist_ok=True)
                                    destination.write_bytes(data)
                                    restored.add(rel)
                            else:
                                file_hash = hashlib.sha256()
                                destination = (
                                    restore_root / rel
                                    if keep_file and restore_root is not None
                                    else None
                                )
                                if destination is not None:
                                    destination.parent.mkdir(parents=True, exist_ok=True)
                                with (
                                    destination.open("xb")
                                    if destination is not None
                                    else nullcontext() as output
                                ):
                                    seen = 0
                                    while block := extracted.read(64 * 1024):
                                        if cancelled is not None and cancelled.is_set():
                                            raise CancelledError("Bundle import cancelled")
                                        seen += len(block)
                                        file_hash.update(block)
                                        if output is not None:
                                            output.write(block)
                                    if seen != member.size:
                                        raise ValueError(f"Truncated bundle member: {rel}")
                                if destination is not None:
                                    restored.add(rel)
                                digest = file_hash.hexdigest()
                            inventory[rel] = {"path": rel, "size": member.size, "sha256": digest}
                        # A second tar after the end marker can hide a conflicting
                        # manifest from consumers that stop at the first archive.
                        while padding := tar.fileobj.read(64 * 1024):
                            if any(padding):
                                raise ValueError("Unexpected data after bundle end marker")
        except (BundleLimitError, CancelledError):
            raise
        except Exception as exc:
            raise ValueError(f"Corrupt bundle archive {bundle_path}: {exc}") from exc

        if "manifest.json" not in documents:
            raise ValueError(f"Bundle {bundle_path} is missing manifest.json")
        try:
            manifest = json.loads(
                documents["manifest.json"].decode("utf-8"), object_pairs_hook=_unique_fields
            )
        except Exception as exc:
            raise ValueError(f"Corrupt manifest.json inside bundle {bundle_path}: {exc}") from exc
        if not isinstance(manifest, Mapping):
            raise ValueError(f"Invalid manifest.json inside bundle {bundle_path}")
        if restoring:
            bindings = manifest.get("artifact_sha256")
            required = (evidence_paths & inventory.keys()) | {"out.md", "artifact/artifacts.json"}
            if not isinstance(bindings, dict) or not required <= bindings.keys():
                raise ValueError(
                    "Import requires published hashes for Markdown, tile inventory, and every restored evidence file"
                )
            if any(
                not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                for value in bindings.values()
            ):
                raise ValueError("Invalid published capture file hash")
            if restore_root is not None:
                original = restore_root / "artifact/imported_manifest.json"
                original.parent.mkdir(parents=True, exist_ok=True)
                original.write_bytes(documents["manifest.json"])

        # Compare the bytes actually streamed from the archive with the
        # publisher's capture manifest, including files we never deserialize.
        # Older captures predate these hashes and still verify tile-by-tile.
        _verify_capture_hashes(manifest, {path: row["sha256"] for path, row in inventory.items()})

        declared: set[str] = set()
        included = {rel for rel in inventory if rel.startswith("artifact/tiles/")}
        if mode == "compact" and (
            included or any(rel.startswith("artifact/abandoned/") for rel in inventory)
        ):
            raise ValueError("Compact bundle contains screenshot tiles")
        artifacts_list = []
        tiles_verified = 0
        if "artifact/artifacts.json" in documents:
            try:
                artifacts_list = json.loads(
                    documents["artifact/artifacts.json"].decode("utf-8"),
                    object_pairs_hook=_unique_fields,
                )
            except Exception as exc:
                raise ValueError(
                    f"Corrupt artifacts.json inside bundle {bundle_path}: {exc}"
                ) from exc
            if not isinstance(artifacts_list, list):
                raise ValueError("Invalid bundle tile inventory: expected a list")
            for index, item in enumerate(artifacts_list):
                if not isinstance(item, Mapping):
                    raise ValueError("Invalid bundle tile inventory entry")
                rel = str(item.get("path") or "").replace("\\", "/").strip()
                if not rel or rel in declared:
                    raise ValueError(f"Empty or duplicate tile path in bundle inventory: {rel!r}")
                # Older inventories identify a tile by path alone. If both
                # identities exist, they must agree with the published order.
                ordinal = item.get("index", index)
                if (
                    type(ordinal) is not int
                    or ordinal != index
                    or rel != f"artifact/tiles/tile_{index:04d}.png"
                ):
                    raise ValueError(f"Invalid bundle tile order or path: {rel!r}")
                declared.add(rel)
                tile = inventory.get(rel)
                expected_sha = item.get("sha256")
                if tile is None:
                    if require_tiles or mode == "full" or included:
                        raise ValueError(f"Missing declared bundle tile: {rel}")
                    if TILE_MANIFEST in inventory and not re.fullmatch(
                        r"[a-f0-9]{64}", str(expected_sha)
                    ):
                        raise ValueError(f"Invalid SHA256 for compact bundle tile: {rel}")
                    continue
                if (require_tiles or TILE_MANIFEST in inventory or expected_sha) and tile[
                    "sha256"
                ] != expected_sha:
                    raise ValueError(
                        f"Bundle tile SHA256 mismatch for {rel}: "
                        f"expected {expected_sha}, got {tile['sha256']}"
                    )
                if expected_sha:
                    tiles_verified += 1

        if TILE_MANIFEST in inventory:
            _verify_tile_manifest(
                artifacts_list if "artifact/artifacts.json" in documents else None,
                inventory[TILE_MANIFEST]["sha256"],
            )
        if require_tiles or "artifact/artifacts.json" in documents:
            if included - declared:
                raise ValueError("Bundle contains undeclared screenshot tiles")
            total = manifest.get("tiles_total")
            if total is not None and (type(total) is not int or total != len(declared)):
                raise ValueError("Bundle tile count does not match manifest.tiles_total")
        if restoring and not declared:
            raise ValueError("Import requires a full bundle with at least one screenshot tile")

        markdown = documents.get("out.md", b"").decode("utf-8")
        links: list[dict[str, Any]] = []
        if "links.json" in documents:
            try:
                raw_links = json.loads(
                    documents["links.json"].decode("utf-8"), object_pairs_hook=_unique_fields
                )
                if isinstance(raw_links, list):
                    links = [dict(x) for x in raw_links if isinstance(x, Mapping)]
            except Exception as exc:
                raise ValueError(f"Corrupt links.json inside bundle {bundle_path}: {exc}") from exc

        return {
            "manifest": dict(manifest),
            "markdown": markdown,
            "links": links,
            "files": [inventory[rel] for rel in sorted(inventory)],
            "tiles_verified": tiles_verified,
            **({"pixels": pixels} if replay_pixels else {}),
            **({"tiles": artifacts_list} if replay_pixels or restoring else {}),
            **({"restored": sorted(restored)} if restoring else {}),
        }

    def upsert_embeddings(
        self,
        *,
        run_id: str,
        sections,
        model: str | None = None,
        replace_run: bool = True,
    ) -> None:
        """Atomically persist vector rows and run metadata; empty batches are a no-op."""
        from .embeddings import upsert_embeddings as _upsert

        section_list = list(sections)
        if not section_list:
            return
        with self.session() as session:
            # Serialize append compatibility checks with competing writers.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            metadata = _upsert(
                session=session,
                run_id=run_id,
                sections=section_list,
                model=model,
                replace_run=replace_run,
                commit=False,
            )
            run = session.get(RunRecord, run_id)
            if run is not None and metadata is not None:
                run.embedding_model, run.embedding_dim = metadata
                session.add(run)
            session.commit()

    @staticmethod
    def _write_index(
        session: Session,
        record: RunRecord,
        sections: Sequence[SectionEmbedding],
        *,
        model: str,
        replace_run: bool,
    ) -> int:
        """Write rows and run metadata together inside the caller's immediate transaction."""
        from app.embeddings import upsert_embeddings as _upsert

        connection = session.connection()
        removed = 0
        if replace_run:
            removed = int(
                connection.exec_driver_sql(
                    "SELECT count(*) FROM section_embeddings WHERE run_id = ?",
                    (record.id,),
                ).scalar_one()
            )
        if sections:
            metadata = _upsert(
                session=session,
                run_id=record.id,
                sections=sections,
                model=model,
                replace_run=replace_run,
                commit=False,
            )
            assert metadata is not None
            record.embedding_model, record.embedding_dim = metadata
        elif replace_run:
            # An empty replacement also clears stale metadata left without vectors.
            for table in (
                "section_embeddings",
                "section_embedding_meta",
                "section_embedding_sources",
            ):
                connection.exec_driver_sql(f"DELETE FROM {table} WHERE run_id = ?", (record.id,))
            record.embedding_model = None
            record.embedding_dim = None
        session.add(record)
        return removed

    def _check_index_markdown(self, record: RunRecord, digest: str, size: int) -> None:
        from app.retrieval import IndexRebuildError

        try:
            # Hash the canonical bytes directly. Reject a replacement of a
            # different size before streaming it under the SQLite writer lock.
            path = self._paths_for_record(record).markdown_path
            with path.open("rb") as handle:
                matched = (
                    os.fstat(handle.fileno()).st_size == size
                    and hashlib.file_digest(handle, "sha256").hexdigest() == digest
                )
        except (OSError, ValueError) as exc:
            raise IndexRebuildError(
                "source_changed",
                "Canonical Markdown became unavailable during indexing",
                409,
            ) from exc
        if not matched:
            raise IndexRebuildError(
                "source_changed", "Canonical Markdown changed during indexing", 409
            )

    def _check_index_source(self, record: RunRecord, source: IndexWriteSource) -> None:
        from app.retrieval import IndexRebuildError

        if (
            record.started_at != source.started_at
            or record.cache_path != source.cache_path
            or record.manifest_path != source.manifest_path
        ):
            raise IndexRebuildError("source_changed", "Capture changed during indexing", 409)
        if source.markdown_sha256 is not None:
            self._check_index_markdown(record, source.markdown_sha256, source.markdown_bytes)

    def publish_index_embeddings(
        self,
        source: IndexWriteSource,
        *,
        owner: str | None,
        sections: Sequence[SectionEmbedding],
        model: str,
        replace_run: bool,
    ) -> int:
        """Publish only if the authorized capture still matches the provider input."""
        with self.session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            record = self._owned_index_record(session, job_id=source.job_id, owner=owner)
            self._check_index_source(record, source)
            removed = self._write_index(
                session, record, sections, model=model, replace_run=replace_run
            )
            session.commit()
            return removed

    def replace_rebuilt_embeddings(
        self,
        *,
        job_id: str,
        owner: str | None,
        markdown_sha256: str,
        sections: Sequence[SectionEmbedding],
        model: str,
        crawl_id: str | None = None,
    ) -> int:
        """Replace one canonical index only while its source and ownership still match."""
        from app.embeddings import SectionEmbedding
        from app.retrieval import IndexRebuildError, _read_rebuild_markdown, _rebuild_sections

        section_list = list(sections)
        with self.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            record = self._index_rebuild_record(
                session,
                job_id=job_id,
                owner=owner,
                crawl_id=crawl_id,
            )
            markdown = _read_rebuild_markdown(self, record)
            current_digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
            if current_digest != markdown_sha256:
                raise IndexRebuildError(
                    "source_changed",
                    "Canonical Markdown changed while rebuilding; retry this capture",
                    409,
                )
            expected = {
                spec["section_id"]: spec for spec in _rebuild_sections(markdown, job_id=job_id)
            }
            if not isinstance(model, str) or not model.strip():
                raise ValueError("A rebuild requires a nonempty embedding model")
            if len(section_list) != len(expected):
                raise ValueError(
                    "Rebuild embeddings must cover every canonical passage exactly once"
                )
            seen: set[str] = set()
            for section in section_list:
                if not isinstance(section, SectionEmbedding):
                    raise ValueError("Rebuild requires source-bound section embeddings")
                spec = expected.get(section.section_id)
                source = section.source
                if (
                    spec is None
                    or section.section_id in seen
                    or source is None
                    or section.model != model
                    or source.markdown_sha256 != current_digest
                    or source.start_char != spec["start_char"]
                    or source.end_char != spec["end_char"]
                    or source.text_sha256
                    != hashlib.sha256(spec["text"].encode("utf-8")).hexdigest()
                    or section.tile_start != spec["tile_start"]
                    or section.tile_end != spec["tile_end"]
                ):
                    raise ValueError("Rebuild embeddings do not match the canonical source")
                seen.add(section.section_id)

            removed = self._write_index(
                session, record, section_list, model=model, replace_run=True
            )
            session.commit()
            return removed

    def delete_section_embeddings(
        self,
        *,
        job_id: str,
        model: str | None = None,
    ) -> int:
        """Drop all section embeddings for a job (optionally scoped to ``model``)."""
        from .embeddings import delete_embeddings as _delete_embeddings

        with self.session() as session:
            deleted = _delete_embeddings(session=session, run_id=job_id, model=model)
            if deleted > 0:
                run = session.get(RunRecord, job_id)
                if run is not None:
                    run.embedding_model = None
                    run.embedding_dim = None
                    session.add(run)
                    session.commit()
            return deleted

    def search_section_embeddings(
        self,
        *,
        job_id: str,
        vector: Sequence[float],
        top_k: int,
        model: str | None = None,
        embedding_space: str | None = None,
    ) -> tuple[int, list[EmbeddingMatch]]:
        with self.session() as session:
            source_bindings = None
            if embedding_space is not None:
                from .embeddings import EmbeddingIndexConflict, EmbeddingSource
                from .retrieval import _read_markdown

                # Pin the database snapshot before reading canonical Markdown.
                # A concurrent replacement must not slip between the source
                # compatibility check and the cosine-distance query.
                session.connection().exec_driver_sql("BEGIN")
                record = session.get(RunRecord, job_id)
                owner = current_owner()
                if record is None or (owner is not None and record.owner_key != owner):
                    raise KeyError(f"Run {job_id!r} not found")
                try:
                    markdown = _read_markdown(self, job_id, record=record)
                except (OSError, UnicodeError, ValueError) as exc:
                    raise EmbeddingIndexConflict(
                        "Canonical Markdown is unavailable for source verification. "
                        "Restore the capture and reindex through embeddings/store."
                    ) from exc
                document_sha256 = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
                source_bindings = {
                    str(section["section_id"]): EmbeddingSource(
                        markdown_sha256=document_sha256,
                        start_char=section["start_char"],
                        end_char=section["end_char"],
                        text_sha256=hashlib.sha256(section["text"].encode("utf-8")).hexdigest(),
                        embedding_space=embedding_space,
                    )
                    for section in _extract_sections_for_embedding(markdown, job_id=job_id)
                }
            return search_embeddings(
                session=session,
                run_id=job_id,
                query_vector=vector,
                top_k=top_k,
                model=model,
                source_bindings=source_bindings,
            )

    def search_embeddings_multi(
        self,
        *,
        vector: Sequence[float],
        top_k: int,
        run_ids: Sequence[str] | None = None,
        model: str | None = None,
    ) -> tuple[int, list[EmbeddingMatch]]:
        from .embeddings import search_embeddings_across_runs

        with self.session() as session:
            return search_embeddings_across_runs(
                session=session,
                query_vector=vector,
                top_k=top_k,
                run_ids=run_ids,
                model=model,
            )

    async def afetch_run(self, job_id: str) -> RunRecord | None:
        if "fetch_run" in self.__dict__:
            return await asyncio.to_thread(self.fetch_run, job_id)
        async with self.async_session() as session:
            record = await session.get(RunRecord, job_id)
            owner = current_owner()
            if record is not None and owner is not None and record.owner_key != owner:
                return None
            return record

    async def alist_runs(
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
    ) -> tuple[list[RunRecord], int]:
        if "list_runs" in self.__dict__:
            return await asyncio.to_thread(
                partial(
                    self.list_runs,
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
            )
        statement = self._run_listing_statement(
            state=state,
            profile_id=profile_id,
            owner=owner,
            enforce_owner=enforce_owner,
            url_contains=url_contains,
            cache_hit=cache_hit,
            tag=tag,
        )
        async with self.async_session() as session:
            total = await session.scalar(select(func.count()).select_from(statement.subquery()))
            page = (
                statement.order_by(col(RunRecord.started_at).desc(), col(RunRecord.id))
                .offset(max(0, offset))
                .limit(max(1, limit))
            )
            return list((await session.scalars(page)).all()), int(total or 0)

    async def acache_stats(self) -> dict[str, Any]:
        # The reusable-entry check includes filesystem IO. Share the exact same
        # completion-time TTL and artifact checks as the synchronous interface.
        return await self._run_file_io(self.cache_stats)

    async def ainvalidate_cache_key(self, target: str) -> int:
        if "invalidate_cache_key" in self.__dict__:
            return await asyncio.to_thread(self.invalidate_cache_key, target)
        cleaned = str(target or "").strip()
        if not cleaned:
            return 0
        normalized_url = normalize_capture_url(cleaned) if "://" in cleaned else None
        async with self.async_session() as session:
            rows = list((await session.scalars(select(RunRecord))).all())
            invalidated = 0
            for r in rows:
                match_key = r.cache_key == cleaned
                match_url = (
                    normalized_url is not None and normalize_capture_url(r.url) == normalized_url
                )
                if (match_key or match_url) and not bool(getattr(r, "cache_invalidated", False)):
                    r.cache_invalidated = True
                    session.add(r)
                    invalidated += 1
            if invalidated:
                await session.commit()
            return invalidated

    async def aclear_cache(self) -> int:
        if "clear_cache" in self.__dict__:
            return await asyncio.to_thread(self.clear_cache)
        async with self.async_session() as session:
            rows = list((await session.scalars(select(RunRecord))).all())
            cleared = 0
            for r in rows:
                if r.status == "DONE" and not bool(getattr(r, "cache_invalidated", False)):
                    r.cache_invalidated = True
                    session.add(r)
                    cleared += 1
            if cleared:
                await session.commit()
            return cleared

    async def acache_path_references(self, job_id: str) -> list[str]:
        if "cache_path_references" in self.__dict__:
            return await asyncio.to_thread(self.cache_path_references, job_id)
        async with self.async_session() as session:
            record = await session.get(RunRecord, job_id)
            if record is None:
                return []
            stmt = select(RunRecord.id).where(
                col(RunRecord.id) != job_id,
                or_(
                    col(RunRecord.cache_path) == record.cache_path,
                    col(RunRecord.manifest_path) == record.manifest_path,
                    col(RunRecord.cache_source_job_id) == job_id,
                ),
            )
            res = await session.scalars(stmt)
            return sorted(str(jid) for jid in res.all() if jid)

    async def alist_webhooks(self, job_id: str) -> list[WebhookRecord]:
        if "list_webhooks" in self.__dict__:
            return await asyncio.to_thread(self.list_webhooks, job_id)
        async with self.async_session() as session:
            run = await session.get(RunRecord, job_id)
            if run is None:
                msg = f"Unknown job_id {job_id}"
                raise KeyError(msg)
            stmt = (
                select(WebhookRecord)
                .where(col(WebhookRecord.job_id) == job_id)
                .order_by(col(WebhookRecord.id))
            )
            return list((await session.scalars(stmt)).all())

    async def aupsert_embeddings(
        self,
        *,
        run_id: str,
        sections: Sequence[Any],
        model: str | None = None,
        replace_run: bool = True,
    ) -> None:
        # SQLAlchemy run_sync yields on database I/O, but vector validation and
        # serialization still execute on its caller's thread.
        await self._run_file_io(
            partial(
                self.upsert_embeddings,
                run_id=run_id,
                sections=sections,
                model=model,
                replace_run=replace_run,
            )
        )

    async def adelete_section_embeddings(
        self,
        *,
        job_id: str,
        model: str | None = None,
    ) -> int:
        if "delete_section_embeddings" in self.__dict__:
            return await asyncio.to_thread(
                partial(self.delete_section_embeddings, job_id=job_id, model=model)
            )
        from .embeddings import delete_embeddings as _delete_embeddings

        async with self.async_session() as session:
            deleted = await session.run_sync(
                lambda sync_s: _delete_embeddings(session=sync_s, run_id=job_id, model=model)
            )
            if deleted > 0:
                run = await session.get(RunRecord, job_id)
                if run is not None:
                    run.embedding_model = None
                    run.embedding_dim = None
                    session.add(run)
            await session.commit()
            return int(deleted)

    async def asearch_section_embeddings(
        self,
        *,
        job_id: str,
        vector: Sequence[float],
        top_k: int,
        model: str | None = None,
        embedding_space: str | None = None,
    ) -> tuple[int, list[EmbeddingMatch]]:
        if embedding_space is not None:
            return await self._run_file_io(
                partial(
                    self.search_section_embeddings,
                    job_id=job_id,
                    vector=vector,
                    top_k=top_k,
                    model=model,
                    embedding_space=embedding_space,
                )
            )
        if "search_section_embeddings" in self.__dict__:
            return await asyncio.to_thread(
                partial(
                    self.search_section_embeddings,
                    job_id=job_id,
                    vector=vector,
                    top_k=top_k,
                    model=model,
                )
            )
        async with self.async_session() as session:
            return await session.run_sync(
                lambda sync_s: search_embeddings(
                    session=sync_s,
                    run_id=job_id,
                    query_vector=vector,
                    top_k=top_k,
                    model=model,
                )
            )

    async def asearch_embeddings_multi(
        self,
        *,
        vector: Sequence[float],
        top_k: int,
        run_ids: Sequence[str] | None = None,
        model: str | None = None,
    ) -> tuple[int, list[EmbeddingMatch]]:
        from .embeddings import search_embeddings_across_runs

        async with self.async_session() as session:
            return await session.run_sync(
                lambda sync_s: search_embeddings_across_runs(
                    session=sync_s,
                    query_vector=vector,
                    top_k=top_k,
                    run_ids=run_ids,
                    model=model,
                )
            )

    async def _run_file_io[T](self, operation: Callable[..., T], *args: Any) -> T:
        """Keep an IO permit until its thread exits, including cancelled reads."""
        async with self._io_semaphore:
            worker = asyncio.create_task(asyncio.to_thread(operation, *args))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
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

    async def aread_manifest(self, job_id: str) -> dict[str, Any]:
        return await self._run_file_io(self.read_manifest, job_id)

    async def aread_markdown(self, job_id: str) -> str:
        return await self._run_file_io(self.read_markdown, job_id)

    async def aread_links(self, job_id: str) -> list[dict[str, Any]] | dict[str, Any]:
        return await self._run_file_io(self.read_links, job_id)

    async def aread_artifacts(self, job_id: str) -> list[dict[str, object]]:
        return await self._run_file_io(self.read_artifacts, job_id)

    async def aresolve_artifact(self, job_id: str, relative_path: str) -> Path:
        return await self._run_file_io(self.resolve_artifact, job_id, relative_path)

    async def ainventory_artifacts(self, job_id: str) -> dict[str, Any]:
        return await self._run_file_io(self.inventory_artifacts, job_id)

    async def adelete_run(self, job_id: str) -> bool:
        return await self._run_file_io(self.delete_run, job_id)


def build_store(config: StorageConfig | None = None) -> Store:
    """Convenience wrapper used by FastAPI startup hooks."""

    return Store(config=config)


def _closest_terms(
    line: str,
    patterns: Sequence[re.Pattern[str]],
) -> tuple[re.Match[str], int]:
    """Find the shortest stretch with every term that this line holds: its first match and its end.

    A long paragraph often has a word such as "the" far before the passage that was asked for.
    """
    found = sorted(
        (
            (match, index)
            for index, pattern in enumerate(patterns)
            for match in pattern.finditer(line)
        ),
        key=lambda item: item[0].start(),
    )
    terms = len({index for _, index in found})
    first, end = found[0][0], max(match.end() for match, _ in found)
    latest: dict[int, re.Match[str]] = {}
    for match, index in found:
        latest[index] = match
        if len(latest) == terms:
            start = min(latest.values(), key=lambda item: item.start())
            stop = max(item.end() for item in latest.values())
            if stop - start.start() < end - first.start():
                first, end = start, stop
    return first, end


def _markdown_search_hit(
    markdown: str,
    patterns: Sequence[re.Pattern[str]],
    context_chars: int,
    *,
    segments: Sequence[tuple[int, int]] | None = None,
) -> dict[str, Any] | None:
    """Match captured content without inventing spans across provenance metadata."""
    from app.citations import _visible_source_regions

    if segments is None:
        segments = _visible_source_regions(markdown)

    first_matches: list[tuple[int, int, int, int]] = []
    for pattern in patterns:
        for left, right in segments:
            match = pattern.search(markdown, left, right)
            if match is not None:
                first_matches.append((match.start(), match.end(), left, right))
                break
        else:
            return None
    if not first_matches:
        return None

    anchor_start, anchor_end, segment_start, segment_end = min(first_matches)
    score = 0.0
    best_line: tuple[int, str] | None = None
    # Prefer the line with the most of the terms, then the densest, then the first. By density
    # alone a line "of the" would beat the sentence that holds every word of the query.
    for left, right in segments:
        line_start = left
        for line in markdown[left:right].splitlines(keepends=True):
            terms = sum(pattern.search(line) is not None for pattern in patterns)
            density = min(1.0, terms / max(1, len(line.split())))
            if terms and terms + density > score:
                score = terms + density
                best_line = line_start, line
                segment_start, segment_end = left, right
            line_start += len(line)
    if best_line is not None:
        line_start, line = best_line
        first, _ = _closest_terms(line, patterns)
        anchor_start, anchor_end = line_start + first.start(), line_start + first.end()

    # Keep the excerpt verbatim and inside the same visible source segment.
    # Regex offsets refer to the original string even for Unicode case matches.
    line_start = max(segment_start, markdown.rfind("\n", segment_start, anchor_start) + 1)
    newline = markdown.find("\n", anchor_end, segment_end)
    line_end = segment_end if newline == -1 else newline
    start = max(line_start, anchor_start - context_chars)
    finish = min(line_end, anchor_end + context_chars)
    excerpt = markdown[start:finish]
    start += len(excerpt) - len(excerpt.lstrip())
    finish -= len(excerpt) - len(excerpt.rstrip())
    quote = markdown[start:finish]
    if not quote:
        return None
    return {
        "matched_line": quote,
        "line_number": markdown.count("\n", 0, start) + 1,
        "score": score or float(len(patterns)),
        "quote": quote,
        "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "match_start": start,
        "match_end": finish,
    }


def _split_url(url: str) -> tuple[str, str]:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = parsed.hostname or "unknown-host"
    path = parsed.path or "home"
    slug = _SLUG_PATTERN.sub("-", path.lower()).strip("-") or "home"
    # Add a short hash of the full URL so distinct query strings do not collide.
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:8]
    return host.replace(":", "-"), f"{slug}-{digest}"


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


def _normalize_manifest_cache_key(manifest_dict: dict[str, Any]) -> None:
    """Recompute cache key from runtime backend fields when cache seed is present."""

    cache_seed_raw = manifest_dict.get("cache_seed")
    backend_id_raw = manifest_dict.get("backend_id")
    backend_mode_raw = manifest_dict.get("backend_mode")
    hardware_path_raw = manifest_dict.get("hardware_path")
    if not (
        isinstance(cache_seed_raw, str)
        and cache_seed_raw.strip()
        and isinstance(backend_id_raw, str)
        and backend_id_raw.strip()
        and isinstance(backend_mode_raw, str)
        and backend_mode_raw.strip()
        and isinstance(hardware_path_raw, str)
        and hardware_path_raw.strip()
    ):
        return
    cache_seed = cache_seed_raw.strip()
    backend_id = backend_id_raw.strip()
    backend_mode = backend_mode_raw.strip()
    hardware_path = hardware_path_raw.strip()
    chain_raw = manifest_dict.get("fallback_chain")
    chain: list[str] = []
    if isinstance(chain_raw, (list, tuple)):
        chain = [str(entry).strip() for entry in chain_raw if str(entry).strip()]
    if not chain:
        chain = [backend_id]
    served_ocr_model = manifest_dict.get("served_ocr_model")
    ocr_model = manifest_dict.get("ocr_model")
    manifest_dict["cache_key"] = _build_runtime_cache_key(
        cache_seed=cache_seed,
        backend_id=backend_id,
        backend_mode=backend_mode,
        hardware_path=hardware_path,
        fallback_chain=chain,
        served_ocr_model=str(served_ocr_model) if isinstance(served_ocr_model, str) else None,
        ocr_model=str(ocr_model) if isinstance(ocr_model, str) else None,
    )


def _cache_segments(cache_key: str) -> tuple[str, str]:
    """Return (bucket, normalized_key) segments for cache directories."""

    normalized = re.sub(r"[^a-z0-9]", "-", cache_key.lower()).strip("-")
    if not normalized:
        normalized = "cache"
    bucket = normalized[:2].ljust(2, "0")
    return bucket, normalized


async def _open_async_sqlite(db_path: Path) -> aiosqlite.Connection:
    """Own native connection setup until it is pooled or explicitly closed."""

    async def initialize() -> aiosqlite.Connection:
        connection = await aiosqlite.connect(db_path, check_same_thread=False, timeout=30.0)
        try:
            await connection.enable_load_extension(True)
            try:
                await connection.load_extension(sqlite_vec.loadable_path())
            finally:
                await connection.enable_load_extension(False)
            async with connection.execute("PRAGMA journal_mode=WAL") as cursor:
                result = await cursor.fetchone()
                if result and result[0].lower() != "wal":
                    LOGGER.warning("Failed to enable WAL mode, got: %s", result[0])
            async with connection.execute("PRAGMA synchronous=NORMAL") as cursor:
                await cursor.fetchone()
            async with connection.execute("PRAGMA busy_timeout=30000") as cursor:
                await cursor.fetchone()
        except BaseException:
            await connection.close()
            raise
        return connection

    setup = asyncio.create_task(initialize())
    try:
        return await asyncio.shield(setup)
    except asyncio.CancelledError:
        # Cancelling an await cannot stop sqlite3.connect or a PRAGMA already
        # running on the driver's thread. Drain it, then close the unclaimed
        # handle before allowing the pool checkout to finish cancelling.
        async def discard() -> None:
            try:
                connection = await setup
            except (Exception, asyncio.CancelledError):
                return
            await connection.close()

        cleanup = asyncio.create_task(discard())
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
        raise


def _create_async_engine(db_path: Path) -> AsyncEngine:
    return create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        async_creator=partial(_open_async_sqlite, db_path),
    )


def _create_engine(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={
            "check_same_thread": False,
            "timeout": 30.0,  # Longer timeout for concurrent writes
        },
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, connection_record) -> None:
        dbapi_connection.enable_load_extension(True)
        sqlite_vec.load(dbapi_connection)
        # Enable WAL mode for concurrent read/write operations
        # Concurrent first opens can receive SQLITE_BUSY immediately during
        # a journal-mode upgrade, even with sqlite3's busy timeout configured.
        deadline = time.monotonic() + 30.0
        while True:
            try:
                result = dbapi_connection.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as exc:
                if (
                    getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.05)
        if result and result[0].lower() != "wal":
            LOGGER.warning("Failed to enable WAL mode, got: %s", result[0])
        dbapi_connection.execute("PRAGMA synchronous=NORMAL").fetchone()
        # Set busy timeout to 30 seconds
        dbapi_connection.execute("PRAGMA busy_timeout=30000").fetchone()

    return engine


def _parse_tile_index(filename: str) -> int:
    try:
        stem = Path(filename).stem
        return int(stem.split("_")[-1])
    except Exception:
        return -1


_PROVENANCE_TILE_RE = re.compile(r"<!--\s*source:\s*tile_(\d+)", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_SECTION_SLUG_RE = re.compile(r"[^a-z0-9]+")
# Bound the input represented by a single searchable vector, independently of
# provider request batching. This is a UTF-8 byte budget, not a token guarantee
# for every embedding model; providers can still reject their own token limits.
EMBEDDING_PASSAGE_MAX_BYTES = 8 * 1024


def _slugify_section(text: str) -> str:
    slug = _SECTION_SLUG_RE.sub("-", text.lower()).strip("-")
    return slug or "section"


def _embedding_passages(
    markdown: str,
    *,
    start: int,
    end: int,
    evidence: _SourceEvidence,
    max_tile_default: int,
) -> Iterable[tuple[str, int, int, int, int]]:
    """Partition visible source without truncating text or inventing evidence.

    Each piece maps a visible-text interval back to its original Markdown
    interval. Keeping an interval map instead of per-character coordinates
    bounds memory even for long code lines and documents with many hidden URLs.
    Fences, indentation, Unicode and line endings remain literal source text;
    apparent provenance comments inside code have already been protected by
    the shared evidence parser.
    """
    pieces: list[tuple[int, int, int, int | None]] = []
    fragments: list[str] = []
    visible_end = 0
    first_region = bisect.bisect_right(evidence.visible, start, key=lambda span: span[1])
    for index in range(first_region, len(evidence.visible)):
        left, right = evidence.visible[index]
        if left >= end:
            break
        left, right = max(start, left), min(end, right)
        if left >= right:
            continue
        source_index = bisect.bisect_right(evidence.regions, left, key=lambda region: region[0]) - 1
        marker = evidence.regions[source_index][2] if source_index >= 0 else ""
        match = _PROVENANCE_TILE_RE.match(marker)
        tile = int(match[1]) if match else None
        fragment = markdown[left:right]
        fragments.append(fragment)
        pieces.append((visible_end, visible_end + len(fragment), left, tile))
        visible_end += len(fragment)

    text = "".join(fragments)
    offset = 0
    while offset < len(text):
        # A byte can encode at most one character. Decode only this bounded
        # prefix; an incomplete trailing code point is retried next iteration,
        # so even a single enormous line is fully retained without splitting
        # any Unicode character or allocating an unbounded encoded remainder.
        prefix = text[offset : offset + EMBEDDING_PASSAGE_MAX_BYTES]
        prefix = prefix.encode("utf-8")[:EMBEDDING_PASSAGE_MAX_BYTES].decode(
            "utf-8", errors="ignore"
        )
        stop = offset + len(prefix)
        if stop < len(text):
            # Prefer complete paragraphs, then lines, then words in the latter
            # half of the available window. Fall back to a character boundary
            # for unbroken text/code; never append synthetic closing fences.
            midpoint = len(prefix) // 2
            paragraphs = list(re.finditer(r"\r?\n[ \t]*\r?\n", prefix[midpoint:]))
            if paragraphs:
                stop = offset + midpoint + paragraphs[-1].end()
            elif (newline := prefix.rfind("\n", midpoint)) >= 0:
                stop = offset + newline + 1
            else:
                spaces = list(re.finditer(r"\s+", prefix[midpoint:]))
                if spaces:
                    stop = offset + midpoint + spaces[-1].end()

        passage = text[offset:stop]
        if not passage.strip():
            # Long interparagraph/trailing blank regions carry no searchable
            # evidence. Skip only wholly whitespace windows, retaining exact
            # source coordinates for the next substantive passage.
            offset = stop
            continue

        first = bisect.bisect_right(pieces, offset, key=lambda piece: piece[1])
        last = bisect.bisect_left(pieces, stop, key=lambda piece: piece[1])
        source_start = pieces[first][2] + offset - pieces[first][0]
        source_end = pieces[last][2] + stop - pieces[last][0]
        tiles = {
            tile
            for left, right, _, tile in pieces[first : last + 1]
            if tile is not None and text[max(left, offset) : min(right, stop)].strip()
        }
        tile_start, tile_end = (min(tiles), max(tiles)) if tiles else (0, max_tile_default)
        yield passage, source_start, source_end, tile_start, tile_end
        offset = stop


def _extract_sections_for_embedding(
    markdown: str,
    *,
    job_id: str,
    tiles_total: int | None = None,
    evidence: _SourceEvidence | None = None,
    max_sections: int | None = None,
) -> list[dict[str, Any]]:
    """Embed bounded visible passages with original spans and tile provenance.

    Hidden link metadata and generated appendices must not influence vector
    ranking. Code examples remain literal, including apparent headings/source
    comments. Small sections keep their existing identities and normalized
    text; oversized sections are partitioned using their exact visible source.
    Retrieval can reuse its parse so each document is parsed once.
    """
    if max_sections is not None and (type(max_sections) is not int or max_sections < 1):
        raise ValueError("Embedding passage limit must be a positive integer")
    if not markdown or not markdown.strip():
        return []

    from app.citations import _source_evidence

    evidence = evidence if evidence is not None else _source_evidence(markdown)
    current_tile = 0
    seen_any_tile = False
    raw_sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    preamble_lines: list[str] = []
    preamble_tiles: list[int] = []

    offset = region_index = 0
    for raw_line in markdown.splitlines(keepends=True):
        if max_sections is not None and len(raw_sections) > max_sections:
            raise EmbeddingSectionLimitError(
                "Canonical Markdown exceeds the embedding passage limit"
            )
        line_start = offset
        offset += len(raw_line)
        while (
            region_index < len(evidence.visible) and evidence.visible[region_index][1] <= line_start
        ):
            region_index += 1
        fragments: list[str] = []
        line_tiles: list[int] = []
        index = region_index
        while index < len(evidence.visible) and evidence.visible[index][0] < offset:
            left, right = evidence.visible[index]
            left, right = max(left, line_start), min(right, offset)
            fragment = markdown[left:right]
            fragments.append(fragment)
            if fragment.strip():
                source_index = (
                    bisect.bisect_right(
                        evidence.regions,
                        left,
                        key=lambda region: region[0],
                    )
                    - 1
                )
                marker = evidence.regions[source_index][2] if source_index >= 0 else ""
                if prov_match := _PROVENANCE_TILE_RE.match(marker):
                    current_tile = int(prov_match[1])
                    seen_any_tile = True
                    if current_tile not in line_tiles:
                        line_tiles.append(current_tile)
            index += 1

        line = "".join(fragments).rstrip("\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029")
        stripped = line.strip()
        # Preserve article paragraph breaks, but not lines containing only
        # hidden syntax. Their number/length must not alter the embedding input.
        if not stripped and raw_line.strip():
            continue

        heading_match = _MD_HEADING_RE.match(line) if raw_line.startswith("#") else None
        if heading_match:
            code_index = bisect.bisect_right(evidence.code, line_start, key=lambda span: span[0])
            if code_index and line_start < evidence.code[code_index - 1][1]:
                heading_match = None
        if heading_match:
            if current is not None:
                current["end_char"] = line_start
                raw_sections.append(current)
            elif preamble_lines:
                preamble_text = "\n".join(preamble_lines).strip()
                if preamble_text:
                    raw_sections.append(
                        {
                            "heading": "Introduction",
                            "anchor": "introduction",
                            "start_char": 0,
                            "end_char": line_start,
                            "lines": list(preamble_lines),
                            "tiles": list(preamble_tiles)
                            or ([current_tile] if seen_any_tile else [0]),
                        }
                    )
                preamble_lines.clear()
            heading_text = heading_match.group(2).strip()
            current = {
                "heading": heading_text,
                "anchor": _slugify_section(heading_text),
                "start_char": line_start,
                "lines": [],
                "tiles": line_tiles,
            }
        else:
            if current is None:
                if stripped:
                    preamble_lines.append(line)
                    preamble_tiles.extend(tile for tile in line_tiles if tile not in preamble_tiles)
            else:
                current["lines"].append(line)
                current["tiles"].extend(tile for tile in line_tiles if tile not in current["tiles"])

    if current is not None:
        current["end_char"] = len(markdown)
        raw_sections.append(current)
    elif preamble_lines:
        raw_sections.append(
            {
                "heading": "",
                "anchor": "document",
                "start_char": 0,
                "end_char": len(markdown),
                "lines": list(preamble_lines),
                "tiles": list(preamble_tiles) or ([current_tile] if seen_any_tile else [0]),
            }
        )

    if max_sections is not None and len(raw_sections) > max_sections:
        raise EmbeddingSectionLimitError("Canonical Markdown exceeds the embedding passage limit")
    out: list[dict[str, Any]] = []
    # Reserve every natural slug first. A repeated "Topic" must never take
    # the ID of a literal "Topic-2" elsewhere in the same document.
    natural_ids = {str(section["anchor"]) for section in raw_sections}
    next_suffix: dict[str, int] = {}
    max_tile_default = max(
        0, (tiles_total - 1) if isinstance(tiles_total, int) and tiles_total > 0 else current_tile
    )

    for sec in raw_sections:
        heading = str(sec.get("heading") or "").strip()
        body = "\n".join(sec.get("lines") or []).strip()
        combined = f"{heading}\n{body}".strip() if heading else body
        if not combined:
            continue
        base_anchor = str(sec["anchor"])
        section_id = base_anchor
        suffix = next_suffix.get(base_anchor, 1)
        if suffix > 1:
            while f"{base_anchor}-{suffix}" in natural_ids:
                suffix += 1
            section_id = f"{base_anchor}-{suffix}"
        next_suffix[base_anchor] = suffix + 1

        if len(combined.encode("utf-8")) > EMBEDDING_PASSAGE_MAX_BYTES:
            for number, (passage, start, end, tile_start, tile_end) in enumerate(
                _embedding_passages(
                    markdown,
                    start=sec["start_char"],
                    end=sec["end_char"],
                    evidence=evidence,
                    max_tile_default=max_tile_default,
                ),
                start=1,
            ):
                out.append(
                    {
                        # Natural heading slugs contain no colons, so these IDs
                        # cannot collide with headings or their duplicate suffixes.
                        "section_id": f"{section_id}::p{number}",
                        "heading": heading,
                        "text": passage,
                        "start_char": start,
                        "end_char": end,
                        "tile_start": tile_start,
                        "tile_end": tile_end,
                    }
                )
                if max_sections is not None and len(out) > max_sections:
                    raise EmbeddingSectionLimitError(
                        "Canonical Markdown exceeds the embedding passage limit"
                    )
            continue

        tiles = sec.get("tiles") or []
        if tiles:
            tile_start = int(min(tiles))
            tile_end = int(max(tiles))
        else:
            tile_start = 0
            tile_end = max_tile_default

        out.append(
            {
                "section_id": section_id,
                "heading": heading,
                "text": combined,
                "start_char": sec["start_char"],
                "end_char": sec["end_char"],
                "tile_start": tile_start,
                "tile_end": max(tile_start, tile_end),
            }
        )
        if max_sections is not None and len(out) > max_sections:
            raise EmbeddingSectionLimitError(
                "Canonical Markdown exceeds the embedding passage limit"
            )

    return out


def _apply_manifest_metadata(record: RunRecord, manifest: Mapping[str, object] | Any) -> None:
    manifest_dict = _manifest_to_dict(manifest)

    def _set(attr: str, value: Any) -> None:
        if value is not None:
            setattr(record, attr, value)

    def _set_int(attr: str, value: Any) -> None:
        coerced = _coerce_int(value)
        if coerced is not None:
            setattr(record, attr, coerced)

    def _set_chain(value: Any) -> None:
        if isinstance(value, (list, tuple)):
            chain = [str(entry) for entry in value if str(entry).strip()]
            if chain:
                record.fallback_chain = chain

    environment = manifest_dict.get("environment")
    if isinstance(environment, Mapping):
        _set("cft_version", environment.get("cft_version"))
        _set("cft_label", environment.get("cft_label"))
        _set("server_runtime", environment.get("server_runtime"))
        _set("playwright_version", environment.get("playwright_version"))
        _set("browser_transport", environment.get("browser_transport"))
        _set("screenshot_style_hash", environment.get("screenshot_style_hash"))
        _set("ocr_model", environment.get("ocr_model"))
        _set("ocr_provider", environment.get("ocr_provider"))
        _set("backend_id", environment.get("ocr_backend_id"))
        _set("backend_mode", environment.get("ocr_backend_mode"))
        _set("hardware_path", environment.get("ocr_hardware_path"))
        _set_chain(environment.get("ocr_fallback_chain"))
        viewport = environment.get("viewport")
        if isinstance(viewport, Mapping):
            _set_int("device_scale_factor", viewport.get("device_scale_factor"))
    else:  # legacy flat manifests
        _set("cft_version", manifest_dict.get("cft_version"))
        _set("cft_label", manifest_dict.get("cft_label"))
        _set("server_runtime", manifest_dict.get("server_runtime"))
        _set("playwright_version", manifest_dict.get("playwright_version"))
        _set("browser_transport", manifest_dict.get("browser_transport"))
        _set("screenshot_style_hash", manifest_dict.get("screenshot_style_hash"))
        _set("ocr_model", manifest_dict.get("model"))
        _set("ocr_provider", manifest_dict.get("ocr_provider"))
        _set_int("device_scale_factor", manifest_dict.get("device_scale_factor"))
    _set("backend_id", manifest_dict.get("backend_id"))
    _set("ocr_model", manifest_dict.get("selected_ocr_model"))
    _set("backend_mode", manifest_dict.get("backend_mode"))
    _set("hardware_path", manifest_dict.get("hardware_path"))
    _set_chain(manifest_dict.get("fallback_chain"))
    if record.backend_id is None:
        provider = (
            str(record.ocr_provider).strip().lower()
            if isinstance(record.ocr_provider, str)
            else None
        )
        if provider not in {"olmocr", "glm-ocr"}:
            provider = None
        model = str(record.ocr_model).strip().lower() if isinstance(record.ocr_model, str) else ""
        inferred_provider = "glm-ocr" if "glm-ocr" in model else (provider or "olmocr")
        inferred_backend = f"{inferred_provider}-remote-openai"
        record.backend_id = inferred_backend
        record.backend_mode = record.backend_mode or "openai-compatible"
        record.hardware_path = record.hardware_path or "remote"
        if not record.fallback_chain:
            record.fallback_chain = [inferred_backend]
    _set("profile_id", manifest_dict.get("profile_id"))
    _set("cache_key", manifest_dict.get("cache_key"))
    _set("embedding_model", manifest_dict.get("embedding_model"))
    _set_int("embedding_dim", manifest_dict.get("embedding_dim"))
    if manifest_dict.get("embedding_status") in {"empty", "failed"}:
        # A retried capture may retain an earlier source-bound index. Its rows
        # stay available for atomic replacement, but they do not describe the
        # new Markdown revision and must not advertise successful indexing.
        record.embedding_model = None
        record.embedding_dim = None

    timings = manifest_dict.get("timings")
    if isinstance(timings, Mapping):
        _set_int("capture_ms", timings.get("capture_ms"))
        _set_int("ocr_ms", timings.get("ocr_ms"))
        _set_int("stitch_ms", timings.get("stitch_ms"))
    else:
        _set_int("capture_ms", manifest_dict.get("capture_ms"))
        _set_int("ocr_ms", manifest_dict.get("ocr_ms"))
        _set_int("stitch_ms", manifest_dict.get("stitch_ms"))

    _set_int("tiles_total", manifest_dict.get("tiles_total"))
    _set_int("long_side_px", manifest_dict.get("long_side_px"))
    sweep_stats = manifest_dict.get("sweep_stats")
    if isinstance(sweep_stats, Mapping):
        _set_int("sweep_shrink_events", sweep_stats.get("shrink_events"))
        _set_int("sweep_retry_attempts", sweep_stats.get("retry_attempts"))
        _set_int("sweep_overlap_pairs", sweep_stats.get("overlap_pairs"))
        if sweep_stats.get("overlap_match_ratio") is not None:
            _set("overlap_match_ratio", sweep_stats.get("overlap_match_ratio"))
    if manifest_dict.get("overlap_match_ratio") is not None:
        _set("overlap_match_ratio", manifest_dict.get("overlap_match_ratio"))
    validation_failures = manifest_dict.get("validation_failures")
    if isinstance(validation_failures, list):
        _set_int("validation_failure_count", len(validation_failures))
    seam_summary: dict[str, Any] | None = None
    seam_markers = manifest_dict.get("seam_markers")
    if isinstance(seam_markers, list):
        _set_int("seam_marker_count", len(seam_markers))
        hashes = {
            entry.get("hash")
            for entry in seam_markers
            if isinstance(entry, Mapping) and entry.get("hash")
        }
        if hashes:
            _set_int("seam_hash_count", len(hashes))
        seam_summary = summarize_seam_markers(seam_markers)
    else:
        _set_int("seam_marker_count", manifest_dict.get("seam_marker_count"))
        _set_int("seam_hash_count", manifest_dict.get("seam_hash_count"))
    if seam_summary is None:
        raw_summary = manifest_dict.get("seam_markers_summary")
        if isinstance(raw_summary, Mapping):
            seam_summary = dict(raw_summary)
    record.seam_markers_summary = seam_summary


def _manifest_to_dict(manifest: Mapping[str, object] | Any) -> dict[str, Any]:
    if isinstance(manifest, Mapping):
        return dict(manifest)
    if hasattr(manifest, "model_dump"):
        return manifest.model_dump()
    if is_dataclass(manifest):
        return asdict(manifest)
    return {}


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _coerce_state(value: str | Enum) -> str:
    if isinstance(value, Enum):
        return value.value
    return str(value)


__all__ = [
    "RunRecord",
    "LinkRecord",
    "WebhookRecord",
    "RunPaths",
    "StorageConfig",
    "Store",
    "build_store",
]
