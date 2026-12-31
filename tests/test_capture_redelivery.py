"""Recover one admitted capture after an abrupt worker-process death."""

import asyncio
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
from threading import Event
from unittest.mock import patch

from arq import Retry
import pytest

from app.auth import queued_owner
from app.jobs import JobCapacityError, JobManager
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
async def test_redelivery_after_worker_kill_uses_fresh_artifacts(
    redis_queue, tmp_path, lose_delivery
):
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


_CHECKPOINT_OWNER = "owner:source-checkpoint"
_CHECKPOINT_URL = "https://example.com/captured-revision"
_CHECKPOINT_DOM = b"<html><body><a href='/original'>Original captured revision</a></body></html>"


async def _checkpoint_worker(port: int, root: Path, mode: str, job_id: str):
    """Exercise real dispatch and persistence; control only browser/OCR adapters."""
    from datetime import datetime, timezone

    from app import jobs, store as storage
    from app.auth import current_owner
    from tests.test_job_manager import _fake_runner

    assert mode in {"capture", "recover"}
    store = Store(StorageConfig(root / "cache", root / "runs.db"))
    source = None
    if mode == "capture":
        fixture = Store(StorageConfig(root / "input", root / "input.db"))
        try:
            fixture.allocate_run(
                job_id="input",
                url=_CHECKPOINT_URL,
                started_at=datetime.now(timezone.utc),
            )
            source, _ = await _fake_runner(job_id="input", url=_CHECKPOINT_URL, store=fixture)
            source.dom_snapshot = _CHECKPOINT_DOM
            source.document_url = _CHECKPOINT_URL
            source.dom_overlay = [{"href": "/original", "text": "Original captured revision"}]
        finally:
            await fixture.aclose()

    async def capture(config):
        assert mode == "capture", "A recovered source must never navigate the live page"
        assert current_owner() == _CHECKPOINT_OWNER and config.url == _CHECKPOINT_URL
        with (root / "source-browser-calls.jsonl").open("a", encoding="utf-8") as calls:
            calls.write(json.dumps({"job_id": job_id, "owner": current_owner()}) + "\n")
        assert source is not None
        return source

    async def ocr(**kwargs):
        result = kwargs["capture_result"]
        assert current_owner() == _CHECKPOINT_OWNER
        assert result.dom_snapshot == _CHECKPOINT_DOM
        assert result.dom_overlay == [{"href": "/original", "text": "Original captured revision"}]
        assert result.manifest.source_capture_job_id == job_id
        assert result.manifest.source_checkpoint_sha256
        record = store.fetch_run(job_id)
        assert record is not None
        receipt = {
            "job_id": job_id,
            "root": record.cache_path,
            "checkpoint": result.manifest.source_checkpoint_sha256,
            "tile_sha256": hashlib.sha256(result.tiles[0].png_bytes).hexdigest(),
        }
        if mode == "capture":
            assert not result.manifest.capture_reused
            (root / "source-ocr-entered.json").write_text(json.dumps(receipt), encoding="utf-8")
            await asyncio.Event().wait()
        assert result.manifest.capture_reused
        original = json.loads((root / "source-ocr-entered.json").read_text(encoding="utf-8"))
        assert receipt["checkpoint"] == original["checkpoint"]
        assert receipt["tile_sha256"] == original["tile_sha256"]
        assert receipt["root"] != original["root"]
        return "# Recovered source\n\nOriginal captured revision survives worker death.", 1, 1, []

    worker = create_arq_worker(
        QueueConfig(redis_host="127.0.0.1", redis_port=port, max_jobs=1),
        burst=True,
        handle_signals=False,
        poll_delay=0.02,
        capacity_db_path=store.db_path,
    )
    with (
        patch.object(storage, "build_store", return_value=store),
        patch.object(jobs, "capture_tiles", capture),
        patch.object(jobs, "_run_ocr_pipeline", ocr),
        patch.object(jobs, "append_warning_log", lambda **kwargs: None),
    ):
        try:
            await worker.async_run()
        finally:
            await worker.close()


@pytest.mark.parametrize("lose_delivery", [False, True], ids=["redis-intact", "redis-lost"])
async def test_completed_source_survives_worker_kill_and_redelivery(
    redis_queue,
    tmp_path,
    lose_delivery,
):
    """SIGKILL after capture cannot replace pixels with a recapture on restart."""
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    api = JobManager(store=store, dispatch_queue=redis_queue)
    first = replacement = cold = None
    try:
        with queued_owner(_CHECKPOINT_OWNER):
            job_id = (await api.create_job(JobCreateRequest(url=_CHECKPOINT_URL)))["id"]
        port = redis_queue.config.redis_port
        first = await _child(
            "tests.test_capture_redelivery",
            "_checkpoint_worker",
            port,
            tmp_path,
            "capture",
            job_id,
        )
        ready = tmp_path / "source-ocr-entered.json"
        async with asyncio.timeout(45):
            while not ready.exists():
                assert first.returncode is None, "worker exited before durable source publication"
                await asyncio.sleep(0.03)
        original = json.loads(ready.read_text(encoding="utf-8"))
        with queued_owner(_CHECKPOINT_OWNER):
            identity = store.capture_source_identity(job_id=job_id, owner=_CHECKPOINT_OWNER)
            assert identity is not None
            captured = store.read_capture_source(
                job_id=job_id,
                request_identity=identity,
                owner=_CHECKPOINT_OWNER,
            )
            assert captured is not None and captured.dom_snapshot == _CHECKPOINT_DOM
            original_png = captured.tiles[0].png_bytes
            assert hashlib.sha256(original_png).hexdigest() == original["tile_sha256"]
        first.kill()
        assert await asyncio.wait_for(first.wait(), 5) != 0
        pool = await redis_queue.get_pool()
        if lose_delivery:
            await pool.flushdb()
        cold_store = Store(config)
        cold = JobManager(store=cold_store, dispatch_queue=redis_queue)
        await cold.recover_dispatches()
        await cold.recover_dispatches()
        assert await pool.zcard("queue:normal") == 1
        replacement = await _child(
            "tests.test_capture_redelivery",
            "_checkpoint_worker",
            port,
            tmp_path,
            "recover",
            job_id,
        )
        assert await asyncio.wait_for(replacement.wait(), 45) == 0
        with queued_owner(_CHECKPOINT_OWNER):
            run = cold_store.fetch_run(job_id)
            assert run is not None and run.status == "DONE" and run.owner_key == _CHECKPOINT_OWNER
            assert run.cache_path != original["root"]
            assert Path(original["root"]).is_dir()
            manifest = cold_store.read_manifest(job_id)
            assert manifest["capture_reused"] is True
            assert manifest["source_checkpoint_sha256"] == original["checkpoint"]
            assert "Original captured revision" in cold_store.read_markdown(job_id)
            artifact = cold_store.read_artifacts(job_id)[0]
            assert (Path(run.cache_path) / artifact["path"]).read_bytes() == original_png
            events = cold_store.read_job_events(job_id, owner=_CHECKPOINT_OWNER)
            assert sum(event.get("snapshot", {}).get("state") == "DONE" for event in events) == 1
        assert [
            json.loads(line)
            for line in (tmp_path / "source-browser-calls.jsonl").read_text().splitlines()
        ] == [
            {"job_id": job_id, "owner": _CHECKPOINT_OWNER},
        ]
        receipt = await redis_queue.get_job_result(job_id)
        assert receipt["job_id"] == job_id and receipt["status"] == "success"
    finally:
        for process in (first, replacement):
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
        if cold is not None:
            await cold.shutdown()
            await cold.store.aclose()
        await api.shutdown()
        await store.aclose()


