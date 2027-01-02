"""Durable crawl recovery against real SQLite and the capture lifecycle."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
from threading import BoundedSemaphore, Event
from typing import cast

import pytest
import httpx

from app.auth import ResourceOwner, create_api_key, queued_owner
from app.crawler import CrawlConfig, CrawlOrchestrator
from app.crawl_store import CrawlNotFoundError, CrawlStore
from app.jobs import JobManager
from app.queue import JobPriority, JobQueue
from app.schemas import JobCreateRequest
from app.store import StorageConfig, Store
from tests.test_job_manager import _fake_runner


async def wait_status(crawler, crawl_id, *, status="completed", timeout=30):
    async with asyncio.timeout(timeout):
        while True:
            value = await crawler.aget_crawl_status(crawl_id)
            if value is not None and value["status"] == status:
                return value
            await asyncio.sleep(0.02)


async def wait_child(manager, job_id, *, state="DONE"):
    async with asyncio.timeout(30):
        while True:
            await manager.restore_job_history(job_id)
            snapshot = await asyncio.to_thread(manager.get_snapshot, job_id)
            if snapshot is not None and snapshot["state"] == state:
                return snapshot
            await asyncio.sleep(0.02)


def crawl_config(**overrides):
    return CrawlConfig(
        seed_url="https://example.com/",
        max_depth=overrides.pop("max_depth", 1),
        max_pages=overrides.pop("max_pages", 3),
        respect_robots_txt=False,
        crawl_delay_ms=0,
        domain_allowlist=["example.com"],
        **overrides,
    )


@pytest.mark.parametrize(
    ("seed", "domains", "allowed", "outside"),
    [
        (
            "https://[2001:db8::1]/",
            ["[2001:0DB8:0:0:0:0:0:1]:443"],
            "https://[2001:db8::1]:8443/article",
            "https://[2001:db8::2]/outside",
        ),
        (
            "https://xn--bcher-kva.example/",
            ["BÜCHER.example."],
            "https://docs.xn--bcher-kva.example/article",
            "https://xn--bcher-kva.example.attacker.test/outside",
        ),
    ],
)
async def test_recovery_applies_canonical_domain_scope_to_the_saved_frontier(
    tmp_path,
    seed,
    domains,
    allowed,
    outside,
):
    """Use real persisted page admission; the capture runner is an explicit fixture."""
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    original_store = Store(storage)
    journal = CrawlStore(original_store)
    config = CrawlConfig(
        seed_url=seed,
        domain_allowlist=domains,
        max_pages=5,
        max_depth=1,
        respect_robots_txt=False,
        crawl_delay_ms=0,
    )
    persisted = asdict(config)
    # Existing frontiers retain their original spelling across an upgrade.
    persisted["domain_allowlist"] = domains
    try:
        journal.create(
            crawl_id="domain-scope-recovery",
            owner=None,
            config=persisted,
            options={"reuse_cache": False},
            limit=1,
        )
        page = journal.activate_page("domain-scope-recovery", seed, owner=None)
        assert page is not None
        journal.complete_page(
            "domain-scope-recovery",
            page,
            owner=None,
            status="success",
            discovered_links=2,
            frontier=[allowed, outside],
        )
    finally:
        await original_store.aclose()

    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["url"])
        return await _fake_runner(**kwargs)

    reopened_store = Store(storage)
    manager = JobManager(store=reopened_store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    try:
        await crawler.recover_pending()
        result = await wait_status(crawler, "domain-scope-recovery", timeout=10)
        assert calls == [allowed]
        assert result["completed"] == 2 and result["failed"] == result["pending"] == 0
        with reopened_store.engine.connect() as connection:
            refused = connection.exec_driver_sql(
                "SELECT status,job_id FROM crawl_pages WHERE crawl_id=? AND url=?",
                ("domain-scope-recovery", outside),
            ).one()
        assert tuple(refused) == ("skipped", None)
        child = next(row for row in result["results"] if row["url"] == allowed)
        assert child["status"] == "success"
        saved_child = reopened_store.fetch_run(child["job_id"])
        assert saved_child is not None and saved_child.status == "DONE"
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await reopened_store.aclose()


@pytest.mark.parametrize("status", [404, 503])
async def test_http_error_page_keeps_artifacts_and_cannot_expand_the_frontier(tmp_path, status):
    from app.crawler import submit_and_wait_for_job

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls = []

    async def runner(**kwargs):
        url, job_id = kwargs["url"], kwargs["job_id"]
        calls.append(url)
        result, artifacts = await _fake_runner(**kwargs)
        code = status if url.endswith("/missing") else 200
        result.manifest.navigation = {"status": code, "document_url": url, "response_url": url}
        store.write_manifest(job_id=job_id, manifest=result.manifest)
        targets = {
            "https://example.com/": ["/missing", "/article"],
            "https://example.com/missing": ["/trap"],
        }.get(url, [])
        store.write_links(job_id=job_id, links=[{"href": target} for target in targets])
        return result, artifacts

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    try:
        crawl_id = await crawler.start_crawl(
            crawl_config(max_depth=2, max_pages=5), reuse_cache=False
        )
        result = await wait_status(crawler, crawl_id, timeout=20)
        assert (result["completed"], result["failed"]) == (2, 1)
        assert sorted(calls) == [
            "https://example.com/",
            "https://example.com/article",
            "https://example.com/missing",
        ]
        failed = next(row for row in result["results"] if row["status"] == "failed")
        assert failed["error"] == f"Main document navigation returned HTTP {status}"
        assert failed["discovered_links"] == 0
        saved_child = store.fetch_run(failed["job_id"])
        assert saved_child is not None and saved_child.status == "DONE"
        assert store.read_manifest(failed["job_id"])["navigation"]["status"] == status
        links = store.read_links(failed["job_id"])
        assert isinstance(links, list) and links[0]["href"] == "/trap"
        with pytest.raises(RuntimeError, match=f"HTTP {status}") as exc:
            await submit_and_wait_for_job(manager, url=failed["url"], reuse_cache=False)
        assert getattr(exc.value, "job_id", None)
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_restart_preserves_frontier_completed_pages_owner_and_active_child_id(
    tmp_path, monkeypatch
):
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    first_store, second_store = Store(storage), Store(storage)
    entered = asyncio.Event()
    calls = []

    def links(store, job_id):
        run = store.fetch_run(job_id)
        return (
            [{"href": "/a"}, {"href": "/b"}, {"href": "https://foreign.test/"}]
            if run.url.endswith("/")
            else []
        )

    monkeypatch.setattr(Store, "read_links", links)

    async def first_runner(**kwargs):
        calls.append((kwargs["url"], kwargs["job_id"]))
        if kwargs["url"].endswith("/a"):
            entered.set()
            await asyncio.Event().wait()
        return await _fake_runner(**kwargs)

    async def resumed_runner(**kwargs):
        calls.append((kwargs["url"], kwargs["job_id"]))
        return await _fake_runner(**kwargs)

    first = JobManager(store=first_store, runner=first_runner)
    second = JobManager(store=second_store, runner=resumed_runner)
    before = CrawlOrchestrator(job_manager=first)
    after = CrawlOrchestrator(job_manager=second)
    try:
        with queued_owner("alice"):
            crawl_id = await before.start_crawl(crawl_config(), reuse_cache=False)
            await asyncio.wait_for(entered.wait(), 5)
            checkpoint = await before.aget_crawl_status(crawl_id)
            assert checkpoint is not None
            active_id = next(
                row["job_id"] for row in checkpoint["results"] if row["url"].endswith("/a")
            )
        with queued_owner("bob"):
            assert await after.aget_crawl_status(crawl_id) is None
            assert not await after.cancel_crawl(crawl_id)
        await before.shutdown()
        await first.shutdown()
        active = first_store.fetch_run(active_id)
        assert active is not None and active.status == "CAPTURING"
        # Service startup has no user identity. Recovery restores the saved owner.
        await after.recover_pending()
        with queued_owner("alice"):
            result = await wait_status(after, crawl_id)
        assert result["completed"] == 3 and result["failed"] == 0
        assert result["visited"] == 3 and result["pending"] == 0
        assert (
            next(row["job_id"] for row in result["results"] if row["url"].endswith("/a"))
            == active_id
        )
        counts = Counter(url for url, _ in calls)
        assert counts == {
            "https://example.com/": 1,
            "https://example.com/a": 2,
            "https://example.com/b": 1,
        }
        assert len({job_id for _, job_id in calls}) == 3
        with second_store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 3
            assert connection.exec_driver_sql(
                "SELECT DISTINCT owner_key FROM runs"
            ).scalars().all() == ["alice"]
    finally:
        await before.shutdown()
        await after.shutdown()
        await first.shutdown()
        await second.shutdown()
        await first_store.aclose()
        await second_store.aclose()


async def test_recovered_crawl_visits_hash_routes_once_and_keeps_document_anchors_out(tmp_path):
    from app.dom_links import extract_links_from_dom, serialize_links

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    seed = "https://example.com/start"
    document = "https://example.com/manual/?edition=2"
    home, guide, api, legacy = (
        document + fragment for fragment in ("#/home", "#/guide", "#!/api?rev=2", "#!legacy")
    )
    calls = []

    async def runner(**kwargs):
        url, job_id = kwargs["url"], kwargs["job_id"]
        calls.append(url)
        result, artifacts = await _fake_runner(**kwargs)
        effective = home if url == seed else url
        result.manifest.navigation = {"document_url": effective, "status": 200}
        store.write_manifest(job_id=job_id, manifest=result.manifest)
        html = {
            seed: '<a href="#/home">Home</a><a href="#/guide">Guide</a><a href="#toc">Contents</a>',
            guide: f'<a href="{guide}">Self</a><a href="{api}">API</a><a href="#!">Menu</a>',
        }.get(url, "")
        links = serialize_links(extract_links_from_dom(html, base_url=effective))
        if url == seed:
            # Captures written before route-aware harvesting saved relative fragments.
            links.extend(
                [
                    {"href": "#/guide"},
                    {"href": "#!legacy"},
                    {"href": "https://outside.test/#/guide"},
                    {"href": "/appendix#section"},
                ]
            )
        store.write_links(job_id=job_id, links=links)
        return result, artifacts

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    try:
        with queued_owner("alice"):
            config = replace(crawl_config(max_depth=2, max_pages=8), seed_url=seed)
            journal.create(
                crawl_id="hash-routes",
                owner="alice",
                config=asdict(config),
                options={"reuse_cache": True},
                limit=1,
            )
            page = journal.activate_page("hash-routes", seed, owner="alice")
            assert page and page.job_id
            await manager.ensure_crawl_child(page.job_id, JobCreateRequest(url=seed), owner="alice")
            await wait_child(manager, page.job_id)
        # Recover after the seed capture committed, before the frontier was expanded.
        await crawler.recover_pending()
        with queued_owner("alice"):
            result = await wait_status(crawler, "hash-routes")
        expected = {
            (seed, 0),
            ("https://example.com/appendix", 1),
            (guide, 1),
            (legacy, 1),
            (api, 2),
        }
        assert calls[0] == seed and calls[-1] == api
        assert Counter(calls) == Counter(url for url, _ in expected)
        assert result["completed"] == len(expected) and result["failed"] == 0
        assert {(r["url"], r["depth"]) for r in result["results"]} == expected
        assert len({r["job_id"] for r in result["results"]}) == len(expected)
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_recovery_finishes_a_previously_admitted_incomplete_url_and_its_sibling(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["url"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    config = replace(crawl_config(), domain_allowlist=[])
    valid = "https://example.com/readable"
    try:
        journal.create(
            crawl_id="incomplete-target",
            owner=None,
            config=asdict(config),
            options={"reuse_cache": False},
            limit=1,
        )
        seed = journal.activate_page("incomplete-target", config.seed_url, owner=None)
        assert seed and seed.job_id
        journal.complete_page(
            "incomplete-target",
            seed,
            owner=None,
            status="success",
            discovered_links=3,
            frontier=["https://", "https://example.com:port", valid],
        )
        incomplete = journal.activate_page("incomplete-target", "https://", owner=None)
        assert incomplete and incomplete.job_id
        await crawler.recover_pending()
        result = await wait_status(crawler, "incomplete-target", timeout=3)
        assert result["completed"] == 2 and result["failed"] == 1
        failed = next(row for row in result["results"] if row["status"] == "failed")
        assert (
            failed["job_id"] == incomplete.job_id and failed["error"] == "Invalid crawl target URL"
        )
        assert calls == [valid]
        assert store.fetch_run(incomplete.job_id) is None
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_resume_reuses_child_finished_before_parent_page_commit(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    try:
        with queued_owner("alice"):
            journal.create(
                crawl_id="crawl-before-result",
                owner="alice",
                config=asdict(crawl_config(max_depth=0, max_pages=1)),
                options={"profile_id": None, "ocr_policy": None, "reuse_cache": False},
                limit=32,
            )
            page = journal.activate_page(
                "crawl-before-result", "https://example.com/", owner="alice"
            )
            assert page is not None and page.job_id
            request = JobCreateRequest(url=page.url, reuse_cache=False)
            await manager.ensure_crawl_child(page.job_id, request, owner="alice")
            await wait_child(manager, page.job_id)
            # Simulate death after the child committed DONE and before the parent
            # atomically saved its result and newly discovered frontier.
            saved = journal.snapshot("crawl-before-result", owner="alice")
            assert saved is not None and saved["completed"] == 0
        await crawler.recover_pending()
        with queued_owner("alice"):
            result = await wait_status(crawler, "crawl-before-result")
        assert result["completed"] == 1
        assert result["results"][0]["job_id"] == page.job_id
        assert calls == [page.job_id]
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_cross_replica_cancel_drains_active_child_and_keeps_owner_isolation(tmp_path):
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    manager = JobManager(store=store, runner=runner)
    peer = JobManager(store=peer_store, runner=_fake_runner)
    crawler, other = CrawlOrchestrator(job_manager=manager), CrawlOrchestrator(job_manager=peer)
    try:
        with queued_owner("alice"):
            crawl_id = await crawler.start_crawl(crawl_config(), reuse_cache=False)
            await asyncio.wait_for(entered.wait(), 5)
        with queued_owner("bob"):
            assert not await other.cancel_crawl(crawl_id)
        # The old traversal releases its fence while its independently owned
        # capture keeps running. A cold local manager must cancel that writer
        # through durable intent rather than merely overwrite its status.
        await crawler.shutdown()
        with queued_owner("alice"):
            assert await other.cancel_crawl(crawl_id)
            visible = await other.aget_crawl_status(crawl_id)
            assert visible is not None
            assert visible["cancel_requested"]
            result = await wait_status(other, crawl_id, status="cancelled")
        assert cleaned.is_set()
        assert result["completed"] == 0 and result["visited"] == 1
        child = result["results"][0]
        assert child["status"] == "cancelled"
        saved = store.fetch_run(child["job_id"])
        assert saved is not None and saved.status == "CANCELLED"
        assert not manager._tasks
    finally:
        await crawler.shutdown()
        await other.shutdown()
        await manager.shutdown()
        await peer.shutdown()
        await store.aclose()
        await peer_store.aclose()


class RecordingQueue:
    def __init__(self):
        self.deliveries = []
        self.enqueued = asyncio.Event()

    async def enqueue(self, *args, **kwargs):
        self.deliveries.append(kwargs)
        self.enqueued.set()
        return kwargs["job_id"]

    async def cancel_job(self, job_id):
        return False

    async def close(self):
        pass


@pytest.mark.parametrize("profile_id", [None, "work"])
async def test_mixed_pdf_crawl_survives_restart_and_dispatches_the_saved_mode(
    tmp_path, monkeypatch, profile_id
):
    from app import jobs
    from app.profiles import import_profile
    from app.schemas import CrawlRequest, uses_pdf_capture
    from app.store import CaptureAdmissionConflict

    seed = "https://example.com/index"
    paper = "https://example.com/report%2EPdF?edition=2"
    article = "https://example.com/story?q=paper.pdf"
    profiles = tmp_path / "profiles"
    monkeypatch.setattr(
        jobs,
        "global_settings",
        replace(
            jobs.global_settings,
            storage=replace(jobs.global_settings.storage, profiles_root=profiles),
        ),
    )
    if profile_id is not None:
        import_profile(profiles, profile_id, {"cookies": [], "origins": []}, expected_revision=None)
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, worker_store = Store(storage), Store(storage)
    queue = RecordingQueue()
    manager = JobManager(store=store, dispatch_queue=cast(JobQueue, queue))
    modes = {}

    async def runner(**kwargs):
        config = kwargs["config"]
        assert config.profile_id == profile_id
        modes[config.url] = uses_pdf_capture(config.url, config.capture_mode)
        result = await _fake_runner(**kwargs)
        if config.url == seed:
            worker_store.write_links(
                job_id=kwargs["job_id"],
                links=[
                    {"href": "/report%2EPdF?edition=2#page=2"},
                    {"href": paper},
                    {"href": article},
                    {"href": "https://outside.test/report.pdf"},
                ],
            )
        return result

    worker = JobManager(store=worker_store, runner=runner)
    crawler, recovered = (
        CrawlOrchestrator(job_manager=manager),
        CrawlOrchestrator(job_manager=manager),
    )
    body = {
        "url": seed,
        "max_pages": 4,
        "domain_allowlist": ["example.com"],
        "respect_robots_txt": False,
        "crawl_delay_ms": 0,
        "reuse_cache": False,
        "profile_id": profile_id,
    }
    original = CrawlRequest.model_validate(body)
    assert "capture_mode" not in original.model_dump(mode="json")
    request = CrawlRequest.model_validate({**body, "capture_mode": "auto"})
    try:
        crawl_id = await crawler.start_crawl_request(request, idempotency_key="mixed-crawl")
        await asyncio.wait_for(queue.enqueued.wait(), 5)
        await crawler.shutdown()
        assert (
            await recovered.start_crawl_request(request, idempotency_key="mixed-crawl") == crawl_id
        )
        with pytest.raises(CaptureAdmissionConflict):
            await recovered.start_crawl_request(original, idempotency_key="mixed-crawl")
        with pytest.raises(ValueError, match="capture mode conflicts"):
            await manager.ensure_crawl_child(
                queue.deliveries[0]["job_id"],
                JobCreateRequest(url=seed, reuse_cache=False, profile_id=profile_id),
            )
        for index in range(3):
            await asyncio.wait_for(queue.enqueued.wait(), 6)
            queue.enqueued.clear()
            delivery = queue.deliveries[index]
            assert delivery["request_options"]["capture_mode"] == "auto"
            assert delivery["request_options"].get("profile_id") == profile_id
            await worker.run_queued_capture(
                delivery["job_id"],
                JobCreateRequest.model_validate(delivery["request_options"]),
                retry=False,
                cache_key=delivery["cache_key"],
            )
        result = await wait_status(recovered, crawl_id)
        assert result["completed"] == len(queue.deliveries) == 3
        assert modes == {seed: False, paper: True, article: False}
    finally:
        await crawler.shutdown()
        await recovered.shutdown()
        await manager.shutdown()
        await worker.shutdown()
        await store.aclose()
        await worker_store.aclose()


async def test_remote_crawl_restart_keeps_dispatch_and_reuses_worker_result(tmp_path):
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store, worker_store = Store(storage), Store(storage), Store(storage)
    queue = RecordingQueue()
    manager = JobManager(store=store, dispatch_queue=cast(JobQueue, queue))
    peer = JobManager(store=peer_store, dispatch_queue=cast(JobQueue, queue))
    worker = JobManager(store=worker_store, runner=_fake_runner)
    crawler, after = CrawlOrchestrator(job_manager=manager), CrawlOrchestrator(job_manager=peer)
    try:
        with queued_owner("alice"):
            crawl_id = await crawler.start_crawl(
                crawl_config(max_depth=0), reuse_cache=False, priority="high"
            )
            await asyncio.wait_for(queue.enqueued.wait(), 5)
        await crawler.shutdown()
        await after.recover_pending()
        delivery = queue.deliveries[0]
        assert delivery["request_options"]["reuse_cache"] is False
        assert delivery["request_options"]["priority"] == "high"
        assert delivery["priority"] == JobPriority.HIGH
        with queued_owner("alice"):
            await worker.run_queued_capture(
                delivery["job_id"],
                JobCreateRequest.model_validate(delivery["request_options"]),
                retry=False,
                cache_key=delivery["cache_key"],
            )
            result = await wait_status(after, crawl_id)
        assert len(queue.deliveries) == 1
        assert result["completed"] == 1
        assert result["results"][0]["job_id"] == delivery["job_id"]
        assert not manager._tasks and not peer._tasks
    finally:
        await crawler.shutdown()
        await after.shutdown()
        await manager.shutdown()
        await peer.shutdown()
        await worker.shutdown()
        await store.aclose()
        await peer_store.aclose()
        await worker_store.aclose()


@pytest.mark.parametrize("original,replacement", [("normal", "high"), ("high", "normal")])
async def test_stable_crawl_child_cannot_change_priority(tmp_path, original, replacement):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = RecordingQueue()
    manager = JobManager(store=store, dispatch_queue=cast(JobQueue, queue))
    request = JobCreateRequest(url="https://example.com/", reuse_cache=False, priority=original)
    try:
        with queued_owner("alice"):
            first = await manager.ensure_crawl_child("priority-child", request, owner="alice")
            same = await manager.ensure_crawl_child("priority-child", request, owner="alice")
            assert same["id"] == first["id"]
            with pytest.raises(ValueError, match="priority conflicts"):
                await manager.ensure_crawl_child(
                    "priority-child",
                    request.model_copy(update={"priority": replacement}),
                    owner="alice",
                )
            assert len(queue.deliveries) == 1
            assert queue.deliveries[0]["priority"] == JobPriority[original.upper()]
            saved = store.fetch_dispatch("priority-child", owner="alice")
            assert saved is not None and saved[0].get("priority", "normal") == original
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    "parent_priority,child_priority,expected",
    [
        (None, None, True),
        ("normal", None, True),
        (None, "normal", True),
        ("normal", "normal", True),
        ("high", "high", True),
        (None, "high", False),
        ("high", None, False),
        ("normal", "high", False),
        ("high", "normal", False),
    ],
)
async def test_crawl_recovery_compares_normalized_priority(
    tmp_path, parent_priority, child_priority, expected
):
    from app.crawl_store import matches_crawl_child

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    options = {"reuse_cache": False}
    if parent_priority is not None:
        options["priority"] = parent_priority
    request = {"url": "https://example.com/", "reuse_cache": False}
    if child_priority is not None:
        request["priority"] = child_priority
    try:
        crawl = journal.create(
            crawl_id="priority-identity",
            owner=None,
            config=asdict(crawl_config()),
            options=options,
            limit=1,
        )
        page = journal.activate_page(crawl.crawl_id, request["url"], owner=None)
        assert page is not None
        assert (
            matches_crawl_child(crawl, page, url=page.url, profile_id=None, request=request)
            is expected
        )
        assert matches_crawl_child(crawl, page, url=page.url, profile_id=None, request=None) is (
            parent_priority in {None, "normal"}
        )
    finally:
        await store.aclose()


async def test_cancel_persisted_identity_before_admission_never_creates_capture(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    try:
        journal.create(
            crawl_id="crawl-before-admission",
            owner=None,
            config=asdict(crawl_config()),
            options={"reuse_cache": False},
            limit=32,
        )
        page = journal.activate_page("crawl-before-admission", "https://example.com/", owner=None)
        assert page and page.job_id
        assert await crawler.cancel_crawl("crawl-before-admission")
        result = await wait_status(crawler, "crawl-before-admission", status="cancelled")
        assert result["results"][0]["job_id"] == page.job_id
        assert result["results"][0]["status"] == "cancelled"
        assert store.fetch_run(page.job_id) is None
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_stable_dispatch_reuse_precedes_capacity_and_rejects_conflicts(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = RecordingQueue()
    manager = JobManager(store=store, dispatch_queue=cast(JobQueue, queue))
    request = JobCreateRequest(url="https://example.com/", reuse_cache=False)
    try:
        with queued_owner("alice"):
            initial = await manager.ensure_crawl_child("stable-child", request, owner="alice")
            saved = store.fetch_dispatch("stable-child", owner="alice")
            assert saved is not None
            assert not store.reserve_dispatch(
                job_id="stable-child",
                owner="alice",
                request=saved[0],
                cache_key="a-new-process-must-not-replace-the-original-key",
                snapshot={},
                limit=0,
            )
            again = await manager.ensure_crawl_child("stable-child", request, owner="alice")
            assert again["id"] == initial["id"]
            again_saved = store.fetch_dispatch("stable-child", owner="alice")
            assert again_saved is not None and again_saved[1] == saved[1]
            with pytest.raises(ValueError, match="conflicts"):
                store.reserve_dispatch(
                    job_id="stable-child",
                    owner="bob",
                    request=saved[0],
                    cache_key=saved[1],
                    snapshot={},
                    limit=100,
                )
            assert len(store.read_job_events("stable-child", owner="alice")) == 1
            assert len(queue.deliveries) == 1
        assert store.fetch_dispatch("stable-child", owner=None) is None
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("cancelled_waiter", [False, True], ids=["service-pause", "sdk-cancel"])
async def test_pause_during_cached_child_admission_drains_clone_and_reuses_it(
    tmp_path, monkeypatch, cancelled_waiter
):
    import app.jobs as jobs

    base = jobs.global_settings
    monkeypatch.setattr(jobs, "global_settings", replace(base, ocr=replace(base.ocr, local_url="")))
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    peer = JobManager(store=peer_store, runner=runner)
    crawler, after = CrawlOrchestrator(job_manager=manager), CrawlOrchestrator(job_manager=peer)
    entered, release = Event(), Event()
    shutdown = None
    try:
        source = await manager.create_job(
            JobCreateRequest(url="https://example.com/", reuse_cache=False)
        )
        await manager._tasks[source["id"]]
        store.write_markdown(job_id=source["id"], content="# Cached crawl page\n")
        register = store.register_cached_run

        def gated_clone(**kwargs):
            entered.set()
            assert release.wait(5), "the test must release admitted cache writes"
            return register(**kwargs)

        monkeypatch.setattr(store, "register_cached_run", gated_clone)
        crawl_id = await crawler.start_crawl(
            crawl_config(max_depth=0), reuse_cache=True, priority="high"
        )
        assert await asyncio.to_thread(entered.wait, 3)
        pending = await crawler.aget_crawl_status(crawl_id)
        assert pending is not None
        admitted_id = pending["results"][0]["job_id"]
        shutdown = asyncio.create_task(
            crawler.wait_for_crawl(crawl_id) if cancelled_waiter else crawler.shutdown()
        )
        if cancelled_waiter:
            await asyncio.sleep(0)
            shutdown.cancel()
            # The clone now owns a durable reservation before native copying.
            # Make cancellation win before releasing that admitted write.
            async with asyncio.timeout(3):
                while await asyncio.to_thread(store.dispatch_cancel_reason, admitted_id) is None:
                    await asyncio.sleep(0.01)
            assert store.dispatch_cancel_reason(admitted_id) == "crawl cancelled"
        await asyncio.sleep(0.03)
        assert not shutdown.done(), (
            "pausing must drain a stable cache clone before releasing its parent"
        )
        if cancelled_waiter:
            shutdown.cancel()
        release.set()
        if cancelled_waiter:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(shutdown, 3)
            await crawler.shutdown()
        else:
            await asyncio.wait_for(shutdown, 3)
        await manager.shutdown()
        await after.recover_pending()
        result = await wait_status(
            after, crawl_id, status="cancelled" if cancelled_waiter else "completed"
        )
        child_id = result["results"][0]["job_id"]
        assert child_id == admitted_id
        child = peer_store.fetch_run(child_id)
        expected = "CANCELLED" if cancelled_waiter else "DONE"
        assert child is not None and child.status == expected and child.cache_hit
        assert child.cache_source_job_id == source["id"]
        source_record = peer_store.fetch_run(source["id"])
        assert source_record is not None and source_record.status == "DONE"
        saved = peer_store.fetch_dispatch(child_id, owner=None)
        assert saved is not None and saved[0]["priority"] == "high"
        repeated = await peer.ensure_crawl_child(
            child_id,
            JobCreateRequest(url=source["url"], priority="high"),
            owner=None,
        )
        assert repeated["state"] == expected
        states = [
            event.get("snapshot", {}).get("state")
            for event in peer_store.read_job_events(child_id, owner=None)
        ]
        assert states[-1] == expected
        if cancelled_waiter:
            assert "DONE" not in states
        assert child_id != source["id"]
        assert calls == [source["id"]]
        assert peer_store.read_markdown(child_id) == "# Cached crawl page\n"
    finally:
        release.set()
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await crawler.shutdown()
        await after.shutdown()
        await manager.shutdown()
        await peer.shutdown()
        await store.aclose()
        await peer_store.aclose()


async def test_shutdown_drains_cancelled_parent_admission_and_recovery_finds_it(
    tmp_path, monkeypatch
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    after = CrawlOrchestrator(job_manager=manager)
    entered, release = Event(), Event()
    assert crawler._durable is not None
    create = crawler._durable.create

    def delayed_create(**kwargs):
        entered.set()
        assert release.wait(5), "the test must release parent admission"
        return create(**kwargs)

    monkeypatch.setattr(crawler._durable, "create", delayed_create)
    admission = asyncio.create_task(
        crawler.start_crawl(crawl_config(max_depth=0), reuse_cache=False)
    )
    shutdown = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        admission.cancel()
        shutdown = asyncio.create_task(crawler.shutdown())
        await asyncio.sleep(0.03)
        assert not admission.done() and not shutdown.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await admission
        await asyncio.wait_for(shutdown, 3)
        persisted = CrawlStore(store).recoverable(limit=32)
        assert len(persisted) == 1
        await after.recover_pending()
        result = await wait_status(after, persisted[0].crawl_id)
        assert result["completed"] == 1
        assert not crawler._admissions
    finally:
        release.set()
        admission.cancel()
        await asyncio.gather(admission, return_exceptions=True)
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await crawler.shutdown()
        await after.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_crawl_api_reads_completed_status_from_a_cold_replica(tmp_path, monkeypatch):
    import app.main as api

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    manager, peer = JobManager(store=store, runner=_fake_runner), JobManager(store=peer_store)
    crawler, cold = CrawlOrchestrator(job_manager=manager), CrawlOrchestrator(job_manager=peer)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "_crawler", crawler)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            started = await client.post(
                "/jobs/crawl",
                json={
                    "url": "https://example.com/",
                    "max_pages": 1,
                    "max_depth": 0,
                    "respect_robots_txt": False,
                    "crawl_delay_ms": 0,
                    "reuse_cache": False,
                },
            )
            assert started.status_code == 202, started.text
            crawl_id = started.json()["crawl_id"]
            complete = await wait_status(crawler, crawl_id)
            catalog = await client.get("/crawl")
            assert catalog.status_code == 200, catalog.text
            listed = catalog.json()
            assert listed["total"] == listed["filtered"] == 1
            assert listed["items"][0]["crawl_id"] == crawl_id
            assert listed["items"][0]["completed"] == 1
            assert "results" not in listed["items"][0]
            assert "queued_urls" not in listed["items"][0]
            await crawler.shutdown()
            monkeypatch.setattr(api, "_crawler", cold)
            monkeypatch.setattr(api, "JOB_MANAGER", peer)
            monkeypatch.setattr(api, "store", peer_store)
            cold_catalog = await client.get("/crawl")
            assert cold_catalog.status_code == 200, cold_catalog.text
            assert cold_catalog.json() == listed
            restored = await client.get(f"/crawl/{crawl_id}")
            assert restored.status_code == 200, restored.text
            payload = restored.json()
            assert payload["status"] == "completed" and payload["completed"] == 1
            assert payload["cancel_requested"] is False
            assert payload["results"] == complete["results"]
            unchanged = await client.post(f"/crawl/{crawl_id}/cancel")
            assert unchanged.status_code == 200
            assert unchanged.json()["status"] == "completed"
            assert not unchanged.json()["cancel_requested"]
            assert (await client.get("/crawl/nonexistent")).status_code == 404
    finally:
        await crawler.shutdown()
        await cold.shutdown()
        await manager.shutdown()
        await peer.shutdown()
        await store.aclose()
        await peer_store.aclose()


def _seed_crawl_catalog(store):
    journal = CrawlStore(store)
    entries = [
        ("alice-pending", "owner:alice", "2026-01-06T00:00:00+00:00"),
        ("alice-running", "owner:alice", "2026-01-05T00:00:00+00:00"),
        ("alice-running-z", "owner:alice", "2026-01-05T00:00:00+00:00"),
        ("alice-completed", "owner:alice", "2026-01-04T00:00:00+00:00"),
        ("alice-failed", "owner:alice", "2026-01-03T00:00:00+00:00"),
        ("alice-cancelled", "owner:alice", "2026-01-02T00:00:00+00:00"),
        ("bob-running", "owner:bob", "2026-01-07T00:00:00+00:00"),
        ("anonymous-running", None, "2026-01-08T00:00:00+00:00"),
    ]
    for crawl_id, owner, _ in entries:
        config = asdict(crawl_config(max_pages=8, max_concurrency=2))
        if crawl_id == "alice-completed":
            # Catalogs must also summarize durable records created before the
            # explicit concurrency setting was introduced.
            config.pop("max_concurrency")
        journal.create(
            crawl_id=crawl_id,
            owner=owner,
            config=config,
            options={"reuse_cache": False},
            limit=32,
        )
    for crawl_id, paths in (
        ("alice-running", ["a-failed", "b-active", "c-pending", "d-skipped"]),
        ("alice-cancelled", ["a-cancelled", "b-pending"]),
        ("alice-completed", []),
    ):
        seed = journal.activate_page(crawl_id, "https://example.com/", owner="owner:alice")
        assert seed is not None
        journal.complete_page(
            crawl_id,
            seed,
            owner="owner:alice",
            status="success",
            discovered_links=len(paths),
            frontier=[f"https://example.com/{path}" for path in paths],
        )
    failed = journal.activate_page(
        "alice-running", "https://example.com/a-failed", owner="owner:alice"
    )
    assert failed is not None
    journal.complete_page(
        "alice-running",
        failed,
        owner="owner:alice",
        status="failed",
        error="capture failed",
    )
    assert journal.activate_page(
        "alice-running", "https://example.com/b-active", owner="owner:alice"
    )
    journal.skip_page("alice-running", "https://example.com/d-skipped", owner="owner:alice")
    cancelled = journal.activate_page(
        "alice-cancelled",
        "https://example.com/a-cancelled",
        owner="owner:alice",
    )
    assert cancelled is not None
    journal.complete_page("alice-cancelled", cancelled, owner="owner:alice", status="cancelled")
    assert journal.request_cancel("alice-cancelled", owner="owner:alice")
    assert journal.finish_if_idle("alice-completed", owner="owner:alice")
    journal.request_failure("alice-failed", owner="owner:alice", error="durable traversal failure")
    assert journal.finish_if_idle("alice-failed", owner="owner:alice")
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE crawl_runs SET started_at=? WHERE crawl_id=?",
            [(started_at, crawl_id) for crawl_id, _, started_at in entries],
        )
        connection.exec_driver_sql(
            "UPDATE crawl_runs SET status='pending' WHERE crawl_id='alice-pending'"
        )
    return [crawl_id for crawl_id, owner, _ in entries if owner == "owner:alice"]


async def test_crawl_catalog_api_scopes_filters_pages_and_counts_on_a_cold_replica(
    tmp_path, monkeypatch
):
    import app.main as api

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    writer, reader = Store(config), Store(config)
    expected = _seed_crawl_catalog(writer)
    with writer.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
        empty, _ = create_api_key(session, "Empty", owner="empty", rate_limit=1000)
    manager = JobManager(store=reader, runner=_fake_runner)
    cold = CrawlOrchestrator(job_manager=manager)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "store", reader)
    monkeypatch.setattr(api, "_crawler", cold)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    headers = {api.settings.API_KEY_HEADER: alice}
    try:
        assert not cold._tasks and not cold._active_crawls
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            assert (await client.get("/crawl")).status_code == 401
            response = await client.get("/crawl", headers=headers)
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["total"] == payload["filtered"] == 6
            assert payload["filters"] == {"limit": "50", "offset": "0"}
            assert [item["crawl_id"] for item in payload["items"]] == expected
            summaries = {item["crawl_id"]: item for item in payload["items"]}
            for crawl_id, counts in {
                "alice-pending": (0, 0, 0, 0, 1),
                "alice-running": (3, 1, 1, 1, 1),
                "alice-running-z": (0, 0, 0, 0, 1),
                "alice-completed": (1, 1, 0, 0, 0),
                "alice-failed": (0, 0, 0, 0, 1),
                "alice-cancelled": (2, 1, 0, 0, 1),
            }.items():
                item = summaries[crawl_id]
                assert (
                    tuple(
                        item[key] for key in ("visited", "completed", "failed", "active", "pending")
                    )
                    == counts
                )
                assert item["seed_url"] == "https://example.com/"
                assert item["max_pages"] == 8 and item["max_depth"] == 1
                assert "results" not in item and "queued_urls" not in item
                assert "owner_key" not in item and "config" not in item and "options" not in item
                detail = await client.get(f"/crawl/{crawl_id}", headers=headers)
                assert detail.status_code == 200, detail.text
                assert {key: detail.json()[key] for key in item} == item
            assert summaries["alice-running"]["max_concurrency"] == 2
            assert summaries["alice-completed"]["max_concurrency"] == 1
            assert summaries["alice-failed"]["error"] == "durable traversal failure"
            assert summaries["alice-failed"]["finished_at"] is not None
            assert summaries["alice-cancelled"]["cancel_requested"] is True
            assert summaries["alice-pending"]["finished_at"] is None

            page = await client.get("/crawl", params={"limit": 2, "offset": 1}, headers=headers)
            assert page.status_code == 200, page.text
            assert page.json()["total"] == 6 and page.json()["filtered"] == 2
            assert page.json()["filters"] == {"limit": "2", "offset": "1"}
            assert [item["crawl_id"] for item in page.json()["items"]] == expected[1:3]
            for state, count in {
                "pending": 1,
                "running": 2,
                "completed": 1,
                "failed": 1,
                "cancelled": 1,
            }.items():
                filtered = await client.get(
                    "/crawl", params={"status": state, "limit": 1}, headers=headers
                )
                assert filtered.status_code == 200, filtered.text
                assert filtered.json()["total"] == count and filtered.json()["filtered"] == 1
                assert filtered.json()["filters"] == {"status": state, "limit": "1", "offset": "0"}
                assert all(item["status"] == state for item in filtered.json()["items"])
            filtered_page = await client.get(
                "/crawl",
                params={"status": "running", "limit": 1, "offset": 1},
                headers=headers,
            )
            assert filtered_page.status_code == 200, filtered_page.text
            assert filtered_page.json()["total"] == 2 and filtered_page.json()["filtered"] == 1
            assert [item["crawl_id"] for item in filtered_page.json()["items"]] == [
                "alice-running-z"
            ]
            for offset in (6, 1 << 100):
                beyond = await client.get(
                    "/crawl", params={"limit": 100, "offset": offset}, headers=headers
                )
                assert beyond.status_code == 200, beyond.text
                assert beyond.json()["total"] == 6 and beyond.json()["filtered"] == 0
                assert beyond.json()["items"] == []
                assert beyond.json()["filters"] == {"limit": "100", "offset": str(offset)}

            for key, visible in ((bob, ["bob-running"]), (empty, [])):
                scoped = await client.get("/crawl", headers={api.settings.API_KEY_HEADER: key})
                assert scoped.status_code == 200, scoped.text
                assert scoped.json()["total"] == scoped.json()["filtered"] == len(visible)
                assert [item["crawl_id"] for item in scoped.json()["items"]] == visible
            errors = []
            for crawl_id in ("bob-running", "anonymous-running", "missing"):
                for method, path in (
                    ("GET", f"/crawl/{crawl_id}"),
                    ("POST", f"/crawl/{crawl_id}/cancel"),
                ):
                    denied = await client.request(method, path, headers=headers)
                    assert denied.status_code == 404, denied.text
                    errors.append(denied.json())
            assert all(error == errors[0] for error in errors)
            unchanged = await client.post("/crawl/alice-completed/cancel", headers=headers)
            assert unchanged.status_code == 200, unchanged.text
            assert (
                unchanged.json()["status"] == "completed"
                and not unchanged.json()["cancel_requested"]
            )
            cancelled = await client.post("/crawl/alice-pending/cancel", headers=headers)
            assert cancelled.status_code == 200, cancelled.text
            assert (
                cancelled.json()["status"] == "cancelled" and cancelled.json()["cancel_requested"]
            )
            refreshed = await client.get("/crawl", params={"status": "cancelled"}, headers=headers)
            assert refreshed.status_code == 200, refreshed.text
            assert refreshed.json()["total"] == 2
            assert {item["crawl_id"] for item in refreshed.json()["items"]} == {
                "alice-pending",
                "alice-cancelled",
            }

            monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=False))
            anonymous = await client.get("/crawl")
            assert anonymous.status_code == 200, anonymous.text
            assert anonymous.json()["total"] == anonymous.json()["filtered"] == 1
            assert [item["crawl_id"] for item in anonymous.json()["items"]] == ["anonymous-running"]
            assert (await client.get("/crawl/alice-running")).status_code == 404
            assert (await client.post("/crawl/alice-running/cancel")).status_code == 404
            assert not cold._tasks and not cold._active_crawls
    finally:
        await cold.shutdown()
        await manager.shutdown()
        await writer.aclose()
        await reader.aclose()


async def test_crawl_catalog_api_validates_queries_without_initializing_a_crawl_database(
    tmp_path, monkeypatch
):
    import app.main as api

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "_crawler", crawler)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=False))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            for params in (
                {"status": "DONE"},
                {"status": ""},
                {"status": "' OR 1=1 --"},
                {"limit": 0},
                {"limit": 101},
                {"limit": "nope"},
                {"offset": -1},
                {"offset": "nope"},
            ):
                invalid = await client.get("/crawl", params=params)
                assert invalid.status_code == 422, invalid.text
            empty = await client.get(
                "/crawl", params={"status": "running", "limit": 100, "offset": 25}
            )
            assert empty.status_code == 200, empty.text
            assert empty.json() == {
                "items": [],
                "total": 0,
                "filtered": 0,
                "filters": {"status": "running", "limit": "100", "offset": "25"},
            }
        with store.engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('crawl_runs','crawl_pages')"
                ).all()
                == []
            )
        assert not crawler._tasks and not crawler._active_crawls
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_child_timeout_cancels_writer_and_counts_the_page_as_failed(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager, child_timeout_s=0.3)
    try:
        crawl_id = await crawler.start_crawl(crawl_config(max_depth=0), reuse_cache=False)
        await asyncio.wait_for(entered.wait(), 3)
        result = await wait_status(crawler, crawl_id)
        assert result["failed"] == 1 and result["completed"] == 0
        assert not result["cancel_requested"]
        assert cleaned.is_set()
        child = result["results"][0]
        assert child["status"] == "failed" and "timeout" in child["error"]
        saved = store.fetch_run(child["job_id"])
        assert saved is not None and saved.status == "CANCELLED"
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_cancelled_sdk_caller_stops_child_before_pausing_supplied_manager(
    tmp_path, monkeypatch
):
    from app.crawler import RobotsChecker, run_crawl

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, cleaned = asyncio.Event(), asyncio.Event()
    captured = []

    async def allow(self, url):
        return True

    async def runner(**kwargs):
        captured.append(kwargs["job_id"])
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(RobotsChecker, "can_fetch", allow)
    manager = JobManager(store=store, runner=runner)
    caller = asyncio.create_task(
        run_crawl("https://example.com/", max_depth=0, max_pages=1, job_manager=manager)
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 3)
        # The caller retains its manager; leaving its child live here would
        # orphan the capture when the convenience function pauses the parent.
        assert not manager._shutdown
        assert store.dispatch_cancel_reason(captured[0]) == "crawl cancelled"
        await asyncio.wait_for(cleaned.wait(), 2)
        await manager.wait_for_job_cleanup(captured[0])
        saved = store.fetch_run(captured[0])
        assert saved is not None and saved.status == "CANCELLED"
        assert CrawlStore(store).recoverable(limit=32) == []
    finally:
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


async def test_parallel_crawl_bounds_siblings_waits_for_depth_and_respects_page_budget(
    tmp_path, monkeypatch
):
    """Sibling work overlaps; a fast sibling cannot outrun the BFS frontier."""
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    releases = {name: asyncio.Event() for name in ("a", "b", "c")}
    entered = {name: asyncio.Event() for name in releases}
    calls = []
    running = peak = 0

    def links(storage, job_id):
        path = storage.fetch_run(job_id).url.removeprefix("https://example.com/")
        children = {"": ["a", "b", "c"], "a": ["deep-a"], "b": ["deep-b"]}.get(path, [])
        return [{"href": f"/{child}"} for child in children]

    async def runner(**kwargs):
        nonlocal running, peak
        path = kwargs["url"].removeprefix("https://example.com/")
        calls.append(path)
        running += 1
        peak = max(peak, running)
        try:
            if path in entered:
                entered[path].set()
                await releases[path].wait()
            return await _fake_runner(**kwargs)
        finally:
            running -= 1

    monkeypatch.setattr(Store, "read_links", links)
    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    try:
        crawl_id = await crawler.start_crawl(
            crawl_config(max_depth=2, max_pages=5, max_concurrency=2),
            reuse_cache=False,
        )
        async with asyncio.timeout(5):
            await entered["a"].wait()
            await entered["b"].wait()
        assert calls[0] == "" and set(calls[1:]) == {"a", "b"}
        snapshot = await crawler.aget_crawl_status(crawl_id)
        assert snapshot is not None
        assert snapshot["active"] == 2 and snapshot["max_concurrency"] == 2
        releases["b"].set()
        await asyncio.wait_for(entered["c"].wait(), 5)
        assert peak == 2
        releases["c"].set()
        async with asyncio.timeout(5):
            while True:
                snapshot = await crawler.aget_crawl_status(crawl_id)
                assert snapshot is not None
                if snapshot["completed"] == 3:
                    break
                await asyncio.sleep(0.02)
        assert "deep-b" not in calls and "deep-a" not in calls
        releases["a"].set()
        result = await wait_status(crawler, crawl_id)
        assert result["completed"] == result["visited"] == 5
        assert result["active"] == result["failed"] == 0
        assert result["pending"] == 1
        assert calls[0] == "" and set(calls[1:3]) == {"a", "b"}
        assert calls[3:] == ["c", "deep-a"]
        assert peak == 2
    finally:
        for release in releases.values():
            release.set()
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_parallel_crawl_cross_replica_cancel_drains_every_active_child(tmp_path, monkeypatch):
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    entered = {name: asyncio.Event() for name in ("a", "b")}
    cleaned = {name: asyncio.Event() for name in entered}
    calls = []

    def links(storage, job_id):
        return (
            [{"href": f"/{name}"} for name in ("a", "b", "c")]
            if storage.fetch_run(job_id).url.endswith("/")
            else []
        )

    async def runner(**kwargs):
        name = kwargs["url"].removeprefix("https://example.com/")
        calls.append(name)
        if name in entered:
            entered[name].set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned[name].set()
        return await _fake_runner(**kwargs)

    monkeypatch.setattr(Store, "read_links", links)
    manager = JobManager(store=store, runner=runner)
    peer = JobManager(store=peer_store, runner=_fake_runner)
    crawler, other = CrawlOrchestrator(job_manager=manager), CrawlOrchestrator(job_manager=peer)
    try:
        with queued_owner("alice"):
            crawl_id = await crawler.start_crawl(
                crawl_config(max_pages=4, max_concurrency=2),
                reuse_cache=False,
            )
            async with asyncio.timeout(5):
                await entered["a"].wait()
                await entered["b"].wait()
        with queued_owner("bob"):
            assert not await other.cancel_crawl(crawl_id)
        with queued_owner("alice"):
            assert await other.cancel_crawl(crawl_id)
            result = await wait_status(other, crawl_id, status="cancelled")
        assert all(event.is_set() for event in cleaned.values())
        assert calls[0] == "" and set(calls[1:]) == {"a", "b"}
        assert result["completed"] == 1 and result["active"] == 0
        assert result["pending"] == 1 and result["visited"] == 3
        assert [row["status"] for row in result["results"]] == ["success", "cancelled", "cancelled"]
        for row in result["results"][1:]:
            saved = store.fetch_run(row["job_id"])
            assert saved is not None and saved.status == "CANCELLED"
        assert not manager._tasks
    finally:
        await crawler.shutdown()
        await other.shutdown()
        await manager.shutdown()
        await peer.shutdown()
        await store.aclose()
        await peer_store.aclose()


async def test_parallel_crawl_restart_recovers_all_reserved_child_ids(tmp_path, monkeypatch):
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    first_store, second_store = Store(storage), Store(storage)
    entered = {name: asyncio.Event() for name in ("a", "b")}
    calls = []

    def links(storage, job_id):
        return (
            [{"href": "/a"}, {"href": "/b"}] if storage.fetch_run(job_id).url.endswith("/") else []
        )

    async def before_runner(**kwargs):
        name = kwargs["url"].removeprefix("https://example.com/")
        calls.append((name, kwargs["job_id"]))
        if name in entered:
            entered[name].set()
            await asyncio.Event().wait()
        return await _fake_runner(**kwargs)

    async def after_runner(**kwargs):
        calls.append((kwargs["url"].removeprefix("https://example.com/"), kwargs["job_id"]))
        return await _fake_runner(**kwargs)

    monkeypatch.setattr(Store, "read_links", links)
    first = JobManager(store=first_store, runner=before_runner)
    second = JobManager(store=second_store, runner=after_runner)
    before, after = CrawlOrchestrator(job_manager=first), CrawlOrchestrator(job_manager=second)
    try:
        with queued_owner("alice"):
            crawl_id = await before.start_crawl(crawl_config(max_concurrency=2), reuse_cache=False)
            async with asyncio.timeout(5):
                await entered["a"].wait()
                await entered["b"].wait()
            checkpoint = await before.aget_crawl_status(crawl_id)
            assert checkpoint is not None
            old_ids = {row["url"]: row["job_id"] for row in checkpoint["results"]}
        await before.shutdown()
        await first.shutdown()
        await after.recover_pending()
        with queued_owner("alice"):
            result = await wait_status(after, crawl_id)
        assert result["completed"] == 3 and result["active"] == result["failed"] == 0
        assert {row["url"]: row["job_id"] for row in result["results"]} == old_ids
        assert Counter(name for name, _ in calls) == {"": 1, "a": 2, "b": 2}
        assert len({job_id for _, job_id in calls}) == 3
        with second_store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 3
            assert connection.exec_driver_sql(
                "SELECT DISTINCT owner_key FROM runs"
            ).scalars().all() == ["alice"]
    finally:
        await before.shutdown()
        await after.shutdown()
        await first.shutdown()
        await second.shutdown()
        await first_store.aclose()
        await second_store.aclose()


async def test_crawl_cancel_then_pause_drains_each_pending_child_admission(tmp_path, monkeypatch):
    """Cancellation cannot miss children whose durable admission is still pending."""
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))

    async def runner(**kwargs):
        if not kwargs["url"].endswith("/"):
            await asyncio.Event().wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    entered = {name: asyncio.Event() for name in ("a", "b")}
    release = asyncio.Event()
    ensure = manager.ensure_crawl_child
    shutdown = None

    def links(storage, job_id):
        return (
            [{"href": "/a"}, {"href": "/b"}] if storage.fetch_run(job_id).url.endswith("/") else []
        )

    async def gated_admission(job_id, request, *, owner):
        name = request.url.removeprefix("https://example.com/")
        if name in entered:
            entered[name].set()
            await release.wait()
        return await ensure(job_id, request, owner=owner)

    monkeypatch.setattr(Store, "read_links", links)
    monkeypatch.setattr(manager, "ensure_crawl_child", gated_admission)
    try:
        crawl_id = await crawler.start_crawl(crawl_config(max_concurrency=2), reuse_cache=False)
        async with asyncio.timeout(5):
            await entered["a"].wait()
            await entered["b"].wait()
        before = await crawler.aget_crawl_status(crawl_id)
        assert before is not None
        child_ids = [row["job_id"] for row in before["results"][1:]]
        assert len(child_ids) == 2 and all(store.fetch_run(job_id) is None for job_id in child_ids)
        assert await crawler.cancel_crawl(crawl_id)
        shutdown = asyncio.create_task(crawler.shutdown())
        await asyncio.sleep(0.03)
        assert not shutdown.done()
        shutdown.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(shutdown, 5)
        for job_id in child_ids:
            assert store.dispatch_cancel_reason(job_id) == "crawl cancelled"
            await manager.wait_for_job_cleanup(job_id)
            saved = store.fetch_run(job_id)
            assert saved is not None and saved.status == "CANCELLED"
        assert not manager._tasks
    finally:
        release.set()
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("stage", ["admission", "durable-parent"])
async def test_cancelled_shutdown_finishes_every_crawl_cleanup_stage(tmp_path, monkeypatch, stage):
    from app.jobs import _try_capture_lease

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    capture_entered, ephemeral_entered, ephemeral_cleaned = (asyncio.Event() for _ in range(3))
    coordinator_cleaning, release_coordinator = asyncio.Event(), asyncio.Event()
    admission_entered, release_admission = Event(), Event()
    coordinator_cancellations = []

    async def runner(**kwargs):
        capture_entered.set()
        await asyncio.Event().wait()

    async def ephemeral_capture(url):
        ephemeral_entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            ephemeral_cleaned.set()

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    complete_page = crawler._complete_durable_page

    async def blocked_coordinator(*args, **kwargs):
        try:
            await complete_page(*args, **kwargs)
            # It can see the shutdown and end before it is cancelled.
            await asyncio.Event().wait()
        finally:
            coordinator_cleaning.set()
            await release_coordinator.wait()
            task = asyncio.current_task()
            assert task is not None
            coordinator_cancellations.append(task.cancelling())

    monkeypatch.setattr(crawler, "_complete_durable_page", blocked_coordinator)
    admission = shutdown = None
    try:
        crawl_id = await crawler.start_crawl(crawl_config(max_depth=0), reuse_cache=False)
        await asyncio.wait_for(capture_entered.wait(), 30)
        await crawler.start_crawl(crawl_config(max_depth=0), capture_fn=ephemeral_capture)
        await asyncio.wait_for(ephemeral_entered.wait(), 30)
        if stage == "admission":
            assert crawler._durable is not None
            create = crawler._durable.create

            def blocked_create(**kwargs):
                admission_entered.set()
                assert release_admission.wait(60)
                return create(**kwargs)

            monkeypatch.setattr(crawler._durable, "create", blocked_create)
            admission = asyncio.create_task(crawler.start_crawl(crawl_config(max_depth=0)))
            assert await asyncio.to_thread(admission_entered.wait, 30)
        shutdown = asyncio.create_task(crawler.shutdown())
        if stage == "admission":
            await asyncio.sleep(0)
            shutdown.cancel()
            release_admission.set()
            assert admission is not None
            admitted_id = await asyncio.wait_for(admission, 30)
            assert crawler._durable is not None
            assert crawler._durable.get(admitted_id, owner=None) is not None
        await asyncio.wait_for(coordinator_cleaning.wait(), 30)
        shutdown.cancel()
        await asyncio.sleep(0)
        shutdown.cancel()
        assert not shutdown.done() and not ephemeral_cleaned.is_set()
        assert await _try_capture_lease(store.db_path, f"crawl:{crawl_id}") is None
        release_coordinator.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(shutdown, 30)
        assert ephemeral_cleaned.is_set()
        assert coordinator_cancellations == [1]
        assert all(task.done() for task in crawler._tasks.values())
        lease = await _try_capture_lease(store.db_path, f"crawl:{crawl_id}")
        assert lease is not None
        lease.__exit__(None, None, None)
    finally:
        release_admission.set()
        release_coordinator.set()
        if admission is not None:
            await asyncio.gather(admission, return_exceptions=True)
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("interruption", ["timeout", "cancellation"])
async def test_owned_sdk_manager_drains_before_store_close(tmp_path, monkeypatch, interruption):
    import app.jobs as jobs_module
    from app.crawler import RobotsChecker, run_crawl
    from app.jobs import JobShutdownTimeout

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, cancelling, release, shutdown_started, timed_out = (asyncio.Event() for _ in range(5))
    closed = []

    async def allow(self, url):
        return True

    async def runner(**kwargs):
        if kwargs["url"].endswith("/background"):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
                raise
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner, max_active_jobs=2)
    shutdown, close = manager.shutdown, store.aclose

    async def bounded_shutdown():
        shutdown_started.set()
        try:
            await shutdown(timeout_s=0.02 if interruption == "timeout" else 30)
        except JobShutdownTimeout:
            timed_out.set()
            raise

    async def close_after_cleanup():
        assert manager.shutdown_complete
        closed.append(True)
        await close()

    # The seed must release its own writer before its parent completes. SDK
    # shutdown still owns other captures admitted on the same manager.
    await manager.create_job(
        JobCreateRequest(url="https://example.com/background", reuse_cache=False)
    )
    await asyncio.wait_for(entered.wait(), 3)
    monkeypatch.setattr(RobotsChecker, "can_fetch", allow)
    monkeypatch.setattr(jobs_module, "JobManager", lambda: manager)
    monkeypatch.setattr(manager, "shutdown", bounded_shutdown)
    monkeypatch.setattr(store, "aclose", close_after_cleanup)
    caller = asyncio.create_task(run_crawl("https://example.com/", max_depth=0, max_pages=1))
    try:
        await asyncio.wait_for(shutdown_started.wait(), 5)
        await asyncio.wait_for(cancelling.wait(), 3)
        if interruption == "timeout":
            await asyncio.wait_for(timed_out.wait(), 3)
        else:
            caller.cancel()
        await asyncio.sleep(0.03)
        assert not caller.done() and closed == []
        assert not manager.shutdown_complete
        release.set()
        with pytest.raises(
            JobShutdownTimeout if interruption == "timeout" else asyncio.CancelledError
        ):
            await asyncio.wait_for(caller, 3)
        assert manager.shutdown_complete and closed == [True]
    finally:
        release.set()
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        await manager.wait_closed()
        await close()


_SAVED_CRAWL_POLICY = "olmOCR-2-7B-1025-FP8"


async def wait_refusal(journal, crawl_id, *, owner="alice"):
    async with asyncio.timeout(5):
        while True:
            record = await asyncio.to_thread(journal.get, crawl_id, owner=owner)
            if record is not None and record.error is not None:
                return record
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("policy", ["private-unknown-policy", "GLM-OCR-MaaS"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_recovered_policy_refusal_finishes_without_allocating_a_child(
    tmp_path,
    policy,
    cancelled,
):
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=peer_store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    crawl_id = "refused-policy"
    try:
        journal.create(
            crawl_id=crawl_id,
            owner="alice",
            config=asdict(crawl_config(max_depth=0, max_pages=1)),
            options={"ocr_policy": policy, "reuse_cache": False},
            limit=1,
        )
        page = journal.activate_page(crawl_id, "https://example.com/", owner="alice")
        assert page is not None and page.job_id
        if cancelled:
            assert journal.request_cancel(crawl_id, owner="alice")
        await crawler.recover_pending()
        with queued_owner("bob"):
            assert await crawler.aget_crawl_status(crawl_id) is None
            assert not await crawler.cancel_crawl(crawl_id)
        with queued_owner("alice"):
            result = await wait_status(
                crawler, crawl_id, status="cancelled" if cancelled else "failed"
            )
        assert result["finished_at"] and result["active"] == 0
        assert result["results"][0]["job_id"] == page.job_id
        assert result["results"][0]["status"] == ("cancelled" if cancelled else "failed")
        assert result["cancel_requested"] is cancelled
        if cancelled:
            assert result["error"] is None
        else:
            assert (
                result["error"]
                == "Saved crawl request is no longer valid; review its URL, profile and OCR policy"
            )
            assert policy not in result["error"]
        assert calls == [] and store.fetch_run(page.job_id) is None
        assert crawl_id not in {record.crawl_id for record in journal.recoverable(limit=10)}
        replacement = journal.create(
            crawl_id="after-refusal",
            owner="alice",
            config=asdict(crawl_config()),
            options={"reuse_cache": False},
            limit=1,
        )
        assert replacement.crawl_id == "after-refusal"
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await peer_store.aclose()
        await store.aclose()


@pytest.mark.parametrize("failure", ["capacity", "journal", "profile-storage"])
async def test_transient_admission_failure_retries_the_same_reserved_child(
    tmp_path,
    monkeypatch,
    failure,
):
    from app.jobs import EventPersistenceError, JobCapacityError
    from app.profiles import ProfileError

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls, attempts = [], []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    ensure = manager.ensure_crawl_child

    async def unavailable_once(job_id, request, *, owner):
        attempts.append(job_id)
        if len(attempts) == 1:
            if failure == "capacity":
                raise JobCapacityError("Capture queue unavailable, retry later")
            if failure == "journal":
                raise EventPersistenceError("Capture admission journal is unavailable")
            raise ProfileError("unavailable", "Profile storage is unavailable")
        return await ensure(job_id, request, owner=owner)

    monkeypatch.setattr(manager, "ensure_crawl_child", unavailable_once)
    try:
        journal.create(
            crawl_id="transient-admission",
            owner="alice",
            config=asdict(crawl_config(max_depth=0, max_pages=1)),
            options={"reuse_cache": False},
            limit=1,
        )
        page = journal.activate_page("transient-admission", "https://example.com/", owner="alice")
        assert page is not None and page.job_id
        await crawler.recover_pending()
        if failure != "capacity":
            await asyncio.wait_for(crawler._tasks["transient-admission"], 3)
            paused = journal.get("transient-admission", owner="alice")
            assert paused is not None and paused.error is None and paused.finished_at is None
            assert (
                journal.active_pages("transient-admission", owner="alice")[0].job_id == page.job_id
            )
            assert store.fetch_run(page.job_id) is None
            await crawler.recover_pending()
        with queued_owner("alice"):
            result = await wait_status(crawler, "transient-admission")
        assert result["error"] is None and not result["cancel_requested"]
        assert result["completed"] == 1 and result["failed"] == 0
        assert result["results"][0]["job_id"] == page.job_id
        assert len(attempts) >= 2 and set(attempts) == {page.job_id}
        assert calls == [page.job_id]
        with store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 1
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_malformed_capture_profile_is_a_safe_permanent_crawl_refusal(tmp_path, monkeypatch):
    import app.jobs as jobs
    from app.profiles import profile_state_path
    from uuid import uuid4

    profiles = tmp_path / "profiles"
    monkeypatch.setattr(
        jobs,
        "global_settings",
        replace(
            jobs.global_settings,
            storage=replace(jobs.global_settings.storage, profiles_root=profiles),
        ),
    )
    secret = uuid4().hex
    path = profile_state_path(profiles, "broken", owner="alice")
    path.parent.mkdir(parents=True)
    path.write_text('{"cookies":[{"name":"' + secret + '"}],"origins":[]}', encoding="utf-8")
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    try:
        journal.create(
            crawl_id="broken-profile",
            owner="alice",
            config=asdict(crawl_config(max_depth=0, max_pages=1)),
            options={"profile_id": "broken", "reuse_cache": False},
            limit=1,
        )
        page = journal.activate_page("broken-profile", "https://example.com/", owner="alice")
        assert page is not None and page.job_id
        await crawler.recover_pending()
        with queued_owner("alice"):
            result = await wait_status(crawler, "broken-profile", status="failed")
        assert result["failed"] == 1 and result["active"] == 0
        assert "invalid_state" in result["error"]
        assert secret not in str(result) and str(path) not in str(result)
        assert result["results"][0]["job_id"] == page.job_id
        assert store.fetch_run(page.job_id) is None
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("phase", ["done", "live-done", "cancelled"])
async def test_retired_policy_preserves_completed_child_and_existing_cancellation(
    tmp_path,
    monkeypatch,
    phase,
):
    import app.ocr_policy as policy

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        if phase == "cancelled":
            entered.set()
            await asyncio.Event().wait()
        result = await _fake_runner(**kwargs)
        if phase == "live-done":
            store.update_status(
                job_id=kwargs["job_id"],
                status="DONE",
                finished_at=datetime.now(timezone.utc),
            )
            entered.set()
            await release.wait()
        return result

    manager = JobManager(store=store, runner=runner)
    peer = JobManager(store=peer_store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager if phase == "live-done" else peer)
    journal = CrawlStore(store)
    try:
        journal.create(
            crawl_id="retired-policy",
            owner="alice",
            config=asdict(crawl_config(max_depth=0, max_pages=1)),
            options={"ocr_policy": _SAVED_CRAWL_POLICY, "reuse_cache": False},
            limit=1,
        )
        page = journal.activate_page("retired-policy", "https://example.com/", owner="alice")
        assert page is not None and page.job_id
        with queued_owner("alice"):
            await manager.ensure_crawl_child(
                page.job_id,
                JobCreateRequest(url=page.url, ocr_policy=_SAVED_CRAWL_POLICY, reuse_cache=False),
                owner="alice",
            )
            if phase == "done":
                await wait_child(manager, page.job_id)
                await manager.wait_for_job_cleanup(page.job_id)
            else:
                await asyncio.wait_for(entered.wait(), 3)
        monkeypatch.setattr(policy, "load_model_policies", lambda: ())
        if phase == "cancelled":
            assert journal.request_cancel("retired-policy", owner="alice")
        await crawler.recover_pending()
        if phase == "live-done":
            async with asyncio.timeout(3):
                while manager._snapshots[page.job_id]["state"] != "DONE":
                    await asyncio.sleep(0.01)
            pending = journal.get("retired-policy", owner="alice")
            assert pending is not None and pending.status == "running"
            assert pending.error is None and pending.finished_at is None
            assert not manager._tasks[page.job_id].done()
            release.set()
        with queued_owner("alice"):
            result = await wait_status(
                crawler,
                "retired-policy",
                status="cancelled" if phase == "cancelled" else "completed",
            )
        assert result["error"] is None and result["active"] == 0
        assert result["completed"] == (0 if phase == "cancelled" else 1)
        assert result["results"][0]["job_id"] == page.job_id
        assert result["results"][0]["status"] == (
            "cancelled" if phase == "cancelled" else "success"
        )
        record = store.fetch_run(page.job_id)
        assert record is not None and record.status == (
            "CANCELLED" if phase == "cancelled" else "DONE"
        )
        assert calls == [page.job_id]
    finally:
        release.set()
        await crawler.shutdown()
        await manager.shutdown()
        await peer.shutdown()
        await store.aclose()
        await peer_store.aclose()


@pytest.mark.parametrize("terminal_first", [True, False])
async def test_refusal_race_preserves_the_first_durable_outcome(
    tmp_path, monkeypatch, terminal_first
):
    from arq import Retry
    from app.queue import capture_writer_lock

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, publish, committed, release = (asyncio.Event() for _ in range(4))
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        result = await _fake_runner(**kwargs)
        store.write_links(job_id=kwargs["job_id"], links=[{"href": "/must-not-expand"}])
        if not terminal_first:
            entered.set()
            await publish.wait()
            store.update_status(
                job_id=kwargs["job_id"],
                status="DONE",
                finished_at=datetime.now(timezone.utc),
            )
            committed.set()
            await release.wait()
        return result

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    ensure = manager.ensure_crawl_child

    async def refuse_after_commit(job_id, request, *, owner):
        await ensure(job_id, request, owner=owner)
        await wait_child(manager, job_id)
        await manager.wait_for_job_cleanup(job_id)
        raise ValueError("private admission details must not replace a committed result")

    try:
        journal.create(
            crawl_id="refusal-order",
            owner="alice",
            config=asdict(crawl_config(max_depth=0 if terminal_first else 1, max_pages=2)),
            options={"reuse_cache": False},
            limit=1,
        )
        page = journal.activate_page("refusal-order", "https://example.com/", owner="alice")
        assert page is not None and page.job_id
        if terminal_first:
            monkeypatch.setattr(manager, "ensure_crawl_child", refuse_after_commit)
        else:
            with queued_owner("alice"):
                await manager.ensure_crawl_child(
                    page.job_id, JobCreateRequest(url=page.url, reuse_cache=False), owner="alice"
                )
            await asyncio.wait_for(entered.wait(), 3)
            journal.request_failure(
                "refusal-order", owner="alice", error="Earlier admission refusal", page=page
            )
            journal.request_cancel("refusal-order", owner="alice")
            publish.set()
            await asyncio.wait_for(committed.wait(), 3)
        await crawler.recover_pending()
        if not terminal_first:
            async with asyncio.timeout(3):
                while manager._snapshots[page.job_id]["state"] != "DONE":
                    await asyncio.sleep(0.01)
            pending = journal.get("refusal-order", owner="alice")
            assert pending is not None and pending.status == "running"
            assert pending.finished_at is None and pending.error == "Earlier admission refusal"
            with (
                pytest.raises(Retry),
                capture_writer_lock(store.db_path, page.job_id, retry_delay=1),
            ):
                pytest.fail("the parent acknowledged a terminal child before writer cleanup")
            release.set()
        with queued_owner("alice"):
            result = await wait_status(
                crawler, "refusal-order", status="completed" if terminal_first else "failed"
            )
        assert (
            result["completed"] == 1
            and result["failed"] == result["active"] == result["pending"] == 0
        )
        assert result["error"] == (None if terminal_first else "Earlier admission refusal")
        assert result["results"][0]["job_id"] == page.job_id
        assert result["results"][0]["status"] == "success"
        assert store.dispatch_cancel_reason(page.job_id) is None
        assert calls == [page.job_id]
    finally:
        publish.set()
        release.set()
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    ("phase", "conflict"),
    [
        ("done", "policy"),
        ("running", "policy"),
        ("cancelled", "policy"),
        ("done", "route"),
        ("done", "malformed-dispatch"),
    ],
)
async def test_conflicting_child_is_never_adopted_or_cancelled_by_a_crawl(
    tmp_path,
    monkeypatch,
    phase,
    conflict,
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def runner(**kwargs):
        if phase != "done":
            entered.set()
            await release.wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    config = replace(
        crawl_config(max_depth=0, max_pages=1), seed_url="https://example.com/#/intended"
    )
    try:
        journal.create(
            crawl_id="conflicting-child",
            owner="alice",
            config=asdict(config),
            options={"ocr_policy": _SAVED_CRAWL_POLICY, "reuse_cache": False},
            limit=1,
        )
        page = journal.activate_page("conflicting-child", config.seed_url, owner="alice")
        assert page is not None and page.job_id
        request = JobCreateRequest(
            url="https://example.com/#/different-route" if conflict == "route" else page.url,
            ocr_policy="olmOCR-2-7B-1025" if conflict == "policy" else _SAVED_CRAWL_POLICY,
            reuse_cache=False,
        )
        with queued_owner("alice"):
            await manager.ensure_crawl_child(page.job_id, request, owner="alice")
            if phase == "done":
                await wait_child(manager, page.job_id)
                await manager.wait_for_job_cleanup(page.job_id)
            else:
                await asyncio.wait_for(entered.wait(), 3)
        if phase == "cancelled":
            assert journal.request_cancel("conflicting-child", owner="alice")
        if conflict == "malformed-dispatch":
            with store.engine.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE capture_dispatch SET request='null' WHERE job_id=?", (page.job_id,)
                )
        await crawler.recover_pending()
        with queued_owner("alice"):
            result = await wait_status(
                crawler,
                "conflicting-child",
                status="cancelled" if phase == "cancelled" else "failed",
            )
        assert result["completed"] == 0 and result["active"] == 0
        assert result["results"][0]["job_id"] == page.job_id
        assert store.dispatch_cancel_reason(page.job_id) is None
        record = store.fetch_run(page.job_id)
        assert record is not None and record.status == ("DONE" if phase == "done" else "CAPTURING")
        if phase != "done":
            assert (
                not manager._tasks[page.job_id].done()
                and not manager._tasks[page.job_id].cancelling()
            )
        else:
            assert result["results"][0]["status"] == "failed"
    finally:
        release.set()
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_crawl_reuses_cached_capture_with_equivalent_url_identity(tmp_path, monkeypatch):
    import app.jobs as jobs

    monkeypatch.setattr(
        jobs,
        "global_settings",
        replace(jobs.global_settings, ocr=replace(jobs.global_settings.ocr, local_url="")),
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    try:
        source = await manager.create_job(
            JobCreateRequest(url="https://example.com/", reuse_cache=False)
        )
        await manager._tasks[source["id"]]
        store.write_markdown(job_id=source["id"], content="# Reusable captured page\n")
        config = replace(crawl_config(max_depth=0, max_pages=1), seed_url="https://example.com")
        crawl_id = await crawler.start_crawl(config, reuse_cache=True)
        result = await wait_status(crawler, crawl_id)
        assert result["completed"] == 1 and result["failed"] == 0 and result["error"] is None
        page = result["results"][0]
        assert page["url"] == "https://example.com" and page["job_id"] != source["id"]
        record = store.fetch_run(page["job_id"])
        # A durable clone keeps the accepted URL spelling while its immutable
        # artifacts retain the equivalent source URL.
        assert record is not None and record.url == config.seed_url
        saved = store.fetch_dispatch(page["job_id"], owner=None)
        assert saved is not None and saved[0]["url"] == config.seed_url
        assert store.read_manifest(page["job_id"])["url"] == source["url"]
        assert store.read_markdown(page["job_id"]) == "# Reusable captured page\n"
        snapshot = manager.get_snapshot(page["job_id"])
        assert snapshot is not None and snapshot["cache_hit"] and snapshot["url"] == config.seed_url
        assert snapshot["cache_source_job_id"] == source["id"]
        repeated = await manager.ensure_crawl_child(
            page["job_id"],
            JobCreateRequest.model_validate(saved[0]),
            owner=None,
        )
        assert repeated["id"] == page["job_id"] and repeated["state"] == "DONE"
        assert calls == [source["id"]]
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("phase", ["pending", "done", "running"])
async def test_malformed_saved_config_reconciles_owned_children_before_finishing(tmp_path, phase):
    import json
    from arq import Retry
    from app.queue import capture_writer_lock

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        if phase == "running":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()
                await release.wait()
        result = await _fake_runner(**kwargs)
        store.write_links(job_id=kwargs["job_id"], links=[{"href": "/must-not-expand"}])
        return result

    manager = JobManager(store=store, runner=runner, job_timeout_seconds=0)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    config = asdict(crawl_config(max_depth=1, max_pages=2))
    page = None
    try:
        journal.create(
            crawl_id="bad-config",
            owner="alice",
            config=config,
            options={"reuse_cache": False},
            limit=1,
        )
        if phase != "pending":
            page = journal.activate_page("bad-config", "https://example.com/", owner="alice")
            assert page is not None and page.job_id
            with queued_owner("alice"):
                await manager.ensure_crawl_child(
                    page.job_id, JobCreateRequest(url=page.url, reuse_cache=False), owner="alice"
                )
                if phase == "done":
                    await wait_child(manager, page.job_id)
                    await manager.wait_for_job_cleanup(page.job_id)
                else:
                    await asyncio.wait_for(entered.wait(), 3)
        config["max_pages"] = "invalid-limit"
        with store.engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE crawl_runs SET config=? WHERE crawl_id=?",
                (json.dumps(config), "bad-config"),
            )
        await crawler.recover_pending()
        if phase == "running":
            assert page is not None and page.job_id
            await asyncio.wait_for(cancelling.wait(), 3)
            pending = journal.get("bad-config", owner="alice")
            assert (
                pending is not None and pending.status == "running" and pending.finished_at is None
            )
            assert pending.error == "Saved crawl configuration is no longer valid"
            with (
                pytest.raises(Retry),
                capture_writer_lock(store.db_path, page.job_id, retry_delay=1),
            ):
                pytest.fail("invalid configuration released an owned writer before cleanup")
            release.set()
        with queued_owner("alice"):
            result = await wait_status(crawler, "bad-config", status="failed")
        assert result["error"] == "Saved crawl configuration is no longer valid"
        assert result["finished_at"] and result["active"] == 0
        assert result["completed"] == (1 if phase == "done" else 0)
        assert result["failed"] == (1 if phase == "running" else 0)
        assert result["discovered"] == 1
        assert calls == ([] if page is None else [page.job_id])
        if page is not None:
            assert page.job_id is not None
            assert result["results"][0]["job_id"] == page.job_id
            saved = store.fetch_run(page.job_id)
            assert saved is not None and saved.status == (
                "DONE" if phase == "done" else "CANCELLED"
            )
    finally:
        release.set()
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("phase", ["late-admission", "terminal-writer"])
async def test_parallel_refusal_retains_sibling_ownership_through_pause_and_recovery(
    tmp_path,
    monkeypatch,
    phase,
):
    from arq import Retry
    from app.queue import capture_writer_lock

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    a_entered, b_admitting, admit, refuse, b_entered, cancelling, release, observed = (
        asyncio.Event() for _ in range(8)
    )
    calls, identities = [], {}

    async def runner(**kwargs):
        name, job_id = kwargs["url"].removeprefix("https://example.com/"), kwargs["job_id"]
        calls.append(name)
        if name == "b":
            b_entered.set()
            if phase == "late-admission":
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelling.set()
                    await release.wait()
            else:
                result = await _fake_runner(**kwargs)
                store.write_links(job_id=job_id, links=[{"href": "/grandchild"}])
                store.update_status(
                    job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc)
                )
                await release.wait()
                return result
        result = await _fake_runner(**kwargs)
        if name == "":
            store.write_links(
                job_id=job_id, links=[{"href": f"/{child}"} for child in ("a", "b", "c")]
            )
        return result

    manager = JobManager(store=store, runner=runner, job_timeout_seconds=0)
    peer = JobManager(store=peer_store, runner=_fake_runner)
    crawler, after = CrawlOrchestrator(job_manager=manager), CrawlOrchestrator(job_manager=peer)
    journal = CrawlStore(store)
    ensure, adopt = manager.ensure_crawl_child, manager._adopt_committed_terminal
    pause = None

    async def gated_admission(job_id, request, *, owner):
        name = request.url.removeprefix("https://example.com/")
        identities[name] = job_id
        if name == "a":
            a_entered.set()
            await refuse.wait()
            raise ValueError("private admission details")
        if name == "b":
            b_admitting.set()
            if phase == "late-admission":
                await admit.wait()
            result = await ensure(job_id, request, owner=owner)
            await b_entered.wait()
            return result
        return await ensure(job_id, request, owner=owner)

    async def observed_terminal(job_id):
        result = await adopt(job_id)
        if job_id == identities.get("b") and result:
            observed.set()
        return result

    monkeypatch.setattr(manager, "ensure_crawl_child", gated_admission)
    monkeypatch.setattr(manager, "_adopt_committed_terminal", observed_terminal)
    try:
        with queued_owner("alice"):
            crawl_id = await crawler.start_crawl(
                crawl_config(max_depth=2, max_pages=5, max_concurrency=2), reuse_cache=False
            )
        await asyncio.wait_for(a_entered.wait(), 3)
        await asyncio.wait_for(b_admitting.wait(), 3)
        if phase == "terminal-writer":
            await asyncio.wait_for(observed.wait(), 3)
            assert journal.active_pages(crawl_id, owner="alice")
        else:
            assert store.fetch_run(identities["b"]) is None
        refuse.set()
        refusal = await wait_refusal(journal, crawl_id)
        assert refusal.status == "running" and refusal.finished_at is None
        assert refusal.error == "Capture admission refused the saved request or child identity"
        assert store.fetch_run(identities["a"]) is None
        pause = asyncio.create_task(crawler.shutdown())
        if phase == "late-admission":
            await asyncio.sleep(0.03)
            assert not pause.done(), "parent pause must retain its in-flight sibling admission"
            with (
                pytest.raises(Retry),
                capture_writer_lock(store.db_path, f"crawl:{crawl_id}", retry_delay=1),
            ):
                pytest.fail("parent fence escaped before the sibling admission settled")
            admit.set()
            await asyncio.wait_for(cancelling.wait(), 3)
            assert store.dispatch_cancel_reason(identities["b"]) == refusal.error
        await asyncio.wait_for(pause, 3)
        with capture_writer_lock(store.db_path, f"crawl:{crawl_id}", retry_delay=1):
            pass
        with (
            pytest.raises(Retry),
            capture_writer_lock(store.db_path, identities["b"], retry_delay=1),
        ):
            pytest.fail("the sibling writer escaped its unfinished cleanup")
        await after.recover_pending()
        # Pausing can interrupt the refused page's acknowledgement. Let the
        # peer finish that page while the sibling's cleanup gate stays closed.
        async with asyncio.timeout(3):
            while True:
                with queued_owner("alice"):
                    pending = await after.aget_crawl_status(crawl_id)
                assert pending is not None and pending["status"] == "running"
                assert pending["finished_at"] is None and pending["active"] in {1, 2}
                if pending["active"] == 1:
                    break
                await asyncio.sleep(0.01)
        assert (
            pending is not None
            and pending["status"] == "running"
            and pending["finished_at"] is None
        )
        assert pending["error"] == refusal.error and pending["active"] == 1
        assert pending["completed"] == 1 and pending["pending"] == 1
        assert calls == ["", "b"] and set(identities) == {"", "a", "b"}
        release.set()
        with queued_owner("alice"):
            result = await wait_status(after, crawl_id, status="failed")
        assert result["error"] == refusal.error and result["active"] == 0
        assert result["completed"] == (2 if phase == "terminal-writer" else 1)
        assert result["failed"] == (1 if phase == "terminal-writer" else 2)
        assert result["pending"] == 1 and result["visited"] == 3
        assert result["queued_urls"] == ["https://example.com/c"]
        assert {row["job_id"] for row in result["results"]} == set(identities.values())
        assert calls == ["", "b"]
    finally:
        admit.set()
        refuse.set()
        release.set()
        if pause is not None:
            await asyncio.gather(pause, return_exceptions=True)
        await crawler.shutdown()
        await after.shutdown()
        await manager.shutdown()
        await peer.shutdown()
        await store.aclose()
        await peer_store.aclose()


@pytest.mark.parametrize("retirement", ["revoked", "missing", "anonymous-claimed"])
async def test_retired_parent_grants_cannot_fill_recovery_catalog_or_capacity(tmp_path, retirement):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    owner = None if retirement == "anonymous-claimed" else "owner:alice"
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager, max_active_crawls=1)
    config = asdict(crawl_config(max_depth=0, max_pages=1))
    options = {"profile_id": None, "ocr_policy": None, "reuse_cache": False}
    retired = [f"retired-crawl-{ordinal}" for ordinal in range(3)]
    try:
        for crawl_id in retired:
            journal.create(crawl_id=crawl_id, owner=owner, config=config, options=options, limit=1)
            with store.session() as session:
                grant = session.get(ResourceOwner, f"crawl:{crawl_id}")
                if retirement == "anonymous-claimed":
                    assert grant is None
                    session.add(
                        ResourceOwner(resource=f"crawl:{crawl_id}", owner_key="owner:other")
                    )
                elif retirement == "missing":
                    assert grant is not None
                    session.delete(grant)
                else:
                    assert grant is not None
                    grant.owner_key = "owner:other"
                    session.add(grant)
                session.commit()
            assert journal.get(crawl_id, owner=owner) is None
            assert journal.snapshot(crawl_id, owner=owner) is None
            with pytest.raises(CrawlNotFoundError):
                store.search_markdown(query="Fixture", owner=owner, crawl_id=crawl_id)

        # Filtering must precede LIMIT and the admission count: three revoked
        # running rows cannot hide or block one newly authorized traversal.
        assert journal.recoverable(limit=1) == []
        assert journal.list_summaries(owner=owner, limit=1)["total"] == 0
        current = journal.create(
            crawl_id="authorized-crawl",
            owner=owner,
            config=config,
            options=options,
            limit=1,
        )
        assert [entry.crawl_id for entry in journal.recoverable(limit=1)] == [current.crawl_id]
        catalog = journal.list_summaries(owner=owner, limit=1)
        assert catalog["total"] == 1 and [entry["crawl_id"] for entry in catalog["items"]] == [
            current.crawl_id
        ]
        await crawler.recover_pending()
        with queued_owner(owner):
            result = await wait_status(crawler, current.crawl_id)
        assert result["completed"] == 1 and result["failed"] == result["pending"] == 0
        assert calls == [result["results"][0]["job_id"]]
        with store.engine.connect() as connection:
            assert connection.exec_driver_sql(
                "SELECT count(*) FROM crawl_pages WHERE crawl_id LIKE 'retired-crawl-%' "
                "AND status='pending' AND job_id IS NULL",
            ).scalar_one() == len(retired)
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 1
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.fixture
async def crawl_export_http(tmp_path, monkeypatch):
    """Publish through real files and read through the API's independent Store."""
    import app.main as api
    from app import crawl_export
    from tests.test_crawl_export import _crawl

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    writer, reader = Store(storage), Store(storage)
    journal, page, paths = _crawl(writer, owner="owner:alice", finish=False)
    with writer.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    monkeypatch.setattr(api, "store", reader)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    monkeypatch.setattr(crawl_export, "_EXPORT_SLOTS", BoundedSemaphore(1))
    alice_headers = {api.settings.API_KEY_HEADER: alice}
    bob_headers = {api.settings.API_KEY_HEADER: bob}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            yield writer, journal, page, paths, client, alice_headers, bob_headers
    finally:
        await writer.aclose()
        await reader.aclose()


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_crawl_export_api_streams_verified_terminal_corpus_from_cold_store(
    crawl_export_http, terminal
):
    from app.crawl_export import validate_crawl_export

    _, journal, page, paths, client, headers, _ = crawl_export_http
    if terminal == "failed":
        journal.request_failure("corpus", owner="owner:alice", error="Capture admission refused")
    elif terminal == "cancelled":
        assert journal.request_cancel("corpus", owner="owner:alice")
    assert journal.finish_if_idle("corpus", owner="owner:alice")
    response = await client.get("/crawl/corpus/export.jsonl", headers=headers)
    assert response.status_code == 200, response.text
    digest = hashlib.sha256(response.content).hexdigest()
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert int(response.headers["content-length"]) == len(response.content)
    assert response.headers["x-content-sha256"] == digest
    assert response.headers["etag"] == f'"{digest}"'
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"] == 'attachment; filename="crawl.jsonl"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["content-security-policy"] == "sandbox; default-src 'none'"
    header, capture, summary = [json.loads(line) for line in response.content.splitlines()]
    assert header["status"] == terminal
    assert capture["job_id"] == page.job_id
    assert capture["markdown"].encode("utf-8") == paths.markdown_path.read_bytes()
    assert summary["partial"] is (terminal != "completed")
    assert validate_crawl_export(response.content, "corpus", digest) == summary
    assert b"owner:alice" not in response.content
    assert b"operator_setting" not in response.content
    # The real response must release its single admission slot after sending.
    repeated = await client.get("/crawl/corpus/export.jsonl", headers=headers)
    assert repeated.status_code == 200, repeated.text
    assert repeated.content == response.content
    assert repeated.headers["etag"] == response.headers["etag"]


