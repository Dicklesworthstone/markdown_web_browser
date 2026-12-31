"""Grounded retrieval across owned captures using lexical and sqlite-vec ranks.

Every returned quote is an exact slice of the named Markdown revision. Vector
candidates additionally require a stored binding to that revision, section and
embedding space. Tile markers are hints; /cite remains the tile-verification gate.
"""

from __future__ import annotations

import asyncio
import bisect
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import hashlib
import re
import threading
from typing import Any, Literal, Sequence

from pydantic import BaseModel, Field, field_validator
from sqlmodel import col

from app.citations import (
    CitationError,
    _SourceEvidence,
    _source_evidence,
    _source_identity,
    shown_pattern,
    shown_places,
)
from app.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    EmbeddingSource,
    SectionEmbedding,
    _validate_finite_nonzero,
    iter_retrieval_embeddings,
)
from app.schemas import (
    ARTICLE_READ_MAX_SPANS,
    ArticleReadPage,
    ArticleReadRequest,
    ArticleReadSpan,
    FindMatch,
    FindRequest,
    FindResponse,
)
from app.store import (
    EmbeddingSectionLimitError,
    RunRecord,
    SearchPage,
    Store,
    _HitGroup,
    _SearchWindow,
    _closest_terms,
    _extract_sections_for_embedding,
)

MAX_MARKDOWN_BYTES = 4 * 1024 * 1024
MAX_INDEX_REBUILD_SECTIONS = 1024
RRF_OFFSET = 60


class IndexRebuildError(RuntimeError):
    """A safe, actionable failure for one canonical index rebuild."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class IndexRebuildSource:
    job_id: str
    url: str
    markdown_sha256: str
    sections: list[dict[str, Any]]


@dataclass(frozen=True)
class IndexWriteSource:
    """Capture identity and provider inputs for a single-job index write."""

    job_id: str
    started_at: datetime
    cache_path: str
    manifest_path: str
    markdown_sha256: str | None
    markdown_bytes: int
    sections: list[dict[str, Any]]


class _MarkdownTooLargeError(ValueError):
    """The bounded canonical reader exceeded its byte budget."""


class RetrievalRequest(BaseModel):
    query: str = Field(min_length=1, max_length=512)
    mode: Literal["lexical", "vector", "hybrid"] = "hybrid"
    model: str = Field(default=DEFAULT_EMBEDDING_MODEL, min_length=1, max_length=128)
    job_id: str | None = None
    crawl_id: str | None = Field(default=None, min_length=1, max_length=128)
    state: str | None = None
    tag: str | None = None
    url_contains: str | None = None
    limit: int = Field(default=25, ge=1, le=200)
    rank_window: int | None = Field(default=None, ge=200, le=2000)
    context_chars: int = Field(default=80, ge=0, le=400)
    distinct_revisions: bool = False

    @field_validator("query")
    @classmethod
    def nonempty_query(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Search query must contain text")
        return value


class RetrievalHit(BaseModel):
    job_id: str
    url: str
    state: str
    section_id: str
    quote: str
    markdown_sha256: str
    match_start: int
    match_end: int
    line_number: int
    tile_start: int | None = None
    tile_end: int | None = None
    score: float
    lexical_rank: int | None = None
    vector_rank: int | None = None
    lexical_score: float | None = None
    vector_similarity: float | None = None


class RetrievalResponse(BaseModel):
    query: str
    mode: Literal["lexical", "vector", "hybrid"]
    backend: Literal["sqlite-vec"] = "sqlite-vec"
    model: str | None = None
    dimension: int | None = None
    embedding_space: str | None = None
    matches: list[RetrievalHit] = Field(default_factory=list)
    returned: int = 0
    total_scanned: int = 0
    total_matched: int = 0
    unreadable: int = 0
    oversized: int = 0
    unindexed: int = 0
    stale: int = 0
    incompatible: int = 0
    partial: bool = False
    candidate_limit: int
    next_cursor: str | None = None
    rank_window_exhausted: bool = False
    warnings: list[str] = Field(default_factory=list)


@dataclass
class _Candidate:
    hit: RetrievalHit
    lexical_score: float | None
    similarity: float | None

    @property
    def identity(self) -> tuple[str, str, int]:
        return self.hit.job_id, self.hit.section_id, self.hit.match_start


def _read_markdown(store: Store, job_id: str, *, record: RunRecord | None = None) -> str:
    """Read at most one bounded source, using Store's artifact confinement."""
    path = (
        store._markdown_path_for_record(record)
        if record is not None
        else store._paths_for_job(job_id).markdown_path
    )
    with path.open("rb") as source:
        content = source.read(MAX_MARKDOWN_BYTES + 1)
    if len(content) > MAX_MARKDOWN_BYTES:
        raise _MarkdownTooLargeError(
            f"Markdown exceeds the {MAX_MARKDOWN_BYTES}-byte retrieval limit"
        )
    return content.decode("utf-8")


