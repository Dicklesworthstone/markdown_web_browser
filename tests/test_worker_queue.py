"""Exercise Arq's wire contract against an isolated Redis instance."""

import asyncio
from contextlib import closing
import shutil
import socket
import subprocess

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
