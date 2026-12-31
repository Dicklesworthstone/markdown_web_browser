"""Section embedding persistence, ranking, idempotent re-embedding, and across-run search."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Iterator

from fastapi.testclient import TestClient
import httpx
import pytest

from app.embedders import HashBucketEmbedder, get_embedder
from app.embeddings import (
    EMBEDDING_DIM,
    EmbeddingMatch,
    SectionEmbedding,
    get_run_embedding_meta,
    search_embeddings,
    search_embeddings_across_runs,
    upsert_embeddings,
)
from app.jobs import _parse_markdown_sections
from app.store import StorageConfig, Store


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    instance = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    for job_id in ("first", "other' OR 1=1 --"):
        instance.allocate_run(
            job_id=job_id,
            url=f"https://example.com/{len(job_id)}",
            started_at=datetime.now(timezone.utc),
        )
    try:
        yield instance
    finally:
        instance.engine.dispose()


def _vector(x: float, y: float) -> list[float]:
    return [x, y] + [0.0] * (EMBEDDING_DIM - 2)


def test_persisted_ranking_matches_independent_geometry(store: Store) -> None:
    store.upsert_embeddings(
        run_id="first",
        sections=[
            SectionEmbedding("same-direction", 0, 1, _vector(3, 4)),
            SectionEmbedding("vertical", 2, 3, _vector(0, 10)),
            SectionEmbedding("horizontal", 4, 5, _vector(10, 0)),
        ],
    )
    query = _vector(6, 8)
    total, matches = store.search_section_embeddings(job_id="first", vector=query, top_k=2)
    assert total == 3
    assert [match.section_id for match in matches] == ["same-direction", "vertical"]
    assert [match.similarity for match in matches] == pytest.approx([1.0, 0.8], abs=1e-6)
    assert [match.distance for match in matches] == pytest.approx([0.0, 0.2], abs=1e-6)
    assert [(match.tile_start, match.tile_end) for match in matches] == [(0, 1), (2, 3)]
    assert query == _vector(6, 8)


def test_upsert_replaces_one_section_and_keeps_runs_isolated(store: Store) -> None:
    other_id = "other' OR 1=1 --"
    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("intro", 0, 1, _vector(1, 0))]
    )
    store.upsert_embeddings(
        run_id=other_id, sections=[SectionEmbedding("other", 9, 10, _vector(1, 0))]
    )
    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("intro", 3, 4, _vector(0, 1))]
    )
    reopened = Store(store.config)
    try:
        total, first = reopened.search_section_embeddings(
            job_id="first", vector=_vector(1, 0), top_k=5
        )
        assert total == 1
        assert [
            (match.section_id, match.tile_start, match.tile_end, match.similarity)
            for match in first
        ] == [("intro", 3, 4, 0.0)]
        total, other = reopened.search_section_embeddings(
            job_id=other_id, vector=_vector(1, 0), top_k=5
        )
        assert total == 1
        assert [match.section_id for match in other] == ["other"]
        assert other[0].similarity == 1.0
    finally:
        reopened.engine.dispose()


def test_equal_scores_return_unique_stable_matches(store: Store) -> None:
    store.upsert_embeddings(
        run_id="first",
        sections=[
            SectionEmbedding(name, index, index + 1, _vector(1, 0))
            for index, name in enumerate(("charlie", "alpha", "bravo"))
        ],
    )
    total, matches = store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=2)
    assert total == 3
    assert len(matches) == 2
    assert len({match.section_id for match in matches}) == 2
    assert {match.section_id for match in matches} <= {"charlie", "alpha", "bravo"}
    assert all(match.similarity == 1.0 and match.distance == 0.0 for match in matches)
    assert store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=2) == (
        total,
        matches,
    )


@pytest.mark.parametrize("query", [[], [1.0] * (EMBEDDING_DIM - 1), [0.0] * EMBEDDING_DIM])
def test_invalid_queries_are_rejected(store: Store, query: list[float]) -> None:
    with pytest.raises(ValueError, match="embedding length|all zeros"):
        store.search_section_embeddings(job_id="first", vector=query, top_k=1)


@pytest.mark.parametrize("top_k", [0, -1])
def test_nonpositive_result_limit_is_rejected(store: Store, top_k: int) -> None:
    with pytest.raises(ValueError, match="top_k must be a positive integer"):
        store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=top_k)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_values_are_refused_before_storage_or_search(store: Store, value: float) -> None:
    vector = _vector(value, 0)
    with pytest.raises(ValueError, match="finite"):
        store.upsert_embeddings(
            run_id="first", sections=[SectionEmbedding("invalid", 0, 1, vector)]
        )
    with pytest.raises(ValueError, match="finite"):
        store.search_section_embeddings(job_id="first", vector=vector, top_k=1)
    assert store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=5) == (0, [])


def test_invalid_batch_rolls_back_valid_prefix(store: Store) -> None:
    with pytest.raises(ValueError, match="embedding length"):
        store.upsert_embeddings(
            run_id="first",
            sections=[
                SectionEmbedding("valid-prefix", 0, 1, _vector(1, 0)),
                SectionEmbedding("bad-dimension", 2, 3, [1.0]),
            ],
        )
    assert store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=5) == (0, [])


def test_invalid_replacement_preserves_existing_section(store: Store) -> None:
    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("original", 0, 1, _vector(1, 0))]
    )
    with pytest.raises(ValueError, match="embedding length"):
        store.upsert_embeddings(
            run_id="first",
            sections=[
                SectionEmbedding("original", 8, 9, _vector(0, 1)),
                SectionEmbedding("invalid", 10, 11, [1.0]),
            ],
        )
    total, matches = store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=5)
    assert total == 1
    assert [
        (match.section_id, match.tile_start, match.tile_end, match.similarity) for match in matches
    ] == [("original", 0, 1, 1.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_write", [False, True])
async def test_embedding_replacement_rolls_back_if_run_metadata_write_fails(
    store: Store, async_write: bool
) -> None:
    """Vector rows and their run metadata must survive or roll back together."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("original", 0, 1, _vector(1, 0))]
    )

    def fail_run_update(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE runs SET"):
            raise RuntimeError("injected metadata write failure")

    event.listen(Engine, "before_cursor_execute", fail_run_update)
    try:
        replacement = [
            SectionEmbedding(
                "replacement",
                5,
                6,
                [1.0] + [0.0] * 383,
                model="sentence-transformers",
                dim=384,
            )
        ]
        with pytest.raises(RuntimeError, match="injected metadata write failure"):
            if async_write:
                await store.aupsert_embeddings(run_id="first", sections=replacement)
            else:
                store.upsert_embeddings(run_id="first", sections=replacement)
    finally:
        event.remove(Engine, "before_cursor_execute", fail_run_update)

    reopened = Store(store.config)
    try:
        run = reopened.fetch_run("first")
        assert run is not None
        assert (run.embedding_model, run.embedding_dim) == ("hash-bucket-v1", 1536)
        total, matches = reopened.search_section_embeddings(
            job_id="first", vector=_vector(1, 0), top_k=5, model="hash-bucket-v1"
        )
        assert total == 1
        assert [(match.section_id, match.similarity) for match in matches] == [("original", 1.0)]
    finally:
        reopened.engine.dispose()
        await store.async_engine.dispose()


@pytest.mark.parametrize("mismatch", ["model", "dimension", "missing_metadata"])
def test_append_rejects_incompatible_existing_embedding_space(store: Store, mismatch: str) -> None:
    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("original", 0, 1, _vector(1, 0))]
    )
    model = "other-model" if mismatch == "model" else "hash-bucket-v1"
    vector = [1.0] + [0.0] * 383 if mismatch == "dimension" else _vector(0, 1)
    if mismatch == "missing_metadata":
        with store.session() as session:
            session.connection().exec_driver_sql(
                "DELETE FROM section_embedding_meta WHERE run_id = ?", ("first",)
            )
            session.commit()

    with store.session() as session:
        with pytest.raises(ValueError, match="Incompatible|metadata"):
            upsert_embeddings(
                session=session,
                run_id="first",
                sections=[SectionEmbedding("new-section", 2, 3, vector, model=model)],
                replace_run=False,
            )

    with store.session() as session:
        rows = (
            session.connection()
            .exec_driver_sql(
                "SELECT section_id FROM section_embeddings WHERE run_id = ?", ("first",)
            )
            .fetchall()
        )
    assert [row[0] for row in rows] == ["original"]


