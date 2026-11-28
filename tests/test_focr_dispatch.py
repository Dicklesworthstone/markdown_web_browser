"""Verify that local OCR intent survives dispatch to a differently configured worker."""

from dataclasses import replace
from datetime import datetime
from typing import Any, cast

import pytest

from app import focr, jobs
from app.jobs import JobManager
from app.schemas import JobCreateRequest
from app.settings import get_settings
from app.store import StorageConfig, Store
from tests.test_job_manager import _fake_runner


async def test_default_local_ocr_survives_dispatch_and_replay(tmp_path, monkeypatch):
    settings = get_settings()
    worker = replace(
        settings,
        browser=replace(settings.browser, long_side_px=1024),
        ocr=replace(settings.ocr, backend="auto", focr_model="unlimited-ocr"),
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
    store.allocate_run(job_id="fixture", url=url, started_at=datetime.now())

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
        assert submitted == [("unlimited-ocr", [first["job_id"] + "-tile-0000"])]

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
