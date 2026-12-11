"""Capture dispatch limits across submission, cancellation, and retries."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Timer
from typing import cast

import httpx
import pytest
from starlette.requests import Request

from app.jobs import JobCapacityError, JobManager, JobState
from app.queue import JobQueue
from app.schemas import JobCreateRequest
from app.store import StorageConfig, Store
from tests.test_job_manager import _fake_runner


class UndeliveredAbortQueue:
    """Accept admission but never deliver an abort notification to the worker."""

    def __init__(self, *, offline: bool = False):
        self.offline = offline
        self.abort_attempts = 0

    async def enqueue(self, *args, **kwargs):
        return kwargs["job_id"]

    async def cancel_job(self, job_id):
        self.abort_attempts += 1
        if self.offline:
            raise ConnectionError("Redis is unavailable")
        return False

    async def close(self):
        pass


@pytest.mark.parametrize("case", ["hit", "force", "other-owner", "invalidated", "interrupted"])
async def test_redis_worker_rechecks_cache_after_queue_wait(tmp_path, monkeypatch, case):
    from app import jobs
    from app.auth import queued_owner
    from app.queue import process_capture_job

    base = jobs.global_settings
    monkeypatch.setattr(jobs, "global_settings", replace(base, ocr=replace(base.ocr, local_url="")))
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, worker_store = Store(storage), Store(storage)
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    calls = []

    async def capture(**kwargs):
        job_id = kwargs["job_id"]
        calls.append(job_id)
        result, artifacts = await _fake_runner(**kwargs)
        result.manifest.request_options = kwargs["request"].model_dump(mode="json")
        worker_store.write_manifest(job_id=job_id, manifest=result.manifest)
        worker_store.write_markdown(job_id=job_id, content=f"# Capture {job_id}\n", index_sections=False)
        return result, artifacts

    monkeypatch.setattr(jobs, "execute_capture_job", capture)
    owner = "owner:queued"
    next_owner = "owner:other" if case == "other-owner" else owner
    source = JobCreateRequest(url="https://example.com/backlog", reuse_cache=False)
    following = JobCreateRequest(
        url=source.url, tags=["following"], viewport_width=base.browser.viewport_width,
        reuse_cache=case != "force",
    )

    async def deliver(job_id, request, owner):
        return await process_capture_job(
            {"job_id": job_id, "job_try": 1, "capture_store": worker_store, "capture_timeout": 30},
            job_id, request.url, request_options=request.model_dump(mode="json"), owner=owner,
        )

    try:
        # Both admissions see a cold cache. Let the first worker finish before
        # a fresh worker claims the second reservation.
        with queued_owner(owner):
            first_id = (await api.create_job(source))["id"]
        with queued_owner(next_owner):
            next_id = (await api.create_job(following))["id"]
        await deliver(first_id, source, owner)
        if case == "interrupted":
            # Process death after the clone transaction but before the DONE
            # write leaves this reservation pointing at the source artifacts.
            assert store.claim_dispatch(
                job_id=next_id, owner=owner, request=following.model_dump(mode="json"),
                recover_interrupted=False,
            )
            source_record = store.fetch_run(first_id)
            assert source_record is not None
            store.register_cached_run(job_id=next_id, source=source_record, owner=owner, pending=True)
        if case in {"invalidated", "interrupted"}:
            assert store.invalidate_cache_key(source.url) >= 1
        await deliver(next_id, following, next_owner)
        run = store.fetch_run(next_id)
        assert run is not None and run.status == "DONE"
        assert run.tags == ["following"] and run.owner_key == next_owner
        if case == "hit":
            assert calls == [first_id]
            assert run.cache_hit and run.cache_source_job_id == first_id
            assert store.read_markdown(next_id) == store.read_markdown(first_id)
            events = store.read_job_events(next_id, owner=next_owner)
            assert any(event.get("event") == "cache_hit" for event in events)
            # The shared manifest spells the viewport as a default. Delivery
            # retries validate the exact reserved request for the second job.
            await deliver(next_id, following, next_owner)
            assert calls == [first_id]
            assert store.read_job_events(next_id, owner=next_owner) == events
        else:
            assert calls == [first_id, next_id]
            assert not run.cache_hit and run.cache_source_job_id is None
            assert next_id in store.read_markdown(next_id)
            assert first_id in store.read_markdown(first_id)
    finally:
        await api.shutdown()
        await worker_store.aclose()
        await store.aclose()


@pytest.mark.parametrize("case", ["capture", "current-hit", "settings-drift"])
@pytest.mark.parametrize("previous_version,legacy_url_identity", [
    ("inner-scroll-capture-v14", False),
    ("observed-viewport-geometry-v7", False),
    ("table-aware-stitch-v8", False),
    ("visible-image-readiness-v9", False),
    ("observed-viewport-geometry-v7", True),
    ("table-aware-stitch-v8", True),
    ("visible-image-readiness-v9", True),
    ("committed-document-v13", False),
    ("rendered-autolinks-v12", False),
    ("viewport-data-readiness-v11", False),
    ("source-aware-links-v10", False),
    ("source-aware-links-v10", True),
])
async def test_claimed_reservation_executes_with_current_identity(
    tmp_path, monkeypatch, case, previous_version, legacy_url_identity
):
    from app import jobs
    from app.auth import queued_owner
    from app.queue import process_capture_job

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, worker_store = Store(storage), Store(storage)
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    base = jobs.global_settings
    settings = replace(base, ocr=replace(base.ocr, local_url=""))
    monkeypatch.setattr(jobs, "global_settings", settings)
    calls = []
    owner = "owner:rolling-upgrade"
    request = JobCreateRequest(url="https://example.com/rolling-upgrade/?b=2&a=1#/invoices")
    force = request.model_copy(update={"reuse_cache": False})

    async def capture(**kwargs):
        calls.append(kwargs["job_id"])
        result, artifacts = await _fake_runner(**kwargs)
        result.manifest.capture_pipeline_version = jobs.CAPTURE_PIPELINE_VERSION
        worker_store.write_manifest(job_id=kwargs["job_id"], manifest=result.manifest)
        return result, artifacts

    monkeypatch.setattr(jobs, "execute_capture_job", capture)

    async def deliver(job_id, options, cache_key=None):
        return await process_capture_job(
            {"job_id": job_id, "job_try": 1, "capture_store": worker_store, "capture_timeout": 30},
            job_id, options.url, request_options=options.model_dump(mode="json"),
            owner=owner, cache_key=cache_key,
        )

    try:
        with queued_owner(owner), monkeypatch.context() as previous:
            previous.setattr(jobs, "CAPTURE_PIPELINE_VERSION", previous_version)
            current_seed = jobs._build_cache_seed

            def original_identity(**kwargs):
                return current_seed(**{
                    **kwargs, "legacy_url_identity": legacy_url_identity,
                    # Historical reservations did not include the OCR endpoint.
                    "legacy_unbound_ocr": previous_version == "inner-scroll-capture-v14",
                })

            previous.setattr(jobs, "_build_cache_seed", original_identity)
            old_id = (await api.create_job(force))["id"]
            reserved_id = (await api.create_job(request))["id"]
            await deliver(old_id, force)
        old = store.fetch_run(old_id)
        assert old is not None and old.status == "DONE"
        reservation = store.fetch_dispatch(reserved_id, owner=owner)
        assert reservation is not None and reservation[1] == old.cache_key

        # Knowing the old fingerprint grants no exception to an unreserved delivery.
        with pytest.raises(ValueError, match="cache key disagrees"):
            await deliver("unreserved", request, cache_key=old.cache_key)
        assert store.fetch_run("unreserved") is None

        if case == "settings-drift":
            monkeypatch.setattr(jobs, "global_settings", replace(
                settings, browser=replace(settings.browser, screenshot_style_hash="new-stylesheet"),
            ))
            with pytest.raises(ValueError, match="cache key disagrees"):
                await deliver(reserved_id, request)
            failed = store.fetch_run(reserved_id)
            assert failed is not None and failed.status == "FAILED"
            assert store.fetch_dispatch(reserved_id, owner=owner) == reservation
            assert calls == [old_id]
            return

        fresh_id = None
        if case == "current-hit":
            with queued_owner(owner):
                fresh_id = (await api.create_job(force))["id"]
            await deliver(fresh_id, force)
        await deliver(reserved_id, request)
        run = store.fetch_run(reserved_id)
        assert run is not None and run.status == "DONE" and run.cache_key != old.cache_key
        assert store.fetch_dispatch(reserved_id, owner=owner) == (reservation[0], run.cache_key)
        assert store.read_manifest(reserved_id)["capture_pipeline_version"] == jobs.CAPTURE_PIPELINE_VERSION
        assert run.cache_source_job_id == fresh_id
        assert calls == [old_id, fresh_id or reserved_id]
        await deliver(reserved_id, request, cache_key=old.cache_key)
        assert calls == [old_id, fresh_id or reserved_id]
    finally:
        await api.shutdown()
        await worker_store.aclose()
        await store.aclose()


async def test_redis_recovery_scans_past_a_page_of_live_deliveries(tmp_path):
    from app.queue import capture_writer_lock

    class DeliveredQueue(UndeliveredAbortQueue):
        def __init__(self):
            super().__init__()
            self.enqueued = []
            self.checked = []

        async def needs_redelivery(self, store, job_id):
            self.checked.append(job_id)
            return job_id == "remote-last"

        async def enqueue(self, *args, **kwargs):
            self.enqueued.append(kwargs["job_id"])
            return kwargs["job_id"]

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = DeliveredQueue()
    manager = JobManager(store=store, dispatch_queue=cast(JobQueue, queue))
    try:
        for job_id, backend in [
            *((f"remote-{index:03d}", "redis") for index in range(100)),
            ("remote-last", "redis"), ("local-control", "local"),
        ]:
            request = JobCreateRequest(url=f"https://example.com/{job_id}", reuse_cache=False)
            store.reserve_dispatch(
                job_id=job_id, owner=None, request=request.model_dump(mode="json"),
                cache_key=job_id, snapshot={"id": job_id, "state": "QUEUED", "url": request.url},
                backend=backend, limit=102,
            )
        with capture_writer_lock(store.db_path, "local-control", retry_delay=1):
            await manager.recover_dispatches()
        assert queue.enqueued == ["remote-last"]
        assert len(queue.checked) == 101 and "local-control" not in queue.checked
        local = store.fetch_run("local-control")
        assert local is not None and local.status == "QUEUED"
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("swallow_cancel", [False, True], ids=["native-drain", "stale-runner"])
async def test_cold_local_cancel_waits_for_real_writer_and_cannot_be_overwritten(
    tmp_path, swallow_cancel
):
    from arq import Retry
    from app.jobs import _await_thread_write
    from app.queue import capture_writer_lock

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(config), Store(config)
    entered, release, wrote = Event(), Event(), Event()
    cancelled = asyncio.Event()

    async def runner(**kwargs):
        record = store.fetch_run(kwargs["job_id"])
        assert record is not None

        def persist():
            entered.set()
            assert release.wait(5), "test must release the admitted native writer"
            (Path(record.cache_path) / "admitted.txt").write_text("drained", encoding="utf-8")
            wrote.set()

        try:
            await _await_thread_write(persist)
        except asyncio.CancelledError:
            cancelled.set()
            if not swallow_cancel:
                raise
            # A stale integration may swallow cancellation and publish progress.
            # Its successful result still cannot overtake committed intent.
            kwargs["config"].report_stage("CAPTURING")
            assert store.update_status(job_id=kwargs["job_id"], status="CAPTURING") == "CAPTURING"
        return await _fake_runner(**kwargs)

    owner = JobManager(store=store, runner=runner, job_timeout_seconds=0)
    cold = JobManager(store=peer_store)
    task = None
    try:
        job_id = (await owner.create_job(JobCreateRequest(
            url="https://example.com/local-cross-process", reuse_cache=False
        )))["id"]
        task = owner._tasks[job_id]
        assert await asyncio.to_thread(entered.wait, 3)
        assert store.dispatch_backend(job_id) == "local"
        assert await cold.cancel_job(job_id, reason="stop the local capture")
        async with asyncio.timeout(3):
            while not task.cancelling():
                await asyncio.sleep(0.01)
        assert await cold.cancel_job(job_id, reason="duplicate request")
        task.cancel()  # Another lifecycle cancellation must not abandon the write.
        await asyncio.sleep(0)
        assert not wrote.is_set() and not task.done()
        record = peer_store.fetch_run(job_id)
        assert record is not None and record.status == "CAPTURING" and record.finished_at is None
        active_snapshot = cold.get_snapshot(job_id)
        assert active_snapshot is not None and active_snapshot["state"] == "CAPTURING"
        events = peer_store.read_job_events(job_id, owner=None)
        assert not any(event.get("snapshot", {}).get("state") == "CANCELLED" for event in events)
        with pytest.raises(Retry):
            with capture_writer_lock(peer_store.db_path, job_id, retry_delay=1):
                pytest.fail("the live writer fence was released before native work drained")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert wrote.is_set() and cancelled.is_set()
        await cold.restore_job_history(job_id)
        snapshot = cold.get_snapshot(job_id)
        assert snapshot is not None and snapshot["state"] == "CANCELLED"
        assert snapshot["error"] == "stop the local capture"
        record = peer_store.fetch_run(job_id)
        assert record is not None and record.status == "CANCELLED" and record.finished_at
        assert store.update_status(job_id=job_id, status="CAPTURING") == "CANCELLED"
        assert store.update_status(job_id=job_id, status="DONE") == "CANCELLED"
        events = peer_store.read_job_events(job_id, owner=None)
        states = [event.get("snapshot", {}).get("state") for event in events]
        assert states[-1] == "CANCELLED" and "DONE" not in states
        assert all(state in (None, "CANCELLED") for state in states[states.index("CANCELLED"):])
        assert sum(event["event"] == "cancellation_requested" for event in events) == 1
        assert store.dispatch_backend(job_id) == "local"
        with capture_writer_lock(peer_store.db_path, job_id, retry_delay=1):
            pass
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await owner.shutdown()
        await cold.shutdown()
        await peer_store.aclose()
        await store.aclose()


@pytest.mark.parametrize("cancel_first", [False, True])
@pytest.mark.parametrize("terminal", ["DONE", "FAILED"])
async def test_local_cancel_and_completion_have_one_atomic_winner(tmp_path, cancel_first, terminal):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    try:
        store.allocate_run(
            job_id="local-order", url="https://example.com/order", started_at=datetime.now(timezone.utc)
        )
        store.append_job_event(job_id="local-order", owner=None, entry={
            "event": "snapshot", "snapshot": {"id": "local-order", "state": "CAPTURING"},
        })
        if cancel_first:
            assert peer.request_local_cancel(job_id="local-order", owner=None, reason="cancel won")
        outcome = store.update_status(
            job_id="local-order", status=terminal, finished_at=datetime.now(timezone.utc)
        )
        assert outcome == ("CANCELLED" if cancel_first else terminal)
        assert not peer.request_local_cancel(job_id="local-order", owner=None, reason="too late")
        for late in ("CAPTURING", "DONE", "FAILED", "CANCELLED"):
            assert peer.update_status(job_id="local-order", status=late) == outcome
        assert not store.has_dispatch("local-order")
    finally:
        await store.aclose()
        await peer.aclose()


async def test_cold_local_cancel_reaps_abandoned_writer_but_refuses_foreign_and_unknown(tmp_path):
    from app.auth import queued_owner
    from app.queue import capture_writer_lock

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    cold = JobManager(store=peer)
    try:
        store.allocate_run(
            job_id="abandoned-local", url="https://example.com/abandoned",
            started_at=datetime.now(timezone.utc),
        )
        store.update_status(job_id="abandoned-local", status="CAPTURING")
        store.append_job_event(job_id="abandoned-local", owner=None, entry={
            "event": "snapshot", "snapshot": {
                "id": "abandoned-local", "url": "https://example.com/abandoned", "state": "CAPTURING",
            },
        })
        assert not await cold.cancel_job("unknown")
        with queued_owner("foreign"):
            assert not await cold.cancel_job("abandoned-local", reason="foreign request")
        assert store.local_cancel_reason("abandoned-local") is None
        with capture_writer_lock(store.db_path, "abandoned-local", retry_delay=1):
            assert await cold.cancel_job("abandoned-local", reason="accepted once")
            active = store.fetch_run("abandoned-local")
            assert active is not None and active.status == "CAPTURING"
        # Simulate process loss: the OS releases the lease without a terminal
        # write. Repeating cancellation now safely completes the abandoned run.
        assert not await cold.cancel_job("abandoned-local", reason="preserve first reason")
        finished = store.fetch_run("abandoned-local")
        assert finished is not None and finished.status == "CANCELLED"
        snapshot = cold.get_snapshot("abandoned-local")
        assert snapshot is not None and snapshot["state"] == "CANCELLED"
        assert snapshot["error"] == "accepted once"
        assert store.local_cancel_reason("abandoned-local") == "accepted once"
        assert store.read_job_events("unknown", owner=None) == []
        assert not store.has_dispatch("abandoned-local")
    finally:
        await cold.shutdown()
        await peer.aclose()
        await store.aclose()


@pytest.mark.parametrize("authenticated", [False, True], ids=["anonymous", "owner-scoped"])
async def test_cold_local_cancel_before_claim_is_observed_before_capture(
    tmp_path, monkeypatch, authenticated
):
    import app.main as api
    from app.auth import create_api_key, queued_owner

    entered, release = Event(), Event()
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")

    class AllocatingStore(Store):
        def claim_dispatch(self, **kwargs):
            entered.set()
            assert release.wait(5), "test must release capture claim"
            return super().claim_dispatch(**kwargs)

    store, peer = AllocatingStore(config), Store(config)
    called = []

    async def runner(**kwargs):
        called.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    owner, cold = JobManager(store=store, runner=runner), JobManager(store=peer)
    monkeypatch.setattr(api, "JOB_MANAGER", cold)
    monkeypatch.setattr(api, "store", peer)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=authenticated))
    headers, foreign_headers = {}, {}
    if authenticated:
        with store.session() as session:
            key, _ = create_api_key(session, name="allocation", owner="allocation-owner")
            foreign, _ = create_api_key(session, name="foreign", owner="other-owner")
        headers = {api.settings.API_KEY_HEADER: key}
        foreign_headers = {api.settings.API_KEY_HEADER: foreign}
    task = None
    reopened = None
    try:
        with queued_owner("owner:allocation-owner" if authenticated else None):
            job_id = (await owner.create_job(JobCreateRequest(
                url="https://example.com/allocating-local", reuse_cache=False
            )))["id"]
        task = owner._tasks[job_id]
        assert await asyncio.to_thread(entered.wait, 3)
        reserved = peer.fetch_run(job_id)
        assert reserved is not None and reserved.status == "QUEUED"
        scope = "owner:allocation-owner" if authenticated else None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            if authenticated:
                denied = await client.post(f"/jobs/{job_id}/cancel", headers=foreign_headers)
                assert denied.status_code == 404
                assert peer.dispatch_cancel_reason(job_id) is None
            response = await client.post(
                f"/jobs/{job_id}/cancel", params={"reason": "cancel during allocation"},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert response.json()["state"] == "CANCELLED"
            assert peer.dispatch_cancel_reason(job_id) == "cancel during allocation"
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            record = peer.fetch_run(job_id)
            assert record is not None and record.status == "CANCELLED" and record.finished_at
            assert called == []
            events = peer.read_job_events(job_id, owner=scope)
            assert events[-1]["snapshot"]["error"] == "cancel during allocation"
            assert peer.dispatch_backend(job_id) == "local"
            assert (await client.get(f"/jobs/{job_id}", headers=headers)).json()["state"] == "CANCELLED"
            # Allocation is journaled atomically. Removing its metadata later
            # must not make its initial admission look pending again.
            assert store.delete_run(job_id)
            reopened = JobManager(store=peer)
            monkeypatch.setattr(api, "JOB_MANAGER", reopened)
            assert (await client.get(f"/jobs/{job_id}", headers=headers)).status_code == 404
            assert (await client.post(f"/jobs/{job_id}/cancel", headers=headers)).status_code == 404
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await owner.shutdown()
        await cold.shutdown()
        if reopened is not None:
            await reopened.shutdown()
        await peer.aclose()
        await store.aclose()


async def test_local_shutdown_during_writer_acquisition_preserves_admission(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import app.queue as queue_module

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    entered, release = Event(), Event()
    writer_lock = queue_module.capture_writer_lock
    called = []

    @contextmanager
    def delayed_lock(*args, **kwargs):
        with writer_lock(*args, **kwargs):
            entered.set()
            assert release.wait(5), "test must release writer lease acquisition"
            yield

    async def runner(**kwargs):
        called.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    monkeypatch.setattr(queue_module, "capture_writer_lock", delayed_lock)
    owner = JobManager(store=store, runner=runner, shutdown_timeout_seconds=0.02)
    cold = JobManager(store=peer, runner=_fake_runner)
    task = None
    try:
        job_id = (await owner.create_job(JobCreateRequest(
            url="https://example.com/shutdown-before-allocation", reuse_cache=False
        )))["id"]
        task = owner._tasks[job_id]
        assert await asyncio.to_thread(entered.wait, 3)
        await asyncio.wait_for(owner.stop_watchdog(), 1)
        reserved = peer.fetch_run(job_id)
        assert not task.done() and reserved is not None and reserved.status == "QUEUED"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        await cold.restore_job_history(job_id)
        snapshot = cold.get_snapshot(job_id)
        assert snapshot is not None and snapshot["state"] == "QUEUED"
        assert peer.read_job_events(job_id, owner=None)[-1]["snapshot"]["state"] == "QUEUED"
        assert not owner._tasks and called == []
        assert peer.dispatch_backend(job_id) == "local"
        await cold.recover_dispatches()
        await cold._dispatch_tasks[job_id]
        completed = peer.fetch_run(job_id)
        assert completed is not None and completed.status == "DONE"
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await owner.shutdown()
        await cold.shutdown()
        await peer.aclose()
        await store.aclose()


async def test_cold_local_cancel_stops_cache_follower_without_cancelling_its_source(tmp_path):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        entered.set()
        await release.wait()
        return await _fake_runner(**kwargs)

    owner, cold = JobManager(store=store, runner=runner), JobManager(store=peer)
    source_task = follower_task = None
    try:
        request = JobCreateRequest(url="https://example.com/local-cache-follower")
        source = await owner.create_job(request)
        source_task = owner._tasks[source["id"]]
        await asyncio.wait_for(entered.wait(), 3)
        follower = await owner.create_job(request)
        follower_task = owner._tasks[follower["id"]]
        assert follower["cache_source_job_id"] == source["id"]
        assert await cold.cancel_job(follower["id"], reason="cancel only the follower")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(follower_task, 3)
        assert not source_task.done() and not source_task.cancelling()
        release.set()
        await asyncio.wait_for(source_task, 3)
        assert calls == [source["id"]]
        source_snapshot = owner.get_snapshot(source["id"])
        follower_snapshot = owner.get_snapshot(follower["id"])
        assert source_snapshot is not None and source_snapshot["state"] == "DONE"
        assert follower_snapshot is not None and follower_snapshot["state"] == "CANCELLED"
        events = peer.read_job_events(follower["id"], owner=None)
        assert events[-1]["snapshot"]["state"] == "CANCELLED"
        assert events[-1]["snapshot"]["error"] == "cancel only the follower"
        assert not any(event.get("snapshot", {}).get("state") == "DONE" for event in events)
        assert store.dispatch_backend(follower["id"]) == "local"
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (source_task, follower_task) if task is not None),
            return_exceptions=True,
        )
        await owner.shutdown()
        await cold.shutdown()
        await peer.aclose()
        await store.aclose()


@pytest.mark.parametrize("failure", [False, True])
async def test_batch_status_refreshes_worker_progress_and_terminal_outcomes(
    tmp_path, monkeypatch, failure
):
    """Repeated batch polls must not retain another process's QUEUED snapshot."""
    import app.main as api
    from app.auth import create_api_key, queued_owner

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, worker_store = Store(storage), Store(storage)
    api_manager = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    staged, release = asyncio.Event(), asyncio.Event()

    async def runner(**kwargs):
        kwargs["config"].report_stage("OCR_WAITING", 1, 3)
        await worker.flush_events()
        staged.set()
        await release.wait()
        if failure:
            raise OSError("controlled worker failure")
        return await _fake_runner(**kwargs)

    worker = JobManager(store=worker_store, runner=runner)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "JOB_MANAGER", api_manager)
    with store.session() as session:
        key, _ = create_api_key(session, name="batch", owner="batch-owner")
        foreign, _ = create_api_key(session, name="foreign", owner="other-owner")
    headers = {api.settings.API_KEY_HEADER: key}
    request = JobCreateRequest(url="https://example.com/batch-status", reuse_cache=False)
    attempt = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            created = await client.post("/jobs", json=request.model_dump(mode="json"), headers=headers)
            assert created.status_code == 202, created.text
            job_id = created.json()["id"]
            payload = {"job_ids": [job_id, job_id]}
            waiting = await client.post("/jobs/batch/status", json=payload, headers=headers)
            assert waiting.status_code == 200, waiting.text
            assert [item["state"] for item in waiting.json()["statuses"]] == ["QUEUED"] * 2
            denied = await client.post(
                "/jobs/batch/status", json=payload,
                headers={api.settings.API_KEY_HEADER: foreign},
            )
            assert denied.status_code == 404
            with queued_owner("owner:batch-owner"):
                attempt = asyncio.create_task(
                    worker.run_queued_capture(job_id, request, retry=False, cache_key=None)
                )
            await asyncio.wait_for(staged.wait(), 5)
            running = await client.post("/jobs/batch/status", json=payload, headers=headers)
            assert running.status_code == 200, running.text
            assert all(
                item["state"] == "OCR_WAITING" and item["progress"] == {"done": 1, "total": 3}
                for item in running.json()["statuses"]
            )
            release.set()
            outcome = await asyncio.wait_for(asyncio.gather(attempt, return_exceptions=True), 5)
            if failure:
                error = outcome[0]
                assert isinstance(error, ExceptionGroup)
                assert len(error.exceptions) == 1 and isinstance(error.exceptions[0], OSError)
            else:
                assert not isinstance(outcome[0], BaseException)
            completed = await client.post("/jobs/batch/status", json=payload, headers=headers)
            assert completed.status_code == 200, completed.text
            assert completed.json()["count"] == 2
            for item in completed.json()["statuses"]:
                assert item["state"] == ("FAILED" if failure else "DONE")
                if failure:
                    assert item["error"] == "controlled worker failure"
                else:
                    assert item["progress"] == {"done": 1, "total": 1}
    finally:
        release.set()
        if attempt is not None:
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
        await worker.shutdown()
        await api_manager.shutdown()
        await worker_store.aclose()
        await store.aclose()