@pytest.mark.parametrize("resource", ["parent", "child"])
async def test_crawl_export_api_enforces_current_parent_and_child_grants(
    crawl_export_http, resource
):
    writer, journal, page, _, client, headers, other_headers = crawl_export_http
    assert journal.finish_if_idle("corpus", owner="owner:alice")
    assert (await client.get("/crawl/corpus/export.jsonl")).status_code == 401
    assert (
        await client.get("/crawl/corpus/export.jsonl", headers=other_headers)
    ).status_code == 404
    allowed = await client.get("/crawl/corpus/export.jsonl", headers=headers)
    assert allowed.status_code == 200, allowed.text
    key = "crawl:corpus" if resource == "parent" else f"job:{page.job_id}"
    with writer.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM resourceowner WHERE resource=?", (key,))
    revoked = await client.get("/crawl/corpus/export.jsonl", headers=headers)
    assert revoked.status_code == 404
    if resource == "parent":
        assert revoked.json() == {"detail": "Resource not found"}
    else:
        assert revoked.headers["cache-control"] == "private, no-store"
        assert revoked.json()["detail"]["code"] == "capture_not_found"
    assert page.job_id not in revoked.text
    assert "Quarterly report" not in revoked.text
    assert "owner:alice" not in revoked.text


@pytest.mark.parametrize(
    "condition", ["active", "missing-crawl", "missing-source", "bad-source", "bad-journal"]
)
async def test_crawl_export_api_refuses_unavailable_or_unverified_sources_safely(
    crawl_export_http, condition
):
    writer, journal, _, paths, client, headers, _ = crawl_export_http
    route = "/crawl/corpus/export.jsonl"
    if condition != "active":
        assert journal.finish_if_idle("corpus", owner="owner:alice")
    if condition == "missing-crawl":
        route = "/crawl/unknown/export.jsonl"
    elif condition == "missing-source":
        paths.markdown_path.rename(paths.markdown_path.with_suffix(".held"))
    elif condition == "bad-source":
        paths.markdown_path.write_bytes(b"PRIVATE changed source must never be sent")
    elif condition == "bad-journal":
        with writer.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE crawl_runs SET config='{' WHERE crawl_id='corpus'")
    response = await client.get(route, headers=headers)
    expected_code = {
        "active": "crawl_not_complete",
        "missing-crawl": "crawl_not_found",
        "missing-source": "source_mismatch",
        "bad-source": "source_mismatch",
        "bad-journal": "crawl_invalid",
    }[condition]
    assert response.status_code == (404 if condition == "missing-crawl" else 409), response.text
    if condition == "missing-crawl":
        assert response.json() == {"detail": "Resource not found"}
    else:
        assert response.json()["detail"]["code"] == expected_code
        assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-type"].startswith("application/json")
    assert "x-content-sha256" not in response.headers
    assert "content-disposition" not in response.headers
    assert "PRIVATE" not in response.text
    assert str(paths.root) not in response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize("termination", ["cancel", "disconnect", "send-error"])
