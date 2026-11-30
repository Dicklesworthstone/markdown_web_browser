"""Shared execution capacity, without spending Arq attempts while waiting.

The Redis cases use real named queues and controlled worker functions. They
verify admission/lifecycle behavior, not browser rendering or OCR quality.
"""

import asyncio
from dataclasses import replace
from pathlib import Path
import sys
from threading import Event, Lock

from arq import Retry
from arq.constants import in_progress_key_prefix, retry_key_prefix
from arq.jobs import JobStatus
from arq.worker import func
import pytest

from app.queue import (
    JobPriority,
    QueueConfig,
    SharedCaptureWorker,
    capture_writer_lock,
    create_arq_worker,
    process_capture_job,
    run_arq_workers,
    worker_startup,
)
from app.worker_capacity import SharedCaptureCapacity
from tests.test_worker_queue import redis_queue as redis_queue


def test_slots_are_shared_and_live_worker_limits_must_agree(tmp_path):
    database = tmp_path / "runs.db"
    first = SharedCaptureCapacity(database, 2)
    second = SharedCaptureCapacity(database, 2)
    incompatible = SharedCaptureCapacity(database, 1)
    first_slot = first.try_acquire()
    second_slot = second.try_acquire()
    assert first_slot is not None and second_slot is not None
    try:
        assert first.try_acquire() is None
        assert second.try_acquire() is None
        with pytest.raises(ValueError, match="same capture limit"):
            incompatible.try_acquire()
        first_slot.close()
        replacement = second.try_acquire()
        assert replacement is not None
        replacement.close()
        # An idle but live worker still fixes the deployment's shared budget.
        second_slot.close()
        with pytest.raises(ValueError, match="same capture limit"):
            incompatible.try_acquire()
        first.close()
        second.close()
        changed = incompatible.try_acquire()
        assert changed is not None
        with pytest.raises(RuntimeError, match="active jobs"):
            incompatible.close()
        changed.close()
    finally:
        first_slot.close()
        second_slot.close()
        first.close()
        second.close()
        incompatible.close()


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_capacity_is_refused(tmp_path, limit):
    with pytest.raises(ValueError, match="positive integer"):
        SharedCaptureCapacity(tmp_path / "runs.db", limit)


async def test_process_death_releases_slots_without_a_lease_timeout(tmp_path):
    database = tmp_path / "runs.db"
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from app.worker_capacity import SharedCaptureCapacity\n"
        "from pathlib import Path\n"
        "import sys\n"
        "capacity = SharedCaptureCapacity(Path(sys.argv[1]), 2)\n"
        "first = capacity.try_acquire()\n"
        "second = capacity.try_acquire()\n"
        "assert first is not None and second is not None\n"
        "print('ready', flush=True)\n"
        "sys.stdin.read()\n",
        str(database),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        cwd=Path(__file__).resolve().parents[1],
    )
    capacity = SharedCaptureCapacity(database, 2)
    leases = []
    try:
        assert child.stdout is not None
        assert await asyncio.wait_for(child.stdout.readline(), 30) == b"ready\n"
        assert capacity.try_acquire() is None
        slot_path = capacity.directory / "slot-0.lock"
        inode = slot_path.stat().st_ino
        child.kill()
        await asyncio.wait_for(child.wait(), 5)
        for _ in range(2):
            lease = capacity.try_acquire()
            assert lease is not None
            leases.append(lease)
        assert capacity.try_acquire() is None
        assert slot_path.stat().st_ino == inode
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        for lease in leases:
            lease.close()
        capacity.close()


@pytest.mark.parametrize(("max_jobs", "max_browsers"), [(5, 2), (2, 5)])
async def test_parallel_workers_share_a_limit_under_fifty_submissions(
    redis_queue, tmp_path, max_jobs, max_browsers
):
    config = replace(
        redis_queue.config, max_jobs=max_jobs, max_browsers=max_browsers, max_retries=0
    )
    running = 0
    peak = 0
    attempts = {}

    async def probe(ctx, job_id):
        nonlocal running, peak
        attempts[job_id] = ctx["job_try"]
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.02)
            return job_id
        finally:
            running -= 1

    jobs = [
        await redis_queue.enqueue("probe", job_id=f"shared-{index}")
        for index in range(50)
    ]
    workers = [
        create_arq_worker(
            config,
            [func(probe, name="probe")],
            burst=True,
            handle_signals=False,
            poll_delay=0.01,
            capacity_db_path=tmp_path / "runs.db",
        )
        for _ in range(2)
    ]
    try:
        completed = await asyncio.wait_for(
            asyncio.gather(*(worker.run_check() for worker in workers)), 30
        )
        assert sum(completed) == 50
        assert peak == 2 and running == 0
        assert len(attempts) == 50 and set(attempts.values()) == {1}
        for job in jobs:
            assert await job.result(timeout=1) == job.job_id
    finally:
        await asyncio.gather(*(worker.close() for worker in workers))


