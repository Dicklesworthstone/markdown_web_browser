"""Bounded, source-verified JSONL corpora from completed crawl journals.

The corpus is assembled before HTTP transmission, so a failed source check
cannot leave a seemingly complete partial download. Binary artifacts remain
references to the published capture; their bytes are not part of this export.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
from threading import BoundedSemaphore, Event
from typing import Any

from app.auth import current_owner
from app.crawl_store import (
    CrawlNotFoundError,
    CrawlStore,
    PersistedCrawl,
    PersistedPage,
    matches_crawl_child,
)
from app.retrieval import IndexRebuildError
from app.store import CaptureDispatch, RunRecord, Store


EXPORT_SCHEMA = "mdwb.crawl-export.v1"
MAX_EXPORT_BYTES = 32 * 1024 * 1024
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_EXPORT_CAPTURES = 200
MAX_EXPORT_PAGES = 10_000
_EXPORT_SLOTS = BoundedSemaphore(2)
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_PAGE_STATES = ("success", "failed", "cancelled", "skipped", "pending")


class CrawlExportError(RuntimeError):
    """A public refusal without filesystem paths or another owner's details."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class _Cancelled(Exception):
    pass


@dataclass
class CrawlExportDownload:
    content: bytes
    sha256: str
    crawl_id: str
    page_count: int
    capture_count: int
    _slots: BoundedSemaphore = field(repr=False)
    released: bool = False

    def release(self) -> None:
        """Retain admission capacity until the consumer finishes transmitting."""
        if not self.released:
            self.released = True
            self.content = b""
            self._slots.release()


@dataclass
class _Snapshot:
    crawl: PersistedCrawl
    pages: list[PersistedPage]
    records: dict[str, RunRecord]
    identities: dict[str, tuple[Any, ...]]


def _check_cancelled(cancelled: Event) -> None:
    if cancelled.is_set():
        raise _Cancelled


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON property")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _json(data: bytes) -> Any:
    return json.loads(
        data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
    )


def _snapshot(store: Store, crawl_id: str, owner: str | None, cancelled: Event) -> _Snapshot:
    """Select a terminal journal and its authorized child identities in one read."""
    _check_cancelled(cancelled)
    with store.session() as session:
        connection = session.connection()
        connection.exec_driver_sql("BEGIN")
        try:
            CrawlStore.validate_search_scope(connection, crawl_id, owner=owner)
        except CrawlNotFoundError as exc:
            raise CrawlExportError(404, "crawl_not_found", "Crawl not found.") from exc
        crawl = CrawlStore.admission_target(connection, crawl_id=crawl_id, owner=owner)
        if crawl is None:
            raise CrawlExportError(409, "crawl_invalid", "The saved crawl journal is invalid.")
        if crawl.status not in {"completed", "failed", "cancelled"}:
            raise CrawlExportError(
                409,
                "crawl_not_complete",
                "Wait for the crawl to finish or stop it before exporting.",
            )
        size, metadata_bytes = connection.exec_driver_sql(
            "SELECT count(*),COALESCE(sum(length(CAST(url AS BLOB)) + "
            "COALESCE(length(CAST(job_id AS BLOB)),0) + COALESCE(length(CAST(error AS BLOB)),0)),0) "
            "FROM crawl_pages WHERE crawl_id=?",
            (crawl_id,),
        ).one()
        if size > MAX_EXPORT_PAGES or metadata_bytes > MAX_METADATA_BYTES:
            raise CrawlExportError(
                413, "export_too_large", "The crawl frontier exceeds the export limit."
            )
        rows = connection.exec_driver_sql(
            "SELECT * FROM crawl_pages WHERE crawl_id=? ORDER BY depth,url LIMIT ?",
            (crawl_id, MAX_EXPORT_PAGES + 1),
        ).mappings()
        pages = [
            PersistedPage(
                url=row["url"],
                depth=row["depth"],
                status=row["status"],
                job_id=row["job_id"],
                started_at=row["started_at"],
                error=row["error"],
                discovered_links=row["discovered_links"],
            )
            for row in rows
        ]
        if len(pages) > MAX_EXPORT_PAGES:
            raise CrawlExportError(
                413, "export_too_large", "The crawl frontier exceeds the export limit."
            )
        if any(
            page.status not in _PAGE_STATES
            or type(page.depth) is not int
            or page.depth < 0
            or not isinstance(page.url, str)
            or not page.url
            or type(page.discovered_links) is not int
            or page.discovered_links < 0
            for page in pages
        ):
            raise CrawlExportError(
                409, "crawl_invalid", "The terminal crawl contains an invalid or active page."
            )
        completed = [page for page in pages if page.status == "success"]
        if len(completed) > MAX_EXPORT_CAPTURES:
            raise CrawlExportError(
                413, "export_too_large", "The crawl contains too many captures to export."
            )
        records: dict[str, RunRecord] = {}
        identities: dict[str, tuple[Any, ...]] = {}
        for page in completed:
            _check_cancelled(cancelled)
            if not page.job_id or page.job_id in records:
                raise CrawlExportError(
                    409, "crawl_invalid", "A successful crawl page has no unique capture identity."
                )
            try:
                record = store._owned_index_record(session, job_id=page.job_id, owner=owner)
            except IndexRebuildError as exc:
                raise CrawlExportError(
                    404, "capture_not_found", "A crawl capture is no longer available."
                ) from exc
            dispatch = session.get(CaptureDispatch, page.job_id)
            request = dispatch.request if dispatch is not None else None
            if record.status != "DONE" or not matches_crawl_child(
                crawl,
                page,
                url=record.url,
                profile_id=record.profile_id,
                request=request,
            ):
                raise CrawlExportError(
                    409, "capture_changed", "A saved capture no longer matches its crawl page."
                )
            identities[page.job_id] = (
                record.id,
                record.url,
                record.started_at,
                record.finished_at,
                record.status,
                record.owner_key,
                record.profile_id,
                record.cache_path,
                record.manifest_path,
                record.manifest_sha256,
                hashlib.sha256(
                    json.dumps(request, sort_keys=True, allow_nan=False).encode()
                ).hexdigest(),
            )
            records[page.job_id] = record
    return _Snapshot(crawl, pages, records, identities)