async def test_crawl_export_api_holds_capacity_during_send_and_releases_after_disconnect(
    crawl_export_http,
    termination,
):
    import app.main as api
    from starlette.requests import ClientDisconnect

    _, journal, _, _, client, headers, _ = crawl_export_http
    assert journal.finish_if_idle("corpus", owner="owner:alice")
    with queued_owner("owner:alice"):
        response = await api.crawl_export_document("corpus")
    assert isinstance(response, api.ExportDocumentResponse)
    entered, release, disconnected = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            entered.set()
            await release.wait()
            if termination == "send-error":
                raise OSError("Fixture connection closed while sending")

    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.3" if termination == "disconnect" else "2.4"},
    }
    sending = asyncio.create_task(response(scope, receive, send))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        busy = await client.get("/crawl/corpus/export.jsonl", headers=headers)
        assert busy.status_code == 429, busy.text
        assert busy.json()["detail"]["code"] == "export_capacity"
        if termination == "cancel":
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending
        elif termination == "disconnect":
            disconnected.set()
            await asyncio.wait_for(sending, 3)
        else:
            release.set()
            with pytest.raises(ClientDisconnect):
                await asyncio.wait_for(sending, 3)
        assert response.document.released
        assert response.document.content == b""
        retry = await client.get("/crawl/corpus/export.jsonl", headers=headers)
        assert retry.status_code == 200, retry.text
    finally:
        release.set()
        disconnected.set()
        if not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        response.document.release()


