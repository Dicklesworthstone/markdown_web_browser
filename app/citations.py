"""Resolve literal Markdown spans against the captured tile and its DOM evidence."""

from __future__ import annotations

import asyncio
import bisect
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import hashlib
import io
from itertools import accumulate, islice
import json
import math
import os
from pathlib import Path
import re
import stat
from threading import BoundedSemaphore, Event
import time
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urlencode

from mistune import BlockParser, BlockState, InlineParser, InlineState
from mistune.helpers import parse_link_href
from mistune.util import unikey
from PIL import Image
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from app.store import Store


class SpanCitation(BaseModel):
    job_id: str
    url: str
    markdown_sha256: str
    span: str
    start_char: int
    end_char: int
    tile_index: int
    page_number: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    tile_sha256: str
    source_y_offset: float | None
    path: str
    support: Literal["tile", "dom_element", "ocr_line"]
    y0_px: int | None = None
    y1_px: int | None = None
    highlight: str | None = None


class CitationError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


MAX_ARTICLE_SOURCE_BYTES = 4 * 1024 * 1024
MAX_ARTICLE_METADATA_BYTES = 4 * 1024 * 1024
MAX_CITATION_TILE_BYTES = 64 * 1024 * 1024
_ARTICLE_READ_SLOTS = BoundedSemaphore(2)
_ARTICLE_READ_WAIT_SECONDS = 10.0
_PUBLISHED_DIGEST = re.compile(r"[a-f0-9]{64}\Z")


@dataclass(frozen=True, slots=True)
class PublishedArticleSource:
    """One authorized publication, decoded without changing source offsets."""

    job_id: str
    url: str
    markdown: str
    markdown_sha256: str
    manifest: dict[str, Any]
    artifacts: list[dict[str, Any]]
    links: list[dict[str, Any]] | dict[str, Any]
    known_sources: set[tuple[int, str]]
    _read_artifact: Callable[[str, int, str | None], bytes] = field(repr=False)

    def read_artifact(
        self,
        path: str,
        *,
        limit: int = MAX_ARTICLE_METADATA_BYTES,
        expected_sha256: str | None = None,
    ) -> bytes:
        """Read additional citation evidence within this publication's final recheck."""
        return self._read_artifact(path, limit, expected_sha256)


@dataclass(frozen=True, slots=True)
class _ArticleFile:
    path: Path
    resolved: Path
    identity: tuple[int, ...]
    limit: int
    sha256: str


class _ArticleCancelled(Exception):
    pass


def _article_cancelled(cancelled: Event) -> None:
    if cancelled.is_set():
        raise _ArticleCancelled


