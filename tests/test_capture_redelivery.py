"""Recover one admitted capture after an abrupt worker-process death."""

import asyncio
from dataclasses import replace
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

from app.auth import queued_owner
from app.jobs import JobManager
from app.queue import QueueConfig, create_arq_worker
from app.schemas import JobCreateRequest
from app.store import StorageConfig, Store
from tests import test_worker_queue

redis_queue = test_worker_queue.redis_queue


async def _interrupted_worker(port: int, root: Path, job_id: str):
    from app import jobs, store as storage

    store = Store(StorageConfig(root / "cache", root / "runs.db"))

    async def capture(config):
        record = store.fetch_run(job_id)
        assert record is not None
        partial = Path(record.cache_path) / "unfinished.txt"
        partial.write_text("interrupted attempt")
        (root / "worker-entered").write_text(str(partial))
        await asyncio.Event().wait()

    worker = create_arq_worker(
        QueueConfig(redis_port=port), burst=True, handle_signals=False, poll_delay=0.02
    )
    # Exercise Arq's real expired in-progress key in a few seconds.
    worker.in_progress_timeout_s = 3
    with (
        patch.object(storage, "build_store", return_value=store),
        patch.object(jobs, "capture_tiles", capture),
    ):
        await worker.async_run()


async def _child(module: str, function: str, *args):
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        f"import asyncio,sys; from pathlib import Path; from {module} import {function}; "
        f"asyncio.run({function}(int(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:]))",
        *map(str, args),
        cwd=Path(__file__).resolve().parents[1],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_delivery", [False, True], ids=["redis-intact", "redis-lost"])
async def test_redelivery_after_worker_kill_uses_fresh_artifacts(redis_queue, tmp_path, lose_delivery):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, dispatch_queue=redis_queue)
    request = JobCreateRequest(
        url="https://example.com/worker-test",
        profile_id="reading",
        viewport_width=704,
        tags=["worker-test"],
        semantic_post_enabled=True,
        reuse_cache=False,
    )
    port = redis_queue.config.redis_port
    with queued_owner("owner:worker-test"):
        try:
            job_id = (await manager.create_job(request))["id"]
            first = await _child(
                "tests.test_capture_redelivery", "_interrupted_worker", port, tmp_path, job_id
            )
            ready = tmp_path / "worker-entered"
            pool = await redis_queue.get_pool()
            try:
                async with asyncio.timeout(90):
                    while not ready.exists():
                        assert first.returncode is None
                        await asyncio.sleep(0.05)
                if lose_delivery:
                    # This fixture owns a disposable Redis subprocess. Simulate
                    # a non-persistent broker restart while the writer is alive.
                    await pool.flushdb()
                    await manager.recover_dispatches()
                    assert await redis_queue.get_job(job_id) is None
            finally:
                if first.returncode is None:
                    first.kill()
                await first.wait()
            partial = Path(ready.read_text())
            assert partial.read_text() == "interrupted attempt"
            from arq.constants import in_progress_key_prefix

            async with asyncio.timeout(10):
                while await pool.exists(in_progress_key_prefix + job_id):
                    await asyncio.sleep(0.05)
            if lose_delivery:
                cold_api = JobManager(store=store, dispatch_queue=redis_queue)
                await cold_api.recover_dispatches()
                await cold_api.recover_dispatches()
                assert await pool.zcard("queue:normal") == 1
            replacement = await _child(
                "tests.test_worker_queue", "_run_fixture_worker", port, tmp_path
            )
            try:
                assert await asyncio.wait_for(replacement.wait(), 90) == 0
            finally:
                if replacement.returncode is None:
                    replacement.kill()
                    await replacement.wait()
            receipt = await redis_queue.get_job_result(job_id)
            assert receipt["job_id"] == job_id
            run = store.fetch_run(job_id)
            assert run is not None and run.status == "DONE"
            assert run.owner_key == "owner:worker-test"
            assert Path(run.cache_path) != partial.parent
            assert not (Path(run.cache_path) / partial.name).exists()
            assert "Invoice 7319." in store.read_markdown(job_id)
            events = store.read_job_events(job_id, owner=run.owner_key)
            assert sum(e.get("snapshot", {}).get("state") == "DONE" for e in events) == 1
        finally:
            await store.aclose()


async def test_pre_execution_rejection_releases_durable_capacity(redis_queue, tmp_path):
    from arq.constants import retry_key_prefix
    from app import store as storage

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    manager = JobManager(
        store=store, dispatch_queue=redis_queue, max_active_jobs=1, max_waiting_jobs=0
    )
    request = JobCreateRequest(url="https://example.com/rejected", reuse_cache=False)
    try:
        job_id = (await manager.create_job(request))["id"]
        pool = await redis_queue.get_pool()
        # Arq rejects the next attempt before calling process_capture_job.
        await pool.set(retry_key_prefix + job_id, 1)
        worker = create_arq_worker(
            replace(redis_queue.config, max_retries=0, keep_result=0),
            burst=True,
            handle_signals=False,
            poll_delay=0.02,
        )
        with patch.object(storage, "build_store", return_value=Store(config)):
            try:
                await worker.async_run()
            finally:
                await worker.close()
        assert worker.jobs_failed == 1
        assert await redis_queue.get_job(job_id) is None
        await manager.recover_dispatches()
        record = store.fetch_run(job_id)
        assert record and record.status == "FAILED" and record.finished_at
        events = store.read_job_events(job_id, owner=None)
        assert [e["snapshot"]["state"] for e in events] == ["QUEUED", "FAILED"]
        assert "before execution" in events[-1]["snapshot"]["error"]
        assert (await manager.create_job(request))["state"] == "QUEUED"
    finally:
        await store.aclose()