def test_http_reembedding_backend_failure_preserves_searchable_index(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider failure after a valid prefix cannot erase the prior index."""
    import app.embedders as embedders
    import app.main as main_mod

    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("original", 0, 1, _vector(1, 0))]
    )

    class FailingEmbedder(HashBucketEmbedder):
        dim = 1536

        def embed(self, text: str) -> list[float]:
            if text == "backend failure":
                raise RuntimeError("injected provider outage")
            return _vector(0, 1)

    monkeypatch.setitem(embedders._EMBEDDERS, "hash-bucket-v1", FailingEmbedder())
    monkeypatch.setattr(main_mod, "store", store)
    response = TestClient(main_mod.app).post(
        "/jobs/first/embeddings/store",
        json={"sections": ["valid prefix", "backend failure"], "replace": True},
    )
    assert response.status_code == 503, response.text

    reopened = Store(store.config)
    try:
        run = reopened.fetch_run("first")
        assert run is not None
        assert (run.embedding_model, run.embedding_dim) == ("hash-bucket-v1", 1536)
        total, matches = reopened.search_section_embeddings(
            job_id="first", vector=_vector(1, 0), top_k=5
        )
        assert total == 1
        assert [match.section_id for match in matches] == ["original"]
    finally:
        reopened.engine.dispose()


def _stored_index(store: Store, job_id: str) -> tuple:
    from app.store import RunRecord

    with store.session() as session:
        run = session.get(RunRecord, job_id)
        return (
            (run.embedding_model, run.embedding_dim) if run else None,
            *(
                tuple(
                    tuple(row)
                    for row in session.connection().exec_driver_sql(
                        f"SELECT * FROM {table} WHERE run_id = ? ORDER BY section_id",
                        (job_id,),
                    )
                )
                for table in (
                    "section_embeddings",
                    "section_embedding_meta",
                    "section_embedding_sources",
                )
            ),
        )


@pytest.mark.parametrize("race", ["source", "deleted", "revoked", "reused-id", "stale-input"])
def test_automatic_indexing_never_publishes_for_a_superseded_capture(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
) -> None:
    import app.embedders as embedders
    from app.auth import ResourceOwner, queued_owner
    from app.retrieval import IndexRebuildError
    from app.store import RunRecord

    article = "# Old revision\nOutdated rates.\n"
    store.write_markdown(job_id="first", content=article)
    if race == "revoked":
        with store.session() as session:
            record = session.get(RunRecord, "first")
            assert record
            record.owner_key = "owner:alice"
            session.add(record)
            session.add(ResourceOwner(resource="job:first", owner_key=record.owner_key))
            session.commit()
    current = [_stored_index(store, "first")]

    class RacingEmbedder(HashBucketEmbedder):
        def embed_batch(self, texts):
            if race == "source":
                # A same-size replacement must still invalidate this result.
                store.write_markdown(
                    job_id="first", content=article.replace("Old", "New"), index_sections=False
                )
                store.upsert_embeddings(
                    run_id="first",
                    sections=[SectionEmbedding("new", 0, 0, _vector(1, 0))],
                )
            elif race == "revoked":
                with store.session() as session:
                    grant = session.get(ResourceOwner, "job:first")
                    assert grant
                    session.delete(grant)
                    session.commit()
            elif race == "stale-input":
                pytest.fail("Do not send stale Markdown to the embedding provider")
            else:
                assert store.delete_run("first")
                if race == "reused-id":
                    store.allocate_run(
                        job_id="first",
                        url="https://example.com/new",
                        started_at=datetime.now(timezone.utc),
                    )
                    store.write_markdown(job_id="first", content=article, index_sections=False)
            current.append(_stored_index(store, "first"))
            return [_vector(0, 1) for _ in texts]

    monkeypatch.setitem(embedders._EMBEDDERS, "hash-bucket-v1", RacingEmbedder())
    with queued_owner("owner:alice" if race == "revoked" else None):
        with pytest.raises(IndexRebuildError) as changed:
            store.index_markdown(
                job_id="first", markdown="wrong" if race == "stale-input" else article
            )
    assert changed.value.status_code == (404 if race in {"revoked", "deleted"} else 409)
    assert len(current) == (1 if race == "stale-input" else 2)
    assert _stored_index(store, "first") == current[-1]


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("race", ["source", "deleted", "revoked", "reused-id"])
def test_http_index_publication_rechecks_current_run_and_revision(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
    replace: bool,
) -> None:
    import app.embedders as embedders
    import app.main as main
    from app.auth import AuthContext, ResourceOwner
    from app.store import RunRecord

    store.write_markdown(job_id="first", content="# Guide\nOriginal instructions.\n")
    if race == "revoked":
        actor = AuthContext(1, "Alice", "alice", 100, "alice")
        monkeypatch.setattr(main, "authenticate", lambda *args: actor)
        with store.session() as session:
            run = session.get(RunRecord, "first")
            assert run is not None and actor.owner_key is not None
            run.owner_key = actor.owner_key
            session.add(run)
            session.add(ResourceOwner(resource="job:first", owner_key=actor.owner_key))
            session.commit()
    published = []

    class RacingEmbedder(HashBucketEmbedder):
        def embed_batch(self, texts):
            # A separate transaction wins while provider input is in flight.
            if race == "source":
                store._paths_for_job("first").markdown_path.write_text(
                    "# Guide\nNew instructions.\n",
                    encoding="utf-8",
                )
                store.upsert_embeddings(
                    run_id="first",
                    sections=[SectionEmbedding("new", 0, 0, _vector(1, 0))],
                )
            elif race == "revoked":
                with store.session() as session:
                    grant = session.get(ResourceOwner, "job:first")
                    assert grant is not None
                    session.delete(grant)
                    session.commit()
            else:
                assert store.delete_run("first")
                if race == "reused-id":
                    store.allocate_run(
                        job_id="first",
                        url="https://example.com/replacement",
                        started_at=datetime.now(timezone.utc),
                    )
            published.append(_stored_index(store, "first"))
            return [_vector(0, 1) for _ in texts]

    monkeypatch.setattr(main, "store", store)
    monkeypatch.setitem(embedders._EMBEDDERS, "hash-bucket-v1", RacingEmbedder())
    payload = {"replace": replace}
    if race != "source":
        payload["sections"] = ["Custom input"]
    response = TestClient(main.app).post("/jobs/first/embeddings/store", json=payload)
    assert len(published) == 1
    assert response.status_code == (409 if race in {"source", "reused-id"} else 404), response.text
    assert _stored_index(store, "first") == published[0]


@pytest.mark.parametrize("target", ["missing", "canonical-limit", "custom-limit", "byte-limit"])
def test_http_index_rejects_missing_or_unbounded_input_before_embedding(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    import app.main as main
    import app.retrieval as retrieval

    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(retrieval, "MAX_INDEX_REBUILD_SECTIONS", 2)
    monkeypatch.setattr(retrieval, "MAX_MARKDOWN_BYTES", 128)
    store.write_markdown(job_id="first", content="# One\nFirst.\n# Two\nSecond.\n# Three\nThird.\n")
    before = _stored_index(store, "first")
    attempted = []

    async def provider(model, texts):
        attempted.append(texts)
        return EMBEDDING_DIM, [_vector(1, 0) for _ in texts], "a" * 64

    monkeypatch.setattr(main, "_embed_texts", provider)
    job_id = "absent" if target == "missing" else "first"
    sections = {
        "missing": ["custom"],
        "canonical-limit": None,
        "custom-limit": ["a", "b", "c"],
        "byte-limit": ["é" * 40, "é" * 40],
    }[target]
    response = TestClient(main.app).post(
        f"/jobs/{job_id}/embeddings/store",
        json={"replace": True, "sections": sections},
    )
    assert response.status_code == (404 if target == "missing" else 413), response.text
    assert attempted == []
    assert _stored_index(store, "first") == before
    assert _stored_index(store, "absent") == (None, (), (), ())


def test_http_empty_index_replacement_rolls_back_if_run_metadata_cannot_be_cleared(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as main
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    monkeypatch.setattr(main, "store", store)
    store.write_markdown(job_id="first", content="# Guide\nOriginal instructions.\n")
    before = _stored_index(store, "first")
    store._paths_for_job("first").markdown_path.write_text("", encoding="utf-8")
    failed = []

    def reject_metadata(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE runs SET embedding_model"):
            failed.append(statement)
            raise RuntimeError("injected metadata failure")

    event.listen(Engine, "before_cursor_execute", reject_metadata)
    try:
        response = TestClient(main.app, raise_server_exceptions=False).post(
            "/jobs/first/embeddings/store",
            json={"replace": True},
        )
    finally:
        event.remove(Engine, "before_cursor_execute", reject_metadata)
    assert failed and response.status_code == 500
    assert _stored_index(store, "first") == before


@pytest.mark.parametrize("replace", [False, True])
def test_http_reembedding_honors_append_and_replace(
    store: Store, monkeypatch: pytest.MonkeyPatch, replace: bool
) -> None:
    import app.main as main_mod

    store.upsert_embeddings(
        run_id="first",
        sections=[
            SectionEmbedding("first-0", 0, 1, _vector(1, 0)),
            SectionEmbedding("untouched", 8, 9, _vector(0, 1)),
        ],
    )
    monkeypatch.setattr(main_mod, "store", store)
    client = TestClient(main_mod.app)
    for _ in range(2):
        response = client.post(
            "/jobs/first/embeddings/store",
            json={
                "sections": ["Security authentication token", "Pricing plan"],
                "replace": replace,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["stored"] == 2
        assert response.json()["replaced"] == (2 if replace else 0)

    reopened = Store(store.config)
    try:
        total, matches = reopened.search_section_embeddings(
            job_id="first", vector=_vector(1, 0), top_k=5
        )
        expected = {"first-0", "first-1"} if replace else {"first-0", "first-1", "untouched"}
        assert total == len(expected)
        assert {match.section_id for match in matches} == expected
        assert len(matches) == len(expected)
        if not replace:
            untouched = next(match for match in matches if match.section_id == "untouched")
            assert (untouched.tile_start, untouched.tile_end) == (8, 9)
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize("replace", [False, True])
def test_http_embedding_model_change_requires_explicit_replacement(
    store: Store, monkeypatch: pytest.MonkeyPatch, replace: bool
) -> None:
    import app.embedders as embedders
    import app.main as main_mod

    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("original", 0, 1, _vector(1, 0))]
    )

    class SmallEmbedder:
        dim = 384

        def embed(self, text: str) -> list[float]:
            return [1.0] + [0.0] * 383

        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [self.embed(text) for text in texts]

    monkeypatch.setitem(embedders._EMBEDDERS, "sentence-transformers", SmallEmbedder())
    monkeypatch.setattr(main_mod, "store", store)
    response = TestClient(main_mod.app).post(
        "/jobs/first/embeddings/store",
        json={"model": "sentence-transformers", "sections": ["New model"], "replace": replace},
    )
    assert response.status_code == (200 if replace else 400), response.text
    if not replace:
        assert "replace=True" in response.json()["detail"]

    reopened = Store(store.config)
    try:
        run = reopened.fetch_run("first")
        assert run is not None
        expected_model, expected_dim = (
            ("sentence-transformers", 384) if replace else ("hash-bucket-v1", 1536)
        )
        assert (run.embedding_model, run.embedding_dim) == (expected_model, expected_dim)
        total, matches = reopened.search_section_embeddings(
            job_id="first",
            vector=[1.0] + [0.0] * (expected_dim - 1),
            top_k=5,
            model=expected_model,
        )
        assert total == 1
        assert [match.section_id for match in matches] == (["first-0"] if replace else ["original"])
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_write", [False, True])
async def test_run_metadata_uses_the_last_duplicate_section(
    store: Store, async_write: bool
) -> None:
    sections = [
        SectionEmbedding("same-id", 0, 1, _vector(1, 0), model="hash-bucket-v1"),
        SectionEmbedding(
            "same-id", 5, 6, [1.0] + [0.0] * 383, model="sentence-transformers", dim=384
        ),
    ]
    try:
        if async_write:
            await store.aupsert_embeddings(run_id="first", sections=sections)
        else:
            store.upsert_embeddings(run_id="first", sections=sections)
        run = store.fetch_run("first")
        assert run is not None
        assert (run.embedding_model, run.embedding_dim) == ("sentence-transformers", 384)
        total, matches = store.search_section_embeddings(
            job_id="first", vector=[1.0] + [0.0] * 383, top_k=5, model="sentence-transformers"
        )
        assert total == 1
        assert [(match.section_id, match.tile_start, match.tile_end) for match in matches] == [
            ("same-id", 5, 6)
        ]
    finally:
        await store.async_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_write", [False, True])
@pytest.mark.parametrize("space", ["compatible", "other_model", "other_dimension"])
async def test_concurrent_incremental_writers_preserve_one_embedding_space(
    store: Store, async_write: bool, space: str
) -> None:
    """Independent connections append together or reject an incompatible writer."""
    import asyncio

    other = Store(store.config)
    other_model = "openai-compatible" if space == "other_model" else "hash-bucket-v1"
    other_vector = [1.0] + [0.0] * 383 if space == "other_dimension" else _vector(0, 1)
    sections = [
        SectionEmbedding("first-writer", 0, 1, _vector(1, 0), model="hash-bucket-v1"),
        SectionEmbedding("second-writer", 4, 5, other_vector, model=other_model),
    ]

    async def write(target: Store, section: SectionEmbedding) -> None:
        if async_write:
            await target.aupsert_embeddings(run_id="first", sections=[section], replace_run=False)
        else:
            await asyncio.to_thread(
                target.upsert_embeddings, run_id="first", sections=[section], replace_run=False
            )

    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                write(store, sections[0]), write(other, sections[1]), return_exceptions=True
            ),
            timeout=10,
        )
        if space == "compatible":
            assert results == [None, None]
        else:
            failures = [result for result in results if result is not None]
            assert len(failures) == 1
            assert isinstance(failures[0], ValueError)
            assert "Incompatible embedding space" in str(failures[0])
        successful = {
            section.section_id
            for section, result in zip(sections, results, strict=True)
            if result is None
        }
        run = other.fetch_run("first")
        assert run is not None and run.embedding_dim is not None
        total, matches = other.search_section_embeddings(
            job_id="first",
            vector=[1.0] + [0.0] * (run.embedding_dim - 1),
            top_k=5,
            model=run.embedding_model,
        )
        assert total == len(successful)
        assert {match.section_id for match in matches} == successful
        with other.session() as session:
            rows = (
                session.connection()
                .exec_driver_sql(
                    "SELECT DISTINCT model, dim FROM section_embedding_meta WHERE run_id = ?",
                    ("first",),
                )
                .fetchall()
            )
        assert [tuple(row) for row in rows] == [(run.embedding_model, run.embedding_dim)]
    finally:
        await other.aclose()
        await store.async_engine.dispose()


def _unit_vec(
    dim: int, hot_index: int = 0, secondary_index: int = 1, alpha: float = 0.8
) -> list[float]:
    vec = [0.0] * dim
    vec[hot_index % dim] = alpha
    vec[secondary_index % dim] = math.sqrt(max(0.0, 1.0 - alpha * alpha))
    return vec


def test_equal_score_vectors_do_not_crash_and_break_ties_deterministically(tmp_path: Path) -> None:
    """Identical or equal-similarity vectors must never raise TypeError during tie-breaking."""
    store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    store.allocate_run(
        job_id="tie-run",
        url="https://example.com/ties",
        started_at=datetime.now(timezone.utc),
    )

    identical = _unit_vec(EMBEDDING_DIM, hot_index=0, secondary_index=1, alpha=0.9)
    with store.session() as session:
        upsert_embeddings(
            session=session,
            run_id="tie-run",
            sections=[
                SectionEmbedding(section_id="sec-zeta", tile_start=2, tile_end=3, vector=identical),
                SectionEmbedding(
                    section_id="sec-alpha", tile_start=0, tile_end=1, vector=identical
                ),
                SectionEmbedding(section_id="sec-beta", tile_start=1, tile_end=2, vector=identical),
            ],
        )

    total, matches = store.search_section_embeddings(
        job_id="tie-run",
        vector=identical,
        top_k=3,
    )
    assert total == 3
    assert [m.section_id for m in matches] == ["sec-alpha", "sec-beta", "sec-zeta"]
    assert all(isinstance(m, EmbeddingMatch) for m in matches)


def test_invalid_vectors_and_top_k_rejected_cleanly(tmp_path: Path) -> None:
    """Zero vectors, NaN/Inf, wrong dimensions, and non-positive top_k must raise ValueError."""
    store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    store.allocate_run(
        job_id="val-run",
        url="https://example.com/validate",
        started_at=datetime.now(timezone.utc),
    )
    valid = _unit_vec(EMBEDDING_DIM, 0, 1, 0.7)

    with store.session() as session:
        # All-zero vector rejected on upsert
        with pytest.raises(ValueError, match="all zeros"):
            upsert_embeddings(
                session=session,
                run_id="val-run",
                sections=[
                    SectionEmbedding(
                        section_id="zero",
                        tile_start=0,
                        tile_end=0,
                        vector=[0.0] * EMBEDDING_DIM,
                    )
                ],
            )

        # NaN / Inf rejected on upsert
        nan_vec = list(valid)
        nan_vec[0] = float("nan")
        with pytest.raises(ValueError, match="finite"):
            upsert_embeddings(
                session=session,
                run_id="val-run",
                sections=[
                    SectionEmbedding(section_id="nan", tile_start=0, tile_end=0, vector=nan_vec)
                ],
            )

        inf_vec = list(valid)
        inf_vec[0] = float("inf")
        with pytest.raises(ValueError, match="finite"):
            upsert_embeddings(
                session=session,
                run_id="val-run",
                sections=[
                    SectionEmbedding(section_id="inf", tile_start=0, tile_end=0, vector=inf_vec)
                ],
            )

        # Unsupported dimension rejected on upsert
        with pytest.raises(ValueError, match="supported dimension"):
            upsert_embeddings(
                session=session,
                run_id="val-run",
                sections=[
                    SectionEmbedding(
                        section_id="bad-dim",
                        tile_start=0,
                        tile_end=0,
                        vector=[0.5, 0.5, 0.5],
                    )
                ],
            )

        # Insert valid section so we can test search validation
        upsert_embeddings(
            session=session,
            run_id="val-run",
            sections=[SectionEmbedding(section_id="ok", tile_start=0, tile_end=1, vector=valid)],
        )

        with pytest.raises(ValueError, match="top_k must be a positive integer"):
            search_embeddings(session=session, run_id="val-run", query_vector=valid, top_k=0)

        with pytest.raises(ValueError, match="all zeros"):
            search_embeddings(
                session=session,
                run_id="val-run",
                query_vector=[0.0] * EMBEDDING_DIM,
                top_k=1,
            )

        with pytest.raises(ValueError, match="finite"):
            search_embeddings(session=session, run_id="val-run", query_vector=nan_vec, top_k=1)

        with pytest.raises(ValueError, match="Expected embedding length"):
            search_embeddings(
                session=session,
                run_id="val-run",
                query_vector=_unit_vec(384, 0, 1, 0.8),
                top_k=1,
            )


def test_multi_dimension_embeddings_384_and_incompatible_space_guard(tmp_path: Path) -> None:
    """384-dim embeddings (e.g. sentence-transformers) are stored and searched accurately without mixing spaces."""
    store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    store.allocate_run(
        job_id="st-run",
        url="https://example.com/st",
        started_at=datetime.now(timezone.utc),
    )

    vec_a = _unit_vec(384, hot_index=3, secondary_index=4, alpha=0.95)
    vec_b = _unit_vec(384, hot_index=10, secondary_index=11, alpha=0.95)
    store.upsert_embeddings(
        run_id="st-run",
        model="sentence-transformers",
        sections=[
            SectionEmbedding(
                section_id="pricing",
                tile_start=0,
                tile_end=1,
                vector=vec_a,
                model="sentence-transformers",
                dim=384,
            ),
            SectionEmbedding(
                section_id="security",
                tile_start=2,
                tile_end=3,
                vector=vec_b,
                model="sentence-transformers",
                dim=384,
            ),
        ],
    )

    run_record = store.fetch_run("st-run")
    assert run_record is not None
    assert run_record.embedding_model == "sentence-transformers"
    assert run_record.embedding_dim == 384

    total, matches = store.search_section_embeddings(
        job_id="st-run",
        vector=_unit_vec(384, hot_index=3, secondary_index=4, alpha=0.98),
        top_k=2,
        model="sentence-transformers",
    )
    assert total == 2
    assert matches[0].section_id == "pricing"
    assert matches[0].similarity > 0.95

    # Querying with a 1536-dim vector or wrong model must be rejected cleanly
    with pytest.raises(ValueError, match="Expected embedding length 384"):
        store.search_section_embeddings(
            job_id="st-run",
            vector=_unit_vec(1536, 3, 4, 0.98),
            top_k=1,
        )
    with pytest.raises(ValueError, match="Incompatible embedding model"):
        store.search_section_embeddings(
            job_id="st-run",
            vector=_unit_vec(384, 3, 4, 0.98),
            top_k=1,
            model="hash-bucket-v1",
        )


def test_idempotent_re_embedding_replaces_rows_and_survives_reopen(tmp_path: Path) -> None:
    """Upserting embeddings for the same run replaces prior rows instead of duplicating them."""
    db_path = tmp_path / "runs.db"
    cache_root = tmp_path / "cache"
    store = Store(StorageConfig(cache_root=cache_root, db_path=db_path))
    store.allocate_run(
        job_id="reembed-run",
        url="https://example.com/reembed",
        started_at=datetime.now(timezone.utc),
    )

    store.upsert_embeddings(
        run_id="reembed-run",
        sections=[
            SectionEmbedding(
                section_id="s1", tile_start=0, tile_end=0, vector=_unit_vec(1536, 0, 1)
            ),
            SectionEmbedding(
                section_id="s2", tile_start=1, tile_end=1, vector=_unit_vec(1536, 2, 3)
            ),
            SectionEmbedding(
                section_id="s3", tile_start=2, tile_end=2, vector=_unit_vec(1536, 4, 5)
            ),
        ],
    )
    total_before, _ = store.search_section_embeddings(
        job_id="reembed-run", vector=_unit_vec(1536, 0, 1), top_k=5
    )
    assert total_before == 3

    # Re-embed with only 2 sections; prior 3 rows must be replaced cleanly
    store.upsert_embeddings(
        run_id="reembed-run",
        sections=[
            SectionEmbedding(
                section_id="s1-new", tile_start=0, tile_end=1, vector=_unit_vec(1536, 6, 7)
            ),
            SectionEmbedding(
                section_id="s2-new", tile_start=2, tile_end=3, vector=_unit_vec(1536, 8, 9)
            ),
        ],
    )

    # Re-instantiate Store from disk to prove persistence across process restarts
    reopened = Store(StorageConfig(cache_root=cache_root, db_path=db_path))
    total_after, matches = reopened.search_section_embeddings(
        job_id="reembed-run", vector=_unit_vec(1536, 6, 7), top_k=5
    )
    assert total_after == 2
    assert {m.section_id for m in matches} == {"s1-new", "s2-new"}
    assert matches[0].section_id == "s1-new"


def test_capture_write_markdown_auto_indexes_sections_with_tile_provenance(tmp_path: Path) -> None:
    """Writing stitched markdown automatically indexes sections with tile provenance for immediate search."""
    store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    store.allocate_run(
        job_id="auto-job",
        url="https://example.com/docs",
        started_at=datetime.now(timezone.utc),
    )

    stitched_md = "\n".join(
        [
            "<!-- source: tile_0000, y=0..1200, sha256=aaa, scale=1.0000 -->",
            "# Authentication & API Keys",
            "Use bearer tokens and secret rotation to authenticate requests.",
            "<!-- source: tile_0001, y=1080..2280, sha256=bbb, scale=1.0000 -->",
            "## Enterprise Pricing & Billing",
            "Monthly subscription cost, invoice billing, and enterprise quota tiers.",
            "<!-- source: tile_0002, y=2160..3360, sha256=ccc, scale=1.0000 -->",
            "## Browser Viewport Rendering",
            "Playwright screenshot capture freezes CSS animations and scrolls lazy images.",
        ]
    )

    parsed = _parse_markdown_sections(stitched_md)
    assert [s["anchor"] for s in parsed] == [
        "authentication-api-keys",
        "enterprise-pricing-billing",
        "browser-viewport-rendering",
    ]
    assert parsed[0]["tile_indices"] == [0]
    assert parsed[1]["tile_indices"] == [1]
    assert parsed[2]["tile_indices"] == [2]

    store.write_markdown(job_id="auto-job", content=stitched_md)

    run_record = store.fetch_run("auto-job")
    assert run_record is not None
    assert run_record.embedding_model == "hash-bucket-v1"
    assert run_record.embedding_dim == 1536

    with store.session() as session:
        meta = get_run_embedding_meta(session=session, run_id="auto-job")
    assert meta == ("hash-bucket-v1", 1536)

    embedder = get_embedder("hash-bucket-v1")
    # Synonym query: "tariff fee payment plan" shares concept cluster with "pricing/billing/subscription/cost/invoice"
    query_vec = embedder.embed("tariff fee payment subscription plan")
    total, matches = store.search_section_embeddings(
        job_id="auto-job",
        vector=query_vec,
        top_k=3,
    )
    assert total == 3
    assert matches[0].section_id == "enterprise-pricing-billing"
    assert matches[0].tile_start == 1
    assert matches[0].tile_end == 1
    assert matches[0].similarity > matches[-1].similarity

    # Cached run registration clones section embeddings so cached runs are also immediately searchable
    store.register_cached_run(
        job_id="cached-auto-job",
        source=run_record,
    )
    cached_total, cached_matches = store.search_section_embeddings(
        job_id="cached-auto-job",
        vector=query_vec,
        top_k=3,
    )
    assert cached_total == 3
    assert cached_matches[0].section_id == "enterprise-pricing-billing"


def test_hash_bucket_embedder_position_invariance_and_semantic_clusters() -> None:
    """HashBucketEmbedder is position-invariant to preamble shifts and separates semantic topics."""
    embedder = HashBucketEmbedder()
    doc_a = "Pricing and subscription billing plans for enterprise customers."
    doc_a_shifted = (
        "Note: updated today. Pricing and subscription billing plans for enterprise customers."
    )
    doc_unrelated = "Playwright chromium viewport screenshot tile overlap and CSS animation freeze."

    vec_a = embedder.embed(doc_a)
    vec_shifted = embedder.embed(doc_a_shifted)
    vec_unrelated = embedder.embed(doc_unrelated)

    sim_shifted = sum(x * y for x, y in zip(vec_a, vec_shifted, strict=True))
    sim_unrelated = sum(x * y for x, y in zip(vec_a, vec_unrelated, strict=True))
    assert sim_shifted > 0.75
    assert sim_shifted > sim_unrelated + 0.40


def test_across_runs_search_and_http_embedding_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-run search and FastAPI /jobs/{id}/embeddings/search (vector + query) work end-to-end."""
    import app.main as main_mod

    test_store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    test_store.allocate_run(
        job_id="http-job-1",
        url="https://example.com/one",
        started_at=datetime.now(timezone.utc),
    )
    test_store.allocate_run(
        job_id="http-job-2",
        url="https://example.com/two",
        started_at=datetime.now(timezone.utc),
    )
    test_store.write_markdown(
        job_id="http-job-1",
        content="# Security & Access Control\nBearer token authentication and password credentials.",
    )
    test_store.write_markdown(
        job_id="http-job-2",
        content="# Latency & Throughput Metrics\nBenchmark p95 millisecond duration and SLO budgets.",
    )

    embedder = get_embedder("hash-bucket-v1")
    with test_store.session() as session:
        total, multi_matches = search_embeddings_across_runs(
            session=session,
            query_vector=embedder.embed("login oauth token permission"),
            top_k=2,
            run_ids=["http-job-1", "http-job-2"],
        )
    assert total == 2
    assert multi_matches[0].run_id == "http-job-1"
    assert multi_matches[0].section_id == "security-access-control"

    monkeypatch.setattr(main_mod, "store", test_store)
    monkeypatch.setattr(main_mod.JOB_MANAGER, "store", test_store)
    client = TestClient(main_mod.app)

    # Search by natural language query directly without precomputing vector
    res = client.post(
        "/jobs/http-job-1/embeddings/search",
        json={"query": "bearer token authentication login", "top_k": 2},
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["total_sections"] == 1
    assert payload["matches"][0]["section_id"] == "security-access-control"

    # Zero vector rejected with HTTP 400
    bad_res = client.post(
        "/jobs/http-job-1/embeddings/search",
        json={"vector": [0.0] * 1536, "top_k": 2},
    )
    assert bad_res.status_code == 400

    # Wrong dimension rejected with HTTP 400
    wrong_dim_res = client.post(
        "/jobs/http-job-1/embeddings/search",
        json={"vector": [0.5, 0.5, 0.5], "top_k": 2},
    )
    assert wrong_dim_res.status_code == 400

    # /metrics/embedders reflects persisted embedding_model counts
    stats_res = client.get("/metrics/embedders")
    assert stats_res.status_code == 200
    stats = stats_res.json()
    assert stats["counts"].get("hash-bucket-v1", 0) >= 2


@pytest.mark.asyncio
async def test_liveness_responds_during_embedding_persistence(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    import app.embeddings as embeddings
    import app.main as main_mod

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    pad = embeddings._pad_to_storage_dim

    def held_pad(vector):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "The API loop could not respond during vector preparation"
        return pad(vector)

    monkeypatch.setattr(embeddings, "_pad_to_storage_dim", held_pad)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "_EMBEDDER_SEMAPHORE", asyncio.Semaphore(1))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main_mod.app), base_url="http://test"
        ) as client:
            write = asyncio.create_task(
                client.post("/jobs/first/embeddings/store", json={"sections": ["Security"]})
            )
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                health = await asyncio.wait_for(client.get("/health/live"), timeout=2)
                assert health.status_code == 200
                assert not write.done()
            finally:
                release.set()
                response = await write
            assert response.status_code == 200, response.text
            assert response.json()["stored"] == 1
    finally:
        await store.aclose()


