"""Exercise Arq's wire contract against an isolated Redis instance."""

import asyncio
from contextlib import closing
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from arq.jobs import JobStatus
from arq.worker import func
import pytest

from app.queue import JobPriority, JobQueue, QueueConfig, create_arq_worker


def _saved_run(store, job_id):
    run = store.fetch_run(job_id)
    assert run is not None
    return run


def _saved_crawl(store, crawl_id, owner):
    from app.crawl_store import CrawlStore

    crawl = CrawlStore(store).get(crawl_id, owner=owner)
    assert crawl is not None
    return crawl


async def test_crawl_delivery_recovers_one_owner_scoped_parent_and_rejects_changed_options(
    tmp_path,
    monkeypatch,
):
    from app import jobs
    from app.auth import current_owner
    from app.crawl_store import CrawlStore
    from app.queue import process_crawl_job
    from app.schemas import CrawlRequest
    from app.store import CaptureAdmissionConflict, StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    owner = "owner:queued-crawl"
    job_id = "one-queued-crawl"
    request = CrawlRequest(
        url="https://example.com/",
        max_pages=2,
        max_depth=1,
        max_concurrency=2,
        domain_allowlist=["example.com"],
        respect_robots_txt=False,
        crawl_delay_ms=0,
        reuse_cache=False,
        priority="high",
        capture_mode="auto",
        ocr_policy="olmOCR-2-7B-1025",
    )
    options = request.model_dump(mode="json")
    calls = []

    async def capture(**kwargs):
        calls.append((kwargs["job_id"], current_owner(), kwargs["request"]))
        return await _fake_runner(**kwargs)

    def links(job_id):
        return [{"href": "/article"}] if _saved_run(store, job_id).url == str(request.url) else []

    monkeypatch.setattr(jobs, "execute_capture_job", capture)
    monkeypatch.setattr(store, "read_links", links)

    async def deliver(*, active_owner=owner, body=options):
        return await asyncio.wait_for(
            process_crawl_job(
                {"job_id": job_id, "job_try": 1, "capture_store": store, "capture_timeout": 30},
                job_id,
                str(request.url),
                request_options=body,
                owner=active_owner,
            ),
            10,
        )

    try:
        first = await deliver()
        repeated = await deliver()
        assert first == repeated
        assert first["crawl_id"] == first["result"]["crawl_id"]
        assert first["result"]["completed"] == 2
        assert len(calls) == 2
        assert {actor for _, actor, _ in calls} == {owner}
        for _, _, child in calls:
            assert child.priority == "high" and child.capture_mode == "auto"
            assert child.ocr_policy == "olmOCR-2-7B-1025" and not child.reuse_cache
        saved = CrawlStore(store).get(first["crawl_id"], owner=owner)
        assert saved is not None
        assert saved.config["max_concurrency"] == 2 and saved.config["crawl_delay_ms"] == 0
        assert saved.config["domain_allowlist"] == ["example.com"]
        with pytest.raises(CaptureAdmissionConflict):
            await deliver(body={**options, "max_pages": 3})
        assert len(calls) == 2
        foreign = await deliver(active_owner="owner:other-queued-crawl")
        assert foreign["crawl_id"] != first["crawl_id"]
        assert len(calls) == 4
        assert CrawlStore(store).get(first["crawl_id"], owner="owner:other-queued-crawl") is None
        with store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one() == 2
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 4
    finally:
        await store.aclose()


async def test_interrupted_crawl_delivery_resumes_the_same_parent_and_child_ids(
    tmp_path, monkeypatch
):
    from app import jobs
    from app.auth import current_owner
    from app.crawl_store import CrawlStore
    from app.queue import process_crawl_job
    from app.store import StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    owner = "owner:interrupted-crawl"
    job_id = "interrupted-queue-crawl"
    url = "https://example.com/"
    options = {
        "url": url,
        "max_pages": 3,
        "max_depth": 1,
        "respect_robots_txt": False,
        "crawl_delay_ms": 0,
        "reuse_cache": False,
    }
    entered = asyncio.Event()
    calls = []
    interrupted = False

    async def capture(**kwargs):
        calls.append((kwargs["url"], kwargs["job_id"], current_owner()))
        if kwargs["url"].endswith("/a") and not interrupted:
            entered.set()
            await asyncio.Future()
        return await _fake_runner(**kwargs)

    def links(active_store, child_id):
        return (
            [{"href": "/a"}, {"href": "/b"}]
            if active_store.fetch_run(child_id).url.endswith("/")
            else []
        )

    monkeypatch.setattr(jobs, "execute_capture_job", capture)
    monkeypatch.setattr(Store, "read_links", links)

    def deliver(active_store, attempt):
        return process_crawl_job(
            {
                "job_id": job_id,
                "job_try": attempt,
                "capture_store": active_store,
                "capture_timeout": 30,
            },
            job_id,
            url,
            request_options=options,
            owner=owner,
        )

    attempt = asyncio.create_task(deliver(store, 1))
    reopened = None
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with store.engine.connect() as connection:
            crawl_id = connection.exec_driver_sql("SELECT crawl_id FROM crawl_runs").scalar_one()
        active_id = calls[-1][1]
        before = CrawlStore(store).snapshot(crawl_id, owner=owner)
        assert before is not None and before["completed"] == 1
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 10)
        paused = _saved_crawl(store, crawl_id, owner)
        assert paused.status == "running" and not paused.cancel_requested
        assert _saved_run(store, active_id).status == "CAPTURING"
        assert store.dispatch_cancel_reason(active_id) is None
        await store.aclose()
        reopened = Store(config)
        interrupted = True
        result = await asyncio.wait_for(deliver(reopened, 2), 10)
        assert result["crawl_id"] == crawl_id
        assert result["result"]["completed"] == 3 and result["result"]["failed"] == 0
        assert [url for url, _, _ in calls] == [
            "https://example.com/",
            "https://example.com/a",
            "https://example.com/a",
            "https://example.com/b",
        ]
        assert calls[1][1] == calls[2][1] == active_id
        assert {actor for _, _, actor in calls} == {owner}
        assert len({child for _, child, _ in calls}) == 3
        with reopened.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one() == 1
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 3
    finally:
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await store.aclose()
        if reopened is not None:
            await reopened.aclose()