async def test_waiting_capacity_never_claims_a_job_or_spends_an_attempt(redis_queue, tmp_path):
    database = tmp_path / "runs.db"
    holder = SharedCaptureCapacity(database, 1)
    held = holder.try_acquire()
    assert held is not None
    entered = asyncio.Event()

    async def probe(ctx, job_id):
        entered.set()
        assert ctx["job_try"] == 1
        return job_id

    queued = await redis_queue.enqueue("probe", job_id="capacity-wait")
    worker = create_arq_worker(
        replace(redis_queue.config, max_jobs=1, max_browsers=1, max_retries=0),
        [func(probe, name="probe")],
        burst=True,
        handle_signals=False,
        poll_delay=0.01,
        capacity_db_path=database,
    )
    assert isinstance(worker, SharedCaptureWorker)
    running = asyncio.create_task(worker.run_check())
    try:
        async with asyncio.timeout(5):
            while worker._capacity is None:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        assert not entered.is_set()
        assert await queued.status() == JobStatus.queued
        pool = await redis_queue.get_pool()
        assert await pool.get(retry_key_prefix + queued.job_id) is None
        assert await pool.get(in_progress_key_prefix + queued.job_id) is None
        held.close()
        assert await asyncio.wait_for(running, 10) == 1
        assert entered.is_set()
        assert await queued.result(timeout=1) == "capacity-wait"
    finally:
        held.close()
        await worker.close()
        await asyncio.gather(running, return_exceptions=True)
        holder.close()


async def test_cancelled_admission_drains_and_releases_an_acquired_descriptor(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    original = SharedCaptureCapacity.try_acquire

    def gated_acquire(capacity):
        lease = original(capacity)
        entered.set()
        assert release.wait(5), "slot acquisition barrier was not released"
        return lease

    async def probe(ctx):
        return None

    monkeypatch.setattr(SharedCaptureCapacity, "try_acquire", gated_acquire)
    worker = create_arq_worker(
        QueueConfig(max_jobs=1, max_browsers=1),
        [probe],
        handle_signals=False,
        capacity_db_path=tmp_path / "runs.db",
    )
    assert isinstance(worker, SharedCaptureWorker)
    admission = asyncio.create_task(worker._acquire_capacity())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        admission.cancel()
        await asyncio.sleep(0)
        assert not admission.done()
        admission.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(admission, 5)
        other = SharedCaptureCapacity(tmp_path / "runs.db", 1)
        lease = other.try_acquire()
        assert lease is not None
        lease.close()
        other.close()
    finally:
        release.set()
        await asyncio.gather(admission, return_exceptions=True)
        await worker.close()


async def test_close_during_admission_survives_repeated_cancellation(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    original = SharedCaptureCapacity.try_acquire

    def gated_acquire(capacity):
        lease = original(capacity)
        entered.set()
        assert release.wait(5), "slot acquisition barrier was not released"
        return lease

    async def probe(ctx):
        return None

    monkeypatch.setattr(SharedCaptureCapacity, "try_acquire", gated_acquire)
    database = tmp_path / "runs.db"
    worker = create_arq_worker(
        QueueConfig(max_jobs=1, max_browsers=1),
        [probe],
        handle_signals=False,
        capacity_db_path=database,
    )
    assert isinstance(worker, SharedCaptureWorker)

    async def admit():
        lease = await worker._acquire_capacity()
        if lease is not None:
            lease.close()

    worker.main_task = asyncio.create_task(admit())
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        closing = asyncio.create_task(worker.close())
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 5)
        # A different limit proves idle worker registration also closed.
        replacement = SharedCaptureCapacity(database, 2)
        lease = replacement.try_acquire()
        assert lease is not None
        lease.close()
        replacement.close()
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await worker.close()


@pytest.mark.parametrize("failure", ["job", "health", "shutdown"])
async def test_close_releases_store_pool_and_registration_after_errors(tmp_path, failure):
    closed = []

    async def probe(ctx):
        return None

    class Pool:
        async def delete(self, key):
            if failure == "health":
                raise RuntimeError("broken health key")

        async def aclose(self, **kwargs):
            closed.append("pool")

    async def shutdown(ctx):
        closed.append("store")
        if failure == "shutdown":
            raise RuntimeError("broken store shutdown")

    async def failed_job():
        raise RuntimeError("broken job finalization")

    database = tmp_path / "runs.db"
    worker = create_arq_worker(
        QueueConfig(max_jobs=1, max_browsers=1),
        [probe],
        handle_signals=False,
        capacity_db_path=database,
        on_shutdown=shutdown,
    )
    assert isinstance(worker, SharedCaptureWorker)
    lease = await worker._acquire_capacity()
    assert lease is not None
    lease.close()
    worker._pool = Pool()
    if failure == "job":
        worker.tasks["failed"] = asyncio.create_task(failed_job())
        await asyncio.sleep(0)
    with pytest.raises(ExceptionGroup if failure == "job" else RuntimeError):
        await worker.close()
    assert closed == ["store", "pool"]
    assert worker._pool is None
    replacement = SharedCaptureCapacity(database, 2)
    lease = replacement.try_acquire()
    assert lease is not None
    lease.close()
    replacement.close()


async def test_supervisor_serializes_store_initialization(redis_queue, tmp_path, monkeypatch):
    import app.store as store_module

    entered, release, build_lock = Event(), Event(), Lock()
    all_started = asyncio.Event()
    startup_calls = 0
    built, closed = [], []

    class Store:
        db_path = tmp_path / "runs.db"

        async def aclose(self):
            closed.append(self)

    def build():
        store = Store()
        with build_lock:
            built.append(store)
        entered.set()
        assert release.wait(5), "Store construction barrier was not released"
        return store

    async def startup(ctx):
        nonlocal startup_calls
        startup_calls += 1
        if startup_calls == len(JobPriority):
            all_started.set()
        await worker_startup(ctx)

    monkeypatch.setattr(store_module, "build_store", build)
    supervisor = asyncio.create_task(
        run_arq_workers(redis_queue.config, burst=True, on_startup=startup)
    )
    try:
        await asyncio.wait_for(all_started.wait(), 5)
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.sleep(0.05)
        assert len(built) == 1
        release.set()
        await asyncio.wait_for(supervisor, 5)
        assert len(built) == len(JobPriority)
        assert set(built) == set(closed)
    finally:
        release.set()
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)