@pytest.fixture
def semantic_embedder(monkeypatch: pytest.MonkeyPatch):
    """Controlled geometry with independently configurable provider identity."""
    import app.embedders as embedders

    class ConfiguredEmbedder(HashBucketEmbedder):
        model = "semantic-model-v1"
        base_url = "https://embeddings.example/v1"

        def embed(self, text: str) -> list[float]:
            return _vector(1, 0) if "authentication" in text else _vector(0, 1)

    embedder = ConfiguredEmbedder()
    monkeypatch.setitem(embedders._EMBEDDERS, "openai-compatible", embedder)
    return embedder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "payload"),
    [
        ("/jobs/first/embeddings/store", {"model": "openai-compatible", "replace": True}),
        ("/jobs/first/embeddings/search", {"query": "authentication", "top_k": 1}),
        (
            "/jobs/search",
            {"query": "authentication", "mode": "vector", "model": "openai-compatible", "limit": 1},
        ),
    ],
)
async def test_http_embedding_identity_comes_from_the_vector_producer_off_loop(
    store: Store, monkeypatch: pytest.MonkeyPatch, semantic_embedder, route: str, payload: dict
) -> None:
    import asyncio
    import threading
    import app.embedders as embedders
    import app.main as main_mod
    from app.embeddings import embedding_space_id

    store.write_markdown(
        job_id="first",
        content="# Security\nBearer authentication.\n\n# Pricing\nSubscription cost.\n",
        embed_model="openai-compatible",
    )
    store.update_status(job_id="first", status="DONE")
    expected_space = embedding_space_id("openai-compatible", semantic_embedder, dim=EMBEDDING_DIM)
    replacement = HashBucketEmbedder()
    assert embedding_space_id("openai-compatible", replacement, dim=EMBEDDING_DIM) != expected_space
    loop_thread = threading.get_ident()
    lookups: list[str] = []

    def changing_lookup(model: str):
        assert threading.get_ident() != loop_thread, "Model loading must stay off the API loop"
        lookups.append(model)
        # A later dispatcher lookup could resolve a different configured model.
        return semantic_embedder if len(lookups) == 1 else replacement

    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "_EMBEDDER_SEMAPHORE", asyncio.Semaphore(1))
    monkeypatch.setattr(embedders, "get_embedder", changing_lookup)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main_mod.app), base_url="http://test"
        ) as client:
            response = await client.post(route, json=payload)
        assert response.status_code == 200, response.text
        assert lookups == ["openai-compatible"]
        result = response.json()
        if route.endswith("/store"):
            assert result["stored"] == 2
        else:
            assert result["matches"][0]["section_id"] == "security"
            if route == "/jobs/search":
                assert result["embedding_space"] == expected_space
                assert result["matches"][0]["vector_similarity"] == 1.0
            else:
                assert result["matches"][0]["similarity"] == 1.0
        with store.session() as session:
            saved_spaces = (
                session.connection()
                .exec_driver_sql(
                    "SELECT embedding_space FROM section_embedding_sources WHERE run_id = ?",
                    ("first",),
                )
                .scalars()
                .all()
            )
        assert saved_spaces == [expected_space, expected_space]
    finally:
        await store.aclose()


