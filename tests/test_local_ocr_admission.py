"""A delayed child must never inherit a different server's default OCR route."""

import asyncio
import copy
from dataclasses import replace
from datetime import datetime, timezone
import json
from typing import cast

import pytest

from app import jobs
from app import store as store_module
from app.crawl_store import CrawlStore
from app.crawler import CrawlOrchestrator
from app.queue import JobQueue
from app.schemas import BatchJobRequest, CrawlRequest, JobCreateRequest, JobReprocessRequest
from app.store import CaptureAdmissionConflict, StorageConfig, Store
from tests.test_durable_crawl import RecordingQueue, wait_status
from tests.test_job_manager import _checkpoint_fixture, _fake_runner


SEED = "https://example.com/start"


def settings_for_restart(backend):
    base = jobs.global_settings
    automatic = replace(
        base,
        ocr=replace(
            base.ocr,
            backend="auto",
            remote_provider=None,
            focr_model="local-weights",
            tesseract_executable="tesseract",
            tesseract_language="eng",
        ),
    )
    return jobs.settings_for_policy(automatic, backend), automatic


async def test_local_default_cannot_hide_a_conflicting_child_or_exceed_the_ledger_bound(
    tmp_path, monkeypatch
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    batch = BatchJobRequest(urls=[SEED])
    identity = jobs._capture_admission("bulk", "batch", batch)
    parent = batch.model_dump(mode="json")
    child = JobCreateRequest(url=SEED, reuse_cache=batch.reuse_cache).model_dump(mode="json")
    items = [{"url": SEED, "request": child, "error": None}]

    def reserve():
        return store.reserve_batch(
            owner=None,
            admission=identity,
            request=parent,
            items=items,
            limit=1,
            local_ocr_backend="tesseract",
        )

    try:
        child["ocr_policy"] = "tesseract"
        with pytest.raises(ValueError, match="conflicts with its validated request"):
            reserve()
        child["ocr_policy"] = None
        raw = json.dumps({"request": parent, "items": items}, separators=(",", ":")).encode()
        monkeypatch.setattr(store_module, "BATCH_REQUEST_MAX_BYTES", len(raw))
        with pytest.raises(ValueError, match="exceeds its limit"):
            reserve()
        assert store.fetch_capture_admission(owner=None, admission=identity) is None
        assert store.pending_batch_members() == []
    finally:
        await store.aclose()


@pytest.mark.parametrize("backend", ["tesseract", "focr"])
async def test_restart_before_first_child_keeps_local_route_and_original_key(
    tmp_path, monkeypatch, backend
):
    local, automatic = settings_for_restart(backend)
    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(storage)
    front = jobs.JobManager(store=store)
    crawler = CrawlOrchestrator(job_manager=front)
    # Persist both frontiers without giving the first process any child capacity.
    monkeypatch.setattr(front, "start_batch_dispatcher", lambda: None)
    monkeypatch.setattr(crawler, "_start_recovery", lambda: None)
    monkeypatch.setattr(crawler, "_schedule_durable", lambda record: None)
    monkeypatch.setattr(jobs, "global_settings", local)
    batch = BatchJobRequest(urls=["https://example.com/invoice"])
    crawl = CrawlRequest.model_validate(
        {
            "url": SEED,
            "max_pages": 2,
            "respect_robots_txt": False,
            "crawl_delay_ms": 0,
        }
    )
    try:
        with pytest.raises(ValueError, match="captures only"):
            await front.create_batch(
                batch.model_copy(update={"ocr_policy": "luna"}), idempotency_key="bulk"
            )
        with pytest.raises(ValueError, match="captures only"):
            await crawler.start_crawl_request(
                crawl.model_copy(update={"ocr_policy": "luna"}), idempotency_key="site"
            )
        receipt = await front.create_batch(batch, idempotency_key="bulk")
        crawl_id = await crawler.start_crawl_request(crawl, idempotency_key="site")
        assert store.pending_batch_members()[0]["request"]["ocr_policy"] == backend
        record = CrawlStore(store).get(crawl_id, owner=None)
        assert record and record.options["ocr_policy"] == backend
        assert batch.ocr_policy is None and crawl.ocr_policy is None
    finally:
        await crawler.shutdown()
        await front.shutdown()
        await store.aclose()

    monkeypatch.setattr(jobs, "global_settings", automatic)
    cold = Store(storage)
    queue = RecordingQueue()
    manager = jobs.JobManager(store=cold, dispatch_queue=cast(JobQueue, queue))
    recovered = CrawlOrchestrator(job_manager=manager)
    engines = {}

    async def runner(**kwargs):
        engines[kwargs["url"]] = kwargs["config"].ocr_policy
        result = await _fake_runner(**kwargs)
        if kwargs["url"] == SEED:
            cold.write_links(job_id=kwargs["job_id"], links=[{"href": "/terms"}])
        return result

    worker = jobs.JobManager(store=cold, runner=runner)
    try:
        replay = await manager.create_batch(batch, idempotency_key="bulk")
        assert replay["batch_id"] == receipt["batch_id"]
        await asyncio.wait_for(queue.enqueued.wait(), 5)
        assert await recovered.start_crawl_request(crawl, idempotency_key="site") == crawl_id
        # An explicitly selected policy is a different public request, even
        # when it matches the effective server default of the original.
        with pytest.raises(CaptureAdmissionConflict):
            await manager.create_batch(
                batch.model_copy(update={"ocr_policy": backend}), idempotency_key="bulk"
            )
        with pytest.raises(CaptureAdmissionConflict):
            await recovered.start_crawl_request(
                crawl.model_copy(update={"ocr_policy": backend}), idempotency_key="site"
            )
        for index in range(3):
            async with asyncio.timeout(6):
                while len(queue.deliveries) <= index:
                    await asyncio.sleep(0.01)
            delivery = queue.deliveries[index]
            assert delivery["request_options"]["ocr_policy"] == backend
            await worker.run_queued_capture(
                delivery["job_id"],
                JobCreateRequest.model_validate(delivery["request_options"]),
                retry=False,
                cache_key=delivery["cache_key"],
            )
        assert (await wait_status(recovered, crawl_id))["completed"] == 2
        assert engines == {
            batch.urls[0]: backend,
            SEED: backend,
            "https://example.com/terms": backend,
        }
    finally:
        await recovered.shutdown()
        await manager.shutdown()
        await worker.shutdown()
        await cold.aclose()


@pytest.mark.parametrize("legacy_local_source", [False, True])
async def test_reprocessing_pins_implicit_local_ocr_before_source_copy(
    tmp_path, monkeypatch, legacy_local_source
):
    local, automatic = settings_for_restart("tesseract")
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = RecordingQueue()
    manager = jobs.JobManager(store=store, dispatch_queue=cast(JobQueue, queue))
    worker = jobs.JobManager(store=store)
    source = await _checkpoint_fixture(tmp_path, SEED)
    source_settings = local if legacy_local_source else automatic
    monkeypatch.setattr(jobs, "global_settings", source_settings)
    request = JobCreateRequest(url=SEED, reuse_cache=False)
    config = jobs._build_capture_config(request, source_settings)
    calls = []

    async def capture(config):
        assert not calls
        result = copy.deepcopy(source)
        result.manifest.selected_ocr_policy = config.ocr_policy
        return result

    async def ocr(**kwargs):
        calls.append(kwargs["config"].ocr_policy)
        assert kwargs["capture_result"].tiles[0].png_bytes == source.tiles[0].png_bytes
        return "Saved invoice", 1, 1, []

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    monkeypatch.setattr(jobs, "_run_ocr_pipeline", ocr)
    try:
        store.allocate_run(job_id="source", url=SEED, started_at=datetime.now(timezone.utc))
        await jobs.execute_capture_job(
            job_id="source", url=SEED, store=store, config=config, request=request
        )
        store.update_status(job_id="source", status="DONE")
        original = store.capture_source_identity(job_id="source", owner=None)
        assert original and original["request"]["ocr_policy"] is None
        monkeypatch.setattr(jobs, "global_settings", automatic if legacy_local_source else local)
        receipt = await manager.reprocess_job(
            "source", JobReprocessRequest(), idempotency_key="retry"
        )
        (delivery,) = queue.deliveries
        target = receipt["new_job_id"]
        bound = store.capture_source_identity(job_id=target, owner=None)
        assert bound and bound["request"] == delivery["request_options"]
        assert bound["request"]["ocr_policy"] == "tesseract"
        assert store.capture_source_identity(job_id="source", owner=None) == original
        monkeypatch.setattr(jobs, "global_settings", automatic)
        replay = await manager.reprocess_job(
            "source", JobReprocessRequest(), idempotency_key="retry"
        )
        assert replay["new_job_id"] == target and len(queue.deliveries) == 1
        result = await worker.run_queued_capture(
            target,
            JobCreateRequest.model_validate(bound["request"]),
            retry=False,
            cache_key=delivery["cache_key"],
        )
        assert result["state"] == "DONE" and calls == [config.ocr_policy, "tesseract"]
        legacy = {
            "url": SEED,
            "request_options": request.model_dump(),
            "selected_ocr_policy": "Tesseract",
        }
        assert jobs.request_from_manifest(legacy).ocr_policy == "tesseract"
    finally:
        await manager.shutdown()
        await worker.shutdown()
        await store.aclose()