async def test_cancelled_startup_drains_store_construction_before_close(
    redis_queue, tmp_path, monkeypatch
):
    import app.store as store_module

    entered, release = Event(), Event()
    closed = asyncio.Event()

    class Store:
        db_path = tmp_path / "runs.db"

        async def aclose(self):
            closed.set()

    def build():
        entered.set()
        assert release.wait(5), "Store construction barrier was not released"
        return Store()

    monkeypatch.setattr(store_module, "build_store", build)
    worker = create_arq_worker(redis_queue.config, handle_signals=False)
    running = asyncio.create_task(worker.async_run())
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        closing = asyncio.create_task(worker.close())
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        assert not closing.done() and not closed.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 5)
        assert closed.is_set()
        assert worker._pool is None
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await worker.close()
        await asyncio.gather(running, return_exceptions=True)


async def test_all_priority_supervisor_drains_every_queue_without_starving_low(redis_queue, tmp_path):
    started = []

    async def probe(ctx, job_id):
        started.append(job_id.split("-", 1)[0])
        await asyncio.sleep(0.04)
        return job_id

    for priority in JobPriority:
        for index in range(4):
            await redis_queue.enqueue(
                "probe", job_id=f"{priority.name}-{index}", priority=priority
            )
    workers = await asyncio.wait_for(
        run_arq_workers(
            replace(redis_queue.config, max_jobs=1, max_browsers=1, max_retries=0),
            [func(probe, name="probe")],
            burst=True,
            poll_delay=0.01,
            capacity_db_path=tmp_path / "runs.db",
        ),
        30,
    )
    assert sum(worker.jobs_complete for worker in workers) == 16
    assert not any(worker.jobs_failed or worker.jobs_retried for worker in workers)
    assert set(started[:4]) == {priority.name for priority in JobPriority}
    assert not any(
        queue["pending"] for queue in (await redis_queue.get_queue_stats())["queues"].values()
    )