@pytest.mark.parametrize(
    "mismatch", ["model", "endpoint", "revision", "offset", "text_hash", "unbound", "mixed-space"]
)
def test_generated_query_refuses_incompatible_index_before_scoring_and_can_reindex(
    store: Store, monkeypatch: pytest.MonkeyPatch, semantic_embedder, mismatch: str
) -> None:
    import app.main as main_mod
    from sqlalchemy import event

    store.write_markdown(
        job_id="first",
        content="# Security\nBearer authentication.\n\n# Pricing\nSubscription cost.\n",
        embed_model="openai-compatible",
    )
    monkeypatch.setattr(main_mod, "store", store)
    client = TestClient(main_mod.app)
    url = "/jobs/first/embeddings/search"
    before = client.post(url, json={"query": "authentication", "top_k": 1})
    assert before.status_code == 200, before.text
    assert before.json()["total_sections"] == 2
    assert before.json()["matches"][0]["section_id"] == "security"
    assert before.json()["matches"][0]["similarity"] == 1.0

    if mismatch == "model":
        semantic_embedder.model = "semantic-model-v2"
    elif mismatch == "endpoint":
        semantic_embedder.base_url = "https://other-provider.example/v1"
    elif mismatch == "revision":
        store.write_markdown(
            job_id="first",
            content="# Security\nChanged authentication policy.\n",
            index_sections=False,
        )
    else:
        statements = {
            "offset": "UPDATE section_embedding_sources SET start_char = start_char + 1 WHERE run_id = ?",
            "text_hash": "UPDATE section_embedding_sources SET text_sha256 = ? WHERE run_id = ?",
            "unbound": "DELETE FROM section_embedding_sources WHERE run_id = ?",
            "mixed-space": (
                "UPDATE section_embedding_sources SET embedding_space = ? "
                "WHERE run_id = ? AND section_id = 'pricing'"
            ),
        }
        parameters = ("0" * 64, "first") if mismatch in {"text_hash", "mixed-space"} else ("first",)
        with store.session() as session:
            session.connection().exec_driver_sql(statements[mismatch], parameters)
            session.commit()

    scored: list[str] = []

    def record_scoring(conn, cursor, statement, parameters, context, executemany):
        if "vec_distance_cosine" in statement:
            scored.append(statement)

    event.listen(store.engine, "before_cursor_execute", record_scoring)
    try:
        refused = client.post(url, json={"query": "authentication", "top_k": 1})
    finally:
        event.remove(store.engine, "before_cursor_execute", record_scoring)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "embedding-index-conflict"
    assert "embeddings/store" in refused.json()["detail"]["message"]
    assert scored == [], "A generated query must be refused before scoring incompatible vectors"

    # Explicit vectors continue to use the caller's own compatibility contract.
    explicit = client.post(url, json={"vector": _vector(1, 0), "top_k": 1})
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["matches"][0]["section_id"] == "security"

    repaired = client.post(
        "/jobs/first/embeddings/store", json={"model": "openai-compatible", "replace": True}
    )
    assert repaired.status_code == 200, repaired.text
    recovered = client.post(url, json={"query": "authentication", "top_k": 1})
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["matches"][0]["similarity"] == 1.0