_OCR_TILE_CHUNKS = (
    "# Northern observations\nOrion ledger entry 7319 is complete.",
    "## Central observations\nVega spectroscopy calibration is 8821.",
    "## Southern observations\nAndromeda telescope measurement is 9917.",
)


def _tile_checkpoint_settings(settings):
    return replace(
        settings,
        browser=replace(
            settings.browser,
            viewport_width=64,
            viewport_height=64,
            device_scale_factor=1,
            long_side_px=64,
            viewport_overlap_px=0,
            tile_overlap_px=0,
            scroll_settle_ms=300,
            max_viewport_sweeps=3,
        ),
        ocr=replace(
            settings.ocr,
            server_url="https://ocr.example/v1",
            api_key=None,
            local_url=None,
            local_autostart=False,
            remote_provider=None,
            model="olmOCR-2-7B-1025-FP8",
            backend="auto",
            use_fp8=True,
            min_concurrency=1,
            max_concurrency=1,
        ),
        embedders=replace(settings.embedders, default_model="hash-bucket-v1"),
    )


async def _tile_checkpoint_source(root: Path):
    import io
    from PIL import Image
    from app.tiler import TileSlice
    from tests.test_job_manager import _checkpoint_fixture

    source = await _checkpoint_fixture(root, _CHECKPOINT_URL)
    tiles = []
    for index, color in enumerate(((17, 34, 51), (60, 80, 100), (120, 140, 160))):
        output = io.BytesIO()
        Image.new("RGB", (64, 64), color).save(output, format="PNG")
        png = output.getvalue()
        tiles.append(
            TileSlice(
                index=index,
                png_bytes=png,
                sha256=hashlib.sha256(png).hexdigest(),
                width=64,
                height=64,
                scale=1.0,
                device_scale_factor=1.0,
                viewport_y_offset=float(index * 64),
                source_y_offset=float(index * 64),
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
            )
        )
    source.tiles = tiles
    source.abandoned_tiles = []
    source.dom_snapshot = b"<html><body><p>Retained astronomical observations.</p></body></html>"
    source.dom_overlay = []
    source.document_url = _CHECKPOINT_URL
    source.manifest.viewport_width = source.manifest.viewport_height = 64
    source.manifest.device_scale_factor = 1
    source.manifest.long_side_px = 64
    source.manifest.tiles_total = len(tiles)
    source.manifest.scroll_policy = replace(
        source.manifest.scroll_policy,
        max_steps=len(tiles),
        viewport_overlap_px=0,
        viewport_step_px=64,
    )
    source.manifest.sweep_stats = replace(
        source.manifest.sweep_stats,
        sweep_count=len(tiles),
        total_scroll_height=len(tiles) * 64,
    )
    source.manifest.seam_markers = []
    source.manifest.ocr_batches = []
    return source


def _tile_request_index(request, source):
    import base64

    payload = json.loads(request.content)
    image = payload["messages"][0]["content"][1]["image_url"]["url"]
    png = base64.b64decode(image.split(",", 1)[1], validate=True)
    index = [tile.png_bytes for tile in source.tiles].index(png)
    assert payload["model"] == "olmOCR-2-7B-1025-FP8"
    return index, payload["model"]


