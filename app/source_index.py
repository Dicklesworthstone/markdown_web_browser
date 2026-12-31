"""Durable, revision-bound source structure and conservative lexical candidates.

This is the local SQLite index, independent of embedding providers. Indexed
text only selects candidates: returned evidence still comes from a fresh,
bounded read of the canonical Markdown. A file identity may exclude an
unchanged noncandidate, but never authenticates a returned quotation.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import timezone
import hashlib
import json
import logging
import re
import stat
import sys
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.citations import _SourceEvidence, _source_evidence

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlmodel import Session
    from app.store import RunRecord, Store


LOGGER = logging.getLogger(__name__)
# Change this whenever source visibility or canonical passage boundaries change.
SOURCE_INDEX_VERSION = 1
MAX_INDEX_SECTIONS = 4096
MAX_INDEX_PAYLOAD_BYTES = 16 * 1024 * 1024
MAX_REPAIR_BYTES = 8 * 1024 * 1024
MAX_REPAIRS = 8
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_ASCII_EQUIVALENTS = str.maketrans({"İ": "i", "ı": "i", "ſ": "s", "K": "k"})


def ensure_source_index(connection: Connection) -> bool:
    """Install the derived index under Store's existing schema transaction."""
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS source_index_documents (
            id INTEGER PRIMARY KEY,
            run_id TEXT NOT NULL UNIQUE,
            identity_sha256 TEXT NOT NULL,
            version INTEGER NOT NULL,
            markdown_sha256 TEXT NOT NULL,
            source_bytes INTEGER NOT NULL,
            source_chars INTEGER NOT NULL,
            file_signature TEXT NOT NULL,
            payload TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            terms_sha256 TEXT NOT NULL,
            metadata_sha256 TEXT NOT NULL,
            filter_safe INTEGER NOT NULL
        )
    """)
    columns = {
        row[1] for row in connection.exec_driver_sql("PRAGMA table_info(source_index_documents)")
    }
    if "terms_sha256" not in columns:
        # A derived row without its terms checksum must take the canonical
        # fallback until an ordinary read or explicit rebuild repairs it.
        connection.exec_driver_sql(
            "ALTER TABLE source_index_documents ADD COLUMN terms_sha256 TEXT NOT NULL DEFAULT ''"
        )
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS source_index_garbage (
            row_id INTEGER PRIMARY KEY
        )
    """)
    # Never mutate a virtual index inside an authoritative run transaction:
    # damaged FTS postings must not prevent owner changes or capture deletion.
    connection.exec_driver_sql("DROP TRIGGER IF EXISTS source_index_document_delete")
    connection.exec_driver_sql("""
        CREATE TRIGGER source_index_document_delete
        AFTER DELETE ON source_index_documents BEGIN
            INSERT OR IGNORE INTO source_index_garbage (row_id) VALUES (old.id);
        END
    """)
    try:
        connection.exec_driver_sql("""
            CREATE VIRTUAL TABLE IF NOT EXISTS source_index_terms USING fts5(
                terms, markdown_sha256 UNINDEXED, version UNINDEXED,
                tokenize='trigram case_sensitive 1'
            )
        """)
    except OperationalError as exc:
        if not any(
            message in str(exc).lower() for message in ("no such module", "no such tokenizer")
        ):
            raise
        has_terms = False
        LOGGER.warning(
            "FTS5 trigram is unavailable; source sections remain indexed and search uses exact scans"
        )
    else:
        has_terms = True
    connection.exec_driver_sql("""
        CREATE TRIGGER IF NOT EXISTS source_index_run_delete
        AFTER DELETE ON runs BEGIN
            DELETE FROM source_index_documents WHERE run_id = old.id;
        END
    """)
    connection.exec_driver_sql("""
        CREATE TRIGGER IF NOT EXISTS source_index_run_identity
        AFTER UPDATE OF owner_key, started_at, cache_path, manifest_path ON runs
        WHEN old.owner_key IS NOT new.owner_key
          OR old.started_at IS NOT new.started_at
          OR old.cache_path IS NOT new.cache_path
          OR old.manifest_path IS NOT new.manifest_path
        BEGIN
            DELETE FROM source_index_documents WHERE run_id = old.id;
        END
    """)
    return has_terms


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _identity(record: RunRecord) -> str:
    stamp = record.started_at
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return _sha(
        _json(
            [
                record.id,
                record.owner_key,
                stamp.isoformat(),
                record.cache_path,
                record.manifest_path,
            ]
        )
    )


