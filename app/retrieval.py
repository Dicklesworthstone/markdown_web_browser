"""Grounded retrieval across owned captures using lexical and sqlite-vec ranks.

Every returned quote is an exact slice of the named Markdown revision. Vector
candidates additionally require a stored binding to that revision, section and
embedding space. Tile markers are hints; /cite remains the tile-verification gate.
"""

from __future__ import annotations

import asyncio
import bisect
from dataclasses import dataclass
from functools import partial
import hashlib
import re
import threading
from typing import Any, Literal, Sequence

from pydantic import BaseModel, Field, field_validator
from sqlmodel import col

from app.citations import _LINK_DESTINATION, _citation_regions
from app.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    _validate_finite_nonzero,
    iter_retrieval_embeddings,
)
from app.store import RunRecord, Store, _extract_sections_for_embedding

MAX_MARKDOWN_BYTES = 4 * 1024 * 1024
RRF_OFFSET = 60


class RetrievalRequest(BaseModel):
    query: str = Field(min_length=1, max_length=512)
    mode: Literal["lexical", "vector", "hybrid"] = "hybrid"
    model: str = Field(default=DEFAULT_EMBEDDING_MODEL, min_length=1, max_length=128)
    job_id: str | None = None
    state: str | None = None
    tag: str | None = None
    url_contains: str | None = None
    limit: int = Field(default=25, ge=1, le=200)
    context_chars: int = Field(default=80, ge=0, le=400)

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
    paths = store._paths_for_record(record) if record is not None else store._paths_for_job(job_id)
    path = paths.markdown_path
    with path.open("rb") as source:
        content = source.read(MAX_MARKDOWN_BYTES + 1)
    if len(content) > MAX_MARKDOWN_BYTES:
        raise ValueError(f"Markdown exceeds the {MAX_MARKDOWN_BYTES}-byte retrieval limit")
    return content.decode("utf-8")


def read_index_source(store: Store, job_id: str) -> tuple[str, list[dict[str, Any]]]:
    """Read the canonical index input off-loop before generating any vectors."""
    markdown = _read_markdown(store, job_id)
    return (
        hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        _extract_sections_for_embedding(markdown, job_id=job_id),
    )


def _patterns(query: str) -> list[re.Pattern[str]]:
    phrases = re.findall(r'"([^"]+)"', query)
    terms = re.sub(r'"[^"]+"', " ", query).split() + phrases
    return [
        re.compile(re.escape(term), re.IGNORECASE)
        for term in dict.fromkeys(terms) if term.strip()
    ]


def _visible_regions(markdown: str) -> list[tuple[int, int]]:
    """Exclude metadata and generated link targets while retaining literal code."""
    regions, code = _citation_regions(markdown)
    hidden = [
        (match.start(1), match.end(1))
        for match in _LINK_DESTINATION.finditer(markdown)
        if not (
            (index := bisect.bisect_right(code, match.start(), key=lambda item: item[0]))
            and code[index - 1][0] <= match.start() < code[index - 1][1]
        )
    ]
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
    return result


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
    best: tuple[tuple[int, int], int, int, int, int] | None = None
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
                markdown[fallback[0]:fallback[1]].lstrip().startswith("#")
                and not content.lstrip().startswith("#")
            ):
                fallback = candidate
            line_terms: set[int] = set()
            line_count, first, last = 0, len(content), 0
            for index, pattern in enumerate(patterns):
                for match in pattern.finditer(content):
                    found.add(index)
                    line_terms.add(index)
                    occurrences += 1
                    line_count += 1
                    first = min(first, match.start())
                    last = max(last, match.end())
            if line_count:
                key = (len(line_terms), line_count)
                if best is None or key > best[0]:
                    best = (key, candidate[0], candidate[1], first, last)
    if fallback is None:
        return None
    lexical_score = None
    if patterns and len(found) == len(patterns):
        lexical_score = round(len(patterns) + occurrences / max(1, end - start), 9)
    if best is not None:
        _, left, right, first, last = best
        quote_start = max(left, left + first - context_chars)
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


def _retain(
    ranked: list[tuple[tuple[float, str, str, int], _Candidate]],
    candidate: _Candidate,
    score: float,
    limit: int,
) -> None:
    key = (-score, *candidate.identity)
    entry = (key, candidate)
    if len(ranked) < limit:
        bisect.insort(ranked, entry, key=lambda item: item[0])
    elif key < ranked[-1][0]:
        bisect.insort(ranked, entry, key=lambda item: item[0])
        ranked.pop()