def read_index_source(
    store: Store,
    job_id: str,
    *,
    owner: str | None,
    sections: Sequence[str] | None,
) -> IndexWriteSource:
    """Authorize and bound the input before starting potentially remote work."""
    with store.session() as session:
        session.connection().exec_driver_sql("BEGIN")
        record = store._owned_index_record(session, job_id=job_id, owner=owner)
        digest = None
        markdown_bytes = 0
        if sections:
            if len(sections) > MAX_INDEX_REBUILD_SECTIONS:
                raise IndexRebuildError(
                    "source_too_large",
                    f"At most {MAX_INDEX_REBUILD_SECTIONS} sections may be indexed",
                    413,
                )
            specs = []
            remaining = MAX_MARKDOWN_BYTES
            for i, value in enumerate(sections):
                if len(value) > remaining or (size := len(value.encode("utf-8"))) > remaining:
                    raise IndexRebuildError(
                        "source_too_large",
                        f"Section input exceeds {MAX_MARKDOWN_BYTES} bytes",
                        413,
                    )
                remaining -= size
                if text := value.strip():
                    specs.append(
                        {
                            "section_id": f"{job_id}-{i}",
                            "tile_start": i,
                            "tile_end": i + 1,
                            "text": text,
                        }
                    )
        else:
            markdown = _read_markdown(store, job_id, record=record)
            encoded = markdown.encode("utf-8")
            markdown_bytes = len(encoded)
            digest = hashlib.sha256(encoded).hexdigest()
            specs = _rebuild_sections(markdown, job_id=job_id)
        return IndexWriteSource(
            job_id=record.id,
            started_at=record.started_at,
            cache_path=record.cache_path,
            manifest_path=record.manifest_path,
            markdown_sha256=digest,
            markdown_bytes=markdown_bytes,
            sections=specs,
        )


def _read_rebuild_markdown(store: Store, record: RunRecord) -> str:
    try:
        return _read_markdown(store, record.id, record=record)
    except _MarkdownTooLargeError as exc:
        raise IndexRebuildError(
            "source_too_large", "Canonical Markdown exceeds the 4 MiB rebuild limit", 413
        ) from exc
    except (OSError, UnicodeError, ValueError) as exc:
        raise IndexRebuildError(
            "source_unavailable", "Canonical Markdown is unavailable or is not valid UTF-8", 422
        ) from exc


def _rebuild_sections(markdown: str, *, job_id: str) -> list[dict[str, Any]]:
    try:
        return _extract_sections_for_embedding(
            markdown,
            job_id=job_id,
            max_sections=MAX_INDEX_REBUILD_SECTIONS,
        )
    except EmbeddingSectionLimitError as exc:
        raise IndexRebuildError(
            "source_too_large",
            f"Canonical Markdown exceeds the {MAX_INDEX_REBUILD_SECTIONS}-passage rebuild limit",
            413,
        ) from exc


def read_rebuild_source(
    store: Store,
    *,
    job_id: str,
    owner: str | None,
    crawl_id: str | None = None,
) -> IndexRebuildSource:
    """Authorize a completed capture before exposing bounded canonical provider input."""
    with store.session() as session:
        session.connection().exec_driver_sql("BEGIN")
        record = store._index_rebuild_record(
            session,
            job_id=job_id,
            owner=owner,
            crawl_id=crawl_id,
        )
        markdown = _read_rebuild_markdown(store, record)
        return IndexRebuildSource(
            job_id=record.id,
            url=record.url,
            markdown_sha256=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            sections=_rebuild_sections(markdown, job_id=record.id),
        )