@pytest.mark.parametrize("final_state", ["DONE", "FAILED"])
async def test_dispatch_cancel_wins_atomic_terminal_write(tmp_path, final_state):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    request = JobCreateRequest(url="https://example.com/atomic-cancel", reuse_cache=False)
    try:
        job_id = (await api.create_job(request))["id"]
        assert store.claim_dispatch(
            job_id=job_id,
            owner=None,
            request=request.model_dump(mode="json"),
            recover_interrupted=False,
        )
        # A second connection accepts cancellation after the worker's last
        # pre-publication check but before its terminal SQLite transaction.
        assert store.dispatch_cancel_reason(job_id) is None
        assert peer.request_dispatch_cancel(job_id=job_id, owner=None, reason="user stopped it")
        assert peer.request_dispatch_cancel(job_id=job_id, owner=None, reason="duplicate request")
        assert store.update_status(
            job_id=job_id, status=final_state, finished_at=datetime.now(timezone.utc)
        ) == "CANCELLED"
        assert store.dispatch_cancel_reason(job_id) == "user stopped it"
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CANCELLED"
        assert store.update_status(job_id=job_id, status="CAPTURING") == "CANCELLED"
        assert store.update_status(job_id=job_id, status="DONE") == "CANCELLED"
        requests = [
            event
            for event in store.read_job_events(job_id, owner=None)
            if event["event"] == "cancellation_requested"
        ]
        assert len(requests) == 1
        assert requests[0]["data"]["reason"] == "user stopped it"
    finally:
        await store.aclose()
        await peer.aclose()