async def test_cancelled_crawl_delivery_cannot_restart_or_be_reported_as_success(
    tmp_path, monkeypatch
):
    from app import jobs
    from app.auth import queued_owner
    from app.crawler import CrawlOrchestrator
    from app.queue import process_crawl_job
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    controller = jobs.JobManager(store=store)
    crawler = CrawlOrchestrator(job_manager=controller)
    owner = "owner:cancel-queued-crawl"
    job_id = "cancel-queued-crawl"
    entered = asyncio.Event()
    calls = []

    async def capture(**kwargs):
        calls.append(kwargs["job_id"])
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(jobs, "execute_capture_job", capture)

    def deliver():
        return process_crawl_job(
            {"job_id": job_id, "job_try": 1, "capture_store": store, "capture_timeout": 30},
            job_id,
            "https://example.com/",
            owner=owner,
            request_options={"respect_robots_txt": False, "crawl_delay_ms": 0},
        )

    attempt = asyncio.create_task(deliver())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with store.engine.connect() as connection:
            crawl_id = connection.exec_driver_sql("SELECT crawl_id FROM crawl_runs").scalar_one()
        with queued_owner("owner:foreign"):
            assert not await crawler.cancel_crawl(crawl_id)
        with queued_owner(owner):
            assert await crawler.cancel_crawl(crawl_id)
        with pytest.raises(RuntimeError, match="ended as cancelled"):
            await asyncio.wait_for(attempt, 10)
        with pytest.raises(RuntimeError, match="ended as cancelled"):
            await asyncio.wait_for(deliver(), 10)
        assert len(calls) == 1
        assert _saved_run(store, calls[0]).status == "CANCELLED"
        with store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one() == 1
    finally:
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await crawler.shutdown()
        await controller.shutdown()
        await store.aclose()


async def test_crawl_worker_abort_persists_intent_and_repeated_cancel_drains_children(
    tmp_path,
    monkeypatch,
):
    from app import jobs
    from app.queue import process_crawl_job
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    worker = create_arq_worker(QueueConfig(), handle_signals=False)
    owner = "owner:abort-queued-crawl"
    job_id = "abort-queued-crawl"
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def capture(**kwargs):
        calls.append(kwargs["job_id"])
        entered.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await release.wait()

    monkeypatch.setattr(jobs, "execute_capture_job", capture)
    ctx = {
        **worker.ctx,
        "job_id": job_id,
        "job_try": 1,
        "capture_store": store,
        "capture_timeout": 30,
    }
    assert ctx["_capture_aborting_jobs"] is worker.aborting_tasks

    def deliver():
        return process_crawl_job(
            ctx,
            job_id,
            "https://example.com/",
            owner=owner,
            request_options={"respect_robots_txt": False, "crawl_delay_ms": 0},
        )

    attempt = asyncio.create_task(deliver())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with store.engine.connect() as connection:
            crawl_id = connection.exec_driver_sql("SELECT crawl_id FROM crawl_runs").scalar_one()
        # Arq records an explicit abort before the cancelled job resumes; its
        # ordinary shutdown leaves this shared set empty (the restart test).
        worker.aborting_tasks.add(job_id)
        attempt.cancel()
        await asyncio.wait_for(draining.wait(), 10)
        assert _saved_crawl(store, crawl_id, owner).cancel_requested
        attempt.cancel()
        await asyncio.sleep(0)
        assert not attempt.done()
        assert _saved_run(store, calls[0]).status not in {"DONE", "FAILED", "CANCELLED"}
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 10)
        assert _saved_run(store, calls[0]).status == "CANCELLED"
        with pytest.raises(RuntimeError, match="ended as cancelled"):
            await asyncio.wait_for(deliver(), 10)
        assert len(calls) == 1
    finally:
        release.set()
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await worker.close()
        await store.aclose()


class _AbortRedis:
    """Only the transactions used by real Arq pre-start abort/receipt handling.

    This fixture exercises Arq serialization and control flow, not Redis
    networking, transaction isolation, or lease expiry.
    """

    def __init__(self, job_id, args, kwargs):
        from arq.constants import (
            abort_jobs_ss,
            in_progress_key_prefix,
            job_key_prefix,
            retry_key_prefix,
        )
        from arq.jobs import serialize_job
        from arq.utils import timestamp_ms

        self.values = {
            job_key_prefix + job_id: serialize_job("crawl", args, kwargs, None, timestamp_ms()),
            retry_key_prefix + job_id: 1,
            in_progress_key_prefix + job_id: b"owned-delivery",
        }
        self.sorted_sets = {
            abort_jobs_ss: {job_id: timestamp_ms()},
            "queue:normal": {job_id: timestamp_ms()},
        }
        self.rearmed = 0

    def pipeline(self, *, transaction):
        assert transaction is True
        return _AbortPipeline(self)

    async def zadd(self, key, mapping):
        from arq.constants import abort_jobs_ss

        assert key == abort_jobs_ss
        self.rearmed += 1
        self.sorted_sets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def delete(self, *keys):
        return self.apply("delete", keys, {})

    async def aclose(self, **kwargs):
        pass

    def apply(self, command, args, kwargs):
        key = args[0]
        if command == "get":
            return self.values.get(key)
        if command == "incr":
            self.values[key] = int(self.values.get(key, 0)) + 1
            return self.values[key]
        if command == "expire":
            return key in self.values
        if command == "delete":
            count = sum(key in self.values for key in args)
            for key in args:
                self.values.pop(key, None)
            return count
        if command == "set":
            self.values[key] = args[1]
            return True
        members = self.sorted_sets.setdefault(key, {})
        if command == "zrem":
            count = sum(member in members for member in args[1:])
            for member in args[1:]:
                members.pop(member, None)
            return count
        if command == "zrange":
            assert kwargs == {"start": 0, "end": -1}
            return [member.encode() for member in sorted(members, key=members.__getitem__)]
        if command == "zremrangebyscore":
            selected = [
                member
                for member, score in members.items()
                if kwargs["min"] <= score <= kwargs["max"]
            ]
            for member in selected:
                members.pop(member)
            return len(selected)
        raise AssertionError(f"Unexpected Redis command: {command}")


class _AbortPipeline:
    def __init__(self, pool):
        self.pool = pool
        self.commands = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def __getattr__(self, name):
        assert name in {
            "get",
            "incr",
            "expire",
            "delete",
            "set",
            "zrem",
            "zrange",
            "zremrangebyscore",
        }

        def queue(*args, **kwargs):
            self.commands.append((name, args, kwargs))
            return self

        return queue

    async def execute(self):
        return [self.pool.apply(*command) for command in self.commands]


def _abort_worker(store, job_id, args, kwargs):
    worker = create_arq_worker(
        QueueConfig(job_timeout=30),
        handle_signals=False,
        on_shutdown=None,
        ctx={"capture_store": store},
    )
    pool = _AbortRedis(job_id, args, kwargs)
    worker._pool = cast(Any, pool)
    return worker, pool


def _assert_abort_receipt(pool, job_id):
    from arq.constants import (
        abort_jobs_ss,
        in_progress_key_prefix,
        job_key_prefix,
        result_key_prefix,
        retry_key_prefix,
    )
    from arq.jobs import deserialize_result

    result = deserialize_result(pool.values[result_key_prefix + job_id])
    assert result.job_id == job_id and result.function == "crawl" and result.success is False
    assert isinstance(result.result, asyncio.CancelledError)
    assert all(
        prefix + job_id not in pool.values
        for prefix in (
            job_key_prefix,
            retry_key_prefix,
            in_progress_key_prefix,
        )
    )
    assert job_id not in pool.sorted_sets[abort_jobs_ss]
    assert job_id not in pool.sorted_sets["queue:normal"]