async def _tile_checkpoint_process(
    _unused_port: int,
    root: Path,
    mode: str,
    job_id: str,
    scenario: str = "partial",
):
    """A real local job, source journal, OCR client, and tile journal in a new process."""
    import copy
    import httpx
    from types import SimpleNamespace
    from app import jobs, ocr_client
    from app.auth import current_owner
    from app.ocr_client import submit_tiles

    assert mode in {"start", "recover", "control"}
    fallback = scenario == "complete-fallback"
    settings = _tile_checkpoint_settings(jobs.global_settings)
    if fallback:
        settings = replace(
            settings, ocr=replace(settings.ocr, local_url="http://localhost:8001/v1")
        )
    root.mkdir(parents=True, exist_ok=True)

    class InterruptedStore(Store):
        def write_ocr_tile_checkpoint(self, **kwargs):
            super().write_ocr_tile_checkpoint(**kwargs)
            if mode == "start" and kwargs["tile_index"] == (2 if fallback else 0):
                record = self.fetch_run(job_id)
                assert record is not None
                ready = {key: value for key, value in kwargs.items() if key != "result"}
                ready["root"] = record.cache_path
                ready["request_id"] = kwargs["result"]["telemetry"]["request_id"]
                temporary = root / "tile-checkpoint-ready.tmp"
                temporary.write_text(json.dumps(ready), encoding="utf-8")
                temporary.rename(root / "tile-checkpoint-ready.json")
                Event().wait()  # The parent kills this process after the SQLite commit.

    store = InterruptedStore(StorageConfig(root / "cache", root / "runs.db"))
    if mode == "recover":
        identity = store.capture_source_identity(job_id=job_id, owner=_LOCAL_OWNER)
        assert identity is not None
        source = store.read_capture_source(
            job_id=job_id, owner=_LOCAL_OWNER, request_identity=identity
        )
        assert source is not None
    else:
        source = await _tile_checkpoint_source(root)

    async def capture(config):
        assert mode != "recover", "An OCR checkpoint must resume its original browser source"
        assert current_owner() == _LOCAL_OWNER
        with (root / "tile-browser-calls.jsonl").open("a", encoding="utf-8") as output:
            output.write(json.dumps({"job_id": job_id, "mode": mode}) + "\n")
        return copy.deepcopy(source)

    async def handle(request):
        assert current_owner() == _LOCAL_OWNER
        index, model = _tile_request_index(request, source)
        local = request.url.host == "localhost"
        with (root / "tile-provider-calls.jsonl").open("a", encoding="utf-8") as output:
            output.write(json.dumps({"index": index, "mode": mode, "local": local}) + "\n")
        if local and index == 1:
            return httpx.Response(
                200, json={"choices": [{"finish_reason": "length", "text": "partial"}]}
            )
        content = "# Discarded local attempt" if local else _OCR_TILE_CHUNKS[index]
        return httpx.Response(
            200,
            headers={"x-request-id": f"{mode}-tile-{index}"},
            json={"model": model, "choices": [{"message": {"content": content}}]},
        )

    async def ensure_local(**kwargs):
        assert fallback and mode != "recover", (
            "Complete fallback receipts must bypass local startup"
        )
        return SimpleNamespace(healthy=True, to_dict=lambda: {"healthy": True})

    async def controlled_submit(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await submit_tiles(client=client, **kwargs)

    with (
        patch.object(jobs, "global_settings", settings),
        patch.object(ocr_client, "ensure_local_ocr_service", ensure_local),
        patch.object(jobs, "capture_tiles", capture),
        patch.object(jobs, "submit_tiles", controlled_submit),
        patch.object(jobs, "append_warning_log", lambda **kwargs: None),
    ):
        manager = JobManager(store=store, job_timeout_seconds=0)
        try:
            if mode == "recover":
                await manager.recover_dispatches()
            else:
                with queued_owner(_LOCAL_OWNER):
                    await manager.ensure_crawl_child(
                        job_id,
                        JobCreateRequest(
                            url=_CHECKPOINT_URL,
                            reuse_cache=False,
                            semantic_post_enabled=False,
                            ocr_policy="olmOCR-2-7B-1025-FP8",
                            viewport_width=64,
                            viewport_height=64,
                            device_scale_factor=1,
                            long_side_px=64,
                        ),
                        owner=_LOCAL_OWNER,
                    )
            if mode == "start":
                await asyncio.Event().wait()
            else:
                final = await _local_terminal(manager, job_id, timeout=20)
                assert final["state"] == "DONE", final.get("error")
                await manager.wait_for_job_cleanup(job_id)
        finally:
            await manager.shutdown()
            await store.aclose()


@pytest.mark.parametrize("scenario", ["partial", "complete-fallback"])
async def test_committed_tile_ocr_survives_process_death_without_resubmission(tmp_path, scenario):
    """A committed provider response is reusable even when its caller never returns."""
    from app.queue import capture_writer_lock

    job_id = "durable-tile-checkpoint"
    fallback = scenario == "complete-fallback"
    reused_count = 3 if fallback else 1
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    first = replacement = None
    control = None
    try:
        first = await _child(
            "tests.test_capture_redelivery",
            "_tile_checkpoint_process",
            0,
            tmp_path,
            "start",
            job_id,
            scenario,
        )
        ready_path = tmp_path / "tile-checkpoint-ready.json"
        async with asyncio.timeout(45):
            while not ready_path.exists():
                assert first.returncode is None, (
                    "worker exited before committing its first OCR tile"
                )
                with queued_owner(_LOCAL_OWNER):
                    record = await asyncio.to_thread(store.fetch_run, job_id)
                if record is not None:
                    assert record.status not in {"DONE", "FAILED", "CANCELLED"}, (
                        f"worker reached {record.status} before committing its first OCR tile"
                    )
                await asyncio.sleep(0.03)
        ready = json.loads(ready_path.read_text(encoding="utf-8"))
        identity = {
            key: ready[key]
            for key in (
                "job_id",
                "owner",
                "source_sha256",
                "tile_index",
                "tile_sha256",
                "request_sha256",
            )
        }
        saved = store.read_ocr_tile_checkpoint(**identity)
        assert saved is not None and saved["markdown"] == _OCR_TILE_CHUNKS[reused_count - 1]
        assert saved["telemetry"]["request_id"] == f"start-tile-{reused_count - 1}"
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("the interrupted capture released its writer before process death")
        first.kill()
        assert await asyncio.wait_for(first.wait(), 5) != 0
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pass
        await store.aclose()
        store = Store(config)
        replacement = await _child(
            "tests.test_capture_redelivery",
            "_tile_checkpoint_process",
            0,
            tmp_path,
            "recover",
            job_id,
            scenario,
        )
        assert await asyncio.wait_for(replacement.wait(), 45) == 0
        calls = [
            json.loads(line)
            for line in (tmp_path / "tile-provider-calls.jsonl").read_text().splitlines()
        ]
        local_attempt = (
            [{"index": i, "mode": "start", "local": True} for i in (0, 1)] if fallback else []
        )
        assert calls == local_attempt + [
            {"index": i, "mode": "start" if i < reused_count else "recover", "local": False}
            for i in range(3)
        ]
        assert len((tmp_path / "tile-browser-calls.jsonl").read_text().splitlines()) == 1
        with queued_owner(_LOCAL_OWNER):
            record = store.fetch_run(job_id)
            assert (
                record is not None and record.status == "DONE" and record.owner_key == _LOCAL_OWNER
            )
            assert record.cache_path != ready["root"] and Path(ready["root"]).is_dir()
            assert (
                store.capture_source_digest(job_id=job_id, owner=_LOCAL_OWNER)
                == ready["source_sha256"]
            )
            manifest = store.read_manifest(job_id)
            assert manifest["capture_reused"] and manifest["ocr_reused_tiles"] == reused_count
            assert manifest["source_checkpoint_sha256"] == ready["source_sha256"]
            batches = {batch["tile_ids"][0]: batch for batch in manifest["ocr_batches"]}
            assert len(batches) == 3
            reused = batches[f"{job_id}-tile-0000"]
            assert reused["reused"] and reused["request_id"] == "start-tile-0"
            for index in (1, 2):
                batch = batches[f"{job_id}-tile-{index:04d}"]
                assert batch["reused"] is fallback
                assert batch["request_id"] == f"{'start' if fallback else 'recover'}-tile-{index}"
            events = store.read_job_events(job_id, owner=_LOCAL_OWNER)
            assert sum(event.get("snapshot", {}).get("state") == "DONE" for event in events) == 1
            summary = next(
                event["data"] for event in events if event.get("event") == "ocr_telemetry"
            )
            assert summary["total_batches"] == 3 - reused_count
            assert summary["reused_batches"] == summary["reused_tiles"] == reused_count
            if fallback:
                assert "total_payload_bytes" not in summary and "last_request_id" not in summary
                assert manifest["backend_id"] == "olmocr-remote-openai"
                assert summary["failover"]["backend_failures"] == 0
            else:
                assert summary["total_payload_bytes"] == sum(
                    batches[f"{job_id}-tile-{index:04d}"]["payload_bytes"] for index in (1, 2)
                )
                assert summary["last_request_id"] == "recover-tile-2"
            markdown = store.read_markdown(job_id)
        # Run the complete pipeline independently under the same public job ID;
        # the recovered output must equal an uninterrupted canonical capture.
        control_root = tmp_path / "uninterrupted"
        await _tile_checkpoint_process(0, control_root, "control", job_id, scenario)
        control = Store(StorageConfig(control_root / "cache", control_root / "runs.db"))
        with queued_owner(_LOCAL_OWNER):
            assert control.read_markdown(job_id) == markdown
            assert control.read_manifest(job_id)["ocr_reused_tiles"] == 0
        control_calls = (control_root / "tile-provider-calls.jsonl").read_text().splitlines()
        assert [json.loads(line)["index"] for line in control_calls] == (
            [0, 1, 0, 1, 2] if fallback else [0, 1, 2]
        )
    finally:
        for process in (first, replacement):
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
        if control is not None:
            await control.aclose()
        await store.aclose()


async def test_cancelled_tile_checkpoint_write_retains_native_writer_and_io_admission(tmp_path):
    from dataclasses import asdict
    from app.jobs import _CaptureOCRCheckpointStore
    from app.ocr_client import OCRBatchTelemetry
    from app.queue import capture_writer_lock
    from tests.test_store_manifest import _capture_checkpoint_fixture

    entered, release, completed, next_started = (Event() for _ in range(4))

    class GatedStore(Store):
        def write_ocr_tile_checkpoint(self, **kwargs):
            entered.set()
            assert release.wait(5), "tile checkpoint write was not released"
            super().write_ocr_tile_checkpoint(**kwargs)
            completed.set()

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = GatedStore(config)
    _, identity, source = _capture_checkpoint_fixture(store)
    digest = store.write_capture_source(
        job_id="checkpoint", capture=source, request_identity=identity
    )
    adapter = _CaptureOCRCheckpointStore(
        store=store,
        job_id="checkpoint",
        owner="alice",
        source_sha256=digest,
        capture=source,
    )
    tile_id = "checkpoint-tile-0000"
    payload = {
        "markdown": "# Exact tile response\n" + "Retained in full. " * 800,
        "telemetry": asdict(
            OCRBatchTelemetry(
                tile_ids=(tile_id,),
                latency_ms=11,
                status_code=200,
                request_id="native-checkpoint",
                payload_bytes=len(source.tiles[0].png_bytes),
                attempts=1,
                requested_model="olmOCR-2-7B-1025-FP8",
                served_model="olmOCR-2-7B-1025-FP8",
            )
        ),
        "served_model": "olmOCR-2-7B-1025-FP8",
        "prompt_template": "generic_ocr",
    }
    store._io_semaphore = asyncio.Semaphore(1)

    async def save_with_writer_fence():
        with capture_writer_lock(store.db_path, "checkpoint", retry_delay=1):
            await adapter.save(
                request_index=0,
                tile_id=tile_id,
                tile_sha256=source.tiles[0].sha256,
                request_fingerprint="d" * 64,
                result=payload,
            )

    with queued_owner("alice"):
        task = asyncio.create_task(save_with_writer_fence())
    following = None
    reopened = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        following = asyncio.create_task(store._run_file_io(next_started.set))
        await asyncio.sleep(0.03)
        assert not task.done() and not completed.is_set() and not next_started.is_set()
        assert store._io_semaphore.locked()
        with pytest.raises(Retry), capture_writer_lock(store.db_path, "checkpoint", retry_delay=1):
            pytest.fail(
                "cancelled checkpoint released its writer while native persistence was active"
            )
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        await following
        assert completed.is_set() and next_started.is_set() and not store._io_semaphore.locked()
        with capture_writer_lock(store.db_path, "checkpoint", retry_delay=1):
            pass
        reopened = Store(config)
        stored = reopened.read_ocr_tile_checkpoint(
            job_id="checkpoint",
            owner="alice",
            source_sha256=digest,
            tile_index=0,
            tile_sha256=source.tiles[0].sha256,
            request_sha256="d" * 64,
        )
        assert stored is not None and stored["markdown"] == payload["markdown"]
        assert len(stored["markdown"].encode()) > 8192
        assert stored["telemetry"]["request_id"] == "native-checkpoint"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        if following is not None:
            await following
        if reopened is not None:
            await reopened.aclose()
        await store.aclose()


@pytest.mark.parametrize("mismatch", ["owner", "source"])
async def test_tile_checkpoint_identity_refusal_never_reaches_ocr_provider(
    tmp_path, monkeypatch, mismatch
):
    import httpx
    from app import jobs
    from app.ocr_client import OCRCheckpointError, submit_tiles
    from tests.test_store_manifest import _capture_checkpoint_fixture

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    request, identity, source = _capture_checkpoint_fixture(store)
    digest = store.write_capture_source(
        job_id="checkpoint", capture=source, request_identity=identity
    )
    adapter = jobs._CaptureOCRCheckpointStore(
        store=store,
        job_id="checkpoint",
        owner="mallory" if mismatch == "owner" else "alice",
        source_sha256="f" * 64 if mismatch == "source" else digest,
        capture=source,
    )
    provider_calls = []

    async def forbidden_provider(request):
        provider_calls.append(str(request.url))
        raise AssertionError("An unverified checkpoint must not be treated as an OCR cache miss")

    async def controlled_submit(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden_provider)) as client:
            return await submit_tiles(client=client, **kwargs)

    monkeypatch.setattr(jobs, "global_settings", _tile_checkpoint_settings(jobs.global_settings))
    monkeypatch.setattr(jobs, "submit_tiles", controlled_submit)
    try:
        with (
            queued_owner("alice"),
            pytest.raises(OCRCheckpointError, match="could not be verified"),
        ):
            await jobs._run_ocr_pipeline(
                job_id="checkpoint",
                capture_result=source,
                request=JobCreateRequest.model_validate(request),
                capacity_db_path=store.db_path,
                checkpoint_store=adapter,
            )
        assert provider_calls == []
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