def build_rebuild_embeddings(
    source: IndexRebuildSource | IndexWriteSource,
    *,
    model: str,
    vectors: Sequence[Sequence[float]],
    embedding_space: str,
) -> list[SectionEmbedding]:
    """Bind only canonical passages. Caller-supplied sections have no captured source."""
    if len(vectors) != len(source.sections):
        raise ValueError("Embedding provider returned an unexpected number of vectors")
    return [
        SectionEmbedding(
            section_id=spec["section_id"],
            tile_start=spec["tile_start"],
            tile_end=spec["tile_end"],
            vector=vector,
            model=model,
            dim=len(vector),
            source=EmbeddingSource(
                markdown_sha256=source.markdown_sha256,
                start_char=spec["start_char"],
                end_char=spec["end_char"],
                text_sha256=hashlib.sha256(spec["text"].encode("utf-8")).hexdigest(),
                embedding_space=embedding_space,
            )
            if source.markdown_sha256 is not None
            else None,
        )
        for spec, vector in zip(source.sections, vectors, strict=True)
    ]


def _tile_hint(
    evidence: _SourceEvidence, position: int, known_sources: set[tuple[int, str]] | None
) -> int | None:
    if not known_sources:
        return None
    index = bisect.bisect_right(evidence.regions, position, key=lambda region: region[0]) - 1
    identity = _source_identity(evidence.regions[index][2])
    return identity[0] if identity and identity in known_sources else None


def read_article_page(
    markdown: str,
    *,
    job_id: str,
    url: str,
    request: ArticleReadRequest,
    known_sources: set[tuple[int, str]],
) -> ArticleReadPage:
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    if request.markdown_sha256 is not None and request.markdown_sha256.lower() != digest:
        raise CitationError(
            409, "stale_capture", "Captured Markdown changed; restart the reading operation"
        )
    page = ArticleReadPage(
        job_id=job_id,
        url=url,
        start_char=request.start_char,
        max_chars=request.max_chars,
        source_chars=len(markdown),
        markdown_sha256=digest,
    )
    if request.start_char >= len(markdown):
        return page
    evidence = _source_evidence(markdown, known_sources=known_sources)
    first = bisect.bisect_right(
        evidence.visible, request.start_char, key=lambda interval: interval[1]
    )
    remaining = request.max_chars
    counted_until = request.start_char
    line_number = markdown.count("\n", 0, counted_until) + 1
    for index in range(first, len(evidence.visible)):
        left, right = evidence.visible[index]
        start = max(left, request.start_char)
        if remaining == 0 or len(page.spans) == ARTICLE_READ_MAX_SPANS:
            page.next_start_char = start
            break
        end = min(right, start + remaining)
        line_number += markdown.count("\n", counted_until, start)
        page.spans.append(
            ArticleReadSpan(
                quote=markdown[start:end],
                start_char=start,
                end_char=end,
                source_line=line_number,
                tile_index=_tile_hint(evidence, start, known_sources),
            )
        )
        counted_until = start
        remaining -= end - start
        if end < right:
            page.next_start_char = end
            break
    return page


def find_occurrences(
    markdown: str,
    *,
    job_id: str,
    url: str,
    request: FindRequest,
    known_sources: set[tuple[int, str]] | None = None,
) -> FindResponse:
    """Page through visible literal occurrences without retaining earlier or later matches."""
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    if request.markdown_sha256 is not None and request.markdown_sha256.lower() != digest:
        raise CitationError(
            409, "stale_capture", "Captured Markdown changed; restart the find operation"
        )
    result = FindResponse(
        job_id=job_id,
        url=url,
        query=request.query,
        case_sensitive=request.case_sensitive,
        start_char=request.start_char,
        markdown_sha256=digest,
    )
    if request.start_char >= len(markdown):
        return result
    evidence = _source_evidence(markdown, known_sources=known_sources)
    line_number = markdown.count("\n", 0, request.start_char) + 1
    counted_until = request.start_char
    for match, left, right in shown_places(
        markdown,
        request.query,
        evidence,
        start=request.start_char,
        ignore_case=not request.case_sensitive,
    ):
        start, end = match.span()
        if len(result.matches) == request.limit:
            result.next_start_char = start
            break
        context_start = max(left, start - request.context_chars)
        line_number += markdown.count("\n", counted_until, start)
        counted_until = start
        result.matches.append(
            FindMatch(
                quote=match[0],
                start_char=start,
                end_char=end,
                source_line=line_number,
                context=markdown[context_start : min(right, end + request.context_chars)],
                context_start=context_start,
                tile_index=_tile_hint(evidence, start, known_sources),
            )
        )
    return result