@pytest.fixture
async def paused_queued_crawl(tmp_path, monkeypatch):
    from app import jobs
    from app.queue import process_crawl_job
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    owner, job_id = "owner:prestart-abort", "prestart-abort"
    args = (job_id, "https://example.com/", 1, ["example.com"])
    kwargs = {
        "owner": owner,
        "max_pages": 2,
        "request_options": {
            "respect_robots_txt": False,
            "crawl_delay_ms": 0,
            "reuse_cache": False,
        },
    }
    entered = asyncio.Event()
    calls = []

    async def capture(**values):
        calls.append(values["job_id"])
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(jobs, "execute_capture_job", capture)
    ctx = {"job_id": job_id, "capture_store": store, "capture_timeout": 30}
    task = asyncio.create_task(process_crawl_job(ctx, *args, **kwargs))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with store.engine.connect() as connection:
            crawl_id = connection.exec_driver_sql("SELECT crawl_id FROM crawl_runs").scalar_one()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert not _saved_crawl(store, crawl_id, owner).cancel_requested
        yield store, crawl_id, args, kwargs, calls, ctx
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await store.aclose()


async def test_prestart_abort_cancels_paused_crawl_before_acknowledging(paused_queued_crawl):
    from app.queue import process_crawl_job

    store, crawl_id, args, kwargs, calls, ctx = paused_queued_crawl
    worker, pool = _abort_worker(store, args[0], args, kwargs)
    try:
        await asyncio.wait_for(worker.run_job(args[0], 1), 10)
        assert pool.rearmed == 1 and worker.job_tasks == {}
        assert _saved_crawl(store, crawl_id, kwargs["owner"]).cancel_requested
        assert _saved_run(store, calls[0]).status == "CANCELLED"
        _assert_abort_receipt(pool, args[0])
        with pytest.raises(RuntimeError, match="ended as cancelled"):
            await asyncio.wait_for(process_crawl_job(ctx, *args, **kwargs), 10)
        assert len(calls) == 1
    finally:
        await worker.close()


@pytest.mark.parametrize("changed", ["owner", "request", "job_id"])
async def test_prestart_abort_cannot_cancel_a_different_admission(paused_queued_crawl, changed):
    from arq.constants import abort_jobs_ss, job_key_prefix, result_key_prefix
    from app.store import CaptureAdmissionConflict

    store, crawl_id, args, kwargs, calls, _ = paused_queued_crawl
    body = {**kwargs}
    delivered_args = args
    if changed == "owner":
        body["owner"] = "owner:other-prestart-abort"
    elif changed == "request":
        body["max_pages"] = 3
    else:
        delivered_args = ("different-job", *args[1:])
    worker, pool = _abort_worker(store, args[0], delivered_args, body)
    try:
        if changed == "owner":
            await asyncio.wait_for(worker.run_job(args[0], 1), 10)
            _assert_abort_receipt(pool, args[0])
        else:
            expected = CaptureAdmissionConflict if changed == "request" else ValueError
            with pytest.raises(expected):
                await asyncio.wait_for(worker.run_job(args[0], 1), 10)
            assert args[0] in pool.sorted_sets[abort_jobs_ss]
            assert job_key_prefix + args[0] in pool.values
            assert result_key_prefix + args[0] not in pool.values
        parent = _saved_crawl(store, crawl_id, kwargs["owner"])
        assert parent.status == "running" and not parent.cancel_requested
        assert _saved_run(store, calls[0]).status == "CAPTURING" and len(calls) == 1
        with store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one() == 1
    finally:
        await worker.close()


async def test_prestart_abort_retains_intent_when_cancellation_write_fails(
    paused_queued_crawl, monkeypatch
):
    from arq.constants import abort_jobs_ss, job_key_prefix, result_key_prefix
    from app.crawl_store import CrawlStore

    store, crawl_id, args, kwargs, calls, _ = paused_queued_crawl
    worker, pool = _abort_worker(store, args[0], args, kwargs)
    request_cancel = CrawlStore.request_cancel

    def unavailable(self, *values, **options):
        assert args[0] in pool.sorted_sets[abort_jobs_ss]
        raise OSError("cancellation storage temporarily unavailable")

    monkeypatch.setattr(CrawlStore, "request_cancel", unavailable)
    try:
        with pytest.raises(OSError, match="temporarily unavailable"):
            await asyncio.wait_for(worker.run_job(args[0], 1), 10)
        assert not _saved_crawl(store, crawl_id, kwargs["owner"]).cancel_requested
        assert job_key_prefix + args[0] in pool.values
        assert result_key_prefix + args[0] not in pool.values
        # The real Arq poller must not consume the re-armed marker: a skipped
        # function has no entry in job_tasks even while its receipt is pending.
        await worker._cancel_aborted_jobs()
        assert args[0] in pool.sorted_sets[abort_jobs_ss]
        monkeypatch.setattr(CrawlStore, "request_cancel", request_cancel)
        await asyncio.wait_for(worker.run_job(args[0], 1), 10)
        assert pool.rearmed == 2
        assert _saved_crawl(store, crawl_id, kwargs["owner"]).cancel_requested
        assert _saved_run(store, calls[0]).status == "CANCELLED" and len(calls) == 1
        _assert_abort_receipt(pool, args[0])
    finally:
        await worker.close()


async def test_prestart_abort_with_no_admission_creates_no_work(tmp_path):
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    args = ("never-started-crawl", "https://example.com/")
    worker, pool = _abort_worker(store, args[0], args, {"owner": "owner:never-started"})
    try:
        await asyncio.wait_for(worker.run_job(args[0], 1), 10)
        _assert_abort_receipt(pool, args[0])
        with store.engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM capture_admission_receipts"
                ).scalar_one()
                == 0
            )
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 0
    finally:
        await worker.close()
        await store.aclose()


async def test_prestart_abort_preserves_an_already_completed_crawl(
    paused_queued_crawl, monkeypatch
):
    from app import jobs
    from app.queue import process_crawl_job
    from tests.test_job_manager import _fake_runner

    store, crawl_id, args, kwargs, calls, ctx = paused_queued_crawl
    monkeypatch.setattr(jobs, "execute_capture_job", _fake_runner)
    monkeypatch.setattr(store, "read_links", lambda child_id: [])
    completed = await asyncio.wait_for(process_crawl_job(ctx, *args, **kwargs), 10)
    assert completed["result"]["status"] == "completed"
    worker, pool = _abort_worker(store, args[0], args, kwargs)
    try:
        await asyncio.wait_for(worker.run_job(args[0], 1), 10)
        parent = _saved_crawl(store, crawl_id, kwargs["owner"])
        assert parent.status == "completed" and not parent.cancel_requested
        assert _saved_run(store, calls[0]).status == "DONE"
        _assert_abort_receipt(pool, args[0])
    finally:
        await worker.close()