async def test_committed_completion_refuses_late_or_foreign_cancellation(tmp_path):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    request = JobCreateRequest(url="https://example.com/completion-first", reuse_cache=False)
    try:
        job_id = (await api.create_job(request))["id"]
        assert not peer.request_dispatch_cancel(job_id=job_id, owner="foreign", reason="denied")
        assert store.claim_dispatch(
            job_id=job_id,
            owner=None,
            request=request.model_dump(mode="json"),
            recover_interrupted=False,
        )
        assert store.update_status(
            job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc)
        ) == "DONE"
        assert not peer.request_dispatch_cancel(job_id=job_id, owner=None, reason="too late")
        assert store.dispatch_cancel_reason(job_id) is None
        assert store.update_status(job_id=job_id, status="FAILED") == "DONE"
    finally:
        await store.aclose()
        await peer.aclose()


async def test_cancel_after_claim_stops_capture_before_runner_starts(tmp_path, monkeypatch):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    api = JobManager(store=peer, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    request = JobCreateRequest(url="https://example.com/cancel-before-start", reuse_cache=False)
    job_id = (await api.create_job(request))["id"]
    claim = store.claim_dispatch
    runner_called = False

    def cancel_after_claim(**kwargs):
        claimed = claim(**kwargs)
        assert claimed
        assert peer.request_dispatch_cancel(job_id=job_id, owner=None, reason="stop before start")
        return claimed

    async def runner(**kwargs):
        nonlocal runner_called
        runner_called = True
        return await _fake_runner(**kwargs)

    async def delayed_monitor(*args):
        # The startup check must honor accepted intent without depending on
        # whether the periodic observer is scheduled before the runner.
        await asyncio.Event().wait()

    monkeypatch.setattr(store, "claim_dispatch", cancel_after_claim)
    worker = JobManager(store=store, runner=runner)
    monkeypatch.setattr(worker, "_watch_dispatch_cancellation", delayed_monitor)
    try:
        with pytest.raises(asyncio.CancelledError):
            await worker.run_queued_capture(job_id, request, retry=False, cache_key=None)
        assert not runner_called
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CANCELLED"
        snapshot = worker.get_snapshot(job_id)
        assert snapshot is not None and snapshot["error"] == "stop before start"
    finally:
        await worker.shutdown()
        await api.shutdown()
        await store.aclose()
        await peer.aclose()


@pytest.mark.parametrize("offline", [False, True], ids=["abort-lost", "redis-offline"])
async def test_worker_observes_durable_cancel_without_redis_abort(tmp_path, offline):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, worker_store = Store(config), Store(config)
    queue = UndeliveredAbortQueue(offline=offline)
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, queue))
    entered, cleaned_up = asyncio.Event(), asyncio.Event()

    async def blocked_runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up.set()

    worker = JobManager(store=worker_store, runner=blocked_runner)
    request = JobCreateRequest(url="https://example.com/cancel-worker", reuse_cache=False)
    job_id = (await api.create_job(request))["id"]
    attempt = asyncio.create_task(
        worker.run_queued_capture(job_id, request, retry=False, cache_key=None)
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert await api.cancel_job(job_id, reason="cancel from another process")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        assert queue.abort_attempts == 1
        assert cleaned_up.is_set()
        assert not worker._tasks
        run = store.fetch_run(job_id)
        assert run is not None and run.status == "CANCELLED" and run.finished_at is not None
        await api.restore_job_history(job_id)
        snapshot = api.get_snapshot(job_id)
        assert snapshot is not None and snapshot["state"] == "CANCELLED"
        assert snapshot["error"] == "cancel from another process"
        events = store.read_job_events(job_id, owner=None)
        assert all(event.get("snapshot", {}).get("state") != "DONE" for event in events)
        assert events[-1]["snapshot"]["state"] == "CANCELLED"
    finally:
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await worker.shutdown()
        await api.shutdown()
        await worker_store.aclose()
        await store.aclose()


async def test_cancel_during_final_write_never_publishes_done(tmp_path, monkeypatch):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    api = JobManager(store=peer, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    entered, release = Event(), Event()
    update = store.update_status

    def gated_update(**kwargs):
        if kwargs["status"] == "DONE":
            entered.set()
            assert release.wait(5), "test must release the terminal write"
        return update(**kwargs)

    monkeypatch.setattr(store, "update_status", gated_update)
    worker = JobManager(store=store, runner=_fake_runner)
    request = JobCreateRequest(url="https://example.com/terminal-race", reuse_cache=False)
    job_id = (await api.create_job(request))["id"]
    attempt = asyncio.create_task(
        worker.run_queued_capture(job_id, request, retry=False, cache_key=None)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert peer.request_dispatch_cancel(job_id=job_id, owner=None, reason="race winner")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CANCELLED"
        snapshot = worker.get_snapshot(job_id)
        assert snapshot is not None and snapshot["error"] == "race winner"
        states = [
            event.get("snapshot", {}).get("state")
            for event in store.read_job_events(job_id, owner=None)
        ]
        assert states[-1] == "CANCELLED" and "DONE" not in states
    finally:
        release.set()
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await worker.shutdown()
        await api.shutdown()
        await peer.aclose()
        await store.aclose()


async def test_api_limits_capture_work_and_cancels_waiting_run(tmp_path, monkeypatch):
    import app.main as api

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    first_started = asyncio.Event()
    release = asyncio.Event()
    entered = []

    async def runner(**kwargs):
        entered.append(kwargs["job_id"])
        first_started.set()
        await release.wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner, max_active_jobs=1, max_waiting_jobs=1)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "store", store)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app), base_url="http://test"
    ) as client:

        async def submit(path):
            return await client.post(
                "/jobs", json={"url": f"https://example.com/{path}", "reuse_cache": False}
            )

        try:
            first = await submit("first")
            assert first.status_code == 202, first.text
            await asyncio.wait_for(first_started.wait(), 3)
            first_id = first.json()["id"]
            first_task = manager._tasks[first_id]
            waiting = await submit("second")
            assert waiting.status_code == 202, waiting.text
            waiting_id = waiting.json()["id"]
            waiting_task = manager._tasks[waiting_id]
            async with asyncio.timeout(4):
                while (
                    not manager._state_is(waiting_id, JobState.QUEUED)
                    or not any(
                        event.get("snapshot", {}).get("state") == "BROWSER_STARTING"
                        for event in manager.get_events(waiting_id)
                    )
                ):
                    await asyncio.sleep(0.01)
            waiting_run = store.fetch_run(waiting_id)
            assert waiting_run is not None and waiting_run.status == JobState.QUEUED
            refused = await submit("excess")
            assert refused.status_code == 503
            assert refused.headers["Retry-After"] == "1"
            assert refused.json()["detail"]["code"] == "capture-queue-full"
            cancelled = await client.post(f"/jobs/{waiting_id}/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["state"] in {"QUEUED", "CANCELLED"}
            assert store.dispatch_cancel_reason(waiting_id) == "cancelled by user"
            with pytest.raises(asyncio.CancelledError):
                await waiting_task
            cancelled_run = store.fetch_run(waiting_id)
            assert cancelled_run is not None and cancelled_run.status == "CANCELLED"
            assert store.read_job_events(waiting_id, owner=None)[-1]["snapshot"]["state"] == "CANCELLED"
            assert entered == [first_id]
            retry = await submit("excess")
            assert retry.status_code == 202
            retry_id = retry.json()["id"]
            retry_task = manager._tasks[retry_id]
            assert entered == [first_id]
            release.set()
            await asyncio.gather(first_task, retry_task)
            assert entered == [first_id, retry_id]
            retry_run = store.fetch_run(retry_id)
            assert retry_run is not None and retry_run.status == "DONE"
        finally:
            release.set()
            await manager.shutdown()
            await store.aclose()


async def test_concurrent_submissions_reserve_capacity_before_journal_flush(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    release = asyncio.Event()

    async def runner(**kwargs):
        await release.wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner, max_active_jobs=2, max_waiting_jobs=1)
    try:
        outcomes = await asyncio.gather(
            *(
                manager.create_job(
                    JobCreateRequest(url=f"https://example.com/{n}", reuse_cache=False)
                )
                for n in range(50)
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(item, JobCapacityError) for item in outcomes) == 47
        assert len(manager._tasks) == len(manager._snapshots) == 3
        release.set()
        await asyncio.gather(*manager._tasks.values())
    finally:
        release.set()
        await manager.shutdown()
        await store.aclose()


async def test_owned_admission_waits_off_loop_and_retains_capacity_on_cancel(tmp_path, monkeypatch):
    import app.main as api
    from app.auth import queued_owner

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner, max_active_jobs=1, max_waiting_jobs=0)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "store", store)
    entered, unlocked = Event(), Event()
    reserve = store.reserve_dispatch
    connection = sqlite3.connect(store.db_path, check_same_thread=False)
    connection.execute("BEGIN IMMEDIATE")

    def reserve_while_locked(**kwargs):
        entered.set()
        return reserve(**kwargs)

    def unlock():
        connection.rollback()
        unlocked.set()

    # A regression blocks the loop. Release from another thread so the assertion
    # fails rather than hanging the suite behind SQLite's full busy timeout.
    failsafe = Timer(4, unlock)
    failsafe.start()
    monkeypatch.setattr(store, "reserve_dispatch", reserve_while_locked)
    request = JobCreateRequest(url="https://example.com/owned-admission", reuse_cache=False)
    with queued_owner("owner:admission"):
        attempt = asyncio.create_task(manager.create_job(request, owner="owner:admission"))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            health = await asyncio.wait_for(client.get("/health/live"), 0.5)
            assert health.status_code == 200
        assert not unlocked.is_set(), "ownership writes must not block the event loop"
        for _ in range(2):
            attempt.cancel()
            await asyncio.sleep(0)
            assert not attempt.done()
            assert manager._submitting == 1
            with pytest.raises(JobCapacityError):
                await manager.create_job(request)
        assert not manager._tasks and not manager._snapshots
        unlock()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        assert manager._submitting == 0 and not manager._tasks and not manager._snapshots
        pending = store.pending_dispatches(backend="local")
        assert len(pending) == 1 and pending[0][1] == "owner:admission"
        # The admitted transaction survives a disconnected request. Recovery
        # executes its saved identity before freeing the durable capacity.
        await manager.recover_dispatches()
        await manager._dispatch_tasks[pending[0][0]]
        assert store.pending_dispatches(backend="local") == []
        with queued_owner("owner:admission"):
            accepted = await manager.create_job(request, owner="owner:admission")
            await manager._tasks[accepted["id"]]
            record = store.fetch_run(accepted["id"])
            assert record is not None and record.owner_key == "owner:admission"
            assert record.status == "DONE"
    finally:
        failsafe.cancel()
        unlock()
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        connection.close()
        await manager.shutdown()
        await store.aclose()


