"""Verify local OCR policy and completeness through the capture lifecycle."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, cast

import pytest

from app import focr, jobs
from app.jobs import JobManager
from app.schemas import JobCreateRequest
from app.settings import get_settings
from app.store import StorageConfig, Store
from tests.test_focr import executable as executable
from tests.test_job_manager import _fake_runner


async def test_default_local_ocr_survives_dispatch_and_replay(executable, tmp_path, monkeypatch):
    settings = get_settings()
    worker = replace(
        settings,
        browser=replace(settings.browser, long_side_px=1024),
        ocr=replace(
            settings.ocr,
            backend="auto",
            focr_model="unlimited-ocr",
            focr_executable=str(executable),
        ),
    )
    local = replace(worker, ocr=worker.ocr.for_focr())
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    envelopes = []

    class Queue:
        async def enqueue(self, kind, **kwargs):
            assert kind == "capture"
            envelopes.append(kwargs)

        async def close(self):
            pass

    front = JobManager(store=store, dispatch_queue=cast(Any, Queue()))
    executor = JobManager(store=store)
    submitted = []

    async def transcribe(*, requests, model, **kwargs):
        submitted.append((model, [r.tile_id for r in requests]))
        return focr.FocrBatchResult(["Local invoice 7319"], {"requested_model": model})

    url = "https://example.com/worker-model-policy"
    store.allocate_run(job_id="fixture", url=url, started_at=datetime.now(timezone.utc))

    async def capture(config):
        result, _ = await _fake_runner(job_id="fixture", url=url, store=store)
        result.manifest.cft_version = worker.browser.cft_version
        result.manifest.selected_ocr_policy = config.ocr_policy
        result.manifest.ocr_model = config.ocr_model
        return result

    def forbid_cache_lookup(*args, **kwargs):
        pytest.fail("A local model without a verified weights identity consulted the capture cache")

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    monkeypatch.setattr(focr, "run_focr_batch", transcribe)
    monkeypatch.setattr(store, "find_cache_hit", forbid_cache_lookup)
    try:
        monkeypatch.setattr(jobs, "global_settings", local)
        origin = JobCreateRequest(url=url, reuse_cache=True)
        admission = await front.create_job(origin)
        first = envelopes.pop()
        assert first["job_id"] == admission["id"]
        assert first["request_options"]["ocr_policy"] == "focr"
        assert first["request_options"]["long_side_px"] == 1024
        monkeypatch.setattr(jobs, "global_settings", worker)
        await executor.run_queued_capture(
            first["job_id"],
            JobCreateRequest.model_validate(first["request_options"] | {"url": first["url"]}),
            retry=False,
            cache_key=first["cache_key"],
            recover_interrupted=True,
        )
        manifest = store.read_manifest(first["job_id"])
        assert manifest["backend_id"] == "focr" and manifest["fallback_chain"] == ["focr"]
        assert "Local invoice 7319" in store.read_markdown(first["job_id"])
        assert submitted == [(str(tmp_path / "model.focrq"), [first["job_id"] + "-tile-0000"])]

        # A capture saved before dispatch normalized server defaults may have a null request policy.
        manifest["request_options"] = origin.model_dump(mode="json")
        await front.replay_job(manifest)
        replay = envelopes.pop()
        assert replay["request_options"]["ocr_policy"] == "focr"
        assert replay["request_options"]["long_side_px"] == 1024
        assert replay["cache_key"] == first["cache_key"]

        absent = replace(worker, ocr=replace(worker.ocr, focr_model=None))
        monkeypatch.setattr(jobs, "global_settings", absent)
        with pytest.raises(ValueError, match="MDWB_FOCR_MODEL"):
            await executor.run_queued_capture(
                replay["job_id"],
                JobCreateRequest.model_validate(replay["request_options"] | {"url": replay["url"]}),
                retry=False,
                cache_key=replay["cache_key"],
                recover_interrupted=True,
            )
        assert len(submitted) == 1
    finally:
        await front.shutdown()
        await executor.shutdown()
        store.engine.dispose()


async def test_partial_local_decode_cannot_publish_or_finish_capture(
    executable, tmp_path, monkeypatch
):
    """Real CLI child, job, SQLite and stitch; browser pixels and model output are fixtures."""
    settings = get_settings()
    settings = replace(
        settings,
        storage=replace(
            settings.storage, db_path=tmp_path / "runs.db", cache_root=tmp_path / "cache"
        ),
        ocr=replace(
            settings.ocr,
            backend="auto",
            focr_model="unlimited-ocr",
            focr_executable=str(executable),
        ),
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    store = Store(StorageConfig(settings.storage.cache_root, settings.storage.db_path))
    manager = JobManager(store=store)
    url = "https://example.com/complete-local-invoice"
    store.allocate_run(job_id="source-fixture", url=url, started_at=datetime.now(timezone.utc))
    captured, _ = await _fake_runner(job_id="source-fixture", url=url, store=store)
    captured.tiles.append(
        replace(
            captured.tiles[0],
            index=1,
            source_y_offset=100,
        )
    )
    captured.manifest.tiles_total = 2
    captured.manifest.cft_version = settings.browser.cft_version
    capture_count = 0

    async def capture(config):
        nonlocal capture_count
        capture_count += 1
        return deepcopy(captured)

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "finish-reason")
    monkeypatch.setenv("MDWB_FOCR_TEST_FINISH_REASON", json.dumps("length"))
    request = JobCreateRequest(url=url, ocr_policy="focr", reuse_cache=True)
    try:
        bad = await manager.create_job(request)
        with pytest.raises(focr.FocrError, match="failed 1 of 2 tiles: .*finish_reason 'length'"):
            await asyncio.wait_for(manager._tasks[bad["id"]], 15)
        failed = store.fetch_run(bad["id"])
        assert failed is not None and failed.status == "FAILED"
        assert store.find_cache_hit(failed.cache_key) is None
        with pytest.raises(FileNotFoundError):
            store.read_markdown(bad["id"])
        events = manager.get_events(bad["id"])
        chunks = [event for event in events if event.get("event") == "markdown-chunk"]
        assert len(chunks) == 1
        snapshots = [event["snapshot"] for event in events if event.get("event") == "snapshot"]
        assert all(
            snapshot["state"] not in {"STITCHING", "PERSISTING", "DONE"} for snapshot in snapshots
        )
        assert all(snapshot.get("progress", {}).get("done", 0) <= 1 for snapshot in snapshots)
        preview = store.read_markdown_preview(bad["id"])
        assert preview["state"] == "FAILED" and preview["completed_tiles"] == 1
        assert len(preview["chunks"]) == 1 and preview["final_url"] is None

        # The failed batch releases its slots; a complete retry must run and persist normally.
        monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "success")
        good = await manager.create_job(request)
        await asyncio.wait_for(manager._tasks[good["id"]], 15)
        complete = store.fetch_run(good["id"])
        assert complete is not None and complete.status == "DONE"
        markdown = store.read_markdown(good["id"])
        assert all(
            hashlib.sha256(tile.png_bytes).hexdigest() in markdown for tile in captured.tiles
        )
        assert capture_count == 2
        preview = store.read_markdown_preview(good["id"])
        assert preview["state"] == "DONE" and preview["completed_tiles"] == 2
        assert all(
            tile["finish_reason"] == "stop"
            for tile in store.read_manifest(good["id"])["ocr_local_service"]["tiles"]
        )
    finally:
        await manager.shutdown()
        await store.aclose()


async def test_focr_recovery_reopens_sqlite_and_reuses_pixels_and_complete_rows(
    executable,
    tmp_path,
    monkeypatch,
):
    """A failed process keeps real durable rows; reopening storage retries only the missing image."""
    settings = get_settings()
    settings = replace(
        settings,
        storage=replace(
            settings.storage, db_path=tmp_path / "runs.db", cache_root=tmp_path / "cache"
        ),
        ocr=replace(settings.ocr, focr_model="unlimited-ocr", focr_executable=str(executable)),
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    storage_config = StorageConfig(settings.storage.cache_root, settings.storage.db_path)
    store = Store(storage_config)
    url = "https://example.com/recover-local-batch"
    job_id = "durable-focr"
    store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    captured, _ = await _fake_runner(job_id=job_id, url=url, store=store)
    captured.tiles.append(replace(captured.tiles[0], index=1, source_y_offset=100))
    captured.manifest.tiles_total = 2
    captured.manifest.cft_version = settings.browser.cft_version
    captured_count = 0

    async def capture(config):
        nonlocal captured_count
        captured_count += 1
        assert captured_count == 1, "Recovery must not reopen the changing web page"
        return deepcopy(captured)

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "row-failure")
    request = JobCreateRequest(url=url, ocr_policy="focr", reuse_cache=False)
    try:
        with pytest.raises(focr.FocrPartialError):
            await jobs.execute_capture_job(job_id=job_id, url=url, store=store, request=request)
    finally:
        await store.aclose()
    store = Store(storage_config)
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "success")
    try:
        recovered, _ = await jobs.execute_capture_job(
            job_id=job_id, url=url, store=store, request=request
        )
        assert captured_count == 1
        assert recovered.manifest.capture_reused is True
        assert recovered.manifest.ocr_reused_tiles == 1
        assert recovered.manifest.ocr_local_service is not None
        assert recovered.manifest.ocr_local_service["reused_tiles"] == 1
        assert [
            len(json.loads(line)) for line in (tmp_path / "observed.calls").read_text().splitlines()
        ] == [2, 1]
        assert hashlib.sha256(captured.tiles[0].png_bytes).hexdigest() in store.read_markdown(
            job_id
        )
    finally:
        await store.aclose()