async def test_redis_worker_refuses_a_capture_reserved_for_local_execution(tmp_path, monkeypatch):
    from app import jobs
    from app.auth import queued_owner
    from app.queue import process_capture_job
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    owner = "owner:local-capture"
    job_id = "local-only-capture"
    request = JobCreateRequest(url="https://example.com/local", reuse_cache=False)
    options = request.model_dump(mode="json")
    called = []

    async def must_not_capture(**kwargs):
        called.append(kwargs["job_id"])
        raise AssertionError("Redis must not execute a locally owned capture")

    monkeypatch.setattr(jobs, "execute_capture_job", must_not_capture)
    with queued_owner(owner):
        store.reserve_dispatch(
            job_id=job_id,
            owner=owner,
            request=options,
            cache_key="local-config",
            snapshot={"id": job_id, "url": request.url, "state": "QUEUED"},
            limit=4,
            backend="local",
        )
    before = store.read_job_events(job_id, owner=owner)
    try:
        with pytest.raises(ValueError, match="admission"):
            await process_capture_job(
                {"job_id": job_id, "job_try": 1, "capture_store": store, "capture_timeout": 30},
                job_id,
                request.url,
                request_options=options,
                owner=owner,
            )
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "QUEUED"
        assert called == []
        assert store.fetch_dispatch(job_id, owner=owner) == (options, "local-config")
        assert store.read_job_events(job_id, owner=owner) == before
    finally:
        await store.aclose()


async def test_direct_worker_keeps_its_writer_while_remote_cancellation_drains(
    tmp_path, monkeypatch
):
    from arq import Retry
    from app import jobs
    from app.queue import process_capture_job
    from app.store import StorageConfig, Store

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(config), Store(config)
    reader = jobs.JobManager(store=peer)
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    job_id = "direct-worker-cancel"
    url = "https://example.com/direct"

    async def runner(**kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await release.wait()

    monkeypatch.setattr(jobs, "execute_capture_job", runner)

    def deliver():
        return process_capture_job(
            {"job_id": job_id, "job_try": 1, "capture_store": store, "capture_timeout": 30},
            job_id,
            url,
            request_options={"url": url, "reuse_cache": False},
        )

    attempt = asyncio.create_task(deliver())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await reader.cancel_job(job_id, reason="stop direct capture")
        await asyncio.wait_for(draining.wait(), 5)
        with pytest.raises(Retry):
            await deliver()
        run = peer.fetch_run(job_id)
        assert run is not None and run.finished_at is None
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 5)
        run = peer.fetch_run(job_id)
        assert run is not None and run.status == "CANCELLED"
        events = peer.read_job_events(job_id, owner=None)
        assert events[-1]["snapshot"]["error"] == "stop direct capture"
    finally:
        release.set()
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await reader.shutdown()
        await peer.aclose()
        await store.aclose()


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


@pytest.mark.parametrize("keep_result", [0, 60])
async def test_worker_rebuilds_expired_delivery_from_reserved_request(
    redis_queue, tmp_path, monkeypatch, keep_result
):
    from dataclasses import replace

    from arq.constants import job_key_prefix, retry_key_prefix
    from app import jobs, store as storage
    from app.auth import current_owner, queued_owner
    from app.schemas import JobCreateRequest
    from tests.test_job_manager import _fake_runner

    config = storage.StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = storage.Store(config)
    api = jobs.JobManager(store=store, dispatch_queue=redis_queue)
    owner = "owner:delivery-expiry"
    options = JobCreateRequest(
        url="https://example.com/expired",
        viewport_width=704,
        tags=["preserved"],
        reuse_cache=False,
        priority="high",
    )
    with queued_owner(owner):
        good = (await api.create_job(options))["id"]
        cancelled = (await api.create_job(options))["id"]
        exhausted = (await api.create_job(options))["id"]
    # The API may be offline for the entire recovery. Preserve pending
    # requests, including a cancellation never received by Redis.
    await api.shutdown()
    assert store.request_dispatch_cancel(job_id=cancelled, owner=owner, reason="stop while offline")
    pool = await redis_queue.get_pool()
    for job_id in (good, cancelled):
        await pool.pexpire(job_key_prefix + job_id, 1)
    async with asyncio.timeout(5):
        while await pool.exists(job_key_prefix + good, job_key_prefix + cancelled):
            await asyncio.sleep(0.01)
    assert await redis_queue.get_job_status(good) == JobStatus.queued
    await pool.setex(retry_key_prefix + exhausted, 60, 100)
    calls = []

    async def capture(**kwargs):
        calls.append((kwargs["job_id"], current_owner(), kwargs["request"].model_dump(mode="json")))
        return await _fake_runner(**kwargs)

    monkeypatch.setattr(jobs, "execute_capture_job", capture)
    monkeypatch.setattr(storage, "build_store", lambda: storage.Store(config))
    worker = create_arq_worker(
        replace(redis_queue.config, keep_result=keep_result),
        handle_signals=False,
        poll_delay=0.02,
        priority=JobPriority.HIGH,
        capacity_db_path=store.db_path,
    )
    service = asyncio.create_task(worker.async_run())
    try:
        async with asyncio.timeout(10):
            while worker.jobs_complete < 1 or await pool.zcard(worker.queue_name):
                if service.done():
                    await service
                await asyncio.sleep(0.03)
        assert calls == [(good, owner, options.model_dump(mode="json"))]
        for job_id, state in ((good, "DONE"), (cancelled, "CANCELLED"), (exhausted, "FAILED")):
            run = store.fetch_run(job_id)
            assert run is not None and run.status == state
        assert [
            event.get("snapshot", {}).get("state")
            for event in store.read_job_events(good, owner=owner)
        ].count("DONE") == 1
        failure = store.read_job_events(exhausted, owner=owner)[-1]["snapshot"]
        assert failure["state"] == "FAILED" and "rejected" in failure["error"]
        if keep_result:
            receipt = await redis_queue.get_job_result(good)
            assert receipt["status"] == "success" and receipt["job_id"] == good
        else:
            assert await redis_queue.get_job_status(good) is None
    finally:
        await worker.close()
        await asyncio.gather(service, return_exceptions=True)
        await store.aclose()


async def test_worker_health_requires_a_consumer_for_each_selected_queue(redis_queue, tmp_path):
    from scripts.run_worker import _check_queues

    async def probe(ctx):
        pass

    priorities = list(JobPriority)
    config = redis_queue.config
    assert await _check_queues(config, priorities) == 1
    workers = []
    tasks = []
    try:
        for priority in priorities:
            worker = create_arq_worker(
                config,
                [probe],
                priority=priority,
                handle_signals=False,
                capacity_db_path=tmp_path / "runs.db",
                poll_delay=0.02,
            )
            workers.append(worker)
            tasks.append(asyncio.create_task(worker.async_run()))
            async with asyncio.timeout(5):
                while await _check_queues(config, [priority]):
                    await asyncio.sleep(0.02)
            expected = 0 if len(workers) == len(priorities) else 1
            assert await _check_queues(config, priorities) == expected
    finally:
        for worker in workers:
            await worker.close()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert await _check_queues(config, priorities) == 1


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


