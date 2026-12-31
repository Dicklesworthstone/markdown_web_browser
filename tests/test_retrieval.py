"""Cross-capture retrieval with independently checked ranks, scope and provenance."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import math
from pathlib import Path
import re
import threading
from types import SimpleNamespace
from typing import Iterator

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event
from sqlmodel import select

from app.auth import ResourceOwner, queued_owner
from app.crawl_store import CrawlNotFoundError, CrawlStore, PersistedPage
from app.embedders import get_embedder
from app.embeddings import EMBEDDING_DIM, EmbeddingSource, SectionEmbedding, embedding_space_id
import app.retrieval as retrieval
from app.retrieval import RetrievalRequest, retrieve
from app.store import (
    EMBEDDING_PASSAGE_MAX_BYTES,
    RunRecord,
    StorageConfig,
    Store,
    _extract_sections_for_embedding,
)
from tests.test_agent_surfaces import _publish_source_fixture


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    instance = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    try:
        yield instance
    finally:
        instance.engine.dispose()


def _vector(x: float, y: float = 0.0, *, dim: int = EMBEDDING_DIM) -> list[float]:
    return [x, y] + [0.0] * (dim - 2)


def _space(*, dim: int = EMBEDDING_DIM) -> str:
    return embedding_space_id("hash-bucket-v1", get_embedder(), dim=dim)


def _capture(
    store: Store,
    job_id: str,
    markdown: str,
    *,
    owner: str | None = None,
    tags: list[str] | None = None,
    state: str = "DONE",
    index: bool = False,
    url: str | None = None,
) -> None:
    paths = store.allocate_run(
        job_id=job_id,
        url=url or f"https://example.com/{job_id}",
        started_at=datetime.now(timezone.utc),
        owner=owner,
        tags=tags,
    )
    paths.markdown_path.write_text(markdown, encoding="utf-8", newline="")
    with store.session() as session:
        record = session.get(RunRecord, job_id)
        assert record is not None
        record.status = state
        session.add(record)
        if record.owner_key is not None and session.get(ResourceOwner, f"job:{job_id}") is None:
            session.add(ResourceOwner(resource=f"job:{job_id}", owner_key=record.owner_key))
        session.commit()
    if index:
        store.index_markdown(job_id=job_id, markdown=markdown)


def _bind(store: Store, job_id: str, vector: list[float]) -> list[SectionEmbedding]:
    markdown = store.read_markdown(job_id)
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    sections = [
        SectionEmbedding(
            section_id=section["section_id"],
            tile_start=section["tile_start"],
            tile_end=section["tile_end"],
            vector=vector,
            model="hash-bucket-v1",
            dim=len(vector),
            source=EmbeddingSource(
                digest,
                section["start_char"],
                section["end_char"],
                hashlib.sha256(section["text"].encode("utf-8")).hexdigest(),
                _space(dim=len(vector)),
            ),
        )
        for section in _extract_sections_for_embedding(markdown, job_id=job_id)
    ]
    store.upsert_embeddings(run_id=job_id, sections=sections)
    return sections


def _ready_for_rebuild(
    store: Store,
    job_ids: list[str],
    *,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> None:
    """Complete fixture timestamps and the same grants admitted jobs receive."""
    from app.auth import ResourceOwner

    with store.session() as session:
        for job_id in job_ids:
            run = session.get(RunRecord, job_id)
            assert run is not None
            if started_at is not None:
                run.started_at = started_at
            if run.status == "DONE":
                run.finished_at = finished_at or datetime.now(timezone.utc)
            session.add(run)
            if run.owner_key is not None:
                grant = session.get(ResourceOwner, f"job:{job_id}")
                if grant is None:
                    grant = ResourceOwner(resource=f"job:{job_id}", owner_key=run.owner_key)
                grant.owner_key = run.owner_key
                session.add(grant)
        session.commit()


def _saved_index(store: Store, job_id: str) -> tuple:
    with store.session() as session:
        tables = tuple(
            tuple(
                tuple(row)
                for row in session.connection()
                .exec_driver_sql(
                    f"SELECT * FROM {table} WHERE run_id = ? ORDER BY section_id",
                    (job_id,),
                )
                .all()
            )
            for table in (
                "section_embeddings",
                "section_embedding_meta",
                "section_embedding_sources",
            )
        )
        run = session.get(RunRecord, job_id)
        assert run is not None
        return (*tables, (run.embedding_model, run.embedding_dim))


async def _search(
    store: Store,
    query: str,
    *,
    mode: str = "hybrid",
    owner: str | None = None,
    vector: list[float] | None = None,
    space: str | None = None,
    **filters,
):
    request = RetrievalRequest.model_validate({"query": query, "mode": mode, **filters})
    if mode == "lexical":
        return await retrieve(store, request, owner=owner)
    actual = vector if vector is not None else get_embedder().embed(query)
    return await retrieve(
        store,
        request,
        owner=owner,
        query_vector=actual,
        embedding_space=space if space is not None else _space(dim=len(actual)),
    )


@pytest.mark.asyncio
async def test_real_local_backend_finds_paraphrase_and_returns_exact_revision(store: Store) -> None:
    pricing = (
        "# Pricing and billing\n"
        "Monthly subscription cost, invoice billing and enterprise quota tiers.\n"
    )
    _capture(store, "pricing", pricing, index=True)
    _capture(
        store,
        "browser",
        "# Browser rendering\nPlaywright screenshots freeze CSS animations and lazy images.\n",
        index=True,
    )
    query = "tariff fee payment plan"
    lexical = await _search(store, query, mode="lexical")
    assert lexical.matches == []
    for mode in ("vector", "hybrid"):
        result = await _search(store, query, mode=mode, limit=1)
        assert not result.partial
        assert result.backend == "sqlite-vec"
        hit = result.matches[0]
        assert hit.job_id == "pricing"
        assert hit.vector_rank == 1 and hit.lexical_rank is None
        assert hit.quote == pricing[hit.match_start : hit.match_end]
        assert hit.markdown_sha256 == hashlib.sha256(pricing.encode()).hexdigest()
        assert "subscription" in hit.quote


@pytest.mark.asyncio
async def test_rrf_combines_independently_known_lexical_and_vector_ranks(store: Store) -> None:
    _capture(store, "a", "# A\nneedle needle needle\n")
    _capture(store, "b", "# B\nneedle " + "long background " * 20 + "\n")
    _capture(store, "c", "# C\nunrelated words\n")
    _bind(store, "a", _vector(0.2, math.sqrt(0.96)))
    _bind(store, "b", _vector(1))
    _bind(store, "c", _vector(0.9, math.sqrt(0.19)))
    result = await _search(store, "needle", vector=_vector(1))
    assert [hit.job_id for hit in result.matches] == ["b", "a", "c"]
    first = result.matches[0]
    assert (first.lexical_rank, first.vector_rank) == (2, 1)
    assert first.score == pytest.approx(1 / 62 + 1 / 61)
    assert result.matches[1].score == pytest.approx(1 / 61 + 1 / 63)
    assert result.matches[2].score == pytest.approx(1 / 62)
    repeated = await _search(store, "needle", vector=_vector(1))
    assert result == repeated


@pytest.mark.asyncio
async def test_lexical_rank_prefers_terms_that_stand_in_one_line(store: Store) -> None:
    _capture(store, "a-spread", "# Moon\ntide\n\nmoon tide\n\nheight\n")
    _capture(
        store,
        "b-together",
        "# Coast\nA tide table lists every day. "
        + "On many other things we agree. " * 60
        + "The height of the tide depends on the moon.\n",
    )
    result = await _search(store, "height tide moon", mode="lexical")
    assert [hit.job_id for hit in result.matches] == ["b-together", "a-spread"]
    # The quote is limited, so it has to begin where the terms stand together.
    assert result.matches[0].quote.endswith("The height of the tide depends on the moon.")


@pytest.mark.asyncio
async def test_owner_and_filters_apply_before_ranking_and_file_reads(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for job, owner, tags, state in (
        ("a-foreign", "bob", ["docs"], "DONE"),
        ("alice", "alice", ["docs"], "DONE"),
        ("wrong-tag", "alice", ["other"], "DONE"),
        ("wrong-state", "alice", ["docs"], "FAILED"),
        ("anonymous", None, ["docs"], "DONE"),
    ):
        _capture(store, job, "# Guide\nneedle\n", owner=owner, tags=tags, state=state)
        _bind(store, job, _vector(1))
    seen: list[str] = []
    original = retrieval._read_markdown

    def observe(active_store: Store, job_id: str, **kwargs) -> str:
        seen.append(job_id)
        return original(active_store, job_id, **kwargs)

    monkeypatch.setattr(retrieval, "_read_markdown", observe)
    with queued_owner("alice"):
        result = await _search(
            store,
            "needle",
            owner="bob",
            vector=_vector(1),
            tag="docs",
            state="DONE",
            url_contains="/alice",
            limit=1,
        )
        hidden = await _search(
            store,
            "needle",
            owner="bob",
            vector=_vector(1),
            job_id="a-foreign",
        )
    assert [hit.job_id for hit in result.matches] == ["alice"]
    assert result.total_scanned == 1
    assert hidden.total_scanned == 0
    assert seen and set(seen) == {"alice"}
    anonymous = await _search(store, "needle", vector=_vector(1))
    assert {hit.job_id for hit in anonymous.matches} == {"anonymous"}


@pytest.mark.asyncio
async def test_scan_has_no_500_capture_cutoff_and_ties_are_stable(store: Store) -> None:
    for index in range(505):
        _capture(store, f"run-{index:03d}", "# Empty\nordinary text\n")
    _capture(store, "zz-first", "# Answer\nneedle\n")
    _capture(store, "zz-second", "# Answer\nneedle\n")
    result = await _search(store, "needle", mode="lexical", limit=1)
    assert result.total_scanned == 507
    assert result.total_matched == 2
    assert [hit.job_id for hit in result.matches] == ["zz-first"]
    assert result.model is None and result.dimension is None
    assert result.candidate_limit == 100


@pytest.mark.asyncio
async def test_stale_vectors_never_attach_to_new_source_and_reindex_restores_them(
    store: Store,
) -> None:
    _capture(store, "edited", "# Topic\nold fact\n", index=True)
    current = "# Topic\nnew fact\n"
    store._paths_for_job("edited").markdown_path.write_text(current, encoding="utf-8")
    stale = await _search(store, "new fact", mode="vector")
    assert stale.matches == []
    assert stale.stale == 1 and stale.partial
    hybrid = await _search(store, "new fact")
    assert hybrid.matches[0].quote in current
    assert hybrid.matches[0].vector_rank is None
    assert hybrid.partial
    store.index_markdown(job_id="edited", markdown=current)
    fixed = await _search(store, "new fact", mode="vector")
    assert not fixed.partial and fixed.matches[0].job_id == "edited"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["start_char", "end_char", "text_sha256"])
async def test_changed_section_binding_is_rejected(store: Store, field: str) -> None:
    _capture(store, "bound", "# Topic\nneedle\n")
    _bind(store, "bound", _vector(1))
    value = "0" * 64 if field == "text_sha256" else 999
    with store.session() as session:
        session.connection().exec_driver_sql(
            f"UPDATE section_embedding_sources SET {field} = :value WHERE run_id = :id",
            {"value": value, "id": "bound"},
        )
        session.commit()
    result = await _search(store, "needle", vector=_vector(1), mode="vector")
    assert result.matches == [] and result.stale == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("difference", ["model", "dimension", "provider_model"])
async def test_incompatible_spaces_are_reported_and_never_ranked(
    store: Store, difference: str
) -> None:
    _capture(store, "bound", "# Topic\nneedle\n")
    _bind(store, "bound", _vector(1))
    model = "sentence-transformers" if difference == "model" else "hash-bucket-v1"
    vector = _vector(1, dim=384) if difference == "dimension" else None
    space = (
        embedding_space_id(
            "hash-bucket-v1",
            SimpleNamespace(model="replacement-model"),
            dim=EMBEDDING_DIM,
        )
        if difference == "provider_model"
        else None
    )
    result = await _search(store, "needle", mode="vector", model=model, vector=vector, space=space)
    assert result.matches == [] and result.incompatible == 1 and result.partial


@pytest.mark.asyncio
async def test_legacy_unbound_vectors_are_explicit_and_lexical_needs_no_model(store: Store) -> None:
    _capture(store, "legacy", "# Topic\nneedle\n")
    store.upsert_embeddings(
        run_id="legacy",
        sections=[SectionEmbedding("topic", 0, 0, _vector(1))],
    )
    result = await _search(store, "needle", vector=_vector(1))
    assert result.unindexed == 1 and result.partial
    assert result.matches[0].vector_rank is None
    lexical = await _search(store, "needle", mode="lexical", model="unavailable-model")
    assert not lexical.partial and lexical.returned == 1


@pytest.mark.asyncio
async def test_excerpts_preserve_unicode_crlf_offsets_and_skip_generated_metadata(
    store: Store,
) -> None:
    markdown = (
        "<!-- source: tile_0000, sha256=" + "a" * 64 + " -->\r\n"
        "# Café\r\nThe café serves tea.\r\n"
        "<!-- secretmetadata -->\r\n"
        "[visible](https://example.com/secrettarget)\r\n"
        "~~~md\r\n<!-- literalcode -->\r\n~~~\r\n"
        "## Links Appendix\r\n<!-- links-appendix: generated -->\r\n"
        "secretappendix\r\n"
    )
    _capture(store, "unicode", markdown)
    result = await _search(store, "café", mode="lexical", context_chars=0)
    hit = result.matches[0]
    assert hit.quote == markdown[hit.match_start : hit.match_end]
    assert hit.markdown_sha256 == hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    assert hit.line_number == markdown.count("\n", 0, hit.match_start) + 1
    for query in ("secretmetadata", "secrettarget", "secretappendix"):
        assert (await _search(store, query, mode="lexical")).matches == []
    code = await _search(store, "literalcode", mode="lexical", context_chars=0)
    assert code.matches[0].quote == "literalcode"


@pytest.mark.asyncio
async def test_search_excludes_parsed_link_metadata_but_keeps_labels_and_code(store: Store) -> None:
    markdown = (
        "# Café 🌍\r\n"
        "[Visible label](https://example.org/(group)/hiddenfact)\r\n"
        '[More text](https://example.org "a (nested) hiddentitle")\r\n'
        "[Reference label][ref]\r\n\r\n"
        "[ref]: https://example.org/hiddenreference\r\n\r\n"
        "~~~~markdown\r\n[Literal label](https://example.org/(group)/codefact)\r\n~~~~\r\n"
    )
    _capture(store, "links", markdown)
    for query in ("hiddenfact", "hiddentitle", "hiddenreference"):
        result = await _search(store, query, mode="lexical", context_chars=0)
        assert result.matches == [], query
    for query in ("Visible label", "Reference label", "codefact"):
        result = await _search(store, f'"{query}"', mode="lexical", context_chars=0)
        hit = result.matches[0]
        assert hit.quote == query
        assert markdown[hit.match_start : hit.match_end] == query


@pytest.mark.asyncio
async def test_input_bounds_and_invalid_utf8_are_explicit(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture(store, "large", "x" * 129)
    _capture(store, "invalid", "# Placeholder\n")
    store._paths_for_job("invalid").markdown_path.write_bytes(b"\xff")
    monkeypatch.setattr(retrieval, "MAX_MARKDOWN_BYTES", 128)
    result = await _search(store, "x", mode="lexical")
    assert result.matches == []
    assert result.unreadable == 2 and result.oversized == 1 and result.partial


def test_source_binding_rolls_back_with_failed_vector_write(store: Store) -> None:
    _capture(store, "atomic", "# Topic\nneedle\n")
    original = _bind(store, "atomic", _vector(1))
    assert original[0].source is not None
    altered = replace(
        original[0],
        vector=_vector(0, 1),
        source=replace(original[0].source, text_sha256="0" * 64),
    )

    def fail_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO section_embeddings "):
            raise RuntimeError("injected vector persistence failure")

    event.listen(store.engine, "before_cursor_execute", fail_insert)
    try:
        with pytest.raises(RuntimeError, match="injected vector"):
            store.upsert_embeddings(run_id="atomic", sections=[altered])
    finally:
        event.remove(store.engine, "before_cursor_execute", fail_insert)
    with store.session() as session:
        row = (
            session.connection()
            .exec_driver_sql(
                "SELECT text_sha256 FROM section_embedding_sources WHERE run_id = ?",
                ("atomic",),
            )
            .one()
        )
    assert row[0] == original[0].source.text_sha256
    _, matches = store.search_section_embeddings(job_id="atomic", vector=_vector(1), top_k=1)
    assert matches[0].similarity == 1


def test_invalid_source_and_changed_append_space_preserve_existing_index(store: Store) -> None:
    _capture(store, "atomic", "# Topic\nneedle\n")
    original = _bind(store, "atomic", _vector(1))[0]
    assert original.source is not None
    invalid = replace(original, source=replace(original.source, end_char=0))
    with pytest.raises(ValueError, match="offsets"):
        store.upsert_embeddings(run_id="atomic", sections=[invalid])
    changed = replace(
        original,
        section_id="other",
        source=replace(original.source, embedding_space="f" * 64),
    )
    with pytest.raises(ValueError, match="Incompatible embedding space"):
        store.upsert_embeddings(run_id="atomic", sections=[changed], replace_run=False)
    _, matches = store.search_section_embeddings(job_id="atomic", vector=_vector(1), top_k=5)
    assert [match.section_id for match in matches] == ["topic"]


@pytest.mark.asyncio
async def test_cached_alias_keeps_binding_and_delete_cleans_it(store: Store) -> None:
    _capture(store, "original", "# Topic\nneedle\n")
    _bind(store, "original", _vector(1))
    original = store.fetch_run("original")
    assert original is not None
    store.register_cached_run(job_id="alias", source=original)
    result = await _search(store, "needle", vector=_vector(1), mode="vector")
    assert {hit.job_id for hit in result.matches} == {"alias", "original"}
    assert not result.partial
    assert store.delete_run("alias")
    with store.session() as session:
        count = (
            session.connection()
            .exec_driver_sql(
                "SELECT COUNT(*) FROM section_embedding_sources WHERE run_id = ?",
                ("alias",),
            )
            .scalar_one()
        )
    assert count == 0
    store.upsert_embeddings(
        run_id="original",
        sections=[SectionEmbedding("topic", 0, 0, _vector(1))],
        replace_run=False,
    )
    unbound = await _search(store, "needle", vector=_vector(1), mode="vector")
    assert unbound.matches == [] and unbound.unindexed == 1


@pytest.mark.asyncio
async def test_cancelled_scan_retains_io_slot_and_drains_worker(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(store, "capture", "# Topic\nneedle\n")
    started, release, second_started = threading.Event(), threading.Event(), threading.Event()
    original = retrieval._read_markdown
    reads = 0
    store._io_semaphore = asyncio.Semaphore(1)

    def blocked(active_store: Store, job_id: str, **kwargs) -> str:
        nonlocal reads
        reads += 1
        if reads == 1:
            started.set()
            assert release.wait(5)
        else:
            second_started.set()
        return original(active_store, job_id, **kwargs)

    monkeypatch.setattr(retrieval, "_read_markdown", blocked)
    first = asyncio.create_task(_search(store, "needle", mode="lexical"))
    second = None
    try:
        assert await asyncio.to_thread(started.wait, 2)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        second = asyncio.create_task(_search(store, "needle", mode="lexical"))
        await asyncio.sleep(0.03)
        assert not first.done() and not second_started.is_set()
        assert store._io_semaphore.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert second is not None
    result = await second
    assert result.returned == 1 and second_started.is_set()
    assert not store._io_semaphore.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["ranked", "literal"])
async def test_a_capture_opens_while_many_searches_run(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    _capture(store, "capture", "# Topic\nneedle\n")
    release, running, most = threading.Event(), 0, 0
    counting = threading.Lock()
    module, name = (retrieval, "_retrieve") if target == "ranked" else (store, "search_markdown")
    original = getattr(module, name)

    def slow(*args, **kwargs):
        nonlocal running, most
        with counting:
            running += 1
            most = max(most, running)
        assert release.wait(5)
        with counting:
            running -= 1
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, slow)
    searches = [
        asyncio.create_task(
            _search(store, "needle", mode="lexical")
            if target == "ranked"
            else store.asearch_markdown(query="needle", owner=None)
        )
        for _ in range(40)
    ]
    try:
        await asyncio.sleep(0.2)
        assert running == 4
        assert "needle" in await asyncio.wait_for(store.aread_markdown("capture"), 2)
        for search in searches[2:20]:
            search.cancel()
    finally:
        release.set()
    results = await asyncio.gather(*searches, return_exceptions=True)
    assert [isinstance(result, asyncio.CancelledError) for result in results] == [
        2 <= n < 20 for n in range(40)
    ]
    assert most == 4 and not store._search_slots.locked()


def test_fingerprint_distinguishes_model_dimension_endpoint_but_never_credentials() -> None:
    first = SimpleNamespace(
        model="model-a",
        base_url="https://user:secret@example.com/v1?api_key=secret",
        api_key="secret",
    )
    same = SimpleNamespace(model="model-a", base_url="https://example.com/v1", api_key="changed")
    original = embedding_space_id("openai-compatible", first, dim=384)
    assert original == embedding_space_id("openai-compatible", same, dim=384)
    assert len(original) == 64
    assert original != embedding_space_id("openai-compatible", same, dim=768)
    assert original != embedding_space_id(
        "openai-compatible",
        SimpleNamespace(model="model-b", base_url=same.base_url),
        dim=384,
    )
    assert original != embedding_space_id(
        "openai-compatible",
        SimpleNamespace(model="model-a", base_url="https://other/v1"),
        dim=384,
    )


def test_default_http_reindex_binds_canonical_markdown_and_custom_sections_do_not(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    markdown = "# Café\r\nSource text with Unicode.\r\n"
    _capture(store, "reindex", markdown)
    monkeypatch.setattr(main, "store", store)
    client = TestClient(main.app)
    response = client.post("/jobs/reindex/embeddings/store", json={"replace": True})
    assert response.status_code == 200, response.text
    with store.session() as session:
        row = (
            session.connection()
            .exec_driver_sql(
                "SELECT markdown_sha256, start_char, end_char FROM section_embedding_sources "
                "WHERE run_id = ?",
                ("reindex",),
            )
            .one()
        )
    assert tuple(row) == (hashlib.sha256(markdown.encode()).hexdigest(), 0, len(markdown))
    custom = client.post(
        "/jobs/reindex/embeddings/store",
        json={"replace": True, "sections": ["Invented text"]},
    )
    assert custom.status_code == 200, custom.text
    with store.session() as session:
        assert (
            session.connection()
            .exec_driver_sql(
                "SELECT COUNT(*) FROM section_embedding_sources WHERE run_id = ?",
                ("reindex",),
            )
            .scalar_one()
            == 0
        )


@pytest.mark.parametrize("rebuild", [False, True], ids=["capture", "http-rebuild"])
def test_indexing_uses_visible_article_and_literal_code_with_real_tile_provenance(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    rebuild: bool,
) -> None:
    import app.embedders as embedders
    import app.main as main

    markdown = (
        "<!-- source: tile_0002, sha256=" + "a" * 64 + " -->\r\n"
        "# Guide\r\n"
        'Read [manual](https://example.com/(group)/HIDDEN_URL "HIDDEN_TITLE") for instructions.\r\n'
        "\r\n[reference]: https://example.com/HIDDEN_REFERENCE\r\n\r\n"
        "<!-- source: tile_0003, sha256=" + "b" * 64 + " -->\r\n"
        "## Examples\r\n"
        "```markdown\r\n"
        "# A literal heading\r\n"
        "<!-- source: tile_9999, sha256=" + "c" * 64 + " -->\r\n"
        "[literal](https://example.com/LITERAL_URL)\r\n"
        "## Links Appendix\r\n<!-- links-appendix: literal example -->\r\n"
        "```\r\n"
        "\r\n## Links Appendix\r\n<!-- links-appendix: generated -->\r\n"
        "- [HIDDEN_APPENDIX](https://example.com/HIDDEN_APPENDIX)\r\n"
    )
    _capture(store, "article", markdown)
    backend = get_embedder()
    inputs: list[str] = []

    class RecordingEmbedder(embedders.HashBucketEmbedder):
        name = backend.name
        dim = backend.dim

        def embed(self, text: str) -> list[float]:
            inputs.append(text)
            return backend.embed(text)

    monkeypatch.setattr(embedders, "get_embedder", lambda _model: RecordingEmbedder())
    if rebuild:
        monkeypatch.setattr(main, "store", store)
        response = TestClient(main.app).post(
            "/jobs/article/embeddings/store",
            json={"replace": True},
        )
        assert response.status_code == 200, response.text
        assert response.json()["stored"] == 2
    else:
        store.write_markdown(job_id="article", content=markdown)

    assert len(inputs) == 2
    assert inputs[0] == "Guide\nRead [manual] for instructions."
    assert "# A literal heading" in inputs[1]
    assert "<!-- source: tile_9999," in inputs[1]
    assert "[literal](https://example.com/LITERAL_URL)" in inputs[1]
    assert "## Links Appendix\n<!-- links-appendix: literal example -->" in inputs[1]
    assert not any("HIDDEN_" in text for text in inputs)
    with store.session() as session:
        rows = (
            session.connection()
            .exec_driver_sql(
                "SELECT section_id, tile_start, tile_end FROM section_embeddings "
                "WHERE run_id = ? ORDER BY section_id",
                ("article",),
            )
            .all()
        )
    assert [tuple(row) for row in rows] == [("examples", 3, 3), ("guide", 2, 2)]


@pytest.mark.parametrize(
    "heading", ["# Long article\n\n", ""], ids=["single-heading", "no-headings"]
)
@pytest.mark.parametrize("rebuild", [False, True], ids=["capture", "http-rebuild"])
def test_large_article_tail_remains_searchable_and_citable(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    heading: str,
    rebuild: bool,
) -> None:
    import io

    from PIL import Image

    from app.embedders import EMBEDDING_BATCH_MAX_BYTES
    from app.tiler import TileSlice

    png = io.BytesIO()
    Image.new("RGB", (160, 200), "white").save(png, "PNG")
    image_bytes = png.getvalue()
    image_digest = hashlib.sha256(image_bytes).hexdigest()
    tile = TileSlice(
        index=1,
        png_bytes=image_bytes,
        sha256=image_digest,
        width=160,
        height=200,
        scale=1,
        scale_y=1,
        device_scale_factor=1,
        viewport_y_offset=200,
        source_y_offset=200,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    tail = "Orbital telescope calibration uses the final quasar measurement."
    markdown = (
        "<!-- source: tile_0000, sha256="
        + "a" * 64
        + " -->\n"
        + heading
        + "Browser screenshot rendering and page capture operations.\n\n" * 3000
        + f"<!-- source: tile_0001, sha256={image_digest} -->\n{tail}\n"
    )
    assert len(markdown.encode()) > EMBEDDING_BATCH_MAX_BYTES
    _capture(store, "long-article", markdown)
    store.write_tiles(job_id="long-article", tiles=[tile])
    store.write_manifest(
        job_id="long-article", manifest={"url": "https://example.com/long-article"}
    )
    client = _search_client(store, monkeypatch)
    if rebuild:
        response = client.post("/jobs/long-article/embeddings/store", json={"replace": True})
        assert response.status_code == 200, response.text
        count = response.json()["stored"]
    else:
        store.write_markdown(job_id="long-article", content=markdown)
        with store.session() as session:
            count = (
                session.connection()
                .exec_driver_sql(
                    "SELECT COUNT(*) FROM section_embedding_sources WHERE run_id = ?",
                    ("long-article",),
                )
                .scalar_one()
            )
    assert count > 1
    _publish_source_fixture(store, "long-article")

    for mode in ("vector", "hybrid"):
        response = client.post(
            "/jobs/search",
            json={
                "query": "quasar calibration",
                "mode": mode,
                "job_id": "long-article",
                "limit": 1,
            },
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert not result["partial"] and result["unindexed"] == result["stale"] == 0
        hit = result["matches"][0]
        assert "::p" in hit["section_id"] and hit["vector_rank"] == 1
        assert hit["quote"] == tail == markdown[hit["match_start"] : hit["match_end"]]
        assert hit["match_start"] > EMBEDDING_BATCH_MAX_BYTES
        assert hit["tile_start"] <= 1 <= hit["tile_end"]
        citation = client.post(
            "/jobs/long-article/cite",
            json={
                "span": hit["quote"],
                "start_char": hit["match_start"],
                "markdown_sha256": hit["markdown_sha256"],
            },
        )
        assert citation.status_code == 200, citation.text
        assert citation.json()["tile_index"] == 1
        assert citation.json()["tile_sha256"] == image_digest
        assert citation.json()["start_char"] == markdown.index(tail)


@pytest.mark.parametrize(
    "code", ["", "```markdown\r\n", "    "], ids=["prose", "fenced-code", "indented-code"]
)
def test_passages_preserve_unicode_and_unbroken_source_lines(code: str) -> None:
    # Neither character count nor a line-based splitter is a byte bound. The
    # final multibyte characters must survive every boundary unchanged.
    body = "漢字🙂e\u0301" * 12000 + "TAIL_SENTINEL"
    if code.startswith("```"):
        body = code + "# Literal heading\r\n<!-- source: tile_9999 -->\r\n" + body + "\r\n```\r\n"
    else:
        body = code + body + "\r\n"
    markdown = "# Topic\r\n" + body
    sections = _extract_sections_for_embedding(markdown, job_id="unicode")
    assert len(sections) > 2
    assert "".join(section["text"] for section in sections) == markdown
    assert [section["section_id"] for section in sections] == [
        f"topic::p{index}" for index in range(1, len(sections) + 1)
    ]
    assert sections == _extract_sections_for_embedding(markdown, job_id="another-run")
    previous = 0
    for section in sections:
        assert 0 < len(section["text"].encode("utf-8")) <= EMBEDDING_PASSAGE_MAX_BYTES
        assert section["start_char"] == previous
        assert section["text"] == markdown[section["start_char"] : section["end_char"]]
        previous = section["end_char"]
    assert previous == len(markdown)


def test_passages_handle_exact_utf8_budget_without_splitting_a_character() -> None:
    body = "🙂" * 2046 + "é"
    markdown = "# Topic\n" + body
    sections = _extract_sections_for_embedding(markdown, job_id="boundary")
    assert len(sections) == 1 and sections[0]["section_id"] == "topic"
    assert len(sections[0]["text"].encode()) == EMBEDDING_PASSAGE_MAX_BYTES

    markdown += "漢"
    sections = _extract_sections_for_embedding(markdown, job_id="boundary")
    assert len(sections) == 2
    assert len(sections[0]["text"].encode()) == EMBEDDING_PASSAGE_MAX_BYTES
    assert sections[1]["text"] == "é漢"
    assert "".join(section["text"] for section in sections) == markdown
    assert sections[0]["end_char"] == sections[1]["start_char"] == len(markdown) - 2


def test_passages_skip_only_whitespace_windows_and_keep_evidence_after_large_gaps(
    store: Store,
) -> None:
    gap = "\r\n" * (EMBEDDING_PASSAGE_MAX_BYTES * 2)
    visible = (
        "# Topic\n"
        + "A detailed article paragraph with useful source evidence.\n\n" * 500
        + gap
        + "TAIL_EVIDENCE after the blank region.\n"
        + gap
    )
    markdown = visible + "<!-- HIDDEN_" + "x" * (EMBEDDING_PASSAGE_MAX_BYTES * 3) + " -->\n"
    _capture(store, "blank-regions", markdown)
    sections = _extract_sections_for_embedding(markdown, job_id="blank-regions")
    assert all(section["text"].strip() for section in sections)
    assert all(len(section["text"].encode()) <= EMBEDDING_PASSAGE_MAX_BYTES for section in sections)
    assert "".join("".join(section["text"] for section in sections).split()) == "".join(
        visible.split()
    )
    assert all(section["end_char"] <= len(visible) for section in sections)
    assert any("TAIL_EVIDENCE" in section["text"] for section in sections)
    for section in sections:
        assert section["text"] == markdown[section["start_char"] : section["end_char"]]
    assert store.index_markdown(job_id="blank-regions", markdown=markdown) == len(sections)


def test_passages_exclude_hidden_metadata_and_keep_local_tile_provenance() -> None:
    first = "# Topic\r\n" + "Read [manual] for instructions.\r\n\r\n" * 500
    code = (
        "```markdown\r\n# Literal heading\r\n<!-- source: tile_9999 -->\r\n"
        + "Unicode example 漢字🙂 with literal formatting.\r\n" * 500
        + "```\r\n"
    )
    last = "Final article paragraph with distinct visible evidence.\r\n\r\n" * 500
    marker = "<!-- source: tile_0008, sha256=" + "b" * 64 + " -->"
    markdown = (
        "<!-- source: tile_0007, sha256="
        + "a" * 64
        + " -->\r\n"
        + first.replace("[manual]", '[manual](https://example.com/HIDDEN_URL "HIDDEN_TITLE")')
        + code
        + marker
        + "\r\n"
        + last
        + "<!-- HIDDEN_COMMENT -->\r\n"
        + "\r\n## Links Appendix\r\n<!-- links-appendix: generated -->\r\nHIDDEN_APPENDIX\r\n"
    )
    sections = _extract_sections_for_embedding(markdown, job_id="visible", tiles_total=9)
    expected = first + code + "\r\n" + last + "\r\n\r\n"
    assert "".join(section["text"] for section in sections) == expected
    assert not any("HIDDEN_" in section["text"] for section in sections)
    assert any("tile_9999" in section["text"] for section in sections)
    boundary = markdown.index(marker)
    for section in sections:
        assert len(section["text"].encode()) <= EMBEDDING_PASSAGE_MAX_BYTES
        source = markdown[section["start_char"] : section["end_char"]]
        source = source.replace('(https://example.com/HIDDEN_URL "HIDDEN_TITLE")', "")
        source = source.replace(marker, "").replace("<!-- HIDDEN_COMMENT -->", "")
        assert section["text"] == source
        if section["end_char"] <= boundary:
            assert (section["tile_start"], section["tile_end"]) == (7, 7)
        elif section["start_char"] >= boundary + len(marker):
            assert (section["tile_start"], section["tile_end"]) == (8, 8)
        else:
            assert (section["tile_start"], section["tile_end"]) == (7, 8)


def test_passage_ids_cannot_collide_with_numbered_duplicate_or_literal_passage_headings() -> None:
    markdown = (
        "# Topic\n"
        + "Substantive article paragraph.\n\n" * 800
        + "# Topic\nA duplicate heading.\n"
        + "# Topic-2\nA numbered heading.\n"
        + "# Topic::p1\nA literal passage-like heading.\n"
    )
    sections = _extract_sections_for_embedding(markdown, job_id="ids")
    ids = [section["section_id"] for section in sections]
    assert len(ids) == len(set(ids))
    assert ids[-3:] == ["topic-3", "topic-2", "topic-p1"]
    assert all(section_id.startswith("topic::p") for section_id in ids[:-3])


@pytest.mark.parametrize("bounded", [False, True], ids=["legacy-endpoint", "bounded-rebuild"])
def test_old_oversized_section_binding_is_stale_until_public_passage_rebuild(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    bounded: bool,
) -> None:
    markdown = "# Topic\n" + "Read this complete source paragraph.\n\n" * 1000
    _capture(store, "legacy-large", markdown)
    _ready_for_rebuild(store, ["legacy-large"])
    old_text = "Topic\n" + markdown.removeprefix("# Topic\n").strip()
    store.upsert_embeddings(
        run_id="legacy-large",
        sections=[
            SectionEmbedding(
                section_id="topic",
                tile_start=0,
                tile_end=0,
                vector=_vector(1),
                model="hash-bucket-v1",
                dim=EMBEDDING_DIM,
                source=EmbeddingSource(
                    hashlib.sha256(markdown.encode()).hexdigest(),
                    0,
                    len(markdown),
                    hashlib.sha256(old_text.encode()).hexdigest(),
                    _space(),
                ),
            )
        ],
    )
    client = _search_client(store, monkeypatch)
    query = {"query": "complete source", "mode": "vector", "job_id": "legacy-large"}
    before = client.post("/jobs/search", json=query).json()
    assert before["partial"] and before["stale"] == before["unindexed"] == 1
    assert before["matches"] == []
    rebuilt = client.post(
        "/embeddings/rebuild" if bounded else "/jobs/legacy-large/embeddings/store",
        json={"job_id": "legacy-large"} if bounded else {"replace": True},
    )
    assert rebuilt.status_code == 200, rebuilt.text
    item = rebuilt.json()["items"][0] if bounded else rebuilt.json()
    assert item["stored"] > 1
    if bounded:
        assert item["status"] == "rebuilt" and item["replaced"] == 1
        assert item["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
        assert rebuilt.json()["next_cursor"] is None
    after = client.post("/jobs/search", json=query).json()
    assert not after["partial"] and after["matches"]
    assert all(hit["section_id"].startswith("topic::p") for hit in after["matches"])
    for hit in after["matches"]:
        assert hit["quote"] == markdown[hit["match_start"] : hit["match_end"]]
        assert hit["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()


@pytest.mark.asyncio
async def test_hidden_link_metadata_cannot_change_vector_ranking(store: Store) -> None:
    visible = "# Manual\nRead [guide]({}) for ordinary instructions.\n"
    clean = visible.format("https://example.com/plain")
    hidden = visible.format("https://example.com/(group)/" + "galaxy-planet-orbit-" * 30)
    hidden += (
        "\n[reference]: https://example.com/galaxy-planet-orbit\n"
        "\n## Links Appendix\n<!-- links-appendix: generated -->\n"
        "- Galaxy planet orbit telescope astronomy\n"
    )
    for job_id, markdown in (("clean", clean), ("metadata", hidden)):
        _capture(store, job_id, markdown)
        store.write_markdown(job_id=job_id, content=markdown)
    result = await _search(store, "galaxy planet orbit", mode="vector")
    assert not result.partial
    assert result.returned == 2
    hits = {hit.job_id: hit for hit in result.matches}
    assert hits["clean"].vector_similarity == hits["metadata"].vector_similarity
    for job_id, markdown in (("clean", clean), ("metadata", hidden)):
        hit = hits[job_id]
        assert hit.quote == markdown[hit.match_start : hit.match_end]
        assert "galaxy" not in hit.quote


def test_legacy_metadata_vectors_refuse_until_public_reindex(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    markdown = "# Guide\nRead [manual](https://example.com/HIDDEN) for instructions.\n"
    legacy_input = "Guide\nRead [manual](https://example.com/HIDDEN) for instructions."
    _capture(store, "legacy", markdown)
    store.upsert_embeddings(
        run_id="legacy",
        sections=[
            SectionEmbedding(
                "guide",
                0,
                0,
                get_embedder().embed(legacy_input),
                source=EmbeddingSource(
                    hashlib.sha256(markdown.encode()).hexdigest(),
                    0,
                    len(markdown),
                    hashlib.sha256(legacy_input.encode()).hexdigest(),
                    _space(),
                ),
            ),
        ],
    )
    monkeypatch.setattr(main, "store", store)
    client = TestClient(main.app)
    search = {"query": "instructions", "mode": "vector", "job_id": "legacy"}
    before = client.post("/jobs/search", json=search)
    assert before.status_code == 200, before.text
    assert before.json()["matches"] == []
    assert before.json()["stale"] == 1 and before.json()["partial"]
    rebuilt = client.post("/jobs/legacy/embeddings/store", json={"replace": True})
    assert rebuilt.status_code == 200, rebuilt.text
    assert rebuilt.json()["stored"] == 1
    after = client.post("/jobs/search", json=search)
    assert after.status_code == 200, after.text
    assert after.json()["returned"] == 1 and not after.json()["partial"]
    hit = after.json()["matches"][0]
    assert hit["quote"] == markdown[hit["match_start"] : hit["match_end"]]
    assert hit["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()


@pytest.mark.parametrize(
    "empty_source",
    [
        "",
        "<!-- metadata only -->\n\n[ref]: https://example.com/hidden\n",
        "## Links Appendix\n<!-- links-appendix: generated -->\n- hidden metadata\n",
    ],
    ids=["empty", "hidden-only", "appendix-only"],
)
def test_public_empty_reindex_replaces_prior_vectors_but_append_preserves_them(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    empty_source: str,
) -> None:
    import app.main as main

    _capture(store, "empty", "# Guide\nOriginal instructions.\n", index=True)
    store._paths_for_job("empty").markdown_path.write_text(empty_source, encoding="utf-8")
    monkeypatch.setattr(main, "store", store)
    client = TestClient(main.app)
    query = {"query": "instructions", "mode": "vector", "job_id": "empty"}
    appended = client.post("/jobs/empty/embeddings/store", json={"replace": False})
    assert appended.status_code == 200, appended.text
    assert appended.json()["stored"] == appended.json()["replaced"] == 0
    before = client.post("/jobs/search", json=query).json()
    assert before["matches"] == [] and before["stale"] == 1 and before["partial"]
    total, _ = store.search_section_embeddings(job_id="empty", vector=_vector(1), top_k=5)
    assert total == 1

    replaced = client.post("/jobs/empty/embeddings/store", json={"replace": True})
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["stored"] == 0 and replaced.json()["replaced"] == 1
    with store.session() as session:
        for table in ("section_embeddings", "section_embedding_meta", "section_embedding_sources"):
            assert (
                session.connection()
                .exec_driver_sql(
                    f"SELECT COUNT(*) FROM {table} WHERE run_id = ?",
                    ("empty",),
                )
                .scalar_one()
                == 0
            )
    record = store.fetch_run("empty")
    assert record is not None and record.embedding_model is None and record.embedding_dim is None
    after = client.post("/jobs/search", json=query).json()
    assert after["matches"] == [] and after["total_scanned"] == 1
    assert not after["partial"] and after["stale"] == after["unindexed"] == 0


@pytest.mark.parametrize(
    "empty_source",
    [
        "",
        "<!-- metadata only -->",
        "## Links Appendix\n<!-- links-appendix: generated -->\nhidden",
    ],
)
def test_autoindex_clears_vectors_when_replacement_has_no_visible_sections(
    store: Store,
    empty_source: str,
) -> None:
    _capture(store, "empty", "# Guide\nOriginal instructions.\n", index=True)
    store.write_markdown(job_id="empty", content=empty_source)
    total, _ = store.search_section_embeddings(job_id="empty", vector=_vector(1), top_k=5)
    assert total == 0
    record = store.fetch_run("empty")
    assert record is not None and record.embedding_model is None and record.embedding_dim is None


@pytest.mark.parametrize(
    "example",
    [
        "    # Literal heading\n    <!-- source: tile_9999, example -->\n    [literal](https://example.com/KEPT)\n",
        "> ```markdown\n> # Literal heading\n> <!-- source: tile_9999, example -->\n> [literal](https://example.com/KEPT)\n> ```\n",
        "- Example:\n\n  ```markdown\n  # Literal heading\n  <!-- source: tile_9999, example -->\n  [literal](https://example.com/KEPT)\n  ```\n",
        "`# Literal heading\n<!-- source: tile_9999, example -->\n[literal](https://example.com/KEPT)`\n",
    ],
    ids=["indented", "blockquote", "list", "multiline-inline"],
)
def test_index_sections_keep_code_syntax_and_original_source_spans(example: str) -> None:
    markdown = (
        "<!-- source: tile_0001, example -->\n# Guide\n\n" + example + "\n"
        "<!-- source: tile_0002, example -->\n## Next\nReal content.\n"
    )
    sections = _extract_sections_for_embedding(markdown, job_id="code")
    assert [section["section_id"] for section in sections] == ["guide", "next"]
    assert [(section["tile_start"], section["tile_end"]) for section in sections] == [
        (1, 1),
        (2, 2),
    ]
    assert "<!-- source: tile_9999, example -->" in sections[0]["text"]
    assert "[literal](https://example.com/KEPT)" in sections[0]["text"]
    assert sections[0]["start_char"] == markdown.index("# Guide")
    assert sections[0]["end_char"] == sections[1]["start_char"] == markdown.index("## Next")
    assert sections[1]["end_char"] == len(markdown)


@pytest.mark.asyncio
async def test_retrieval_uses_one_database_connection_per_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Artifact lookup must not deadlock behind the scan's own read snapshot."""
    import app.store as storage

    create_engine = storage.create_engine

    def one_connection(*args, **kwargs):
        return create_engine(*args, pool_size=1, max_overflow=0, pool_timeout=0.1, **kwargs)

    monkeypatch.setattr(storage, "create_engine", one_connection)
    instance = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    try:
        _capture(instance, "one", "# Topic\nneedle\n", index=True)
        result = await _search(instance, "needle")
        assert result.returned == 1 and not result.partial
    finally:
        instance.engine.dispose()
        await instance.async_engine.dispose()