# Crawl continuation API tests


@pytest.fixture
async def crawl_resume_http(tmp_path, monkeypatch):
    """A partial real crawl with one completed, one failed, and one unvisited URL."""
    import app.main as api

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(storage)
    calls = Counter()

    async def runner(**kwargs):
        url, job_id = kwargs["url"], kwargs["job_id"]
        calls[url] += 1
        if url.endswith("/1-retry") and calls[url] == 1:
            raise RuntimeError("Authored transient capture failure")
        result, artifacts = await _fake_runner(**kwargs)
        links = (
            ["https://example.com/1-retry", "https://example.com/2-later"]
            if url == "https://example.com/"
            else []
        )
        store.write_links(
            job_id=job_id, links=[{"href": link, "text": "Continue"} for link in links]
        )
        result.manifest.artifact_sha256 = store.capture_file_hashes(job_id)
        store.write_manifest(job_id=job_id, manifest=result.manifest)
        return result, artifacts

    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "_crawler", crawler)
    headers = {api.settings.API_KEY_HEADER: alice}
    other_headers = {api.settings.API_KEY_HEADER: bob}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            started = await client.post(
                "/jobs/crawl",
                headers=headers,
                json={
                    "url": "https://example.com/",
                    "max_pages": 2,
                    "max_depth": 1,
                    "respect_robots_txt": False,
                    "crawl_delay_ms": 0,
                    "reuse_cache": False,
                },
            )
            assert started.status_code == 202, started.text
            source_id = started.json()["crawl_id"]
            with queued_owner("owner:alice"):
                source = await wait_status(crawler, source_id, timeout=15)
            assert (source["completed"], source["failed"], source["pending"]) == (1, 1, 1)
            yield store, crawler, calls, source, client, headers, other_headers
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_crawl_continuation_api_reuses_successes_and_publishes_a_new_complete_corpus(
    crawl_resume_http,
):
    store, crawler, calls, source, client, headers, other_headers = crawl_resume_http
    source_id = source["crawl_id"]
    original = await client.get(f"/crawl/{source_id}/export.jsonl", headers=headers)
    assert original.status_code == 200, original.text
    keyed = {**headers, "Idempotency-Key": "resume-original"}
    resumed = await client.post(f"/crawl/{source_id}/resume", headers=keyed, json={"max_pages": 3})
    assert resumed.status_code == 202, resumed.text
    receipt = resumed.json()
    assert receipt["source_crawl_id"] == source_id and receipt["crawl_id"] != source_id
    assert receipt["reused_pages"] == 1
    new_id = receipt["crawl_id"]
    with queued_owner("owner:alice"):
        result = await wait_status(crawler, new_id, timeout=15)
    assert (result["completed"], result["failed"], result["pending"]) == (3, 0, 0)
    assert calls == Counter(
        {
            "https://example.com/": 1,
            "https://example.com/1-retry": 2,
            "https://example.com/2-later": 1,
        }
    )
    original_child = next(row["job_id"] for row in source["results"] if row["status"] == "success")
    assert (
        next(row["job_id"] for row in result["results"] if row["url"] == source["seed_url"])
        == original_child
    )
    assert (
        await client.get(f"/crawl/{source_id}/export.jsonl", headers=headers)
    ).content == original.content
    exported = await client.get(f"/crawl/{new_id}/export.jsonl", headers=headers)
    assert exported.status_code == 200, exported.text
    corpus = [json.loads(line) for line in exported.content.splitlines()]
    assert corpus[0]["capture_count"] == 3 and corpus[-1]["counts"]["success"] == 3
    assert corpus[0]["source_crawl_id"] == source_id and corpus[0]["reused_pages"] == 1
    assert corpus[-1]["counts"]["failed"] == corpus[-1]["counts"]["pending"] == 0
    assert original_child in {row.get("job_id") for row in corpus}
    replay = await client.post(f"/crawl/{source_id}/resume", headers=keyed, json={"max_pages": 3})
    assert replay.status_code == 202 and replay.json()["crawl_id"] == new_id
    conflict = await client.post(f"/crawl/{source_id}/resume", headers=keyed, json={"max_pages": 4})
    assert conflict.status_code == 409
    assert (await client.get(f"/crawl/{new_id}", headers=other_headers)).status_code == 404
    # The independently owned admitted parent remains recoverable even when
    # its original source grant is later revoked; a new operation cannot reuse it.
    with store.session() as session:
        grant = session.get(ResourceOwner, f"crawl:{source_id}")
        assert grant is not None
        session.delete(grant)
        session.commit()
    recovered = await client.post(
        f"/crawl/{source_id}/resume", headers=keyed, json={"max_pages": 3}
    )
    assert recovered.status_code == 202 and recovered.json()["crawl_id"] == new_id
    refused = await client.post(
        f"/crawl/{source_id}/resume",
        headers={**headers, "Idempotency-Key": "new-resume"},
        json={"max_pages": 3},
    )
    assert refused.status_code == 404