async def _run_fixture_worker(port: int, root: Path, max_jobs: int = 1, boundary: str = "capture"):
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
        if config.url.endswith("/interrupted"):
            # A native browser operation can keep its writer fence while a
            # cancellation is draining. The test kills this worker process.
            import threading

            await jobs._await_thread_write(threading.Event().wait, timeout=60)
        result.manifest.profile_id = config.profile_id
        result.manifest.viewport_width = config.viewport_width
        return result

    async def ocr(**kwargs):
        assert kwargs["request"].semantic_post_enabled
        return "# Worker fixture\n\nInvoice 7319.", 1, 1, []

    worker = create_arq_worker(
        QueueConfig(redis_host="127.0.0.1", redis_port=port, max_jobs=max_jobs),
        burst=True,
        handle_signals=False,
        poll_delay=0.02,
    )
    if boundary == "claim":

        async def pause_claim(job_id, score):
            (root / "at-boundary").write_text("claimed")
            await asyncio.Event().wait()

        worker.run_job = pause_claim

    # Hold the actual receipt below the transport wrapper, then cancel Arq's
    # waiter to exercise its shielded result-write path.
    from arq.worker import Worker

    finish = Worker.finish_job

    async def receipt(self, job_id, *args, **kwargs):
        if boundary == "receipt":
            worker.tasks[job_id].cancel()
            (root / "at-boundary").write_text("receipt")
            await asyncio.Event().wait()
        await finish(self, job_id, *args, **kwargs)

    with (
        patch.object(Worker, "finish_job", receipt),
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


async def test_registered_worker_delivers_persisted_signed_callback_before_exit(
    redis_queue, tmp_path, monkeypatch
):
    from dataclasses import replace
    import hashlib
    import hmac
    import json

    from app import jobs
    from app.auth import AUTH_CONTEXT, AuthContext
    from app.jobs import JobManager
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    secret = "controlled-worker-webhook-signing-secret"
    monkeypatch.setenv("WEBHOOK_SECRET", secret)
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setenv("NETWORK_PRIVATE_CIDRS", "127.0.0.1/32")
    monkeypatch.setenv("NETWORK_TRUSTED_OWNERS", "owner:worker-test")
    monkeypatch.setenv("NETWORK_TRUST_LOCAL_OPERATOR", "false")
    monkeypatch.setattr(
        jobs,
        "global_settings",
        replace(
            jobs.global_settings,
            webhook_secret=secret,
            REQUIRE_API_KEY=True,
            NETWORK_PRIVATE_CIDRS=("127.0.0.1/32",),
            NETWORK_TRUSTED_OWNERS=("owner:worker-test",),
            NETWORK_TRUST_LOCAL_OPERATOR=False,
        ),
    )
    received = asyncio.get_running_loop().create_future()
    allow_response = asyncio.Event()
    response_sent = asyncio.Event()
    handler_finished = asyncio.Event()

    async def receive(reader, writer):
        try:
            async with asyncio.timeout(10):
                head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
                lines = head.split("\r\n")
                headers = dict(line.split(":", 1) for line in lines[1:] if line)
                headers = {name.lower(): value.strip() for name, value in headers.items()}
                body = await reader.readexactly(int(headers["content-length"]))
                received.set_result((lines[0], headers, body, reader))
                # Keep the HTTP request pending after the receiver has its body.
                # A worker that cancels callbacks during shutdown cannot pass.
                await allow_response.wait()
                writer.write(
                    b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                response_sent.set()
        except Exception as exc:
            if not received.done():
                received.set_exception(exc)
            raise
        finally:
            writer.close()
            await writer.wait_closed()
            handler_finished.set()

    server = await asyncio.start_server(receive, "127.0.0.1", 0)
    callback_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/terminal"
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    api = JobManager(store=store, dispatch_queue=redis_queue)
    child = None
    try:
        token = AUTH_CONTEXT.set(AuthContext(1, "test", "key", None, "worker-test"))
        try:
            snapshot = await api.create_job(
                JobCreateRequest(
                    url="https://example.com/worker-test",
                    profile_id="reading",
                    viewport_width=704,
                    semantic_post_enabled=True,
                    reuse_cache=False,
                )
            )
            job_id = snapshot["id"]
            api.register_webhook(job_id, url=callback_url, events=["DONE"])
            await api.flush_events()
            assert len(store.list_webhooks(job_id)) == 1 and not api._tasks
            record = store.fetch_run(job_id)
            assert record is not None and record.owner_key == "owner:worker-test"
        finally:
            AUTH_CONTEXT.reset(token)
        # The worker must recover the subscription from its own Store/process.
        await store.aclose()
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
        exited = asyncio.create_task(child.wait())
        done, _ = await asyncio.wait(
            [received, exited], timeout=90, return_when=asyncio.FIRST_COMPLETED
        )
        assert received in done, "Registered worker exited without delivering its callback"
        request, headers, body, reader = received.result()
        assert request == "POST /terminal HTTP/1.1"
        assert headers["content-type"] == "application/json"
        assert "authorization" not in headers and "x-api-key" not in headers
        assert hmac.compare_digest(
            headers["x-mdwb-signature"],
            "v1=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        )
        payload = json.loads(body)
        assert payload["job_id"] == job_id and payload["state"] == "DONE"
        assert payload["snapshot"]["id"] == job_id
        done, _ = await asyncio.wait([exited], timeout=0.15)
        assert not done and not reader.at_eof(), "Worker abandoned the pending HTTP delivery"
        allow_response.set()
        assert await asyncio.wait_for(exited, 30) == 0
        assert response_sent.is_set()
        result = await redis_queue.get_job_result(job_id)
        assert result["job_id"] == job_id and result["status"] == "success"
    finally:
        allow_response.set()
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()
        server.close()
        await server.wait_closed()
        if received.done() and not received.cancelled() and received.exception() is None:
            await asyncio.wait_for(handler_finished.wait(), 5)
        await store.aclose()


async def test_public_priority_routes_survive_receipt_replay_and_redis_recovery(
    redis_queue,
    tmp_path,
    monkeypatch,
):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    import httpx
    from arq.constants import job_key_prefix
    from app import main as api
    from app.auth import create_api_key
    from app.crawler import CrawlOrchestrator
    from app.crawl_store import CrawlStore
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(
        store=store, dispatch_queue=redis_queue, max_active_jobs=4, max_waiting_jobs=60
    )
    crawler = CrawlOrchestrator(job_manager=manager)
    owner = "owner:priority-test"
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "_crawler", crawler)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    with store.session() as session:
        key, _ = create_api_key(
            session, name="priority-test", owner="priority-test", rate_limit=1000
        )
    pool = await redis_queue.get_pool()

    async def assert_priority(job_id, priority):
        saved = store.fetch_dispatch(job_id, owner=owner)
        assert saved is not None and saved[0].get("priority", "normal") == priority
        async with asyncio.timeout(5):
            while await pool.zscore(f"queue:{priority}", job_id) is None:
                await asyncio.sleep(0.02)
        for candidate in ("critical", "high", "normal", "low"):
            assert (await pool.zscore(f"queue:{candidate}", job_id) is not None) == (
                candidate == priority
            )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://test",
            headers={api.settings.API_KEY_HEADER: key},
        ) as client:
            jobs = {}
            for priority in ("critical", "high", "normal", "low"):
                payload = {
                    "url": f"https://example.com/{priority}",
                    "priority": priority,
                    "reuse_cache": False,
                }
                headers = {"Idempotency-Key": f"priority-{priority}"}
                response = await client.post("/jobs", json=payload, headers=headers)
                assert response.status_code == 202, response.text
                job_id = response.json()["id"]
                jobs[priority] = job_id
                await assert_priority(job_id, priority)
                repeated = await client.post("/jobs", json=payload, headers=headers)
                assert repeated.status_code == 202 and repeated.json()["id"] == job_id
                changed = await client.post(
                    "/jobs",
                    json={**payload, "priority": "low" if priority != "low" else "high"},
                    headers=headers,
                )
                assert changed.status_code == 409
                if priority == "normal":
                    payload.pop("priority")
                    legacy = await client.post("/jobs", json=payload, headers=headers)
                    assert legacy.status_code == 202 and legacy.json()["id"] == job_id

            # Rebuild a lost delivery and a request accepted during a transport outage.
            await pool.delete(job_key_prefix + jobs["high"])
            await pool.zrem("queue:high", jobs["high"])
            with patch.object(
                redis_queue, "enqueue", AsyncMock(side_effect=ConnectionError("offline"))
            ):
                offline = await client.post(
                    "/jobs",
                    json={
                        "url": "https://example.com/offline",
                        "priority": "low",
                        "reuse_cache": False,
                    },
                )
                assert offline.status_code == 202, offline.text
            await manager.recover_dispatches()
            await assert_priority(jobs["high"], "high")
            await assert_priority(offline.json()["id"], "low")

            for keyed, priority in ((False, "critical"), (True, "low")):
                payload = {
                    "urls": [f"https://example.com/batch-{keyed}-{n}" for n in range(2)],
                    "priority": priority,
                    "reuse_cache": False,
                }
                response = await client.post(
                    "/jobs/batch",
                    json=payload,
                    headers={"Idempotency-Key": "priority-batch"} if keyed else {},
                )
                assert response.status_code == 202, response.text
                batch = response.json()
                if keyed:
                    async with asyncio.timeout(5):
                        while any(item["admission_status"] == "pending" for item in batch["items"]):
                            await asyncio.sleep(0.02)
                            response = await client.get(f"/batches/{batch['batch_id']}")
                            assert response.status_code == 200, response.text
                            batch = response.json()
                for item in batch["items"]:
                    await assert_priority(item["job_id"], priority)

            for priority in ("normal", "high"):
                payload = {
                    "url": f"https://example.com/crawl-{priority}",
                    "max_depth": 0,
                    "max_pages": 1,
                    "respect_robots_txt": False,
                    "crawl_delay_ms": 0,
                    "reuse_cache": False,
                    "priority": priority,
                }
                headers = {"Idempotency-Key": f"priority-crawl-{priority}"}
                response = await client.post("/jobs/crawl", json=payload, headers=headers)
                assert response.status_code == 202, response.text
                crawl_id = response.json()["crawl_id"]
                repeated = await client.post("/jobs/crawl", json=payload, headers=headers)
                assert repeated.status_code == 202 and repeated.json()["crawl_id"] == crawl_id
                changed = await client.post(
                    "/jobs/crawl", json={**payload, "priority": "low"}, headers=headers
                )
                assert changed.status_code == 409
                saved = CrawlStore(store).get(crawl_id, owner=owner)
                assert saved is not None and saved.options.get("priority", "normal") == priority
                async with asyncio.timeout(5):
                    while True:
                        response = await client.get(f"/crawl/{crawl_id}")
                        assert response.status_code == 200, response.text
                        children = [
                            row["job_id"] for row in response.json()["results"] if row.get("job_id")
                        ]
                        if children and store.fetch_dispatch(children[0], owner=owner) is not None:
                            break
                        await asyncio.sleep(0.02)
                await assert_priority(children[0], priority)

            # A queued source has no manifest yet. Its durable request is sufficient.
            source = jobs["high"]
            for operation in ("rerun", "replay"):
                for override in (None, "normal"):
                    response = await client.post(
                        f"/jobs/{source}/{operation}",
                        params={"priority": override} if operation == "rerun" and override else {},
                        json={"priority": override} if operation == "replay" and override else {},
                    )
                    assert response.status_code == 202, response.text
                    await assert_priority(response.json()["new_job_id"], override or "high")
            manifest = {
                "url": "https://example.com/manifest",
                "request_options": {
                    "url": "https://example.com/manifest",
                    "priority": "critical",
                    "reuse_cache": False,
                },
            }
            for override in (None, "normal"):
                body = {"manifest": manifest, **({"priority": override} if override else {})}
                response = await client.post("/replay", json=body)
                assert response.status_code == 202, response.text
                await assert_priority(response.json()["id"], override or "critical")
                events = store.read_job_events(response.json()["id"], owner=owner)
                assert events[-1]["event"] == "replay_request"
                assert store.read_job_events(response.json()["id"], owner=None) == []
            rejected = await client.post(
                "/jobs", json={"url": "https://example.com/bad", "priority": "urgent"}
            )
            assert rejected.status_code == 422
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_api_redis_dispatch_recovers_admission_and_enforces_shared_capacity(
    redis_queue, tmp_path, monkeypatch
):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    import httpx
    from app import main as api
    from app.auth import create_api_key
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    with store.session() as session:
        key, _ = create_api_key(session, name="owner", owner="worker-test")
        foreign, _ = create_api_key(session, name="foreign", owner="other")

    def manager(store):
        return JobManager(
            store=store, dispatch_queue=redis_queue, max_active_jobs=1, max_waiting_jobs=1
        )

    first = manager(store)
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "JOB_MANAGER", first)
    headers = {api.settings.API_KEY_HEADER: key}
    payload = {
        "url": "https://example.com/worker-test",
        "profile_id": "reading",
        "viewport_width": 704,
        "semantic_post_enabled": True,
        "tags": ["worker-test"],
        "reuse_cache": False,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app), base_url="http://test"
    ) as client:
        with patch.object(
            redis_queue, "enqueue", AsyncMock(side_effect=ConnectionError("offline"))
        ):
            response = await client.post("/jobs", headers=headers, json=payload)
            assert response.status_code == 202 and response.json()["state"] == "QUEUED", (
                response.text
            )
        job_id = response.json()["id"]
        assert not first._tasks
        second_store = Store(config)
        second = manager(second_store)
        monkeypatch.setattr(api, "store", second_store)
        monkeypatch.setattr(api, "JOB_MANAGER", second)
        cold = await client.get(f"/jobs/{job_id}", headers=headers)
        assert cold.status_code == 200 and cold.json()["state"] == "QUEUED"
        assert (
            await client.get(f"/jobs/{job_id}", headers={api.settings.API_KEY_HEADER: foreign})
        ).status_code == 404
        cancel_id = (await client.post("/jobs", headers=headers, json=payload)).json()["id"]
        overflow = await client.post("/jobs", headers=headers, json=payload)
        assert overflow.status_code == 503 and overflow.headers["Retry-After"] == "1"
        cancelled = await client.post(f"/jobs/{cancel_id}/cancel", headers=headers)
        assert cancelled.status_code == 200 and cancelled.json()["state"] == "CANCELLED"
        await second.recover_dispatches()
        await second.recover_dispatches()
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
            assert await asyncio.wait_for(child.wait(), 60) == 0
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        done = await client.get(f"/jobs/{job_id}", headers=headers)
        assert done.status_code == 200 and done.json()["state"] == "DONE", done.text
        assert "Invoice 7319." in second_store.read_markdown(job_id)
        cancelled_run = second_store.fetch_run(cancel_id)
        assert cancelled_run is not None and cancelled_run.status == "CANCELLED"
        events = second_store.read_job_events(job_id, owner="owner:worker-test")
        states = [e.get("snapshot", {}).get("state") for e in events]
        assert states[0] == "QUEUED" and states.count("DONE") == 1
    await second_store.aclose()
    await store.aclose()


