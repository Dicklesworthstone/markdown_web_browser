"""Exercise Arq's wire contract against an isolated Redis instance."""

import asyncio
from contextlib import closing
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from arq.jobs import JobStatus
from arq.worker import func
import pytest

from app.queue import JobPriority, JobQueue, QueueConfig, create_arq_worker


@pytest.fixture
async def redis_queue(tmp_path):
    executable = shutil.which("redis-server")
    if executable is None:
        pytest.skip("redis-server is required for the Redis worker integration test")
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            executable,
            "--bind",
            "127.0.0.1",
            "--port",
            str(port),
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(tmp_path),
        ],
        stdout=subprocess.DEVNULL,
    )
    queue = JobQueue(QueueConfig(redis_host="127.0.0.1", redis_port=port, max_jobs=2))
    try:
        async with asyncio.timeout(5):
            while True:
                if process.poll() is not None:
                    pytest.fail("isolated Redis failed to start")
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    await asyncio.sleep(0.02)
                else:
                    writer.close()
                    await writer.wait_closed()
                    break
        yield queue
    finally:
        await queue.close()
        process.terminate()
        process.wait(timeout=5)


async def test_named_queues_use_canonical_ids_and_worker_limits(redis_queue):
    queue = redis_queue
    started = []
    running = 0
    peak = 0

    async def probe(ctx, job_id):
        nonlocal running, peak
        assert ctx["job_id"] == job_id
        started.append(job_id)
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.03)
        running -= 1
        return job_id

    assert await queue.get_job_status("missing") is None
    for priority in JobPriority:
        for i in range(4):
            job_id = f"{priority.name}-{i}"
            job = await queue.enqueue("probe", job_id=job_id, priority=priority)
            assert job.job_id == job_id
            assert await queue.get_job_status(job_id) == JobStatus.queued
            with pytest.raises(ValueError, match="already enqueued"):
                await queue.enqueue("probe", job_id=job_id, priority=priority)
    stats = await queue.get_queue_stats()
    assert [q["pending"] for q in stats["queues"].values()] == [4] * 4
    for priority in JobPriority:
        worker = create_arq_worker(
            queue.config,
            [func(probe, name="probe")],
            priority=priority,
            burst=True,
            handle_signals=False,
            poll_delay=0.01,
        )
        try:
            assert await asyncio.wait_for(worker.run_check(), 5) == 4
        finally:
            await worker.close()
        job_id = f"{priority.name}-0"
        assert await queue.get_job_status(job_id) == JobStatus.complete
        assert await queue.get_job_result(job_id) == job_id
    assert len(set(started)) == len(started) == 16
    assert peak == queue.config.max_jobs
    assert not any(q["pending"] for q in (await queue.get_queue_stats())["queues"].values())


async def _run_fixture_worker(port: int, root: Path):
    """Child process with only screenshot input and OCR output controlled."""
    from datetime import datetime, timezone

    from app import jobs, store as storage
    from app.auth import current_owner
    from tests.test_job_manager import _fake_runner

    config = storage.StorageConfig(root / "cache", root / "runs.db")
    fixture_store = storage.Store(storage.StorageConfig(root / "input", root / "input.db"))
    url = "https://example.com/worker-test"
    fixture_store.allocate_run(job_id="input", url=url, started_at=datetime.now(timezone.utc))
    result, _ = await _fake_runner(job_id="input", url=url, store=fixture_store)
    await fixture_store.aclose()

    async def capture(config):
        assert current_owner() == "owner:worker-test"
        assert config.viewport_width == 704 and config.profile_id == "reading"
        if config.url.endswith("/failure"):
            raise RuntimeError("controlled capture failure")
        config.report_stage("NAVIGATING")
        result.manifest.profile_id = config.profile_id
        result.manifest.viewport_width = config.viewport_width
        return result

    async def ocr(**kwargs):
        assert kwargs["request"].semantic_post_enabled
        return "# Worker fixture\n\nInvoice 7319.", 1, 1, []

    worker = create_arq_worker(
        QueueConfig(redis_host="127.0.0.1", redis_port=port, max_jobs=1),
        burst=True,
        handle_signals=False,
        poll_delay=0.02,
    )
    with (
        patch.object(storage, "build_store", return_value=storage.Store(config)),
        patch.object(jobs, "capture_tiles", capture),
        patch.object(jobs, "_run_ocr_pipeline", ocr),
    ):
        try:
            await worker.async_run()
        finally:
            await worker.close()


