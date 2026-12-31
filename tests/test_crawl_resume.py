"""Continuation preserves published captures, frozen intent and durable identity."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
import json
from threading import Event

import pytest

from app import crawl_export
from app.auth import queued_owner
from app.crawl_export import export_crawl
from app.crawl_store import CrawlCapacityError, CrawlResumeError, CrawlStore
from app.crawler import CrawlConfig, CrawlOrchestrator
from app.jobs import JobManager, _capture_admission
from app.schemas import CrawlResumeRequest
from app.store import CaptureAdmissionConflict, CaptureAdmissionGone, StorageConfig, Store
from tests.test_crawl_export import _capture
from tests.test_durable_crawl import wait_status
from tests.test_job_manager import _fake_runner


@pytest.fixture
def store(tmp_path):
    value = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    yield value
    value.engine.dispose()


def _source(store, *, owner=None, max_pages=3, terminal="cancelled", frontier=(), links=()):
    journal = CrawlStore(store)
    config = CrawlConfig(
        seed_url="https://example.com/",
        max_pages=max_pages,
        max_depth=1,
        domain_allowlist=["example.com"],
        respect_robots_txt=False,
        crawl_delay_ms=0,
    )
    with queued_owner(owner):
        journal.create(crawl_id="source", owner=owner, config=asdict(config), options={}, limit=5)
        page = journal.activate_page("source", config.seed_url, owner=owner)
        assert page is not None and page.job_id is not None
        paths = _capture(store, page.job_id, page.url, owner=owner)
        paths.links_path.write_text(json.dumps([{"href": url} for url in links]), encoding="utf-8")
        manifest = json.loads(paths.manifest_path.read_bytes())
        manifest["artifact_sha256"] = store.capture_file_hashes(page.job_id)
        store.write_manifest(job_id=page.job_id, manifest=manifest)
        journal.complete_page(
            "source",
            page,
            owner=owner,
            status="success",
            frontier=list(frontier),
            discovered_links=len(frontier),
        )
        if terminal == "cancelled":
            journal.request_cancel("source", owner=owner)
        elif terminal == "failed":
            journal.request_failure("source", owner=owner, error="Capture admission refused")
        if terminal is not None:
            assert journal.finish_if_idle("source", owner=owner)
    return journal, page, paths


def _resume(journal, *, owner=None, max_pages=None, crawl_id="continued", key=None, limit=5):
    request = CrawlResumeRequest(max_pages=max_pages)
    admission = (
        _capture_admission(key, "crawl_resume", request, source_job_id="source") if key else None
    )
    return journal.resume(
        source_crawl_id="source",
        crawl_id=crawl_id,
        owner=owner,
        max_pages=max_pages,
        limit=limit,
        admission=admission,
    )


async def test_fork_preserves_original_export_and_real_capture_identity(store):
    pending, failed, skipped = (
        f"https://example.com/{name}" for name in ("pending", "failed", "skip")
    )
    journal, seed, _ = _source(store, terminal=None, frontier=[pending, failed, skipped])
    journal.skip_page("source", skipped, owner=None)
    failed_page = journal.activate_page("source", failed, owner=None)
    assert failed_page is not None
    journal.complete_page("source", failed_page, owner=None, status="failed", error="HTTP 503")
    journal.request_cancel("source", owner=None)
    before = journal.snapshot("source", owner=None)
    download = await export_crawl(store, "source")
    original = download.content
    download.release()

    result = _resume(journal)
    assert (result.source_crawl_id, result.reused_pages) == ("source", 1)
    assert result.options == {} and result.config == journal.get("source", owner=None).config
    after = journal.snapshot("continued", owner=None)
    assert after is not None and (after["completed"], after["pending"], after["failed"]) == (
        1,
        2,
        0,
    )
    assert after["results"][0]["job_id"] == seed.job_id
    with store.engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT url,status,job_id,error FROM crawl_pages WHERE crawl_id='continued' ORDER BY url"
        ).all()
        captures = connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one()
    assert captures == 1
    assert (failed, "pending", None, None) in rows
    assert (skipped, "skipped", None, None) in rows
    assert journal.snapshot("source", owner=None) == before
    same = await export_crawl(store, "source")
    try:
        assert same.content == original
    finally:
        same.release()
    catalog = journal.list_summaries(owner=None)
    continued = next(row for row in catalog["items"] if row["crawl_id"] == "continued")
    assert (continued["source_crawl_id"], continued["reused_pages"]) == ("source", 1)


def test_recovers_suppressed_verified_links_with_domain_fragment_and_depth_rules(store):
    journal, _, _ = _source(
        store,
        links=[
            "/next#section",
            "/next",
            "https://other.example/ignored",
            "#section",
            "#/route",
            "mailto:no@example.com",
        ],
    )
    result = _resume(journal)
    assert result.reused_pages == 1
    status = journal.snapshot("continued", owner=None)
    assert status is not None
    assert status["queued_urls"] == ["https://example.com/#/route", "https://example.com/next"]
    assert journal.snapshot("source", owner=None)["queued_urls"] == []


@pytest.mark.parametrize("recorded_url", [None, [], {}, 42, True])
def test_invalid_optional_document_url_keeps_verified_links_bound_to_requested_url(
    store, recorded_url
):
    journal, page, paths = _source(store, links=["/next"])
    manifest = json.loads(paths.manifest_path.read_bytes())
    manifest["source_metadata"] = {"document_url": recorded_url}
    assert page.job_id is not None
    store.write_manifest(job_id=page.job_id, manifest=manifest)
    _resume(journal)
    status = journal.snapshot("continued", owner=None)
    assert status is not None and status["queued_urls"] == ["https://example.com/next"]


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
def test_all_terminal_sources_continue_with_a_larger_total_budget(store, terminal):
    journal, _, _ = _source(
        store, max_pages=1, terminal=terminal, frontier=["https://example.com/next"]
    )
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal)
    assert caught.value.code == "crawl_budget_exhausted"
    continued = _resume(journal, max_pages=2)
    assert continued.config["max_pages"] == 2 and continued.reused_pages == 1
    assert journal.get("source", owner=None).config["max_pages"] == 1


def test_refuses_active_sources_decreased_limits_and_finished_work(store):
    journal, _, _ = _source(store, terminal=None)
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal)
    assert caught.value.code == "crawl_not_terminal"
    journal.request_cancel("source", owner=None)
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal, max_pages=2)
    assert caught.value.code == "crawl_budget_decreased"
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal)
    assert caught.value.code == "crawl_no_unfinished_pages"
    assert journal.get("continued", owner=None) is None


@pytest.mark.parametrize("artifact", ["out.md", "links.json", "artifact/artifacts.json"])
def test_changed_success_evidence_cannot_be_reused(store, artifact):
    journal, _, paths = _source(store, frontier=["https://example.com/next"])
    path = paths.root / artifact
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal, key="changed-source")
    assert caught.value.status == 409
    assert str(paths.root) not in str(caught.value)
    assert journal.get("continued", owner=None) is None
    with store.engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM capture_admission_receipts"
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize("resource", ["parent", "child"])
def test_new_continuation_requires_current_parent_and_child_grants(store, resource):
    journal, page, _ = _source(store, owner="alice", frontier=["https://example.com/next"])
    key = "crawl:source" if resource == "parent" else f"job:{page.job_id}"
    with store.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM resourceowner WHERE resource=?", (key,))
    with queued_owner("alice"), pytest.raises(CrawlResumeError) as caught:
        _resume(journal, owner="alice")
    assert caught.value.status == 404
    with queued_owner("bob"), pytest.raises(CrawlResumeError) as foreign:
        _resume(journal, owner="bob")
    assert foreign.value.status == 404


def test_keyed_replay_survives_restart_source_revocation_and_source_file_changes(store):
    journal, _, paths = _source(store, owner="alice", frontier=["https://example.com/next"])
    with queued_owner("alice"):
        original = _resume(journal, owner="alice", key="resume-once")
    with store.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM resourceowner WHERE resource='crawl:source'")
    paths.markdown_path.write_text("Changed after the continuation committed", encoding="utf-8")
    reopened = Store(store.config)
    try:
        with queued_owner("alice"):
            replay = _resume(
                CrawlStore(reopened), owner="alice", key="resume-once", crawl_id="unused"
            )
            assert replay.crawl_id == original.crawl_id
            with pytest.raises(CaptureAdmissionConflict):
                _resume(CrawlStore(reopened), owner="alice", key="resume-once", max_pages=4)
        with reopened.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM resourceowner WHERE resource='crawl:continued'")
        with queued_owner("alice"), pytest.raises(CaptureAdmissionGone):
            _resume(CrawlStore(reopened), owner="alice", key="resume-once")
    finally:
        reopened.engine.dispose()


def test_concurrent_keyed_continuation_commits_one_parent_and_receipt(store):
    journal, _, _ = _source(store, frontier=["https://example.com/next"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_resume, CrawlStore(store), key="shared", crawl_id=f"continued-{index}")
            for index in range(2)
        ]
        results = [future.result(timeout=10) for future in futures]
    assert results[0].crawl_id == results[1].crawl_id
    with store.engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one() == 2
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM capture_admission_receipts"
            ).scalar_one()
            == 1
        )
    assert journal.get(results[0].crawl_id, owner=None).reused_pages == 1


def test_capacity_refusal_is_atomic_and_same_key_can_retry(store):
    journal, _, _ = _source(store, frontier=["https://example.com/next"])
    with pytest.raises(CrawlCapacityError):
        _resume(journal, key="capacity", limit=0)
    assert journal.get("continued", owner=None) is None
    result = _resume(journal, key="capacity", limit=1)
    assert result.crawl_id == "continued"


def test_final_source_verification_refuses_revocation_during_preparation(store, monkeypatch):
    journal, page, _ = _source(store, owner="alice", frontier=["https://example.com/next"])
    read = crawl_export._capture_row

    def revoke_after_read(*args, **kwargs):
        result = read(*args, **kwargs)
        with store.engine.begin() as connection:
            connection.exec_driver_sql(
                "DELETE FROM resourceowner WHERE resource=?", (f"job:{page.job_id}",)
            )
        return result

    monkeypatch.setattr(crawl_export, "_capture_row", revoke_after_read)
    with queued_owner("alice"), pytest.raises(CrawlResumeError) as caught:
        _resume(journal, owner="alice", key="race")
    assert caught.value.status == 404
    assert journal.get("continued", owner="alice") is None


@pytest.mark.parametrize("bound", ["bytes", "frontier"])
def test_recovered_work_and_verification_have_total_limits(store, monkeypatch, bound):
    journal, _, _ = _source(store, links=["/a", "/b"])
    monkeypatch.setattr(
        crawl_export, "MAX_EXPORT_BYTES" if bound == "bytes" else "MAX_EXPORT_PAGES", 1
    )
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal)
    assert caught.value.status == 413
    assert journal.get("continued", owner=None) is None


async def test_real_coordinator_runs_only_unfinished_pages_and_exports_reused_capture(store):
    journal, seed, _ = _source(store, frontier=["https://example.com/next"])
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["url"])
        result, artifacts = await _fake_runner(**kwargs)
        # Publish hashes just as the real capture pipeline does; the
        # lightweight runner fixture omits that final publication step.
        result.manifest.artifact_sha256 = store.capture_file_hashes(kwargs["job_id"])
        store.write_manifest(job_id=kwargs["job_id"], manifest=result.manifest)
        return result, artifacts

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    try:
        continued = await crawler.resume_crawl_request(
            "source", CrawlResumeRequest(), idempotency_key="live"
        )
        result = await wait_status(crawler, continued, timeout=15)
        assert calls == ["https://example.com/next"]
        assert (result["completed"], result["reused_pages"], result["source_crawl_id"]) == (
            2,
            1,
            "source",
        )
        assert result["results"][0]["job_id"] == seed.job_id
        replay = await crawler.resume_crawl_request(
            "source", CrawlResumeRequest(), idempotency_key="live"
        )
        assert replay == continued and len(calls) == 1
        download = await export_crawl(store, continued)
        try:
            rows = [json.loads(line) for line in download.content.splitlines()]
            assert rows[1]["job_id"] == seed.job_id and rows[-1]["capture_count"] == 2
        finally:
            download.release()
        assert journal.get("source", owner=None).status == "cancelled"
    finally:
        await crawler.shutdown()
        await manager.shutdown()


async def test_cancellation_drains_continuation_admission_and_keeps_recoverable_parent(
    store, monkeypatch
):
    journal, _, _ = _source(store, frontier=["https://example.com/next"])
    entered, release = Event(), Event()
    real_resume = CrawlStore.resume

    def paused_resume(self, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return real_resume(self, **kwargs)

    monkeypatch.setattr(CrawlStore, "resume", paused_resume)
    manager = JobManager(store=store, runner=_fake_runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    monkeypatch.setattr(crawler, "_start_recovery", lambda: None)
    monkeypatch.setattr(crawler, "_schedule_durable", lambda record: None)
    task = asyncio.create_task(
        crawler.resume_crawl_request("source", CrawlResumeRequest(), idempotency_key="disconnect")
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        admission = _capture_admission(
            "disconnect", "crawl_resume", CrawlResumeRequest(), source_job_id="source"
        )
        receipt = store.fetch_capture_admission(owner=None, admission=admission)
        assert receipt is not None
        assert journal.get(receipt.job_id, owner=None).status == "running"
        assert (
            await crawler.resume_crawl_request(
                "source", CrawlResumeRequest(), idempotency_key="disconnect"
            )
            == receipt.job_id
        )
    finally:
        release.set()
        await crawler.shutdown()
        await manager.shutdown()


def test_existing_global_child_uniqueness_migrates_without_losing_any_journal_row(store):
    config = asdict(
        CrawlConfig(
            seed_url="https://example.com/",
            max_pages=3,
            max_depth=1,
            respect_robots_txt=False,
            crawl_delay_ms=0,
        )
    )
    started = datetime.now(timezone.utc).isoformat()
    _capture(store, "legacy-capture", config["seed_url"])
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE crawl_runs(crawl_id TEXT PRIMARY KEY,owner_key TEXT,config TEXT NOT NULL,"
            "options TEXT NOT NULL,status TEXT NOT NULL,started_at TEXT NOT NULL,finished_at TEXT,"
            "error TEXT,cancel_requested INTEGER NOT NULL DEFAULT 0)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE crawl_pages(crawl_id TEXT NOT NULL REFERENCES crawl_runs(crawl_id),"
            "url TEXT NOT NULL,depth INTEGER NOT NULL,status TEXT NOT NULL,job_id TEXT UNIQUE,"
            "started_at TEXT,error TEXT,discovered_links INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(crawl_id,url))"
        )
        connection.exec_driver_sql(
            "CREATE INDEX crawl_pages_frontier ON crawl_pages(crawl_id,status,depth,url)"
        )
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX crawl_one_active_page ON crawl_pages(crawl_id) WHERE status='active'"
        )
        connection.exec_driver_sql(
            "INSERT INTO crawl_runs VALUES ('source',NULL,?,'{}','cancelled',?,?,NULL,1)",
            (json.dumps(config), started, started),
        )
        connection.exec_driver_sql(
            "INSERT INTO crawl_pages VALUES ('source',?,0,'success','legacy-capture',?,NULL,1)",
            (config["seed_url"], started),
        )
        connection.exec_driver_sql(
            "INSERT INTO crawl_pages VALUES ('source','https://example.com/next',1,'pending',NULL,NULL,NULL,0)"
        )
        original = connection.exec_driver_sql("SELECT * FROM crawl_pages ORDER BY url").all()
    journal = CrawlStore(store)
    assert journal.list_summaries(owner=None)["items"][0]["reused_pages"] == 0
    resumed = _resume(journal)
    assert resumed.reused_pages == 1
    with store.engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT * FROM crawl_pages WHERE crawl_id='source' ORDER BY url"
            ).all()
            == original
        )
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM crawl_pages WHERE job_id='legacy-capture'"
            ).scalar_one()
            == 2
        )
        assert (
            connection.exec_driver_sql(
                "SELECT 1 FROM sqlite_master WHERE name='crawl_pages_before_resume'"
            ).first()
            is None
        )
        indexes = {row[1] for row in connection.exec_driver_sql("PRAGMA index_list(crawl_pages)")}
        assert "crawl_pages_frontier" in indexes and "crawl_one_active_page" not in indexes
    again = CrawlStore(store)
    again._ready()
    assert again.get("continued", owner=None) == resumed


def test_failed_seed_can_retry_with_no_successes_and_retains_frozen_options(store):
    journal = CrawlStore(store)
    config = asdict(CrawlConfig(seed_url="https://example.com/", max_pages=2, max_depth=0))
    options = {"capture_mode": "auto", "priority": "high", "reuse_cache": False}
    journal.create(crawl_id="source", owner=None, config=config, options=options, limit=1)
    page = journal.activate_page("source", config["seed_url"], owner=None)
    assert page is not None
    journal.complete_page("source", page, owner=None, status="failed", error="Temporary failure")
    assert journal.finish_if_idle("source", owner=None)
    resumed = _resume(journal)
    assert resumed.reused_pages == 0 and resumed.options == options
    pending = journal.next_page("continued", owner=None)
    assert pending is not None and pending.job_id is None and pending.error is None
    assert (pending.url, pending.depth, pending.status) == (config["seed_url"], 0, "pending")


def test_terminal_flag_cannot_hide_an_active_child(store):
    journal, _, _ = _source(store, terminal=None, frontier=["https://example.com/next"])
    assert journal.activate_page("source", "https://example.com/next", owner=None) is not None
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE crawl_runs SET status='cancelled',finished_at=? WHERE crawl_id='source'",
            (datetime.now(timezone.utc).isoformat(),),
        )
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal)
    assert caught.value.code == "crawl_invalid"


def test_manifest_replacement_after_source_read_is_refused_before_commit(store, monkeypatch):
    journal, _, paths = _source(store, frontier=["https://example.com/next"])
    read = crawl_export._capture_row

    def replace_after_read(*args, **kwargs):
        result = read(*args, **kwargs)
        manifest = json.loads(paths.manifest_path.read_bytes())
        manifest["navigation"] = {"document_url": "https://other.example/replaced"}
        paths.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return result

    monkeypatch.setattr(crawl_export, "_capture_row", replace_after_read)
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal)
    assert caught.value.status == 409 and journal.get("continued", owner=None) is None


def test_retired_policy_refuses_new_work_but_preserves_consumed_continuation(store, monkeypatch):
    import app.ocr_policy as policies

    journal, _, _ = _source(store, frontier=["https://example.com/next"])
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE crawl_runs SET options=? WHERE crawl_id='source'",
            (json.dumps({"ocr_policy": "olmOCR-2-7B-1025-FP8"}),),
        )
    first = _resume(journal, key="retired-policy")
    monkeypatch.setattr(policies, "load_model_policies", lambda: ())
    assert _resume(journal, key="retired-policy", crawl_id="unused") == first
    with pytest.raises(CrawlResumeError) as caught:
        _resume(journal, key="new-after-retirement", crawl_id="refused")
    assert (caught.value.status, caught.value.code) == (409, "crawl_request_unavailable")
    assert journal.get("refused", owner=None) is None