@pytest.mark.parametrize("case", ["legacy", "different-attempt", "normal-exit"])
async def test_live_transport_receipts_are_not_reclaimed_with_a_free_writer(
    redis_queue, tmp_path, case
):
    from arq.constants import in_progress_key_prefix
    from app.jobs import JobManager
    from app.queue import capture_writer_lock
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, dispatch_queue=redis_queue)
    request = JobCreateRequest(url="https://example.com/claim", reuse_cache=False)
    job_id = (await manager.create_job(request))["id"]
    pool = await redis_queue.get_pool()
    old = b"mdwb-attempt:" + b"a" * 32
    current = b"mdwb-attempt:" + b"b" * 32 if case == "different-attempt" else old
    if case == "legacy":
        current = b"1"
    peer = create_arq_worker(redis_queue.config, redis_pool=pool, handle_signals=False)
    peer.ctx["capture_store"] = store
    try:
        with capture_writer_lock(store.db_path, job_id, retry_delay=1) as writer:
            if case == "normal-exit":
                # The capture returned, but Arq still owns its final receipt.
                writer.write(old)
                writer.seek(0)
                writer.truncate()
            else:
                writer.write(old)
        key = in_progress_key_prefix + job_id
        await pool.setex(key, 3600, current)
        await peer._start_capture_attempt(job_id)
        assert await pool.get(key) == current
        assert not peer.tasks
        assert _saved_run(store, job_id).status == "QUEUED"
    finally:
        await peer.close()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    ("boundary", "retries"),
    [
        ("capture", 0),
        ("capture", 1),
        ("claim", 0),
        ("claim", 1),
        ("receipt", 0),
        ("receipt", 1),
        ("receipt-repeat", 0),
    ],
)
async def test_replacement_recovers_only_a_dead_capture_attempt(
    redis_queue, tmp_path, monkeypatch, boundary, retries
):
    from dataclasses import replace
    from datetime import datetime, timezone

    from arq.constants import in_progress_key_prefix, retry_key_prefix
    from app import jobs, store as storage
    from app.auth import queued_owner, current_owner
    from app.schemas import JobCreateRequest
    from tests.test_job_manager import _fake_runner

    config = storage.StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = storage.Store(config)
    manager = jobs.JobManager(store=store, dispatch_queue=redis_queue)
    owner = "owner:worker-test"
    repeat_receipt = boundary == "receipt-repeat"
    if repeat_receipt:
        boundary = "receipt"
    url = (
        "https://example.com/worker-test"
        if boundary == "receipt"
        else "https://example.com/interrupted"
    )
    request = JobCreateRequest(
        url=url,
        profile_id="reading",
        viewport_width=704,
        semantic_post_enabled=True,
        reuse_cache=False,
    )
    with queued_owner(owner):
        job_id = (await manager.create_job(request))["id"]
    await manager.shutdown()
    pool = await redis_queue.get_pool()
    key = in_progress_key_prefix + job_id
    calls = []
    fixture = storage.Store(
        storage.StorageConfig(tmp_path / "replacement-input", tmp_path / "replacement.db")
    )
    try:
        fixture.allocate_run(
            job_id="source", url=request.url, started_at=datetime.now(timezone.utc)
        )
        screenshot, _ = await _fake_runner(job_id="source", url=request.url, store=fixture)
    finally:
        await fixture.aclose()

    async def capture(settings):
        calls.append((settings.url, current_owner()))
        screenshot.manifest.viewport_width = settings.viewport_width
        screenshot.manifest.profile_id = settings.profile_id
        return screenshot

    async def ocr(**kwargs):
        return "# Recovered\n\nInvoice 7319.", 1, 1, []

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    monkeypatch.setattr(jobs, "_run_ocr_pipeline", ocr)
    monkeypatch.setattr(storage, "build_store", lambda: storage.Store(config))
    peer = create_arq_worker(
        replace(redis_queue.config, max_jobs=2, max_retries=retries),
        handle_signals=False,
        burst=True,
        poll_delay=0.02,
    )
    receipt_writes = 0
    if repeat_receipt:
        from arq.worker import Worker

        finish = Worker.finish_job

        async def lose_first_receipt(worker, *args, **kwargs):
            nonlocal receipt_writes
            receipt_writes += 1
            if receipt_writes == 1:
                # A process death before this write leaves the claim in Redis.
                return
            await finish(worker, *args, **kwargs)

        monkeypatch.setattr(Worker, "finish_job", lose_first_receipt)

    inspected = asyncio.Event()
    start = peer._start_capture_attempt

    async def observe(job):
        await start(job)
        inspected.set()

    monkeypatch.setattr(peer, "_start_capture_attempt", observe)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys; from pathlib import Path; "
        "from tests.test_worker_queue import _run_fixture_worker; "
        "asyncio.run(_run_fixture_worker(int(sys.argv[1]), Path(sys.argv[2]), 2, sys.argv[3]))",
        str(redis_queue.config.redis_port),
        str(tmp_path),
        boundary,
        cwd=Path(__file__).resolve().parents[1],
    )
    service = None
    try:
        async with asyncio.timeout(30):
            while True:
                assert child.returncode is None
                if boundary != "capture" and (tmp_path / "at-boundary").exists():
                    break
                if boundary == "capture" and any(
                    e.get("snapshot", {}).get("state") == "NAVIGATING"
                    for e in store.read_job_events(job_id, owner=owner)
                ):
                    break
                await asyncio.sleep(0.05)
        original = await pool.get(key)
        assert await pool.ttl(key) > 60
        service = asyncio.create_task(peer.async_run())
        await asyncio.wait_for(inspected.wait(), 10)
        assert await pool.get(key) == original
        tries = int(await pool.get(retry_key_prefix + job_id) or 0)
        assert tries == (0 if boundary == "claim" else 1)
        assert not calls

        child.kill()
        await child.wait()
        # The API stays offline. No expiry, abort, or manual queue repair.
        await asyncio.wait_for(asyncio.shield(service), 15)
        assert calls == ([(request.url, owner)] if retries and boundary != "receipt" else [])
        if repeat_receipt:
            assert receipt_writes == 2
        expected = "DONE" if retries or boundary == "receipt" else "FAILED"
        with queued_owner(owner):
            run = store.fetch_run(job_id)
            assert run is not None and run.status == expected and run.owner_key == owner
            if expected == "DONE":
                assert "Invoice 7319." in store.read_markdown(job_id)
                assert (await redis_queue.get_job_result(job_id))["job_id"] == job_id
        states = [
            e.get("snapshot", {}).get("state") for e in store.read_job_events(job_id, owner=owner)
        ]
        assert [s for s in states if s in {"DONE", "FAILED", "CANCELLED"}] == [expected]
        assert await pool.zcard(peer.queue_name) == 0
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        await peer.close()
        if service is not None:
            await asyncio.gather(service, return_exceptions=True)
        await store.aclose()


