"""Crawl corpora exercise real SQLite ownership, journals and published files."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from threading import BoundedSemaphore, Event

import pytest

from app import crawl_export
from app.auth import ResourceOwner, queued_owner
from app.crawl_export import CrawlExportError, export_crawl, validate_crawl_export
from app.crawler import CrawlConfig
from app.crawl_store import CrawlStore
from app.store import StorageConfig, Store


@pytest.fixture
def store(tmp_path):
    value = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    yield value
    value.engine.dispose()


def _capture(store, job_id, url, *, owner=None):
    paths = store.allocate_run(
        job_id=job_id,
        url=url,
        started_at=datetime.now(timezone.utc),
        owner=owner,
    )
    if owner is not None:
        with store.session() as session:
            session.add(ResourceOwner(resource=f"job:{job_id}", owner_key=owner))
            session.commit()
    pixels = b"Published fixture pixels, referenced but not included in a corpus"
    pixel_digest = hashlib.sha256(pixels).hexdigest()
    paths.markdown_path.write_bytes(
        (
            f"<!-- source: tile_0, y=0, sha256={pixel_digest}, scale=1 -->\r\n"
            "# Quarterly report\r\n\r\nRevenue is $42. Résumé.\r\n"
        ).encode("utf-8"),
    )
    paths.links_path.write_text(
        json.dumps(
            {
                "anchors": [{"href": "https://example.com/next", "text": "Next page"}],
                "headings": [{"text": "Quarterly report", "level": 1}],
            }
        ),
        encoding="utf-8",
    )
    tile_path = "artifact/tiles/tile_0000.png"
    (paths.root / tile_path).write_bytes(pixels)
    paths.artifacts_manifest_path.write_text(
        json.dumps(
            [
                {
                    "index": 0,
                    "path": tile_path,
                    "sha256": pixel_digest,
                    "width": 600,
                    "height": 900,
                }
            ]
        ),
        encoding="utf-8",
    )
    hashes = store.capture_file_hashes(job_id)
    store.write_manifest(
        job_id=job_id,
        manifest={
            "job_id": job_id,
            "url": url,
            "artifact_sha256": hashes,
            "tiles_total": 1,
            "operator_setting": "not part of the exported dataset",
        },
    )
    store.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))
    return paths


def _crawl(store, *, owner=None, finish=True, frontier=(), max_pages=200):
    journal = CrawlStore(store)
    config = CrawlConfig(
        seed_url="https://example.com/",
        max_pages=max_pages,
        max_depth=1,
        respect_robots_txt=False,
        crawl_delay_ms=0,
    )
    with queued_owner(owner):
        journal.create(crawl_id="corpus", owner=owner, config=asdict(config), options={}, limit=5)
        page = journal.activate_page("corpus", config.seed_url, owner=owner)
        assert page is not None and page.job_id is not None
        paths = _capture(store, page.job_id, page.url, owner=owner)
        journal.complete_page(
            "corpus",
            page,
            owner=owner,
            status="success",
            frontier=list(frontier),
            discovered_links=len(frontier),
        )
        if finish:
            assert journal.finish_if_idle("corpus", owner=owner)
    return journal, page, paths


async def test_complete_corpus_is_deterministic_and_preserves_exact_source_bytes_after_restart(
    store,
):
    _, page, paths = _crawl(store)
    document = await export_crawl(store, "corpus")
    try:
        content = document.content
        header, capture, summary = [json.loads(line) for line in content.splitlines()]
        assert (document.page_count, document.capture_count) == (1, 1)
        assert header["schema"] == "mdwb.crawl-export.v1"
        assert header["binary_artifacts_included"] is False
        assert capture["job_id"] == page.job_id
        assert capture["markdown"].encode("utf-8") == paths.markdown_path.read_bytes()
        assert (
            capture["markdown_sha256"]
            == hashlib.sha256(paths.markdown_path.read_bytes()).hexdigest()
        )
        assert capture["links"]["anchors"][0]["text"] == "Next page"
        assert capture["artifacts"][0]["path"] == "artifact/tiles/tile_0000.png"
        assert b"operator_setting" not in content
        assert b"Published fixture pixels" not in content
        assert summary["partial"] is False
        assert validate_crawl_export(content, "corpus", document.sha256) == summary
    finally:
        document.release()
    assert document.content == b""
    reopened = Store(store.config)
    try:
        second = await export_crawl(reopened, "corpus")
        try:
            assert second.content == content
        finally:
            second.release()
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_terminal_export_retains_failure_skip_and_unvisited_outcomes(store, terminal):
    urls = [
        "https://example.com/failed",
        "https://example.com/skip",
        "https://example.com/unvisited",
    ]
    journal, _, _ = _crawl(store, finish=False, frontier=urls, max_pages=2)
    journal.skip_page("corpus", urls[1], owner=None)
    failed = journal.activate_page("corpus", urls[0], owner=None)
    assert failed is not None
    journal.complete_page("corpus", failed, owner=None, status="failed", error="HTTP 404")
    if terminal == "failed":
        journal.request_failure("corpus", owner=None, error="Capture admission refused")
    elif terminal == "cancelled":
        journal.request_cancel("corpus", owner=None)
    assert journal.finish_if_idle("corpus", owner=None)
    document = await export_crawl(store, "corpus")
    try:
        rows = [json.loads(line) for line in document.content.splitlines()]
        assert rows[0]["status"] == terminal
        assert [row["status"] for row in rows[1:-1]] == ["success", "failed", "skipped", "pending"]
        assert rows[2]["error"] == "HTTP 404"
        assert all("markdown" not in row for row in rows[2:-1])
        summary = validate_crawl_export(document.content, "corpus", document.sha256)
        assert summary["counts"] == {
            "success": 1,
            "failed": 1,
            "cancelled": 0,
            "skipped": 1,
            "pending": 1,
        }
        assert summary["partial"] is True
    finally:
        document.release()


async def test_running_crawl_refuses_export_without_reading_any_source(store, monkeypatch):
    _crawl(store, finish=False)
    monkeypatch.setattr(
        crawl_export,
        "_read_file",
        lambda *a, **kw: pytest.fail("A running crawl must not read source files"),
    )
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert (caught.value.status, caught.value.code) == (409, "crawl_not_complete")


@pytest.mark.parametrize("resource", ["parent", "child"])
async def test_revoked_grant_is_checked_before_reading_sources(store, monkeypatch, resource):
    _, page, _ = _crawl(store, owner="alice")
    key = "crawl:corpus" if resource == "parent" else f"job:{page.job_id}"
    with store.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM resourceowner WHERE resource=?", (key,))
    monkeypatch.setattr(
        crawl_export, "_read_file", lambda *a, **kw: pytest.fail("Revoked data must not be read")
    )
    with queued_owner("alice"), pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 404


async def test_export_is_confined_to_current_owner_including_anonymous_promotions(store):
    _, page, _ = _crawl(store)
    with queued_owner("bob"), pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 404
    with store.session() as session:
        session.add(ResourceOwner(resource=f"job:{page.job_id}", owner_key="alice"))
        session.commit()
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 404


@pytest.mark.parametrize("artifact", ["out.md", "links.json", "artifact/artifacts.json"])
async def test_tampered_published_source_never_produces_a_partial_download(store, artifact):
    _, _, paths = _crawl(store)
    path = paths.root / artifact
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert (caught.value.status, caught.value.code) == (409, "source_mismatch")


async def test_conflicting_optional_tile_hash_is_rejected(store):
    _, page, paths = _crawl(store)
    manifest = json.loads(paths.manifest_path.read_bytes())
    manifest["artifact_sha256"]["artifact/tiles/tile_0000.png"] = "a" * 64
    store.write_manifest(job_id=page.job_id, manifest=manifest)
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.code == "source_mismatch"


async def test_capture_without_links_exports_an_explicit_empty_link_list(store):
    _, page, paths = _crawl(store)
    paths.links_path.rename(paths.links_path.with_suffix(".held"))
    manifest = json.loads(paths.manifest_path.read_bytes())
    manifest["artifact_sha256"] = store.capture_file_hashes(page.job_id)
    store.write_manifest(job_id=page.job_id, manifest=manifest)
    document = await export_crawl(store, "corpus")
    try:
        capture = json.loads(document.content.splitlines()[1])
        assert capture["links"] == []
        assert "links.json" not in capture["artifact_sha256"]
        assert (
            validate_crawl_export(document.content, "corpus", document.sha256)["capture_count"] == 1
        )
    finally:
        document.release()


@pytest.mark.parametrize("change", ["unpublished", "missing-published", "appeared"])
async def test_links_may_be_absent_only_when_publication_and_snapshot_agree(
    store, monkeypatch, change
):
    _, page, paths = _crawl(store)
    if change == "unpublished":
        manifest = json.loads(paths.manifest_path.read_bytes())
        manifest["artifact_sha256"].pop("links.json")
        store.write_manifest(job_id=page.job_id, manifest=manifest)
    else:
        paths.links_path.rename(paths.links_path.with_suffix(".held"))
        if change == "appeared":
            manifest = json.loads(paths.manifest_path.read_bytes())
            manifest["artifact_sha256"] = store.capture_file_hashes(page.job_id)
            store.write_manifest(job_id=page.job_id, manifest=manifest)
            original = crawl_export._capture_row

            def add_after_read(*args, **kwargs):
                result = original(*args, **kwargs)
                paths.links_path.write_text("[]", encoding="utf-8")
                return result

            monkeypatch.setattr(crawl_export, "_capture_row", add_after_read)
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 409
    assert (
        caught.value.code
        == {
            "unpublished": "source_unverified",
            "missing-published": "source_mismatch",
            "appeared": "source_changed",
        }[change]
    )


async def test_legacy_capture_without_publication_hashes_is_explicitly_refused(store):
    _, page, _ = _crawl(store)
    store.write_manifest(job_id=page.job_id, manifest={})
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert (caught.value.status, caught.value.code) == (409, "source_unverified")


async def test_export_requires_an_independent_database_publication_receipt(store):
    _, page, _ = _crawl(store)
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE runs SET manifest_sha256=NULL WHERE id=?", (page.job_id,)
        )
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert (caught.value.status, caught.value.code) == (409, "source_unverified")


async def test_coordinated_markdown_and_manifest_edits_cannot_publish_a_forged_corpus(store):
    _, page, paths = _crawl(store)
    original = store.fetch_run(page.job_id)
    assert original is not None
    paths.markdown_path.write_bytes(b"# Forged replacement\nRevenue is $999999999.\n")
    manifest = json.loads(paths.manifest_path.read_bytes())
    manifest["artifact_sha256"] = store.capture_file_hashes(page.job_id)
    paths.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert (caught.value.status, caught.value.code) == (409, "source_mismatch")
    retained = store.fetch_run(page.job_id)
    assert retained is not None and retained.manifest_sha256 == original.manifest_sha256


@pytest.mark.parametrize("warning", ["sweep", "validation"])
async def test_partial_capture_provenance_is_preserved_in_corpus_summary(store, warning):
    _, page, paths = _crawl(store)
    manifest = json.loads(paths.manifest_path.read_bytes())
    if warning == "sweep":
        manifest["sweep_stats"] = {"truncated_by_max_steps": True}
    else:
        manifest["validation_failures"] = ["OCR validation threshold exceeded"]
    store.write_manifest(job_id=page.job_id, manifest=manifest)
    document = await export_crawl(store, "corpus")
    try:
        rows = [json.loads(line) for line in document.content.splitlines()]
        assert rows[1]["warnings"]
        assert validate_crawl_export(document.content, "corpus", document.sha256)["partial"] is True
    finally:
        document.release()


async def test_cancelled_child_remains_an_explicit_uncaptured_page(store):
    journal, _, _ = _crawl(store, finish=False, frontier=["https://example.com/cancelled"])
    child = journal.activate_page("corpus", "https://example.com/cancelled", owner=None)
    assert child is not None
    journal.request_cancel("corpus", owner=None)
    journal.complete_page(
        "corpus", child, owner=None, status="cancelled", error="Stopped by the user"
    )
    assert journal.finish_if_idle("corpus", owner=None)
    document = await export_crawl(store, "corpus")
    try:
        rows = [json.loads(line) for line in document.content.splitlines()]
        assert rows[2]["status"] == "cancelled"
        assert rows[2]["error"] == "Stopped by the user"
        assert "markdown" not in rows[2]
        summary = validate_crawl_export(document.content, "corpus", document.sha256)
        assert summary["counts"]["cancelled"] == 1
        assert summary["partial"] is True
    finally:
        document.release()


@pytest.mark.parametrize(
    "change", ["parent_grant", "child_grant", "source", "journal", "identity", "receipt"]
)
async def test_export_rechecks_authorization_and_revision_after_reading_sources(
    store, monkeypatch, change
):
    _, page, paths = _crawl(store, owner="alice")
    original = crawl_export._capture_row

    def change_after_read(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "source":
            paths.markdown_path.write_bytes(b"Changed after the source was copied")
        else:
            with store.engine.begin() as connection:
                if change.endswith("grant"):
                    key = "crawl:corpus" if change == "parent_grant" else f"job:{page.job_id}"
                    connection.exec_driver_sql("DELETE FROM resourceowner WHERE resource=?", (key,))
                elif change == "journal":
                    connection.exec_driver_sql(
                        "UPDATE crawl_pages SET discovered_links=1 WHERE crawl_id='corpus'",
                    )
                elif change == "receipt":
                    connection.exec_driver_sql(
                        "UPDATE runs SET manifest_sha256=? WHERE id=?",
                        ("a" * 64, page.job_id),
                    )
                else:
                    connection.exec_driver_sql(
                        "UPDATE runs SET url=? WHERE id=?",
                        ("https://example.com/unrelated", page.job_id),
                    )
        return result

    monkeypatch.setattr(crawl_export, "_capture_row", change_after_read)
    with queued_owner("alice"), pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == (404 if change.endswith("grant") else 409)


@pytest.mark.parametrize(
    "bound", ["MAX_SOURCE_BYTES", "MAX_EXPORT_BYTES", "MAX_EXPORT_PAGES", "MAX_EXPORT_CAPTURES"]
)
async def test_export_refuses_oversized_sources_frontiers_and_corpora(store, monkeypatch, bound):
    _crawl(store)
    monkeypatch.setattr(
        crawl_export, bound, 0 if bound in {"MAX_EXPORT_PAGES", "MAX_EXPORT_CAPTURES"} else 32
    )
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 413


async def test_encoded_size_limit_includes_exact_utf8_json_and_final_newline(store, monkeypatch):
    _crawl(store)
    original = await export_crawl(store, "corpus")
    size = len(original.content)
    original.release()
    monkeypatch.setattr(crawl_export, "MAX_EXPORT_BYTES", size)
    exact = await export_crawl(store, "corpus")
    try:
        assert len(exact.content) == size
    finally:
        exact.release()
    monkeypatch.setattr(crawl_export, "MAX_EXPORT_BYTES", size - 1)
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 413


async def test_download_retains_export_capacity_until_released(store, monkeypatch):
    from fastapi import Request

    from app import main

    _crawl(store)
    monkeypatch.setattr(crawl_export, "_EXPORT_SLOTS", BoundedSemaphore(1))
    first = await export_crawl(store, "corpus")
    try:
        with pytest.raises(CrawlExportError) as caught:
            await export_crawl(store, "corpus")
        assert (caught.value.status, caught.value.code) == (429, "export_capacity")
        # The command line waits for its turn only if the answer names a time.
        busy = await main.crawl_export_failed(Request({"type": "http"}), caught.value)
        assert busy.headers["Retry-After"] == "1"
    finally:
        first.release()
    first.release()
    retry = await export_crawl(store, "corpus")
    retry.release()


async def test_repeated_cancellation_drains_worker_before_releasing_capacity(store, monkeypatch):
    _crawl(store)
    entered, leave = Event(), Event()
    original = crawl_export._read_file

    def blocked_read(*args, **kwargs):
        entered.set()
        assert leave.wait(5), "The test must release the blocked export worker"
        return original(*args, **kwargs)

    monkeypatch.setattr(crawl_export, "_read_file", blocked_read)
    monkeypatch.setattr(crawl_export, "_EXPORT_SLOTS", BoundedSemaphore(1))
    task = asyncio.create_task(export_crawl(store, "corpus"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        with pytest.raises(CrawlExportError) as caught:
            await export_crawl(store, "corpus")
        assert caught.value.status == 429
        task.cancel()
    finally:
        leave.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(crawl_export, "_read_file", original)
    retry = await export_crawl(store, "corpus")
    retry.release()


@pytest.mark.parametrize(
    "corruption", ["truncated", "digest", "identity", "markdown", "summary", "source_binding"]
)
async def test_client_validation_rejects_incomplete_or_inconsistent_downloads(store, corruption):
    _crawl(store)
    document = await export_crawl(store, "corpus")
    try:
        content = document.content
        rows = [json.loads(line) for line in content.splitlines()]
        if corruption == "truncated":
            rows.pop()
        elif corruption == "identity":
            rows[1]["crawl_id"] = "another-crawl"
        elif corruption == "markdown":
            rows[1]["markdown"] = "Changed after publication"
        elif corruption == "summary":
            rows[-1]["capture_count"] = 99
        elif corruption == "source_binding":
            rows[1]["artifact_sha256"]["out.md"] = "a" * 64
        content = b"".join(
            json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n" for row in rows
        )
        expected = "a" * 64 if corruption == "digest" else hashlib.sha256(content).hexdigest()
        with pytest.raises(ValueError):
            validate_crawl_export(content, "corpus", expected)
    finally:
        document.release()


@pytest.mark.parametrize(
    "row_index,field",
    [
        (0, "capture_count"),
        (0, "page_count"),
        (-1, "capture_count"),
        (-1, "page_count"),
        (-1, "markdown_bytes"),
        (1, "markdown_bytes"),
    ],
)
async def test_client_validation_does_not_treat_boolean_counts_as_integers(store, row_index, field):
    _crawl(store)
    document = await export_crawl(store, "corpus")
    try:
        rows = [json.loads(line) for line in document.content.splitlines()]
        rows[row_index][field] = True
        content = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        with pytest.raises(ValueError):
            validate_crawl_export(content, "corpus", hashlib.sha256(content).hexdigest())
        rows = [json.loads(line) for line in document.content.splitlines()]
        rows[-1]["counts"]["success"] = True
        content = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        with pytest.raises(ValueError):
            validate_crawl_export(content, "corpus", hashlib.sha256(content).hexdigest())
    finally:
        document.release()


@pytest.mark.parametrize("cause", ["failed", "cancelled", "warnings", "pending"])
async def test_client_validation_rejects_false_completeness_claims(store, cause):
    _crawl(store)
    document = await export_crawl(store, "corpus")
    try:
        rows = [json.loads(line) for line in document.content.splitlines()]
        if cause in {"failed", "cancelled"}:
            rows[0]["status"] = cause
        elif cause == "warnings":
            rows[1]["warnings"] = ["Capture reached its viewport-sweep limit."]
        else:
            rows.insert(
                2,
                {
                    "type": "page",
                    "crawl_id": "corpus",
                    "url": "https://example.com/pending",
                    "status": "pending",
                    "depth": 1,
                    "job_id": None,
                    "error": None,
                    "discovered_links": 0,
                },
            )
            rows[0]["page_count"] += 1
            rows[-1]["page_count"] += 1
            rows[-1]["counts"]["pending"] += 1
        content = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
        with pytest.raises(ValueError):
            validate_crawl_export(content, "corpus", hashlib.sha256(content).hexdigest())
    finally:
        document.release()


@pytest.mark.parametrize("saved_json", ["[]", "{", '{"seed_url":true}'])
async def test_malformed_persisted_journal_is_a_safe_refusal(store, saved_json):
    _crawl(store)
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE crawl_runs SET config=? WHERE crawl_id='corpus'", (saved_json,)
        )
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 409


@pytest.mark.parametrize(
    "manifest", ["[]", '{"artifact_sha256":{},"artifact_sha256":{}}', '{"artifact_sha256":NaN}']
)
async def test_malformed_publication_metadata_is_a_safe_refusal(store, manifest):
    _, _, paths = _crawl(store)
    paths.manifest_path.write_text(manifest, encoding="utf-8")
    with pytest.raises(CrawlExportError) as caught:
        await export_crawl(store, "corpus")
    assert caught.value.status == 409