async def test_cancelled_cache_lookup_keeps_admission_until_io_finishes(tmp_path, monkeypatch):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner, max_active_jobs=1, max_waiting_jobs=0)
    entered, release = Event(), Event()
    find = store.find_cache_hit

    def slow_find(*args, **kwargs):
        entered.set()
        assert release.wait(4), "test must release the cache read"
        return find(*args, **kwargs)

    monkeypatch.setattr(store, "find_cache_hit", slow_find)
    request = JobCreateRequest(url="https://example.com/cache-read")
    attempt = asyncio.create_task(manager.create_job(request))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        for _ in range(2):
            attempt.cancel()
            await asyncio.sleep(0)
            assert not attempt.done()
            assert manager._submitting == 1
            with pytest.raises(JobCapacityError):
                await manager.create_job(request)
        assert not manager._snapshots and not manager._tasks
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        assert manager._submitting == 0 and not manager._snapshots
        accepted = await manager.create_job(request)
        await manager._tasks[accepted["id"]]
        snapshot = manager.get_snapshot(accepted["id"])
        assert snapshot is not None and snapshot["state"] == "DONE"
    finally:
        release.set()
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


async def test_shutdown_cancels_and_drains_pending_admission(tmp_path, monkeypatch):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner, max_active_jobs=1, max_waiting_jobs=0)
    entered, release = Event(), Event()
    find = store.find_cache_hit

    def slow_find(*args, **kwargs):
        entered.set()
        assert release.wait(4), "test must release the admission read"
        return find(*args, **kwargs)

    monkeypatch.setattr(store, "find_cache_hit", slow_find)
    attempt = asyncio.create_task(
        manager.create_job(JobCreateRequest(url="https://example.com/shutdown-admission"))
    )
    shutdown = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert len(manager._admission_tasks) == 1
        shutdown = asyncio.create_task(manager.shutdown())
        await asyncio.sleep(0.05)
        assert manager._shutdown
        assert not shutdown.done(), "shutdown must retain admitted storage work until it drains"
        assert not attempt.done()
        release.set()
        await asyncio.wait_for(shutdown, 3)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        assert not manager._admission_tasks and manager._submitting == 0
        assert not manager._tasks and not manager._snapshots
    finally:
        release.set()
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("cancelled", [False, True], ids=["complete", "cancel"])
async def test_cache_clone_writer_keeps_health_and_existing_events_responsive(
    tmp_path, monkeypatch, cancelled
):
    import app.jobs as jobs
    import app.main as api

    base = jobs.global_settings
    monkeypatch.setattr(jobs, "global_settings", replace(base, ocr=replace(base.ocr, local_url="")))
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner, max_active_jobs=1, max_waiting_jobs=0)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "store", store)
    url = "https://example.com/cache-clone"
    source = await manager.create_job(JobCreateRequest(url=url, reuse_cache=False))
    source_id = source["id"]
    await manager._tasks[source_id]
    source_record = store.fetch_run(source_id)
    assert source_record is not None
    store.write_markdown(job_id=source_id, content="# Captured source\n\nKeep this content.\n")
    source_markdown = store.read_markdown(source_id)
    entered, begin_write, unlocked = Event(), Event(), Event()
    register = store.register_cached_run

    def gated_clone(**kwargs):
        entered.set()
        assert begin_write.wait(4), "test must permit the cached clone write"
        register(**kwargs)

    monkeypatch.setattr(store, "register_cached_run", gated_clone)
    connection = sqlite3.connect(store.db_path, check_same_thread=False)

    def unlock():
        connection.rollback()
        unlocked.set()

    failsafe = Timer(4, unlock)
    attempt = asyncio.create_task(manager.create_job(JobCreateRequest(url=url)))

    async def completed_event():
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
        response = await api.job_stream(source_id, request)
        iterator = aiter(response.body_iterator)
        assert isinstance(iterator, AsyncGenerator)
        try:
            async for frame in iterator:
                if isinstance(frame, str) and (
                    '"state":"DONE"' in frame or '"state": "DONE"' in frame
                ):
                    return frame
        finally:
            await iterator.aclose()
        pytest.fail("Source SSE ended without its committed completion")

    try:
        assert await asyncio.to_thread(entered.wait, 3)
        clone_id = next(job_id for job_id in manager._snapshots if job_id != source_id)
        connection.execute("BEGIN IMMEDIATE")
        failsafe.start()
        begin_write.set()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            health, event = await asyncio.wait_for(
                asyncio.gather(
                    client.get("/health/live"),
                    completed_event(),
                ),
                0.75,
            )
            assert health.status_code == 200
            assert event is not None and "event: job-event" in event
        assert not unlocked.is_set(), "a cached clone must not block health or event readers"
        assert not attempt.done()
        snapshot = manager.get_snapshot(clone_id)
        assert snapshot is not None and snapshot["state"] != "DONE"
        assert not any(
            entry.get("snapshot", {}).get("state") == "DONE"
            for entry in store.read_job_events(clone_id, owner=None)
        )
        if cancelled:
            for _ in range(2):
                attempt.cancel()
                await asyncio.sleep(0)
                assert not attempt.done()
                assert manager._submitting == 1
                with pytest.raises(JobCapacityError):
                    await manager.create_job(JobCreateRequest(url=url))
        unlock()
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(attempt, 3)
            expected = "CANCELLED"
        else:
            completed = await asyncio.wait_for(attempt, 3)
            assert completed["cache_hit"]
            assert completed["cache_source_job_id"] == source_id
            assert completed["seam_marker_count"] == source_record.seam_marker_count
            assert completed["seam_hash_count"] == source_record.seam_hash_count
            expected = "DONE"
        assert manager._submitting == 0
        clone = store.fetch_run(clone_id)
        assert clone is not None and clone.status == expected
        snapshot = manager.get_snapshot(clone_id)
        assert snapshot is not None and snapshot["state"] == expected
        states = [
            event.get("snapshot", {}).get("state")
            for event in store.read_job_events(clone_id, owner=None)
        ]
        assert states[-1] == expected
        if cancelled:
            assert "DONE" not in states
            assert store.dispatch_cancel_reason(clone_id) == "cancelled during cache admission"
            assert states.count("CANCELLED") == 1
        source_record = store.fetch_run(source_id)
        assert source_record is not None and source_record.status == "DONE"
        assert store.read_markdown(source_id) == source_markdown
    finally:
        failsafe.cancel()
        begin_write.set()
        unlock()
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        connection.close()
        await manager.shutdown()
        await store.aclose()