def _search_client(store: Store, monkeypatch: pytest.MonkeyPatch, *, require_key: bool = False):
    import app.main as main

    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=require_key))
    return TestClient(main.app)


def test_public_advanced_search_enforces_owners_and_default_done_state(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main
    from app.auth import create_api_key

    client = _search_client(store, monkeypatch, require_key=True)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    for job_id, owner, state in (
        ("a-done", "owner:alice", "DONE"),
        ("a-failed", "owner:alice", "FAILED"),
        ("b-done", "owner:bob", "DONE"),
        ("anonymous", None, "DONE"),
    ):
        _capture(
            store,
            job_id,
            "# Topic\nneedle source fact\n",
            owner=owner,
            state=state,
            tags=["docs"],
            index=True,
        )
    assert (
        client.post("/jobs/search", json={"query": "needle", "mode": "hybrid"}).status_code == 401
    )
    headers = {main.settings.API_KEY_HEADER: alice}
    for mode in ("vector", "hybrid"):
        response = client.post(
            "/jobs/search",
            json={
                "query": "needle",
                "mode": mode,
                "tag": "docs",
                "limit": 1,
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["mode"] == mode and payload["backend"] == "sqlite-vec"
        assert payload["model"] == "hash-bucket-v1" and payload["dimension"] == EMBEDDING_DIM
        assert payload["total_scanned"] == 1 and payload["returned"] == 1
        hit = payload["matches"][0]
        assert hit["job_id"] == "a-done" and hit["state"] == "DONE"
        assert hit["vector_rank"] == 1 and hit["section_id"] == "topic"
        assert hit["lexical_rank"] == (1 if mode == "hybrid" else None)
        source = store.read_markdown("a-done")
        assert hit["quote"] == source[hit["match_start"] : hit["match_end"]]
        assert hit["markdown_sha256"] == hashlib.sha256(source.encode()).hexdigest()

        failed = client.post(
            "/jobs/search",
            json={
                "query": "needle",
                "mode": mode,
                "state": "FAILED",
                "url_contains": "/a-failed",
            },
            headers=headers,
        )
        assert failed.status_code == 200, failed.text
        assert [item["job_id"] for item in failed.json()["matches"]] == ["a-failed"]
    foreign = client.post(
        "/jobs/search",
        json={
            "query": "needle",
            "mode": "hybrid",
            "job_id": "b-done",
        },
        headers=headers,
    )
    assert foreign.status_code == 200, foreign.text
    assert foreign.json()["matches"] == [] and foreign.json()["total_scanned"] == 0
    bob_response = client.post(
        "/jobs/search",
        json={
            "query": "needle",
            "mode": "vector",
        },
        headers={main.settings.API_KEY_HEADER: bob},
    )
    assert bob_response.status_code == 200, bob_response.text
    assert [item["job_id"] for item in bob_response.json()["matches"]] == ["b-done"]


def test_public_lexical_search_preserves_legacy_shape_without_loading_a_model(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.embedders as embedders
    import app.main as main

    _capture(store, "failed", "# Topic\nneedle\n", state="FAILED")
    client = _search_client(store, monkeypatch)

    def unexpected_model(*args, **kwargs):
        raise AssertionError("Lexical search must not load an embedding model")

    async def unexpected_embedding(*args, **kwargs):
        raise AssertionError("Lexical search must not request a query vector")

    monkeypatch.setattr(embedders, "get_embedder", unexpected_model)
    monkeypatch.setattr(main, "_embed_texts", unexpected_embedding)
    response = client.post(
        "/jobs/search",
        json={
            "query": "needle",
            "mode": "lexical",
            "model": "intentionally-unavailable",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["returned"] == 1 and "mode" not in payload
    assert payload["matches"][0]["job_id"] == "failed"
    assert payload["matches"][0]["matched_line"] == "needle"


def test_public_search_rejects_invalid_mode_and_model_before_embedding(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    client = _search_client(store, monkeypatch)
    calls: list[str] = []

    async def unexpected_embedding(model, texts):
        calls.append(model)
        raise AssertionError("Invalid input must be rejected before embedding")

    monkeypatch.setattr(main, "_embed_texts", unexpected_embedding)
    invalid_mode = client.post("/jobs/search", json={"query": "needle", "mode": "unknown"})
    assert invalid_mode.status_code == 422
    invalid_model = client.post(
        "/jobs/search",
        json={
            "query": "needle",
            "mode": "hybrid",
            "model": "unknown",
        },
    )
    assert invalid_model.status_code == 400
    assert calls == []


def test_public_search_backend_failure_is_503_without_lexical_fallback(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    _capture(store, "match", "# Topic\nneedle\n")
    client = _search_client(store, monkeypatch)
    calls: list[tuple[str, list[str]]] = []

    async def failed_embedding(model, texts):
        calls.append((model, texts))
        raise RuntimeError("provider response containing a secret")

    async def forbidden_fallback(*args, **kwargs):
        raise AssertionError("Failed requested backend must not fall back to lexical search")

    monkeypatch.setattr(main, "_embed_texts", failed_embedding)
    monkeypatch.setattr(store, "asearch_markdown", forbidden_fallback)
    for mode in ("vector", "hybrid"):
        response = client.post(
            "/jobs/search",
            json={
                "query": "needle",
                "mode": mode,
                "model": "openai-compatible",
            },
        )
        assert response.status_code == 503, response.text
        assert response.json() == {
            "detail": {"code": "embedding-unavailable", "model": "openai-compatible"},
        }
        assert "secret" not in response.text
    assert calls == [("openai-compatible", ["needle"])] * 2


def test_public_search_preserves_partial_diagnostics_and_empty_vector_response(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(store, "legacy", "# Topic\nneedle\n")
    client = _search_client(store, monkeypatch)
    for mode in ("vector", "hybrid"):
        response = client.post("/jobs/search", json={"query": "needle", "mode": mode})
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["mode"] == mode and payload["backend"] == "sqlite-vec"
        assert payload["partial"] and payload["unindexed"] == 1
        assert payload["warnings"] and payload["candidate_limit"] == 100
        if mode == "vector":
            assert payload["matches"] == [] and payload["returned"] == 0
        else:
            assert payload["returned"] == 1
            assert payload["matches"][0]["lexical_rank"] == 1
            assert payload["matches"][0]["vector_rank"] is None


def test_distinct_search_keeps_concrete_owned_sources_and_revisions(store, monkeypatch):
    client = _search_client(store, monkeypatch)
    article = "# Topic\nneedle\n"
    origin = "https://example.org/article"
    _capture(store, "00-failed", article, url=origin, state="FAILED")
    _capture(store, "1-unindexed", article, url=origin)
    _capture(store, "2-indexed", article, url=origin, index=True)
    source = store.fetch_run("2-indexed")
    assert source is not None
    store.register_cached_run(job_id="3-copy", source=source)
    _capture(store, "updated", article + "A correction.\n", url=origin, index=True)
    _capture(store, "mirror", article, url=origin + "-mirror", index=True)
    _capture(store, "foreign", article, url=origin, owner="owner:elsewhere", index=True)
    for mode in ("lexical", "vector", "hybrid"):
        request = {"query": "needle", "mode": mode, "distinct_revisions": True}
        response = client.post("/jobs/search", json=request)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["total_scanned"] == (6 if mode == "lexical" else 5)
        assert data["total_matched"] == {"lexical": 6, "vector": 4, "hybrid": 5}[mode]
        representative = "1-unindexed" if mode == "lexical" else "2-indexed"
        assert {hit["job_id"] for hit in data["matches"]} == {representative, "updated", "mirror"}
        for hit in data["matches"]:
            markdown = store.read_markdown(hit["job_id"])
            assert hit["quote"] == markdown[hit["match_start"] : hit["match_end"]]
            assert hit["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
            if mode != "lexical":
                assert hit["vector_similarity"] is not None and hit["vector_rank"]
        if mode == "hybrid":
            assert all(hit["lexical_rank"] for hit in data["matches"])
        all_hits = client.post("/jobs/search", json={**request, "distinct_revisions": False}).json()
        assert all_hits["returned"] == data["total_matched"]
        assert "3-copy" in {hit["job_id"] for hit in all_hits["matches"]}


def test_distinct_search_groups_before_both_rank_windows(store, monkeypatch):
    # More matching copies than the minimum RRF window. Deduplication after
    # truncation would erase the independent source from both tiers.
    client = _search_client(store, monkeypatch)
    article = "# Topic\nneedle\n"
    _capture(store, "a-original", article, index=True)
    source = store.fetch_run("a-original")
    assert source is not None
    for index in range(101):
        store.register_cached_run(job_id=f"b-copy-{index:03d}", source=source)
    _capture(store, "z-independent", article, index=True)
    for mode in ("lexical", "vector", "hybrid"):
        response = client.post(
            "/jobs/search",
            json={
                "query": "needle",
                "mode": mode,
                "distinct_revisions": True,
                "limit": 2,
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["total_scanned"] == data["total_matched"] == 103
        first, second = data["matches"]
        assert [first["job_id"], second["job_id"]] == ["a-original", "z-independent"]
        if mode != "lexical":
            assert data["candidate_limit"] == 100 and second["vector_rank"] == 2
        if mode == "hybrid":
            assert second["lexical_rank"] == 2
            assert second["score"] == pytest.approx(2 / 62)


@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
def test_public_search_pages_keep_scoped_ranks_and_reject_changed_sources(
    store,
    monkeypatch,
    mode,
):
    client = _search_client(store, monkeypatch)
    article = "# Topic\nneedle source\n"
    for job in ("a", "b", "c", "d", "e"):
        _capture(store, job, article, tags=["docs"], index=True)
    _capture(store, "z-copy", article, url="https://example.com/a", tags=["docs"], index=True)
    _capture(store, "unrelated", article, tags=["other"], index=True)
    request = {
        "query": "needle",
        "mode": mode,
        "limit": 2,
        "tag": "docs",
        "url_contains": "example.com",
        "distinct_revisions": True,
        "context_chars": 5,
    }
    first = client.post("/jobs/search", json=request).json()
    assert [hit["job_id"] for hit in first["matches"]] == ["a", "b"]
    assert first["total_scanned"] == first["total_matched"] == 6
    assert first["next_cursor"] and not first["rank_window_exhausted"]

    # The result set excludes other tags, so changes there do not break paging.
    store._paths_for_job("unrelated").markdown_path.write_text("changed", encoding="utf-8")
    second_request = {**request, "cursor": first["next_cursor"]}
    second = client.post("/jobs/search", json=second_request).json()
    assert [hit["job_id"] for hit in second["matches"]] == ["c", "d"]
    assert second["next_cursor"] and second["next_cursor"] != first["next_cursor"]
    third = client.post("/jobs/search", json={**request, "cursor": second["next_cursor"]}).json()
    assert [hit["job_id"] for hit in third["matches"]] == ["e"]
    assert not third["rank_window_exhausted"] and third["next_cursor"] is None
    combined = first["matches"] + second["matches"] + third["matches"]
    whole = client.post("/jobs/search", json={**request, "limit": 25}).json()
    assert combined == whole["matches"]
    for hit in combined:
        assert article[hit["match_start"] : hit["match_end"]] == hit["quote"]
    for changes in (
        {"tag": "other"},
        {"query": "source"},
        {"limit": 3},
        {"context_chars": 0},
        {"distinct_revisions": False},
        {"cursor": "invalid"},
        {"rank_window": 200},
        {"state": "FAILED"},
        {"job_id": "a"},
    ):
        refused = client.post("/jobs/search", json={**second_request, **changes})
        assert refused.status_code == 400 and refused.json()["detail"]["code"] == "invalid_cursor"
    # Changing even a later hit would otherwise silently duplicate or skip hits.
    store._paths_for_job("e").markdown_path.write_text("changed", encoding="utf-8")
    stale = client.post("/jobs/search", json=second_request)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_search"


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_fixed_rank_window_ends_honestly_and_can_expand_on_a_fresh_search(
    store,
    monkeypatch,
    mode,
):
    client = _search_client(store, monkeypatch)
    _capture(store, "long", "# Topic\nneedle\n\n" * 203, index=True)
    request = {"query": "needle", "mode": mode, "limit": 25}
    combined = []
    for page_number in range(4):
        result = client.post("/jobs/search", json=request).json()
        assert result["candidate_limit"] == 100 and result["total_matched"] == 203
        assert result["rank_window_exhausted"] is (page_number == 3)
        combined += result["matches"]
        request["cursor"] = result["next_cursor"]
    assert request["cursor"] is None
    assert [hit["vector_rank"] for hit in combined] == list(range(1, 101))
    assert len({hit["section_id"] for hit in combined}) == 100
    wide = {"query": "needle", "mode": mode, "limit": 200, "rank_window": 250}
    first = client.post("/jobs/search", json=wide).json()
    assert first["candidate_limit"] == 250 and first["next_cursor"]
    last = client.post("/jobs/search", json={**wide, "cursor": first["next_cursor"]}).json()
    assert last["returned"] == 3 and last["next_cursor"] is None
    assert not last["rank_window_exhausted"]
    assert len({hit["section_id"] for hit in first["matches"] + last["matches"]}) == 203


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
def test_search_cursor_detects_changed_vector_ranking_with_unchanged_markdown(
    store,
    monkeypatch,
    mode,
):
    client = _search_client(store, monkeypatch)
    article = "# Topic\nneedle source\n"
    for name in ("a", "b"):
        _capture(store, name, article, index=True)
    request = {"query": "needle", "mode": mode, "limit": 1}
    first = client.post("/jobs/search", json=request).json()
    assert first["next_cursor"]
    _bind(store, "a", _vector(0, 1))
    stale = client.post("/jobs/search", json={**request, "cursor": first["next_cursor"]})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_search"


def test_search_cursor_owner_scope_and_position_rejected_before_query_embedding(
    store,
    monkeypatch,
):
    import app.main as main
    from app.auth import create_api_key

    client = _search_client(store, monkeypatch, require_key=True)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    for job in ("a", "b"):
        _capture(store, job, "# Topic\nneedle\n", owner="owner:alice", index=True)
    request = {"query": "needle", "mode": "hybrid", "limit": 1}
    headers = {main.settings.API_KEY_HEADER: alice}
    first = client.post("/jobs/search", json=request, headers=headers).json()
    token = first["next_cursor"]
    assert token and "alice" not in token
    calls = []

    async def forbidden_embedding(model, texts):
        calls.append(model)
        raise AssertionError("Invalid continuation must not send another provider request")

    monkeypatch.setattr(main, "_embed_texts", forbidden_embedding)
    for key, options in (
        (bob, {"cursor": token}),
        (alice, {"cursor": token, "crawl_id": "broaden-scope"}),
        (alice, {"cursor": token, "mode": "vector"}),
        (alice, {"cursor": token, "model": "sentence-transformers"}),
        (alice, {"cursor": token.replace("s1.1.", "s1.2.")}),
    ):
        refused = client.post(
            "/jobs/search",
            json={**request, **options},
            headers={
                main.settings.API_KEY_HEADER: key,
            },
        )
        assert refused.status_code == 400 and refused.json()["detail"]["code"] == "invalid_cursor"
    for options in ({"cursor": "x" * 161}, {"rank_window": 199}, {"rank_window": 2001}):
        refused = client.post("/jobs/search", json={**request, **options}, headers=headers)
        assert refused.status_code == 422
    assert calls == []


@pytest.mark.asyncio
async def test_group_keeps_the_vector_evidence_of_the_best_concrete_copy(store):
    article = "# Topic\nneedle\n"
    origin = "https://example.org/article"
    for job, url, vector in (
        ("a-weak", origin, _vector(0, 1)),
        ("b-other", origin + "-other", _vector(1, 1)),
        ("c-strong", origin, _vector(1, 0)),
    ):
        _capture(store, job, article, url=url)
        _bind(store, job, vector)
    result = await _search(
        store, "needle", mode="hybrid", vector=_vector(1), distinct_revisions=True
    )
    assert [hit.job_id for hit in result.matches] == ["c-strong", "b-other"]
    first = result.matches[0]
    assert first.vector_similarity == pytest.approx(1)
    assert first.lexical_rank == first.vector_rank == 1
    assert first.score == pytest.approx(2 / 61)


def test_reindex_restores_numbered_and_duplicate_headings_as_separate_sources(store, monkeypatch):
    markdown = (
        "# Topic\nFirst article.\n\n"
        "# Topic\nMonthly invoice total.\n\n"
        "# Topic-2\nOrbital telescope optics.\n\n"
        "# Topic\nThird article.\n"
    )
    job = "numbered"
    _capture(store, job, markdown)
    sections = _bind(store, job, _vector(1))
    assert [section.section_id for section in sections] == [
        "topic",
        "topic-3",
        "topic-2",
        "topic-4",
    ]
    # The legacy index had only three IDs. Its last 'topic-2' row points
    # at the literal numbered heading, while 'topic-3' points at Third article.
    legacy = [sections[0], sections[2], replace(sections[3], section_id="topic-3")]
    store.upsert_embeddings(run_id=job, sections=legacy)
    client = _search_client(store, monkeypatch)
    query = {"mode": "vector", "query": "invoice", "job_id": job}
    before = client.post("/jobs/search", json=query).json()
    assert before["partial"] and before["unindexed"] == before["stale"] == 1
    assert {hit["section_id"] for hit in before["matches"]} == {"topic", "topic-2"}
    assert all("Monthly invoice" not in hit["quote"] for hit in before["matches"])
    # Even an otherwise valid subset must not masquerade as full vector coverage.
    store.upsert_embeddings(run_id=job, sections=[sections[0], sections[2]])
    incomplete = client.post("/jobs/search", json=query).json()
    assert incomplete["partial"] and incomplete["unindexed"] == 1 and incomplete["stale"] == 0

    rebuilt = client.post(f"/jobs/{job}/embeddings/store", json={"replace": True})
    assert rebuilt.status_code == 200, rebuilt.text
    assert rebuilt.json()["stored"] == 4
    result = client.post("/jobs/search", json={**query, "mode": "hybrid"}).json()
    assert not result["partial"]
    assert {hit["section_id"] for hit in result["matches"]} == {
        "topic",
        "topic-2",
        "topic-3",
        "topic-4",
    }
    for hit in result["matches"]:
        assert markdown[hit["match_start"] : hit["match_end"]] == hit["quote"]
        if hit["section_id"] == "topic-3":
            assert hit["lexical_rank"] == 1 and "invoice" in hit["quote"]
        else:
            assert hit["lexical_rank"] is None


def _crawl_collection(
    store: Store,
    *,
    crawl_id: str = "crawl-docs",
    owner: str | None = None,
) -> tuple[CrawlStore, dict[str, PersistedPage]]:
    """Real reservations, captured artifacts, and a finished child awaiting its parent."""
    journal = CrawlStore(store)
    seed_url = "https://example.com/docs/"
    journal.create(
        crawl_id=crawl_id,
        owner=owner,
        options={},
        limit=32,
        config={
            "seed_url": seed_url,
            "max_pages": 8,
            "max_depth": 1,
            "max_concurrency": 2,
            "crawl_delay_ms": 0,
        },
    )
    seed = journal.activate_page(crawl_id, seed_url, owner=owner)
    assert seed is not None and seed.job_id is not None
    _capture(
        store,
        seed.job_id,
        "# Guide\nneedle with broad introductory background material\n",
        owner=owner,
        tags=["docs"],
        url=seed_url,
    )
    _bind(store, seed.job_id, _vector(0.4, math.sqrt(0.84)))
    names = ("article", "other-tag", "failed", "cancelled", "paused", "queued")
    journal.complete_page(
        crawl_id,
        seed,
        owner=owner,
        status="success",
        frontier=[seed_url + name for name in names],
    )
    pages = {"seed": seed}
    for name, state, page_state, tags, article, vector in (
        ("article", "DONE", "success", ["docs"], "# Answer\nneedle needle needle\n", _vector(1)),
        (
            "other-tag",
            "DONE",
            "success",
            ["other"],
            "# Other\nneedle other collection\n",
            _vector(1),
        ),
        ("failed", "FAILED", "failed", ["docs"], "# Failed\nneedle\n", _vector(1)),
        ("cancelled", "CANCELLED", "cancelled", ["docs"], "# Cancelled\nneedle\n", _vector(1)),
        (
            "paused",
            "DONE",
            None,
            ["docs"],
            "# Paused\nneedle completed before parent checkpoint\n",
            _vector(0.8, 0.6),
        ),
    ):
        page = journal.activate_page(crawl_id, seed_url + name, owner=owner)
        assert page is not None and page.job_id is not None
        pages[name] = page
        _capture(store, page.job_id, article, owner=owner, tags=tags, state=state, url=page.url)
        _bind(store, page.job_id, vector)
        if page_state is not None:
            journal.complete_page(crawl_id, page, owner=owner, status=page_state)
    return journal, pages


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
async def test_crawl_scope_intersects_filters_before_reading_grouping_and_ranking(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _, pages = _crawl_collection(store, owner="alice")
    article_id = pages["article"].job_id
    assert article_id is not None
    # A same-owner, same-domain, same-revision capture would win the ID tie
    # outside this scope. Grouping must never substitute it for a crawl member.
    _capture(
        store,
        "000-outside",
        store.read_markdown(article_id),
        owner="alice",
        tags=["docs"],
        url=pages["article"].url,
    )
    _bind(store, "000-outside", _vector(1))
    seen: list[str] = []
    original = retrieval._read_markdown

    def observe(active_store: Store, job_id: str, **kwargs) -> str:
        seen.append(job_id)
        return original(active_store, job_id, **kwargs)

    monkeypatch.setattr(retrieval, "_read_markdown", observe)
    with queued_owner("alice"):
        result = await _search(
            store,
            "needle",
            mode=mode,
            owner="bob",
            vector=_vector(1),
            crawl_id="crawl-docs",
            tag="docs",
            limit=1,
            distinct_revisions=True,
        )
        assert result.total_scanned == 3
        assert set(seen) == {pages[name].job_id for name in ("seed", "article", "paused")}
        assert [hit.job_id for hit in result.matches] == [article_id]
        hit = result.matches[0]
        markdown = store.read_markdown(article_id)
        assert hit.quote == markdown[hit.match_start : hit.match_end]
        assert hit.markdown_sha256 == hashlib.sha256(markdown.encode()).hexdigest()

        seen.clear()
        outside = await _search(
            store,
            "needle",
            mode=mode,
            owner="bob",
            vector=_vector(1),
            crawl_id="crawl-docs",
            job_id="000-outside",
        )
        assert outside.total_scanned == outside.returned == 0 and seen == []
        failed = await _search(
            store,
            "needle",
            mode=mode,
            vector=_vector(1),
            crawl_id="crawl-docs",
            state="FAILED",
        )
        assert failed.total_scanned == failed.returned == 0 and seen == []
        filtered = await _search(
            store,
            "needle",
            mode=mode,
            vector=_vector(1),
            crawl_id="crawl-docs",
            tag="docs",
            state="DONE",
            url_contains="/article",
            job_id=article_id,
        )
        assert [item.job_id for item in filtered.matches] == [article_id]
        assert filtered.total_scanned == 1 and seen == [article_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_state", ["running", "cancelled", "failed", "completed"])
async def test_crawl_scope_keeps_completed_captures_after_parent_pause_and_reopen(
    store: Store,
    parent_state: str,
) -> None:
    journal, pages = _crawl_collection(store)
    paused = pages["paused"]
    assert paused.job_id is not None
    if parent_state == "cancelled":
        assert journal.request_cancel("crawl-docs", owner=None)
        journal.complete_page("crawl-docs", paused, owner=None, status="cancelled")
        assert journal.finish_if_idle("crawl-docs", owner=None)
    elif parent_state == "failed":
        journal.request_failure("crawl-docs", owner=None, error="parent interrupted")
        journal.complete_page("crawl-docs", paused, owner=None, status="success")
        assert journal.finish_if_idle("crawl-docs", owner=None)
    elif parent_state == "completed":
        journal.complete_page("crawl-docs", paused, owner=None, status="success")
        journal.skip_page("crawl-docs", "https://example.com/docs/queued", owner=None)
        assert journal.finish_if_idle("crawl-docs", owner=None)
    record = journal.get("crawl-docs", owner=None)
    assert record is not None and record.status == parent_state
    reopened = Store(store.config)
    statements: list[str] = []

    def authoritative_state() -> dict[str, tuple]:
        tables = {
            "crawl_runs": "crawl_id",
            "crawl_pages": "crawl_id,url",
            "runs": "id",
            "section_embeddings": "run_id,section_id",
            "section_embedding_meta": "run_id,section_id",
            "section_embedding_sources": "run_id,section_id",
        }
        with reopened.session() as session:
            connection = session.connection()
            connection.exec_driver_sql("BEGIN")
            snapshot = {
                table: tuple(
                    tuple(row)
                    for row in connection.exec_driver_sql(
                        f"SELECT * FROM {table} ORDER BY {ordering}",
                    ).all()
                )
                for table, ordering in tables.items()
            }
            snapshot["ownership"] = tuple(
                sorted(
                    (grant.resource, grant.owner_key)
                    for grant in session.exec(select(ResourceOwner))
                )
            )
            return snapshot

    before = authoritative_state()

    def record_statement(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().upper())

    event.listen(reopened.engine, "before_cursor_execute", record_statement)
    try:
        reopened.validate_crawl_scope("crawl-docs", owner=None)
        expected = {pages[name].job_id for name in ("seed", "article", "paused")}
        lexical = reopened.search_markdown(
            query="needle",
            owner=None,
            crawl_id="crawl-docs",
            tag="docs",
        )
        assert {hit["job_id"] for hit in lexical["matches"]} == expected
        assert lexical["total_scanned"] == 3
        for mode in ("lexical", "vector", "hybrid"):
            result = await _search(
                reopened,
                "needle",
                mode=mode,
                vector=_vector(1),
                crawl_id="crawl-docs",
                tag="docs",
            )
            assert {hit.job_id for hit in result.matches} == expected
            assert result.total_scanned == 3
        assert authoritative_state() == before
        for sql in statements:
            assert not sql.startswith(("CREATE", "ALTER", "DROP")), sql
            if sql.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
                # A search may repair its derived cache after closing the
                # reader, while crawl state, captures, grants and vectors stay
                # unchanged. Restrict publication to these exact tables.
                assert re.match(
                    r"^(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"
                    r"(?:SOURCE_INDEX_DOCUMENTS|SOURCE_INDEX_TERMS|SOURCE_INDEX_GARBAGE)(?:\s|\()",
                    sql,
                ), sql
    finally:
        event.remove(reopened.engine, "before_cursor_execute", record_statement)
        await reopened.aclose()


@pytest.mark.asyncio
async def test_absent_crawl_scope_never_creates_schema_or_falls_back_to_global_search(
    store: Store,
) -> None:
    _capture(store, "outside", "# Outside\nneedle\n", index=True)
    statements: list[str] = []

    def record_statement(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().upper())

    event.listen(store.engine, "before_cursor_execute", record_statement)
    try:
        with pytest.raises(CrawlNotFoundError, match="^Crawl not found$"):
            store.validate_crawl_scope("missing", owner=None)
        with pytest.raises(CrawlNotFoundError, match="^Crawl not found$"):
            await store.asearch_markdown(query="needle", owner=None, crawl_id="missing")
        for mode in ("lexical", "vector", "hybrid"):
            with pytest.raises(CrawlNotFoundError, match="^Crawl not found$"):
                await _search(store, "needle", mode=mode, vector=_vector(1), crawl_id="missing")
        with store.engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM sqlite_master WHERE name IN ('crawl_runs','crawl_pages')"
                ).scalar_one()
                == 0
            )
        assert not any(
            sql.startswith(("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE"))
            for sql in statements
        )
    finally:
        event.remove(store.engine, "before_cursor_execute", record_statement)


@pytest.mark.asyncio
async def test_crawl_scope_uses_the_scan_connection_with_a_single_connection_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.store as storage

    create_engine = storage.create_engine

    def one_connection(*args, **kwargs):
        return create_engine(*args, pool_size=1, max_overflow=0, pool_timeout=0.1, **kwargs)

    monkeypatch.setattr(storage, "create_engine", one_connection)
    instance = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    try:
        _crawl_collection(instance)
        instance.validate_crawl_scope("crawl-docs", owner=None)
        lexical = await instance.asearch_markdown(
            query="needle",
            owner=None,
            crawl_id="crawl-docs",
            tag="docs",
        )
        assert lexical["total_scanned"] == lexical["returned"] == 3
        for mode in ("lexical", "vector", "hybrid"):
            result = await _search(
                instance,
                "needle",
                mode=mode,
                vector=_vector(1),
                crawl_id="crawl-docs",
                tag="docs",
            )
            assert result.total_scanned == result.returned == 3
    finally:
        await instance.aclose()


@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
def test_real_agent_search_continues_a_crawl_and_restarts_on_source_change(
    store,
    monkeypatch,
    mode,
):
    from contextlib import nullcontext
    import json
    import shlex

    from typer.testing import CliRunner

    from app.schemas import AgentEnvelope
    from scripts import mdwb_cli

    _, pages = _crawl_collection(store)
    _capture(store, "outside", "# Topic\nneedle\n", tags=["docs"], index=True)
    client = _search_client(store, monkeypatch)
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    monkeypatch.setattr(mdwb_cli, "_client", lambda *a, **kw: nullcontext(client))
    runner = CliRunner()
    args = [
        "search",
        "needle",
        "--mode",
        mode,
        "--crawl-id",
        "crawl-docs",
        "--tag",
        "docs",
        "--limit",
        "2",
        "--rank-window",
        "200",
        "--all-captures",
    ]
    first = runner.invoke(mdwb_cli.cli, ["agent", *args])
    assert first.exit_code == 0, first.output
    envelope = AgentEnvelope.model_validate_json(first.stdout)
    (continuation,) = [
        shlex.split(action)
        for action in envelope.next_actions
        if shlex.split(action)[2] == "search"
    ]
    assert "--cursor" in continuation and continuation[-2:] == ["--", "needle"]
    second = runner.invoke(mdwb_cli.cli, continuation[1:])
    assert second.exit_code == 0, second.output
    final_page = AgentEnvelope.model_validate_json(second.stdout)
    assert not any(shlex.split(action)[2] == "search" for action in final_page.next_actions)
    combined = envelope.data["matches"] + final_page.data["matches"]
    assert len(combined) == 3
    assert {hit["job_id"] for hit in combined} == {
        pages[name].job_id for name in ("seed", "article", "paused")
    }
    assert any(shlex.split(action)[2] == "cite" for action in final_page.next_actions)
    # The regular CLI accepts the same page token and preserves the exact quotes.
    plain = runner.invoke(mdwb_cli.cli, [*args, "--cursor", envelope.data["next_cursor"], "--json"])
    assert plain.exit_code == 0, plain.output
    assert json.loads(plain.stdout) == final_page.data
    store._paths_for_job(combined[0]["job_id"]).markdown_path.write_text(
        "changed", encoding="utf-8"
    )
    stale = runner.invoke(mdwb_cli.cli, continuation[1:])
    assert stale.exit_code == 1, stale.output
    failure = AgentEnvelope.model_validate_json(stale.stdout)
    assert (
        failure.diagnostics.error is not None and failure.diagnostics.error.code == "stale_search"
    )
    (restart,) = failure.next_actions
    assert "--cursor" not in shlex.split(restart)
    assert "--crawl-id crawl-docs" in restart and "--tag docs" in restart


def test_public_crawl_search_only_returns_member_captures_and_keeps_empty_scope_empty(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, pages = _crawl_collection(store)
    _capture(store, "outside", "# Outside\nneedle needle needle needle\n", index=True)
    journal = CrawlStore(store)
    journal.create(
        crawl_id="empty",
        owner=None,
        options={},
        limit=32,
        config={"seed_url": "https://example.com/empty", "max_pages": 1, "max_depth": 0},
    )
    client = _search_client(store, monkeypatch)
    expected = {pages[name].job_id for name in ("seed", "article", "paused")}
    for mode in ("lexical", "vector", "hybrid"):
        response = client.post(
            "/jobs/search",
            json={
                "query": "needle",
                "mode": mode,
                "crawl_id": "crawl-docs",
                "tag": "docs",
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["total_scanned"] == 3 and {hit["job_id"] for hit in data["matches"]} == expected
        for hit in data["matches"]:
            source = store.read_markdown(hit["job_id"])
            assert source[hit["match_start"] : hit["match_end"]] == hit["quote"]
            assert hashlib.sha256(source.encode()).hexdigest() == hit["markdown_sha256"]
        empty = client.post(
            "/jobs/search", json={"query": "needle", "mode": mode, "crawl_id": "empty"}
        )
        assert empty.status_code == 200, empty.text
        assert empty.json()["total_scanned"] == 0 and empty.json()["matches"] == []
    alias = client.post(
        "/jobs/search/text",
        json={
            "query": "needle",
            "crawl_id": "crawl-docs",
            "job_id": pages["paused"].job_id,
        },
    )
    assert alias.status_code == 200, alias.text
    assert alias.json()["total_scanned"] == 1
    assert [hit["job_id"] for hit in alias.json()["matches"]] == [pages["paused"].job_id]
    outside_alias = client.post(
        "/jobs/search/text",
        json={
            "query": "needle",
            "crawl_id": "crawl-docs",
            "job_id": "outside",
        },
    )
    assert outside_alias.status_code == 200, outside_alias.text
    assert outside_alias.json()["total_scanned"] == 0 and outside_alias.json()["matches"] == []


def test_public_crawl_search_hides_missing_and_foreign_scopes_before_embedding(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main
    from app.auth import create_api_key

    _crawl_collection(store, owner="owner:alice")
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    client = _search_client(store, monkeypatch, require_key=True)
    embedding_calls: list[str] = []

    async def forbidden_embedding(model, texts):
        embedding_calls.append(model)
        raise AssertionError("Unauthorized or nonexistent crawl must be rejected before embedding")

    monkeypatch.setattr(main, "_embed_texts", forbidden_embedding)
    errors = []
    for mode in ("lexical", "vector", "hybrid"):
        for key, crawl_id in ((bob, "crawl-docs"), (alice, "missing"), (bob, "' OR 1=1 --")):
            response = client.post(
                "/jobs/search",
                json={
                    "query": "needle",
                    "mode": mode,
                    "crawl_id": crawl_id,
                },
                headers={main.settings.API_KEY_HEADER: key},
            )
            assert response.status_code == 404, response.text
            errors.append(response.json())
    assert errors and all(error == errors[0] for error in errors)
    assert embedding_calls == []
    for crawl_id in ("", "x" * 129):
        response = client.post(
            "/jobs/search",
            json={
                "query": "needle",
                "crawl_id": crawl_id,
            },
            headers={main.settings.API_KEY_HEADER: alice},
        )
        assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"all": False},
        {"job_id": "one", "all": True},
        {"job_id": "one", "crawl_id": "crawl"},
        {"all": True, "limit": 0},
        {"all": True, "limit": 6},
        {"job_id": ""},
    ],
)
def test_bounded_rebuild_rejects_invalid_scope_and_batch_size_before_provider(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict,
) -> None:
    import app.main as main

    client = _search_client(store, monkeypatch)
    calls = []

    async def forbidden_provider(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Invalid rebuild request reached an embedding provider")

    monkeypatch.setattr(main, "_embed_texts", forbidden_provider)
    response = client.post("/embeddings/rebuild", json=payload)
    assert response.status_code == 422, response.text
    assert calls == []


def test_bounded_rebuild_authorizes_capture_crawl_and_grant_before_provider(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main
    from app.auth import ResourceOwner, create_api_key

    _, pages = _crawl_collection(store, owner="owner:alice")
    member_ids = [page.job_id for page in pages.values() if page.job_id is not None]
    _ready_for_rebuild(store, member_ids)
    for job_id, owner in (
        ("outside", "owner:alice"),
        ("foreign", "owner:bob"),
        ("anonymous", None),
    ):
        _capture(store, job_id, f"# {job_id}\nSource belonging to {job_id}.\n", owner=owner)
        _ready_for_rebuild(store, [job_id])
    revoked_id = pages["other-tag"].job_id
    assert revoked_id is not None
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
        grant = session.get(ResourceOwner, f"job:{revoked_id}")
        assert grant is not None
        grant.owner_key = "owner:bob"
        session.add(grant)
        session.commit()
    client = _search_client(store, monkeypatch, require_key=True)
    calls = []

    async def provider(model, texts):
        calls.append((model, list(texts)))
        return EMBEDDING_DIM, [_vector(1) for _ in texts], _space()

    monkeypatch.setattr(main, "_embed_texts", provider)
    headers = {main.settings.API_KEY_HEADER: alice}
    assert client.post("/embeddings/rebuild", json={"all": True}).status_code == 401
    for key, payload, expected in (
        (bob, {"crawl_id": "crawl-docs"}, 404),
        (alice, {"crawl_id": "missing"}, 404),
        (alice, {"job_id": "foreign"}, 404),
        (alice, {"job_id": "missing"}, 404),
        (alice, {"job_id": revoked_id}, 404),
        (alice, {"job_id": pages["failed"].job_id}, 409),
    ):
        response = client.post(
            "/embeddings/rebuild",
            json=payload,
            headers={main.settings.API_KEY_HEADER: key},
        )
        assert response.status_code == expected, response.text
    assert calls == []

    response = client.post(
        "/embeddings/rebuild", json={"crawl_id": "crawl-docs", "limit": 5}, headers=headers
    )
    assert response.status_code == 200, response.text
    expected = {pages[name].job_id for name in ("seed", "article", "paused")}
    assert {item["job_id"] for item in response.json()["items"]} == expected
    assert all(item["status"] == "rebuilt" for item in response.json()["items"])
    assert response.json()["next_cursor"] is None
    assert len(calls) == len(expected)

    corpus = client.post("/embeddings/rebuild", json={"all": True, "limit": 5}, headers=headers)
    assert corpus.status_code == 200, corpus.text
    assert {item["job_id"] for item in corpus.json()["items"]} == expected | {"outside"}
    foreign = client.post(
        "/embeddings/rebuild",
        json={"all": True, "limit": 5},
        headers={main.settings.API_KEY_HEADER: bob},
    )
    assert foreign.status_code == 200, foreign.text
    assert [item["job_id"] for item in foreign.json()["items"]] == ["foreign"]
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    anonymous = client.post("/embeddings/rebuild", json={"all": True, "limit": 5})
    assert anonymous.status_code == 200, anonymous.text
    assert [item["job_id"] for item in anonymous.json()["items"]] == ["anonymous"]


def test_bounded_rebuild_cursor_pins_completion_cutoff_keyset_and_default_model(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    base = datetime.now(timezone.utc) - timedelta(minutes=1)
    for job_id in ("first", "second", "third"):
        _capture(store, job_id, f"# {job_id}\nCanonical source {job_id}.\n")
        _ready_for_rebuild(
            store, [job_id], started_at=base, finished_at=base + timedelta(seconds=1)
        )
    _capture(store, "late", "# Late\nStill capturing when enumeration starts.\n", state="CAPTURING")
    _ready_for_rebuild(store, ["late"], started_at=base)
    client = _search_client(store, monkeypatch)
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            embedders=replace(main.settings.embedders, default_model="hash-bucket-v1"),
        ),
    )
    calls = []

    async def provider(model, texts):
        calls.append((model, list(texts)))
        return EMBEDDING_DIM, [_vector(1) for _ in texts], _space()

    monkeypatch.setattr(main, "_embed_texts", provider)
    first = client.post("/embeddings/rebuild", json={"all": True})
    assert first.status_code == 200, first.text
    first_page = first.json()
    assert first_page["model"] == "hash-bucket-v1"
    assert [item["job_id"] for item in first_page["items"]] == ["first"]
    cursor = first_page["next_cursor"]
    assert cursor
    # Both an old admission completing now and a brand-new run must remain
    # outside this traversal. Updating index metadata must not reorder it.
    with store.session() as session:
        late = session.get(RunRecord, "late")
        assert late is not None
        late.status = "DONE"
        late.finished_at = datetime.now(timezone.utc)
        session.add(late)
        session.commit()
    _capture(store, "new", "# New\nCaptured after the first rebuild batch.\n")
    _ready_for_rebuild(store, ["new"])
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            embedders=replace(main.settings.embedders, default_model="openai-compatible"),
        ),
    )
    changed_model = client.post(
        "/embeddings/rebuild",
        json={
            "all": True,
            "cursor": cursor,
            "model": "openai-compatible",
        },
    )
    assert changed_model.status_code == 400, changed_model.text
    assert len(calls) == 1
    selected = ["first"]
    while cursor is not None:
        response = client.post("/embeddings/rebuild", json={"all": True, "cursor": cursor})
        assert response.status_code == 200, response.text
        batch = response.json()
        assert batch["model"] == "hash-bucket-v1" and len(batch["items"]) == 1
        assert all(
            item["model"] == "hash-bucket-v1" and item["status"] == "rebuilt"
            for item in batch["items"]
        )
        selected.extend(item["job_id"] for item in batch["items"])
        cursor = batch["next_cursor"]
    assert selected == ["first", "second", "third"]
    assert len(calls) == 3 and all(model == "hash-bucket-v1" for model, _ in calls)


@pytest.mark.parametrize(
    ("failure", "error_code"),
    [
        ("provider", "embedding_failed"),
        ("cardinality", "embedding_failed"),
        ("source-change", "source_changed"),
        ("publication", "persistence_failed"),
    ],
)
def test_bounded_rebuild_failure_keeps_prior_vectors_bindings_and_metadata(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    error_code: str,
) -> None:
    import app.main as main
    from uuid import uuid4

    _capture(store, "atomic-rebuild", "# Guide\nAn existing searchable fact.\n")
    _ready_for_rebuild(store, ["atomic-rebuild"])
    _bind(store, "atomic-rebuild", _vector(1))
    before = _saved_index(store, "atomic-rebuild")
    private_detail = uuid4().hex
    client = _search_client(store, monkeypatch)

    async def provider(model, texts):
        if failure == "provider":
            raise RuntimeError(private_detail)
        if failure == "source-change":
            store._paths_for_job("atomic-rebuild").markdown_path.write_text(
                "# Guide\nA newer source revision published during embedding.\n",
                encoding="utf-8",
            )
        vectors = [] if failure == "cardinality" else [_vector(0, 1) for _ in texts]
        return EMBEDDING_DIM, vectors, _space()

    def fail_publication(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO section_embeddings "):
            raise RuntimeError(private_detail)

    monkeypatch.setattr(main, "_embed_texts", provider)
    if failure == "publication":
        event.listen(store.engine, "before_cursor_execute", fail_publication)
    try:
        response = client.post("/embeddings/rebuild", json={"job_id": "atomic-rebuild"})
    finally:
        if failure == "publication":
            event.remove(store.engine, "before_cursor_execute", fail_publication)
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(result["items"]) == 1 and result["next_cursor"] is None
    item = result["items"][0]
    assert item["job_id"] == "atomic-rebuild" and item["status"] == "failed"
    assert item["stored"] == item["replaced"] == 0
    assert item["error_code"] == error_code and item["error"]
    assert private_detail not in response.text
    assert _saved_index(store, "atomic-rebuild") == before


def test_bounded_rebuild_empty_canonical_source_clears_without_loading_provider(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main

    _capture(store, "empty-rebuild", "# Guide\nPreviously searchable instructions.\n")
    _ready_for_rebuild(store, ["empty-rebuild"])
    _bind(store, "empty-rebuild", _vector(1))
    empty = (
        "<!-- metadata only -->\n## Links Appendix\n<!-- links-appendix: generated -->\nhidden\n"
    )
    store._paths_for_job("empty-rebuild").markdown_path.write_text(empty, encoding="utf-8")
    client = _search_client(store, monkeypatch)
    calls = []

    async def forbidden_provider(*args, **kwargs):
        calls.append(args)
        raise AssertionError("An empty canonical replacement needs no embedding provider")

    monkeypatch.setattr(main, "_embed_texts", forbidden_provider)
    response = client.post("/embeddings/rebuild", json={"job_id": "empty-rebuild"})
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["status"] == "rebuilt" and item["stored"] == 0 and item["replaced"] == 1
    assert item["markdown_sha256"] == hashlib.sha256(empty.encode()).hexdigest()
    assert calls == []
    assert _saved_index(store, "empty-rebuild") == ((), (), (), (None, None))


@pytest.mark.parametrize(
    ("source", "error_code"),
    [
        ("passage-limit", "source_too_large"),
        ("byte-limit", "source_too_large"),
        ("invalid-utf8", "source_unavailable"),
    ],
)
def test_bounded_rebuild_refuses_unsafe_source_before_provider_without_losing_index(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    error_code: str,
) -> None:
    import app.main as main

    _capture(store, "source-limit", "# Guide\nAn existing indexed source.\n")
    _ready_for_rebuild(store, ["source-limit"])
    _bind(store, "source-limit", _vector(1))
    before = _saved_index(store, "source-limit")
    data = (
        "".join(f"# Section {index}\nVisible fact.\n" for index in range(1025)).encode()
        if source == "passage-limit"
        else b"x" * (4 * 1024 * 1024 + 1)
        if source == "byte-limit"
        else b"\xff"
    )
    store._paths_for_job("source-limit").markdown_path.write_bytes(data)
    client = _search_client(store, monkeypatch)
    calls = []

    async def forbidden_provider(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Invalid canonical source reached an embedding provider")

    monkeypatch.setattr(main, "_embed_texts", forbidden_provider)
    response = client.post("/embeddings/rebuild", json={"job_id": "source-limit"})
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["status"] == "failed" and item["error_code"] == error_code
    assert item["stored"] == item["replaced"] == 0
    assert calls == [] and _saved_index(store, "source-limit") == before


@pytest.mark.asyncio
async def test_bounded_rebuild_cancelled_request_drains_atomic_write_and_retains_io_slot(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    import app.main as main

    _capture(store, "cancel-rebuild", "# Guide\nA source whose replacement is admitted.\n")
    _ready_for_rebuild(store, ["cancel-rebuild"])
    _bind(store, "cancel-rebuild", _vector(0, 1))
    before = _saved_index(store, "cancel-rebuild")
    entered, release, finished, second_started = (threading.Event() for _ in range(4))
    replace_index = store.replace_rebuilt_embeddings

    def blocked_write(**kwargs):
        entered.set()
        assert release.wait(5)
        result = replace_index(**kwargs)
        finished.set()
        return result

    async def provider(model, texts):
        return EMBEDDING_DIM, [_vector(1) for _ in texts], _space()

    store._io_semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    monkeypatch.setattr(main, "_embed_texts", provider)
    monkeypatch.setattr(store, "replace_rebuilt_embeddings", blocked_write)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        request = asyncio.create_task(
            client.post("/embeddings/rebuild", json={"job_id": "cancel-rebuild"})
        )
        second = None
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            request.cancel()
            await asyncio.sleep(0)
            request.cancel()
            second = asyncio.create_task(store._run_file_io(second_started.set))
            await asyncio.sleep(0.03)
            assert not request.done() and not finished.is_set()
            assert store._io_semaphore.locked() and not second_started.is_set()
            assert _saved_index(store, "cancel-rebuild") == before
        finally:
            release.set()
            await asyncio.gather(request, return_exceptions=True)
            if second is not None:
                await second
        with pytest.raises(asyncio.CancelledError):
            await request
    assert finished.is_set() and second_started.is_set()
    assert not store._io_semaphore.locked()
    assert _saved_index(store, "cancel-rebuild") != before
    total, matches = store.search_section_embeddings(
        job_id="cancel-rebuild", vector=_vector(1), top_k=1
    )
    assert total == 1 and matches[0].similarity == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["vector", "hybrid"])
async def test_persisted_source_index_keeps_semantic_hits_without_literal_terms(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    import app.source_index as source_index
    import app.store as store_module

    documents = {
        "semantic": "# Orbit\nThe path of the planet is elliptical.\n",
        "literal": "# Needle\nA needle is explicitly mentioned here.\n",
    }
    for job_id, markdown in documents.items():
        _capture(store, job_id, markdown)
    _bind(store, "semantic", _vector(1))
    _bind(store, "literal", _vector(0, 1))
    # A prior literal search indexes both documents, including its nonmatch.
    lexical = store.search_markdown(query="needle", owner=None)
    assert [hit["job_id"] for hit in lexical["matches"]] == ["literal"]
    request = RetrievalRequest.model_validate(
        {"query": "needle", "mode": mode, "model": "hash-bucket-v1"}
    )
    expected = await retrieve(
        store, request, owner=None, query_vector=_vector(1), embedding_space=_space()
    )
    reads = []
    original = retrieval._read_markdown

    def canonical_read(active_store, job_id, **kwargs):
        reads.append(job_id)
        return original(active_store, job_id, **kwargs)

    def no_reparse(*args, **kwargs):
        raise AssertionError("Warm semantic retrieval reparsed unchanged source sections")

    monkeypatch.setattr(retrieval, "_read_markdown", canonical_read)
    monkeypatch.setattr(source_index, "_source_evidence", no_reparse)
    monkeypatch.setattr(store_module, "_extract_sections_for_embedding", no_reparse)
    monkeypatch.setattr(retrieval, "_extract_sections_for_embedding", no_reparse)
    result = await retrieve(
        store, request, owner=None, query_vector=_vector(1), embedding_space=_space()
    )
    assert result.model_dump() == expected.model_dump()
    assert set(reads) == set(documents), "Vector candidates cannot be excluded by literal FTS terms"
    assert result.total_scanned == 2 and result.unreadable == result.stale == result.unindexed == 0
    semantic = next(hit for hit in result.matches if hit.job_id == "semantic")
    assert semantic.vector_rank == 1 and semantic.vector_similarity == 1
    assert semantic.lexical_rank is None and "needle" not in documents[semantic.job_id].lower()
    for hit in result.matches:
        markdown = documents[hit.job_id]
        assert hit.quote == markdown[hit.match_start : hit.match_end]
        assert hit.markdown_sha256 == hashlib.sha256(markdown.encode()).hexdigest()