def _read_file(
    path: Path, root: Path, limit: int, cancelled: Event, *, digest_only: bool = False
) -> bytes | str:
    """Bound regular-file reads and reject any change while consuming a source."""
    _check_cancelled(cancelled)
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError("Artifact escapes capture root")
    # Nonblocking open avoids a replaced FIFO holding an export worker forever.
    descriptor = os.open(resolved, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Artifact is not a regular file")
        if before.st_size > limit:
            raise CrawlExportError(
                413, "export_too_large", "A capture artifact exceeds the export limit."
            )
        output = io.BytesIO()
        digest = hashlib.sha256()
        read = 0
        while True:
            _check_cancelled(cancelled)
            chunk = source.read(min(64 * 1024, limit + 1 - read))
            if not chunk:
                break
            read += len(chunk)
            if read > limit:
                raise CrawlExportError(
                    413, "export_too_large", "A capture artifact exceeds the export limit."
                )
            digest.update(chunk)
            if not digest_only:
                output.write(chunk)
        after = os.fstat(source.fileno())
        current = resolved.stat()

        def identity(item: os.stat_result) -> tuple[int, ...]:
            return (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)

        if identity(before) != identity(after) or identity(after) != identity(current):
            raise ValueError("Artifact changed while reading")
        return digest.hexdigest() if digest_only else output.getvalue()


def _capture_row(
    store: Store,
    record: RunRecord,
    cancelled: Event,
) -> tuple[dict[str, Any], list[tuple[Path, Path, int, str | None]]]:
    """Export published text and evidence, preserving exact Markdown bytes."""
    try:
        paths = store._paths_for_record(record)
        root = paths.root.resolve()
        if not isinstance(record.manifest_sha256, str) or not _DIGEST.fullmatch(
            record.manifest_sha256
        ):
            raise CrawlExportError(
                409,
                "source_unverified",
                "A capture has no independent publication receipt; reprocess or recapture it.",
            )
        manifest_bytes = _read_file(paths.manifest_path, root, MAX_METADATA_BYTES, cancelled)
        assert isinstance(manifest_bytes, bytes)
        if hashlib.sha256(manifest_bytes).hexdigest() != record.manifest_sha256:
            raise ValueError("Manifest disagrees with its publication receipt")
        manifest = _json(manifest_bytes)
        if not isinstance(manifest, dict):
            raise ValueError("Invalid manifest")
        hashes = manifest.get("artifact_sha256")
        if not isinstance(hashes, dict) or any(
            not isinstance(hashes.get(name), str) or not _DIGEST.fullmatch(hashes[name])
            for name in ("out.md", "artifact/artifacts.json")
        ):
            raise CrawlExportError(
                409,
                "source_unverified",
                "A capture has no complete published source hashes; recapture it before exporting.",
            )
        documents: dict[str, bytes] = {}
        checks: list[tuple[Path, Path, int, str | None]] = [
            (
                paths.manifest_path,
                root,
                MAX_METADATA_BYTES,
                hashlib.sha256(manifest_bytes).hexdigest(),
            ),
        ]
        sources = [
            ("out.md", paths.markdown_path, MAX_SOURCE_BYTES),
            ("artifact/artifacts.json", paths.artifacts_manifest_path, MAX_METADATA_BYTES),
        ]
        if "links.json" in hashes:
            if not isinstance(hashes["links.json"], str) or not _DIGEST.fullmatch(
                hashes["links.json"]
            ):
                raise ValueError("Invalid published links identity")
            sources.append(("links.json", paths.links_path, MAX_METADATA_BYTES))
        elif os.path.lexists(paths.links_path):
            raise CrawlExportError(
                409, "source_unverified", "A capture's links have no published source hash."
            )
        else:
            # Captures without links do not publish links.json. Bind its
            # absence too, so a concurrent addition cannot be silently omitted.
            checks.append((paths.links_path, root, MAX_METADATA_BYTES, None))
        for name, path, limit in sources:
            content = _read_file(path, root, limit, cancelled)
            assert isinstance(content, bytes)
            if hashlib.sha256(content).hexdigest() != hashes[name]:
                raise ValueError("Published source hash mismatch")
            documents[name] = content
            checks.append((path, root, limit, hashes[name]))
        markdown = documents["out.md"].decode("utf-8")
        links = _json(documents["links.json"]) if "links.json" in documents else []
        artifacts = _json(documents["artifact/artifacts.json"])
        if not isinstance(links, (dict, list)) or (
            isinstance(links, list) and any(not isinstance(row, dict) for row in links)
        ):
            raise ValueError("Invalid published links")
        if not isinstance(artifacts, list) or len(artifacts) > 4096:
            raise ValueError("Invalid published tile metadata")
        known: set[int] = set()
        exported_hashes = {name: hashes[name] for name in documents}
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                raise ValueError("Invalid tile metadata")
            index = artifact.get("index")
            digest = artifact.get("sha256")
            path = artifact.get("path")
            if (
                type(index) is not int
                or index < 0
                or index in known
                or path != f"artifact/tiles/tile_{index:04d}.png"
                or not isinstance(digest, str)
                or not _DIGEST.fullmatch(digest)
                or (path in hashes and hashes[path] != digest)
            ):
                raise ValueError("Published tile identity mismatch")
            known.add(index)
            exported_hashes[path] = digest
        sweep = manifest.get("sweep_stats")
        warnings = []
        if isinstance(sweep, dict) and sweep.get("truncated_by_max_steps"):
            warnings.append("Capture reached its viewport-sweep limit.")
        if manifest.get("validation_failures"):
            warnings.append("Capture completed with validation failures.")
        row = {
            "markdown": markdown,
            "markdown_sha256": hashes["out.md"],
            "markdown_bytes": len(documents["out.md"]),
            "manifest_sha256": checks[0][3],
            "links": links,
            "artifacts": artifacts,
            "artifact_sha256": exported_hashes,
            "warnings": warnings,
            "capture_started_at": record.started_at.isoformat(),
            "capture_finished_at": record.finished_at.isoformat() if record.finished_at else None,
            "capture_url": record.url,
        }
        return row, checks
    except CrawlExportError:
        raise
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise CrawlExportError(
            409,
            "source_mismatch",
            "A capture's published text or provenance is missing, changed, or invalid.",
        ) from exc


def _write_line(output: io.BytesIO, row: dict[str, Any]) -> None:
    """Bound encoding too: escaping source text can enlarge a JSONL record."""
    try:
        for part in json.JSONEncoder(
            ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).iterencode(row):
            encoded = part.encode("utf-8")
            if output.tell() + len(encoded) + 1 > MAX_EXPORT_BYTES:
                raise CrawlExportError(
                    413, "export_too_large", "The crawl corpus exceeds the 32 MiB export limit."
                )
            output.write(encoded)
        output.write(b"\n")
    except (ValueError, TypeError, RecursionError) as exc:
        raise CrawlExportError(
            409, "source_mismatch", "The crawl contains invalid source metadata."
        ) from exc


def _build_export(
    store: Store, crawl_id: str, owner: str | None, cancelled: Event
) -> tuple[bytes, int, int]:
    snapshot = _snapshot(store, crawl_id, owner, cancelled)
    crawl = snapshot.crawl
    output = io.BytesIO()
    counts = {state: 0 for state in _PAGE_STATES}
    checks: list[tuple[Path, Path, int, str | None]] = []
    markdown_bytes = 0
    partial = crawl.status != "completed"
    _write_line(
        output,
        {
            "schema": EXPORT_SCHEMA,
            "type": "crawl",
            "crawl_id": crawl.crawl_id,
            "seed_url": crawl.config["seed_url"],
            "status": crawl.status,
            "started_at": crawl.started_at,
            "finished_at": crawl.finished_at,
            "page_count": len(snapshot.pages),
            "capture_count": len(snapshot.records),
            "binary_artifacts_included": False,
            **(
                {"source_crawl_id": crawl.source_crawl_id, "reused_pages": crawl.reused_pages}
                if crawl.source_crawl_id is not None
                else {}
            ),
        },
    )
    for page in snapshot.pages:
        _check_cancelled(cancelled)
        counts[page.status] += 1
        row = {
            "type": "page",
            "crawl_id": crawl_id,
            "url": page.url,
            "depth": page.depth,
            "status": page.status,
            "job_id": page.job_id,
            "error": page.error,
            "discovered_links": page.discovered_links,
        }
        if page.status == "success":
            assert page.job_id is not None
            capture, bindings = _capture_row(store, snapshot.records[page.job_id], cancelled)
            row.update(capture)
            checks.extend(bindings)
            markdown_bytes += capture["markdown_bytes"]
            partial |= bool(capture["warnings"])
        elif page.status in {"failed", "cancelled", "pending"}:
            partial = True
        _write_line(output, row)
    # The terminal journal and all grants must still match after file IO.
    # Re-read current sources, not a cache receipt, before handing bytes out.
    for path, root, limit, digest in checks:
        try:
            if digest is None:
                _check_cancelled(cancelled)
                if os.path.lexists(path):
                    raise ValueError("Unpublished source appeared")
            elif _read_file(path, root, limit, cancelled, digest_only=True) != digest:
                raise ValueError("Source changed")
        except (OSError, ValueError) as exc:
            raise CrawlExportError(
                409, "source_changed", "A capture changed while preparing the export; retry."
            ) from exc
    latest = _snapshot(store, crawl_id, owner, cancelled)
    if (
        latest.crawl != snapshot.crawl
        or latest.pages != snapshot.pages
        or latest.identities != snapshot.identities
    ):
        raise CrawlExportError(
            409, "crawl_changed", "The crawl changed while preparing the export; retry."
        )
    _write_line(
        output,
        {
            "type": "summary",
            "crawl_id": crawl_id,
            "page_count": len(snapshot.pages),
            "capture_count": len(snapshot.records),
            "counts": counts,
            "markdown_bytes": markdown_bytes,
            "partial": partial,
        },
    )
    return output.getvalue(), len(snapshot.pages), len(snapshot.records)


async def export_crawl(store: Store, crawl_id: str) -> CrawlExportDownload:
    """Prepare one immutable corpus off the event loop, retaining bounded capacity."""
    slots = _EXPORT_SLOTS
    if not slots.acquire(blocking=False):
        raise CrawlExportError(
            429, "export_capacity", "Crawl exports are busy; retry after another download finishes."
        )
    cancelled = Event()
    transferred = False
    try:
        worker = asyncio.create_task(
            asyncio.to_thread(_build_export, store, crawl_id, current_owner(), cancelled)
        )
        try:
            content, pages, captures = await asyncio.shield(worker)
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
        except (ValueError, TypeError, KeyError, RecursionError) as exc:
            raise CrawlExportError(
                409, "crawl_invalid", "The saved crawl contains invalid metadata."
            ) from exc
        result = CrawlExportDownload(
            content=content,
            sha256=hashlib.sha256(content).hexdigest(),
            crawl_id=crawl_id,
            page_count=pages,
            capture_count=captures,
            _slots=slots,
        )
        transferred = True
        return result
    finally:
        if not transferred:
            slots.release()


def validate_crawl_export(
    content: bytes, crawl_id: str, expected_sha256: str | None = None
) -> dict[str, Any]:
    """Check transport completeness and every Markdown revision before saving."""
    if (
        not isinstance(content, bytes)
        or not content
        or len(content) > MAX_EXPORT_BYTES
        or not content.endswith(b"\n")
    ):
        raise ValueError("The crawl export is empty, incomplete, or too large")
    if expected_sha256 is not None and (
        not isinstance(expected_sha256, str)
        or not _DIGEST.fullmatch(expected_sha256)
        or hashlib.sha256(content).hexdigest() != expected_sha256
    ):
        raise ValueError("The crawl export digest does not match the download")
    lines = content.split(b"\n")[:-1]
    if not 2 <= len(lines) <= MAX_EXPORT_PAGES + 2:
        raise ValueError("The crawl export contains an invalid number of records")
    try:
        rows = [_json(line) for line in lines]
        if any(not isinstance(row, dict) or row.get("crawl_id") != crawl_id for row in rows):
            raise ValueError("The crawl export identity is invalid")
        header, summary = rows[0], rows[-1]
        pages = rows[1:-1]
        if (
            header.get("schema") != EXPORT_SCHEMA
            or header.get("type") != "crawl"
            or header.get("status") not in {"completed", "failed", "cancelled"}
            or header.get("binary_artifacts_included") is not False
            or summary.get("type") != "summary"
            or type(header.get("page_count")) is not int
            or header["page_count"] != len(pages)
            or type(summary.get("page_count")) is not int
            or summary["page_count"] != len(pages)
            or any(
                type(row.get("capture_count")) is not int or row["capture_count"] < 0
                for row in (header, summary)
            )
            or type(summary.get("markdown_bytes")) is not int
            or summary["markdown_bytes"] < 0
            or type(summary.get("partial")) is not bool
        ):
            raise ValueError("The crawl export header or summary is invalid")
        if ("source_crawl_id" in header or "reused_pages" in header) and (
            not isinstance(header.get("source_crawl_id"), str)
            or not header["source_crawl_id"]
            or header["source_crawl_id"] == crawl_id
            or type(header.get("reused_pages")) is not int
            or not 0 <= header["reused_pages"] <= header["capture_count"]
        ):
            raise ValueError("The crawl export continuation identity is invalid")
        counts: Counter[str] = Counter()
        markdown_bytes = 0
        urls: set[str] = set()
        captures: set[str] = set()
        partial = header["status"] != "completed"
        for row in pages:
            state = row.get("status")
            if (
                row.get("type") != "page"
                or state not in _PAGE_STATES
                or not isinstance(row.get("url"), str)
                or not row["url"]
                or row["url"] in urls
                or type(row.get("depth")) is not int
                or row["depth"] < 0
            ):
                raise ValueError("The crawl export has an invalid page outcome")
            urls.add(row["url"])
            counts[state] += 1
            partial |= state in {"failed", "cancelled", "pending"}
            if state == "success":
                job_id = row.get("job_id")
                markdown = row.get("markdown")
                digest = row.get("markdown_sha256")
                hashes = row.get("artifact_sha256")
                warnings = row.get("warnings")
                if (
                    not isinstance(job_id, str)
                    or not job_id
                    or job_id in captures
                    or not isinstance(markdown, str)
                    or not isinstance(hashes, dict)
                    or not isinstance(warnings, list)
                    or any(not isinstance(warning, str) for warning in warnings)
                ):
                    raise ValueError("The crawl export has an invalid capture")
                captures.add(job_id)
                source = markdown.encode("utf-8")
                if (
                    len(source) > MAX_SOURCE_BYTES
                    or type(row.get("markdown_bytes")) is not int
                    or row["markdown_bytes"] != len(source)
                    or not isinstance(digest, str)
                    or not _DIGEST.fullmatch(digest)
                    or hashlib.sha256(source).hexdigest() != digest
                    or hashes.get("out.md") != digest
                ):
                    raise ValueError("A crawl capture's Markdown digest is invalid")
                markdown_bytes += len(source)
                partial |= bool(warnings)
            elif "markdown" in row:
                raise ValueError("An unsuccessful page must not contain captured Markdown")
        reported_counts = summary.get("counts")
        if (
            len(captures) > MAX_EXPORT_CAPTURES
            or header["capture_count"] != len(captures)
            or summary["capture_count"] != len(captures)
            or summary["markdown_bytes"] != markdown_bytes
            or not isinstance(reported_counts, dict)
            or any(type(count) is not int or count < 0 for count in reported_counts.values())
            or reported_counts != {state: counts[state] for state in _PAGE_STATES}
            or (partial and not summary["partial"])
        ):
            raise ValueError("The crawl export summary does not match its records")
        return summary
    except (UnicodeError, RecursionError, TypeError, KeyError) as exc:
        raise ValueError("The crawl export is not valid source-bound JSONL") from exc