def _retrieve(
    store: Store,
    request: RetrievalRequest,
    owner: str | None,
    query_vector: Sequence[float] | None,
    embedding_space: str | None,
    cancelled: threading.Event,
) -> RetrievalResponse:
    vector_mode = request.mode != "lexical"
    if vector_mode:
        if query_vector is None or not embedding_space or not re.fullmatch(
            r"[a-f0-9]{64}", embedding_space
        ):
            raise ValueError("Vector retrieval requires a query vector and embedding-space fingerprint")
        query_vector = _validate_finite_nonzero(query_vector)
    patterns = _patterns(request.query)
    # RRF operates on explicitly bounded ranked windows. This bounds retained
    # quotes independently of corpus size; the corpus scan itself is complete.
    window = max(100, request.limit * 4)
    response = RetrievalResponse(
        query=request.query, mode=request.mode, candidate_limit=window,
        model=request.model if vector_mode else None,
        dimension=len(query_vector) if vector_mode and query_vector is not None else None,
        embedding_space=embedding_space if vector_mode else None,
    )
    lexical: list[tuple[tuple[float, str, str, int], _Candidate]] = []
    vectors: list[tuple[tuple[float, str, str, int], _Candidate]] = []
    statement = store._run_listing_statement(
        state=request.state, profile_id=None, owner=owner, enforce_owner=True,
        url_contains=request.url_contains, cache_hit=None, tag=request.tag,
    )
    if request.job_id is not None:
        statement = statement.where(col(RunRecord.id) == request.job_id)
    statement = statement.order_by(col(RunRecord.id)).execution_options(yield_per=128)
    with store.session() as session:
        session.connection().exec_driver_sql("BEGIN")
        for run in session.exec(statement):
            if cancelled.is_set():
                break
            response.total_scanned += 1
            try:
                markdown = _read_markdown(store, run.id, record=run)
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
            digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
            sections = _extract_sections_for_embedding(markdown, job_id=run.id)
            by_id = {str(section["section_id"]): section for section in sections}
            regions = _visible_regions(markdown)
            newlines = [match.start() for match in re.finditer("\n", markdown)]
            scores: dict[str, float] = {}
            unindexed = stale = incompatible = False
            if vector_mode:
                assert query_vector is not None
                saw_bound = False
                for row in iter_retrieval_embeddings(
                    session=session, run_id=run.id, query_vector=query_vector,
                ):
                    if cancelled.is_set():
                        break
                    if row["markdown_sha256"] is None:
                        unindexed = True
                        continue
                    saw_bound = True
                    if (
                        row["model"] != request.model or row["dim"] != len(query_vector)
                        or row["embedding_space"] != embedding_space
                    ):
                        incompatible = True
                        continue
                    section = by_id.get(str(row["section_id"]))
                    if (
                        row["markdown_sha256"] != digest or section is None
                        or row["start_char"] != section["start_char"]
                        or row["end_char"] != section["end_char"]
                        or row["text_sha256"] != hashlib.sha256(
                            section["text"].encode("utf-8")
                        ).hexdigest()
                    ):
                        stale = True
                        continue
                    scores[str(row["section_id"])] = round(1.0 - float(row["distance"]), 6)
                response.unindexed += int(unindexed or not saw_bound)
                response.stale += int(stale)
                response.incompatible += int(incompatible)
            for section in sections:
                if cancelled.is_set():
                    break
                excerpt = _section_excerpt(
                    markdown, section, regions, patterns, request.context_chars,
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
                    job_id=run.id, url=run.url, state=run.status,
                    section_id=str(section["section_id"]), quote=quote,
                    markdown_sha256=digest, match_start=start, match_end=end,
                    line_number=bisect.bisect_left(newlines, start) + 1,
                    tile_start=section["tile_start"], tile_end=section["tile_end"], score=0.0,
                    lexical_score=lexical_score, vector_similarity=similarity,
                )
                candidate = _Candidate(hit, lexical_score, similarity)
                if eligible_lexical:
                    assert lexical_score is not None
                    _retain(lexical, candidate, lexical_score, window)
                if eligible_vector:
                    assert similarity is not None
                    _retain(vectors, candidate, similarity, window)
    merged: dict[tuple[str, str, int], RetrievalHit] = {}
    for ranking, kind in ((lexical, "lexical"), (vectors, "vector")):
        for rank, (_, candidate) in enumerate(ranking, start=1):
            hit = merged.setdefault(candidate.identity, candidate.hit)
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
    response.matches = sorted(
        merged.values(),
        key=lambda hit: (-hit.score, hit.job_id, hit.section_id, hit.match_start),
    )[:request.limit]
    response.returned = len(response.matches)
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
        response.warnings.append("Some captures use a different embedding model, dimension or space.")
    return response


async def retrieve(
    store: Store,
    request: RetrievalRequest,
    *,
    owner: str | None,
    query_vector: Sequence[float] | None = None,
    embedding_space: str | None = None,
) -> RetrievalResponse:
    """Keep the Store IO permit until every cancelled scan has actually stopped."""
    cancelled = threading.Event()
    worker = asyncio.create_task(store._run_file_io(
        partial(_retrieve, store, request, owner, query_vector, embedding_space, cancelled)
    ))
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