def _article_file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _read_article_file(
    path: Path,
    root: Path,
    limit: int,
    cancelled: Event,
    *,
    digest_only: bool = False,
) -> tuple[bytes | str, _ArticleFile]:
    """Read a confined regular file with a byte cap and stable file identity."""
    _article_cancelled(cancelled)
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError("Artifact escapes its capture")
    descriptor = os.open(resolved, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Artifact is not a regular file")
        if before.st_size > limit:
            raise CitationError(
                413, "source_too_large", "A capture artifact exceeds the article reading limit"
            )
        output = io.BytesIO()
        digest = hashlib.sha256()
        size = 0
        while True:
            _article_cancelled(cancelled)
            chunk = stream.read(min(64 * 1024, limit + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise CitationError(
                    413, "source_too_large", "A capture artifact exceeds the article reading limit"
                )
            digest.update(chunk)
            if not digest_only:
                output.write(chunk)
        identity = _article_file_identity(os.fstat(stream.fileno()))
        if identity != _article_file_identity(before) or identity != _article_file_identity(
            resolved.stat()
        ):
            raise ValueError("Artifact changed while reading")
        sha256 = digest.hexdigest()
        return (
            sha256 if digest_only else output.getvalue(),
            _ArticleFile(path, resolved, identity, limit, sha256),
        )


def _article_json(data: bytes) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate publication metadata key")
            result[key] = value
        return result

    def invalid_constant(value: str) -> None:
        raise ValueError("Non-finite publication metadata")

    return json.loads(
        data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant
    )


def _article_record(store: Store, job_id: str, owner: str | None) -> tuple[Any, tuple[Any, ...]]:
    # Store imports the retrieval parsers; defer this exception import until the
    # application modules have finished initializing.
    from app.retrieval import IndexRebuildError

    try:
        with store.session() as session:
            session.connection().exec_driver_sql("BEGIN")
            record = store._owned_index_record(session, job_id=job_id, owner=owner)
            if record.status != "DONE":
                raise CitationError(
                    409, "capture_incomplete", "Article reading requires a completed capture"
                )
            identity = (
                record.id,
                record.url,
                record.started_at,
                record.finished_at,
                record.status,
                record.owner_key,
                record.profile_id,
                record.cache_path,
                record.manifest_path,
                getattr(record, "manifest_sha256", None),
                record.cache_key,
                record.cache_source_job_id,
            )
            return record, identity
    except IndexRebuildError as exc:
        raise CitationError(404, "capture_not_found", "Capture not found") from exc


def _consume_published_article[T](
    store: Store,
    job_id: str,
    owner: str | None,
    consume: Callable[[PublishedArticleSource], T],
    cancelled: Event,
) -> T:
    _article_cancelled(cancelled)
    record, identity = _article_record(store, job_id, owner)
    checks: list[_ArticleFile] = []
    missing_links: Path | None = None
    try:
        paths = store._paths_for_record(record)
        root = paths.root.resolve()
        receipt = getattr(record, "manifest_sha256", None)
        if not isinstance(receipt, str) or not _PUBLISHED_DIGEST.fullmatch(receipt):
            raise CitationError(
                409,
                "source_unverified",
                "This capture has no publication receipt; reprocess or recapture it before article reading. Raw Markdown remains available.",
            )
        raw_manifest, check = _read_article_file(
            paths.manifest_path, root, MAX_ARTICLE_METADATA_BYTES, cancelled
        )
        assert isinstance(raw_manifest, bytes)
        checks.append(check)
        if check.sha256 != receipt:
            raise ValueError("Manifest disagrees with its publication receipt")
        manifest = _article_json(raw_manifest)
        if not isinstance(manifest, dict):
            raise ValueError("Invalid capture manifest")
        hashes = manifest.get("artifact_sha256", {})
        if not isinstance(hashes, dict):
            raise ValueError("Invalid published artifact hashes")
        for name in ("out.md", "artifact/artifacts.json"):
            if name not in hashes:
                raise CitationError(
                    409,
                    "source_unverified",
                    "This capture has no complete published source hashes; reprocess or recapture it before article reading. Raw Markdown remains available.",
                )
        documents: dict[str, bytes] = {}
        sources = [
            ("out.md", paths.markdown_path, MAX_ARTICLE_SOURCE_BYTES),
            ("artifact/artifacts.json", paths.artifacts_manifest_path, MAX_ARTICLE_METADATA_BYTES),
        ]
        if "links.json" in hashes:
            sources.append(("links.json", paths.links_path, MAX_ARTICLE_METADATA_BYTES))
        elif os.path.lexists(paths.links_path):
            raise CitationError(
                409,
                "source_unverified",
                "Capture links have no published hash; reprocess or recapture it",
            )
        else:
            missing_links = paths.links_path
        for name, path, limit in sources:
            expected = hashes[name]
            if not isinstance(expected, str) or not _PUBLISHED_DIGEST.fullmatch(expected):
                raise ValueError("Invalid artifact publication digest")
            content, check = _read_article_file(path, root, limit, cancelled)
            assert isinstance(content, bytes)
            if check.sha256 != expected:
                raise ValueError("Published source hash mismatch")
            documents[name] = content
            checks.append(check)
        markdown = documents["out.md"].decode("utf-8")
        artifacts = _article_json(documents["artifact/artifacts.json"])
        links = _article_json(documents["links.json"]) if "links.json" in documents else []
        if not isinstance(artifacts, list) or len(artifacts) > 4096:
            raise ValueError("Invalid published tile inventory")
        indices: set[int] = set()
        for row in artifacts:
            if not isinstance(row, dict):
                raise ValueError("Invalid published tile inventory")
            index, digest = row.get("index"), row.get("sha256")
            if (
                type(index) is not int
                or index < 0
                or index in indices
                or row.get("path") != f"artifact/tiles/tile_{index:04d}.png"
                or not isinstance(digest, str)
                or not _PUBLISHED_DIGEST.fullmatch(digest)
                or (row["path"] in hashes and hashes[row["path"]] != digest)
            ):
                raise ValueError("Invalid published tile identity")
            indices.add(index)
        if not isinstance(links, (list, dict)) or (
            isinstance(links, list) and any(not isinstance(row, dict) for row in links)
        ):
            raise ValueError("Invalid published links")

        def read_evidence(relative: str, limit: int, expected: str | None) -> bytes:
            try:
                published = hashes.get(relative)
                digest = expected if expected is not None else published
                if (
                    not isinstance(digest, str)
                    or not _PUBLISHED_DIGEST.fullmatch(digest)
                    or (published is not None and digest != published)
                ):
                    raise ValueError("Citation evidence has no matching publication digest")
                content, check = _read_article_file(root / relative, root, limit, cancelled)
                assert isinstance(content, bytes)
                if check.sha256 != digest:
                    raise ValueError("Citation evidence disagrees with its published identity")
                checks.append(check)
                return content
            except CitationError:
                raise
            except (OSError, ValueError) as exc:
                raise CitationError(
                    409,
                    "source_mismatch",
                    "Published citation evidence is missing, changed, or invalid",
                ) from exc

        source = PublishedArticleSource(
            job_id=record.id,
            url=record.url,
            markdown=markdown,
            markdown_sha256=hashes["out.md"],
            manifest=manifest,
            artifacts=artifacts,
            links=links,
            known_sources=artifact_source_identities(artifacts),
            _read_artifact=read_evidence,
        )
    except CitationError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise CitationError(
            409,
            "source_mismatch",
            "Published capture text or evidence is missing, changed, or invalid",
        ) from exc

    _article_cancelled(cancelled)
    result = consume(source)
    _article_cancelled(cancelled)
    try:
        for check in checks:
            digest, latest = _read_article_file(
                check.path, root, check.limit, cancelled, digest_only=True
            )
            if (
                latest.resolved != check.resolved
                or latest.identity != check.identity
                or digest != check.sha256
            ):
                raise ValueError("Capture artifact changed during processing")
        if missing_links is not None and os.path.lexists(missing_links):
            raise ValueError("Unpublished links appeared during processing")
        current, current_identity = _article_record(store, job_id, owner)
        if current_identity != identity or store._paths_for_record(current).root.resolve() != root:
            raise ValueError("Capture identity changed during processing")
    except (OSError, ValueError, KeyError) as exc:
        if isinstance(exc, CitationError) and exc.status == 404:
            raise
        raise CitationError(
            409, "source_changed", "The capture changed during article reading; retry"
        ) from exc
    _article_cancelled(cancelled)
    return result


async def consume_published_article[T](
    store: Store,
    job_id: str,
    consume: Callable[[PublishedArticleSource], T],
) -> T:
    """Bound parsing admission and drain cancelled workers before releasing it."""
    from app.auth import current_owner

    slots = _ARTICLE_READ_SLOTS
    # Most readers need a fraction of a second, so the next one waits for its turn.
    patience = time.monotonic() + _ARTICLE_READ_WAIT_SECONDS
    while not slots.acquire(blocking=False):
        if time.monotonic() >= patience:
            raise CitationError(
                429,
                "article_capacity",
                "Article readers are busy; retry after another request finishes",
            )
        await asyncio.sleep(0.02)
    cancelled = Event()
    try:
        worker = asyncio.create_task(
            asyncio.to_thread(
                _consume_published_article,
                store,
                job_id,
                current_owner(),
                consume,
                cancelled,
            )
        )
        try:
            return await asyncio.shield(worker)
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
    finally:
        slots.release()


_SOURCE = re.compile(r"<!-- source: tile_(\d{1,10}),")
_SOURCE_HASH = re.compile(r", sha256=([a-f0-9]{64})(?=,| )")
_SOURCE_COMMENT = re.compile(r"<!-- source:[\s\S]*?-->")
# Stands before the fence of code that began in an earlier screenshot.
CODE_CONTINUED = "<!-- code-continued -->"
_CODE_JOINT = re.compile(r"^ {0,3}(" + re.escape(CODE_CONTINUED) + r")\s*\Z", re.MULTILINE)
_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})([^\r\n]*)(?:\r\n|\r|\n|\Z)")
# Links and code in the text that follows: where each begins and how long it is, see write_inline.
_INLINE_COMMENT = re.compile(r"<!-- inline: ([^<>\r\n]*) -->")
_INLINE_ENTRY = re.compile(r"(?i)(?<!\S)(\d{1,9})\+(\d{1,9})=(code|https?://\S+|mailto:\S+)(?!\S)")
_COMMENT_LINE_END = re.compile(r"[ \t]*(?:\r\n|\n|\r|\Z)")
_MARKDOWN_CONTROL = re.compile(
    r"(?P<appendix>^## Links Appendix\r?\n<!-- links-appendix:)"
    r"|(?P<comment><!--[\s\S]*?(?:-->|\Z))",
    re.MULTILINE,
)


def _source_identity(marker: str) -> tuple[int, str] | None:
    index, digest = _SOURCE.match(marker), _SOURCE_HASH.search(marker)
    return (int(index[1]), digest[1]) if index and digest else None


def artifact_source_identities(artifacts: list[dict[str, Any]]) -> set[tuple[int, str]]:
    return {
        (tile["index"], tile["sha256"])
        for tile in artifacts
        if isinstance(tile, dict)
        and type(tile.get("index")) is int
        and isinstance(tile.get("sha256"), str)
    }


def _citation_regions(
    markdown: str,
    *,
    code_ranges: list[tuple[int, int]],
    hidden_ranges: list[tuple[int, int]],
    known_sources: set[tuple[int, str]] | None = None,
) -> list[tuple[int, int, str, int]]:
    """Keep exact offsets while distinguishing source metadata from visible code.

    Source comments split evidence regions. Fenced/indented code and inline code
    remain visible, but their example comments and appendix headings are literal
    text. Unclosed fences protect the remainder of the document the same way.
    """
    regions: list[tuple[int, int, str, int]] = []
    cursor = visible_start = 0
    marker = ""
    marker_start = 0
    document_end = len(markdown)
    while match := _MARKDOWN_CONTROL.search(markdown, cursor):
        cursor = match.end()
        protected = False
        for ranges, tile_sources in ((code_ranges, known_sources), (hidden_ranges, None)):
            if not ranges:
                continue
            index = bisect.bisect_right(ranges, match.start(), key=lambda item: item[0])
            if index and match.start() < ranges[index - 1][1]:
                cursor = ranges[index - 1][1]
                if tile_sources:
                    # Stitching can insert a real tile boundary inside an OCR
                    # chunk's open fence or code span. Withhold the boundary
                    # itself and retire a conflicting tile until the next
                    # unambiguous structural source marker.
                    for boundary in _SOURCE_COMMENT.finditer(markdown, match.start(), cursor):
                        identity = _source_identity(boundary[0])
                        if identity in tile_sources:
                            regions.append((visible_start, boundary.start(), marker, marker_start))
                            visible_start = boundary.end()
                            if identity != _source_identity(marker):
                                marker, marker_start = "", boundary.start()
                protected = True
                break
        if protected:
            continue
        if match["appendix"] is not None:
            document_end = match.start()
            break
        regions.append((visible_start, match.start(), marker, marker_start))
        if match["comment"].startswith("<!-- source:"):
            marker = match["comment"]
            marker_start = match.start()
        visible_start = cursor
    regions.append((visible_start, document_end, marker, marker_start))
    return regions


class _EvidenceBlockState(BlockState):
    """Retain source coordinates when Mistune strips list/blockquote prefixes."""

    def __init__(self, parent: _EvidenceBlockState | None = None) -> None:
        super().__init__(parent)
        self.child_cursor = 0
        self.source_lines: list[tuple[int, int, int]] = []

    def add_paragraph(self, text: str) -> None:
        previous = self.last_token()
        super().add_paragraph(text)
        token = self.last_token()
        if self.env["collect_links"] and token is not None and token is not previous:
            # The same token can become a Setext heading or a tight list item.
            token["_source_block"] = self, self.cursor

    def child_state(
        self, src: str, lazy_line_starts: set[int] | None = None
    ) -> _EvidenceBlockState:
        child = _EvidenceBlockState(self)
        child.process(src)
        child.lazy_line_starts = lazy_line_starts or set()
        offset = 0
        for line in src.splitlines(keepends=True):
            # Container parsing only removes indentation/markers. Match each
            # remaining line in order; never search backwards for repeated text.
            text = line.lstrip(" \t").rstrip("\r\n")
            start = self.src.find(text, self.child_cursor) if text else -1
            if start >= 0:
                left = offset + len(line) - len(line.lstrip(" \t"))
                child.source_lines.append((left, left + len(text), start))
                self.child_cursor = start + len(text)
            offset += len(line)
        return child

    def original_span(self, start: int, end: int) -> tuple[int, int] | None:
        if self.parent is None:
            return start, end
        parts: list[tuple[int, int]] = []
        cursor = start
        for left, right, source in self.source_lines:
            if right <= start:
                continue
            if left >= end:
                break
            if self.src[cursor : max(cursor, left)].strip():
                break
            parts.append((source + max(start, left) - left, source + min(end, right) - left))
            cursor = min(end, right)
        if not parts or self.src[cursor:end].strip():
            # A parser transformation with no exact source mapping cannot
            # establish visual evidence. Refuse rather than invent coordinates.
            return None
        return self.parent.original_span(parts[0][0], parts[-1][1])


class _EvidenceBlockParser(BlockParser):
    state_cls = _EvidenceBlockState

    def parse_method(self, m: re.Match[str], state: BlockState) -> int | None:
        assert isinstance(state, _EvidenceBlockState)
        previous_cursor = state.child_cursor
        state.child_cursor = m.start()
        count = len(state.tokens)
        try:
            end = super().parse_method(m, state)
        finally:
            # List parsing may parse the following block before constructing
            # its child. That lookahead must not move the parent's mapping
            # cursor beyond the list content it still needs to map.
            state.child_cursor = previous_cursor
        # A list or quotation parses the code that ends it, but isn't code itself.
        if (
            m.lastgroup in {"fenced_code", "indent_code"}
            and end is not None
            and len(state.tokens) > count
            and state.last_token()["type"] == "block_code"
        ):
            self._record_span(state, "code_blocks", m.start(), end)
            if m.lastgroup == "fenced_code":
                self._record_span(state, "fenced_code", m.start(), end)
        return end

    def parse_atx_heading(self, m: re.Match[str], state: BlockState) -> int:
        end = super().parse_atx_heading(m, state)
        token = state.last_token()
        if state.env["collect_links"] and token is not None:
            offset = state.src.index(token["text"], m.start("atx_2"), end)
            token["_source_block"] = state, offset
            token["_heading_end"] = end
        return end

    def parse_setex_heading(self, m: re.Match[str], state: BlockState) -> int | None:
        end = super().parse_setex_heading(m, state)
        token = state.last_token()
        if end is not None and token is not None and token["type"] == "heading":
            token["_heading_end"] = end
        return end

    def _parse_indent_code_fast(self, state: BlockState) -> int | None:
        # Mistune's optimized indented-code path bypasses parse_method.
        count = len(state.tokens)
        end = super()._parse_indent_code_fast(state)
        if (
            end is not None
            and len(state.tokens) > count
            and state.last_token()["type"] == "block_code"
        ):
            assert isinstance(state, _EvidenceBlockState)
            self._record_span(state, "code_blocks", state.cursor, end)
        return end

    @staticmethod
    def _record_span(state: _EvidenceBlockState, kind: str, start: int, end: int) -> None:
        span = state.original_span(start, end)
        if span is None:
            state.env["hidden_links"].append((0, state.env["source_length"]))
        else:
            # The line break added to a text without a final one isn't part of it.
            state.env[kind].append((span[0], min(span[1], state.env["source_length"])))

    def parse_ref_link(self, m: re.Match[str], state: BlockState) -> int | None:
        assert isinstance(state, _EvidenceBlockState)
        # A definition cannot interrupt a paragraph. The parent implementation
        # may consume that line as paragraph text without defining any link.
        previous = state.last_token()
        paragraph = previous is not None and previous["type"] == "paragraph"
        key = unikey(m.group("reflink_1"))
        first_definition = state.env["collect_links"] and key not in state.env["ref_links"]
        end = super().parse_ref_link(m, state)
        if end is not None and not paragraph:
            self._record_span(state, "hidden_links", m.start(), end)
            if first_definition and key in state.env["ref_links"]:
                if dest := _destination_span(state.src, m.end(), block=True):
                    left, right, angled = dest
                    if span := state.original_span(left, right):
                        state.env["ref_destinations"][key] = (*span, angled)
        return end


@dataclass(frozen=True)
class MarkdownHeading:
    """A document-level heading, with the source position after its final line."""

    level: int
    text: str
    body_start: int


@dataclass(frozen=True)
class MarkdownLinkTarget:
    """A recognized inline anchor and the exact editable destination in its source."""

    label: str
    href: str
    start: int
    end: int
    angled: bool
    reference_use: int | None = None
    inline_use: int | None = None

    @property
    def use_offset(self) -> int:
        """Point at the closing label bracket (or the visible URL of an autolink)."""
        if self.reference_use is not None:
            return self.reference_use
        return self.inline_use if self.inline_use is not None else self.start


def _destination_span(
    source: str, start: int, *, block: bool = False
) -> tuple[int, int, bool] | None:
    raw, stop = parse_link_href(source, start, block=block)
    if not raw or stop is None:
        return None
    angled = source[start:stop].lstrip().startswith("<")
    right = stop - int(angled)
    return right - len(raw), right, angled


def _link_label(tokens: list[dict[str, Any]]) -> str:
    return "".join(
        _link_label(token["children"])
        if "children" in token
        else token["raw"]
        if token["type"] in {"text", "codespan"}
        else " "
        if token["type"] in {"linebreak", "softbreak"}
        else ""
        for token in tokens
    )


class _EvidenceInlineParser(InlineParser):
    @staticmethod
    def _source_span(state: InlineState, start: int, end: int) -> tuple[int, int] | None:
        block, offset = state.env["inline_source"]
        return block.original_span(offset + start, offset + end)

    def parse_method(self, m: re.Match[str], state: InlineState) -> int | None:
        end = super().parse_method(m, state)
        if state.env["collect_links"] and m.lastgroup in {"auto_link", "auto_email"}:
            token = state.tokens[-1]
            # An autolink inside another anchor is rendered as literal text.
            if "_autolink" in token and (
                span := self._source_span(state, m.start() + 1, m.end() - 1)
            ):
                token["_mdwb_target"] = MarkdownLinkTarget(
                    _link_label(token["children"]),
                    token["attrs"]["url"],
                    *span,
                    angled=True,
                )
        return end

    def parse_codespan(self, m: re.Match[str], state: InlineState) -> int:
        end = super().parse_codespan(m, state)
        if state.tokens[-1]["type"] == "codespan":
            if span := self._source_span(state, m.start(), end):
                state.env["code_blocks"].append(span)
        return end

    def parse_link_close(self, m: re.Match[str], state: InlineState) -> int:
        end = super().parse_link_close(m, state)
        if end > m.end():
            # Mistune has recognized a real link/image and consumed its entire
            # destination/title or reference suffix, including balanced escapes.
            span = self._source_span(state, m.end(), end)
            state.env["hidden_links"].append(span or (0, state.env["source_length"]))
        if state.env["collect_links"] and state.tokens:
            token = state.tokens[-1]
            if token["type"] == "link":
                if ref := token.get("ref"):
                    # Shortcut references consume no suffix after the closing
                    # bracket. Their editable URL lives in the first definition.
                    dest = state.env["ref_destinations"].get(ref)
                    use = self._source_span(state, m.start(), m.end())
                    if dest and use:
                        token["_mdwb_target"] = MarkdownLinkTarget(
                            _link_label(token["children"]),
                            token["attrs"]["url"],
                            *dest,
                            reference_use=use[0],
                        )
                elif end > m.end() and state.src.startswith("(", m.end()):
                    if dest := _destination_span(state.src, m.end() + 1):
                        left, right, angled = dest
                        if span := self._source_span(state, left, right):
                            use = self._source_span(state, m.start(), m.end())
                            token["_mdwb_target"] = MarkdownLinkTarget(
                                _link_label(token["children"]),
                                token["attrs"]["url"],
                                *span,
                                angled,
                                inline_use=use[0] if use else None,
                            )
        return end


def _collect_rendered_links(
    state: _EvidenceBlockState,
    inline_links: list[MarkdownLinkTarget],
    headings: dict[int, MarkdownHeading] | None,
) -> None:
    # Match the renderer: parse each paragraph, list item or heading separately
    # after all reference definitions are known. Keep container prefixes in
    # the original source while parsing the text that the renderer displays.
    parser = _EvidenceInlineParser()
    pending = list(reversed(state.tokens))
    while pending:
        token = pending.pop()
        if source_block := token.pop("_source_block", None):
            block, offset = source_block
            raw = token["text"]
            content = raw.strip(" \r\n\t\f")
            if content:
                state.env["inline_source"] = (
                    block,
                    offset + (len(raw) - len(raw.lstrip(" \r\n\t\f"))),
                )
                children = parser(content, state.env)
                if headings is not None and block is state and token["type"] == "heading":
                    # Quoted/list examples cannot split the surrounding article.
                    start = state.src.rfind("\n", 0, offset) + 1
                    if title := _link_label(children).strip():
                        headings[start] = MarkdownHeading(
                            token["attrs"]["level"],
                            title,
                            min(token["_heading_end"], state.env["source_length"]),
                        )
                pending.extend(reversed(children))
        elif token["type"] != "image":
            if target := token.get("_mdwb_target"):
                inline_links.append(target)
            elif "children" in token:
                pending.extend(reversed(token["children"]))
    state.env.pop("inline_source", None)


def _parse_link_evidence(
    markdown: str,
    *,
    block_code: list[tuple[int, int]] | None = None,
    fenced: list[tuple[int, int]] | None = None,
    inline_links: list[MarkdownLinkTarget] | None = None,
    headings: dict[int, MarkdownHeading] | None = None,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Locate nonvisual link syntax with the Markdown parser, preserving offsets.

    Link destinations can contain nested/escaped parentheses, angle brackets,
    titles and newlines. Reference definitions can appear in containers. A
    regular expression stopping at the first ')' can turn these invisible
    strings into purported screenshot evidence.
    """
    # Preserve every character position while treating CRLF as one line break.
    source = markdown.replace("\r\n", " \n").replace("\r", "\n")
    # Match Markdown.parse's EOF convention; the sentinel has no source span.
    if not source.endswith("\n"):
        source += "\n"
    state = _EvidenceBlockState()
    state.process(source)
    state.env["hidden_links"] = []
    state.env["code_blocks"] = []
    state.env["fenced_code"] = []
    state.env["source_length"] = len(markdown)
    state.env["collect_links"] = inline_links is not None
    state.env["ref_destinations"] = {}
    _EvidenceBlockParser().parse(state)
    hidden: list[tuple[int, int]] = state.env["hidden_links"]
    code: list[tuple[int, int]] = state.env["code_blocks"]
    if block_code is not None:
        block_code.extend(sorted(code))  # Code after a list is parsed before the code in it.
    if fenced is not None:
        fenced.extend(sorted(state.env["fenced_code"]))

    if inline_links is not None:
        _collect_rendered_links(state, inline_links, headings)
    else:
        # Citation provenance must detect when stitching inserts a tile marker
        # between an OCR chunk's opening and closing code delimiters.
        masked: list[str] = []
        cursor = 0
        for left, right in sorted([*code, *hidden]):
            left = max(cursor, left)
            if right <= left:
                continue
            masked.append(source[cursor:left])
            masked.append(re.sub(r"[^\n]", " ", source[left:right]))
            cursor = right
        masked.append(source[cursor:])
        state.env["inline_source"] = state, 0
        _EvidenceInlineParser()("".join(masked), state.env)
        state.env.pop("inline_source")
    # Merge nested/adjacent ranges so consumers can scan monotonically.
    ranges: list[tuple[int, int]] = []
    for left, right in sorted(hidden):
        right = min(right, len(markdown))
        if right <= left:
            continue
        if ranges and left <= ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], max(right, ranges[-1][1]))
        else:
            ranges.append((left, right))
    return ranges, sorted(code)


@dataclass(frozen=True, slots=True)
class FencedCode:
    """Where a fenced block is in the Markdown, or the rest of one from the next screenshot."""

    start: int  # of its first line
    body: int
    body_end: int
    end: int
    info: str
    prefix: str  # what the list or quotation around it puts before the fence
    continues: int | None  # where the comment begins that joins it to the block before

    def lines(self, markdown: str, prefix: str = "") -> str:
        """Its code without the list or quotation around it, behind another prefix."""
        quotes, indent = self.prefix.count(">"), len(self.prefix.rpartition(">")[2].expandtabs(4))
        outer = re.compile(r"(?: {0,3}>){%d}[ ]{0,%d}" % (quotes, indent))
        result = []
        for line in markdown[self.body : self.body_end].splitlines(keepends=True):
            match = outer.match(line)
            line = line[match.end() :] if match else line
            result.append(prefix + line if line.strip() else line)
        return "".join(result)


def fenced_code(markdown: str, spans: list[tuple[int, int]]) -> list[FencedCode]:
    """Find the lines and the surroundings of the fenced blocks that the Markdown parser has recognized."""

    def line_start(position: int) -> int:
        return max(markdown.rfind("\n", 0, position), markdown.rfind("\r", 0, position)) + 1

    result: list[FencedCode] = []
    for start, end in spans:
        opening = _FENCE.match(markdown, start)
        if not opening or result and start < result[-1].end:
            continue
        start, body = line_start(start), opening.end()
        body_end = max(body, end)
        last = body_end
        while last > body and markdown[last - 1] in "\r\n":
            last -= 1
        last = max(body, line_start(last))
        while markdown.startswith((" ", "\t", ">"), last):
            last += 1
        closing = _FENCE.match(markdown, last)
        if closing and closing[1].startswith(opening[1]) and not closing[2].strip():
            body_end, end = max(body, line_start(last)), closing.end()
        joint = _CODE_JOINT.search(markdown, max(0, start - 100), start)
        # A list's first line can hold its number and the fence.
        prefix = re.sub(r"[^>\t]", " ", markdown[start : opening.start(1)])
        result.append(
            FencedCode(
                start,
                body,
                body_end,
                max(body, end),
                opening[2].strip(),
                prefix,
                joint.start(1) if joint else None,
            )
        )
    return result


def join_continued_code(markdown: str) -> str:
    """Move code that goes on in the next screenshot to the end of its block.

    A header or sidebar can stand between the two parts. It then follows the whole block.
    """
    if CODE_CONTINUED not in markdown:
        return markdown
    fenced: list[tuple[int, int]] = []
    _parse_link_evidence(markdown, fenced=fenced)
    pieces: list[str] = []
    cursor = place = 0  # where the last block ends, in the Markdown and among the pieces
    first: FencedCode | None = None
    for block in fenced_code(markdown, fenced):
        if block.continues is None or first is None:
            pieces.append(markdown[cursor : block.body_end])
            first, place, cursor = block, len(pieces), block.body_end
        else:
            pieces.append(markdown[cursor : block.continues])
            pieces.insert(place, block.lines(markdown, first.prefix))
            place, cursor = place + 1, block.end
    pieces.append(markdown[cursor:])
    return "".join(pieces)


def write_inline(markdown: str) -> str:
    """Write the links and the code that comments of recognized text tell of instead of these.

    The captured text stands without them, so that its sentences can be found and quoted whole.
    ``writeInline`` in web/client.js does the same.
    """
    if "<!-- inline: " not in markdown:
        return markdown
    from app.dom_links import _markdown_destination
    from app.tesseract import recognized_text

    _, code = _parse_link_evidence(markdown)
    comments = [
        match
        for match in _INLINE_COMMENT.finditer(markdown)
        if not any(start <= match.start() < end for start, end in code)  # an example of one
    ]
    pieces: list[str] = []
    cursor = 0

    def write(until: int) -> None:
        nonlocal cursor
        pieces.append(markdown[cursor:until])
        cursor = until

    for match in comments:
        write(match.start())
        cursor = match.end() + 2 * markdown.startswith("\n\n", match.end())
        link_end, rest = -1, ""  # of a link that has begun, and what follows on its text
        for entry in _INLINE_ENTRY.finditer(match[1]):
            start, target = match.end() + int(entry[1]), entry[3]
            end = start + int(entry[2])
            if 0 <= link_end <= start:
                write(link_end)
                pieces.append(rest)
                link_end = -1
            text = markdown[start:end]
            if (
                start < cursor
                or end > len(markdown)
                or not text.strip()
                or "\n" in text
                or "<!--" in text
            ):
                continue
            if target != "code":
                if link_end < 0:
                    write(start)
                    pieces.append("[")
                    link_end, rest = end, f"]({_markdown_destination(target)})"
            elif link_end < 0 or end <= link_end:
                write(start)
                text = recognized_text(text)
                if markdown.startswith("|", markdown.rfind("\n", 0, start) + 1):
                    text = text.replace(
                        "|", r"\|"
                    )  # A table divides its cells before anything else.
                ticks = "`" * (1 + max((len(run) for run in re.findall("`+", text)), default=0))
                space = " " if text[0] == "`" or text[-1] == "`" else ""
                pieces.append(ticks + space + text + space + ticks)
                cursor = end
        if link_end >= 0:
            write(link_end)
            pieces.append(rest)
    write(len(markdown))
    return "".join(pieces)


def strip_markdown_comments(markdown: str) -> str:
    """Remove HTML comments while preserving literal code and link destinations."""
    if "<!--" not in markdown:
        return markdown
    markdown = join_continued_code(write_inline(markdown))
    hidden, code = _parse_link_evidence(markdown)
    protected = iter(sorted([*hidden, *code]))
    span = next(protected, None)
    pieces: list[str] = []
    start = cursor = 0
    while (opening := markdown.find("<!--", cursor)) >= 0:
        while span is not None and span[1] <= opening:
            span = next(protected, None)
        if span is not None and span[0] <= opening:
            cursor = span[1]
            continue
        backslash = opening
        while backslash > 0 and markdown[backslash - 1] == "\\":
            backslash -= 1
        if (opening - backslash) % 2:
            cursor = opening + 4
            continue
        closing = markdown.find("-->", opening + 4)
        if closing < 0:
            break
        end = closing + 3
        # A standalone marker owns its line ending. Inline comments must
        # leave the next heading, paragraph or code block on its own line.
        line_start = max(
            start,
            markdown.rfind("\n", start, opening) + 1,
            markdown.rfind("\r", start, opening) + 1,
        )
        if not markdown[line_start:opening].strip(" \t"):
            newline = _COMMENT_LINE_END.match(markdown, end)
            if newline:
                opening = line_start
                end = newline.end()
        pieces.append(markdown[start:opening])
        start = cursor = end
    pieces.append(markdown[start:])
    return "".join(pieces)


def inline_markdown_links(
    markdown: str,
    *,
    headings: dict[int, MarkdownHeading] | None = None,
) -> list[MarkdownLinkTarget]:
    """Read article links and optionally index their enclosing Markdown headings."""
    links: list[MarkdownLinkTarget] = []
    hidden, code = _parse_link_evidence(markdown, inline_links=links, headings=headings)
    regions = _citation_regions(markdown, code_ranges=code, hidden_ranges=hidden)
    end = regions[-1][1]
    return [
        link
        for link in links
        if link.end <= end and (link.reference_use is None or link.reference_use < end)
    ]


@dataclass(frozen=True)
class _SourceEvidence:
    visible: list[tuple[int, int]]
    code: list[tuple[int, int]]
    regions: list[tuple[int, int, str, int]]
    block_code: list[tuple[int, int]]
    hidden_links: list[tuple[int, int]]


def _source_evidence(
    markdown: str,
    *,
    known_sources: set[tuple[int, str]] | None = None,
    fenced: list[tuple[int, int]] | None = None,
) -> _SourceEvidence:
    """Parse visibility, literal code and provenance together for indexing/search."""
    block_code: list[tuple[int, int]] = []
    hidden, code = _parse_link_evidence(markdown, block_code=block_code, fenced=fenced)
    regions = _citation_regions(
        markdown,
        code_ranges=code,
        hidden_ranges=hidden,
        known_sources=known_sources,
    )
    result: list[tuple[int, int]] = []
    hidden_index = 0
    for start, end, _, _ in regions:
        while hidden_index < len(hidden) and hidden[hidden_index][1] <= start:
            hidden_index += 1
        cursor = start
        index = hidden_index
        while index < len(hidden) and hidden[index][0] < end:
            left, right = hidden[index]
            if cursor < left:
                result.append((cursor, min(left, end)))
            cursor = max(cursor, right)
            index += 1
        if cursor < end:
            result.append((cursor, end))
    return _SourceEvidence(result, code, regions, block_code, hidden)


def _visible_source_regions(markdown: str) -> list[tuple[int, int]]:
    """Return exact visible source intervals shared by both retrieval backends."""
    return _source_evidence(markdown).visible


_SIGN = re.compile(r"[!-/:-@\[-`{-~]|\s+")
_BLANK_LINE = re.compile(r"\n[^\S\n]*\n")
_ONE_BREAK = r"(?:[^\S\r\n]+|[^\S\r\n]*\r?\n[^\S\r\n]*(?![\r\n]))"
_SIGN_ENTITIES = {'"': "quot", "&": "amp", "<": "lt", ">": "gt"}
_QUOTED_LINK = re.compile(
    r"\[((?:\\.|[^\[\]\\\n])+)\]\((?:<[^<>\n]*>|(?:[^\s<>()]|\([^\s<>()]*\))+)\)"
)
_QUOTED_CODE = re.compile(r"(?<!`)(`+)(?!`)( ?)(.+?)\2(?<!`)\1(?!`)")


def shown_pattern(text: str, *, ignore_case: bool = False) -> re.Pattern[str]:
    """Match a text in stored Markdown, where its signs can be escaped: ``open_gate()`` is ``open\\_gate()``.

    A single line break looks like a space. A quotation from the Markdown for readers can also
    have links and code in it, which ``write_inline`` put there.
    """

    def part(match: re.Match[str]) -> str:
        char = match[0]
        if char.isspace():
            return re.escape(char) if _BLANK_LINE.search(char) else _ONE_BREAK
        name = _SIGN_ENTITIES.get(char)
        return rf"(?:\\?{re.escape(char)}|&#{ord(char)};{f'|&{name};' if name else ''})"

    plain = _QUOTED_CODE.sub(lambda match: match[3], _QUOTED_LINK.sub(lambda match: match[1], text))
    return re.compile(
        "|".join(_SIGN.sub(part, form) for form in dict.fromkeys((text, plain)) if form.strip()),
        re.IGNORECASE if ignore_case else 0,
    )


def shown_places(
    markdown: str,
    text: str,
    evidence: _SourceEvidence,
    *,
    start: int = 0,
    ignore_case: bool = False,
) -> Iterator[tuple[re.Match[str], int, int]]:
    """Each place that readers see this text at, with the start and end of the visible part around it."""
    pattern = shown_pattern(text, ignore_case=ignore_case)
    wanted = text.casefold() if ignore_case else text
    for left, right in evidence.visible[
        bisect.bisect_right(evidence.visible, start, key=lambda part: part[1]) :
    ]:
        for match in pattern.finditer(markdown, max(left, start), right):
            if (match[0].casefold() if ignore_case else match[0]) != wanted:
                # Code has no escapes, so there a backslash is one of its signs.
                index = bisect.bisect_right(evidence.code, match.start(), key=lambda part: part[1])
                if index < len(evidence.code) and evidence.code[index][0] < match.end():
                    continue
            yield match, left, right


def _locate_span(
    markdown: str,
    span: str,
    *,
    start_char: int | None = None,
    known_sources: set[tuple[int, str]] | None = None,
) -> tuple[int, int, str, str]:
    """Resolve an exact occurrence, refusing ambiguity when no offset is supplied."""
    if start_char is not None:
        if type(start_char) is not int or start_char < 0:
            raise CitationError(
                422, "invalid_offset", "Character offset must be a nonnegative integer"
            )
        if markdown[start_char : start_char + len(span)] != span:
            raise CitationError(
                409, "span_mismatch", "Span does not match the requested character offset"
            )
    hidden, code = _parse_link_evidence(markdown)
    regions = _citation_regions(
        markdown,
        code_ranges=code,
        hidden_ranges=hidden,
        known_sources=known_sources,
    )

    def nonvisual(position: int) -> bool:
        index = bisect.bisect_right(hidden, position, key=lambda item: item[1])
        return index < len(hidden) and hidden[index][0] < position + len(span)

    if start_char is not None and nonvisual(start_char):
        raise CitationError(409, "source_unavailable", "Link metadata is not visual evidence")
    position: int | None = None
    hidden_match = False
    source = ""
    for start, end, marker, _ in regions:
        if start_char is not None:
            hit = start_char if start <= start_char and start_char + len(span) <= end else -1
        else:
            hit = markdown.find(span, start, end)
        while hit != -1:
            if nonvisual(hit):
                hidden_match = True
            elif position is not None:
                raise CitationError(409, "ambiguous_span", "Span appears more than once")
            else:
                position, source = hit, marker
            if start_char is not None:
                break
            hit = markdown.find(span, hit + 1, end)
    if position is None:
        if hidden_match:
            raise CitationError(409, "source_unavailable", "Link metadata is not visual evidence")
        if start_char is not None:
            raise CitationError(
                409, "source_unavailable", "Selected span crosses or contains generated metadata"
            )
        raise CitationError(404, "span_not_found", "Span absent from captured Markdown")
    identity = _source_identity(source)
    if identity is None:
        raise CitationError(409, "source_unavailable", "Span has no verifiable tile marker")
    return position, identity[0], identity[1], source


def _coordinate(value: object) -> float:
    """Read a JSON number in floating-point geometry space; invalid values become NaN."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return float(value)
        except OverflowError:
            pass
    return math.nan


def _check_source_geometry(marker: str, tile: dict[str, Any]) -> None:
    """Cross-check the geometry recorded at stitch time before projecting DOM boxes."""
    fields = {
        "y": "source_y_offset",
        "height": "height",
        "scale_x": "scale_x",
        "scale_y": "scale_y",
        "dpr": "device_scale_factor",
        "viewport_y": "viewport_y_offset",
    }
    coordinates = [
        (tile.get(fields[key]), value)
        for key, value in re.findall(
            r", (y|height|scale_x|scale_y|dpr|viewport_y)=([^, ]+)", marker
        )
    ]
    crop = re.search(r", crop=([^, ]+),([^, ]+),([^, ]+),([^, ]+)", marker)
    if ", crop=" in marker and crop is None:
        raise CitationError(409, "source_mismatch", "Invalid crop in source marker")
    if crop is not None:
        stored_crop = tile.get("source_crop_box")
        if not isinstance(stored_crop, (list, tuple)) or len(stored_crop) != 4:
            raise CitationError(409, "source_mismatch", "Invalid source tile crop")
        coordinates.extend(zip(stored_crop, crop.groups(), strict=True))
    for stored_value, value in coordinates:
        stored = _coordinate(stored_value)
        try:
            recorded = float(value)
        except ValueError:
            recorded = math.nan
        # Effective scales are serialized with eight significant digits.
        if not math.isfinite(stored) or not math.isclose(
            stored, recorded, rel_tol=1e-7, abs_tol=1e-8
        ):
            raise CitationError(
                409, "source_mismatch", "Tile geometry disagrees with source marker"
            )


def _code_band(
    span: str, tile: dict[str, Any], overlays: list[dict[str, Any]]
) -> tuple[int, int] | None:
    """Find the lines of the page's code that hold a quotation, if only one place in the tile has it."""
    from app.dom_links import code_lines

    top, height, scale, dpr, viewport = (
        _coordinate(tile.get(key))
        for key in (
            "source_y_offset",
            "height",
            "scale_y",
            "device_scale_factor",
            "viewport_y_offset",
        )
    )
    quoted = "".join(span.split())
    bands: set[tuple[int, int]] = set()
    for overlay in overlays:
        lines, box = code_lines(overlay.get("lines")), overlay.get("css_box")
        first = _coordinate(overlay.get("viewport_y_offset"))
        last = _coordinate(overlay.get("last_viewport_y_offset", first))
        if not lines or not isinstance(box, dict) or not first <= viewport <= last:
            continue
        parts = ["".join(text.split()) for *_, text in lines]
        whole, ends = "".join(parts), list(accumulate(map(len, parts)))
        start = whole.find(quoted)
        while start >= 0:
            found = lines[
                bisect.bisect_right(ends, start) : bisect.bisect_left(ends, start + len(quoted)) + 1
            ]
            y0, y1 = (
                (_coordinate(box.get("y")) + y - top) * dpr * scale
                for y in (found[0][1], found[-1][1] + found[-1][3])
            )
            if 0 <= y0 < y1 <= height:
                bands.add((math.floor(y0), math.ceil(y1)))
            start = whole.find(quoted, start + 1)
    return bands.pop() if len(bands) == 1 else None


def _element_band(
    span: str, tile: dict[str, Any], overlays: list[dict[str, Any]]
) -> tuple[int, int] | None:
    """Map a fully visible, unique DOM element band into this tile's pixel space."""
    top, height, scale, dpr, viewport, width, scale_x = (
        _coordinate(tile.get(key))
        for key in (
            "source_y_offset",
            "height",
            "scale_y",
            "device_scale_factor",
            "viewport_y_offset",
            "width",
            "scale_x",
        )
    )
    crop = tile.get("source_crop_box")
    if crop is not None and (not isinstance(crop, (list, tuple)) or len(crop) != 4):
        return None
    crop_x = _coordinate(crop[0]) if crop is not None else 0
    if not all(
        math.isfinite(v) for v in (top, height, scale, dpr, viewport, width, scale_x, crop_x)
    ):
        return None
    if min(height, scale, dpr, width, scale_x) <= 0 or crop_x < 0:
        return None
    normalized = " ".join(span.split())
    band = None
    for overlay in overlays:
        if _coordinate(overlay.get("viewport_y_offset")) != viewport:
            continue
        text, box = overlay.get("text"), overlay.get("css_box")
        if not isinstance(text, str) or normalized not in text or not isinstance(box, dict):
            continue
        y, h = _coordinate(box.get("y")), _coordinate(box.get("height"))
        if not math.isfinite(y) or not math.isfinite(h) or h <= 0:
            return None
        start, end = (y - top) * dpr * scale, (y + h - top) * dpr * scale
        if end <= 0 or start >= height:
            continue
        x, w = _coordinate(box.get("x")), _coordinate(box.get("width"))
        if not math.isfinite(x) or not math.isfinite(w) or w <= 0:
            return None
        left = (x * dpr - crop_x) * scale_x
        right = ((x + w) * dpr - crop_x) * scale_x
        if right <= 0 or left >= width:
            continue
        if not (0 <= left < right <= width and 0 <= start < end <= height):
            return None
        candidate = (math.floor(start), math.ceil(end))
        if band is not None and band != candidate:
            return None
        band = candidate
    return band


def _published_rows(
    store: Store,
    job_id: str,
    path: str,
    hashes: dict[str, str],
    *,
    publication: PublishedArticleSource | None = None,
) -> list[dict[str, Any]]:
    """Decode the exact bytes authenticated by the published capture manifest."""
    try:
        data = (
            publication.read_artifact(path, limit=MAX_ARTICLE_METADATA_BYTES)
            if publication is not None
            else store.resolve_artifact(job_id, path).read_bytes()
        )
    except OSError as exc:
        raise CitationError(
            409, "source_mismatch", f"Published citation evidence is missing: {path}"
        ) from exc
    if hashlib.sha256(data).hexdigest() != hashes.get(path):
        raise CitationError(
            409, "source_mismatch", f"Stored citation evidence disagrees with the capture: {path}"
        )
    try:
        rows = _article_json(data) if publication is not None else json.loads(data)
    except ValueError as exc:
        raise CitationError(
            409, "source_mismatch", f"Published citation evidence is unreadable: {path}"
        ) from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise CitationError(409, "source_mismatch", f"Invalid published citation evidence: {path}")
    return rows


_ENCODED_CHARACTER = re.compile(
    r"\\[!\"#$%&'()*+,\-./:;<=>?@\[\]\\^_`{|}~]|&(?:#[0-9]+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);"
)


def _literal_span_bounds(text: str, start: int, end: int) -> bool:
    """An OCR quote cannot consist of only generated entity/escape bytes."""
    for match in _ENCODED_CHARACTER.finditer(text):
        if match.start() >= end:
            break
        if match.start() < start < match.end() or match.start() < end < match.end():
            return False
    return True


def _squeezed(text: str) -> str:
    """Text without spaces and hyphens.

    The Markdown can have other spaces than the line it comes from, and joining wrapped lines
    can remove the hyphen of a divided word.
    """
    return re.sub(r"[\s-]+", "", text)


def _quoted_lines(
    span: str, lines: list[str], literal: Callable[[str, int, int], bool] | None = None
) -> tuple[int, int] | None:
    """The first and the last line that a quotation runs over, if it is there exactly once."""
    quoted, *parts = map(_squeezed, (span, *lines))
    whole = "".join(parts)
    ends = list(accumulate(map(len, parts)))
    places: set[tuple[int, int]] = set()
    start = whole.find(quoted) if quoted else -1
    # Do not pick the first repeated occurrence. A line band deliberately
    # makes no claim about individual word boxes.
    while start >= 0 and len(places) < 2:
        end = start + len(quoted)
        if literal is None or literal(whole, start, end):
            places.add((bisect.bisect_right(ends, start), bisect.bisect_left(ends, end)))
        start = whole.find(quoted, start + 1)
    return places.pop() if len(places) == 1 else None


def _pdf_line_band(
    span: str, tile: dict[str, Any], overlays: list[dict[str, Any]]
) -> tuple[int, int] | None:
    """Find the lines of a PDF's page that a quotation runs over in the page's own text."""
    from app.tesseract import recognized_text

    lines = [
        overlay
        for overlay in overlays
        if overlay.get("tag") == "line"
        and overlay.get("viewport_y_offset") == tile.get("viewport_y_offset")
        and isinstance(overlay.get("text"), str)
    ]
    found = _quoted_lines(recognized_text(span), [line["text"] for line in lines])
    if found is None:
        return None
    bands = [_element_band(line["text"], tile, [line]) for line in lines[found[0] : found[1] + 1]]
    known = [band for band in bands if band]
    if len(known) < len(bands):
        return None
    return min(band[0] for band in known), max(band[1] for band in known)


def _ocr_line_band(
    span: str,
    tile: dict[str, Any],
    layouts: list[dict[str, Any]],
    *,
    code: bool = False,
) -> tuple[int, int] | None:
    """Highlight only exact, unambiguous recognized lines on this verified PNG.

    A code block has the recognized text without escapes and with its spaces restored.
    A wrapped paragraph is one line of Markdown, so a quotation can run over several.
    """
    rows = [row for row in layouts if row.get("tile_index") == tile["index"]]
    if not rows:
        return None
    invalid = CitationError(
        409, "source_mismatch", "OCR line evidence disagrees with the source tile"
    )
    if len(rows) != 1:
        raise invalid
    row = rows[0]
    if (
        type(row.get("tile_index")) is not int
        or row.get("tile_sha256") != tile["sha256"]
        or (row.get("width"), row.get("height")) != (tile["width"], tile["height"])
        or set(row) != {"tile_index", "tile_sha256", "schema", "width", "height", "lines"}
    ):
        raise invalid
    from app.tesseract import TesseractError, recognized_text, validate_layout

    layout = {key: value for key, value in row.items() if key not in {"tile_index", "tile_sha256"}}
    try:
        lines = layout["lines"]
        if not isinstance(lines, list) or any(not isinstance(line, dict) for line in lines):
            raise invalid
        validate_layout(layout, "\n".join(line.get("text", "") for line in lines))
    except (TesseractError, TypeError) as exc:
        raise invalid from exc
    places = _quoted_lines(
        span,
        [recognized_text(line["text"]) if code else line["text"] for line in lines],
        None if code else _literal_span_bounds,
    )
    if places is None:
        return None
    found = lines[places[0] : places[1] + 1]
    return min(line["top"] for line in found), max(line["top"] + line["height"] for line in found)


def cite_span(
    store: Store,
    job_id: str,
    span: str,
    *,
    start_char: int | None = None,
    markdown_sha256: str | None = None,
    publication: PublishedArticleSource | None = None,
) -> SpanCitation:
    if not span.strip():
        raise CitationError(422, "empty_span", "Span must contain text")
    record = store.fetch_run(job_id)
    if record is None:
        raise CitationError(404, "job_not_found", "Job not found")
    if record.status != "DONE":
        raise CitationError(409, "capture_incomplete", "Citations require a completed capture")
    if publication is not None and publication.job_id != job_id:
        raise CitationError(
            409, "source_mismatch", "Citation publication belongs to another capture"
        )
    try:
        manifest = publication.manifest if publication is not None else store.read_manifest(job_id)
    except (OSError, ValueError) as exc:
        raise CitationError(409, "source_unavailable", "Capture manifest unavailable") from exc
    if not isinstance(manifest, dict):
        raise CitationError(409, "source_unavailable", "Invalid capture manifest")
    hashes = manifest.get("artifact_sha256")
    if hashes is not None and not isinstance(hashes, dict):
        raise CitationError(409, "source_mismatch", "Invalid published artifact hashes")
    try:
        markdown_bytes = (
            publication.markdown.encode("utf-8")
            if publication is not None
            else store.resolve_artifact(job_id, "out.md").read_bytes()
        )
    except FileNotFoundError as exc:
        if hashes:
            raise CitationError(409, "source_mismatch", "Published Markdown is missing") from exc
        raise CitationError(404, "markdown_unavailable", "Markdown not available") from exc
    document_digest = hashlib.sha256(markdown_bytes).hexdigest()
    if markdown_sha256 is not None:
        if not isinstance(markdown_sha256, str) or not re.fullmatch(
            r"[a-fA-F0-9]{64}", markdown_sha256
        ):
            raise CitationError(
                422, "invalid_revision", "Expected a 64-character hexadecimal Markdown digest"
            )
        if document_digest != markdown_sha256.lower():
            raise CitationError(
                409,
                "stale_capture",
                "Captured Markdown changed; repeat the search or extraction before citing",
            )
    if hashes and document_digest != hashes.get("out.md"):
        raise CitationError(
            409, "source_mismatch", "Stored Markdown disagrees with the published capture"
        )
    artifacts = (
        publication.artifacts
        if publication is not None
        else _published_rows(store, job_id, "artifact/artifacts.json", hashes)
        if hashes
        else store.read_artifacts(job_id)
    )
    known_sources = artifact_source_identities(artifacts)
    markdown = markdown_bytes.decode("utf-8")
    if start_char is None and span not in markdown:
        shown = [
            match
            for match, _, _ in islice(
                shown_places(
                    markdown, span, _source_evidence(markdown, known_sources=known_sources)
                ),
                2,
            )
        ]
        if len(shown) == 2:
            raise CitationError(409, "ambiguous_span", "Span appears more than once")
        if shown:
            span, start_char = shown[0][0], shown[0].start()
    position, index, digest, marker = _locate_span(
        markdown,
        span,
        start_char=start_char,
        known_sources=known_sources,
    )
    path = f"artifact/tiles/tile_{index:04d}.png"
    tiles = [t for t in artifacts if isinstance(t, dict) and t.get("index") == index]
    if len(tiles) != 1 or tiles[0].get("sha256") != digest or tiles[0].get("path") != path:
        raise CitationError(409, "source_mismatch", "Tile manifest does not match source marker")
    tile = tiles[0]
    _check_source_geometry(marker, tile)
    try:
        image_source = (
            io.BytesIO(
                publication.read_artifact(
                    path,
                    limit=MAX_CITATION_TILE_BYTES,
                    expected_sha256=digest,
                )
            )
            if publication is not None
            else store.resolve_artifact(job_id, path).open("rb")
        )
        with image_source as image:
            if hashlib.file_digest(image, "sha256").hexdigest() != digest:
                raise CitationError(
                    409, "source_mismatch", "Stored tile does not match source marker"
                )
            image.seek(0)
            with Image.open(image, formats=["PNG"]) as png:
                if png.size != (tile.get("width"), tile.get("height")):
                    raise CitationError(
                        409, "source_mismatch", "PNG dimensions disagree with the tile manifest"
                    )
    except FileNotFoundError as exc:
        raise CitationError(409, "tile_unavailable", "Source tile is missing") from exc
    except (OSError, Image.DecompressionBombError) as exc:
        raise CitationError(409, "source_mismatch", "Source tile is not a readable PNG") from exc
    if hashes:
        # An overlay added after publication cannot upgrade a tile citation.
        overlay_path = "artifact/dom_overlay.json"
        overlays = (
            _published_rows(store, job_id, overlay_path, hashes, publication=publication)
            if overlay_path in hashes
            else []
        )
    else:
        overlays = store.read_dom_overlay(job_id)
    layout_path = "artifact/ocr_layout.json"
    layouts = (
        _published_rows(store, job_id, layout_path, hashes, publication=publication)
        if hashes and layout_path in hashes
        else []
    )
    blocks: list[tuple[int, int]] = []
    if layouts:
        _parse_link_evidence(markdown, block_code=blocks)
    code = any(start <= position and position + len(span) <= end for start, end in blocks)
    literal = code or _literal_span_bounds(markdown, position, position + len(span))
    band = _ocr_line_band(span, tile, layouts, code=code) if literal else None
    support: Literal["tile", "dom_element", "ocr_line"] = "ocr_line" if band else "tile"
    if band is None and literal:
        if manifest.get("browser_transport") == "pdfium":
            band = _pdf_line_band(span, tile, overlays)
        else:
            band = (_code_band(span, tile, overlays) if code else None) or _element_band(
                span, tile, overlays
            )
        if band:
            support = "dom_element"
    if band is None:
        semantic = manifest.get("semantic_post_summary") or {}
        if semantic.get("applied"):
            raise CitationError(
                409,
                "source_unavailable",
                "Post-processed text needs independent OCR line or DOM support on the cited tile",
            )
    start, end = band or (None, None)
    highlight = None
    if band:
        query = urlencode({"tile": path, "y0": band[0], "y1": band[1]})
        highlight = f"/jobs/{quote(job_id, safe='')}/artifact/highlight?{query}"
    source_y = _coordinate(tile.get("source_y_offset"))
    return SpanCitation(
        job_id=job_id,
        url=record.url,
        markdown_sha256=document_digest,
        span=span,
        start_char=position,
        end_char=position + len(span),
        tile_index=index,
        page_number=index + 1 if manifest.get("browser_transport") == "pdfium" else None,
        tile_sha256=digest,
        source_y_offset=source_y if math.isfinite(source_y) else None,
        path=path,
        support=support,
        y0_px=start,
        y1_px=end,
        highlight=highlight,
    )