_LOCAL_OWNER = "owner:local-recovery"
_LOCAL_OPTIONS = {
    "url": "https://example.com/local-process-recovery",
    "profile_id": "reading",
    "viewport_width": 704,
    "viewport_height": 512,
    "device_scale_factor": 1,
    "semantic_post_enabled": True,
    "semantic_post_max_chars": 20000,
    "tags": ["local-recovery", "invoice"],
    "reuse_cache": False,
}


async def _local_terminal(manager, job_id, *, timeout=20):
    async with asyncio.timeout(timeout):
        while True:
            with queued_owner(_LOCAL_OWNER):
                await manager.restore_job_history(job_id)
                snapshot = await asyncio.to_thread(manager.get_snapshot, job_id)
            if snapshot is not None and snapshot["state"] in {"DONE", "FAILED", "CANCELLED"}:
                return snapshot
            await asyncio.sleep(0.02)


def _request_digest(options):
    return hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()


async def _local_capture_process(_unused_port: int, root: Path, mode: str, job_id: str = ""):
    """Real process lifecycle and persistence with controlled capture output.

    The starting process deliberately holds admitted native work until killed.
    Recovery receives only a database path and job ID, never request options.
    """
    from app import jobs
    from app.auth import current_owner
    from tests.test_job_manager import _fake_runner

    assert mode in {"start", "hold", "recover", "drift"}
    store = Store(StorageConfig(root / "cache", root / "runs.db"))

    async def runner(**kwargs):
        assert current_owner() == _LOCAL_OWNER
        request = kwargs["request"]
        capture_config = kwargs["config"]
        for key, value in _LOCAL_OPTIONS.items():
            assert getattr(request, key) == value
        assert capture_config.viewport_width == 704 and capture_config.profile_id == "reading"
        record = store.fetch_run(kwargs["job_id"])
        assert record is not None
        with (root / f"{mode}-calls.jsonl").open("a", encoding="utf-8") as output:
            output.write(json.dumps({"id": record.id, "owner": record.owner_key}) + "\n")
        if mode in {"start", "hold"}:

            def native_write():
                partial = Path(record.cache_path) / "unfinished-local.txt"
                partial.write_text("original interrupted local attempt", encoding="utf-8")
                temporary = root / "local-writer-ready.tmp"
                temporary.write_text(
                    json.dumps(
                        {
                            "id": record.id,
                            "partial": str(partial),
                            "owner": record.owner_key,
                        }
                    ),
                    encoding="utf-8",
                )
                temporary.rename(root / "local-writer-ready.json")
                # SIGKILL, not graceful coroutine cancellation, ends this work.
                Event().wait()

            await jobs._await_thread_write(native_write)
            raise AssertionError("the original native writer must be killed")
        result, artifacts = await _fake_runner(**kwargs)
        result.manifest.request_options = request.model_dump(mode="json")
        result.manifest.viewport_width = capture_config.viewport_width
        result.manifest.viewport_height = capture_config.viewport_height
        store.write_manifest(job_id=record.id, manifest=result.manifest)
        store.write_markdown(
            job_id=record.id,
            content="# Recovered local capture\n\nInvoice 7319.\n",
            index_sections=False,
        )
        return result, artifacts

    if mode == "drift":
        jobs.global_settings = replace(
            jobs.global_settings,
            browser=replace(jobs.global_settings.browser, cft_version="chrome-131.0.6778.0"),
        )
    manager = JobManager(
        store=store,
        runner=runner,
        job_timeout_seconds=0,
        max_active_jobs=2,
        max_waiting_jobs=4,
    )
    try:
        if mode == "start":
            with queued_owner(_LOCAL_OWNER):
                snapshot = await manager.create_job(JobCreateRequest.model_validate(_LOCAL_OPTIONS))
                saved = store.fetch_dispatch(snapshot["id"], owner=_LOCAL_OWNER)
                assert saved is not None
                temporary = root / "local-admitted.tmp"
                temporary.write_text(
                    json.dumps(
                        {
                            "id": snapshot["id"],
                            "request_sha256": _request_digest(saved[0]),
                            "cache_key": saved[1],
                        }
                    ),
                    encoding="utf-8",
                )
                temporary.rename(root / "local-admitted.json")
            await asyncio.Event().wait()
        elif mode == "hold":
            assert current_owner() is None
            await manager.recover_dispatches()
            await asyncio.Event().wait()
        else:
            assert current_owner() is None, "service recovery must restore the saved owner"
            await manager.recover_dispatches()
            await _local_terminal(manager, job_id, timeout=30)
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("outcome", ["resume", "cancel", "config-drift"])
async def test_default_local_capture_survives_process_death_without_redis(tmp_path, outcome):
    from app.queue import capture_writer_lock
    from tests.test_job_manager import _fake_runner

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, probe_store = Store(storage), Store(storage)
    unexpected_calls = []

    async def probe_runner(**kwargs):
        unexpected_calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    probe = JobManager(
        store=probe_store, runner=probe_runner, max_active_jobs=2, max_waiting_jobs=4
    )
    cold = JobManager(store=store, runner=probe_runner, max_active_jobs=2, max_waiting_jobs=4)
    first = replacement = None
    try:
        first = await _child(
            "tests.test_capture_redelivery", "_local_capture_process", 0, tmp_path, "start"
        )
        ready_path, admitted_path = (
            tmp_path / "local-writer-ready.json",
            tmp_path / "local-admitted.json",
        )
        async with asyncio.timeout(90):
            while not (ready_path.exists() and admitted_path.exists()):
                assert first.returncode is None, "default local API process exited before admission"
                await asyncio.sleep(0.05)
        ready = json.loads(ready_path.read_text(encoding="utf-8"))
        admitted = json.loads(admitted_path.read_text(encoding="utf-8"))
        job_id = ready["id"]
        assert admitted["id"] == job_id and ready["owner"] == _LOCAL_OWNER
        partial = Path(ready["partial"])
        assert partial.read_text(encoding="utf-8") == "original interrupted local attempt"
        with queued_owner(_LOCAL_OWNER):
            saved = store.fetch_dispatch(job_id, owner=_LOCAL_OWNER)
            assert saved is not None
            for key, value in _LOCAL_OPTIONS.items():
                assert saved[0][key] == value
            assert _request_digest(saved[0]) == admitted["request_sha256"]
            assert saved[1] == admitted["cache_key"]
            # A local restart must never take work reserved for a Redis consumer.
            redis_options = {**saved[0], "url": "https://example.com/redis-only"}
            store.reserve_dispatch(
                job_id="redis-only",
                owner=_LOCAL_OWNER,
                request=redis_options,
                cache_key="redis-control-key",
                limit=10,
                backend="redis",
                snapshot={"id": "redis-only", "url": redis_options["url"], "state": "QUEUED"},
            )
        with store.engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT backend FROM capture_dispatch WHERE job_id = ?", (job_id,)
                ).scalar_one()
                == "local"
            )
        with queued_owner("owner:foreign"):
            assert cold.get_snapshot(job_id) is None
            assert store.fetch_dispatch(job_id, owner="owner:foreign") is None
            assert not await cold.cancel_job(job_id, reason="foreign cancellation")
        with pytest.raises(Retry):
            with capture_writer_lock(store.db_path, job_id, retry_delay=1):
                pytest.fail("the original process did not retain its real writer fence")
        await asyncio.wait_for(probe.recover_dispatches(), 5)
        await asyncio.wait_for(probe.recover_dispatches(), 5)
        with queued_owner(_LOCAL_OWNER):
            await probe.restore_job_history(job_id)
            record = probe_store.fetch_run(job_id)
            assert record is not None and record.status == "CAPTURING"
            assert Path(record.cache_path) == partial.parent
            if outcome == "cancel":
                assert await probe.cancel_job(job_id, reason="cancel survives process death")
                assert store.dispatch_cancel_reason(job_id) == "cancel survives process death"
            events = store.read_job_events(job_id, owner=_LOCAL_OWNER)
            assert not any(
                event.get("snapshot", {}).get("state") in {"DONE", "FAILED", "CANCELLED"}
                for event in events
            )
        assert unexpected_calls == []
        redis_record = store.fetch_run("redis-only")
        assert redis_record is not None and redis_record.status == "QUEUED"
        await probe.shutdown()
        assert first.returncode is None
        first.kill()
        await asyncio.wait_for(first.wait(), 5)
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pass

        mode = "drift" if outcome == "config-drift" else "recover"
        replacement = await _child(
            "tests.test_capture_redelivery",
            "_local_capture_process",
            0,
            tmp_path,
            mode,
            job_id,
        )
        assert await asyncio.wait_for(replacement.wait(), 90) == 0
        final = await _local_terminal(cold, job_id)
        expected = "CANCELLED" if outcome == "cancel" else "DONE"
        assert final["id"] == job_id and final["state"] == expected
        with queued_owner(_LOCAL_OWNER):
            record = store.fetch_run(job_id)
            assert (
                record is not None
                and record.status == expected
                and record.owner_key == _LOCAL_OWNER
            )
            persisted = store.fetch_dispatch(job_id, owner=_LOCAL_OWNER)
            assert persisted is not None and persisted[0] == saved[0], (
                "recovery must retain the original request"
            )
            assert persisted[1] == (record.cache_key if outcome == "config-drift" else saved[1])
            events = store.read_job_events(job_id, owner=_LOCAL_OWNER)
            states = [event.get("snapshot", {}).get("state") for event in events]
            assert states.count(expected) == 1 and states[-1] == expected
            calls_path = tmp_path / f"{mode}-calls.jsonl"
            calls = (
                [json.loads(line) for line in calls_path.read_text().splitlines()]
                if calls_path.exists()
                else []
            )
            if outcome != "cancel":
                assert calls == [{"id": job_id, "owner": _LOCAL_OWNER}]
                # No page was captured yet, so changed settings apply to this job too.
                assert (record.cache_key != saved[1]) == (outcome == "config-drift")
                assert Path(record.cache_path) != partial.parent
                assert not (Path(record.cache_path) / partial.name).exists()
                assert "Invoice 7319." in store.read_markdown(job_id)
                manifest = store.read_manifest(job_id)
                for key, value in _LOCAL_OPTIONS.items():
                    assert manifest["request_options"][key] == value
            else:
                assert calls == [] and "DONE" not in states
                assert "cancel survives process death" in final["error"]
            assert partial.read_text(encoding="utf-8") == "original interrupted local attempt"
        await cold.recover_dispatches()
        with queued_owner(_LOCAL_OWNER):
            await cold.restore_job_history(job_id)
            assert cold.get_events(job_id) == events
        assert unexpected_calls == []
        redis_record = store.fetch_run("redis-only")
        assert redis_record is not None and redis_record.status == "QUEUED"
    finally:
        for child in (first, replacement):
            if child is not None and child.returncode is None:
                child.kill()
                await child.wait()
        await probe.shutdown()
        await cold.shutdown()
        await probe_store.aclose()
        await store.aclose()