def _patterns(query: str) -> list[re.Pattern[str]]:
    phrases = re.findall(r'"([^"]+)"', query)
    terms = re.sub(r'"[^"]+"', " ", query).split() + phrases
    return [shown_pattern(term, ignore_case=True) for term in dict.fromkeys(terms) if term.strip()]


def _section_excerpt(
    markdown: str,
    section: dict[str, Any],
    regions: list[tuple[int, int]],
    patterns: list[re.Pattern[str]],
    context_chars: int,
) -> tuple[str, int, int, float | None] | None:
    start, end = int(section["start_char"]), int(section["end_char"])
    first_region = bisect.bisect_right(regions, start, key=lambda item: item[1])
    pieces: list[tuple[int, int]] = []
    for index in range(first_region, len(regions)):
        left, right = regions[index]
        if left >= end:
            break
        pieces.append((max(start, left), min(end, right)))
    if not pieces:
        return None
    found: set[int] = set()
    best: tuple[tuple[int, int], int, int] | None = None
    occurrences = 0
    fallback: tuple[int, int] | None = None
    for left, right in pieces:
        text = markdown[left:right]
        # Prefer body text for a semantic hit, while still allowing heading-only
        # sections. These are literal source characters, not a generated summary.
        for line in re.finditer(r"[^\r\n]+", text):
            content = line[0]
            if not content.strip():
                continue
            candidate = (left + line.start(), left + line.end())
            if fallback is None or (
                markdown[fallback[0] : fallback[1]].lstrip().startswith("#")
                and not content.lstrip().startswith("#")
            ):
                fallback = candidate
            line_terms: set[int] = set()
            line_count = 0
            for index, pattern in enumerate(patterns):
                for _match in pattern.finditer(content):
                    found.add(index)
                    line_terms.add(index)
                    occurrences += 1
                    line_count += 1
            if line_count:
                key = (len(line_terms), line_count)
                if best is None or key > best[0]:
                    best = (key, *candidate)
    if fallback is None:
        return None
    lexical_score = None
    if best is not None and len(found) == len(patterns):
        # Terms that stand together in one line count more than terms spread over the section.
        lexical_score = round(best[0][0] + occurrences / max(1, end - start), 9)
    if best is not None:
        _, left, right = best
        first, last = _closest_terms(markdown[left:right], patterns)
        quote_start = max(left, left + first.start() - context_chars)
        # Keep an exact bounded slice even for a very long matched line.
        quote_end = min(right, left + last + context_chars, quote_start + 1024)
    else:
        left, right = fallback
        quote_start = left
        quote_end = min(right, left + max(80, 2 * context_chars))
    while quote_start < quote_end and markdown[quote_start].isspace():
        quote_start += 1
    while quote_end > quote_start and markdown[quote_end - 1].isspace():
        quote_end -= 1
    if quote_start == quote_end:
        return None
    return markdown[quote_start:quote_end], quote_start, quote_end, lexical_score