@pytest.mark.parametrize("cancel_before_crash", [False, True])
async def test_cancel_killed_redis_worker_releases_durable_capacity(
    redis_queue,
    tmp_path,
    monkeypatch,
    cancel_before_crash,
):
    from dataclasses import replace

    import httpx
    from arq.constants import in_progress_key_prefix
    from app import main as api
    from app.auth import create_api_key
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(
        store=store, dispatch_queue=redis_queue, max_active_jobs=1, max_waiting_jobs=0
    )
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    with store.session() as session:
        key, _ = create_api_key(session, name="worker", owner="worker-test")
    payload = {
        "url": "https://example.com/interrupted",
        "profile_id": "reading",
        "viewport_width": 704,
        "semantic_post_enabled": True,
        "reuse_cache": False,
    }
    child = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app),
            base_url="http://test",
            headers={api.settings.API_KEY_HEADER: key},
        ) as client:
            submitted = await client.post("/jobs", json=payload)
            assert submitted.status_code == 202, submitted.text
            job_id = submitted.json()["id"]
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
            async with asyncio.timeout(30):
                while True:
                    assert child.returncode is None
                    events = store.read_job_events(job_id, owner="owner:worker-test")
                    if any(e.get("snapshot", {}).get("state") == "NAVIGATING" for e in events):
                        break
                    await asyncio.sleep(0.05)
            cancel_url = f"/jobs/{job_id}/cancel"
            reason = {"reason": "stop abandoned capture"}
            if cancel_before_crash:
                cancelled = await client.post(cancel_url, params=reason)
                assert cancelled.status_code == 200
                await manager.recover_dispatches()
                assert _saved_run(store, job_id).status == "CAPTURING"
                assert (await client.post("/jobs", json=payload)).status_code == 503
            child.kill()
            await child.wait()
            pool = await redis_queue.get_pool()
            assert await pool.ttl(in_progress_key_prefix + job_id) > 60
            if cancel_before_crash:
                # Recovery may resume after Redis's worker lease has elapsed.
                # The queued transport identity still has no executing writer.
                await pool.pexpire(in_progress_key_prefix + job_id, 1)
                async with asyncio.timeout(5):
                    while await redis_queue.get_job_status(job_id) == JobStatus.in_progress:
                        await asyncio.sleep(0.01)
                assert await redis_queue.get_job_status(job_id) == JobStatus.queued
                await manager.recover_dispatches()
            else:
                cancelled = await client.post(cancel_url, params=reason)
                assert cancelled.status_code == 200
            final = await client.get(f"/jobs/{job_id}")
            assert final.status_code == 200
            assert final.json()["state"] == "CANCELLED"
            assert final.json()["error"] == reason["reason"]
            await manager.recover_dispatches()
            states = [
                e.get("snapshot", {}).get("state")
                for e in store.read_job_events(job_id, owner="owner:worker-test")
            ]
            assert states.count("CANCELLED") == 1
            assert (await client.post("/jobs", json=payload)).status_code == 202
    finally:
        if child is not None and child.returncode is None:
            child.kill()
            await child.wait()
        await manager.shutdown()
        await store.aclose()