async def test_local_restart_retains_bounded_admission_and_saved_owner(tmp_path):
    from tests.test_job_manager import _fake_runner

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(storage), Store(storage)
    original_started, recovered_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []
    active = peak = 0

    async def original_runner(**kwargs):
        original_started.set()
        await asyncio.Event().wait()

    async def recovered_runner(**kwargs):
        from app.auth import current_owner

        nonlocal active, peak
        assert current_owner() == _LOCAL_OWNER
        active += 1
        peak = max(peak, active)
        calls.append(kwargs["job_id"])
        recovered_started.set()
        try:
            await release.wait()
            return await _fake_runner(**kwargs)
        finally:
            active -= 1

    original = JobManager(
        store=store, runner=original_runner, max_active_jobs=1, max_waiting_jobs=1
    )
    recovered = JobManager(
        store=peer, runner=recovered_runner, max_active_jobs=1, max_waiting_jobs=1
    )
    extra = JobCreateRequest.model_validate(
        {
            **_LOCAL_OPTIONS,
            "url": "https://example.com/extra-after-restart",
        }
    )
    try:
        with queued_owner(_LOCAL_OWNER):
            first = await original.create_job(JobCreateRequest.model_validate(_LOCAL_OPTIONS))
            second = await original.create_job(
                JobCreateRequest.model_validate(
                    {
                        **_LOCAL_OPTIONS,
                        "url": "https://example.com/second-before-restart",
                    }
                )
            )
        await asyncio.wait_for(original_started.wait(), 5)
        await original.shutdown()
        identities = {first["id"], second["id"]}
        for identity in identities:
            record = store.fetch_run(identity)
            assert record is not None and record.status not in {"DONE", "FAILED", "CANCELLED"}
        await recovered.recover_dispatches()
        await asyncio.wait_for(recovered_started.wait(), 5)
        assert len(calls) == 1 and calls[0] in identities and peak == 1
        with queued_owner(_LOCAL_OWNER):
            with pytest.raises(JobCapacityError):
                await recovered.create_job(extra)
        with store.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one() == 2
        with queued_owner("owner:foreign"):
            assert recovered.get_snapshot(calls[0]) is None
            assert not await recovered.cancel_job(calls[0], reason="foreign cancellation")
        waiting = (identities - {calls[0]}).pop()
        with queued_owner(_LOCAL_OWNER):
            assert await recovered.cancel_job(waiting, reason="release waiting capacity")
        cancelled = await _local_terminal(recovered, waiting)
        assert cancelled["state"] == "CANCELLED"
        await recovered.wait_for_job_cleanup(waiting)
        with queued_owner(_LOCAL_OWNER):
            replacement = await recovered.create_job(extra)
        assert replacement["id"] not in identities
        release.set()
        for identity in (calls[0], replacement["id"]):
            assert (await _local_terminal(recovered, identity))["state"] == "DONE"
        assert peak == 1 and active == 0
        assert len(calls) == 2 and set(calls) == {
            identities.difference({waiting}).pop(),
            replacement["id"],
        }
        await recovered.recover_dispatches()
        assert len(calls) == 2
    finally:
        release.set()
        await original.shutdown()
        await recovered.shutdown()
        await peer.aclose()
        await store.aclose()