def test_generated_query_keeps_legacy_query_and_result_limits(
    store: Store, monkeypatch: pytest.MonkeyPatch, semantic_embedder
) -> None:
    import app.main as main_mod

    store.write_markdown(
        job_id="first",
        content="\n".join(f"# Section {i:03d}\nauthentication facts {i}.\n" for i in range(201)),
        embed_model="openai-compatible",
    )
    monkeypatch.setattr(main_mod, "store", store)
    response = TestClient(main_mod.app).post(
        "/jobs/first/embeddings/search",
        json={"query": "authentication " * 50, "top_k": 201},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["total_sections"] == len(result["matches"]) == 201
    assert [match["section_id"] for match in result["matches"]] == [
        f"section-{i:03d}" for i in range(201)
    ]
    assert all(
        match["similarity"] == 1.0 and match["distance"] == 0.0 for match in result["matches"]
    )


def test_generated_query_requires_canonical_source_and_preserves_unknown_job_404(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.main as main_mod

    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("custom", 0, 1, _vector(1, 0))]
    )
    monkeypatch.setattr(main_mod, "store", store)
    client = TestClient(main_mod.app)
    unavailable = client.post("/jobs/first/embeddings/search", json={"query": "authentication"})
    assert unavailable.status_code == 409, unavailable.text
    assert unavailable.json()["detail"]["code"] == "embedding-index-conflict"
    assert "Canonical Markdown" in unavailable.json()["detail"]["message"]
    missing = client.post("/jobs/missing/embeddings/search", json={"query": "authentication"})
    assert missing.status_code == 404, missing.text