def _file_signature(store: Store, record: RunRecord) -> list[str | int]:
    path = store._markdown_path_for_record(record)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Canonical Markdown is not a regular file")
    return [
        str(path.resolve()),
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
    ]


def _metadata_hash(row: dict[str, Any]) -> str:
    return _sha(
        _json(
            [
                row["identity_sha256"],
                row["version"],
                row["markdown_sha256"],
                row["source_bytes"],
                row["source_chars"],
                row["file_signature"],
                row["payload_sha256"],
                row["terms_sha256"],
                row["filter_safe"],
            ]
        )
    )


def _prefilter_terms(query: str | None) -> list[str]:
    """FTS only narrows literal terms whose case behavior we can preserve.

    Short, non-ASCII and control-bearing terms still use the exact existing
    regex matcher. Other eligible terms may safely narrow that same request.
    Signs can be escaped in the stored text and a space can be a line break,
    so only the letters and digits between them count. A term with a link or
    code in it has another form without these and narrows nothing.
    """
    if query is None:
        return []
    terms = re.sub(r'"[^"]+"', " ", query).split() + re.findall(r'"([^"]+)"', query)
    eligible = [
        part.lower()
        for term in terms
        if all(32 <= ord(char) < 127 for char in term) and "](" not in term and "`" not in term
        for part in re.findall(r"[A-Za-z0-9]{3,}", term)
    ]
    return list(dict.fromkeys(eligible))


@dataclass
class IndexedSource:
    markdown: str | None
    markdown_sha256: str
    source_bytes: int
    file_signature: list[str | int]
    evidence: _SourceEvidence | None = None
    sections: list[dict[str, Any]] | None = None
    cached: bool = False