def _retrieve(
    store: Store,
    request: RetrievalRequest,
    owner: str | None,
    query_vector: Sequence[float] | None,
    embedding_space: str | None,
    cancelled: threading.Event,
    page: SearchPage | None = None,
) -> RetrievalResponse:
    from app.source_index import SourceRepairs, read_source

    vector_mode = request.mode != "lexical"
    if vector_mode:
        if (
            query_vector is None
            or not embedding_space
            or not re.fullmatch(r"[a-f0-9]{64}", embedding_space)
        ):
            raise ValueError(
                "Vector retrieval requires a query vector and embedding-space fingerprint"
            )
        query_vector = _validate_finite_nonzero(query_vector)
    patterns = _patterns(request.query)
    # RRF operates on explicitly bounded ranked windows. This bounds retained
    # quotes independently of corpus size; the corpus scan itself is complete.
    # This budget must stay fixed on every page. Expanding the RRF windows
    # with the offset could promote later hits ahead of already emitted ones.
    window = request.rank_window or max(100, request.limit * 4)
    response = RetrievalResponse(
        query=request.query,
        mode=request.mode,
        candidate_limit=window,
        model=request.model if vector_mode else None,
        dimension=len(query_vector) if vector_mode and query_vector is not None else None,
        embedding_space=embedding_space if vector_mode else None,
    )
    lexical = _SearchWindow[_Candidate](window + 1)
    vectors = _SearchWindow[_Candidate](window + 1)
    repairs = SourceRepairs()
    if page is not None:
        page.observe(embedding_space, response.dimension, window)
    with store.session() as session:
        session.connection().exec_driver_sql("BEGIN")
        statement = (
            store._search_run_statement(
                session,
                owner=owner,
                job_id=request.job_id,
                crawl_id=request.crawl_id,
                state=request.state,
                url_contains=request.url_contains,
                tag=request.tag,
            )
            .order_by(col(RunRecord.id))
            .execution_options(yield_per=128)
        )
        for run in session.exec(statement):
            if cancelled.is_set():
                break
            response.total_scanned += 1
            if page is not None:
                page.observe(run.id, run.url, run.status)
            try:
                source = read_source(
                    store,
                    session,
                    run,
                    query=request.query,
                    allow_skip=request.mode == "lexical",
                )
            except UnicodeError:
                response.unreadable += 1
                continue
            except ValueError:
                response.unreadable += 1
                response.oversized += 1
                continue
            except (OSError, KeyError):
                response.unreadable += 1
                continue
            digest = source.markdown_sha256
            if page is not None:
                page.observe(digest)
            if source.markdown is None:
                continue
            markdown = source.markdown
            evidence = source.evidence
            assert evidence is not None
            sections = source.sections
            if sections is None:
                sections = _extract_sections_for_embedding(
                    markdown, job_id=run.id, evidence=evidence
                )
            repairs.add(run, source)
            by_id = {str(section["section_id"]): section for section in sections}
            regions = evidence.visible
            newlines = [match.start() for match in re.finditer("\n", markdown)]
            scores: dict[str, float] = {}
            unindexed = stale = incompatible = False
            if vector_mode:
                assert query_vector is not None
                missing_sections = set(by_id)
                for row in iter_retrieval_embeddings(
                    session=session,
                    run_id=run.id,
                    query_vector=query_vector,
                ):
                    if cancelled.is_set():
                        break
                    if row["markdown_sha256"] is None:
                        unindexed = True
                        continue
                    missing_sections.discard(str(row["section_id"]))
                    if (
                        row["model"] != request.model
                        or row["dim"] != len(query_vector)
                        or row["embedding_space"] != embedding_space
                    ):
                        incompatible = True
                        continue
                    section = by_id.get(str(row["section_id"]))
                    if (
                        row["markdown_sha256"] != digest
                        or section is None
                        or row["start_char"] != section["start_char"]
                        or row["end_char"] != section["end_char"]
                        or row["text_sha256"]
                        != hashlib.sha256(section["text"].encode("utf-8")).hexdigest()
                    ):
                        stale = True
                        continue
                    scores[str(row["section_id"])] = round(1.0 - float(row["distance"]), 6)
                # A historical partial index may still have valid rows for
                # some sections. Report any missing canonical section.
                response.unindexed += int(bool(sections) and (unindexed or bool(missing_sections)))
                response.stale += int(stale)
                response.incompatible += int(incompatible)
                if page is not None:
                    # Scores are rounded exactly as in ranking. A reindex or
                    # query-vector change that reorders hits invalidates a page.
                    page.observe(scores, unindexed or bool(missing_sections), stale, incompatible)
            for section in sections:
                if cancelled.is_set():
                    break
                excerpt = _section_excerpt(
                    markdown,
                    section,
                    regions,
                    patterns,
                    request.context_chars,
                )
                if excerpt is None:
                    continue
                quote, start, end, lexical_score = excerpt
                similarity = scores.get(str(section["section_id"]))
                eligible_lexical = request.mode != "vector" and lexical_score is not None
                eligible_vector = vector_mode and similarity is not None
                if not eligible_lexical and not eligible_vector:
                    continue
                response.total_matched += 1
                hit = RetrievalHit(
                    job_id=run.id,
                    url=run.url,
                    state=run.status,
                    section_id=str(section["section_id"]),
                    quote=quote,
                    markdown_sha256=digest,
                    match_start=start,
                    match_end=end,
                    line_number=bisect.bisect_left(newlines, start) + 1,
                    tile_start=section["tile_start"],
                    tile_end=section["tile_end"],
                    score=0.0,
                    lexical_score=lexical_score,
                    vector_similarity=similarity,
                )
                candidate = _Candidate(hit, lexical_score, similarity)
                group = (
                    run.url if request.distinct_revisions else run.id,
                    digest if request.distinct_revisions else "",
                    hit.section_id,
                    start,
                )
                incomplete = int(request.distinct_revisions and run.status != "DONE")
                if eligible_lexical:
                    assert lexical_score is not None
                    lexical.offer(
                        group, (-lexical_score, incomplete, *candidate.identity), candidate
                    )
                if eligible_vector:
                    assert similarity is not None
                    vectors.offer(group, (-similarity, incomplete, *candidate.identity), candidate)
    repairs.publish(store, cancelled=cancelled)
    merged: dict[_HitGroup, RetrievalHit] = {}
    # Identical Markdown has identical lexical evidence. If only one copy has
    # a compatible vector, return that concrete job with its verified binding.
    for ranking, kind in ((vectors, "vector"), (lexical, "lexical")):
        for rank, (_, group, candidate) in enumerate(ranking.entries[:window], start=1):
            hit = merged.setdefault(group, candidate.hit)
            if kind == "lexical":
                hit.lexical_rank = rank
            else:
                hit.vector_rank = rank
            if request.mode == "hybrid":
                hit.score += 1.0 / (RRF_OFFSET + rank)
            elif kind == "lexical":
                hit.score = float(candidate.lexical_score or 0.0)
            else:
                hit.score = float(candidate.similarity or 0.0)
    offset = page.offset if page is not None else 0
    end = offset + request.limit
    response.matches = sorted(
        merged.values(),
        key=lambda hit: (-hit.score, hit.job_id, hit.section_id, hit.match_start),
    )[offset:end]
    response.returned = len(response.matches)
    if page is not None:
        page.observe(response.unreadable, response.oversized)
        response.next_cursor = page.finish(returned=response.returned, has_more=len(merged) > end)
        response.rank_window_exhausted = response.next_cursor is None and (
            len(lexical.entries) > window or len(vectors.entries) > window
        )
    response.partial = bool(
        response.unreadable or response.unindexed or response.stale or response.incompatible
    )
    if response.unreadable:
        response.warnings.append("Some scoped captures could not be read within the source limit.")
    if response.unindexed:
        response.warnings.append(
            "Some captures lack source-bound embeddings; reindex through embeddings/store."
        )
    if response.stale:
        response.warnings.append("Some embedding bindings are stale; reindex those captures.")
    if response.incompatible:
        response.warnings.append(
            "Some captures use a different embedding model, dimension or space."
        )
    return response


async def retrieve(
    store: Store,
    request: RetrievalRequest,
    *,
    owner: str | None,
    query_vector: Sequence[float] | None = None,
    embedding_space: str | None = None,
    page: SearchPage | None = None,
) -> RetrievalResponse:
    """Keep the Store permits until every cancelled scan has actually stopped."""
    async with store._search_slots:
        cancelled = threading.Event()
        worker = asyncio.create_task(
            store._run_file_io(
                partial(
                    _retrieve, store, request, owner, query_vector, embedding_space, cancelled, page
                )
            )
        )
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            worker.cancel()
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