async def test_registered_capture_persists_owned_results_and_failures(redis_queue, tmp_path):
    from datetime import datetime, timezone

    from app.auth import AUTH_CONTEXT, AuthContext, claim_resource
    from app.jobs import JobManager
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    token = AUTH_CONTEXT.set(AuthContext(1, "test", "key", None, "worker-test"))
    urls = ["https://example.com/worker-test", "https://example.com/failure"]
    try:
        for job_id, url in zip(("success", "failure"), urls):
            await redis_queue.enqueue(
                "capture",
                job_id=job_id,
                url=url,
                request_options={
                    "url": url,
                    "profile_id": "reading",
                    "viewport_width": 704,
                    "semantic_post_enabled": True,
                    "tags": ["worker-test"],
                    "reuse_cache": False,
                },
            )
    finally:
        AUTH_CONTEXT.reset(token)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys; from pathlib import Path; "
        "from tests.test_worker_queue import _run_fixture_worker; "
        "asyncio.run(_run_fixture_worker(int(sys.argv[1]), Path(sys.argv[2])))",
        str(redis_queue.config.redis_port),
        str(tmp_path),
        cwd=Path(__file__).resolve().parents[1],
    )
    try:
        assert await asyncio.wait_for(child.wait(), timeout=60) == 0
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    receipt = await redis_queue.get_job_result("success")
    assert receipt["job_id"] == "success" and Path(receipt["manifest_path"]).is_file()
    with pytest.raises(RuntimeError, match="controlled capture failure"):
        await redis_queue.get_job_result("failure")
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store)
    token = AUTH_CONTEXT.set(AuthContext(1, "test", "key", None, "worker-test"))
    try:
        await manager.restore_job_history("success")
        snapshot = manager.get_snapshot("success")
        assert snapshot and snapshot["state"] == "DONE" and snapshot["tags"] == ["worker-test"]
        options = snapshot["manifest"]["request_options"]
        assert isinstance(options, dict) and options["viewport_width"] == 704
        request = JobCreateRequest.model_validate(options)
        before = manager.get_events("success")
        repeated = await manager.run_queued_capture("success", request, retry=True, cache_key=None)
        assert repeated["state"] == "DONE" and manager.get_events("success") == before
        with pytest.raises(ValueError, match="already been used"):
            await manager.run_queued_capture("success", request, retry=False, cache_key=None)
        with pytest.raises(ValueError, match="options conflict"):
            await manager.run_queued_capture(
                "success",
                request.model_copy(update={"viewport_width": 705}),
                retry=True,
                cache_key=None,
            )
        with pytest.raises(RuntimeError, match="previous capture's allocation"):
            await manager.run_queued_capture("unknown", request, retry=True, cache_key=None)
        with pytest.raises(ValueError, match="cache key disagrees"):
            await manager.run_queued_capture("invalid-key", request, retry=False, cache_key="stale")
        assert store.fetch_queued_run("invalid-key", owner="owner:another") is None
        claim_resource(store, "job:unfinished")
        store.allocate_run(
            job_id="unfinished",
            url=request.url,
            profile_id=request.profile_id,
            started_at=datetime.now(timezone.utc),
        )
        with pytest.raises(RuntimeError, match="unfinished capture"):
            await manager.run_queued_capture("unfinished", request, retry=True, cache_key=None)
        assert "Invoice 7319." in store.read_markdown("success")
        assert store.read_artifacts("success")
        record = store.fetch_run("success")
        assert record and record.owner_key == "owner:worker-test" and record.finished_at
        assert "NAVIGATING" in [
            e.get("snapshot", {}).get("state") for e in manager.get_events("success")
        ]
        await manager.restore_job_history("failure")
        failed = manager.get_snapshot("failure")
        assert (
            failed
            and failed["state"] == "FAILED"
            and failed["error"] == "controlled capture failure"
        )
    finally:
        AUTH_CONTEXT.reset(token)
    foreign = AUTH_CONTEXT.set(AuthContext(2, "other", "key", None, "foreign"))
    try:
        assert manager.get_snapshot("success") is None
        with pytest.raises(ValueError, match="conflicts"):
            await manager.run_queued_capture("success", request, retry=True, cache_key=None)
    finally:
        AUTH_CONTEXT.reset(foreign)
        await store.aclose()