async def test_supervisor_cancellation_releases_execution_capacity(redis_queue, tmp_path):
    entered = asyncio.Event()
    finished = asyncio.Event()

    async def probe(ctx, job_id):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    await redis_queue.enqueue("probe", job_id="cancel-supervisor")
    database = tmp_path / "runs.db"
    supervisor = asyncio.create_task(
        run_arq_workers(
            replace(redis_queue.config, max_jobs=1, max_browsers=1),
            [func(probe, name="probe")],
            priorities=[JobPriority.NORMAL],
            poll_delay=0.01,
            capacity_db_path=database,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        supervisor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(supervisor, 5)
        assert finished.is_set()
        capacity = SharedCaptureCapacity(database, 1)
        lease = capacity.try_acquire()
        assert lease is not None
        lease.close()
        capacity.close()
    finally:
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)


async def test_capture_startup_refuses_an_unbounded_arq_factory():
    with pytest.raises(RuntimeError, match="scripts/run_worker.py"):
        await worker_startup({"handles_capture": True})


async def test_cancelled_timeout_write_finishes_before_capture_writer_unlocks(tmp_path, monkeypatch):
    import app.jobs as jobs_module

    entered, release, committed = Event(), Event(), Event()
    job_id = "cancelled-timeout-write"
    database = tmp_path / "runs.db"

    class Store:
        db_path = database

        def has_dispatch(self, job_id):
            return True

        def fail_dispatch_setup(self, **kwargs):
            entered.set()
            assert release.wait(5), "terminal write barrier was not released"
            committed.set()

    class Manager:
        def __init__(self, **kwargs):
            pass

        async def run_queued_capture(self, *args, **kwargs):
            raise TimeoutError

        async def wait_for_webhooks(self):
            pass

        async def shutdown(self):
            pass

        async def flush_events(self):
            pass

    monkeypatch.setattr(jobs_module, "JobManager", Manager)
    task = asyncio.create_task(
        process_capture_job(
            {"capture_store": Store(), "capture_timeout": 1, "job_id": job_id, "job_try": 1},
            job_id,
            "https://example.com/timeout",
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not committed.is_set()
        with pytest.raises(Retry):
            with capture_writer_lock(database, job_id, retry_delay=1):
                pytest.fail("capture writer escaped while its terminal write was running")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert committed.is_set()
        with capture_writer_lock(database, job_id, retry_delay=1):
            pass
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_watchdog_preserves_completion_committed_before_timeout(tmp_path, monkeypatch):
    import app.jobs as jobs_module
    from app.jobs import JobManager, JobState
    from app.queue import JobQueue
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store
    from tests.test_job_dispatch import UndeliveredAbortQueue
    from tests.test_job_manager import _fake_runner
    from typing import cast

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    worker = JobManager(store=store, runner=_fake_runner, job_timeout_seconds=3600)
    request = JobCreateRequest(url="https://example.com/watchdog-completion", reuse_cache=False)
    job_id = (await api.create_job(request))["id"]
    committed, release = Event(), Event()
    watchdog_cycle = asyncio.Event()
    update = store.update_status
    sleep = asyncio.sleep
    watchdog_ticks = 0

    def gated_update(**kwargs):
        effective = update(**kwargs)
        if kwargs["status"] == JobState.DONE:
            # SQLite has committed success, but the runner has not yet received
            # its result or published the terminal snapshot.
            committed.set()
            assert release.wait(5), "completion barrier was not released"
        return effective

    async def accelerated_watchdog_sleep(delay):
        nonlocal watchdog_ticks
        if delay == 60:
            watchdog_ticks += 1
            if watchdog_ticks > 1:
                watchdog_cycle.set()
                await asyncio.Event().wait()
            else:
                await sleep(0)
        else:
            await sleep(delay)

    monkeypatch.setattr(store, "update_status", gated_update)
    attempt = asyncio.create_task(
        worker.run_queued_capture(job_id, request, retry=False, cache_key=None)
    )
    watchdog = None
    try:
        assert await asyncio.to_thread(committed.wait, 3)
        worker._job_timeout_seconds = 1
        worker._capture_started[job_id] = jobs_module.time.monotonic() - 2
        monkeypatch.setattr(jobs_module.asyncio, "sleep", accelerated_watchdog_sleep)
        watchdog = asyncio.create_task(worker._watchdog_loop())
        await asyncio.wait_for(watchdog_cycle.wait(), 3)
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "DONE"
        # Inspect live state before any accessor can reconcile it from storage.
        assert worker._snapshots[job_id]["state"] == "DONE"
        assert worker._snapshots[job_id]["error"] is None
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        await worker.flush_events()
        states = [
            event.get("snapshot", {}).get("state")
            for event in store.read_job_events(job_id, owner=None)
        ]
        assert states[-1] == "DONE" and "FAILED" not in states
    finally:
        release.set()
        if watchdog is not None:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await worker.shutdown()
        await api.shutdown()
        await store.aclose()


def test_worker_launcher_defaults_to_all_priorities(monkeypatch):
    from scripts import run_worker

    calls = []

    async def run_all(config):
        calls.append(config)

    monkeypatch.setattr(sys, "argv", ["run_worker.py"])
    monkeypatch.setattr(run_worker, "_run_all", run_all)
    run_worker.main()
    assert len(calls) == 1 and isinstance(calls[0], QueueConfig)
