"""Durable OCR-only jobs over unchanged captured browser evidence."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from sqlmodel import Session

from app.auth import current_owner, queued_owner
import app.jobs as jobs
from app.profiles import import_profile, profile_state_path
from app.queue import JobPriority, JobQueue
from app.schemas import JobCreateRequest, JobReprocessRequest
from app.store import CaptureSourceCheckpoint, StorageConfig, Store
from tests.test_capture_profiles import _state
from tests.test_job_manager import _checkpoint_fixture


async def _saved_source(tmp_path, monkeypatch, storage, *, status="DONE", profile=False, priority="normal"):
    url = "https://example.com/frozen-invoice"
    source = await _checkpoint_fixture(tmp_path, url)
    request = JobCreateRequest(
        url=url, profile_id="work" if profile else None, reuse_cache=False,
        priority=priority,
        ocr_policy="olmOCR-2-7B-1025-FP8", long_side_px=1288,
        tags=["invoice:original"], semantic_post_enabled=True, semantic_post_max_chars=4321,
    )
    storage.allocate_run(
        job_id="source", url=url, profile_id=request.profile_id, owner=current_owner(),
        tags=request.tags, started_at=datetime.now(timezone.utc),
    )

    async def capture(config):
        result = copy.deepcopy(source)
        result.manifest.profile_id = config.profile_id
        result.manifest.profile_state_sha256 = config.profile_snapshot.revision if config.profile_snapshot else None
        return result

    async def original_ocr(**kwargs):
        if status in {"FAILED", "CANCELLED"}:
            raise RuntimeError("Original OCR provider is unavailable")
        return "# Original invoice\nOriginal OCR text.", 1, 1, []

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    monkeypatch.setattr(jobs, "_run_ocr_pipeline", original_ocr)
    monkeypatch.setattr(jobs, "append_warning_log", lambda **kwargs: None)
    config = jobs._build_capture_config(request, jobs.settings_for_policy(jobs.global_settings, request.ocr_policy))
    operation = jobs.execute_capture_job(
        job_id="source", url=url, store=storage, config=config, request=request,
    )
    if status in {"FAILED", "CANCELLED"}:
        with pytest.raises(RuntimeError, match="Original OCR provider"):
            await operation
    else:
        await operation
    if status != "CAPTURING":
        storage.update_status(job_id="source", status=status, finished_at=datetime.now(timezone.utc))
    identity = storage.capture_source_identity(job_id="source", owner=current_owner())
    assert identity is not None
    digest = storage.capture_source_digest(job_id="source", owner=current_owner())
    assert digest is not None
    return request, source, identity, digest


def _forbid_browser_and_credentials(monkeypatch, manager):
    def refuse(*args, **kwargs):
        raise AssertionError("Reprocessing must use frozen pixels without browser, credentials, or result cache")

    monkeypatch.setattr(jobs, "capture_tiles", refuse)
    monkeypatch.setattr(jobs, "bind_profile_snapshot", refuse)
    monkeypatch.setattr(jobs, "read_profile", refuse)
    monkeypatch.setattr(manager, "_find_reusable_cache", refuse)


@pytest.mark.parametrize("source_status", ["DONE", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("priority_override", [None, "normal"])
async def test_reprocess_terminal_source_preserves_pixels_and_uses_new_ocr(
    tmp_path, monkeypatch, source_status, priority_override,
):
    profiles = tmp_path / "profiles"
    settings = replace(jobs.global_settings, storage=replace(jobs.global_settings.storage, profiles_root=profiles))
    monkeypatch.setattr(jobs, "global_settings", settings)
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=storage)
    entered, release = asyncio.Event(), asyncio.Event()
    with queued_owner("owner:alice"):
        try:
            profile = import_profile(profiles, "work", _state("saved-secret"), expected_revision=None)
            request, source, source_identity, digest = await _saved_source(
                tmp_path, monkeypatch, storage, status=source_status, profile=True, priority="high",
            )
            record = storage.fetch_run("source")
            assert record is not None
            source_root = Path(record.cache_path)
            before = {path.relative_to(source_root): path.read_bytes() for path in source_root.rglob("*") if path.is_file()}
            storage.set_tags(job_id="source", tags=["invoice:latest"])
            profile_path = profile_state_path(profiles, "work")
            profile_path.rename(profile_path.with_name("retained-credentials.json"))
            _forbid_browser_and_credentials(monkeypatch, manager)

            resolve_policy = jobs.resolve_model_policy

            def smaller_model(name):
                return resolve_policy(name).model_copy(update={"long_side_px": 100})

            # The actual saved PNG fits. Its original capture tile policy is
            # larger, and the browser overlap is irrelevant to OCR-only work.
            monkeypatch.setattr(jobs, "resolve_model_policy", smaller_model)

            async def new_ocr(**kwargs):
                capture = kwargs["capture_result"]
                target_request = kwargs["request"]
                assert kwargs["config"].profile_snapshot is None
                assert kwargs["config"].long_side_px == 100
                assert capture.tiles[0].png_bytes == source.tiles[0].png_bytes
                assert capture.tiles[0].source_rect == source.tiles[0].source_rect
                assert capture.dom_snapshot == source.dom_snapshot
                assert capture.dom_overlay == source.dom_overlay
                assert capture.abandoned_tiles[0].png_bytes == source.abandoned_tiles[0].png_bytes
                assert capture.manifest.profile_state_sha256 == profile.revision
                assert capture.manifest.source_capture_job_id == "source"
                assert capture.manifest.capture_reused is True
                assert capture.manifest.backend_id is None
                assert capture.manifest.ocr_batches == []
                assert target_request.url == request.url and target_request.profile_id == request.profile_id
                assert target_request.long_side_px == 1288
                assert target_request.reuse_cache is False
                assert target_request.tags == ["invoice:latest"]
                assert target_request.ocr_policy == "olmOCR-2-7B-1025"
                assert target_request.semantic_post_enabled is False
                assert target_request.semantic_post_max_chars == 1200
                assert target_request.priority == (priority_override or "high")
                entered.set()
                await release.wait()
                capture.manifest.backend_id = "new-ocr-backend"
                capture.manifest.backend_mode = "openai-compatible"
                capture.manifest.hardware_path = "remote"
                capture.manifest.fallback_chain = ["new-ocr-backend"]
                return "# Reprocessed invoice\nInvoice 7319.", 2, 3, []

            monkeypatch.setattr(jobs, "_run_ocr_pipeline", new_ocr)
            result = await manager.reprocess_job("source", JobReprocessRequest(
                ocr_policy="olmOCR-2-7B-1025", semantic_post_enabled=False, semantic_post_max_chars=1200,
                priority=priority_override,
            ))
            target = result["new_job_id"]
            assert result["original_job_id"] == "source" and target != "source"
            assert result["source_checkpoint_sha256"] == digest
            await asyncio.wait_for(entered.wait(), 5)
            wrapper = manager._dispatch_tasks[target]
            release.set()
            await asyncio.wait_for(wrapper, 5)
            snapshot = manager.get_snapshot(target)
            assert snapshot is not None and snapshot["state"] == "DONE"
            manifest = storage.read_manifest(target)
            target_identity = storage.capture_source_identity(job_id=target, owner="owner:alice")
            assert target_identity is not None
            assert target_identity["reprocess_source_sha256"] == digest
            assert target_identity["profile_state_sha256"] == profile.revision
            assert manifest["cache_seed"] == target_identity["capture_cache_seed"]
            assert manifest["cache_seed"] != source_identity["capture_cache_seed"]
            assert manifest["request_options"] == target_identity["request"]
            assert manifest["source_checkpoint_sha256"] == digest
            assert manifest["source_capture_job_id"] == "source"
            assert manifest["long_side_px"] == source.manifest.long_side_px
            assert manifest["cft_version"] == source.manifest.cft_version
            assert manifest["backend_id"] == "new-ocr-backend"
            assert manifest["artifact_sha256"]
            assert "Invoice 7319." in storage.read_markdown(target)
            assert {path.relative_to(source_root): path.read_bytes() for path in source_root.rglob("*") if path.is_file()} == before
            with Session(storage.engine) as session:
                original_checkpoint = session.get(CaptureSourceCheckpoint, "source")
                target_checkpoint = session.get(CaptureSourceCheckpoint, target)
                assert original_checkpoint is not None and target_checkpoint is not None
                assert original_checkpoint.artifact_root != target_checkpoint.artifact_root
                original_descriptor = storage.config.cache_root / original_checkpoint.artifact_root / "capture.json"
                target_descriptor = storage.config.cache_root / target_checkpoint.artifact_root / "capture.json"
                assert original_descriptor.read_bytes() == target_descriptor.read_bytes()
            final_source = storage.fetch_run("source")
            assert final_source is not None and final_source.status == source_status
        finally:
            release.set()
            await manager.shutdown()
            await storage.aclose()


@pytest.mark.parametrize("reason", ["legacy", "active", "corrupt", "owner", "model_limit"])
async def test_reprocess_refuses_unusable_sources_without_browser_fallback(tmp_path, monkeypatch, reason):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=storage)
    try:
        if reason == "legacy":
            storage.allocate_run(job_id="source", url="https://example.com/legacy", started_at=datetime.now(timezone.utc))
            storage.update_status(job_id="source", status="DONE", finished_at=datetime.now(timezone.utc))
        else:
            await _saved_source(tmp_path, monkeypatch, storage, status="CAPTURING" if reason == "active" else "DONE")
        if reason == "corrupt":
            with Session(storage.engine) as session:
                checkpoint = session.get(CaptureSourceCheckpoint, "source")
                assert checkpoint is not None
                source_root = storage.config.cache_root / checkpoint.artifact_root
            png = next(source_root.rglob("*.png"))
            png.write_bytes(png.read_bytes() + b"corrupt")
        if reason == "model_limit":
            resolve_policy = jobs.resolve_model_policy
            monkeypatch.setattr(jobs, "resolve_model_policy", lambda name: resolve_policy(name).model_copy(update={"long_side_px": 50}))
        _forbid_browser_and_credentials(monkeypatch, manager)
        if reason == "owner":
            with queued_owner("owner:bob"), pytest.raises(KeyError):
                await manager.reprocess_job("source", JobReprocessRequest())
        else:
            with pytest.raises(ValueError, match="checkpoint|finished|policy limit"):
                await manager.reprocess_job("source", JobReprocessRequest())
        assert storage.pending_dispatches(backend="local") == []
        assert storage.pending_dispatches(backend="redis") == []
    finally:
        await manager.shutdown()
        await storage.aclose()


@pytest.mark.parametrize("delivery_outage", [False, True])
async def test_reprocess_redis_admission_owns_evidence_before_delivery(tmp_path, monkeypatch, delivery_outage):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = create_autospec(JobQueue, instance=True)
    manager = jobs.JobManager(store=storage, dispatch_queue=queue)
    worker = jobs.JobManager(store=storage)
    try:
        request, source, _, digest = await _saved_source(tmp_path, monkeypatch, storage, priority="critical")
        _forbid_browser_and_credentials(monkeypatch, manager)
        _forbid_browser_and_credentials(monkeypatch, worker)

        async def enqueue(*args, **kwargs):
            target = kwargs["job_id"]
            assert kwargs["priority"] == JobPriority.CRITICAL
            assert storage.capture_source_digest(job_id=target, owner=None) == digest
            identity = storage.capture_source_identity(job_id=target, owner=None)
            assert identity is not None and identity["request"] == kwargs["request_options"]
            if delivery_outage:
                raise ConnectionError("Redis delivery unavailable")

        async def new_ocr(**kwargs):
            assert kwargs["capture_result"].tiles[0].png_bytes == source.tiles[0].png_bytes
            return "# Reprocessed from durable Redis admission", 1, 1, []

        queue.enqueue.side_effect = enqueue
        monkeypatch.setattr(jobs, "_run_ocr_pipeline", new_ocr)
        response = await manager.reprocess_job("source", JobReprocessRequest())
        target = response["new_job_id"]
        assert response["state"] == "QUEUED"
        queue.enqueue.assert_awaited_once()
        saved = storage.fetch_dispatch(job_id=target, owner=None)
        assert saved is not None and saved[0]["reuse_cache"] is False
        target_identity = storage.capture_source_identity(job_id=target, owner=None)
        assert target_identity is not None
        target_request = JobCreateRequest.model_validate(saved[0])
        settings = jobs.settings_for_policy(jobs.global_settings, target_request.ocr_policy)
        config = jobs._build_reprocess_config(target_request, settings)
        ordinary_seed = jobs._build_cache_seed(config=config, settings=settings)
        assert ordinary_seed != target_identity["capture_cache_seed"]
        result = await worker.run_queued_capture(
            target, target_request, retry=True, cache_key=saved[1], recover_interrupted=True,
        )
        assert result["state"] == "DONE" and result["url"] == request.url
        assert storage.read_manifest(target)["source_checkpoint_sha256"] == digest
        events = storage.read_job_events(job_id=target, owner=None)
        assert sum(event.get("snapshot", {}).get("state") == "DONE" for event in events) == 1
    finally:
        await manager.shutdown()
        await worker.shutdown()
        await storage.aclose()


async def test_queued_reprocess_cancellation_exposes_source_without_starting_ocr(tmp_path, monkeypatch):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = create_autospec(JobQueue, instance=True)
    manager = jobs.JobManager(store=storage, dispatch_queue=queue)
    cold = jobs.JobManager(store=storage)
    try:
        _, source, _, digest = await _saved_source(tmp_path, monkeypatch, storage)
        _forbid_browser_and_credentials(monkeypatch, manager)

        async def refuse_ocr(**kwargs):
            raise AssertionError("Queued cancellation must not enter OCR")

        monkeypatch.setattr(jobs, "_run_ocr_pipeline", refuse_ocr)
        result = await manager.reprocess_job("source", JobReprocessRequest(semantic_post_enabled=False))
        target = result["new_job_id"]
        assert result["state"] == "QUEUED"
        assert await manager.cancel_job(target)
        for reader in (manager, cold):
            await reader.restore_job_history(target)
            snapshot = reader.get_snapshot(target)
            assert snapshot is not None and snapshot["state"] == "CANCELLED"
            assert snapshot["manifest"]["source_checkpoint_sha256"] == digest
            assert snapshot["manifest"]["capture_reused"] is True
            options = snapshot["manifest"]["request_options"]
            assert isinstance(options, dict) and options["semantic_post_enabled"] is False
            assert snapshot["artifacts"]
        assert storage.dom_snapshot_path(job_id=target).read_bytes() == source.dom_snapshot
        assert storage.read_dom_overlay(target) == source.dom_overlay
        assert all(event.get("snapshot", {}).get("state") != "DONE" for event in manager.get_events(target))
    finally:
        await manager.shutdown()
        await cold.shutdown()
        await storage.aclose()


async def test_reprocess_shared_queue_capacity_refuses_before_copying_source(tmp_path, monkeypatch):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = create_autospec(JobQueue, instance=True)
    manager = jobs.JobManager(store=storage, dispatch_queue=queue, max_active_jobs=1, max_waiting_jobs=0)
    try:
        await _saved_source(tmp_path, monkeypatch, storage)
        _forbid_browser_and_credentials(monkeypatch, manager)
        first = await manager.reprocess_job("source", JobReprocessRequest())
        assert first["state"] == "QUEUED"
        retained_files = set(storage.config.cache_root.rglob("*"))
        with pytest.raises(jobs.JobCapacityError, match="Capture queue unavailable"):
            await manager.reprocess_job("source", JobReprocessRequest())
        assert set(storage.config.cache_root.rglob("*")) == retained_files
        queue.enqueue.assert_awaited_once()
        assert len(storage.pending_dispatches(backend="redis")) == 1
    finally:
        await manager.shutdown()
        await storage.aclose()
