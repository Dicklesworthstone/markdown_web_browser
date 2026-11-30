"""Capture dispatch limits across submission, cancellation, and retries."""

import asyncio
from datetime import datetime, timezone
from threading import Event
from typing import cast

import httpx
import pytest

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
                while not manager._state_is(waiting_id, JobState.QUEUED):
                    await asyncio.sleep(0.01)
            waiting_run = store.fetch_run(waiting_id)
            assert waiting_run is not None and waiting_run.status == JobState.QUEUED
            refused = await submit("excess")
            assert refused.status_code == 503
            assert refused.headers["Retry-After"] == "1"
            assert refused.json()["detail"]["code"] == "capture-queue-full"
            cancelled = await client.post(f"/jobs/{waiting_id}/cancel")
            assert cancelled.status_code == 200 and cancelled.json()["state"] == "CANCELLED"
            with pytest.raises(asyncio.CancelledError):
                await waiting_task
            cancelled_run = store.fetch_run(waiting_id)
            assert cancelled_run is not None and cancelled_run.status == "CANCELLED"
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