def test_guarded_search_keeps_one_snapshot_across_validation_and_scoring(
    store: Store, semantic_embedder
) -> None:
    from sqlalchemy import event
    from app.embeddings import EmbeddingIndexConflict, EmbeddingSource, embedding_space_id

    store.write_markdown(
        job_id="first",
        content="# Security\nauthentication policy.\n",
        embed_model="openai-compatible",
    )
    with store.session() as session:
        saved = (
            session.connection()
            .exec_driver_sql(
                "SELECT markdown_sha256, start_char, end_char, text_sha256 "
                "FROM section_embedding_sources WHERE run_id = ?",
                ("first",),
            )
            .one()
        )
    replacement = SectionEmbedding(
        "security",
        0,
        1,
        _vector(0, 1),
        model="openai-compatible",
        source=EmbeddingSource(*saved, embedding_space="a" * 64),
    )
    other = Store(store.config)
    replaced = False

    def replace_before_scoring(conn, cursor, statement, parameters, context, executemany):
        nonlocal replaced
        if not replaced and "vec_distance_cosine" in statement:
            replaced = True
            other.upsert_embeddings(
                run_id="first", sections=[replacement], model="openai-compatible"
            )

    space = embedding_space_id("openai-compatible", semantic_embedder, dim=1536)
    event.listen(store.engine, "before_cursor_execute", replace_before_scoring)
    try:
        total, matches = store.search_section_embeddings(
            job_id="first",
            vector=_vector(1, 0),
            top_k=1,
            model="openai-compatible",
            embedding_space=space,
        )
    finally:
        event.remove(store.engine, "before_cursor_execute", replace_before_scoring)
        other.engine.dispose()
    assert replaced
    assert total == 1
    assert matches[0].similarity == 1.0
    with pytest.raises(EmbeddingIndexConflict, match="embedding space"):
        store.search_section_embeddings(
            job_id="first",
            vector=_vector(1, 0),
            top_k=1,
            model="openai-compatible",
            embedding_space=space,
        )


def test_rejected_query_does_not_pin_snapshot_after_reindex(
    store: Store, semantic_embedder
) -> None:
    from app.embeddings import EmbeddingIndexConflict, embedding_space_id

    markdown = "# Security\nauthentication.\n\n# Pricing\nSubscription cost.\n"
    store.write_markdown(job_id="first", content=markdown, embed_model="openai-compatible")
    semantic_embedder.model = "semantic-model-v2"
    space = embedding_space_id("openai-compatible", semantic_embedder, dim=1536)
    retained_errors: list[Exception] = []
    try:
        store.search_section_embeddings(
            job_id="first",
            vector=_vector(1, 0),
            top_k=1,
            model="openai-compatible",
            embedding_space=space,
        )
    except EmbeddingIndexConflict as exc:
        # Keep the traceback alive, as a framework or error reporter can do.
        retained_errors.append(exc)
    assert len(retained_errors) == 1

    other = Store(store.config)
    try:
        other.index_markdown(job_id="first", markdown=markdown, model="openai-compatible")
    finally:
        other.engine.dispose()
    total, matches = store.search_section_embeddings(
        job_id="first",
        vector=_vector(1, 0),
        top_k=1,
        model="openai-compatible",
        embedding_space=space,
    )
    assert total == 2
    assert matches[0].section_id == "security"
    assert matches[0].similarity == 1.0


