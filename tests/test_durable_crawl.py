"""Durable crawl recovery against real SQLite and the capture lifecycle."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import asdict, replace
from threading import Event
from typing import cast

import pytest
import httpx

from app.auth import queued_owner
from app.crawler import CrawlConfig, CrawlOrchestrator
from app.crawl_store import CrawlStore
from app.jobs import JobManager
from app.queue import JobQueue
from app.schemas import JobCreateRequest
from app.store import StorageConfig, Store
from tests.test_job_manager import _fake_runner


async def wait_status(crawler, crawl_id, *, status="completed", timeout=6):
    async with asyncio.timeout(timeout):
        while True:
            value = await crawler.aget_crawl_status(crawl_id)
            if value is not None and value["status"] == status:
                return value
            await asyncio.sleep(0.02)


async def wait_child(manager, job_id, *, state="DONE"):
    async with asyncio.timeout(5):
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
        crawl_id = await crawler.start_crawl(crawl_config(max_depth=2, max_pages=5), reuse_cache=False)
        result = await wait_status(crawler, crawl_id, timeout=20)
        assert (result["completed"], result["failed"]) == (2, 1)
        assert sorted(calls) == ["https://example.com/", "https://example.com/article", "https://example.com/missing"]
        failed = next(row for row in result["results"] if row["status"] == "failed")
        assert failed["error"] == f"Main document navigation returned HTTP {status}"
        assert failed["discovered_links"] == 0
        assert store.fetch_run(failed["job_id"]).status == "DONE"
        assert store.read_manifest(failed["job_id"])["navigation"]["status"] == status
        assert store.read_links(failed["job_id"])[0]["href"] == "/trap"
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
        return [{"href": "/a"}, {"href": "/b"}, {"href": "https://foreign.test/"}] if run.url.endswith("/") else []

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
            active_id = next(row["job_id"] for row in checkpoint["results"] if row["url"].endswith("/a"))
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
        assert next(row["job_id"] for row in result["results"] if row["url"].endswith("/a")) == active_id
        counts = Counter(url for url, _ in calls)
        assert counts == {
            "https://example.com/": 1,
            "https://example.com/a": 2,
            "https://example.com/b": 1,
        }
        assert len({job_id for _, job_id in calls}) == 3
        with second_store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 3
            assert connection.exec_driver_sql("SELECT DISTINCT owner_key FROM runs").scalars().all() == ["alice"]
    finally:
        await before.shutdown()
        await after.shutdown()
        await first.shutdown()
        await second.shutdown()
        await first_store.aclose()
        await second_store.aclose()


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
                crawl_id="crawl-before-result", owner="alice",
                config=asdict(crawl_config(max_depth=0, max_pages=1)),
                options={"profile_id": None, "ocr_policy": None, "reuse_cache": False},
                limit=32,
            )
            page = journal.activate_page("crawl-before-result", "https://example.com/", owner="alice")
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
            crawl_id = await crawler.start_crawl(crawl_config(max_depth=0), reuse_cache=False)
            await asyncio.wait_for(queue.enqueued.wait(), 5)
        await crawler.shutdown()
        await after.recover_pending()
        delivery = queue.deliveries[0]
        assert delivery["request_options"]["reuse_cache"] is False
        with queued_owner("alice"):
            await worker.run_queued_capture(
                delivery["job_id"],
                JobCreateRequest.model_validate(delivery["request_options"]),
                retry=False, cache_key=delivery["cache_key"],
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


async def test_cancel_persisted_identity_before_admission_never_creates_capture(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    journal = CrawlStore(store)
    try:
        journal.create(
            crawl_id="crawl-before-admission", owner=None,
            config=asdict(crawl_config()),
            options={"reuse_cache": False}, limit=32,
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
                job_id="stable-child", owner="alice", request=saved[0],
                cache_key="a-new-process-must-not-replace-the-original-key",
                snapshot={}, limit=0,
            )
            again = await manager.ensure_crawl_child("stable-child", request, owner="alice")
            assert again["id"] == initial["id"]
            again_saved = store.fetch_dispatch("stable-child", owner="alice")
            assert again_saved is not None and again_saved[1] == saved[1]
            with pytest.raises(ValueError, match="conflicts"):
                store.reserve_dispatch(
                    job_id="stable-child", owner="bob", request=saved[0],
                    cache_key=saved[1], snapshot={}, limit=100,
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
        source = await manager.create_job(JobCreateRequest(url="https://example.com/", reuse_cache=False))
        await manager._tasks[source["id"]]
        store.write_markdown(job_id=source["id"], content="# Cached crawl page\n")
        register = store.register_cached_run

        def gated_clone(**kwargs):
            entered.set()
            assert release.wait(5), "the test must release admitted cache writes"
            return register(**kwargs)

        monkeypatch.setattr(store, "register_cached_run", gated_clone)
        crawl_id = await crawler.start_crawl(crawl_config(max_depth=0), reuse_cache=True)
        assert await asyncio.to_thread(entered.wait, 3)
        shutdown = asyncio.create_task(
            crawler.wait_for_crawl(crawl_id) if cancelled_waiter else crawler.shutdown()
        )
        if cancelled_waiter:
            await asyncio.sleep(0)
            shutdown.cancel()
        await asyncio.sleep(0.03)
        assert not shutdown.done(), "pausing must drain a stable cache clone before releasing its parent"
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
        result = await wait_status(after, crawl_id, status="cancelled" if cancelled_waiter else "completed")
        child_id = result["results"][0]["job_id"]
        child = peer_store.fetch_run(child_id)
        assert child is not None and child.status == "DONE" and child.cache_hit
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


async def test_shutdown_drains_cancelled_parent_admission_and_recovery_finds_it(tmp_path, monkeypatch):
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
    admission = asyncio.create_task(crawler.start_crawl(crawl_config(max_depth=0), reuse_cache=False))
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
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            started = await client.post("/jobs/crawl", json={
                "url": "https://example.com/", "max_pages": 1, "max_depth": 0,
                "respect_robots_txt": False, "crawl_delay_ms": 0, "reuse_cache": False,
            })
            assert started.status_code == 202, started.text
            crawl_id = started.json()["crawl_id"]
            complete = await wait_status(crawler, crawl_id)
            await crawler.shutdown()
            monkeypatch.setattr(api, "_crawler", cold)
            monkeypatch.setattr(api, "JOB_MANAGER", peer)
            monkeypatch.setattr(api, "store", peer_store)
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


async def test_cancelled_sdk_caller_stops_child_before_pausing_supplied_manager(tmp_path, monkeypatch):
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
    caller = asyncio.create_task(run_crawl(
        "https://example.com/", max_depth=0, max_pages=1, job_manager=manager
    ))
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
            crawl_config(max_depth=2, max_pages=5, max_concurrency=2), reuse_cache=False,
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


async def test_parallel_crawl_cross_replica_cancel_drains_every_active_child(
    tmp_path, monkeypatch
):
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    entered = {name: asyncio.Event() for name in ("a", "b")}
    cleaned = {name: asyncio.Event() for name in entered}
    calls = []

    def links(storage, job_id):
        return [{"href": f"/{name}"} for name in ("a", "b", "c")] if storage.fetch_run(job_id).url.endswith("/") else []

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
                crawl_config(max_pages=4, max_concurrency=2), reuse_cache=False,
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
        return [{"href": "/a"}, {"href": "/b"}] if storage.fetch_run(job_id).url.endswith("/") else []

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
            assert connection.exec_driver_sql("SELECT DISTINCT owner_key FROM runs").scalars().all() == ["alice"]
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
        return [{"href": "/a"}, {"href": "/b"}] if storage.fetch_run(job_id).url.endswith("/") else []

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