def _receipt(
    store: Store, session: Session, record: RunRecord, terms: list[str]
) -> dict[str, Any] | None:
    try:
        has_terms = getattr(store, "_source_index_fts", False)
        term_columns = (
            "t.markdown_sha256 AS indexed_source_sha256, t.version AS terms_version "
            if has_terms
            else "d.markdown_sha256 AS indexed_source_sha256, d.version AS terms_version "
        )
        term_join = "LEFT JOIN source_index_terms t ON t.rowid = d.id " if has_terms else ""
        row = (
            session.connection()
            .exec_driver_sql(
                "SELECT d.id, d.identity_sha256, d.version, d.markdown_sha256, "
                "d.source_bytes, d.source_chars, d.file_signature, d.payload_sha256, "
                "d.terms_sha256, d.metadata_sha256, d.filter_safe, "
                + term_columns
                + "FROM source_index_documents d "
                + term_join
                + "WHERE d.run_id = ?",
                (record.id,),
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        result = dict(row)
        if (
            result["identity_sha256"] != _identity(record)
            or result["version"] != SOURCE_INDEX_VERSION
            or result["terms_version"] != SOURCE_INDEX_VERSION
            or result["markdown_sha256"] != result["indexed_source_sha256"]
            or not isinstance(result["markdown_sha256"], str)
            or not _DIGEST.fullmatch(result["markdown_sha256"])
            or result["metadata_sha256"] != _metadata_hash(result)
        ):
            return None
        result["signature"] = json.loads(result["file_signature"])
        result["may_match"] = True
        if has_terms and terms and result["filter_safe"]:
            expression = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
            result["may_match"] = (
                session.connection()
                .exec_driver_sql(
                    "SELECT 1 FROM source_index_terms WHERE rowid = ? AND source_index_terms MATCH ?",
                    (result["id"], expression),
                )
                .first()
                is not None
            )
            if not result["may_match"]:
                cached_terms = (
                    session.connection()
                    .exec_driver_sql(
                        "SELECT terms FROM source_index_terms WHERE rowid = ? "
                        "AND length(CAST(terms AS BLOB)) <= ?",
                        (result["id"], MAX_INDEX_PAYLOAD_BYTES),
                    )
                    .scalar_one_or_none()
                )
                if (
                    not isinstance(cached_terms, str)
                    or _sha(cached_terms) != result["terms_sha256"]
                ):
                    return None
                # A broken FTS posting list must not silently remove a real
                # result. Confirm literal absence independently in checksummed
                # cached text before trusting this negative candidate decision.
                result["may_match"] = all(term in cached_terms for term in terms)
                result["repair_terms"] = result["may_match"]
        return result
    except (SQLAlchemyError, ValueError, TypeError, KeyError):
        # Missing or damaged derived indexes cannot make canonical data vanish.
        return None


def _decode_payload(
    session: Session, receipt: dict[str, Any], markdown: str
) -> (
    tuple[
        _SourceEvidence,
        list[dict[str, Any]] | None,
    ]
    | None
):
    try:
        payload = (
            session.connection()
            .exec_driver_sql(
                "SELECT payload FROM source_index_documents WHERE id = ? "
                "AND length(CAST(payload AS BLOB)) <= ?",
                (receipt["id"], MAX_INDEX_PAYLOAD_BYTES),
            )
            .scalar_one_or_none()
        )
        if not isinstance(payload, str) or _sha(payload) != receipt["payload_sha256"]:
            return None
        data = json.loads(payload)
        evidence_data = data["evidence"]
        size = len(markdown)
        intervals: dict[str, Any] = {}
        for name in ("visible", "code", "block_code", "hidden_links"):
            spans = evidence_data[name]
            if not isinstance(spans, list):
                return None
            previous = 0
            for span in spans:
                if (
                    not isinstance(span, list)
                    or len(span) != 2
                    or any(type(value) is not int for value in span)
                    or not previous <= span[0] <= span[1] <= size
                ):
                    return None
                previous = span[1]
            intervals[name] = [tuple(span) for span in spans]
        regions = evidence_data["regions"]
        if not isinstance(regions, list) or any(
            not isinstance(region, list)
            or len(region) != 4
            or type(region[0]) is not int
            or type(region[1]) is not int
            or not 0 <= region[0] <= region[1] <= size
            or not isinstance(region[2], str)
            or type(region[3]) is not int
            for region in regions
        ):
            return None
        sections = data["sections"]
        if sections is not None:
            if not isinstance(sections, list) or len(sections) > MAX_INDEX_SECTIONS:
                return None
            ids: set[str] = set()
            for section in sections:
                if (
                    not isinstance(section, dict)
                    or not isinstance(section.get("section_id"), str)
                    or section["section_id"] in ids
                    or not isinstance(section.get("text"), str)
                    or not isinstance(section.get("heading"), str)
                    or any(
                        type(section.get(key)) is not int
                        for key in (
                            "start_char",
                            "end_char",
                            "tile_start",
                            "tile_end",
                        )
                    )
                    or not 0 <= section["start_char"] <= section["end_char"] <= size
                    or not 0 <= section["tile_start"] <= section["tile_end"]
                ):
                    return None
                ids.add(section["section_id"])
        return _SourceEvidence(regions=[tuple(region) for region in regions], **intervals), sections
    except (SQLAlchemyError, ValueError, TypeError, KeyError):
        return None


def read_source(
    store: Store,
    session: Session,
    record: RunRecord,
    *,
    query: str | None = None,
    allow_skip: bool = False,
    use_cache: bool = True,
) -> IndexedSource:
    """Read current evidence, or prove an unchanged source is not a candidate."""
    from app.retrieval import _read_markdown
    from app.store import EmbeddingSectionLimitError, _extract_sections_for_embedding

    before = _file_signature(store, record)
    receipt = (
        _receipt(store, session, record, _prefilter_terms(query) if allow_skip else [])
        if use_cache
        else None
    )
    if receipt is not None and receipt["signature"] == before and not receipt["may_match"]:
        return IndexedSource(
            None, receipt["markdown_sha256"], receipt["source_bytes"], before, cached=True
        )
    markdown = _read_markdown(store, record.id, record=record)
    digest = _sha(markdown)
    after = _file_signature(store, record)
    if after != before:
        raise OSError("Canonical Markdown changed while it was being read")
    source = IndexedSource(markdown, digest, len(markdown.encode("utf-8")), after)
    if receipt is not None and receipt["markdown_sha256"] == digest:
        parsed = _decode_payload(session, receipt, markdown)
        if parsed is not None:
            source.evidence, source.sections = parsed
            source.cached = receipt["signature"] == after and not receipt.get("repair_terms", False)
            return source
    source.evidence = _source_evidence(markdown)
    try:
        source.sections = _extract_sections_for_embedding(
            markdown,
            job_id=record.id,
            evidence=source.evidence,
            max_sections=MAX_INDEX_SECTIONS,
        )
    except EmbeddingSectionLimitError:
        # The bounded derived cache is optional; existing exact matchers can
        # still inspect this source without publishing a truncated index.
        source.sections = None
    return source


def publish_source(
    store: Store,
    record: RunRecord,
    source: IndexedSource,
    *,
    best_effort: bool = False,
) -> bool:
    """Publish all derived rows atomically after checking the current owner/source."""
    from app.retrieval import IndexRebuildError, _read_markdown

    if source.markdown is None or source.evidence is None:
        return False
    payload = _json({"evidence": asdict(source.evidence), "sections": source.sections})
    if len(payload.encode("utf-8")) > MAX_INDEX_PAYLOAD_BYTES:
        if best_effort:
            return False
        raise IndexRebuildError(
            "source_too_large", "Source index structure exceeds the 16 MiB limit", 413
        )
    terms = "\n".join(source.markdown[left:right] for left, right in source.evidence.visible)
    terms = terms.translate(_ASCII_EQUIVALENTS).lower()
    with store.session() as session:
        connection = session.connection()
        timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        try:
            if best_effort:
                connection.exec_driver_sql("PRAGMA busy_timeout = 0")
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            current = store._owned_index_record(session, job_id=record.id, owner=record.owner_key)
            if _identity(current) != _identity(record):
                raise IndexRebuildError(
                    "capture_changed", "Capture identity changed; retry indexing", 409
                )
            if _file_signature(store, current) != source.file_signature:
                raise IndexRebuildError(
                    "source_changed", "Canonical Markdown changed; retry indexing", 409
                )
            if _sha(_read_markdown(store, current.id, record=current)) != source.markdown_sha256:
                raise IndexRebuildError(
                    "source_changed", "Canonical Markdown changed; retry indexing", 409
                )
            if _file_signature(store, current) != source.file_signature:
                raise IndexRebuildError(
                    "source_changed", "Canonical Markdown changed; retry indexing", 409
                )
            values = {
                "run_id": current.id,
                "identity_sha256": _identity(current),
                "version": SOURCE_INDEX_VERSION,
                "markdown_sha256": source.markdown_sha256,
                "source_bytes": source.source_bytes,
                "source_chars": len(source.markdown),
                "file_signature": _json(source.file_signature),
                "payload": payload,
                "payload_sha256": _sha(payload),
                "terms_sha256": _sha(terms),
                "filter_safe": int(
                    "\0" not in source.markdown and getattr(store, "_source_index_fts", False)
                ),
            }
            values["metadata_sha256"] = _metadata_hash(values)
            # Queued orphan IDs remain reserved until their FTS cleanup
            # succeeds. Reusing a corrupt row's ID could otherwise prevent
            # unrelated captures from acquiring an index of their own.
            values["id"] = connection.exec_driver_sql(
                "SELECT max(COALESCE((SELECT max(id) FROM source_index_documents), 0), "
                "COALESCE((SELECT max(row_id) FROM source_index_garbage), 0)) + 1"
            ).scalar_one()
            connection.exec_driver_sql(
                "INSERT INTO source_index_documents (id, run_id, identity_sha256, version, markdown_sha256, "
                "source_bytes, source_chars, file_signature, payload, payload_sha256, terms_sha256, metadata_sha256, filter_safe) "
                "VALUES (:id, :run_id, :identity_sha256, :version, :markdown_sha256, :source_bytes, :source_chars, "
                ":file_signature, :payload, :payload_sha256, :terms_sha256, :metadata_sha256, :filter_safe) "
                "ON CONFLICT(run_id) DO UPDATE SET identity_sha256=excluded.identity_sha256, "
                "version=excluded.version, markdown_sha256=excluded.markdown_sha256, "
                "source_bytes=excluded.source_bytes, source_chars=excluded.source_chars, "
                "file_signature=excluded.file_signature, payload=excluded.payload, "
                "payload_sha256=excluded.payload_sha256, terms_sha256=excluded.terms_sha256, "
                "metadata_sha256=excluded.metadata_sha256, "
                "filter_safe=excluded.filter_safe",
                values,
            )
            if getattr(store, "_source_index_fts", False):
                row_id = connection.exec_driver_sql(
                    "SELECT id FROM source_index_documents WHERE run_id = ?",
                    (current.id,),
                ).scalar_one()
                connection.exec_driver_sql(
                    "DELETE FROM source_index_terms WHERE rowid = ?", (row_id,)
                )
                connection.exec_driver_sql(
                    "INSERT INTO source_index_terms(rowid, terms, markdown_sha256, version) VALUES (?, ?, ?, ?)",
                    (row_id, terms, source.markdown_sha256, SOURCE_INDEX_VERSION),
                )
            if best_effort:
                connection.exec_driver_sql(f"PRAGMA busy_timeout = {int(timeout)}")
            session.commit()
        except (IndexRebuildError, SQLAlchemyError, OSError, ValueError, KeyError):
            if best_effort and not connection.closed:
                connection.exec_driver_sql(f"PRAGMA busy_timeout = {int(timeout)}")
            session.rollback()
            if not best_effort:
                raise
            return False
    prune_source_index(store)
    return True


def prune_source_index(store: Store) -> None:
    """Reclaim a bounded batch of queued FTS rows outside capture transactions."""
    if not getattr(store, "_source_index_fts", False):
        return
    try:
        with store.session() as session:
            connection = session.connection()
            timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
            try:
                connection.exec_driver_sql("PRAGMA busy_timeout = 0")
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                rows = connection.exec_driver_sql(
                    "SELECT row_id FROM source_index_garbage ORDER BY row_id LIMIT ?",
                    (MAX_REPAIRS,),
                ).all()
                for (row_id,) in rows:
                    connection.exec_driver_sql(
                        "DELETE FROM source_index_terms WHERE rowid = ? "
                        "AND NOT EXISTS (SELECT 1 FROM source_index_documents WHERE id = ?)",
                        (row_id, row_id),
                    )
                    connection.exec_driver_sql(
                        "DELETE FROM source_index_garbage WHERE row_id = ?",
                        (row_id,),
                    )
            finally:
                if not connection.closed:
                    connection.exec_driver_sql(f"PRAGMA busy_timeout = {int(timeout)}")
            session.commit()
    except SQLAlchemyError:
        # Retain tombstones on lock contention or damaged postings. They
        # cannot authorize search results, and later publications retry them.
        return


class SourceRepairs:
    """Bound legacy repair memory and defer writes until a reader has closed."""

    def __init__(self) -> None:
        self.pending: list[tuple[RunRecord, IndexedSource]] = []
        self.bytes = 0

    def add(self, record: RunRecord, source: IndexedSource) -> None:
        if source.cached or source.markdown is None or len(self.pending) >= MAX_REPAIRS:
            return
        # Dense Markdown can produce far more interval/section objects than
        # raw bytes. Charge the retained structure as well as the source;
        # double-counting shared immutable objects is deliberately conservative.
        budget = MAX_REPAIR_BYTES - self.bytes
        pending: list[Any] = [
            source.markdown,
            source.sections,
            source.file_signature,
            vars(source.evidence) if source.evidence is not None else None,
        ]
        size = 0
        while pending and size <= budget:
            value = pending.pop()
            size += sys.getsizeof(value)
            if size > budget:
                break
            if isinstance(value, dict):
                pending.extend(value.keys())
                pending.extend(value.values())
            elif isinstance(value, (list, tuple)):
                pending.extend(value)
        if size > budget:
            return
        self.pending.append((record, source))
        self.bytes += size

    def publish(self, store: Store, *, cancelled: Any = None) -> None:
        for record, source in self.pending:
            if cancelled is not None and cancelled.is_set():
                break
            publish_source(store, record, source, best_effort=True)


def index_saved_source(store: Store, *, job_id: str) -> None:
    """Index a newly written source locally even when embeddings are disabled."""
    from app.store import RunRecord

    with store.session() as session:
        session.connection().exec_driver_sql("BEGIN")
        record = session.get(RunRecord, job_id)
        if record is None:
            return
        source = read_source(store, session, record)
    publish_source(store, record, source, best_effort=True)


def rebuild_source_index(
    store: Store,
    *,
    job_id: str,
    owner: str | None,
    crawl_id: str | None = None,
) -> dict[str, Any]:
    """Explicit local rebuild; never resolve or call an embedding provider."""
    from app.retrieval import IndexRebuildError, _MarkdownTooLargeError

    try:
        with store.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            record = store._index_rebuild_record(
                session, job_id=job_id, owner=owner, crawl_id=crawl_id
            )
            source = read_source(store, session, record, use_cache=False)
        if source.sections is None:
            raise IndexRebuildError(
                "source_too_large", "Source exceeds the 4096-passage index limit", 413
            )
        publish_source(store, record, source)
        return {
            "job_id": record.id,
            "url": record.url,
            "markdown_sha256": source.markdown_sha256,
            "stored": len(source.sections),
            "version": SOURCE_INDEX_VERSION,
        }
    except _MarkdownTooLargeError as exc:
        raise IndexRebuildError(
            "source_too_large", "Canonical Markdown exceeds the 4 MiB index limit", 413
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise IndexRebuildError(
            "source_unavailable", "Canonical Markdown is unavailable or invalid UTF-8", 422
        ) from exc