def test_across_runs_single_query_matches_incumbent_and_reduces_sql_statements(
    tmp_path: Path,
) -> None:
    """Compare single-query search_embeddings_across_runs against incumbent per-run loop in the same invocation."""
    import time
    from sqlalchemy import event
    from app.embeddings import _search_embeddings_across_runs_incumbent

    store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    num_runs = 40
    run_ids: list[str] = []
    for i in range(num_runs):
        rid = f"bench-run-{i:03d}"
        run_ids.append(rid)
        store.allocate_run(
            job_id=rid,
            url=f"https://example.com/{i}",
            started_at=datetime.now(timezone.utc),
        )
        store.upsert_embeddings(
            run_id=rid,
            sections=[
                SectionEmbedding(
                    section_id=f"sec-{i}-a",
                    tile_start=0,
                    tile_end=1,
                    vector=_unit_vec(
                        EMBEDDING_DIM, hot_index=i % 20, secondary_index=(i + 1) % 20, alpha=0.85
                    ),
                ),
                SectionEmbedding(
                    section_id=f"sec-{i}-b",
                    tile_start=1,
                    tile_end=2,
                    vector=_unit_vec(
                        EMBEDDING_DIM,
                        hot_index=(i + 5) % 20,
                        secondary_index=(i + 6) % 20,
                        alpha=0.75,
                    ),
                ),
            ],
        )

    query_vec = _unit_vec(EMBEDDING_DIM, hot_index=3, secondary_index=4, alpha=0.9)
    statements_executed: list[str] = []

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements_executed.append(statement)

    event.listen(store.engine, "before_cursor_execute", _before_cursor_execute)
    try:
        with store.session() as session:
            statements_executed.clear()
            t0_inc = time.perf_counter()
            inc_total, inc_matches = _search_embeddings_across_runs_incumbent(
                session=session,
                query_vector=query_vec,
                top_k=5,
                run_ids=run_ids,
            )
            inc_ms = (time.perf_counter() - t0_inc) * 1000.0
            inc_stmt_count = len(statements_executed)

            statements_executed.clear()
            t0_new = time.perf_counter()
            new_total, new_matches = search_embeddings_across_runs(
                session=session,
                query_vector=query_vec,
                top_k=5,
                run_ids=run_ids,
            )
            new_ms = (time.perf_counter() - t0_new) * 1000.0
            new_stmt_count = len(statements_executed)
    finally:
        event.remove(store.engine, "before_cursor_execute", _before_cursor_execute)

    assert new_total == inc_total == num_runs * 2
    assert [(m.run_id, m.section_id) for m in new_matches] == [
        (m.run_id, m.section_id) for m in inc_matches
    ]
    # Incumbent executes >= 3 statements per run (120+ statements for 40 runs); single-query executes <= 5
    assert inc_stmt_count >= num_runs * 3
    assert new_stmt_count <= 5
    assert new_ms < inc_ms


def _remote_vector(text: str, dimension: int = 384) -> list[float]:
    return [float(sum(map(ord, text)) + 1), 1.0] + [0.0] * (dimension - 2)


def _embedding_payload(texts: list[str], *, dimension: int = 384) -> dict:
    # Return a deliberately different order from the input. Provider indices,
    # not response order, must bind every vector to its original section.
    return {
        "model": "semantic-v1",
        "data": [
            {"index": index, "embedding": _remote_vector(text, dimension)}
            for index, text in reversed(list(enumerate(texts)))
        ],
    }