async def test_cancel_waiting_local_admission_does_not_finish_peer_native_writer(
    tmp_path, monkeypatch
):
    from app import jobs
    from app.queue import capture_writer_lock
    from tests.test_job_manager import _fake_runner

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer_store = Store(storage), Store(storage)
    original_attempt, allow_attempt, attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_try_lease = jobs._try_capture_lease
    delayed = False
    lease_attempts = []
    unexpected_calls = []

    async def delay_first_attempt(db_path, identity):
        nonlocal delayed
        if not delayed:
            delayed = True
            lease_attempts.append(identity)
            original_attempt.set()
            await allow_attempt.wait()
            lease = await real_try_lease(db_path, identity)
            assert lease is None, "the peer must own the actual writer fence"
            attempted.set()
            return lease
        return await real_try_lease(db_path, identity)

    async def unexpected_runner(**kwargs):
        unexpected_calls.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    monkeypatch.setattr(jobs, "_try_capture_lease", delay_first_attempt)
    original = JobManager(store=store, runner=unexpected_runner, job_timeout_seconds=0)
    recovered = JobManager(store=peer_store, runner=unexpected_runner, job_timeout_seconds=0)
    peer = None
    try:
        with queued_owner(_LOCAL_OWNER):
            admitted = await original.create_job(JobCreateRequest.model_validate(_LOCAL_OPTIONS))
        job_id = admitted["id"]
        await asyncio.wait_for(original_attempt.wait(), 5)
        assert lease_attempts == [job_id]
        assert store.fetch_dispatch(job_id, owner=_LOCAL_OWNER) is not None
        peer = await _child(
            "tests.test_capture_redelivery",
            "_local_capture_process",
            0,
            tmp_path,
            "hold",
            job_id,
        )
        ready_path = tmp_path / "local-writer-ready.json"
        async with asyncio.timeout(90):
            while not ready_path.exists():
                assert peer.returncode is None, "the recovering peer exited before its native write"
                await asyncio.sleep(0.05)
        ready = json.loads(ready_path.read_text(encoding="utf-8"))
        assert ready["id"] == job_id and ready["owner"] == _LOCAL_OWNER
        partial = Path(ready["partial"])

        allow_attempt.set()
        await asyncio.wait_for(attempted.wait(), 5)
        reason = "cancel waits for the peer native writer"
        with queued_owner(_LOCAL_OWNER):
            assert await original.cancel_job(job_id, reason=reason)
        # The admission task is cancelled before it ever owns the writer fence.
        # Draining that task must not publish a terminal state for the live peer.
        await original.wait_for_job_cleanup(job_id, timeout_s=5)
        assert peer.returncode is None and unexpected_calls == []
        assert store.dispatch_cancel_reason(job_id) == reason
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CAPTURING" and record.finished_at is None
        assert partial.read_text(encoding="utf-8") == "original interrupted local attempt"
        with pytest.raises(Retry):
            with capture_writer_lock(store.db_path, job_id, retry_delay=1):
                pytest.fail("the peer lost its writer fence while native work was still running")
        events = store.read_job_events(job_id, owner=_LOCAL_OWNER)
        assert not any(
            event.get("snapshot", {}).get("state") in {"DONE", "FAILED", "CANCELLED"}
            for event in events
        )

        peer.kill()
        await asyncio.wait_for(peer.wait(), 5)
        await recovered.recover_dispatches()
        final = await _local_terminal(recovered, job_id)
        assert final["state"] == "CANCELLED" and final["error"] == reason
        states = [
            event.get("snapshot", {}).get("state")
            for event in store.read_job_events(job_id, owner=_LOCAL_OWNER)
        ]
        assert states.count("CANCELLED") == 1 and "DONE" not in states and "FAILED" not in states
        assert unexpected_calls == []
        assert partial.read_text(encoding="utf-8") == "original interrupted local attempt"
    finally:
        allow_attempt.set()
        if peer is not None and peer.returncode is None:
            peer.kill()
            await peer.wait()
        await original.shutdown()
        await recovered.shutdown()
        await peer_store.aclose()
        await store.aclose()