@pytest.mark.parametrize(
    "refusal", ["other-owner", "revoked-child", "tampered-markdown", "too-small"]
)
async def test_crawl_continuation_api_refuses_invalid_reuse_without_new_capture(
    crawl_resume_http, refusal
):
    store, _, calls, source, client, headers, other_headers = crawl_resume_http
    source_id = source["crawl_id"]
    expected_status = 409
    if refusal == "other-owner":
        headers = other_headers
        expected_status = 404
    elif refusal == "revoked-child":
        child_id = next(row["job_id"] for row in source["results"] if row["status"] == "success")
        with store.session() as session:
            grant = session.get(ResourceOwner, f"job:{child_id}")
            assert grant is not None
            session.delete(grant)
            session.commit()
        expected_status = 404
    elif refusal == "tampered-markdown":
        child_id = next(row["job_id"] for row in source["results"] if row["status"] == "success")
        store.write_markdown(
            job_id=child_id, content="Unpublished replacement", index_sections=False
        )
    before = dict(calls)
    response = await client.post(
        f"/crawl/{source_id}/resume",
        headers={**headers, "Idempotency-Key": "refused-resume"},
        json={"max_pages": 1 if refusal == "too-small" else 3},
    )
    assert response.status_code == expected_status, response.text
    with store.engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one() == 1
    assert calls == before
