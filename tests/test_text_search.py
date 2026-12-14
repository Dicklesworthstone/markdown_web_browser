"""Complete, owner-scoped text retrieval and exact captured evidence."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
from threading import Event

import httpx
import pytest

from app.auth import ResourceOwner, create_api_key, queued_owner
from app.crawl_store import CrawlStore
import app.retrieval as retrieval
from app.store import RunRecord, StorageConfig, Store, _markdown_search_hit


@pytest.fixture
def search_store(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    yield store
    store.engine.dispose()


def _run_record(
    store: Store,
    job_id: str,
    markdown: str | None,
    *,
    owner: str | None = None,
    days_old: int = 0,
    tags: list[str] | None = None,
    state: str = "DONE",
) -> RunRecord:
    root = store.config.cache_root / job_id
    root.mkdir(parents=True)
    if markdown is not None:
        (root / "out.md").write_text(markdown, encoding="utf-8")
    return RunRecord(
        id=job_id,
        url=f"https://example.com/{job_id}",
        started_at=datetime.now(timezone.utc) - timedelta(days=days_old),
        status=state,
        cache_path=str(root),
        manifest_path=str(root / "manifest.json"),
        owner_key=owner,
        tags=tags,
    )


def _indexed_record(store, job_id, markdown, *, owner=None, url=None):
    record = _run_record(store, job_id, markdown, owner=owner)
    if url is not None:
        record.url = url
    with store.session() as session:
        session.add(record)
        if owner is not None:
            session.add(ResourceOwner(resource=f"job:{job_id}", owner_key=owner))
        session.commit()
    store.index_markdown(job_id=job_id, markdown=markdown, model="hash-bucket-v1")
    return record


def test_text_search_finds_capture_older_than_the_first_500_runs(search_store):
    records = [
        _run_record(search_store, f"recent-{index:04d}", "An unrelated recent capture.")
        for index in range(505)
    ]
    records.append(
        _run_record(search_store, "old-evidence", "Revenue grew 12%.", days_old=30)
    )
    with search_store.session() as session:
        session.add_all(records)
        session.commit()
    result = search_store.search_markdown(query='"Revenue grew"', owner=None, context_chars=0)
    assert result["total_scanned"] == 506
    assert result["total_matched"] == result["returned"] == 1
    assert result["unreadable"] == 0
    hit = result["matches"][0]
    assert hit["job_id"] == "old-evidence"
    assert hit["quote"] == "Revenue grew"


def test_text_search_keeps_top_k_stable_without_truncating_the_corpus(search_store):
    with search_store.session() as session:
        session.add_all(
            [
                _run_record(search_store, "b", "needle"),
                _run_record(search_store, "a", "needle"),
                _run_record(search_store, "c", "needle appears among many other words"),
                _run_record(search_store, "unreadable", None),
            ]
        )
        session.commit()
    result = search_store.search_markdown(query="needle", owner=None, limit=2)
    assert [hit["job_id"] for hit in result["matches"]] == ["a", "b"]
    assert result["total_scanned"] == 4
    assert result["total_matched"] == 3
    assert result["returned"] == 2
    assert result["unreadable"] == 1


def test_text_search_enforces_owner_and_all_filters(search_store):
    with search_store.session() as session:
        records = [
            _run_record(search_store, "alice", "needle", owner="owner:alice", tags=["keep"]),
            _run_record(search_store, "bob", "needle", owner="owner:bob", tags=["keep"]),
            _run_record(search_store, "anonymous", "needle"),
            _run_record(
                search_store, "alice-failed", "needle", owner="owner:alice",
                tags=["keep"], state="FAILED",
            ),
            _run_record(search_store, "alice-other", "needle", owner="owner:alice"),
        ]
        session.add_all(records)
        session.add_all([
            ResourceOwner(resource=f"job:{record.id}", owner_key=record.owner_key)
            for record in records if record.owner_key is not None
        ])
        session.commit()
    result = search_store.search_markdown(
        query="needle", owner="owner:alice", state="DONE", tag="keep", url_contains="/alice"
    )
    assert [hit["job_id"] for hit in result["matches"]] == ["alice"]
    assert result["total_scanned"] == 1
    anonymous = search_store.search_markdown(query="needle", owner=None)
    assert [hit["job_id"] for hit in anonymous["matches"]] == ["anonymous"]
    with queued_owner("owner:alice"):
        refused = search_store.search_markdown(query="needle", owner="owner:bob", job_id="bob")
    assert refused["matches"] == [] and refused["total_scanned"] == 0


@pytest.mark.parametrize("needle", ["secret-hash", "generated-only", "derived-target", "unfinished"])
def test_text_search_does_not_match_generated_metadata(needle):
    markdown = (
        "<!-- source: tile_0, sha256=secret-hash -->\n"
        "Actual article text.\n"
        "[Guide](https://example.com/derived-target)\n"
        "## Links Appendix\n<!-- links-appendix: total=1 -->\n"
        "generated-only unfinished\n"
    )
    assert _markdown_search_hit(markdown, [re.compile(needle)], 80) is None


@pytest.mark.asyncio
async def test_public_lexical_search_respects_link_syntax_and_literal_code(search_store, monkeypatch):
    from app import main

    markdown = (
        "# Café 🌍\r\n"
        "[Visible label](https://example.org/(group)/hiddenfact)\r\n"
        '[More text](https://example.org "a (nested) hiddentitle")\r\n'
        "[Reference label][ref]\r\n\r\n"
        "[ref]: https://example.org/hiddenreference\r\n\r\n"
        "~~~~markdown\r\n<!-- literal-comment -->\r\n"
        "## Links Appendix\r\n<!-- links-appendix: literal-appendix -->\r\n"
        "[Literal label](https://example.org/(group)/codefact)\r\n~~~~\r\n"
    )
    with search_store.session() as session:
        session.add(_run_record(search_store, "links", markdown))
        session.commit()
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    monkeypatch.setattr(main, "store", search_store)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://fixture"
    ) as client:
        for needle in ("hiddenfact", "hiddentitle", "hiddenreference"):
            response = await client.post("/jobs/search", json={"query": needle, "mode": "lexical"})
            assert response.status_code == 200, response.text
            assert response.json()["matches"] == [], needle
        for needle in ("Visible label", "Reference label", "codefact", "literal-comment", "literal-appendix"):
            response = await client.post("/jobs/search", json={
                "query": f'"{needle}"', "mode": "lexical", "context_chars": 0,
            })
            assert response.status_code == 200, response.text
            hit = response.json()["matches"][0]
            assert hit["quote"] == needle
            assert markdown[hit["match_start"]:hit["match_end"]] == needle


def test_text_search_keeps_unicode_offsets_and_verbatim_quote():
    markdown = "<!-- source: tile_0, sha256=metadata -->\n# Résultats\nİstanbul revenue grew 12%.\n"
    patterns = [re.compile("istanbul", re.IGNORECASE), re.compile("12%")]
    hit = _markdown_search_hit(markdown, patterns, 0)
    assert hit is not None
    assert hit["quote"] == "İstanbul"
    assert markdown[hit["match_start"]:hit["match_end"]] == hit["quote"]
    assert hit["line_number"] == 3
    assert hit["markdown_sha256"] == hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    expanded = _markdown_search_hit(markdown, patterns, 80)
    assert expanded is not None and expanded["quote"] == "İstanbul revenue grew 12%."


def test_text_search_never_joins_a_quote_across_provenance_or_link_targets():
    markdown = "first<!-- source: tile_1 -->second [visible](derived-target) after"
    assert _markdown_search_hit(markdown, [re.compile("firstsecond")], 80) is None
    visible = _markdown_search_hit(markdown, [re.compile("visible")], 80)
    assert visible is not None
    assert "<!--" not in visible["quote"] and "derived-target" not in visible["quote"]
    assert markdown[visible["match_start"]:visible["match_end"]] == visible["quote"]


def test_text_search_handles_whitespace_queries_and_missing_terms(search_store):
    assert search_store.search_markdown(query=" \n ", owner=None)["total_scanned"] == 0
    assert search_store.search_markdown(query='" "', owner=None)["total_scanned"] == 0
    assert _markdown_search_hit("one term", [re.compile("one"), re.compile("absent")], 80) is None


@pytest.mark.asyncio
async def test_lexical_cursor_crosses_200_results_and_reports_a_real_window_cutoff(
    search_store, monkeypatch,
):
    from app import main

    monkeypatch.setattr(main, "store", search_store)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    expected = [f"hit-{index:03d}" for index in range(205)]
    with search_store.session() as session:
        session.add_all([_run_record(search_store, job, "needle") for job in expected])
        session.commit()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://fixture"
    ) as client:
        request = {"query": "needle", "limit": 200}
        first = (await client.post("/jobs/search/text", json=request)).json()
        assert first["next_cursor"] and not first["rank_window_exhausted"]
        assert first["total_matched"] == 205 and first["returned"] == 200
        # A fresh Store can resume the text alias through the canonical endpoint.
        reopened = Store(search_store.config)
        monkeypatch.setattr(main, "store", reopened)
        try:
            second = (await client.post("/jobs/search", json={
                **request, "cursor": first["next_cursor"],
            })).json()
            assert second["returned"] == 5 and second["next_cursor"] is None
            assert not second["rank_window_exhausted"]
            assert [hit["job_id"] for hit in first["matches"] + second["matches"]] == expected
            bounded = (await client.post("/jobs/search/text", json={
                **request, "rank_window": 200,
            })).json()
            assert bounded["matches"] == first["matches"]
            assert bounded["next_cursor"] is None and bounded["rank_window_exhausted"]
        finally:
            await reopened.aclose()


@pytest.mark.asyncio
async def test_text_search_api_filters_single_job_and_preserves_tenant_isolation(
    search_store, monkeypatch
):
    from app import main

    settings = replace(main.settings, REQUIRE_API_KEY=True)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", search_store)
    with search_store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
        records = [
            _run_record(search_store, "alice", "Revenue grew 12%.", owner="owner:alice"),
            _run_record(search_store, "bob", "Private revenue evidence.", owner="owner:bob"),
        ]
        session.add_all(records)
        session.add_all([
            ResourceOwner(resource=f"job:{record.id}", owner_key=record.owner_key)
            for record in records if record.owner_key is not None
        ])
        session.commit()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://fixture"
    ) as client:
        allowed = await client.post(
            "/jobs/search",
            json={"query": "Revenue", "job_id": "alice", "context_chars": 0},
            headers={settings.API_KEY_HEADER: alice},
        )
        assert allowed.status_code == 200
        body = allowed.json()
        assert body["total_scanned"] == body["total_matched"] == 1
        assert body["matches"][0]["quote"] == "Revenue"
        assert len(body["matches"][0]["markdown_sha256"]) == 64
        refused = await client.post(
            "/jobs/search",
            json={"query": "Revenue", "job_id": "alice"},
            headers={settings.API_KEY_HEADER: bob},
        )
        assert refused.status_code == 200
        assert refused.json()["matches"] == [] and refused.json()["total_scanned"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
@pytest.mark.parametrize("scope", ["global", "job", "crawl"])
@pytest.mark.parametrize("revocation", ["removed", "reassigned"])
async def test_public_search_rechecks_job_grants_before_reading_and_ranking(
    search_store, monkeypatch, mode, scope, revocation,
):
    from app import main

    owner = "owner:alice"
    settings = replace(
        main.settings, REQUIRE_API_KEY=True,
        embedders=replace(main.settings.embedders, default_model="hash-bucket-v1"),
    )
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", search_store)
    with search_store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)

    journal = CrawlStore(search_store)
    seed_url = "https://example.com/retained"
    revoked_url = "https://example.com/revoked"
    journal.create(
        crawl_id="private-crawl", owner=owner, options={}, limit=10,
        config={"seed_url": seed_url, "max_pages": 2, "max_depth": 1, "crawl_delay_ms": 0},
    )
    seed = journal.activate_page("private-crawl", seed_url, owner=owner)
    assert seed is not None and seed.job_id is not None
    _indexed_record(search_store, seed.job_id, "# Record\nneedle retained fact\n", owner=owner, url=seed_url)
    journal.complete_page(
        "private-crawl", seed, owner=owner, status="success", frontier=[revoked_url],
    )
    revoked = journal.activate_page("private-crawl", revoked_url, owner=owner)
    assert revoked is not None and revoked.job_id is not None
    _indexed_record(
        search_store, revoked.job_id, "# Record\nneedle private-revoked-fact\n",
        owner=owner, url=revoked_url,
    )
    journal.complete_page("private-crawl", revoked, owner=owner, status="success")
    request = {"query": "needle", "mode": mode, "limit": 1}
    if scope == "job":
        request["job_id"] = revoked.job_id
    elif scope == "crawl":
        request["crawl_id"] = "private-crawl"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://fixture",
        headers={settings.API_KEY_HEADER: alice},
    ) as client:
        allowed = await client.get(f"/jobs/{revoked.job_id}/result.md")
        assert allowed.status_code == 200 and "private-revoked-fact" in allowed.text
        before = await client.post("/jobs/search", json=request)
        assert before.status_code == 200, before.text
        previous = before.json()
        assert previous["total_scanned"] == (1 if scope == "job" else 2)

        with search_store.session() as session:
            grant = session.get(ResourceOwner, f"job:{revoked.job_id}")
            assert grant is not None
            if revocation == "removed":
                session.delete(grant)
            else:
                grant.owner_key = "owner:bob"
                session.add(grant)
            session.commit()

        reads, vector_reads = [], []
        source_read = retrieval._read_markdown
        embedding_read = retrieval.iter_retrieval_embeddings

        def read_source(active_store, job_id, **kwargs):
            assert job_id != revoked.job_id, "Revoked source reached the file reader"
            reads.append(job_id)
            return source_read(active_store, job_id, **kwargs)

        def read_vectors(**kwargs):
            assert kwargs["run_id"] != revoked.job_id, "Revoked source reached the vector index"
            vector_reads.append(kwargs["run_id"])
            return embedding_read(**kwargs)

        monkeypatch.setattr(retrieval, "_read_markdown", read_source)
        monkeypatch.setattr(retrieval, "iter_retrieval_embeddings", read_vectors)
        assert (await client.get(f"/jobs/{revoked.job_id}/result.md")).status_code == 404
        response = await client.post("/jobs/search", json=request)
        assert response.status_code == 200, response.text
        result = response.json()
        expected = set() if scope == "job" else {seed.job_id}
        assert {hit["job_id"] for hit in result["matches"]} == expected
        assert result["total_scanned"] == result["total_matched"] == len(expected)
        assert result["unreadable"] == result["oversized"] == 0
        assert set(reads) == expected
        assert set(vector_reads) == (set() if mode == "lexical" else expected)
        assert "private-revoked-fact" not in response.text
        if previous["next_cursor"] is not None:
            stale = await client.post("/jobs/search", json={**request, "cursor": previous["next_cursor"]})
            assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_search"
        # A reassigned grant alone cannot transfer the capture's original owner.
        other = await client.post(
            "/jobs/search", json={"query": "needle", "mode": mode, "job_id": revoked.job_id},
            headers={settings.API_KEY_HEADER: bob},
        )
        assert other.status_code == 200 and other.json()["total_scanned"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
async def test_anonymous_search_keeps_unclaimed_allocations_and_refuses_private_grants(
    search_store, monkeypatch, mode,
):
    from app import main

    for job_id in ("anonymous", "privately-granted"):
        _indexed_record(search_store, job_id, f"# Record\nneedle {job_id}\n")
    with search_store.session() as session:
        session.add(ResourceOwner(resource="job:privately-granted", owner_key="owner:alice"))
        session.commit()
    monkeypatch.setattr(main, "store", search_store)
    monkeypatch.setattr(main, "settings", replace(
        main.settings, REQUIRE_API_KEY=False,
        embedders=replace(main.settings.embedders, default_model="hash-bucket-v1"),
    ))
    original = retrieval._read_markdown
    reads = []

    def source_read(active_store, job_id, **kwargs):
        reads.append(job_id)
        return original(active_store, job_id, **kwargs)

    monkeypatch.setattr(retrieval, "_read_markdown", source_read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://fixture",
    ) as client:
        response = await client.post("/jobs/search", json={"query": "needle", "mode": mode})
    assert response.status_code == 200, response.text
    result = response.json()
    assert [hit["job_id"] for hit in result["matches"]] == ["anonymous"]
    assert result["total_scanned"] == result["total_matched"] == 1
    assert reads == ["anonymous"] and "privately-granted" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
@pytest.mark.parametrize("damage", ["outside-root", "outside-link", "oversized", "invalid-utf8"])
async def test_public_search_confines_and_bounds_every_source(
    search_store, tmp_path, monkeypatch, mode, damage,
):
    from app import main

    _indexed_record(search_store, "good", "# Record\nneedle valid source\n")
    _indexed_record(search_store, "damaged", "# Record\nneedle original source\n")
    source = search_store._paths_for_job("damaged").markdown_path
    outside = tmp_path / "outside"
    outside.mkdir()
    external = outside / "out.md"
    external.write_text("needle private outside source", encoding="utf-8")
    if damage == "outside-root":
        with search_store.session() as session:
            record = session.get(RunRecord, "damaged")
            assert record is not None
            record.cache_path = str(outside)
            record.manifest_path = str(outside / "manifest.json")
            session.add(record)
            session.commit()
    elif damage == "outside-link":
        source.rename(source.with_name("retained-original.md"))
        source.symlink_to(external)
    elif damage == "oversized":
        source.write_bytes(b"needle " + b"x" * 128)
    else:
        source.write_bytes(b"needle \xff")
    monkeypatch.setattr(retrieval, "MAX_MARKDOWN_BYTES", 128)
    monkeypatch.setattr(main, "store", search_store)
    monkeypatch.setattr(main, "settings", replace(
        main.settings, REQUIRE_API_KEY=False,
        embedders=replace(main.settings.embedders, default_model="hash-bucket-v1"),
    ))
    original = Path.open
    reads = []

    class BoundedReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def read(self, size=-1):
            assert 0 < size <= 129, "Search must bound the actual source read"
            reads.append(size)
            return self.handle.read(size)

    def confined_open(path, *args, **kwargs):
        assert not path.resolve().is_relative_to(outside), "Search opened an escaped source"
        handle = original(path, *args, **kwargs)
        return BoundedReader(handle) if path.name == "out.md" and args == ("rb",) else handle

    monkeypatch.setattr(Path, "open", confined_open)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://fixture",
    ) as client:
        response = await client.post("/jobs/search", json={"query": "needle", "mode": mode})
    assert response.status_code == 200, response.text
    result = response.json()
    assert [hit["job_id"] for hit in result["matches"]] == ["good"]
    assert result["total_scanned"] == 2 and result["total_matched"] == 1
    assert result["unreadable"] == 1 and result["oversized"] == int(damage == "oversized")
    assert reads and "private outside source" not in response.text


@pytest.mark.asyncio
async def test_text_search_keeps_api_responsive_and_drains_cancelled_reader(
    search_store, monkeypatch
):
    from app import main

    with search_store.session() as session:
        session.add(_run_record(search_store, "slow", "needle"))
        session.commit()
    monkeypatch.setattr(main, "store", search_store)
    entered, release, finished = Event(), Event(), Event()
    original = retrieval._read_markdown

    def gated_read(active_store, job_id, **kwargs):
        if job_id == "slow":
            entered.set()
            try:
                assert release.wait(3), "reader barrier was not released"
                return original(active_store, job_id, **kwargs)
            finally:
                finished.set()
        return original(active_store, job_id, **kwargs)

    monkeypatch.setattr(retrieval, "_read_markdown", gated_read)
    task = asyncio.create_task(search_store.asearch_markdown(query="needle", owner=None))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://fixture"
        ) as client:
            health = await asyncio.wait_for(client.get("/health"), 0.2)
            assert health.status_code == 200
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not finished.is_set()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert finished.is_set()