async def test_redis_worker_setup_failure_and_fenced_interruption(
    redis_queue, tmp_path, monkeypatch
):
    from app import jobs
    from app.jobs import JobManager
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    api = JobManager(store=store, dispatch_queue=redis_queue)
    request = JobCreateRequest(url="https://example.com/worker-test", reuse_cache=False)
    first = await api.create_job(request)

    def broken_setup(**kwargs):
        raise ValueError("cache key unavailable")

    with monkeypatch.context() as m:
        m.setattr(jobs, "_build_cache_key", broken_setup)
        with pytest.raises(ValueError, match="cache key"):
            await JobManager(store=store).run_queued_capture(
                first["id"], request, retry=False, cache_key=None
            )
    failed = store.fetch_run(first["id"])
    assert failed is not None and failed.status == "FAILED"
    events = store.read_job_events(first["id"], owner=None)
    assert events[-1]["snapshot"]["state"] == "FAILED"
    assert "cache key" in events[-1]["snapshot"]["error"]

    second = await api.create_job(request)
    started = asyncio.Event()

    async def interrupted(**kwargs):
        started.set()
        await asyncio.Event().wait()

    manager = JobManager(store=store, runner=interrupted)
    attempt = asyncio.create_task(
        manager.run_queued_capture(second["id"], request, retry=False, cache_key=None)
    )
    await asyncio.wait_for(started.wait(), 5)
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt
    pending = store.fetch_run(second["id"])
    assert pending is not None and pending.status == "CAPTURING"
    with pytest.raises(RuntimeError, match="unfinished capture"):
        await manager.run_queued_capture(second["id"], request, retry=True, cache_key=None)
    reclaimed = JobManager(store=store, runner=_fake_runner)
    done = await reclaimed.run_queued_capture(
        second["id"], request, retry=True, cache_key=None, recover_interrupted=True
    )
    assert done["state"] == "DONE"
    record = store.fetch_run(second["id"])
    assert record is not None and record.cache_path != pending.cache_path
    await store.aclose()


async def test_arq_timeout_releases_durable_admission(redis_queue, tmp_path):
    from dataclasses import replace
    from app import jobs, store as storage
    from app.jobs import JobManager
    from app.schemas import JobCreateRequest

    config = storage.StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = storage.Store(config)
    api = JobManager(store=store, dispatch_queue=redis_queue, max_active_jobs=1, max_waiting_jobs=0)
    request = JobCreateRequest(url="https://example.com/timeout", reuse_cache=False)
    snapshot = await api.create_job(request)
    entered = asyncio.Event()

    async def blocked_capture(config):
        entered.set()
        await asyncio.Event().wait()

    worker = create_arq_worker(
        replace(redis_queue.config, job_timeout=1),
        burst=True,
        handle_signals=False,
        poll_delay=0.02,
    )
    with (
        patch.object(storage, "build_store", return_value=storage.Store(config)),
        patch.object(jobs, "capture_tiles", blocked_capture),
    ):
        try:
            await worker.async_run()
        finally:
            await worker.close()
    assert entered.is_set()
    with pytest.raises((RuntimeError, TimeoutError), match="timeout after 1s"):
        await redis_queue.get_job_result(snapshot["id"])
    record = store.fetch_run(snapshot["id"])
    assert record is not None and record.status == "FAILED" and record.finished_at
    assert (await api.create_job(request))["state"] == "QUEUED"
    await store.aclose()
