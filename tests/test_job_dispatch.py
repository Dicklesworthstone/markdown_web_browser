"""Capture dispatch limits across submission, cancellation, and retries."""

import asyncio

import httpx
import pytest

from app.jobs import JobCapacityError, JobManager, JobState
from app.schemas import JobCreateRequest
from app.store import StorageConfig, Store
from tests.test_job_manager import _fake_runner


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
            assert store.fetch_run(waiting_id).status == JobState.QUEUED
            refused = await submit("excess")
            assert refused.status_code == 503
            assert refused.headers["Retry-After"] == "1"
            assert refused.json()["detail"]["code"] == "capture-queue-full"
            cancelled = await client.post(f"/jobs/{waiting_id}/cancel")
            assert cancelled.status_code == 200 and cancelled.json()["state"] == "CANCELLED"
            with pytest.raises(asyncio.CancelledError):
                await waiting_task
            assert store.fetch_run(waiting_id).status == "CANCELLED"
            assert entered == [first_id]
            retry = await submit("excess")
            assert retry.status_code == 202
            retry_id = retry.json()["id"]
            retry_task = manager._tasks[retry_id]
            assert entered == [first_id]
            release.set()
            await asyncio.gather(first_task, retry_task)
            assert entered == [first_id, retry_id]
            assert store.fetch_run(retry_id).status == "DONE"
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