def _embedding_http(monkeypatch: pytest.MonkeyPatch, responder):
    clients: list[httpx.Client] = []
    requests: list[httpx.Request] = []
    real_client = httpx.Client

    def receive(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responder(request)

    def client(**options):
        instance = real_client(transport=httpx.MockTransport(receive), **options)
        clients.append(instance)
        return instance

    monkeypatch.setattr(httpx, "Client", client)
    return clients, requests


@pytest.mark.parametrize("count", [0, 1, 64, 65, 131])
def test_remote_embedding_batches_reuse_client_and_restore_input_order(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
) -> None:
    from app.embedders import OpenAICompatibleEmbedder

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["encoding_format"] == "float"
        assert payload["model"] == "semantic-v1"
        assert request.url.path == "/v1/embeddings"
        return httpx.Response(200, json=_embedding_payload(payload["input"]))

    clients, requests = _embedding_http(monkeypatch, respond)
    embedder = OpenAICompatibleEmbedder(
        base_url="https://embeddings.example/v1", model="semantic-v1"
    )
    texts = [f"section {index}" for index in range(count)]
    assert embedder.embed_batch(texts) == [_remote_vector(text) for text in texts]
    assert len(requests) == math.ceil(count / 64)
    assert len(clients) == (1 if count else 0)
    assert all(client.is_closed for client in clients)
    assert embedder.dim == (384 if count else 1536)
    assert [text for request in requests for text in json.loads(request.content)["input"]] == texts


def test_remote_embedding_batches_bound_utf8_bytes_without_truncating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.embedders as embedders

    monkeypatch.setattr(embedders, "EMBEDDING_BATCH_MAX_BYTES", 10)
    clients, requests = _embedding_http(
        monkeypatch,
        lambda request: httpx.Response(
            200, json=_embedding_payload(json.loads(request.content)["input"])
        ),
    )
    embedder = embedders.OpenAICompatibleEmbedder(
        base_url="https://embeddings.example", model="semantic-v1"
    )
    texts = ["ééé", "abcd", "ééé", "efghi"]
    assert embedder.embed_batch(texts) == [_remote_vector(text) for text in texts]
    assert [json.loads(request.content)["input"] for request in requests] == [
        ["ééé", "abcd"],
        ["ééé"],
        ["efghi"],
    ]
    assert len(clients) == 1 and clients[0].is_closed
    assert embedder.embed("single") == _remote_vector("single")


@pytest.mark.parametrize("inputs", [["valid", ""], ["valid", 42], "not a list", ["é" * 66_000]])
def test_remote_embedding_invalid_input_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
    inputs,
) -> None:
    from app.embedders import OpenAICompatibleEmbedder

    def unexpected(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Invalid input reached the provider")

    clients, requests = _embedding_http(monkeypatch, unexpected)
    embedder = OpenAICompatibleEmbedder(base_url="https://embeddings.example", model="semantic-v1")
    with pytest.raises(ValueError, match="input|sequence"):
        embedder.embed_batch(inputs)
    assert clients == requests == []


@pytest.mark.parametrize(
    "fault",
    [
        "missing_result",
        "duplicate_index",
        "missing_index",
        "negative_index",
        "out_of_range_index",
        "boolean_index",
        "string_index",
        "wrong_model",
        "missing_model",
        "empty_vector",
        "different_dimension",
        "zero_vector",
        "nan",
        "infinity",
        "boolean_value",
        "string_value",
        "encoded_vector",
        "invalid_json",
        "nonobject",
    ],
)
def test_remote_embedding_rejects_malformed_batches_without_establishing_dimension(
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    from app.embedders import OpenAICompatibleEmbedder

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _embedding_payload(json.loads(request.content)["input"])
        entry = payload["data"][0]
        if fault == "missing_result":
            payload["data"].pop()
        elif fault == "duplicate_index":
            entry["index"] = payload["data"][1]["index"]
        elif fault == "missing_index":
            entry.pop("index")
        elif fault in {"negative_index", "out_of_range_index", "boolean_index", "string_index"}:
            entry["index"] = {
                "negative_index": -1,
                "out_of_range_index": 2,
                "boolean_index": True,
                "string_index": "1",
            }[fault]
        elif fault == "wrong_model":
            payload["model"] = "a-different-vector-space"
        elif fault == "missing_model":
            payload.pop("model")
        elif fault == "empty_vector":
            entry["embedding"] = []
        elif fault == "different_dimension":
            entry["embedding"] = _remote_vector("changed", 768)
        elif fault == "zero_vector":
            entry["embedding"] = [0.0] * 384
        elif fault in {"nan", "infinity", "boolean_value", "string_value"}:
            entry["embedding"][0] = {
                "nan": math.nan,
                "infinity": math.inf,
                "boolean_value": True,
                "string_value": "0.5",
            }[fault]
        elif fault == "encoded_vector":
            entry["embedding"] = "AAAAAA=="
        elif fault == "invalid_json":
            return httpx.Response(200, content=b"{truncated")
        elif fault == "nonobject":
            return httpx.Response(200, json=[])
        return httpx.Response(200, content=json.dumps(payload).encode("utf-8"))

    clients, requests = _embedding_http(monkeypatch, respond)
    embedder = OpenAICompatibleEmbedder(base_url="https://embeddings.example", model="semantic-v1")
    with pytest.raises(ValueError, match="Embedding provider"):
        embedder.embed_batch(["first", "second"])
    assert embedder.dim == 1536 and embedder._observed_dim is None
    assert len(requests) == len(clients) == 1 and clients[0].is_closed


def test_remote_embedding_response_size_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.embedders as embedders

    monkeypatch.setattr(embedders, "EMBEDDING_RESPONSE_MAX_BYTES", 32)
    clients, _ = _embedding_http(monkeypatch, lambda _: httpx.Response(200, content=b" " * 33))
    embedder = embedders.OpenAICompatibleEmbedder(
        base_url="https://embeddings.example", model="semantic-v1"
    )
    with pytest.raises(ValueError, match="byte limit"):
        embedder.embed("test")
    assert clients[0].is_closed and embedder._observed_dim is None


@pytest.mark.parametrize("within_operation", [False, True])
def test_remote_embedding_dimension_drift_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    within_operation: bool,
) -> None:
    import app.embedders as embedders

    monkeypatch.setattr(embedders, "EMBEDDING_BATCH_MAX_ITEMS", 1)
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        dimension = 384 if calls == 1 else 768
        return httpx.Response(
            200, json=_embedding_payload(json.loads(request.content)["input"], dimension=dimension)
        )

    clients, _ = _embedding_http(monkeypatch, respond)
    embedder = embedders.OpenAICompatibleEmbedder(
        base_url="https://embeddings.example", model="semantic-v1"
    )
    if not within_operation:
        assert len(embedder.embed("first")) == 384
    with pytest.raises(ValueError, match="dimensions"):
        embedder.embed_batch(["first", "second"] if within_operation else ["second"])
    assert embedder.dim == (1536 if within_operation else 384)
    assert all(client.is_closed for client in clients)


def test_hash_batch_matches_single_text_vectors() -> None:
    embedder = HashBucketEmbedder()
    texts = ["Pricing and billing", "API authentication", "日本語の見出し"]
    assert embedder.embed_batch(texts) == [embedder.embed(text) for text in texts]
    assert embedder.embed_batch([]) == []


def test_concurrent_first_remote_batches_cannot_establish_different_dimensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from app.embedders import OpenAICompatibleEmbedder

    simultaneous = threading.Barrier(2)

    def respond(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["input"]
        simultaneous.wait(timeout=3)
        dimension = 384 if texts == ["first"] else 768
        return httpx.Response(200, json=_embedding_payload(texts, dimension=dimension))

    clients, requests = _embedding_http(monkeypatch, respond)
    embedder = OpenAICompatibleEmbedder(
        base_url="https://embeddings.example",
        model="semantic-v1",
    )
    successes: list[list[float]] = []
    failures: list[ValueError] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(embedder.embed, text) for text in ("first", "second")]
        for future in futures:
            try:
                successes.append(future.result(timeout=5))
            except ValueError as exc:
                failures.append(exc)
    assert len(successes) == len(failures) == 1
    assert "dimensions" in str(failures[0])
    assert len(successes[0]) == embedder.dim == embedder._observed_dim
    assert len(clients) == len(requests) == 2
    assert all(client.is_closed for client in clients)


def test_local_semantic_embedder_uses_bounded_model_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    import app.embedders as embedders

    batches: list[list[str]] = []

    class Model:
        def __init__(self, name: str) -> None:
            assert name == "test-local-model"

        def get_sentence_embedding_dimension(self) -> int:
            return 384

        def encode(self, texts: list[str], **options):
            assert isinstance(texts, list)
            assert options == {
                "batch_size": min(32, len(texts)),
                "normalize_embeddings": True,
                "convert_to_numpy": True,
                "show_progress_bar": False,
            }
            batches.append(texts)
            return SimpleNamespace(tolist=lambda: [_remote_vector(text) for text in texts])

    monkeypatch.setattr(
        embedders, "import_module", lambda _: SimpleNamespace(SentenceTransformer=Model)
    )
    embedder = embedders.SentenceTransformersEmbedder(model_name="test-local-model")
    texts = [f"input {index}" for index in range(130)]
    assert embedder.embed_batch(texts) == [_remote_vector(text) for text in texts]
    assert [len(batch) for batch in batches] == [64, 64, 2]
    assert embedder.embed("one input") == _remote_vector("one input")
    assert embedder.embed_batch([]) == []


def test_http_batch_and_canonical_index_use_provider_batches(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.embedders as embedders
    import app.main as main

    clients, requests = _embedding_http(
        monkeypatch,
        lambda request: httpx.Response(
            200, json=_embedding_payload(json.loads(request.content)["input"])
        ),
    )
    embedder = embedders.OpenAICompatibleEmbedder(
        base_url="https://embeddings.example", model="semantic-v1"
    )
    monkeypatch.setitem(embedders._EMBEDDERS, "openai-compatible", embedder)
    monkeypatch.setattr(main, "store", store)
    client = TestClient(main.app)
    texts = ["API keys", "Billing plans"]
    response = client.post(
        "/embeddings/text/batch", json={"model": "openai-compatible", "texts": texts}
    )
    assert response.status_code == 200, response.text
    assert response.json()["dim"] == 384
    assert [item["vector"] for item in response.json()["vectors"]] == [
        _remote_vector(text) for text in texts
    ]
    assert len(requests) == 1

    markdown = "# Authentication\nUse your API key.\n\n# Billing\nReview the subscription plan.\n"
    store.write_markdown(job_id="first", content=markdown, embed_model="openai-compatible")
    assert len(requests) == 2
    source_texts = json.loads(requests[-1].content)["input"]
    assert source_texts == [
        "Authentication\nUse your API key.",
        "Billing\nReview the subscription plan.",
    ]
    with store.session() as session:
        rows = (
            session.connection()
            .exec_driver_sql(
                "SELECT section_id, dim FROM section_embedding_meta WHERE run_id = ? ORDER BY section_id",
                ("first",),
            )
            .all()
        )
    assert [tuple(row) for row in rows] == [("authentication", 384), ("billing", 384)]
    response = client.post(
        "/jobs/first/embeddings/store", json={"model": "openai-compatible", "replace": True}
    )
    assert response.status_code == 200, response.text
    assert response.json()["stored"] == 2 and response.json()["dim"] == 384
    assert len(requests) == len(clients) == 3
    assert all(client.is_closed for client in clients)


def test_http_reindex_preserves_prior_index_when_a_later_batch_is_invalid(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.embedders as embedders
    import app.main as main

    store.upsert_embeddings(
        run_id="first", sections=[SectionEmbedding("original", 0, 1, _vector(1, 0))]
    )
    before = store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=5)
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload = _embedding_payload(json.loads(request.content)["input"])
        if calls == 2:
            payload["model"] = "wrong-semantic-space"
        return httpx.Response(200, json=payload)

    clients, requests = _embedding_http(monkeypatch, respond)
    embedder = embedders.OpenAICompatibleEmbedder(
        base_url="https://embeddings.example", model="semantic-v1"
    )
    monkeypatch.setitem(embedders._EMBEDDERS, "openai-compatible", embedder)
    monkeypatch.setattr(main, "store", store)
    response = TestClient(main.app).post(
        "/jobs/first/embeddings/store",
        json={
            "model": "openai-compatible",
            "sections": [f"replacement {index}" for index in range(130)],
            "replace": True,
        },
    )
    assert response.status_code == 503, response.text
    assert store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=5) == before
    assert embedder.dim == 1536 and embedder._observed_dim is None
    assert len(requests) == 2 and len(clients) == 1 and clients[0].is_closed


@pytest.mark.parametrize("rebuild", [False, True], ids=["capture-index", "http-rebuild"])
def test_large_canonical_reindex_keeps_all_prior_bindings_on_late_provider_failure(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    rebuild: bool,
) -> None:
    import app.embedders as embedders
    import app.main as main
    from app.store import EMBEDDING_PASSAGE_MAX_BYTES

    markdown = (
        "# Large article\n\n" + "A complete source paragraph with useful information.\n\n" * 3500
    )
    assert len(markdown.encode()) > embedders.EMBEDDING_BATCH_MAX_BYTES
    store.write_markdown(job_id="first", content=markdown)
    before = store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=100)
    assert before[0] > 1

    def bindings():
        with store.session() as session:
            return [
                tuple(row)
                for row in session.connection()
                .exec_driver_sql(
                    "SELECT * FROM section_embedding_sources WHERE run_id = ? ORDER BY section_id",
                    ("first",),
                )
                .all()
            ]

    original_bindings = bindings()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        inputs = json.loads(request.content)["input"]
        assert all(len(text.encode()) <= EMBEDDING_PASSAGE_MAX_BYTES for text in inputs)
        payload = _embedding_payload(inputs)
        if calls == 2:
            payload["model"] = "wrong-semantic-space"
        return httpx.Response(200, json=payload)

    clients, requests = _embedding_http(monkeypatch, respond)
    embedder = embedders.OpenAICompatibleEmbedder(
        base_url="https://embeddings.example",
        model="semantic-v1",
    )
    monkeypatch.setitem(embedders._EMBEDDERS, "openai-compatible", embedder)
    if rebuild:
        monkeypatch.setattr(main, "store", store)
        response = TestClient(main.app).post(
            "/jobs/first/embeddings/store",
            json={"model": "openai-compatible", "replace": True},
        )
        assert response.status_code == 503, response.text
    else:
        with pytest.raises(ValueError, match="model"):
            store.index_markdown(job_id="first", markdown=markdown, model="openai-compatible")

    assert len(requests) == 2 and len(clients) == 1 and clients[0].is_closed
    assert bindings() == original_bindings
    assert (
        store.search_section_embeddings(job_id="first", vector=_vector(1, 0), top_k=100) == before
    )
