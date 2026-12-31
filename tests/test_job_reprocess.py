"""Durable OCR-only jobs over unchanged captured browser evidence."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from sqlmodel import Session

from app.auth import ResourceOwner, claim_resource, current_owner, queued_owner
import app.jobs as jobs
from app.profiles import import_profile, profile_state_path
from app.queue import JobPriority, JobQueue
from app.schemas import JobCreateRequest, JobReprocessRequest
from app.store import CaptureDispatch, CaptureSourceCheckpoint, RunRecord, StorageConfig, Store
from tests.test_capture_profiles import _state
from tests.test_job_manager import _checkpoint_fixture


async def _saved_source(
    tmp_path, monkeypatch, storage, *, status="DONE", profile=False, priority="normal"
):
    url = "https://example.com/frozen-invoice"
    source = await _checkpoint_fixture(tmp_path, url)
    request = JobCreateRequest(
        url=url,
        profile_id="work" if profile else None,
        reuse_cache=False,
        priority=priority,
        ocr_policy="olmOCR-2-7B-1025-FP8",
        long_side_px=1288,
        tags=["invoice:original"],
        semantic_post_enabled=True,
        semantic_post_max_chars=4321,
    )
    storage.allocate_run(
        job_id="source",
        url=url,
        profile_id=request.profile_id,
        owner=current_owner(),
        tags=request.tags,
        started_at=datetime.now(timezone.utc),
    )

    async def capture(config):
        result = copy.deepcopy(source)
        result.manifest.profile_id = config.profile_id
        result.manifest.profile_state_sha256 = (
            config.profile_snapshot.revision if config.profile_snapshot else None
        )
        return result

    async def original_ocr(**kwargs):
        if status in {"FAILED", "CANCELLED"}:
            raise RuntimeError("Original OCR provider is unavailable")
        return "# Original invoice\nOriginal OCR text.", 1, 1, []

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    monkeypatch.setattr(jobs, "_run_ocr_pipeline", original_ocr)
    monkeypatch.setattr(jobs, "append_warning_log", lambda **kwargs: None)
    config = jobs._build_capture_config(
        request, jobs.settings_for_policy(jobs.global_settings, request.ocr_policy)
    )
    operation = jobs.execute_capture_job(
        job_id="source",
        url=url,
        store=storage,
        config=config,
        request=request,
    )
    if status in {"FAILED", "CANCELLED"}:
        with pytest.raises(RuntimeError, match="Original OCR provider"):
            await operation
    else:
        await operation
    if status != "CAPTURING":
        storage.update_status(
            job_id="source", status=status, finished_at=datetime.now(timezone.utc)
        )
    identity = storage.capture_source_identity(job_id="source", owner=current_owner())
    assert identity is not None
    digest = storage.capture_source_digest(job_id="source", owner=current_owner())
    assert digest is not None
    return request, source, identity, digest


def _forbid_browser_and_credentials(monkeypatch, manager):
    def refuse(*args, **kwargs):
        raise AssertionError(
            "Reprocessing must use frozen pixels without browser, credentials, or result cache"
        )

    monkeypatch.setattr(jobs, "capture_tiles", refuse)
    monkeypatch.setattr(jobs, "bind_profile_snapshot", refuse)
    monkeypatch.setattr(jobs, "read_profile", refuse)
    monkeypatch.setattr(manager, "_find_reusable_cache", refuse)


async def _cache_alias_fixture(tmp_path, monkeypatch, storage, manager, *, profile=False):
    settings = jobs.global_settings
    monkeypatch.setattr(
        jobs,
        "global_settings",
        replace(
            settings,
            browser=replace(settings.browser, cft_version="chrome-130", browser_transport="cdp"),
            ocr=replace(settings.ocr, local_url=""),
            storage=replace(settings.storage, profiles_root=tmp_path / "profiles"),
        ),
    )
    if profile:
        import_profile(
            tmp_path / "profiles", "work", _state("saved-secret"), expected_revision=None
        )
    request, source, identity, digest = await _saved_source(
        tmp_path,
        monkeypatch,
        storage,
        profile=profile,
        priority="high",
    )
    if current_owner() is not None:
        claim_resource(storage, resource="job:source")

    async def refuse_capture(config):
        raise AssertionError("A matching cache hit must reuse the completed capture")

    monkeypatch.setattr(jobs, "capture_tiles", refuse_capture)
    aliases = []
    for priority, url in (("normal", request.url), ("low", "https://EXAMPLE.com/frozen-invoice")):
        clone = await manager.create_job(
            request.model_copy(
                update={
                    "url": url,
                    "reuse_cache": True,
                    "priority": priority,
                    "tags": ["cache:accepted"],
                }
            )
        )
        assert clone["state"] == "DONE" and clone["cache_hit"] is True
        assert clone["cache_source_job_id"] == (aliases[-1]["id"] if aliases else "source")
        assert storage.capture_source_identity(job_id=clone["id"], owner=current_owner()) is None
        aliases.append(clone)
    return request, source, identity, digest, aliases


@pytest.mark.parametrize("remote", [False, True])
async def test_reprocess_existing_chained_cache_hits_preserves_accepted_request_and_frozen_source(
    tmp_path,
    monkeypatch,
    remote,
):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    storage = Store(config)
    original = jobs.JobManager(store=storage)
    queue = create_autospec(JobQueue, instance=True) if remote else None
    recovered_store = Store(config)
    recovered = jobs.JobManager(store=recovered_store, dispatch_queue=queue)
    worker = jobs.JobManager(store=recovered_store)
    entered, release = asyncio.Event(), asyncio.Event()
    with queued_owner("owner:alice"):
        try:
            _, source, identity, digest, aliases = await _cache_alias_fixture(
                tmp_path,
                monkeypatch,
                storage,
                original,
                profile=True,
            )
            alias = aliases[-1]
            storage.set_tags(job_id=alias["id"], tags=["cache:latest"])
            record = storage.fetch_run(alias["id"])
            assert record is not None and record.cache_key is not None
            storage.invalidate_cache_key(record.cache_key)
            with Session(storage.engine) as session:
                for source_id in ("source", *(clone["id"] for clone in aliases)):
                    expired = session.get(RunRecord, source_id)
                    assert expired is not None
                    expired.purge_at = datetime.now(timezone.utc) - timedelta(days=1)
                    session.add(expired)
                session.commit()
            source_root = Path(record.cache_path)
            before = {
                path.relative_to(source_root): path.read_bytes()
                for path in source_root.rglob("*")
                if path.is_file()
            }
            await original.shutdown()
            await storage.aclose()
            credential = profile_state_path(tmp_path / "profiles", "work")
            credential.rename(credential.with_name("retained-credentials.json"))
            _forbid_browser_and_credentials(monkeypatch, recovered)
            _forbid_browser_and_credentials(monkeypatch, worker)

            async def reprocess_ocr(**kwargs):
                capture, request = kwargs["capture_result"], kwargs["request"]
                assert capture.tiles[0].png_bytes == source.tiles[0].png_bytes
                assert capture.tiles[0].source_rect == source.tiles[0].source_rect
                assert capture.abandoned_tiles[0].png_bytes == source.abandoned_tiles[0].png_bytes
                assert (
                    capture.dom_snapshot == source.dom_snapshot
                    and capture.dom_overlay == source.dom_overlay
                )
                assert capture.manifest.profile_state_sha256 == identity["profile_state_sha256"]
                assert capture.manifest.source_capture_job_id == "source"
                assert request.url == alias["url"]
                assert request.priority == "low" and request.tags == ["cache:latest"]
                assert request.reuse_cache is False and request.semantic_post_enabled is False
                assert kwargs["config"].profile_snapshot is None
                entered.set()
                await release.wait()
                return "# Cache-hit invoice\nReprocessed frozen pixels.", 1, 1, []

            monkeypatch.setattr(jobs, "_run_ocr_pipeline", reprocess_ocr)
            response = await recovered.reprocess_job(
                alias["id"], JobReprocessRequest(semantic_post_enabled=False)
            )
            target = response["new_job_id"]
            assert response["original_job_id"] == alias["id"]
            assert (
                response["url"] == alias["url"] and response["source_checkpoint_sha256"] == digest
            )
            with Session(recovered_store.engine) as session:
                original_checkpoint = session.get(CaptureSourceCheckpoint, "source")
                target_checkpoint = session.get(CaptureSourceCheckpoint, target)
                assert original_checkpoint is not None and target_checkpoint is not None
                assert target_checkpoint.artifact_root != original_checkpoint.artifact_root
                assert session.get(CaptureSourceCheckpoint, alias["id"]) is None
            if remote:
                assert queue is not None
                queue.enqueue.assert_awaited_once()
                assert queue.enqueue.call_args.kwargs["priority"] == JobPriority.LOW
                # Once admitted, the new job owns its source even if the shared
                # cached directory is no longer available to the original jobs.
                retained_root = source_root.with_name(source_root.name + "-retained")
                source_root.rename(retained_root)
                saved = recovered_store.fetch_dispatch(job_id=target, owner="owner:alice")
                assert saved is not None
                task = asyncio.create_task(
                    worker.run_queued_capture(
                        target,
                        JobCreateRequest.model_validate(saved[0]),
                        retry=True,
                        cache_key=saved[1],
                        recover_interrupted=True,
                    )
                )
            else:
                retained_root = source_root
                task = recovered._dispatch_tasks[target]
            await asyncio.wait_for(entered.wait(), 5)
            release.set()
            await asyncio.wait_for(task, 5)
            final = worker.get_snapshot(target) if remote else recovered.get_snapshot(target)
            assert final is not None and final["state"] == "DONE"
            manifest = recovered_store.read_manifest(target)
            assert manifest["request_options"]["priority"] == "low"
            assert manifest["request_options"]["url"] == alias["url"]
            assert manifest["request_options"]["tags"] == ["cache:latest"]
            assert manifest["source_checkpoint_sha256"] == digest
            assert (
                manifest["source_capture_job_id"] == "source" and manifest["capture_reused"] is True
            )
            assert "Reprocessed frozen pixels" in recovered_store.read_markdown(target)
            assert {
                path.relative_to(retained_root): path.read_bytes()
                for path in retained_root.rglob("*")
                if path.is_file()
            } == before
            for clone in aliases:
                stored_clone = recovered_store.fetch_run(clone["id"])
                assert (
                    stored_clone is not None
                    and stored_clone.status == "DONE"
                    and stored_clone.cache_hit
                )
        finally:
            release.set()
            await original.shutdown()
            await recovered.shutdown()
            await worker.shutdown()
            await recovered_store.aclose()
            await storage.aclose()


@pytest.mark.parametrize(
    "reason",
    [
        "corrupt_pixels",
        "missing_pixels",
        "foreign_owner",
        "foreign_grant",
        "cycle",
        "missing_source",
        "legacy_request",
        "missing_checkpoint",
        "request_url",
        "request_priority",
        "cache_key",
        "url",
        "profile",
        "root",
        "manifest",
        "active_source",
        "model_limit",
        "source_marker",
    ],
)
async def test_reprocess_cache_hits_refuses_conflicting_or_unavailable_evidence(
    tmp_path,
    monkeypatch,
    reason,
):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = create_autospec(JobQueue, instance=True)
    manager = jobs.JobManager(store=storage, dispatch_queue=queue)
    with queued_owner("owner:alice"):
        try:
            _, _, identity, _, aliases = await _cache_alias_fixture(
                tmp_path, monkeypatch, storage, manager
            )
            selected = aliases[-1]["id"]
            if reason == "legacy_request":
                source = storage.fetch_run(selected)
                assert source is not None
                storage.register_cached_run(
                    job_id="legacy-alias", source=source, owner="owner:alice"
                )
                selected = "legacy-alias"
            elif reason in {"corrupt_pixels", "missing_pixels"}:
                with Session(storage.engine) as session:
                    checkpoint = session.get(CaptureSourceCheckpoint, "source")
                    assert checkpoint is not None
                    root = storage.config.cache_root / checkpoint.artifact_root
                if reason == "corrupt_pixels":
                    image = next(root.rglob("*.png"))
                    image.write_bytes(image.read_bytes() + b"corruption")
                else:
                    root.rename(root.with_name(root.name + "-retained"))
            elif reason == "model_limit":
                resolve_policy = jobs.resolve_model_policy
                monkeypatch.setattr(
                    jobs,
                    "resolve_model_policy",
                    lambda name: resolve_policy(name).model_copy(update={"long_side_px": 50}),
                )
            else:
                with Session(storage.engine) as session:
                    intermediate = session.get(RunRecord, aliases[0]["id"])
                    assert intermediate is not None
                    if reason == "foreign_owner":
                        intermediate.owner_key = "owner:bob"
                    elif reason == "foreign_grant":
                        grant = session.get(ResourceOwner, "job:source")
                        assert grant is not None
                        grant.owner_key = "owner:bob"
                        session.add(grant)
                    elif reason == "cycle":
                        intermediate.cache_source_job_id = selected
                    elif reason == "missing_source":
                        intermediate.cache_source_job_id = "missing-source"
                    elif reason == "missing_checkpoint":
                        source = session.get(RunRecord, "source")
                        assert source is not None
                        legacy = RunRecord(**source.model_dump())
                        legacy.id = "legacy-source"
                        session.add(legacy)
                        session.add(
                            ResourceOwner(resource="job:legacy-source", owner_key="owner:alice")
                        )
                        intermediate.cache_source_job_id = "legacy-source"
                    elif reason in {"request_url", "request_priority"}:
                        dispatch = session.get(CaptureDispatch, selected)
                        assert dispatch is not None
                        change = (
                            {"url": "https://other.example/changed"}
                            if reason == "request_url"
                            else {"priority": 42}
                        )
                        dispatch.request = {**dispatch.request, **change}
                        session.add(dispatch)
                    elif reason == "cache_key":
                        intermediate.cache_key = "0" * 64
                    elif reason == "url":
                        intermediate.url = "https://example.com/different-route"
                    elif reason == "profile":
                        intermediate.profile_id = "different-profile"
                    elif reason == "root":
                        intermediate.cache_path += "-changed"
                    elif reason == "manifest":
                        intermediate.manifest_path += "-changed"
                    elif reason == "active_source":
                        source = session.get(RunRecord, "source")
                        assert source is not None
                        source.status = "CAPTURING"
                        session.add(source)
                    elif reason == "source_marker":
                        session.add(
                            CaptureDispatch(
                                job_id="source",
                                request=identity["request"],
                                cache_key=identity["capture_cache_key"],
                                backend="local",
                                reprocess_source_sha256="0" * 64,
                            )
                        )
                    session.add(intermediate)
                    session.commit()
            before = set(storage.config.cache_root.rglob("*"))
            _forbid_browser_and_credentials(monkeypatch, manager)

            async def refuse_ocr(**kwargs):
                raise AssertionError("An unusable cached source must not start OCR")

            monkeypatch.setattr(jobs, "_run_ocr_pipeline", refuse_ocr)
            expected = (
                KeyError
                if reason in {"foreign_owner", "foreign_grant", "missing_source"}
                else ValueError
            )
            with pytest.raises(expected) as error:
                await manager.reprocess_job(selected, JobReprocessRequest())
            if reason == "legacy_request":
                assert "retained accepted request" in str(error.value)
            assert set(storage.config.cache_root.rglob("*")) == before
            assert storage.pending_dispatches(backend="redis") == []
            assert storage.pending_dispatches(backend="local") == []
            queue.enqueue.assert_not_awaited()
        finally:
            await manager.shutdown()
            await storage.aclose()


@pytest.mark.parametrize("boundary", ["before_prepare", "after_prepare"])
@pytest.mark.parametrize("change", ["request", "chain", "grant"])
async def test_reprocess_cache_provenance_is_fenced_before_copy_and_at_admission(
    tmp_path,
    monkeypatch,
    boundary,
    change,
):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = create_autospec(JobQueue, instance=True)
    manager = jobs.JobManager(store=storage, dispatch_queue=queue)
    with queued_owner("owner:alice"):
        try:
            _, _, _, _, aliases = await _cache_alias_fixture(
                tmp_path, monkeypatch, storage, manager
            )
            selected = aliases[-1]["id"]
            original_prepare = storage.prepare_capture_source_admission
            prepared_targets = []

            def mutate_source():
                with Session(storage.engine) as session:
                    if change == "request":
                        dispatch = session.get(CaptureDispatch, selected)
                        assert dispatch is not None
                        dispatch.request = {**dispatch.request, "priority": "critical"}
                        session.add(dispatch)
                    elif change == "chain":
                        source = session.get(RunRecord, selected)
                        assert source is not None
                        # This is another valid path to the same bytes. The
                        # admission must still belong to the provenance read.
                        source.cache_source_job_id = "source"
                        session.add(source)
                    else:
                        grant = session.get(ResourceOwner, "job:source")
                        assert grant is not None
                        grant.owner_key = "owner:bob"
                        session.add(grant)
                    session.commit()

            def interrupted_prepare(**kwargs):
                if boundary == "before_prepare":
                    mutate_source()
                prepared = original_prepare(**kwargs)
                prepared_targets.append(prepared)
                if boundary == "after_prepare":
                    mutate_source()
                return prepared

            monkeypatch.setattr(storage, "prepare_capture_source_admission", interrupted_prepare)
            _forbid_browser_and_credentials(monkeypatch, manager)
            expected = (
                KeyError if change == "grant" and boundary == "before_prepare" else ValueError
            )
            with pytest.raises(expected):
                await manager.reprocess_job(selected, JobReprocessRequest())
            assert len(prepared_targets) == (1 if boundary == "after_prepare" else 0)
            for prepared in prepared_targets:
                assert storage.fetch_run(prepared.run.id) is None
                assert not storage.has_dispatch(prepared.run.id)
                assert storage.read_job_events(prepared.run.id, owner="owner:alice") == []
                with Session(storage.engine) as session:
                    assert session.get(CaptureSourceCheckpoint, prepared.run.id) is None
                assert (
                    storage.config.cache_root / prepared.checkpoint.artifact_root / "capture.json"
                ).is_file()
            assert storage.pending_dispatches(backend="redis") == []
            queue.enqueue.assert_not_awaited()
        finally:
            await manager.shutdown()
            await storage.aclose()


@pytest.mark.parametrize("source_status", ["DONE", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("priority_override", [None, "normal"])
async def test_reprocess_terminal_source_preserves_pixels_and_uses_new_ocr(
    tmp_path,
    monkeypatch,
    source_status,
    priority_override,
):
    profiles = tmp_path / "profiles"
    settings = replace(
        jobs.global_settings, storage=replace(jobs.global_settings.storage, profiles_root=profiles)
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=storage)
    entered, release = asyncio.Event(), asyncio.Event()
    with queued_owner("owner:alice"):
        try:
            profile = import_profile(
                profiles, "work", _state("saved-secret"), expected_revision=None
            )
            request, source, source_identity, digest = await _saved_source(
                tmp_path,
                monkeypatch,
                storage,
                status=source_status,
                profile=True,
                priority="high",
            )
            record = storage.fetch_run("source")
            assert record is not None
            source_root = Path(record.cache_path)
            before = {
                path.relative_to(source_root): path.read_bytes()
                for path in source_root.rglob("*")
                if path.is_file()
            }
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
                assert (
                    target_request.url == request.url
                    and target_request.profile_id == request.profile_id
                )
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
            result = await manager.reprocess_job(
                "source",
                JobReprocessRequest(
                    ocr_policy="olmOCR-2-7B-1025",
                    semantic_post_enabled=False,
                    semantic_post_max_chars=1200,
                    priority=priority_override,
                ),
            )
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
            assert {
                path.relative_to(source_root): path.read_bytes()
                for path in source_root.rglob("*")
                if path.is_file()
            } == before
            with Session(storage.engine) as session:
                original_checkpoint = session.get(CaptureSourceCheckpoint, "source")
                target_checkpoint = session.get(CaptureSourceCheckpoint, target)
                assert original_checkpoint is not None and target_checkpoint is not None
                assert original_checkpoint.artifact_root != target_checkpoint.artifact_root
                original_descriptor = (
                    storage.config.cache_root / original_checkpoint.artifact_root / "capture.json"
                )
                target_descriptor = (
                    storage.config.cache_root / target_checkpoint.artifact_root / "capture.json"
                )
                assert original_descriptor.read_bytes() == target_descriptor.read_bytes()
            final_source = storage.fetch_run("source")
            assert final_source is not None and final_source.status == source_status
        finally:
            release.set()
            await manager.shutdown()
            await storage.aclose()


@pytest.mark.parametrize("reason", ["legacy", "active", "corrupt", "owner", "model_limit"])
async def test_reprocess_refuses_unusable_sources_without_browser_fallback(
    tmp_path, monkeypatch, reason
):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=storage)
    try:
        if reason == "legacy":
            storage.allocate_run(
                job_id="source",
                url="https://example.com/legacy",
                started_at=datetime.now(timezone.utc),
            )
            storage.update_status(
                job_id="source", status="DONE", finished_at=datetime.now(timezone.utc)
            )
        else:
            await _saved_source(
                tmp_path, monkeypatch, storage, status="CAPTURING" if reason == "active" else "DONE"
            )
        if reason == "corrupt":
            with Session(storage.engine) as session:
                checkpoint = session.get(CaptureSourceCheckpoint, "source")
                assert checkpoint is not None
                source_root = storage.config.cache_root / checkpoint.artifact_root
            png = next(source_root.rglob("*.png"))
            png.write_bytes(png.read_bytes() + b"corrupt")
        if reason == "model_limit":
            resolve_policy = jobs.resolve_model_policy
            monkeypatch.setattr(
                jobs,
                "resolve_model_policy",
                lambda name: resolve_policy(name).model_copy(update={"long_side_px": 50}),
            )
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
async def test_reprocess_redis_admission_owns_evidence_before_delivery(
    tmp_path, monkeypatch, delivery_outage
):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = create_autospec(JobQueue, instance=True)
    manager = jobs.JobManager(store=storage, dispatch_queue=queue)
    worker = jobs.JobManager(store=storage)
    try:
        request, source, _, digest = await _saved_source(
            tmp_path, monkeypatch, storage, priority="critical"
        )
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
            target,
            target_request,
            retry=True,
            cache_key=saved[1],
            recover_interrupted=True,
        )
        assert result["state"] == "DONE" and result["url"] == request.url
        assert storage.read_manifest(target)["source_checkpoint_sha256"] == digest
        events = storage.read_job_events(job_id=target, owner=None)
        assert sum(event.get("snapshot", {}).get("state") == "DONE" for event in events) == 1
    finally:
        await manager.shutdown()
        await worker.shutdown()
        await storage.aclose()


async def test_queued_reprocess_cancellation_exposes_source_without_starting_ocr(
    tmp_path, monkeypatch
):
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
        result = await manager.reprocess_job(
            "source", JobReprocessRequest(semantic_post_enabled=False)
        )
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
        assert all(
            event.get("snapshot", {}).get("state") != "DONE" for event in manager.get_events(target)
        )
    finally:
        await manager.shutdown()
        await cold.shutdown()
        await storage.aclose()


async def test_reprocess_shared_queue_capacity_refuses_before_copying_source(tmp_path, monkeypatch):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    queue = create_autospec(JobQueue, instance=True)
    manager = jobs.JobManager(
        store=storage, dispatch_queue=queue, max_active_jobs=1, max_waiting_jobs=0
    )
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