async def test_watchdog_automatically_recovers_local_request_outside_foreign_auth_context(tmp_path):
    from app.auth import AUTH_CONTEXT, AuthContext, current_owner
    from tests.test_job_manager import _fake_runner

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store, peer = Store(storage), Store(storage)
    original_started, recovered_started = asyncio.Event(), asyncio.Event()
    calls = []

    async def original_runner(**kwargs):
        original_started.set()
        await asyncio.Event().wait()

    async def recovered_runner(**kwargs):
        assert AUTH_CONTEXT.get() is None, "HTTP authentication must not leak into recovery"
        assert current_owner() == _LOCAL_OWNER
        request = kwargs["request"]
        for key, value in _LOCAL_OPTIONS.items():
            assert getattr(request, key) == value
        assert kwargs["config"].viewport_width == 704
        assert kwargs["config"].profile_id == "reading"
        calls.append(kwargs["job_id"])
        recovered_started.set()
        return await _fake_runner(**kwargs)

    original = JobManager(store=store, runner=original_runner, job_timeout_seconds=0)
    recovered = JobManager(store=peer, runner=recovered_runner, job_timeout_seconds=0)
    foreign = AuthContext(
        api_key_id=92,
        api_key_name="Foreign request",
        api_key_prefix="foreign",
        owner="foreign",
        rate_limit=100,
    )
    try:
        with queued_owner(_LOCAL_OWNER):
            admitted = await original.create_job(JobCreateRequest.model_validate(_LOCAL_OPTIONS))
        job_id = admitted["id"]
        await asyncio.wait_for(original_started.wait(), 5)
        await original.shutdown()
        saved = store.fetch_dispatch(job_id, owner=_LOCAL_OWNER)
        assert saved is not None
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CAPTURING"
        token = AUTH_CONTEXT.set(foreign)
        try:
            assert current_owner() == "owner:foreign"
            # Start the same background entry point used by API startup. No
            # explicit recovery call or request resubmission drives this test.
            recovered.start_watchdog()
            await asyncio.wait_for(recovered_started.wait(), 10)
            assert recovered.get_snapshot(job_id) is None
            assert not await recovered.cancel_job(job_id, reason="foreign cancellation")
        finally:
            AUTH_CONTEXT.reset(token)
        final = await _local_terminal(recovered, job_id)
        assert final["id"] == job_id and final["state"] == "DONE"
        assert calls == [job_id]
        assert store.fetch_dispatch(job_id, owner=_LOCAL_OWNER) == saved
        record = store.fetch_run(job_id)
        assert record is not None and record.owner_key == _LOCAL_OWNER
        events = store.read_job_events(job_id, owner=_LOCAL_OWNER)
        assert sum(event.get("snapshot", {}).get("state") == "DONE" for event in events) == 1
    finally:
        await original.shutdown()
        await recovered.shutdown()
        await peer.aclose()
        await store.aclose()