async def test_shutdown_during_immediate_cache_clone_resumes_the_same_job(tmp_path, monkeypatch):
    """A service restart drains the clone write and leaves the reservation recoverable."""
    import app.jobs as jobs

    base = jobs.global_settings
    monkeypatch.setattr(jobs, "global_settings", replace(base, ocr=replace(base.ocr, local_url="")))
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    manager = JobManager(store=store, runner=_fake_runner)
    request = JobCreateRequest(url="https://example.com/recover-immediate-clone")
    source = await manager.create_job(request)
    await manager._tasks[source["id"]]
    register = store.register_cached_run
    committed, release = Event(), Event()
    clone_ids = []

    def pause_after_commit(**kwargs):
        register(**kwargs)
        clone_ids.append(kwargs["job_id"])
        committed.set()
        assert release.wait(5), "the test must release the admitted native writer"

    async def refuse_recapture(**kwargs):
        pytest.fail("Recovery must finish the cache clone without executing a new capture")

    monkeypatch.setattr(store, "register_cached_run", pause_after_commit)
    attempt = asyncio.create_task(manager.create_job(request))
    shutdown = None
    try:
        assert await asyncio.to_thread(committed.wait, 3)
        clone_id, = clone_ids
        shutdown = asyncio.create_task(manager.shutdown())
        await asyncio.sleep(0)
        assert not shutdown.done() and not attempt.done()
        release.set()
        await asyncio.wait_for(shutdown, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        clone = store.fetch_run(clone_id)
        assert clone is not None and clone.status == "CAPTURING" and clone.finished_at is None
        assert store.dispatch_cancel_reason(clone_id) is None
        assert not any(
            event.get("snapshot", {}).get("state") in {"DONE", "CANCELLED", "FAILED"}
            for event in store.read_job_events(clone_id, owner=None)
        )
    finally:
        release.set()
        await manager.shutdown()
        await asyncio.gather(attempt, return_exceptions=True)
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await store.aclose()

    reopened = Store(config)
    replacement = JobManager(store=reopened, runner=refuse_recapture)
    try:
        await replacement.recover_dispatches()
        await replacement.wait_for_job_cleanup(clone_id)
        recovered = reopened.fetch_run(clone_id)
        assert recovered is not None and recovered.status == "DONE" and recovered.cache_hit
        assert recovered.cache_source_job_id == source["id"]
        assert reopened.read_markdown(clone_id) == reopened.read_markdown(source["id"])
        states = [
            event.get("snapshot", {}).get("state")
            for event in reopened.read_job_events(clone_id, owner=None)
        ]
        assert states.count("DONE") == 1 and "CANCELLED" not in states and "FAILED" not in states
    finally:
        await replacement.shutdown()
        await reopened.aclose()


async def test_cancelled_inflight_cache_clone_cannot_publish_late_done(tmp_path, monkeypatch):
    import app.jobs as jobs

    base = jobs.global_settings
    monkeypatch.setattr(jobs, "global_settings", replace(base, ocr=replace(base.ocr, local_url="")))
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    source_started, source_release = asyncio.Event(), asyncio.Event()
    clone_entered, clone_release = Event(), Event()

    async def runner(**kwargs):
        source_started.set()
        await source_release.wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    register = store.register_cached_run

    def gated_clone(**kwargs):
        clone_entered.set()
        assert clone_release.wait(4), "test must release the follower clone"
        register(**kwargs)

    monkeypatch.setattr(store, "register_cached_run", gated_clone)
    request = JobCreateRequest(url="https://example.com/follower-clone")
    source = await manager.create_job(request)
    await asyncio.wait_for(source_started.wait(), 3)
    follower = await manager.create_job(request)
    follower_id = follower["id"]
    task = manager._tasks[follower_id]
    source_task = manager._tasks[source["id"]]
    try:
        assert follower["cache_source_job_id"] == source["id"]
        source_release.set()
        assert await asyncio.to_thread(clone_entered.wait, 3)
        assert await manager.cancel_job(follower_id, reason="follower stopped")
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        clone_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        await source_task
        record = store.fetch_run(follower_id)
        assert record is not None and record.status == "CANCELLED"
        snapshot = manager.get_snapshot(follower_id)
        assert snapshot is not None and snapshot["state"] == "CANCELLED"
        assert snapshot["error"] == "follower stopped"
        states = [
            event.get("snapshot", {}).get("state")
            for event in store.read_job_events(follower_id, owner=None)
        ]
        assert states[-1] == "CANCELLED" and "DONE" not in states
        record = store.fetch_run(source["id"])
        assert record is not None and record.status == "DONE"
    finally:
        source_release.set()
        clone_release.set()
        task.cancel()
        await asyncio.gather(task, source_task, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


async def test_cancelled_before_durable_execution_starts_releases_writer_and_can_resume(
    tmp_path, monkeypatch
):
    """Cancelling a newly created task must not strand its already acquired OS fence."""
    from app.jobs import _await_thread_write, _try_capture_lease

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    request = JobCreateRequest(url="https://example.com/interrupted-admission", reuse_cache=False)
    create_task = asyncio.create_task
    interrupted = []

    def cancel_new_execution(coro, *args, **kwargs):
        task = create_task(coro, *args, **kwargs)
        name = getattr(getattr(coro, "cr_code", None), "co_qualname", "")
        if name == "JobManager._schedule_local_dispatch.<locals>.execute":
            interrupted.append(task)
            task.cancel()
        return task

    monkeypatch.setattr(asyncio, "create_task", cancel_new_execution)
    try:
        snapshot = await manager.ensure_crawl_child("stable-before-first-step", request)
        assert snapshot["state"] == "QUEUED"
        assert len(interrupted) == 1
        await asyncio.gather(*interrupted, return_exceptions=True)
        assert interrupted[0].cancelled() and calls == []
        assert not manager._resumable_jobs
        # Acquiring the same real lock proves the pre-start callback closed it.
        lease = await _try_capture_lease(store.db_path, snapshot["id"])
        assert lease is not None
        await _await_thread_write(lambda: lease.__exit__(None, None, None))
        record = store.fetch_run(snapshot["id"])
        assert record is not None and record.status == "QUEUED"
        assert store.dispatch_cancel_reason(snapshot["id"]) is None

        monkeypatch.setattr(asyncio, "create_task", create_task)
        resumed = await manager.ensure_crawl_child(snapshot["id"], request)
        assert resumed["id"] == snapshot["id"]
        async with asyncio.timeout(4):
            while True:
                current = await asyncio.to_thread(manager.get_snapshot, snapshot["id"])
                if current is not None and current["state"] == "DONE":
                    break
                await asyncio.sleep(0.01)
        assert calls == [snapshot["id"]]
        await manager.flush_events()
        assert all(
            entry.get("snapshot", {}).get("state") != "CANCELLED"
            for entry in store.read_job_events(snapshot["id"], owner=None)
        )
    finally:
        monkeypatch.setattr(asyncio, "create_task", create_task)
        await manager.shutdown()
        await store.aclose()


async def test_durable_child_admission_is_bounded_and_existing_local_work_is_reusable(
    tmp_path, monkeypatch
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    lookup_started, lookup_release = Event(), Event()
    runner_started, runner_release = asyncio.Event(), asyncio.Event()
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        if kwargs["job_id"] == "first-child":
            runner_started.set()
            await runner_release.wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner, max_active_jobs=1, max_waiting_jobs=0)
    reservation_api = JobManager(
        store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue())
    )
    first_request = JobCreateRequest(url="https://example.com/first", reuse_cache=False)
    second_request = JobCreateRequest(url="https://example.com/second", reuse_cache=False)
    original_lookup = store.fetch_queued_run

    def blocked_lookup(job_id, *, owner):
        if job_id == "first-child" and not lookup_release.is_set():
            lookup_started.set()
            assert lookup_release.wait(4), "test must release the admission lookup"
        return original_lookup(job_id, owner=owner)

    monkeypatch.setattr(store, "fetch_queued_run", blocked_lookup)
    first = asyncio.create_task(manager.ensure_crawl_child("first-child", first_request))
    try:
        assert await asyncio.to_thread(lookup_started.wait, 2)
        with pytest.raises(JobCapacityError):
            await manager.ensure_crawl_child("second-child", second_request)
        assert manager._submitting == 1
        assert store.fetch_run("second-child") is None
        lookup_release.set()
        await asyncio.wait_for(first, 3)
        await asyncio.wait_for(runner_started.wait(), 3)

        # Polling an already admitted child is allowed while its capture slot is full.
        same = await manager.ensure_crawl_child("first-child", first_request)
        assert same["id"] == "first-child" and calls == ["first-child"]

        # A reservation accepted elsewhere still waits for this process's capacity.
        queued = await reservation_api.ensure_crawl_child("second-child", second_request)
        assert queued["state"] == "QUEUED"
        with pytest.raises(JobCapacityError):
            await manager.ensure_crawl_child("second-child", second_request)
        assert calls == ["first-child"]
        record = store.fetch_run("second-child")
        assert record is not None and record.status == "QUEUED"

        runner_release.set()
        await manager.wait_for_job_cleanup("first-child")
        await manager.ensure_crawl_child("second-child", second_request)
        async with asyncio.timeout(4):
            while True:
                snapshot = await asyncio.to_thread(manager.get_snapshot, "second-child")
                if snapshot is not None and snapshot["state"] == "DONE":
                    break
                await asyncio.sleep(0.01)
        assert calls == ["first-child", "second-child"]
    finally:
        lookup_release.set()
        runner_release.set()
        await asyncio.gather(first, return_exceptions=True)
        await manager.shutdown()
        await reservation_api.shutdown()
        await store.aclose()


async def test_local_durable_cancel_finalizes_abandoned_child_only_after_writer_releases(tmp_path):
    from app.queue import capture_writer_lock

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(config), Store(config)
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    peer = JobManager(store=peer_store)
    request = JobCreateRequest(url="https://example.com/abandoned-cancel", reuse_cache=False)
    try:
        job_id = (await api.create_job(request))["id"]
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            assert store.claim_dispatch(
                job_id=job_id, owner=None, request=request.model_dump(mode="json"),
                recover_interrupted=False,
            )
            assert await peer.cancel_job(job_id, reason="stop abandoned capture")
            record = store.fetch_run(job_id)
            assert record is not None and record.status == "CAPTURING"
            assert store.dispatch_cancel_reason(job_id) == "stop abandoned capture"
        # Losing the process releases the writer fence, but leaves its persisted
        # active status and accepted cancellation. A cold API must finish it.
        assert await peer.cancel_job(job_id, reason="repeat cancellation")
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CANCELLED"
        assert store.dispatch_cancel_reason(job_id) == "stop abandoned capture"
        snapshot = peer.get_snapshot(job_id)
        assert snapshot is not None and snapshot["state"] == "CANCELLED"
        assert snapshot["error"] == "stop abandoned capture"
        events = store.read_job_events(job_id, owner=None)
        assert events[-1]["snapshot"]["state"] == "CANCELLED"
        assert sum(event["event"] == "cancellation_requested" for event in events) == 1
    finally:
        await peer.shutdown()
        await api.shutdown()
        await peer_store.aclose()
        await store.aclose()


async def test_repeated_durable_cancellation_drains_reason_read_and_publishes_terminal(
    tmp_path, monkeypatch
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    runner_started = asyncio.Event()
    runner_stopped, read_started, release_read = Event(), Event(), Event()

    async def runner(**kwargs):
        runner_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            runner_stopped.set()

    manager = JobManager(store=store, runner=runner)
    read_reason = store.dispatch_cancel_reason

    def blocked_reason(job_id):
        reason = read_reason(job_id)
        if reason is not None and runner_stopped.is_set():
            read_started.set()
            assert release_read.wait(5), "test must release cancellation finalization"
        return reason

    monkeypatch.setattr(store, "dispatch_cancel_reason", blocked_reason)
    request = JobCreateRequest(url="https://example.com/repeated-durable-cancel", reuse_cache=False)
    try:
        await manager.ensure_crawl_child("repeat-cancel-child", request)
        await asyncio.wait_for(runner_started.wait(), 3)
        task = manager._tasks["repeat-cancel-child"]
        assert await manager.cancel_job("repeat-cancel-child", reason="first cancellation")
        assert await asyncio.to_thread(read_started.wait, 2)
        cancellations = task.cancelling()
        assert await manager.cancel_job("repeat-cancel-child", reason="duplicate cancellation")
        assert task.cancelling() == cancellations
        # Other lifecycle cancellation sources can still interrupt the task.
        # Its complete terminal read/write/publication must remain owned.
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release_read.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        await manager.flush_events()
        record = store.fetch_run("repeat-cancel-child")
        assert record is not None and record.status == "CANCELLED"
        snapshot = manager.get_snapshot("repeat-cancel-child")
        assert snapshot is not None and snapshot["state"] == "CANCELLED"
        assert snapshot["error"] == "first cancellation"
        events = store.read_job_events("repeat-cancel-child", owner=None)
        assert events[-1]["snapshot"]["state"] == "CANCELLED"
        assert "repeat-cancel-child" not in manager._tasks
    finally:
        release_read.set()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("cancel_requested", [False, True], ids=["restart", "user-cancel"])
async def test_shutdown_preserves_durable_capture_intent_and_event_history(tmp_path, cancel_requested):
    """A service restart may interrupt execution but must not invent cancellation."""
    from app.queue import capture_writer_lock

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    entered = asyncio.Event()

    async def interrupted(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    worker = JobManager(store=store, runner=interrupted)
    replacement = JobManager(store=store, runner=_fake_runner)
    request = JobCreateRequest(url="https://example.com/durable-shutdown", reuse_cache=False)
    attempt = None
    try:
        job_id = (await api.create_job(request))["id"]
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            attempt = asyncio.create_task(
                worker.run_queued_capture(job_id, request, retry=False, cache_key=None)
            )
            await asyncio.wait_for(entered.wait(), 3)
            if cancel_requested:
                assert await api.cancel_job(job_id, reason="user stopped the capture")
            await worker.shutdown()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(attempt, 3)
            await worker.flush_events()
        record = store.fetch_run(job_id)
        assert record is not None
        states = [
            event.get("snapshot", {}).get("state")
            for event in store.read_job_events(job_id, owner=None)
        ]
        if cancel_requested:
            assert record.status == "CANCELLED"
            assert store.dispatch_cancel_reason(job_id) == "user stopped the capture"
            assert states[-1] == "CANCELLED" and "DONE" not in states
        else:
            assert record.status == "CAPTURING" and record.finished_at is None
            assert store.dispatch_cancel_reason(job_id) is None
            assert not {"CANCELLED", "FAILED", "DONE"}.intersection(states)
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            resumed = await replacement.run_queued_capture(
                job_id, request, retry=True, cache_key=None, recover_interrupted=True
            )
        if cancel_requested:
            assert resumed["state"] == "CANCELLED"
        else:
            assert resumed["state"] == "DONE"
            final_states = [
                event.get("snapshot", {}).get("state")
                for event in store.read_job_events(job_id, owner=None)
            ]
            assert final_states.count("DONE") == 1
            assert "CANCELLED" not in final_states and "FAILED" not in final_states
    finally:
        if attempt is not None:
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
        await worker.shutdown()
        await replacement.shutdown()
        await api.shutdown()
        await store.aclose()


async def test_shutdown_during_durable_setup_leaves_capture_resumable(tmp_path, monkeypatch):
    import app.jobs as jobs_module
    from app.queue import capture_writer_lock

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    worker = JobManager(store=store, runner=_fake_runner)
    replacement = JobManager(store=store, runner=_fake_runner)
    request = JobCreateRequest(url="https://example.com/shutdown-during-setup", reuse_cache=False)
    entered, release = Event(), Event()
    prepare = jobs_module._build_capture_config

    def blocked_prepare(*args, **kwargs):
        entered.set()
        assert release.wait(5), "capture setup must be released"
        return prepare(*args, **kwargs)

    attempt = None
    try:
        job_id = (await api.create_job(request))["id"]
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            with monkeypatch.context() as patch:
                patch.setattr(jobs_module, "_build_capture_config", blocked_prepare)
                attempt = asyncio.create_task(
                    worker.run_queued_capture(job_id, request, retry=False, cache_key=None)
                )
                assert await asyncio.to_thread(entered.wait, 3)
                await worker.shutdown()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(attempt, 3)
                await worker.flush_events()
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CAPTURING"
        assert store.dispatch_cancel_reason(job_id) is None
        assert not any(
            event.get("snapshot", {}).get("state") in {"DONE", "CANCELLED", "FAILED"}
            for event in store.read_job_events(job_id, owner=None)
        )
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            resumed = await replacement.run_queued_capture(
                job_id, request, retry=True, cache_key=None, recover_interrupted=True
            )
        assert resumed["state"] == "DONE"
    finally:
        release.set()
        if attempt is not None:
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
        await worker.shutdown()
        await replacement.shutdown()
        await api.shutdown()
        await store.aclose()


@pytest.mark.parametrize("accepted_cancel", [False, True], ids=["timeout", "accepted-cancel"])
async def test_watchdog_waits_for_native_writer_before_terminal_local_outcome(
    tmp_path, monkeypatch, accepted_cancel
):
    import time

    import app.jobs as jobs_module
    from arq import Retry
    from app.queue import capture_writer_lock

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    entered, release, wrote = Event(), Event(), Event()
    first_tick, advance_tick, second_tick = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_sleep = asyncio.sleep

    async def watchdog_sleep(delay, *args, **kwargs):
        if delay != 60:
            return await original_sleep(delay, *args, **kwargs)
        if not first_tick.is_set():
            first_tick.set()
            await advance_tick.wait()
        else:
            # This barrier proves the watchdog completed its timeout decision.
            second_tick.set()
            await asyncio.Future()

    async def runner(**kwargs):
        record = store.fetch_run(kwargs["job_id"])
        assert record is not None

        def persist():
            entered.set()
            assert release.wait(8), "test must release the admitted native write"
            (Path(record.cache_path) / "watchdog-admitted.txt").write_text(
                "native work drained", encoding="utf-8"
            )
            wrote.set()

        await jobs_module._await_thread_write(persist)
        return await _fake_runner(**kwargs)

    owner = JobManager(store=store, runner=runner, job_timeout_seconds=600)
    cold = JobManager(store=peer)
    task = watchdog = None
    try:
        job_id = (await owner.create_job(JobCreateRequest(
            url="https://example.com/watchdog-native-drain", reuse_cache=False
        )))["id"]
        task = owner._tasks[job_id]
        assert await asyncio.to_thread(entered.wait, 3)
        if accepted_cancel:
            assert await cold.cancel_job(job_id, reason="user cancellation wins")
            async with asyncio.timeout(3):
                while not task.cancelling():
                    await original_sleep(0.01)
        # Advance the watchdog's elapsed clock without waiting for a real
        # timeout or changing the admitted runner's native-write behavior.
        owner._capture_started[job_id] = time.monotonic() - 601
        with monkeypatch.context() as patch:
            patch.setattr(jobs_module.asyncio, "sleep", watchdog_sleep)
            watchdog = asyncio.create_task(owner._watchdog_loop())
            await asyncio.wait_for(first_tick.wait(), 3)
            advance_tick.set()
            await asyncio.wait_for(second_tick.wait(), 3)
            await owner.flush_events()
            record = peer.fetch_run(job_id)
            assert record is not None and record.status == "CAPTURING"
            assert record.finished_at is None
            assert not task.done() and not wrote.is_set()
            assert not any(
                event.get("snapshot", {}).get("state") in {"DONE", "FAILED", "CANCELLED"}
                for event in peer.read_job_events(job_id, owner=None)
            )
            with pytest.raises(Retry):
                with capture_writer_lock(peer.db_path, job_id, retry_delay=1):
                    pytest.fail("watchdog released the writer fence before native work drained")
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
            await cold.restore_job_history(job_id)
            outcome = "CANCELLED" if accepted_cancel else "FAILED"
            record = peer.fetch_run(job_id)
            assert record is not None and record.status == outcome and record.finished_at
            assert wrote.is_set()
            snapshot = cold.get_snapshot(job_id)
            assert snapshot is not None and snapshot["state"] == outcome
            if accepted_cancel:
                assert snapshot["error"] == "user cancellation wins"
            else:
                error = snapshot["error"]
                assert error is not None and "timeout" in error.lower()
            states = [
                event.get("snapshot", {}).get("state")
                for event in peer.read_job_events(job_id, owner=None)
            ]
            assert states[-1] == outcome and "DONE" not in states
            assert store.dispatch_backend(job_id) == "local"
            with capture_writer_lock(peer.db_path, job_id, retry_delay=1):
                pass
    finally:
        release.set()
        if watchdog is not None:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await owner.shutdown()
        await cold.shutdown()
        await peer.aclose()
        await store.aclose()
