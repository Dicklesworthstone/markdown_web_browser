from __future__ import annotations

import asyncio
import copy
import hashlib
import sys
import types
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any, cast
from pathlib import Path
from threading import Event, Lock

from dataclasses import replace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # pragma: no cover
    sys.path.append(str(ROOT))

from app.capture import (  # noqa: E402
    CaptureConfig,
    CaptureManifest,
    CaptureResult,
    ScrollPolicy,
    SweepStats,
)


import app.jobs as jobs_module  # noqa: E402
from app.jobs import JobManager, JobState  # noqa: E402
from app.auth import AUTH_CONTEXT, AuthContext  # noqa: E402
from app.schemas import JobCreateRequest  # noqa: E402
from app.store import StorageConfig, Store  # noqa: E402
from app.ocr_client import OCRBatchTelemetry, OCRQuotaStatus, SubmitTilesResult  # noqa: E402
from app.tiler import TileSlice  # noqa: E402


_FIXTURE_TILE_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000064000000640802000000ff800203"
    "0000000970485973000003e8000003e801b57b526b0000003449444154789cedc1"
    "010d000000c2a0f74f6d0e37a000000000000000000000000000000000000000"
    "00000000000000000000000000ba31759400017b98d2ac0000000049454e44ae426082"
)


async def _fake_runner(
    *, job_id: str, url: str, store: Store, config=None, request=None, write_markdown: bool = True
):  # noqa: ANN001
    manifest = CaptureManifest(
        url=url,
        cft_label="Stable-1",
        cft_version="chrome-130",
        playwright_channel="chrome",
        playwright_version="1.55.0",
        browser_transport="cdp",
        screenshot_style_hash="demo",
        viewport_width=1280,
        viewport_height=2000,
        device_scale_factor=2,
        long_side_px=1288,
        capture_ms=100,
        tiles_total=1,
        scroll_policy=ScrollPolicy(
            settle_ms=300,
            max_steps=10,
            viewport_overlap_px=120,
            viewport_step_px=1080,
        ),
        sweep_stats=SweepStats(
            sweep_count=1,
            total_scroll_height=2000,
            shrink_events=0,
            retry_attempts=0,
            overlap_pairs=0,
            overlap_match_ratio=0.0,
        ),
        user_agent="Demo",
        shrink_retry_limit=2,
        blocklist_version="demo",
        blocklist_hits={},
        warnings=[],
        overlap_match_ratio=0.0,
        validation_failures=[],
        ocr_ms=1200,
        stitch_ms=300,
        ocr_batches=[
            {
                "tile_ids": [f"{job_id}-tile-0000"],
                "latency_ms": 850,
                "status_code": 200,
                "attempts": 1,
                "payload_bytes": 2048,
                "request_id": "req-demo",
            }
        ],
        ocr_quota={
            "limit": 10,
            "used": 3,
            "threshold_ratio": 0.7,
            "warning_triggered": False,
        },
        ocr_local_service={
            "enabled": True,
            "endpoint": "http://localhost:8001/v1",
            "healthy": True,
            "action": "reused",
            "launch_attempts": 0,
            "restart_count": 0,
        },
        ocr_failover_events=[
            {
                "event": "backend_failed",
                "backend_id": "glm-ocr-local-openai",
                "reason_code": "runtime.failover.local-unhealthy",
            },
            {
                "event": "backend_selected",
                "backend_id": "glm-ocr-remote-openai",
                "reason_code": "runtime.failover.promoted",
            },
        ],
        seam_markers=[
            {"tile_index": 0, "position": "top", "hash": "aaa111"},
            {"tile_index": 1, "position": "bottom", "hash": "bbb222"},
        ],
        profile_id=getattr(config, "profile_id", None),
        profile_state_sha256=(
            config.profile_snapshot.revision
            if config is not None and config.profile_snapshot
            else None
        ),
        cache_seed=getattr(config, "cache_seed", None),
        cache_key=getattr(config, "cache_key", None),
        backend_id="olmocr-remote-openai",
        backend_mode="openai-compatible",
        hardware_path="remote",
        backend_reason_codes=["policy.remote.fallback"],
        backend_reevaluate_after_s=120,
        fallback_chain=["olmocr-remote-openai"],
        hardware_capabilities={
            "cpu_logical_cores": 8,
            "gpu_count": 0,
            "has_gpu": False,
            "preferred_hardware_path": "cpu",
        },
    )
    tiles = [
        TileSlice(
            index=0,
            png_bytes=_FIXTURE_TILE_PNG,
            sha256=hashlib.sha256(_FIXTURE_TILE_PNG).hexdigest(),
            width=100,
            height=100,
            scale=1.0,
            source_y_offset=0,
            viewport_y_offset=0,
            overlap_px=0,
            top_overlap_sha256=None,
            bottom_overlap_sha256=None,
        )
    ]
    if write_markdown:
        store.write_markdown(job_id=job_id, content="Fixture article", index_sections=False)
    artifacts = store.write_tiles(job_id=job_id, tiles=tiles)
    store.write_manifest(job_id=job_id, manifest=manifest)
    return CaptureResult(tiles=tiles, manifest=manifest), artifacts


async def _checkpoint_fixture(tmp_path: Path, url: str) -> CaptureResult:
    fixture = Store(StorageConfig(tmp_path / "fixture-cache", tmp_path / "fixture.db"))
    fixture.allocate_run(job_id="fixture", url=url, started_at=datetime.now(timezone.utc))
    try:
        result, _ = await _fake_runner(job_id="fixture", url=url, store=fixture)
        result.dom_snapshot = b"<!doctype html><title>Invoice</title><p>Invoice 7319.</p>"
        result.dom_overlay = [{"text": "Invoice 7319.", "x": 0, "y": 0, "width": 100, "height": 20}]
        result.document_url = "https://example.com/retained-document"
        result.abandoned_tiles = [replace(result.tiles[0], index=4)]
        return result
    finally:
        await fixture.aclose()


async def test_capture_source_survives_ocr_failure_and_remains_inspectable(tmp_path, monkeypatch):
    url = "https://example.com/source-failure"
    source = await _checkpoint_fixture(tmp_path, url)
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    storage = Store(config)
    manager = JobManager(store=storage)

    async def capture(bound):
        return copy.deepcopy(source)

    async def ocr(**kwargs):
        raise RuntimeError("controlled OCR failure")

    monkeypatch.setattr(jobs_module, "capture_tiles", capture)
    monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", ocr)
    cold = None
    try:
        created = await manager.create_job(JobCreateRequest(url=url, reuse_cache=False))
        job_id = created["id"]
        with pytest.raises(RuntimeError, match="controlled OCR failure"):
            await manager._tasks[job_id]
        checkpoint = storage.capture_source_digest(job_id=job_id, owner=None)
        assert checkpoint is not None and len(checkpoint) == 64
        for snapshot in (
            manager.get_snapshot(job_id),
            JobManager(store=storage).get_snapshot(job_id),
        ):
            assert snapshot is not None and snapshot["state"] == "FAILED"
            assert (
                snapshot["artifacts"][0]["sha256"] == hashlib.sha256(_FIXTURE_TILE_PNG).hexdigest()
            )
            assert snapshot["manifest"]["source_checkpoint_sha256"] == checkpoint
        await storage.aclose()
        cold = Store(config)
        restored = JobManager(store=cold).get_snapshot(job_id)
        assert (
            restored is not None and restored["manifest"]["source_checkpoint_sha256"] == checkpoint
        )
        record = cold.fetch_run(job_id)
        assert record is not None
        relative_path = restored["artifacts"][0]["path"]
        assert isinstance(relative_path, str)
        artifact = Path(record.cache_path) / relative_path
        assert artifact.read_bytes() == _FIXTURE_TILE_PNG
        assert cold.dom_snapshot_path(job_id=job_id).read_bytes() == source.dom_snapshot
        assert cold.read_dom_overlay(job_id) == source.dom_overlay
        source_metadata = restored["manifest"]["source_metadata"]
        assert isinstance(source_metadata, dict)
        assert source_metadata["document_url"] == source.document_url
        assert restored["manifest"]["artifact_sha256"] == {}
    finally:
        await manager.shutdown()
        await storage.aclose()
        if cold is not None:
            await cold.aclose()


async def test_interrupted_capture_resumes_saved_pixels_in_a_fresh_attempt(tmp_path, monkeypatch):
    url = "https://example.com/source-recovery"
    source = await _checkpoint_fixture(tmp_path, url)
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    storage = Store(config)
    manager = JobManager(store=storage)
    first_ocr, second_ocr, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    captures, requests = [], []

    async def capture(bound):
        captures.append(bound.url)
        return copy.deepcopy(source)

    async def ocr(**kwargs):
        result = kwargs["capture_result"]
        requests.append(result)
        assert result.tiles[0].png_bytes == _FIXTURE_TILE_PNG
        assert result.dom_snapshot == source.dom_snapshot
        assert result.dom_overlay == source.dom_overlay
        assert result.abandoned_tiles[0].png_bytes == _FIXTURE_TILE_PNG
        if len(requests) == 1:
            first_ocr.set()
            await asyncio.Event().wait()
        assert result.manifest.capture_reused is True
        second_ocr.set()
        await release.wait()
        return "# Original revision\nInvoice 7319.", 1, 1, []

    monkeypatch.setattr(jobs_module, "capture_tiles", capture)
    monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", ocr)
    monkeypatch.setattr(jobs_module, "append_warning_log", lambda **kwargs: None)
    resumed_store = resumed = None
    try:
        created = await manager.create_job(JobCreateRequest(url=url))
        job_id = created["id"]
        await asyncio.wait_for(first_ocr.wait(), 30)
        original = storage.fetch_run(job_id)
        assert original is not None
        original_root = Path(original.cache_path)
        digest = storage.capture_source_digest(job_id=job_id, owner=None)
        await manager.shutdown()
        interrupted = storage.fetch_run(job_id)
        assert interrupted is not None and interrupted.status == "CAPTURING"
        assert storage.dispatch_cancel_reason(job_id) is None
        await storage.aclose()
        resumed_store = Store(config)
        resumed = JobManager(store=resumed_store)

        def refuse_browser_or_cache(*args, **kwargs):
            raise AssertionError("Recovery must use the original captured source")

        monkeypatch.setattr(jobs_module, "capture_tiles", refuse_browser_or_cache)
        monkeypatch.setattr(resumed, "_find_reusable_cache", refuse_browser_or_cache)
        await resumed.recover_dispatches()
        await asyncio.wait_for(second_ocr.wait(), 30)
        active = resumed_store.fetch_run(job_id)
        assert active is not None and Path(active.cache_path) != original_root
        wrapper = resumed._dispatch_tasks[job_id]
        release.set()
        await asyncio.wait_for(wrapper, 3)
        snapshot = resumed.get_snapshot(job_id)
        assert snapshot is not None and snapshot["state"] == "DONE"
        assert captures == [url]
        assert resumed_store.capture_source_digest(job_id=job_id, owner=None) == digest
        assert resumed_store.read_manifest(job_id)["source_checkpoint_sha256"] == digest
        assert "Invoice 7319." in resumed_store.read_markdown(job_id)
        assert (
            original_root / "artifact" / "tiles" / "tile_0000.png"
        ).read_bytes() == _FIXTURE_TILE_PNG
    finally:
        release.set()
        await manager.shutdown()
        if resumed is not None:
            await resumed.shutdown()
        await storage.aclose()
        if resumed_store is not None:
            await resumed_store.aclose()


@pytest.mark.parametrize("changed", ["source", "request", "settings", "ocr-endpoint"])
async def test_capture_source_corruption_and_identity_changes_never_recapture(
    tmp_path, monkeypatch, changed
):
    from app.store import CaptureSourceCheckpoint
    from sqlmodel import Session

    url = "https://example.com/source-refusal"
    source = await _checkpoint_fixture(tmp_path, url)
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    request = JobCreateRequest(url=url, reuse_cache=False)
    storage.allocate_run(job_id="refused", url=url, started_at=datetime.now(timezone.utc))
    config = jobs_module._build_capture_config(request, jobs_module.global_settings)

    async def capture(bound):
        return copy.deepcopy(source)

    async def ocr(**kwargs):
        raise RuntimeError("controlled provider refusal")

    monkeypatch.setattr(jobs_module, "capture_tiles", capture)
    monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", ocr)
    try:
        with pytest.raises(RuntimeError, match="controlled provider refusal"):
            await jobs_module.execute_capture_job(
                job_id="refused",
                url=url,
                store=storage,
                config=config,
                request=request,
            )
        if changed == "source":
            with Session(storage.engine) as session:
                checkpoint = session.get(CaptureSourceCheckpoint, "refused")
                assert checkpoint is not None
                root = storage.config.cache_root / checkpoint.artifact_root
            png = next(root.rglob("*.png"))
            png.write_bytes(png.read_bytes() + b"corrupt")
        elif changed == "request":
            request = request.model_copy(update={"semantic_post_enabled": True})
            config = jobs_module._build_capture_config(request, jobs_module.global_settings)
        elif changed == "ocr-endpoint":
            settings = jobs_module.global_settings
            monkeypatch.setattr(
                jobs_module,
                "global_settings",
                replace(
                    settings,
                    ocr=replace(settings.ocr, server_url="https://new-deployment.example/v1"),
                ),
            )
        elif changed == "settings":
            monkeypatch.setattr(
                jobs_module,
                "global_settings",
                replace(
                    jobs_module.global_settings,
                    browser=replace(jobs_module.global_settings.browser, tile_overlap_px=121),
                ),
            )

        def refuse_work(*args, **kwargs):
            raise AssertionError("Rejected evidence must not reach browser or OCR")

        monkeypatch.setattr(jobs_module, "capture_tiles", refuse_work)
        monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", refuse_work)
        with pytest.raises(ValueError, match="checkpoint|identity"):
            await jobs_module.execute_capture_job(
                job_id="refused",
                url=url,
                store=storage,
                config=config,
                request=request,
            )
    finally:
        await storage.aclose()


async def test_cancellation_drains_source_checkpoint_and_exposes_evidence_before_ocr(
    tmp_path, monkeypatch
):
    url = "https://example.com/source-cancellation"
    source = await _checkpoint_fixture(tmp_path, url)
    entered, release = Event(), Event()

    class GatedStore(Store):
        def write_capture_source(self, **kwargs):
            digest = super().write_capture_source(**kwargs)
            entered.set()
            assert release.wait(5), "checkpoint publication barrier was not released"
            return digest

    storage = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=storage)

    async def capture(bound):
        return copy.deepcopy(source)

    async def refuse_ocr(**kwargs):
        raise AssertionError("Cancelled source must not enter OCR")

    monkeypatch.setattr(jobs_module, "capture_tiles", capture)
    monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", refuse_ocr)
    task = None
    try:
        created = await manager.create_job(JobCreateRequest(url=url, reuse_cache=False))
        job_id = created["id"]
        task = manager._tasks[job_id]
        assert await asyncio.to_thread(entered.wait, 3)
        assert storage.capture_source_digest(job_id=job_id, owner=None)
        assert await manager.cancel_job(job_id)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        snapshot = manager.get_snapshot(job_id)
        assert snapshot is not None and snapshot["state"] == "CANCELLED"
        assert snapshot["manifest"]["source_checkpoint_sha256"]
        assert snapshot["artifacts"][0]["sha256"] == hashlib.sha256(_FIXTURE_TILE_PNG).hexdigest()
        assert storage.dom_snapshot_path(job_id=job_id).read_bytes() == source.dom_snapshot
        assert all(
            entry.get("snapshot", {}).get("state") != "DONE" for entry in manager.get_events(job_id)
        )
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await manager.shutdown()
        await storage.aclose()


@pytest.mark.parametrize(
    "backend", ["hash-bucket-v1", "openai-compatible", "sentence-transformers"]
)
async def test_capture_indexing_uses_configured_backend_and_default_semantic_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    from contextlib import nullcontext
    import hashlib
    import json
    import httpx
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner
    import app.embedders as embedders
    import app.main as main
    from app.schemas import AgentEnvelope, ManifestMetadata
    from scripts import mdwb_cli

    batches: list[list[str]] = []

    class SemanticEmbedder:
        name = backend
        dim = 384
        model = "capture-semantic-v1"
        model_name = "capture-semantic-v1"
        base_url = "https://embeddings.example/v1"

        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            batches.append(list(texts))
            return [[1.0] + [0.0] * 383 for _ in texts]

    if backend != "hash-bucket-v1":
        monkeypatch.setitem(embedders._EMBEDDERS, backend, SemanticEmbedder())
    settings = replace(
        jobs_module.global_settings,
        embedders=replace(jobs_module.global_settings.embedders, default_model=backend),
    )
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(jobs_module, "append_warning_log", lambda **kwargs: None)
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    storage = Store(config)
    job_id = "configured-index"
    url = "https://example.com/guide"
    storage.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    reopened = None
    try:
        result, _ = await _fake_runner(job_id=job_id, url=url, store=storage)
        markdown = (
            "# Authentication\nAPI keys protect requests.\n\n# Billing\nPlans include invoices."
        )
        jobs_module._persist_capture_artifacts(
            storage=storage,
            job_id=job_id,
            url=url,
            capture_result=result,
            markdown=markdown,
            ocr_links=[],
        )
        storage.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))
        if backend != "hash-bucket-v1":
            assert batches == [
                [
                    "Authentication\nAPI keys protect requests.",
                    "Billing\nPlans include invoices.",
                ]
            ]
        reopened = Store(config)
        run = reopened.fetch_run(job_id)
        assert run is not None
        dim = 1536 if backend == "hash-bucket-v1" else 384
        assert (run.embedding_model, run.embedding_dim) == (backend, dim)
        persisted = reopened.read_manifest(job_id)
        manifest = ManifestMetadata.model_validate(
            {
                "environment": settings.manifest_environment(
                    playwright_version=persisted["playwright_version"]
                ),
                **persisted,
            }
        )
        assert manifest.embedding_requested_model == backend
        assert manifest.embedding_status == "indexed"
        assert (manifest.embedding_model, manifest.embedding_dim, manifest.sections_embedded) == (
            backend,
            dim,
            2,
        )
        with reopened.session() as session:
            rows = (
                session.connection()
                .exec_driver_sql(
                    "SELECT model, dim FROM section_embedding_meta WHERE run_id = ?",
                    (job_id,),
                )
                .all()
            )
        assert [tuple(row) for row in rows] == [(backend, dim), (backend, dim)]
        monkeypatch.setattr(main, "store", reopened)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://test",
        ) as client:
            discovery = (await client.get("/embedders")).json()
            assert discovery["capture_default"] == backend
            assert discovery["default"] == "hash-bucket-v1"
            response = await client.post(
                "/jobs/search",
                json={"query": "API keys", "mode": "vector", "job_id": job_id},
            )
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["model"] == backend and payload["dimension"] == dim
            assert payload["matches"] and not payload["partial"]
            for hit in payload["matches"]:
                assert hit["quote"] == markdown[hit["match_start"] : hit["match_end"]]
                assert hit["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
            if backend != "hash-bucket-v1":
                explicit = await client.post(
                    "/jobs/search",
                    json={
                        "query": "API keys",
                        "mode": "vector",
                        "job_id": job_id,
                        "model": "hash-bucket-v1",
                    },
                )
                assert explicit.status_code == 200, explicit.text
                assert explicit.json()["model"] == "hash-bucket-v1"
                assert explicit.json()["matches"] == []

        # Both CLI surfaces must use the same server-selected backend as the
        # automatic capture index. The persisted source and public handlers are
        # real; SemanticEmbedder above is a controlled provider contract fixture.
        cli_client = TestClient(main.app)
        monkeypatch.setattr(mdwb_cli, "_client", lambda *args, **kwargs: nullcontext(cli_client))
        monkeypatch.setattr(
            mdwb_cli, "_client_ctx", lambda *args, **kwargs: nullcontext(cli_client)
        )
        try:
            runner = CliRunner()
            for prefix in ([], ["agent"]):
                for mode in ("vector", "hybrid"):
                    arguments = [
                        *prefix,
                        "search",
                        "API keys",
                        "--mode",
                        mode,
                        "--job-id",
                        job_id,
                        "--json",
                    ]
                    default = runner.invoke(mdwb_cli.cli, arguments)
                    assert default.exit_code == 0, default.output
                    result = json.loads(default.stdout)
                    if prefix:
                        AgentEnvelope.model_validate(result)
                        assert result["status"] == "complete" and result["ok"]
                        assert result["next_actions"]
                        result = result["data"]
                    assert (result["model"], result["dimension"]) == (backend, dim)
                    assert result["matches"] and not result["partial"]
                    assert result["incompatible"] == 0
                    for hit in result["matches"]:
                        assert hit["job_id"] == job_id and hit["vector_rank"] is not None
                        assert hit["quote"] == markdown[hit["match_start"] : hit["match_end"]]
                        assert (
                            hit["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
                        )

                    # Explicit --model remains authoritative, including when it
                    # selects an incompatible space. Hybrid may keep a lexical
                    # match, but cannot invent a vector rank or complete status.
                    override = runner.invoke(
                        mdwb_cli.cli,
                        [
                            *arguments,
                            "--model",
                            "hash-bucket-v1",
                        ],
                    )
                    incompatible = backend != "hash-bucket-v1"
                    assert override.exit_code == (2 if prefix and incompatible else 0), (
                        override.output
                    )
                    explicit = json.loads(override.stdout)
                    if prefix:
                        AgentEnvelope.model_validate(explicit)
                        assert explicit["status"] == ("partial" if incompatible else "complete")
                        explicit = explicit["data"]
                    assert explicit["model"] == "hash-bucket-v1"
                    assert explicit["incompatible"] == int(incompatible)
                    assert explicit["partial"] is incompatible
                    if incompatible:
                        assert explicit["warnings"]
                        if mode == "vector":
                            assert explicit["matches"] == []
                        else:
                            assert explicit["matches"]
                            assert all(hit["vector_rank"] is None for hit in explicit["matches"])
        finally:
            cli_client.close()
    finally:
        if reopened is not None:
            await reopened.aclose()
        await storage.aclose()


async def test_failed_capture_indexing_preserves_markdown_and_reports_committed_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import app.embedders as embedders
    from app.embeddings import embedding_space_id
    from app.retrieval import RetrievalRequest, retrieve

    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id, url = "failed-index", "https://example.com/article"
    storage.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    manager = JobManager(store=storage)
    warnings_logged: list[list[str]] = []
    observed: list[tuple[str | None, list[str], str]] = []
    old_embedder = embedders.get_embedder()

    class BrokenEmbedder:
        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("secret-api-key private-provider-payload")

    try:
        result, _ = await _fake_runner(job_id=job_id, url=url, store=storage)
        storage.write_markdown(job_id=job_id, content="# Obsolete\nOld searchable content.\n")
        previous = storage.fetch_run(job_id)
        assert previous is not None
        assert manager._cache_record_reusable(
            previous.model_copy(
                update={
                    "status": "DONE",
                    "finished_at": datetime.now(timezone.utc),
                }
            )
        )
        monkeypatch.setattr(
            jobs_module,
            "global_settings",
            replace(
                jobs_module.global_settings,
                embedders=replace(
                    jobs_module.global_settings.embedders, default_model="openai-compatible"
                ),
            ),
        )
        monkeypatch.setitem(embedders._EMBEDDERS, "openai-compatible", BrokenEmbedder())
        markdown = "# Current\nThe new capture remains readable."

        async def capture(config):
            return result

        async def ocr(**kwargs):
            return markdown, 10, 5, []

        monkeypatch.setattr(jobs_module, "capture_tiles", capture)
        monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", ocr)
        monkeypatch.setattr(
            jobs_module,
            "append_warning_log",
            lambda **kwargs: warnings_logged.append(
                [warning.code for warning in kwargs["manifest"].warnings]
            ),
        )
        monkeypatch.setattr(
            jobs_module.metrics,
            "observe_manifest_metrics",
            lambda manifest: observed.append(
                (
                    manifest.embedding_status,
                    [warning.code for warning in manifest.warnings],
                    storage.read_markdown(job_id),
                )
            ),
        )
        completed, artifacts = await jobs_module.execute_capture_job(
            job_id=job_id, url=url, store=storage
        )
        storage.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))
        assert completed is result and artifacts
        assert storage.read_markdown(job_id) == markdown
        manifest = storage.read_manifest(job_id)
        assert manifest["embedding_status"] == "failed"
        assert manifest["embedding_requested_model"] == "openai-compatible"
        assert manifest["sections_embedded"] == 0
        assert manifest["embedding_model"] is None and manifest["embedding_dim"] is None
        run = storage.fetch_run(job_id)
        assert run is not None and (run.embedding_model, run.embedding_dim) == (None, None)
        assert not manager._cache_record_reusable(run)
        with storage.session() as session:
            count = (
                session.connection()
                .exec_driver_sql(
                    "SELECT COUNT(*) FROM section_embedding_meta WHERE run_id = ?",
                    (job_id,),
                )
                .scalar_one()
            )
        assert count == 1  # A provider failure did not destructively replace the old index.
        query = old_embedder.embed("Old searchable content")
        response = await retrieve(
            storage,
            RetrievalRequest(query="Old searchable content", mode="vector"),
            owner=None,
            query_vector=query,
            embedding_space=embedding_space_id("hash-bucket-v1", old_embedder, dim=len(query)),
        )
        assert response.matches == []
        assert response.stale + response.incompatible + response.unindexed > 0
        assert warnings_logged == [["embedding-failed"]]
        assert observed == [("failed", ["embedding-failed"], markdown)]
        assert "secret-api-key" not in caplog.text + str(manifest)
        assert "private-provider-payload" not in caplog.text + str(manifest)
    finally:
        await manager.shutdown()
        await storage.aclose()


@pytest.mark.parametrize("markdown", ["", " \n\t", "[hidden]: https://metadata.example/only"])
async def test_empty_capture_indexing_clears_old_vectors_without_loading_a_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    markdown: str,
) -> None:
    import app.embedders as embedders

    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id, url = "empty-index", "https://example.com/empty"
    storage.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    monkeypatch.setattr(jobs_module, "append_warning_log", lambda **kwargs: None)
    monkeypatch.setattr(
        jobs_module,
        "global_settings",
        replace(
            jobs_module.global_settings,
            embedders=replace(
                jobs_module.global_settings.embedders, default_model="openai-compatible"
            ),
        ),
    )
    try:
        result, _ = await _fake_runner(job_id=job_id, url=url, store=storage)
        storage.write_markdown(job_id=job_id, content="# Old\nPreviously indexed text.\n")

        def unexpected_model(name):
            raise AssertionError("An empty document must not load a model")

        monkeypatch.setattr(embedders, "get_embedder", unexpected_model)
        jobs_module._persist_capture_artifacts(
            storage=storage,
            job_id=job_id,
            url=url,
            capture_result=result,
            markdown=markdown,
            ocr_links=[],
        )
        assert storage.read_markdown(job_id) == markdown
        manifest = storage.read_manifest(job_id)
        assert manifest["embedding_status"] == "empty" and manifest["sections_embedded"] == 0
        assert manifest["embedding_model"] is None and manifest["embedding_dim"] is None
        assert not manifest["warnings"]
        run = storage.fetch_run(job_id)
        assert run is not None and (run.embedding_model, run.embedding_dim) == (None, None)
        with storage.session() as session:
            count = (
                session.connection()
                .exec_driver_sql(
                    "SELECT COUNT(*) FROM section_embedding_meta WHERE run_id = ?",
                    (job_id,),
                )
                .scalar_one()
            )
        assert count == 0
    finally:
        await storage.aclose()


def test_capture_cache_identity_tracks_embedding_space_but_not_credentials() -> None:
    settings = jobs_module.global_settings
    config = CaptureConfig(url="https://example.com/guide")

    def seed(active):
        return jobs_module._build_cache_seed(config=config, settings=active)

    local = replace(
        settings, embedders=replace(settings.embedders, default_model="sentence-transformers")
    )
    remote = replace(
        settings,
        embedders=replace(
            settings.embedders,
            default_model="openai-compatible",
            openai_base_url="https://provider.example/v1",
            openai_embedding_model="semantic-v1",
        ),
    )
    assert len({seed(settings), seed(local), seed(remote)}) == 3
    for change in (
        {"openai_embedding_model": "semantic-v2"},
        {"openai_base_url": "https://another-provider.example/v1"},
        {"openai_base_url": "https://provider.example/another-deployment/v1"},
    ):
        assert seed(replace(remote, embedders=replace(remote.embedders, **change))) != seed(remote)
    rotated = replace(
        remote,
        embedders=replace(
            remote.embedders,
            openai_api_key="rotated-key",
            openai_base_url="https://user:secret@provider.example/v1/?credential=rotated#secret",
        ),
    )
    assert seed(rotated) == seed(remote)


@pytest.mark.parametrize(
    "backend", ["hash-bucket-v1", "openai-compatible", "sentence-transformers", "invalid"]
)
def test_capture_embedding_setting_validates_supported_backends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    from app.settings import get_settings

    monkeypatch.setenv("EMBEDDING_MODEL", backend)
    get_settings.cache_clear()
    try:
        if backend == "invalid":
            with pytest.raises(ValueError, match="EMBEDDING_MODEL"):
                get_settings(str(tmp_path / "capture.env"))
        else:
            assert get_settings(str(tmp_path / "capture.env")).embedders.default_model == backend
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("markdown", "section_count"),
    [
        (
            "Introductory paragraph.\n\n# Earlier articles\nRead more.\n\n## Last article\nLast.\n",
            3,
        ),
        ("[hidden]: https://metadata.example/only\n", 0),
        ("See [Read more](last). A literal `[example](https://site.example/manual-only)`.\n", 1),
    ],
)
async def test_persisted_sweep_links_survive_virtualized_dom_and_expand_crawl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    markdown: str,
    section_count: int,
) -> None:
    """Real artifacts, SQLite indexing and crawler; browser observations are authored fixtures."""
    from app.crawler import CrawlConfig, CrawlOrchestrator

    requested_url = "https://start.example/original"
    document_url = "https://site.example/docs/index.html"
    job_id = "virtualized-links"
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    store.allocate_run(job_id=job_id, url=requested_url, started_at=datetime.now(timezone.utc))
    monkeypatch.setattr(jobs_module, "append_warning_log", lambda **kwargs: None)
    try:
        result, _ = await _fake_runner(job_id=job_id, url=requested_url, store=store)
        result.document_url = document_url
        result.dom_snapshot = (
            b'<base href="../latest/">'
            b'<a href="last" rel="noopener" target="_blank">Last article</a>'
        )
        result.dom_overlay = [
            {
                "tag": "a",
                "text": "Read more",
                "href": "article",
                "resolved_href": "https://site.example/earlier/article",
                "document_url": "https://site.example/feed",
            },
            {
                "tag": "a",
                "text": "Read more",
                "href": "article",
                "resolved_href": "https://site.example/later/article",
                "document_url": "https://site.example/feed",
            },
            {
                "tag": "a",
                "text": "Last",
                "href": "last",
                "resolved_href": "https://site.example/latest/last",
                "document_url": document_url,
            },
            {"tag": "a", "text": "", "href": "/cover"},
            {
                "tag": "a",
                "text": "Same document",
                "href": "#toc",
                "resolved_href": "https://site.example/feed#toc",
                "document_url": "https://site.example/feed",
            },
            {"tag": "a", "text": "Outside scope", "href": "https://outside.example/article"},
            {"tag": "a", "text": "Email", "href": "mailto:help@site.example"},
            {"tag": "a", "text": "Script", "href": "javascript:alert(1)"},
            {"tag": "p", "text": "https://site.example/guessed", "href": "/guessed"},
        ]
        jobs_module._persist_capture_artifacts(
            storage=store,
            job_id=job_id,
            url=requested_url,
            capture_result=result,
            markdown=markdown,
            ocr_links=[],
        )

        persisted = store.read_links(job_id)
        assert isinstance(persisted, list)
        hrefs = [link["href"] for link in persisted]
        expected_pages = [
            "https://site.example/earlier/article",
            "https://site.example/later/article",
            "https://site.example/latest/last",
            "https://site.example/cover",
        ]
        assert hrefs == [
            *expected_pages,
            "#toc",
            "https://outside.example/article",
            "mailto:help@site.example",
        ]
        last = next(link for link in persisted if link["href"] == expected_pages[2])
        assert last["text"] == "Last article"
        assert last["rel"] == ["noopener"] and last["target"] == "_blank"
        saved_markdown = store.read_markdown(job_id)
        assert saved_markdown.startswith(
            markdown.replace(
                "[Read more](last)", "[Read more](https://site.example/latest/last)"
            ).rstrip()
        )
        assert "## Links Appendix" in saved_markdown
        assert all(target in saved_markdown for target in expected_pages)
        assert "guessed" not in saved_markdown and "javascript:" not in saved_markdown

        crawler = CrawlOrchestrator(store=store)
        candidates = await crawler._extract_links(job_id=job_id, base_url=requested_url)
        assert candidates == [*expected_pages, "https://outside.example/article"]
        config = CrawlConfig(seed_url=requested_url, domain_allowlist=["site.example"])
        assert [
            target for target in candidates if crawler._should_crawl(target, config, 1)
        ] == expected_pages
        assert not any(crawler._should_crawl(target, config, 2) for target in candidates)

        with store.session() as session:
            actual_sections = (
                session.connection()
                .exec_driver_sql(
                    "SELECT COUNT(*) FROM section_embeddings WHERE run_id = :run_id",
                    {"run_id": job_id},
                )
                .scalar_one()
            )
        assert store.read_manifest(job_id)["sections_embedded"] == actual_sections == section_count
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    ("markdown", "non_web_targets"),
    [
        pytest.param(
            "[Install][guide] or [read the guide][guide].\n\n[guide]: installation\n[unused]: secret",
            (),
            id="reference-definition",
        ),
        pytest.param(
            "Open <https://site.example/manual/installation> or email <help@site.example>. "
            "Skip `<https://code.example/>`.",
            ("mailto:help@site.example",),
            id="explicit-autolinks",
        ),
    ],
)
async def test_markdown_capture_persists_anchors_and_crawls_only_web_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    markdown: str,
    non_web_targets: tuple[str, ...],
) -> None:
    from app.crawler import CrawlOrchestrator

    url = "https://site.example/manual/index.html"
    target = "https://site.example/manual/installation"
    job_id = "markdown-only-article"
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    monkeypatch.setattr(jobs_module, "append_warning_log", lambda **kwargs: None)
    try:
        result, _ = await _fake_runner(job_id=job_id, url=url, store=store)
        result.dom_snapshot = b"<main>Read the manual</main>"
        result.dom_overlay = []
        jobs_module._persist_capture_artifacts(
            storage=store,
            job_id=job_id,
            url=url,
            capture_result=result,
            markdown=markdown,
            ocr_links=[],
        )
        saved = store.read_markdown(job_id)
        assert saved.startswith(
            markdown.replace(": installation", f": {target}") + "\n\n## Links Appendix"
        )
        links = store.read_links(job_id)
        assert isinstance(links, list)
        assert [(link["source"], link["href"]) for link in links] == [
            ("OCR", href) for href in (target, *non_web_targets)
        ]
        assert await CrawlOrchestrator(store=store)._extract_links(job_id=job_id, base_url=url) == [
            target
        ]
    finally:
        await store.aclose()


async def test_job_route_runs_explicit_focr_batches_and_never_reuses_unverified_weights(
    tmp_path, monkeypatch
):
    """Real job, CLI subprocess, stitching and SQLite; browser and OCR outputs are fixtures."""
    import copy
    import httpx
    from app import main
    from app.ocr_policy import settings_for_policy
    from app.settings import get_settings

    executable = tmp_path / "fixture-focr"
    calls = tmp_path / "calls.txt"
    local_model = tmp_path / "fixture.focrq"
    local_model.write_bytes(b"fixture weights")
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('focr 0.10.0'); sys.exit(0)\n"
        "if sys.argv[1] == 'ocr' and '--check' in sys.argv:\n"
        "    print(json.dumps(dict(schema_version=1, command='ocr.check', ok=True, "
        f"model=dict(id='unlimited-ocr', path={str(local_model)!r})))); sys.exit(0)\n"
        "assert sys.argv[1] == 'ocr-batch' and '--json' in sys.argv\n"
        f"assert sys.argv[sys.argv.index('--model') + 1] == {str(local_model)!r}\n"
        f"calls = pathlib.Path({str(calls)!r})\n"
        "n = int(calls.read_text()) + 1 if calls.exists() else 1\n"
        "calls.write_text(str(n))\n"
        "if n == 3: sys.exit(5)\n"
        "inputs = pathlib.Path(sys.argv[sys.argv.index('--inputs-from') + 1]).read_text().splitlines()\n"
        "rows = [dict(image=i, ok=True, markdown='Invoice run ' + str(n), seconds=0.01) for i in inputs]\n"
        "print(json.dumps(dict(schema_version=1, command='ocr-batch', count=len(rows), "
        "decode_mode='conservative_recipe', results=rows)))\n"
    )
    executable.chmod(0o755)
    cfg = get_settings()
    cfg = replace(
        cfg,
        REQUIRE_API_KEY=False,
        ocr=replace(
            cfg.ocr, backend="auto", focr_model="unlimited-ocr", focr_executable=str(executable)
        ),
    )
    monkeypatch.setattr(jobs_module, "global_settings", cfg)
    monkeypatch.setattr(main, "settings", cfg)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "db.sqlite"))
    manager = JobManager(store=store)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    url = "https://example.com/local-batch"
    store.allocate_run(job_id="fixture", url=url, started_at=datetime.now(timezone.utc))
    source, _ = await _fake_runner(job_id="fixture", url=url, store=store)

    async def capture(config):
        result = copy.deepcopy(source)
        result.manifest.cft_version = cfg.browser.cft_version
        result.manifest.ocr_model = config.ocr_model
        result.manifest.selected_ocr_policy = config.ocr_policy
        return result

    monkeypatch.setattr(jobs_module, "capture_tiles", capture)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            cache_keys = []
            for expected in (1, 2, 3):
                response = await client.post("/jobs", json={"url": url, "ocr_policy": "focr"})
                assert response.status_code == 202, response.text
                job_id = response.json()["id"]
                task = manager._tasks.get(job_id)
                if task is not None:
                    await asyncio.gather(task, return_exceptions=True)
                result = (await client.get(f"/jobs/{job_id}")).json()
                assert int(calls.read_text()) == expected
                if expected == 3:
                    assert result["state"] == "FAILED" and result["error"]
                    break
                assert result["state"] == "DONE", result.get("error")
                manifest = store.read_manifest(job_id)
                assert manifest["selected_ocr_policy"] == "focr"
                assert manifest["backend_id"] == "focr" and manifest["fallback_chain"] == ["focr"]
                assert manifest["ocr_batches"][0]["requested_model"] == "unlimited-ocr"
                assert manifest["ocr_local_service"]["cli_version"] == "0.10.0"
                assert not manifest.get("served_ocr_model") and not manifest["cache_hit"]
                assert f"Invoice run {expected}" in store.read_markdown(job_id)
                cache_keys.append(manifest["cache_key"])
            assert cache_keys[0] == cache_keys[1]
            assert (
                jobs_module.request_from_manifest(
                    {"url": url, "backend_id": "focr", "request_options": {"ocr_policy": None}}
                ).ocr_policy
                == "focr"
            )
            with pytest.raises(ValueError, match="local focr captures only"):
                settings_for_policy(settings_for_policy(cfg, "focr"), "olmOCR-2-7B-1025")
            assert settings_for_policy(cfg, None).ocr.backend == "auto"
            monkeypatch.setattr(
                jobs_module, "global_settings", replace(cfg, ocr=replace(cfg.ocr, focr_model=None))
            )
            missing = await client.post("/jobs", json={"url": url, "ocr_policy": "focr"})
            assert missing.status_code == 400 and "MDWB_FOCR_MODEL" in missing.text
    finally:
        await manager.shutdown()
        store.engine.dispose()


@pytest.mark.parametrize("served", ["olmOCR-2-7B-1025", "google/gemma-4-31B-it", None])
async def test_manifest_preserves_provider_model_identity_and_substitution_warning(
    tmp_path, served
):
    """Telemetry contract; fixture metadata does not prove model availability."""
    from app.schemas import ManifestOCRBatch

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    store.allocate_run(
        job_id="identity", url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    capture_result, _ = await _fake_runner(
        job_id="identity", url="https://example.com", store=store
    )
    usage = {"input_tokens": 12, "output_tokens": 5, "reasoning_tokens": 2, "total_tokens": 17}
    result = SubmitTilesResult(
        markdown_chunks=["known content"],
        batches=[
            OCRBatchTelemetry(
                tile_ids=("identity-tile-0000",),
                latency_ms=20,
                status_code=200,
                request_id="identity-request",
                payload_bytes=100,
                attempts=1,
                requested_model="olmOCR-2-7B-1025",
                served_model=served,
                usage=usage,
            )
        ],
        quota=OCRQuotaStatus(limit=None, used=1, threshold_ratio=0.7, warning_triggered=False),
    )
    jobs_module._apply_ocr_metadata(capture_result.manifest, result)
    store.write_manifest(job_id="identity", manifest=capture_result.manifest)
    persisted = store.read_manifest("identity")
    assert persisted is not None
    batch = persisted["ocr_batches"][0]
    assert batch["requested_model"] == "olmOCR-2-7B-1025"
    assert batch["served_model"] == served
    assert batch["request_id"] == "identity-request"
    assert batch["usage"] == usage
    assert ManifestOCRBatch.model_validate(batch).model_dump()["usage"] == usage
    warnings = [w for w in persisted["warnings"] if w["code"] == "ocr-model-substitution"]
    assert bool(warnings) == (served == "google/gemma-4-31B-it")
    if warnings:
        assert "google/gemma-4-31B-it" in warnings[0]["message"]
        assert "does not establish availability" in warnings[0]["message"]
    store.engine.dispose()


@pytest.mark.asyncio
async def test_job_manager_snapshot_queue(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com"))
    job_id = snapshot["id"]

    queue = manager.subscribe(job_id)
    states: list[str] = []
    while True:
        update = await asyncio.wait_for(queue.get(), timeout=1)
        states.append(update["state"])
        if update["state"] == JobState.DONE.value:
            break
    manager.unsubscribe(job_id, queue)

    assert JobState.BROWSER_STARTING.value in states
    assert states[-1] == JobState.DONE.value


@pytest.mark.asyncio
async def test_job_manager_event_log_records_history(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/one"))
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    await task

    history = manager.get_events(job_id)

    assert history
    assert history[0]["snapshot"]["state"] == JobState.QUEUED.value
    assert any(event.get("snapshot", {}).get("state") == "BROWSER_STARTING" for event in history)
    assert history[-1]["snapshot"]["state"] == JobState.DONE.value


@pytest.mark.asyncio
async def test_job_manager_snapshot_includes_seam_counts(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/seams"))
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    await task

    final_snapshot = manager.get_snapshot(job_id)
    assert final_snapshot is not None
    assert final_snapshot.get("seam_marker_count") == 2
    assert final_snapshot.get("seam_hash_count") == 2
    seam_summary = final_snapshot.get("seam_markers")
    if isinstance(seam_summary, dict):
        assert seam_summary.get("count") == 2
        assert seam_summary.get("unique_hashes") == 2
    else:
        assert isinstance(seam_summary, list)
        assert len(seam_summary) == 2


@pytest.mark.asyncio
async def test_job_manager_event_log_clamps_length(monkeypatch, tmp_path: Path):
    from app import jobs as jobs_module

    monkeypatch.setattr(jobs_module, "_EVENT_HISTORY_LIMIT", 3)
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.org/two"))
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    await task

    # Completed captures cannot re-enter active stages. Exercise journal
    # retention with permitted custom events after the terminal snapshot.
    for number in range(4):
        manager._record_custom_event(job_id, "retention_probe", {"number": number})
    await manager.flush_events()

    history = manager.get_events(job_id)

    assert len(history) == 3
    assert [entry["data"]["number"] for entry in history] == [1, 2, 3]


@pytest.mark.asyncio
async def test_job_manager_events_since(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/events"))
    job_id = snapshot["id"]

    await manager._tasks[job_id]
    events = manager.get_events(job_id)
    assert events, "expected events to be recorded"
    assert events[-1]["snapshot"]["state"] == JobState.DONE.value

    last_timestamp = datetime.fromisoformat(events[-1]["timestamp"])
    filtered = manager.get_events(job_id, since=last_timestamp)
    assert filtered
    assert filtered[0]["timestamp"] == events[-1]["timestamp"]


@pytest.mark.asyncio
async def test_job_manager_events_sequence_filter(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/seq"))
    job_id = snapshot["id"]
    await manager._tasks[job_id]

    events = manager.get_events(job_id)
    assert events
    last_seq = events[-1]["sequence"]

    assert manager.get_events(job_id, min_sequence=last_seq) == []

    manager._record_custom_event(job_id, "cursor_probe", {"after": last_seq})

    await manager.flush_events()
    new_events = manager.get_events(job_id, min_sequence=last_seq)
    assert new_events
    assert new_events[0]["sequence"] > last_seq


@pytest.mark.asyncio
async def test_job_manager_emits_ocr_event(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/ocr"))
    job_id = snapshot["id"]
    await manager._tasks[job_id]

    events = manager.get_events(job_id)

    assert any(entry.get("event") == "ocr_telemetry" for entry in events)
    ocr_events = [entry for entry in events if entry.get("event") == "ocr_telemetry"]
    assert ocr_events[-1]["data"]["backend_id"] == "olmocr-remote-openai"
    assert ocr_events[-1]["data"]["backend_mode"] == "openai-compatible"
    assert ocr_events[-1]["data"]["backend_reason_codes"] == ["policy.remote.fallback"]
    assert ocr_events[-1]["data"]["backend_reevaluate_after_s"] == 120
    assert ocr_events[-1]["data"]["gpu_count"] == 0
    assert ocr_events[-1]["data"]["local_service"]["action"] == "reused"
    assert ocr_events[-1]["data"]["failover"]["event_count"] == 2


@pytest.mark.asyncio
async def test_job_manager_subscribe_events_stream(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/sub"))
    job_id = snapshot["id"]

    await manager._tasks[job_id]
    backlog, queue = manager.subscribe_events(job_id)
    try:
        assert backlog, "Expected backlog events to replay"
        last_sequence = backlog[-1]["sequence"]

        manager._record_custom_event(job_id, "subscription_probe", {"after": last_sequence})
        event = await asyncio.wait_for(queue.get(), timeout=1)

        assert event["event"] == "subscription_probe"
        assert event["data"]["after"] == last_sequence
        assert event["sequence"] > last_sequence
    finally:
        manager.unsubscribe_events(job_id, queue)


@pytest.mark.asyncio
async def test_job_manager_passes_profile_id_to_runner(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    captured: dict[str, Any] = {}

    async def runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        captured["profile_id"] = getattr(config, "profile_id", None)
        return await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )

    manager = JobManager(store=Store(config), runner=runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/profile", profile_id="agent-alpha")
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]

    assert snapshot["profile_id"] == "agent-alpha"
    assert captured["profile_id"] == "agent-alpha"
    record = manager.store.fetch_run(job_id)
    assert record is not None and record.profile_id == "agent-alpha"


@pytest.mark.asyncio
async def test_job_manager_reuses_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    base_settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module,
        "global_settings",
        replace(base_settings, ocr=replace(base_settings.ocr, local_url="")),
    )

    first = await manager.create_job(
        JobCreateRequest(url="https://example.com/cache", reuse_cache=False)
    )
    await manager._tasks[first["id"]]
    source_record = manager.store.fetch_run(first["id"])
    assert source_record is not None
    assert source_record.cache_key is not None
    assert manager.store.find_cache_hit(source_record.cache_key) is not None

    second = await manager.create_job(JobCreateRequest(url="https://example.com/cache"))

    assert second["state"] == JobState.DONE.value
    assert second["cache_hit"] is True
    assert second["progress"]["done"] == second["progress"]["total"]
    assert second["artifacts"], "Cache hit should include artifact metadata"
    assert second["id"] not in manager._tasks


@pytest.mark.parametrize("remote", [False, True], ids=["local", "redis"])
async def test_cache_clones_retain_their_own_priority_after_restart(tmp_path, monkeypatch, remote):
    from unittest.mock import create_autospec
    from app import main
    from app.auth import queued_owner
    from app.queue import JobQueue

    settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module, "global_settings", replace(settings, ocr=replace(settings.ocr, local_url=""))
    )
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)

    async def runner(**kwargs):
        result, artifacts = await _fake_runner(**kwargs)
        result.manifest.request_options = kwargs["request"].model_dump(mode="json")
        store.write_manifest(job_id=kwargs["job_id"], manifest=result.manifest)
        return result, artifacts

    source_manager = JobManager(store=store, runner=runner)
    queue = create_autospec(JobQueue, instance=True) if remote else None
    manager = JobManager(store=store, runner=runner, dispatch_queue=queue)
    recovered_store = Store(config)
    recovered = JobManager(store=recovered_store, runner=runner, dispatch_queue=queue)
    monkeypatch.setattr(main, "store", recovered_store)
    monkeypatch.setattr(main, "JOB_MANAGER", recovered)
    clones = []
    try:
        with queued_owner("owner:alice"):
            source = await source_manager.create_job(
                JobCreateRequest(
                    url="https://example.com/priority-cache",
                    priority="high",
                    reuse_cache=False,
                )
            )
            await source_manager._tasks[source["id"]]
            for priority in ("normal", "low"):
                clone = await manager.create_job(
                    JobCreateRequest(url=source["url"], priority=priority)
                )
                assert clone["state"] == "DONE" and clone["cache_hit"]
                assert clone["cache_source_job_id"] in {
                    source["id"],
                    *(item[0]["id"] for item in clones),
                }
                assert clone["id"] != source["id"]
                assert store.dispatch_backend(job_id=clone["id"]) == "local"
                assert store.read_manifest(clone["id"])["request_options"]["priority"] == "high"
                clones.append((clone, priority))
            await manager.shutdown()
            for clone, priority in clones:
                saved = recovered_store.fetch_dispatch(clone["id"], owner="owner:alice")
                assert saved is not None and saved[0].get("priority", "normal") == priority
                assert recovered_store.fetch_dispatch(clone["id"], owner="owner:bob") is None
                await recovered.restore_job_history(clone["id"])
                snapshot = recovered.get_snapshot(clone["id"])
                assert snapshot is not None and snapshot["state"] == "DONE"
                replay = await main._request_for_recapture(
                    clone["id"],
                    snapshot,
                    owner="owner:alice",
                    reuse_cache=False,
                )
                assert replay.priority == priority
                assert replay.reuse_cache is False
        if queue is not None:
            queue.enqueue.assert_not_awaited()
    finally:
        await source_manager.shutdown()
        await manager.shutdown()
        await recovered.shutdown()
        await recovered_store.aclose()
        await store.aclose()


@pytest.mark.parametrize("boundary", ["before-capture", "after-capture"])
async def test_cleanup_waits_for_durable_owner_without_cancelling_it(
    tmp_path, monkeypatch, boundary
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    captured = []

    async def runner(**kwargs):
        captured.append(kwargs["job_id"])
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    job_id = "cleanup-owner"
    execution_entered, allow_execution = asyncio.Event(), asyncio.Event()
    release_entered, allow_release = Event(), Event()
    acquire = jobs_module._try_capture_lease
    execute = manager.run_queued_capture
    waiter = None

    class GatedWriter:
        def __init__(self, writer):
            self.writer = writer

        def __exit__(self, *args):
            release_entered.set()
            try:
                assert allow_release.wait(5), "test did not release the writer fence"
            finally:
                self.writer.__exit__(*args)

    async def acquire_writer(path, key):
        writer = await acquire(path, key)
        return GatedWriter(writer) if key == job_id and writer is not None else writer

    async def execute_capture(*args, **kwargs):
        execution_entered.set()
        await allow_execution.wait()
        return await execute(*args, **kwargs)

    monkeypatch.setattr(jobs_module, "_try_capture_lease", acquire_writer)
    monkeypatch.setattr(manager, "run_queued_capture", execute_capture)
    if boundary == "after-capture":
        allow_execution.set()
    try:
        await manager.ensure_crawl_child(
            job_id,
            JobCreateRequest(
                url="https://example.com/cleanup",
                reuse_cache=False,
                priority="high",
            ),
        )
        await asyncio.wait_for(execution_entered.wait(), 5)
        wrapper = manager._dispatch_tasks[job_id]
        if boundary == "before-capture":
            assert job_id not in manager._tasks
            assert await manager.cancel_job(job_id, reason="stop before capture")
            expected = "CANCELLED"
        else:
            assert await asyncio.to_thread(release_entered.wait, 5)
            inner = manager._tasks.get(job_id)
            assert inner is None or inner.done()
            expected = "DONE"
        with pytest.raises(TimeoutError, match="still cleaning up"):
            await manager.wait_for_job_cleanup(job_id, timeout_s=0.01)
        assert not wrapper.done(), "A cleanup timeout must not cancel the durable owner"

        waiter = asyncio.create_task(manager.wait_for_job_cleanup(job_id))
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        assert not waiter.done() and not wrapper.done()
        allow_execution.set()
        assert await asyncio.to_thread(release_entered.wait, 5)
        assert not waiter.done(), "Waiter cancellation must drain the outer writer release"
        still_held = await acquire(store.db_path, job_id)
        if still_held is not None:
            still_held.__exit__(None, None, None)
        assert still_held is None
        allow_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 5)
        await manager.wait_for_job_cleanup(job_id, timeout_s=0.01)
        assert wrapper.done()
        available = await acquire(store.db_path, job_id)
        assert available is not None
        available.__exit__(None, None, None)
        record = store.fetch_run(job_id)
        assert record is not None and record.status == expected
        assert captured == ([] if boundary == "before-capture" else [job_id])
    finally:
        allow_execution.set()
        allow_release.set()
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    "artifact", ["out.md", "links.json", "artifact/artifacts.json", "artifact/tiles/tile_0000.png"]
)
@pytest.mark.parametrize("missing", [False, True])
async def test_damaged_evidence_falls_back_to_intact_capture_then_recaptures(
    tmp_path, monkeypatch, artifact, missing
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(jobs_module, "append_warning_log", lambda **kwargs: None)
    settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module, "global_settings", replace(settings, ocr=replace(settings.ocr, local_url=""))
    )
    captured = []

    async def runner(**kwargs):
        result, _ = await _fake_runner(**kwargs)
        job_id = kwargs["job_id"]
        captured.append(job_id)
        artifacts = jobs_module._persist_capture_artifacts(
            storage=store,
            job_id=job_id,
            url=kwargs["url"],
            capture_result=result,
            markdown="[guide](https://example.com/guide)",
            ocr_links=[],
        )
        return result, artifacts

    manager = JobManager(store=store, runner=runner)
    request = JobCreateRequest(url="https://example.com/source")
    try:
        for _ in range(2):
            snap = await manager.create_job(request.model_copy(update={"reuse_cache": False}))
            await manager._tasks[snap["id"]]
            finished = manager.get_snapshot(snap["id"])
            assert finished is not None and finished["state"] == "DONE"

        for position in [1, 0]:
            record = store.fetch_run(captured[position])
            assert record is not None
            manifest = store.read_manifest(record.id)
            assert {"out.md", "links.json", "artifact/artifacts.json"} <= manifest[
                "artifact_sha256"
            ].keys()
            file = Path(record.cache_path) / artifact
            if missing:
                file.rename(file.with_suffix(".missing"))
            else:
                file.write_bytes(b"corrupted")
            next_job = await manager.create_job(request)
            if position == 1:
                assert next_job["cache_source_job_id"] == captured[0]
                assert next_job["cache_hit"] is True
            else:
                await manager._tasks[next_job["id"]]
                finished = manager.get_snapshot(next_job["id"])
                assert finished is not None and finished["state"] == "DONE"
                assert captured == [*captured[:2], next_job["id"]]
                assert store.read_markdown(next_job["id"]).startswith("[guide]")
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.asyncio
async def test_cache_key_respects_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    base_settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module,
        "global_settings",
        replace(base_settings, ocr=replace(base_settings.ocr, local_url="")),
    )

    first = await manager.create_job(
        JobCreateRequest(url="https://example.com/override", viewport_width=1400, reuse_cache=False)
    )
    await manager._tasks[first["id"]]

    same_override = await manager.create_job(
        JobCreateRequest(url="https://example.com/override", viewport_width=1400)
    )
    assert same_override["cache_hit"] is True

    different_override = await manager.create_job(
        JobCreateRequest(url="https://example.com/override", viewport_width=1200)
    )
    assert different_override["state"] == JobState.QUEUED
    await manager._tasks[different_override["id"]]


@pytest.mark.parametrize(
    "first_url,second_url",
    [
        ("https://example.com/app#/invoices", "https://example.com/app#/customers"),
        ("https://example.com\\Case", "https://example.com\\case"),
        ("https://example.com/docs", "https://example.com/docs/"),
        ("https://example.com/?a=1&b=2", "https://example.com/?b=2&a=1"),
        ("https://example.com/?tag=a&tag=b", "https://example.com/?tag=b&tag=a"),
        ("https://example.com/?q=a+b", "https://example.com/?q=a%20b"),
        ("https://example.com/?flag", "https://example.com/?flag="),
        ("https://example.com/", "https://example.com/?"),
        ("https://example.com/", "https://example.com/#"),
    ],
)
@pytest.mark.parametrize("async_invalidation", [False, True])
async def test_capture_cache_preserves_browser_url_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_url: str,
    second_url: str,
    async_invalidation: bool,
) -> None:
    """Real cache reads and invalidation cannot substitute another browser route."""
    import json
    from app.cache import CacheManager, compute_cache_key

    base = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module,
        "global_settings",
        replace(
            base,
            ocr=replace(base.ocr, local_url=""),
        ),
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls: list[str] = []

    async def capture(**kwargs):
        calls.append(kwargs["url"])
        result, artifacts = await _fake_runner(**kwargs)
        store.write_markdown(
            job_id=kwargs["job_id"],
            content=f"Captured {kwargs['url']}",
            index_sections=False,
        )
        return result, artifacts

    manager = JobManager(store=store, runner=capture)

    async def submit(url: str):
        snapshot = await manager.create_job(JobCreateRequest(url=url))
        task = manager._tasks.get(snapshot["id"])
        if task is not None:
            await task
        final = manager.get_snapshot(snapshot["id"])
        assert final is not None and final["state"] == JobState.DONE.value
        assert store.read_markdown(final["id"]) == f"Captured {url}"
        return final

    try:
        first, second = await submit(first_url), await submit(second_url)
        assert not first["cache_hit"] and not second["cache_hit"]
        first_run, second_run = store.fetch_run(first["id"]), store.fetch_run(second["id"])
        assert first_run is not None and second_run is not None
        assert first_run.cache_key and second_run.cache_key
        assert first_run.cache_key != second_run.cache_key
        warm_first, warm_second = await submit(first_url), await submit(second_url)
        assert warm_first["cache_hit"] and warm_second["cache_hit"]
        assert warm_first["cache_source_job_id"] == first["id"]
        assert warm_second["cache_source_job_id"] == second["id"]
        if async_invalidation:
            invalidated = await store.ainvalidate_cache_key(first_url)
        else:
            invalidated = store.invalidate_cache_key(first_url)
        assert invalidated == 2
        assert (await submit(second_url))["cache_hit"]
        assert not (await submit(first_url))["cache_hit"]
        assert calls == [first_url, second_url, first_url]
        assert Path(first["manifest_path"]).exists()
        assert Path(second["manifest_path"]).exists()

        # The standalone filesystem cache must preserve the same distinctions.
        options: dict[str, Any] = {
            "viewport_width": 1280,
            "viewport_height": 2000,
            "device_scale_factor": 2,
            "color_scheme": "light",
            "long_side_px": 1288,
            "viewport_overlap_px": 120,
            "tile_overlap_px": 120,
            "scroll_settle_ms": 350,
            "screenshot_style_hash": "fixture",
            "mask_selectors": [],
            "blocklist_selectors": [],
            "ocr_model": "fixture",
            "ocr_use_fp8": False,
        }
        keys = [compute_cache_key(url=url, **options) for url in (first_url, second_url)]
        assert keys[0] != keys[1]
        filesystem = CacheManager(tmp_path / "standalone")
        manifests = []
        for key, url in zip(keys, (first_url, second_url)):
            path = filesystem.get_cache_path(key) / "manifest.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps({"url": url, "finished_at": datetime.now(timezone.utc).isoformat()})
            )
            manifests.append(path)
            assert filesystem.is_cache_valid(key)
        assert filesystem.invalidate_url(first_url) == 1
        assert not filesystem.is_cache_valid(keys[0])
        assert filesystem.is_cache_valid(keys[1])
        assert all(path.exists() for path in manifests)
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    "url,expected",
    [
        ("HTTPS://EXAMPLE.COM", "https://example.com/"),
        ("https://User:Pass@EXAMPLE.COM?", "https://User:Pass@example.com/?"),
        ("https://[FE80::1%ethX]/", "https://[fe80::1%ethX]/"),
    ],
)
def test_capture_cache_url_normalizes_only_case_insensitive_authority(url, expected):
    from app.cache import normalize_capture_url

    assert normalize_capture_url(url) == expected


@pytest.mark.asyncio
async def test_job_manager_webhook_delivery(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    sent: list[dict] = []

    async def _sender(url: str, payload: dict):  # noqa: ANN001
        sent.append({"url": url, "payload": payload})

    manager = JobManager(store=Store(config), runner=_fake_runner, webhook_sender=_sender)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/hook"))
    job_id = snapshot["id"]

    manager.register_webhook(
        job_id, url="https://example.com/webhook", events=[JobState.DONE.value]
    )
    await manager._tasks[job_id]
    await manager.wait_for_webhooks()

    assert sent, "webhook sender should be invoked"
    assert sent[-1]["payload"]["state"] == JobState.DONE.value


@pytest.mark.parametrize("late_registration", [False, True])
async def test_webhook_outbox_recovers_committed_event_without_live_manager(
    tmp_path: Path,
    late_registration: bool,
):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    original = Store(config)
    job_id = "callback-after-crash"
    original.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    if not late_registration:
        original.register_webhook(job_id=job_id, url="https://example.com/hook", events=["DONE"])
    original.update_status(
        job_id=job_id, status=JobState.DONE, finished_at=datetime.now(timezone.utc)
    )
    event = original.append_job_event(
        job_id=job_id,
        owner=None,
        entry={
            "event": "snapshot",
            "timestamp": "2026-12-02T00:00:00+00:00",
            "snapshot": {"id": job_id, "state": "DONE", "progress": {"done": 7, "total": 7}},
        },
    )
    if late_registration:
        assert original.list_webhook_deliveries(job_id) == ([], 0)
        original.register_webhook(job_id=job_id, url="https://example.com/hook", events=["DONE"])
    before, total = original.list_webhook_deliveries(job_id)
    assert total == 1 and before[0].status == "pending" and before[0].attempts == 0
    delivery_id = before[0].id
    await original.aclose()

    # Reopen the database without any original snapshot, pending event or hook
    # cache. The new process-equivalent manager must discover the committed work.
    reopened = Store(config)
    received = []

    async def sender(url, payload):
        received.append((url, payload))

    manager = JobManager(store=reopened, webhook_sender=sender)
    try:
        assert not manager._snapshots and not manager._webhooks
        manager.start_webhook_dispatcher()
        await manager.wait_for_webhooks()
        assert len(received) == 1
        assert received[0][1] == {
            "delivery_id": delivery_id,
            "job_id": job_id,
            "state": "DONE",
            "event_sequence": event["sequence"],
            "timestamp": event["timestamp"],
            "snapshot": event["snapshot"],
        }
        records, _ = reopened.list_webhook_deliveries(job_id)
        assert records[0].status == "delivered" and records[0].attempts == 1
        await manager.wait_for_webhooks()
        assert len(received) == 1
    finally:
        await manager.shutdown()
        await reopened.aclose()


async def test_webhook_outbox_is_atomic_with_event_and_reports_overflow(tmp_path, monkeypatch):
    import app.store as store_module

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "atomic-callback"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    for index in range(3):
        store.register_webhook(
            job_id=job_id, url=f"https://example.com/hook/{index}", events=["DONE"]
        )
    entry = {
        "event": "snapshot",
        "timestamp": "2026-12-02T00:00:00Z",
        "snapshot": {"state": "DONE"},
    }
    enqueue = store._enqueue_webhooks_in_session

    def fail_after_enqueue(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise RuntimeError("injected transaction interruption")

    monkeypatch.setattr(store, "_enqueue_webhooks_in_session", fail_after_enqueue)
    with pytest.raises(RuntimeError, match="injected transaction"):
        store.append_job_event(job_id=job_id, owner=None, entry=entry)
    assert store.read_job_events(job_id, owner=None) == []
    assert store.list_webhook_deliveries(job_id) == ([], 0)
    monkeypatch.setattr(store, "_enqueue_webhooks_in_session", enqueue)
    monkeypatch.setattr(store_module, "WEBHOOK_BACKLOG_LIMIT", 2)
    store.append_job_event(job_id=job_id, owner=None, entry=entry)
    rows, total = store.list_webhook_deliveries(job_id)
    assert total == 3
    assert sum(row.status == "pending" for row in rows) == 2
    refused = [row for row in rows if row.status == "failed"]
    assert len(refused) == 1 and refused[0].last_error == "backlog_full"
    assert refused[0].attempts == 0 and refused[0].finished_at is not None
    assert len(store.read_job_events(job_id, owner=None)) == 1
    await store.aclose()


@pytest.mark.parametrize("failure_kind", ["http_503", "remote_protocol"])
async def test_webhook_outbox_retries_transient_failure_with_stable_identity(
    tmp_path, failure_kind
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "retry-callback"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    received = []

    async def sender(url, payload):
        received.append(dict(payload))
        if len(received) == 1:
            if failure_kind == "remote_protocol":
                raise jobs_module.httpcore.RemoteProtocolError("peer closed before response")
            raise jobs_module.WebhookDeliveryError("http_status", retryable=True, status=503)

    manager = JobManager(store=store, webhook_sender=sender)
    try:
        manager.register_webhook(job_id, url="https://example.com/hook", events=["DONE"])
        assert manager.get_snapshot(job_id) is not None
        manager._set_state(job_id, JobState.DONE)
        await manager.wait_for_webhooks(timeout_s=5)
        assert len(received) == 2 and received[0] == received[1]
        rows, total = store.list_webhook_deliveries(job_id)
        assert total == 1 and rows[0].status == "delivered" and rows[0].attempts == 2
        assert rows[0].last_error is None
    finally:
        await manager.shutdown()
        await store.aclose()


async def test_webhook_outbox_permanent_failures_and_unsubscribe_do_not_retry(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "refused-callback"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    calls = []

    async def sender(url, payload):
        calls.append(url)
        raise jobs_module.WebhookDeliveryError("http_status", retryable=False, status=403)

    manager = JobManager(store=store, webhook_sender=sender)
    try:
        manager.register_webhook(job_id, url="https://example.com/refused", events=["DONE"])
        assert manager.get_snapshot(job_id) is not None
        manager._set_state(job_id, JobState.DONE)
        await manager.wait_for_webhooks()
        rows, _ = store.list_webhook_deliveries(job_id)
        assert len(calls) == 1 and rows[0].status == "failed"
        assert rows[0].http_status == 403 and rows[0].attempts == 1
        manager.register_webhook(job_id, url="https://example.com/cancelled", events=["DONE"])
        store.append_job_event(
            job_id=job_id,
            owner=None,
            entry={
                "event": "snapshot",
                "timestamp": "2026-12-02T00:00:00Z",
                "snapshot": {"state": "DONE"},
            },
        )
        manager.delete_webhook(job_id, url="https://example.com/cancelled")
        await manager.wait_for_webhooks()
        rows, total = store.list_webhook_deliveries(job_id)
        assert total == 2 and {row.status for row in rows} == {"cancelled", "failed"}
        assert calls == ["https://example.com/refused"]
    finally:
        await manager.shutdown()
        await store.aclose()


async def test_webhook_outbox_shared_slots_bound_concurrent_managers(tmp_path):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    stores = [Store(config), Store(config)]
    job_id = "shared-callback-capacity"
    stores[0].allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    for index in range(16):
        stores[0].register_webhook(
            job_id=job_id, url=f"https://example.com/hook/{index}", events=["DONE"]
        )
    stores[0].append_job_event(
        job_id=job_id,
        owner=None,
        entry={
            "event": "snapshot",
            "timestamp": "2026-12-02T00:00:00Z",
            "snapshot": {"state": "DONE"},
        },
    )
    release, full = asyncio.Event(), asyncio.Event()
    ids = []
    active = peak = 0

    async def sender(url, payload):
        nonlocal active, peak
        ids.append(payload["delivery_id"])
        active += 1
        peak = max(peak, active)
        if active == 4:
            full.set()
        try:
            await release.wait()
            await asyncio.sleep(0.01)
        finally:
            active -= 1

    managers = [JobManager(store=store, webhook_sender=sender) for store in stores]
    for manager in managers:
        manager.start_webhook_dispatcher()
    drains = [asyncio.create_task(manager.wait_for_webhooks(timeout_s=5)) for manager in managers]
    try:
        await asyncio.wait_for(full.wait(), 3)
        assert peak == 4 and len(ids) == 4
        release.set()
        await asyncio.gather(*drains)
        assert peak == 4 and active == 0
        assert len(ids) == 16 and len(set(ids)) == 16
        rows, total = stores[0].list_webhook_deliveries(job_id)
        assert total == 16 and all(row.status == "delivered" and row.attempts == 1 for row in rows)
    finally:
        release.set()
        await asyncio.gather(*drains, return_exceptions=True)
        for manager in managers:
            await manager.shutdown()
        for store in stores:
            await store.aclose()


async def test_webhook_outbox_recovers_interrupted_attempt_only_after_slot_release(tmp_path):
    from app.queue import capture_writer_lock

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "interrupted-callback"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.register_webhook(job_id=job_id, url="https://example.com/hook", events=["DONE"])
    store.append_job_event(
        job_id=job_id,
        owner=None,
        entry={
            "event": "snapshot",
            "timestamp": "2026-12-02T00:00:00Z",
            "snapshot": {"state": "DONE"},
        },
    )
    received = []

    async def sender(url, payload):
        received.append(payload)

    manager = JobManager(store=store, webhook_sender=sender)
    try:
        with capture_writer_lock(store.db_path, "webhook-slot:0", retry_delay=1):
            interrupted = store.claim_webhook_delivery(slot=0)
            assert interrupted is not None
            manager.start_webhook_dispatcher()
            await manager.wait_for_webhooks(timeout_s=0.05)
            assert received == []
            rows, _ = store.list_webhook_deliveries(job_id)
            assert rows[0].status == "sending" and rows[0].attempts == 1
        # The OS fence is now gone, as on process exit. Retry keeps the identical
        # request and delivery ID because the former send may have reached its peer.
        await manager.wait_for_webhooks(timeout_s=3)
        assert received == [interrupted[1]]
        rows, _ = store.list_webhook_deliveries(job_id)
        assert rows[0].status == "delivered" and rows[0].attempts == 2
    finally:
        await manager.shutdown()
        await store.aclose()


async def test_webhook_outbox_retries_stop_at_limit_and_ignore_stale_acknowledgement(tmp_path):
    from app.queue import capture_writer_lock

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "exhausted-callback"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.register_webhook(job_id=job_id, url="https://example.com/hook", events=["DONE"])
    store.append_job_event(
        job_id=job_id,
        owner=None,
        entry={
            "event": "snapshot",
            "timestamp": "2026-12-02T00:00:00Z",
            "snapshot": {"state": "DONE"},
        },
    )
    previous_token = None
    current = 100.0
    try:
        with capture_writer_lock(store.db_path, "webhook-slot:0", retry_delay=1):
            for attempt in range(1, 6):
                claimed = store.claim_webhook_delivery(slot=0, now=current)
                assert claimed is not None
                delivery, _ = claimed
                assert delivery.attempts == attempt and delivery.lease_token is not None
                if previous_token is not None:
                    store.finish_webhook_delivery(
                        delivery_id=delivery.id, lease_token=previous_token
                    )
                    assert store.list_webhook_deliveries(job_id)[0][0].status == "sending"
                store.finish_webhook_delivery(
                    delivery_id=delivery.id,
                    lease_token=delivery.lease_token,
                    error="http_status",
                    retryable=True,
                    http_status=503,
                    retry_after=10000 if attempt == 1 else None,
                    now=current,
                )
                row = store.list_webhook_deliveries(job_id)[0][0]
                if attempt < 5:
                    delay = 300.0 if attempt == 1 else 2.0 ** (attempt - 1)
                    assert row.status == "pending" and row.next_attempt_at == current + delay
                    assert store.claim_webhook_delivery(slot=0, now=current + delay - 0.01) is None
                    current += delay
                else:
                    assert row.status == "failed" and row.attempts == 5
                    assert row.http_status == 503 and row.last_error == "http_status"
                    assert row.finished_at is not None
                previous_token = delivery.lease_token
            assert store.claim_webhook_delivery(slot=0, now=current + 10000) is None
            assert store.pending_webhook_deliveries() == 0
    finally:
        await store.aclose()


async def test_webhook_outbox_recovers_claim_after_real_process_death(tmp_path):
    import json

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    job_id = "process-death-callback"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.register_webhook(job_id=job_id, url="https://example.com/hook", events=["DONE"])
    store.append_job_event(
        job_id=job_id,
        owner=None,
        entry={
            "event": "snapshot",
            "timestamp": "2026-12-02T00:00:00Z",
            "snapshot": {"state": "DONE"},
        },
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """
import json, sys
from pathlib import Path
from app.store import StorageConfig, Store
from app.queue import capture_writer_lock
store = Store(StorageConfig(Path(sys.argv[1]), Path(sys.argv[2])))
with capture_writer_lock(store.db_path, "webhook-slot:0", retry_delay=1):
    delivery, payload = store.claim_webhook_delivery(slot=0)
    print(json.dumps(payload), flush=True)
    sys.stdin.read()
""",
        str(config.cache_root),
        str(store.db_path),
        cwd=ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    received = []

    async def sender(url, payload):
        received.append(payload)

    manager = JobManager(store=store, webhook_sender=sender)
    try:
        assert child.stdout is not None
        line = await asyncio.wait_for(child.stdout.readline(), 5)
        assert line, "Delivery claimant did not start"
        interrupted_payload = json.loads(line)
        manager.start_webhook_dispatcher()
        await manager.wait_for_webhooks(timeout_s=0.05)
        assert received == []
        child.terminate()
        assert await asyncio.wait_for(child.wait(), 3) != 0
        await manager.wait_for_webhooks(timeout_s=3)
        assert received == [interrupted_payload]
        row = store.list_webhook_deliveries(job_id)[0][0]
        assert row.status == "delivered" and row.attempts == 2
    finally:
        if child.returncode is None:
            child.terminate()
            await child.wait()
        await manager.shutdown()
        await store.aclose()


async def test_webhook_outbox_new_subscription_identity_preserves_other_jobs_events(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    try:
        for job_id in ("old-subscription", "new-subscription"):
            store.allocate_run(
                job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
            )
        old_hook = store.register_webhook(
            job_id="old-subscription", url="https://example.com/hook", events=["DONE"]
        )
        entry = {
            "event": "snapshot",
            "timestamp": "2026-12-02T00:00:00Z",
            "snapshot": {"state": "DONE"},
        }
        assert (
            store.append_job_event(job_id="old-subscription", owner=None, entry=entry)["sequence"]
            == 0
        )
        assert store.delete_webhooks(job_id="old-subscription", webhook_id=old_hook.id) == 1
        new_hook = store.register_webhook(
            job_id="new-subscription", url="https://example.com/hook", events=["DONE"]
        )
        assert old_hook.id is not None and new_hook.id is not None
        assert new_hook.id > old_hook.id, (
            "A retained delivery must keep its original subscription identity"
        )
        assert (
            store.append_job_event(job_id="new-subscription", owner=None, entry=entry)["sequence"]
            == 0
        )
        old_row = store.list_webhook_deliveries("old-subscription")[0][0]
        new_row = store.list_webhook_deliveries("new-subscription")[0][0]
        assert old_row.id != new_row.id
        assert old_row.status == "cancelled" and new_row.status == "pending"
        assert store.delete_webhooks(job_id="old-subscription", webhook_id=old_hook.id) == 0
        assert store.list_webhook_deliveries("new-subscription")[0][0].status == "pending"
        assert len(store.read_job_events("new-subscription", owner=None)) == 1
    finally:
        await store.aclose()


@pytest.mark.parametrize("managed_job", [False, True])
async def test_transient_webhook_drain_ignores_unrelated_due_and_delayed_work(
    tmp_path, managed_job
):
    import time
    from app.queue import capture_writer_lock
    from app.store import WebhookDelivery

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    for job_id in ("unrelated-retry", "unhooked-capture"):
        store.allocate_run(
            job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
        )
    store.register_webhook(
        job_id="unrelated-retry", url="https://example.com/hook", events=["DONE"]
    )
    store.append_job_event(
        job_id="unrelated-retry",
        owner=None,
        entry={
            "event": "snapshot",
            "timestamp": "2026-12-02T00:00:00Z",
            "snapshot": {"state": "DONE"},
        },
    )
    with capture_writer_lock(store.db_path, "webhook-slot:0", retry_delay=1):
        claimed = store.claim_webhook_delivery(slot=0)
        assert claimed is not None and claimed[0].lease_token is not None
        store.finish_webhook_delivery(
            delivery_id=claimed[0].id,
            lease_token=claimed[0].lease_token,
            error="http_status",
            retryable=True,
            http_status=429,
            retry_after=300,
            now=time.time(),
        )
    sent = []

    async def sender(url, payload):
        sent.append(payload)

    manager = JobManager(store=store, webhook_sender=sender)
    try:
        if managed_job:
            store.update_status(job_id="unhooked-capture", status=JobState.DONE)
            assert manager.get_snapshot("unhooked-capture") is not None
        # Both a finished unhooked capture and failed setup with no snapshots
        # must release their worker slot promptly despite another job's backoff.
        await asyncio.wait_for(manager.wait_for_webhooks(timeout_s=10), timeout=1)
        assert sent == []
        row = store.list_webhook_deliveries("unrelated-retry")[0][0]
        assert row.status == "pending" and row.attempts == 1
        with store.session() as session:
            due = session.get(WebhookDelivery, row.id)
            assert due is not None
            due.next_attempt_at = 0
            session.add(due)
            session.commit()
        # Excluding unrelated work from the count is insufficient: due claims
        # must use the same scope as the capture's drain.
        await asyncio.wait_for(manager.wait_for_webhooks(timeout_s=10), timeout=1)
        assert sent == [] and store.list_webhook_deliveries("unrelated-retry")[0][0].attempts == 1
        manager.start_webhook_dispatcher()
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(sent) == 1
        assert store.list_webhook_deliveries("unrelated-retry")[0][0].status == "delivered"
    finally:
        await manager.shutdown()
        await store.aclose()


async def test_webhook_subscription_limit_applies_before_run_allocation(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store)
    job_id = "pending-hook-limit"
    manager._snapshots[job_id] = {"id": job_id, "url": "https://example.com", "state": "QUEUED"}
    store.append_job_event(
        job_id=job_id,
        owner=None,
        entry={
            "event": "snapshot",
            "timestamp": "2026-12-11T01:02:03+00:00",
            "snapshot": dict(manager._snapshots[job_id]),
            "data": {"local_admission": True},
        },
    )
    try:
        for index in range(32):
            manager.register_webhook(job_id, url=f"https://example.com/hook/{index}")
        manager.register_webhook(job_id, url="https://example.com/hook/0")
        with pytest.raises(ValueError, match="subscription limit"):
            manager.register_webhook(job_id, url="https://example.com/overflow")
        assert len(manager._pending_webhooks[job_id]) == 32
        store.allocate_run(
            job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
        )
        await manager._persist_pending_webhooks(job_id)
        assert len(store.list_webhooks(job_id)) == 32
        manager.register_webhook(job_id, url="https://example.com/hook/0")
        assert len(store.list_webhooks(job_id)) == 32
        with pytest.raises(ValueError, match="subscription limit"):
            manager.register_webhook(job_id, url="https://example.com/overflow")
    finally:
        await manager.shutdown()
        await store.aclose()


async def test_cold_manager_webhooks_follow_persisted_subscriptions(tmp_path: Path):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    api_store = Store(config)
    worker_store = Store(config)
    job_id = "persisted-hook-job"
    api_store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    api = JobManager(store=api_store)
    sent = []

    async def sender(url, payload):
        sent.append((url, payload["state"]))

    worker = JobManager(store=worker_store, webhook_sender=sender)
    try:
        # Neither process has an in-memory registration or snapshot yet.
        api.register_webhook(job_id, url="https://example.com/first", events=["DONE"])
        assert api._snapshots == {} and worker._webhooks == {}
        assert worker.get_snapshot(job_id) is not None
        worker._set_state(job_id, JobState.DONE)
        await worker.wait_for_webhooks()
        assert sent == [("https://example.com/first", "DONE")]

        # A running worker must observe remote additions and removals.
        api.delete_webhook(job_id, url="https://example.com/first")
        api.register_webhook(job_id, url="https://example.com/replacement", events=["FAILED"])
        worker._set_state(job_id, JobState.DONE)
        await worker.wait_for_webhooks()
        assert sent == [("https://example.com/first", "DONE")]
        worker._set_state(job_id, JobState.FAILED)
        await worker.wait_for_webhooks()
        assert sent == [
            ("https://example.com/first", "DONE"),
            ("https://example.com/replacement", "FAILED"),
        ]
        assert worker._webhook_tasks == set()
        with pytest.raises(KeyError):
            api.register_webhook("missing-hook-job", url="https://example.com/missing")
        assert "missing-hook-job" not in api._webhooks
    finally:
        await api.shutdown()
        await worker.shutdown()
        await api_store.aclose()
        await worker_store.aclose()


async def test_webhook_drain_waits_for_delivery_and_cancels_on_deadline(tmp_path: Path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "bounded-hook-job"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    started, released, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def sender(url, payload):
        started.set()
        try:
            await released.wait()
        finally:
            closed.set()

    manager = JobManager(store=store, webhook_sender=sender)
    try:
        manager.register_webhook(job_id, url="https://example.com/hook", events=["DONE"])
        assert manager.get_snapshot(job_id) is not None
        manager._set_state(job_id, JobState.DONE)
        drain = asyncio.create_task(manager.wait_for_webhooks(timeout_s=2))
        await asyncio.wait_for(started.wait(), 2)
        assert not drain.done() and not closed.is_set()
        released.set()
        await asyncio.wait_for(drain, 2)
        assert closed.is_set() and manager._webhook_tasks == set()

        started.clear()
        released.clear()
        closed.clear()
        manager.register_webhook(job_id, url="https://example.com/second-hook", events=["DONE"])
        manager._set_state(job_id, JobState.DONE)
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(manager.wait_for_webhooks(timeout_s=0.05), 2)
        assert closed.is_set() and manager._webhook_tasks == set()
    finally:
        released.set()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("during_flush", [False, True])
async def test_webhook_drain_cancellation_reaps_delivery(tmp_path, during_flush):
    entered, release = Event(), Event()

    class GatedStore(Store):
        def append_job_event(self, *, job_id, owner, entry):
            if entry["event"] == "drain-barrier":
                entered.set()
                assert release.wait(3), "journal barrier was not released"
            return super().append_job_event(job_id=job_id, owner=owner, entry=entry)

    store = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "cancel-hook-job"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    started, closed = asyncio.Event(), asyncio.Event()

    async def sender(url, payload):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    manager = JobManager(store=store, webhook_sender=sender)
    drain = None
    try:
        manager.register_webhook(job_id, url="https://example.com/hook", events=["DONE"])
        assert manager.get_snapshot(job_id) is not None
        manager._set_state(job_id, JobState.DONE)
        await asyncio.wait_for(started.wait(), 2)
        if during_flush:
            manager._record_custom_event(job_id, "drain-barrier", {})
            assert await asyncio.to_thread(entered.wait, 2)
        drain = asyncio.create_task(manager.wait_for_webhooks())
        await asyncio.sleep(0)
        drain.cancel()
        if during_flush:
            await asyncio.sleep(0)
            assert not drain.done() and not closed.is_set()
            drain.cancel()
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(drain, 2)
        assert closed.is_set() and manager._webhook_tasks == set()
    finally:
        release.set()
        if drain is not None:
            await asyncio.gather(drain, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


@pytest.fixture
async def webhook_metadata_manager(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)

    async def sender(url, payload):
        pass  # Metadata tests acknowledge callbacks locally, without HTTP.

    manager = JobManager(store=store, runner=_fake_runner, webhook_sender=sender)
    try:
        yield store, manager
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.asyncio
async def test_register_webhook_persists_to_store(webhook_metadata_manager):
    store, manager = webhook_metadata_manager
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/web"))
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    await manager.flush_events()

    manager.register_webhook(job_id, url="https://example.com/hook", events=[JobState.DONE.value])

    records = store.list_webhooks(job_id)
    assert len(records) == 1
    assert records[0].url == "https://example.com/hook"
    assert records[0].events == [JobState.DONE.value]


@pytest.mark.asyncio
async def test_delete_webhook_removes_from_store(webhook_metadata_manager):
    store, manager = webhook_metadata_manager
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/web"))
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    await manager.flush_events()
    manager.register_webhook(job_id, url="https://example.com/hook", events=[JobState.DONE.value])
    records = store.list_webhooks(job_id)
    assert records
    deleted = manager.delete_webhook(job_id, url="https://example.com/hook")
    assert deleted == 1
    assert store.list_webhooks(job_id) == []


@pytest.mark.asyncio
async def test_delete_webhook_after_job_cleanup(webhook_metadata_manager):
    store, manager = webhook_metadata_manager
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/web"))
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    await manager.flush_events()
    manager.register_webhook(job_id, url="https://example.com/hook", events=[JobState.DONE.value])
    # simulate job cleanup (no snapshot in memory)
    manager._snapshots.pop(job_id, None)
    deleted = manager.delete_webhook(job_id, url="https://example.com/hook")
    assert deleted == 1
    assert store.list_webhooks(job_id) == []


def test_delete_webhook_removes_records(tmp_path: Path):
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)
    job_id = "job-cleanup"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.register_webhook(job_id=job_id, url="https://example.com/webhook", events=["DONE"])

    deleted = store.delete_webhook(job_id, url="https://example.com/webhook")

    assert deleted == 1
    assert store.list_webhooks(job_id) == []


@pytest.mark.asyncio
async def test_delete_webhook_requires_both_identifiers(webhook_metadata_manager):
    """When both id and url are provided, both must match before removal."""

    store, manager = webhook_metadata_manager
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/web"))
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    await manager.flush_events()
    manager.register_webhook(job_id, url="https://example.com/hook", events=[JobState.DONE.value])
    records = store.list_webhooks(job_id)
    assert len(records) == 1
    webhook_id = records[0].id
    assert webhook_id is not None

    deleted = manager.delete_webhook(
        job_id, webhook_id=webhook_id + 1, url="https://example.com/hook"
    )

    assert deleted == 0
    # Store still has the record because the ID mismatch prevented deletion.
    assert len(store.list_webhooks(job_id)) == 1
    assert manager._webhooks[job_id], "cached webhook list should remain intact"


@pytest.mark.asyncio
async def test_cache_key_changes_when_cft_version_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Changing the CfT build should invalidate the cache key."""

    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    url = "https://example.com/cache-cft"
    first = await manager.create_job(JobCreateRequest(url=url, reuse_cache=False))
    await manager._tasks[first["id"]]

    base_settings = jobs_module.global_settings
    mutated_settings = replace(
        base_settings,
        browser=replace(base_settings.browser, cft_version="chrome-999.0.0"),
    )
    monkeypatch.setattr(jobs_module, "global_settings", mutated_settings)
    try:
        second = await manager.create_job(JobCreateRequest(url=url))
        assert second["state"] != JobState.DONE.value
        await manager._tasks[second["id"]]
    finally:
        monkeypatch.setattr(jobs_module, "global_settings", base_settings)


@pytest.mark.asyncio
async def test_cache_key_changes_when_ocr_model_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Switching OCR models must produce a distinct cache key."""

    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    url = "https://example.com/cache-ocr"
    first = await manager.create_job(JobCreateRequest(url=url, reuse_cache=False))
    await manager._tasks[first["id"]]

    base_settings = jobs_module.global_settings
    mutated_settings = replace(
        base_settings,
        ocr=replace(base_settings.ocr, model="olmOCR-2-7B-NEW"),
    )
    monkeypatch.setattr(jobs_module, "global_settings", mutated_settings)
    try:
        second = await manager.create_job(JobCreateRequest(url=url))
        assert second["state"] != JobState.DONE.value
        await manager._tasks[second["id"]]
    finally:
        monkeypatch.setattr(jobs_module, "global_settings", base_settings)


@pytest.mark.parametrize(
    "server,local,change",
    [
        ("https://old.example/v1", None, {"server_url": "https://new.example/v1"}),
        (
            "https://old.example/layout_parsing",
            None,
            {"server_url": "https://new.example/layout_parsing"},
        ),
        (
            "https://fallback.example/v1",
            "http://localhost:8100/v1",
            {"local_url": "http://localhost:8200/v1"},
        ),
        (
            "https://old.example/v1",
            "http://localhost:8100/v1",
            {"server_url": "https://new.example/v1"},
        ),
    ],
)
async def test_cache_hits_require_the_same_compatible_ocr_routes(
    tmp_path,
    monkeypatch,
    server,
    local,
    change,
):
    """Same model and browser, different provider deployment or failover route."""
    settings = jobs_module.global_settings
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            backend="auto",
            remote_provider=None,
            model="glm-ocr",
            server_url=server,
            local_url=local,
            api_key="fixture-initial-secret",
        ),
    )
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        result, artifacts = await _fake_runner(**kwargs)
        backend = jobs_module.resolve_ocr_backend(jobs_module.global_settings)
        result.manifest.backend_id = backend.backend_id
        result.manifest.backend_mode = backend.backend_mode
        result.manifest.hardware_path = backend.hardware_path
        result.manifest.fallback_chain = list(backend.fallback_chain)
        store.write_manifest(job_id=kwargs["job_id"], manifest=result.manifest)
        return result, artifacts

    manager = JobManager(store=store, runner=runner)
    request = JobCreateRequest(url="https://example.com/deployment-cache")
    try:
        first = await manager.create_job(request)
        await manager._tasks[first["id"]]
        rotated = replace(
            settings,
            ocr=replace(
                settings.ocr,
                api_key="fixture-rotated-secret",
                server_url=server + "/",
            ),
        )
        monkeypatch.setattr(jobs_module, "global_settings", rotated)
        assert (await manager.create_job(request))["cache_hit"] is True
        assert calls == [first["id"]]
        changed = replace(settings, ocr=replace(settings.ocr, **change))
        monkeypatch.setattr(jobs_module, "global_settings", changed)
        second = await manager.create_job(request)
        assert not second["cache_hit"]
        await manager._tasks[second["id"]]
        assert calls == [first["id"], second["id"]]
        assert (await manager.create_job(request))["cache_hit"] is True
        first_record = store.fetch_run(first["id"])
        second_record = store.fetch_run(second["id"])
        assert first_record is not None and second_record is not None
        assert first_record.cache_key != second_record.cache_key
    finally:
        await manager.shutdown()
        await store.aclose()


def test_compatible_cache_identity_uses_actual_payload_and_normalized_endpoint(monkeypatch):
    from app import ocr_client

    base = jobs_module.global_settings
    settings = replace(
        base,
        ocr=replace(
            base.ocr,
            backend="auto",
            remote_provider=None,
            local_url=None,
            model="olmOCR-2-7B-1025-FP8",
            server_url="https://provider.example/v1",
        ),
    )
    request = JobCreateRequest(url="https://example.com/wire-cache", ocr_policy=settings.ocr.model)
    config = jobs_module._build_capture_config(request, settings)
    original = jobs_module._build_cache_seed(config=config, settings=settings)
    explicit = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://provider.example/v1/chat/completions",
        ),
    )
    assert jobs_module._build_cache_seed(config=config, settings=explicit) == original
    monkeypatch.setattr(
        ocr_client, "OLMOCR_V4_YAML_PROMPT", "Read the image in a different language."
    )
    assert jobs_module._build_cache_seed(config=config, settings=settings) != original


@pytest.fixture
def native_ocr_settings():
    settings = jobs_module.global_settings
    return replace(
        settings,
        ocr=replace(
            settings.ocr,
            remote=replace(
                settings.ocr.remote,
                openai_api_key="fixture-openai-key",
                anthropic_api_key="fixture-anthropic-key",
                gemini_api_key="fixture-gemini-key",
            ),
        ),
    )


@pytest.fixture
def native_dispatch_queue():
    from unittest.mock import create_autospec

    from app.queue import JobQueue

    return create_autospec(JobQueue, instance=True)


@pytest.mark.parametrize(
    "policy,endpoint_field,model",
    [
        ("luna", "openai_base_url", "gpt-6-luna"),
        ("haiku", "anthropic_base_url", "claude-haiku-5-5"),
        ("hydrogen", "gemini_base_url", "gemini-4-hydrogen"),
    ],
)
def test_native_ocr_cache_identity_covers_actual_request_semantics(
    monkeypatch, native_ocr_settings, policy, endpoint_field, model
):
    from app import remote_ocr
    from app.ocr_policy import settings_for_policy

    settings = settings_for_policy(native_ocr_settings, policy)
    request = JobCreateRequest(url="https://example.com/native-cache", ocr_policy=policy)
    config = jobs_module._build_capture_config(request, settings)
    assert config.ocr_policy == policy
    assert config.ocr_model == model
    assert config.ocr_use_fp8 is False
    assert config.ocr_max_tiles_in_flight == settings.ocr.max_concurrency
    default_config = jobs_module._build_capture_config(JobCreateRequest(url=request.url), settings)
    assert default_config.ocr_policy == model
    assert default_config.ocr_model == model
    original = jobs_module._build_cache_seed(config=config, settings=settings)
    remote = settings.ocr.remote
    for changes in (
        {endpoint_field: "https://controlled-ocr.example/v2"},
        {"max_output_tokens": remote.max_output_tokens + 1},
        {"reasoning_effort": "high" if remote.reasoning_effort != "high" else "low"},
        {"transport": "httpx" if remote.transport != "httpx" else "asupersync"},
    ):
        changed = replace(settings, ocr=replace(settings.ocr, remote=replace(remote, **changes)))
        assert jobs_module._build_cache_seed(config=config, settings=changed) != original, changes

    # How many tiles are read at once doesn't change what is read.
    slower = replace(settings, ocr=replace(settings.ocr, min_concurrency=1, max_concurrency=1))
    assert jobs_module._build_cache_seed(config=config, settings=slower) == original
    different_model = replace(settings, ocr=replace(settings.ocr, model="controlled-other-model"))
    assert jobs_module._build_cache_seed(config=config, settings=different_model) != original
    different_provider = replace(
        settings,
        ocr=replace(
            settings.ocr,
            remote_provider="anthropic" if settings.ocr.remote_provider == "openai" else "openai",
        ),
    )
    assert jobs_module._build_cache_seed(config=config, settings=different_provider) != original
    monkeypatch.setattr(remote_ocr, "OCR_PROMPT", remote_ocr.OCR_PROMPT + " Preserve captions.")
    assert jobs_module._build_cache_seed(config=config, settings=settings) != original


@pytest.mark.parametrize(
    "policy,inactive_endpoint",
    [("luna", "anthropic_base_url"), ("haiku", "gemini_base_url"), ("hydrogen", "openai_base_url")],
)
def test_native_ocr_cache_ignores_credentials_and_inactive_settings(
    native_ocr_settings, policy, inactive_endpoint
):
    from app.ocr_policy import settings_for_policy

    settings = settings_for_policy(native_ocr_settings, policy)
    request = JobCreateRequest(url="https://example.com/native-cache", ocr_policy=policy)
    config = jobs_module._build_capture_config(request, settings)
    original = jobs_module._build_cache_seed(config=config, settings=settings)
    rotated = replace(
        settings,
        ocr=replace(
            settings.ocr,
            api_key="rotated-generic-key",
            server_url="https://unused-olm.example/v1",
            local_url="http://unused-local.example/v1",
            remote=replace(
                settings.ocr.remote,
                openai_api_key="rotated-openai-key",
                anthropic_api_key="rotated-anthropic-key",
                gemini_api_key="rotated-gemini-key",
                runtime_binary="/operator/alternate-runtime",
                timeout_s=settings.ocr.remote.timeout_s + 1,
                **{inactive_endpoint: "https://unused-native.example/v2"},
            ),
        ),
    )
    assert jobs_module._build_cache_seed(config=config, settings=rotated) == original


async def test_native_ocr_job_cache_reuses_aliases_and_credentials_but_not_changed_output(
    tmp_path, monkeypatch, native_ocr_settings
):
    from app import remote_ocr
    from app.ocr_policy import settings_for_policy

    settings = settings_for_policy(native_ocr_settings, "luna")
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr, remote=replace(settings.ocr.remote, openai_api_key="fixture-key")
        ),
    )
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["config"].cache_key)
        result, artifacts = await _fake_runner(**kwargs)
        active = settings_for_policy(jobs_module.global_settings, kwargs["request"].ocr_policy)
        backend = jobs_module.resolve_ocr_backend(active)
        # Store normalizes the runtime key from recorded provenance. This
        # capture fixture must report the selected native backend honestly.
        result.manifest.backend_id = backend.backend_id
        result.manifest.backend_mode = backend.backend_mode
        result.manifest.hardware_path = backend.hardware_path
        result.manifest.fallback_chain = list(backend.fallback_chain)
        kwargs["store"].write_manifest(job_id=kwargs["job_id"], manifest=result.manifest)
        return result, artifacts

    manager = JobManager(store=store, runner=runner)
    request = JobCreateRequest(url="https://example.com/native-cache", ocr_policy="luna")
    try:
        first = await manager.create_job(request)
        await manager._tasks[first["id"]]
        same_model = request.model_copy(update={"ocr_policy": settings.ocr.model})
        assert (await manager.create_job(same_model))["cache_hit"] is True
        assert len(calls) == 1

        settings = replace(
            settings,
            ocr=replace(
                settings.ocr, remote=replace(settings.ocr.remote, openai_api_key="new-key")
            ),
        )
        monkeypatch.setattr(jobs_module, "global_settings", settings)
        assert (await manager.create_job(request))["cache_hit"] is True
        assert len(calls) == 1

        for changes in (
            {"max_output_tokens": settings.ocr.remote.max_output_tokens + 1},
            {"reasoning_effort": "high"},
            {"openai_base_url": "https://controlled-ocr.example/v2"},
        ):
            settings = replace(
                settings,
                ocr=replace(settings.ocr, remote=replace(settings.ocr.remote, **changes)),
            )
            monkeypatch.setattr(jobs_module, "global_settings", settings)
            changed = await manager.create_job(request)
            assert not changed["cache_hit"], changes
            await manager._tasks[changed["id"]]
            assert (await manager.create_job(request))["cache_hit"] is True
        monkeypatch.setattr(remote_ocr, "OCR_PROMPT", remote_ocr.OCR_PROMPT + " Preserve captions.")
        changed = await manager.create_job(request)
        assert not changed["cache_hit"]
        await manager._tasks[changed["id"]]
        assert len(calls) == len(set(calls)) == 5
    finally:
        await manager.shutdown()
        store.engine.dispose()


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://name:secret@fixture.test/v1",
        "https://fixture.test/v1?key=secret",
        "https://fixture.test/v1#fragment",
        "file:///tmp/ocr",
    ],
)
async def test_native_ocr_bad_endpoint_fails_before_job_admission(
    tmp_path, monkeypatch, native_ocr_settings, endpoint
):
    from app.ocr_policy import settings_for_policy

    settings = settings_for_policy(native_ocr_settings, "luna")
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            remote=replace(
                settings.ocr.remote, openai_api_key="fixture-key", openai_base_url=endpoint
            ),
        ),
    )
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    try:
        with pytest.raises(ValueError, match="Native OCR base URL"):
            await manager.create_job(
                JobCreateRequest(url="https://example.com/native-cache", ocr_policy="luna")
            )
        assert manager._snapshots == {}
        assert manager._tasks == {}
        assert manager._submitting == 0
        assert store.list_runs()[1] == 0
    finally:
        await manager.shutdown()
        store.engine.dispose()


@pytest.mark.parametrize(
    "policy,key_field,key_name",
    [
        ("luna", "openai_api_key", "OPENAI_API_KEY"),
        ("haiku", "anthropic_api_key", "ANTHROPIC_API_KEY"),
        ("hydrogen", "gemini_api_key", "GEMINI_API_KEY"),
    ],
)
@pytest.mark.parametrize("credential", [None, "", "private-key\r\ninjected-header"])
@pytest.mark.parametrize("durable", [False, True])
async def test_native_ocr_public_admission_requires_selected_provider_credentials(
    tmp_path,
    monkeypatch,
    native_ocr_settings,
    native_dispatch_queue,
    policy,
    key_field,
    key_name,
    credential,
    durable,
):
    import httpx
    from app import main

    settings = replace(
        native_ocr_settings,
        REQUIRE_API_KEY=False,
        ocr=replace(
            native_ocr_settings.ocr,
            api_key="generic-key-must-not-be-used",
            remote=replace(native_ocr_settings.ocr.remote, **{key_field: credential}),
        ),
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    invoked = False

    async def capture(**kwargs):
        nonlocal invoked
        invoked = True
        return await _fake_runner(**kwargs)

    manager = JobManager(
        store=store, runner=capture, dispatch_queue=native_dispatch_queue if durable else None
    )
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/jobs", json={"url": "https://example.com/native-cache", "ocr_policy": policy}
            )
        assert response.status_code == 400
        assert key_name in response.json()["detail"]
        assert "private-key" not in response.text
        assert "generic-key-must-not-be-used" not in response.text
        assert not invoked
        assert manager._snapshots == {} and manager._tasks == {}
        assert manager._submitting == 0
        assert store.list_runs()[1] == 0
        assert store.pending_dispatches() == []
        native_dispatch_queue.enqueue.assert_not_awaited()
    finally:
        await manager.shutdown()
        store.engine.dispose()


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize(
    "policy,provider,mode,model,suffix",
    [
        ("luna", "openai", "openai-responses", "gpt-6-luna", "/responses"),
        ("haiku", "anthropic", "anthropic-messages", "claude-haiku-5-5", "/messages"),
        ("hydrogen", "gemini", "gemini-interactions", "gemini-4-hydrogen", "/interactions"),
    ],
)
async def test_native_ocr_pipeline_persists_selected_policy_under_legacy_defaults(
    tmp_path,
    monkeypatch,
    native_ocr_settings,
    native_dispatch_queue,
    policy,
    provider,
    mode,
    model,
    suffix,
    durable,
):
    """Exercise real pipeline/protocol/stitch/storage wiring, not live OCR quality."""
    import base64
    import hashlib
    import json

    import httpx
    import pyvips
    from app import ocr_client
    from app.ocr_policy import settings_for_policy
    from app.schemas import ManifestOCRBatch
    from app.worker_capacity import SharedResourceCapacity
    from tests.test_remote_ocr import response_document

    legacy = replace(
        native_ocr_settings,
        ocr=replace(
            native_ocr_settings.ocr,
            remote_provider=None,
            model="olmOCR-2-7B-1025-FP8",
            use_fp8=True,
            daily_quota_tiles=None,
            global_max_concurrency=3,
        ),
    )
    monkeypatch.setattr(jobs_module, "global_settings", legacy)
    request = JobCreateRequest(url="https://example.com/native-pipeline", ocr_policy=policy)
    selected = settings_for_policy(legacy, request.ocr_policy)
    config = jobs_module._build_capture_config(request, selected)
    assert config.ocr_model == model and config.ocr_use_fp8 is False
    assert config.ocr_max_tiles_in_flight == selected.ocr.max_concurrency

    # An authored high-contrast image, encoded by the same native image library
    # as capture; HTTP replies below are protocol fixtures, not an OCR oracle.
    pixels = pyvips.Image.black(32, 16).new_from_image([255, 255, 255])
    pixels = pixels.draw_rect([0, 0, 0], 4, 4, 24, 8, fill=True)
    png = pixels.pngsave_buffer(compression=9, interlace=False, palette=False)
    tile = TileSlice(
        index=0,
        png_bytes=png,
        sha256=hashlib.sha256(png).hexdigest(),
        width=32,
        height=16,
        scale=1.0,
        source_y_offset=0,
        viewport_y_offset=0,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    manifest = CaptureManifest(
        url=request.url,
        cft_label="controlled-fixture",
        cft_version=legacy.browser.cft_version,
        playwright_channel="controlled-fixture",
        playwright_version="controlled-fixture",
        browser_transport=legacy.browser.browser_transport,
        screenshot_style_hash="authored-native-png",
        viewport_width=32,
        viewport_height=16,
        device_scale_factor=1,
        long_side_px=1288,
        capture_ms=0,
        tiles_total=1,
        scroll_policy=ScrollPolicy(
            settle_ms=0, max_steps=1, viewport_overlap_px=0, viewport_step_px=16
        ),
        sweep_stats=SweepStats(
            sweep_count=1,
            total_scroll_height=16,
            shrink_events=0,
            retry_attempts=0,
            overlap_pairs=0,
            overlap_match_ratio=0.0,
        ),
        user_agent="controlled-native-pipeline",
        shrink_retry_limit=0,
        blocklist_version="fixture",
        blocklist_hits={},
        warnings=[],
        overlap_match_ratio=0.0,
        validation_failures=[],
        profile_id=None,
        # Stale capture-stage values must be replaced by the actual OCR path.
        selected_ocr_policy=legacy.ocr.model,
        ocr_model=legacy.ocr.model,
        served_ocr_model="unverified-legacy-guess",
        ocr_use_fp8=True,
        ocr_prompt_template="olmocr_v4",
    )
    result = CaptureResult(tiles=[tile], manifest=manifest)
    document = response_document(mode)
    document.pop("model")
    outgoing = []
    clients = []

    async def respond(http_request):
        outgoing.append(http_request)
        # The provider must run under the executing Store's admission limit,
        # even when the application's default database points elsewhere.
        capacity = SharedResourceCapacity(store.db_path, 3, resource="ocr")
        held = []
        try:
            for _ in range(2):
                lease = capacity.try_acquire()
                assert lease is not None
                held.append(lease)
            assert capacity.try_acquire() is None
        finally:
            for lease in held:
                lease.close()
            capacity.close()
        return httpx.Response(200, json=document, headers={"x-request-id": "pipeline-response"})

    def remote_client(*, settings):
        assert settings.remote_provider == provider
        assert settings.model == model
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(client)
        return client

    monkeypatch.setattr(ocr_client, "remote_client", remote_client)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "native-pipeline"
    front = None
    worker = None
    try:
        if durable:

            async def capture(selected_config):
                assert selected_config.ocr_policy == policy
                assert selected_config.ocr_model == model
                assert selected_config.ocr_use_fp8 is False
                return result

            monkeypatch.setattr(jobs_module, "capture_tiles", capture)
            front = JobManager(store=store, dispatch_queue=native_dispatch_queue)
            worker = JobManager(store=store)
            admission = await front.create_job(request)
            job_id = admission["id"]
            assert admission["state"] == JobState.QUEUED.value
            envelope = native_dispatch_queue.enqueue.call_args.kwargs
            assert envelope["job_id"] == job_id
            assert envelope["request_options"]["ocr_policy"] == policy
            assert envelope["cache_key"] == jobs_module._build_cache_key(
                config=config, settings=selected
            )
            assert "fixture-openai-key" not in json.dumps(envelope)
            assert "fixture-anthropic-key" not in json.dumps(envelope)
            assert "fixture-gemini-key" not in json.dumps(envelope)
            terminal = await worker.run_queued_capture(
                job_id,
                JobCreateRequest.model_validate(envelope["request_options"]),
                retry=False,
                cache_key=envelope["cache_key"],
                recover_interrupted=True,
            )
            assert terminal["state"] == JobState.DONE.value
            assert store.pending_dispatches() == []
            ocr_ms, stitch_ms = manifest.ocr_ms, manifest.stitch_ms
            assert (await front.create_job(request))["cache_hit"] is True
            native_dispatch_queue.enqueue.assert_awaited_once()
        else:
            store.allocate_run(
                job_id=job_id, url=request.url, started_at=datetime.now(timezone.utc)
            )
            markdown, ocr_ms, stitch_ms, _ = await jobs_module._run_ocr_pipeline(
                job_id=job_id,
                capture_result=result,
                request=request,
                config=config,
                capacity_db_path=store.db_path,
            )
            store.write_tiles(job_id=job_id, tiles=result.tiles)
            store.write_manifest(job_id=job_id, manifest=manifest)
            store.write_markdown(job_id=job_id, content=markdown, embed_model="hash-bucket-v1")
        assert ocr_ms is not None and ocr_ms >= 0
        assert stitch_ms is not None and stitch_ms >= 0
        assert "# Read me" in store.read_markdown(job_id)
        assert "Body." in store.read_markdown(job_id)
        assert len(outgoing) == len(clients) == 1 and clients[0].is_closed
        assert outgoing[0].url.path.endswith(suffix)
        payload = json.loads(outgoing[0].content)
        assert payload["model"] == model
        if provider == "openai":
            image_data = payload["input"][0]["content"][1]["image_url"].split(",", 1)[1]
        elif provider == "anthropic":
            image_data = payload["messages"][0]["content"][0]["source"]["data"]
        else:
            image_data = payload["input"][1]["data"]
        assert base64.b64decode(image_data) == png

        persisted = store.read_manifest(job_id)
        assert persisted["requested_ocr_policy"] == policy
        assert persisted["selected_ocr_policy"] == model
        assert persisted["selected_ocr_model"] == persisted["ocr_model"] == model
        assert persisted["ocr_use_fp8"] is False
        assert persisted["ocr_global_max_concurrency"] == 3
        assert persisted["ocr_prompt_template"] == "generic_ocr"
        assert persisted["backend_id"] == f"{provider}-remote-native"
        assert persisted["backend_mode"] == mode
        assert persisted["served_ocr_model"] is None
        assert persisted["served_ocr_models"] == []
        batch = ManifestOCRBatch.model_validate(persisted["ocr_batches"][0])
        assert batch.requested_model == model and batch.served_model is None
        assert batch.request_id == "pipeline-response"
        assert batch.usage["input_tokens"] == 10 and batch.usage["output_tokens"] == 20
        assert batch.usage["reasoning_tokens"] == 7 and batch.usage["cached_input_tokens"] == 4
        record = store.fetch_run(job_id)
        assert record is not None and record.ocr_model == model
        assert record.backend_id == f"{provider}-remote-native" and record.backend_mode == mode
        assert jobs_module.global_settings.ocr.remote_provider is None
    finally:
        if front is not None:
            await front.shutdown()
        if worker is not None:
            await worker.shutdown()
        for client in clients:
            await client.aclose()
        store.engine.dispose()


def test_refresh_manifest_cache_key_uses_runtime_backend_path() -> None:
    manifest = types.SimpleNamespace(
        cache_seed="seed-abc",
        backend_id="glm-ocr-remote-openai",
        backend_mode="openai-compatible",
        hardware_path="remote",
        fallback_chain=["glm-ocr-local-openai", "glm-ocr-remote-openai"],
        cache_key="stale-key",
    )

    jobs_module._refresh_manifest_cache_key(cast(Any, manifest))

    assert manifest.cache_key == jobs_module._build_runtime_cache_key(
        cache_seed="seed-abc",
        backend_id="glm-ocr-remote-openai",
        backend_mode="openai-compatible",
        hardware_path="remote",
        fallback_chain=["glm-ocr-local-openai", "glm-ocr-remote-openai"],
    )


class _DeleteStubStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None, str | None]] = []

    def delete_webhooks(
        self, *, job_id: str, webhook_id: int | None = None, url: str | None = None
    ) -> int:
        self.calls.append((job_id, webhook_id, url))
        raise KeyError("Run not allocated yet")


def test_delete_webhook_handles_pending_entries():
    store = _DeleteStubStore()
    manager = JobManager(store=cast(Store, store), runner=_fake_runner)
    job_id = "pending-job"
    manager._snapshots[job_id] = {
        "id": job_id,
        "url": "https://example.com",
        "state": JobState.CAPTURING,
    }
    manager._webhooks[job_id] = [{"url": "https://example.com/hook"}]
    manager._pending_webhooks[job_id] = [{"url": "https://example.com/hook"}]

    deleted = manager.delete_webhook(job_id, url="https://example.com/hook")

    assert deleted == 1
    assert manager._webhooks.get(job_id) is None
    assert manager._pending_webhooks.get(job_id) is None
    assert store.calls == [(job_id, None, "https://example.com/hook")]


def test_delete_webhook_unknown_job_propagates_keyerror():
    store = _DeleteStubStore()
    manager = JobManager(store=cast(Store, store), runner=_fake_runner)

    with pytest.raises(KeyError):
        manager.delete_webhook("missing-job", url="https://example.com/hook")


@pytest.mark.asyncio
async def test_job_manager_stage_progress_and_global_stream(tmp_path: Path):
    """Multi-tile capture emits monotonic stage + tile progress to per-job and global subscribers."""
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)

    async def _staged_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        report = getattr(config, "report_stage", None)
        if callable(report):
            report("NAVIGATING")
            report("SCROLLING")
            report("CAPTURING")
            report("TILING", 0, 3)
            report("OCR_SUBMITTING", 0, 3)
            for idx in range(1, 4):
                report("OCR_WAITING", idx, 3)
            report("STITCHING", 3, 3)
        res, artifacts = await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )
        res.manifest.tiles_total = 3
        return res, artifacts

    manager = JobManager(store=store, runner=_staged_runner)
    global_queue = manager.subscribe_global()
    try:
        snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/staged"))
        job_id = snapshot["id"]
        assert "job_id" not in snapshot  # canonical JobSnapshot key is "id"
        await manager._tasks[job_id]

        events = manager.get_events(job_id)
        states_seen = [e["snapshot"]["state"] for e in events if e.get("event") == "snapshot"]
        for expected_state in (
            JobState.BROWSER_STARTING.value,
            JobState.NAVIGATING.value,
            JobState.SCROLLING.value,
            JobState.CAPTURING.value,
            JobState.TILING.value,
            JobState.OCR_SUBMITTING.value,
            JobState.OCR_WAITING.value,
            JobState.STITCHING.value,
            JobState.DONE.value,
        ):
            assert expected_state in states_seen, f"missing {expected_state} in {states_seen}"

        ocr_waiting_done = [
            e["snapshot"]["progress"]["done"]
            for e in events
            if e.get("event") == "snapshot" and e["snapshot"]["state"] == JobState.OCR_WAITING.value
        ]
        assert ocr_waiting_done == [1, 2, 3]

        sequences = [e["sequence"] for e in events]
        assert sequences == list(range(len(events)))

        # Verify global subscriber received events with job_id + monotonic sequences
        global_events: list[dict[str, Any]] = []
        while not global_queue.empty():
            global_events.append(global_queue.get_nowait())
        assert len(global_events) == len(events)
        assert all(ge["job_id"] == job_id for ge in global_events)
        assert [ge["sequence"] for ge in global_events] == sequences

        # Verify subscribe_events(min_sequence=...) cursor continuity
        mid_seq = sequences[len(sequences) // 2]
        backlog, sub_q = manager.subscribe_events(job_id, min_sequence=mid_seq)
        manager.unsubscribe_events(job_id, sub_q)
        assert [e["sequence"] for e in backlog] == [s for s in sequences if s > mid_seq]
    finally:
        manager.unsubscribe_global(global_queue)


@pytest.mark.asyncio
async def test_subscriber_queue_is_bounded_and_drops_oldest(tmp_path: Path):
    """Stalled subscribers cannot cause unbounded queue growth."""
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    manager = JobManager(store=Store(config), runner=_fake_runner)
    global_q = manager.subscribe_global()
    try:
        for idx in range(jobs_module._SUBSCRIBER_QUEUE_MAXSIZE + 40):
            jobs_module._put_bounded(global_q, {"seq": idx})
        assert global_q.qsize() == jobs_module._SUBSCRIBER_QUEUE_MAXSIZE
        first_retained = global_q.get_nowait()
        assert first_retained["seq"] == 40
    finally:
        manager.unsubscribe_global(global_q)


@pytest.mark.asyncio
async def test_job_cancellation_prevents_done_overwrite_and_persists(tmp_path: Path):
    """Cancelling an in-flight job marks CANCELLED in memory and Store and cleans up task."""
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)
    started = asyncio.Event()

    async def _slow_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        started.set()
        await asyncio.sleep(10.0)
        return await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )

    manager = JobManager(store=store, runner=_slow_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/cancel-me"))
    job_id = snapshot["id"]
    await asyncio.wait_for(started.wait(), timeout=2.0)

    cancelled = await manager.cancel_job(job_id, reason="user requested abort")
    assert cancelled is True

    task = manager._tasks.get(job_id)
    if task is not None:
        with pytest.raises(asyncio.CancelledError):
            await task

    final_snap = manager.get_snapshot(job_id)
    assert final_snap is not None
    assert final_snap["state"] == JobState.CANCELLED.value
    assert final_snap["error"] == "user requested abort"
    assert job_id not in manager._tasks

    record = store.fetch_run(job_id)
    assert record is not None
    assert record.status == JobState.CANCELLED.value


async def test_public_cancel_uses_real_manager_and_commits_terminal_events(tmp_path, monkeypatch):
    """The HTTP route must cancel real loop-owned tasks and persist its reply."""
    import httpx
    from app import main

    entered = asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=runner)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/public-cancel", reuse_cache=False)
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await manager.flush_events()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/jobs/{job_id}/cancel", params={"reason": "stop this capture"}
            )
            assert response.status_code == 200
            assert response.json()["state"] in {"CAPTURING", "CANCELLED"}
            assert store.local_cancel_reason(job_id) == "stop this capture"
            with pytest.raises(asyncio.CancelledError):
                await task
            # Terminal publication follows cleanup; accepted intent is durable
            # even when the cancel endpoint returns before the writer drains.
            events = store.read_job_events(job_id, owner=None)
            assert events[-1]["snapshot"]["state"] == "CANCELLED"
            assert events[-1]["snapshot"]["error"] == "stop this capture"
            assert not any(event.get("snapshot", {}).get("state") == "DONE" for event in events)
            assert (await client.post(f"/jobs/{job_id}/cancel")).status_code == 200
            assert (await client.post("/jobs/unknown/cancel")).status_code == 404
        with pytest.raises(asyncio.CancelledError):
            await task
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CANCELLED"
        assert job_id not in manager._tasks
        recovered = JobManager(store=store)
        await recovered.restore_job_history(job_id)
        restored = recovered.get_snapshot(job_id)
        assert restored is not None and restored["state"] == "CANCELLED"
        assert restored["error"] == "stop this capture"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await store.aclose()


async def test_public_tag_mutations_reopen_preserve_and_serialize_tags(tmp_path, monkeypatch):
    """Exercise tag routes with durable history, cold state, and concurrent writes."""
    import httpx
    from app import main

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/tags", tags=["original"], reuse_cache=False)
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    entered, release, second_read = Event(), Event(), Event()
    read_lock = Lock()
    reads = 0

    class GatedHydrationManager(JobManager):
        def get_snapshot(self, job_id):
            nonlocal reads
            snapshot = super().get_snapshot(job_id)
            with read_lock:
                reads += 1
                read_number = reads
            if read_number == 1:
                entered.set()
                assert release.wait(3), "cold hydration barrier was not released"
            elif read_number == 2:
                second_read.set()
            return snapshot

    recovered = GatedHydrationManager(store=store)
    monkeypatch.setattr(main, "JOB_MANAGER", recovered)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            first = asyncio.create_task(
                client.post(f"/jobs/{job_id}/tags", json={"tags": [" first ", "second"]})
            )
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                second = asyncio.create_task(
                    client.post(f"/jobs/{job_id}/tags", json={"tags": ["third"]})
                )
                # A second cold read must not import the old tag snapshot while
                # the first request still owns its read/modify/write operation.
                assert not await asyncio.to_thread(second_read.wait, 0.05)
            finally:
                release.set()
            responses = await asyncio.gather(first, second)
            assert all(response.status_code == 200 for response in responses)
            response = await client.post(f"/jobs/{job_id}/tag", json={"tag": "first"})
            assert response.status_code == 200
            assert response.json()["tags"] == ["original", "first", "second", "third"]
            response = await client.delete(f"/jobs/{job_id}/tag/original")
            assert response.status_code == 200
            assert set(response.json()["tags"]) == {"first", "second", "third"}
            unchanged = await client.delete(f"/jobs/{job_id}/tag/absent")
            assert unchanged.json() == response.json()
            assert (await client.post("/jobs/unknown/tag", json={"tag": "tag"})).status_code == 404
            assert (await client.delete("/jobs/unknown/tag/tag")).status_code == 404
        persisted = store.fetch_run(job_id)
        assert persisted is not None and set(persisted.tags or []) == {"first", "second", "third"}
        events = store.read_job_events(job_id, owner=None)
        assert set(events[-1]["snapshot"]["tags"]) == {"first", "second", "third"}
        assert events == recovered.get_events(job_id)
    finally:
        release.set()
        await store.aclose()


async def test_public_tag_write_leaves_api_responsive_and_does_not_publish_early(
    tmp_path, monkeypatch
):
    import httpx
    from app import main

    entered, release = Event(), Event()

    class GatedStore(Store):
        def set_tags(self, *, job_id, tags):
            entered.set()
            assert release.wait(3), "tag persistence barrier was not released"
            return super().set_tags(job_id=job_id, tags=tags)

    store = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/tags-blocked", reuse_cache=False)
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            request = asyncio.create_task(client.post(f"/jobs/{job_id}/tag", json={"tag": "new"}))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                assert not request.done()
                assert (await asyncio.wait_for(client.get("/health"), 0.2)).status_code == 200
                current = manager.get_snapshot(job_id)
                assert current is not None and current["tags"] == []
                assert store.read_job_events(job_id, owner=None)[-1]["snapshot"]["tags"] == []
            finally:
                release.set()
            response = await request
            assert response.status_code == 200 and response.json()["tags"] == ["new"]
    finally:
        release.set()
        await store.aclose()


async def test_cancelled_tag_mutation_finishes_publication_before_releasing_writer(tmp_path):
    entered, release = Event(), Event()

    class GatedStore(Store):
        def set_tags(self, *, job_id, tags):
            entered.set()
            assert release.wait(3), "cancelled tag write barrier was not released"
            return super().set_tags(job_id=job_id, tags=tags)

    store = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/tag-cancel", reuse_cache=False)
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    mutation = asyncio.create_task(manager.add_tags(job_id, ["committed"]))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        mutation.cancel()
        await asyncio.sleep(0)
        assert not mutation.done()
    finally:
        release.set()
    try:
        with pytest.raises(asyncio.CancelledError):
            await mutation
        current = manager.get_snapshot(job_id)
        assert current is not None and current["tags"] == ["committed"]
        assert store.read_job_events(job_id, owner=None)[-1]["snapshot"]["tags"] == ["committed"]
        assert await manager.add_tags(job_id, ["next"]) == ["committed", "next"]
        persisted = store.fetch_run(job_id)
        assert persisted is not None and persisted.tags == ["committed", "next"]
    finally:
        await store.aclose()


@pytest.mark.asyncio
async def test_job_timeout_marks_failed_and_persists(tmp_path: Path):
    """Jobs exceeding job_timeout_seconds transition to FAILED and persist status."""
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)

    async def _hanging_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        await asyncio.sleep(5.0)
        return await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )

    manager = JobManager(store=store, runner=_hanging_runner, job_timeout_seconds=1)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/timeout"))
    job_id = snapshot["id"]
    await asyncio.wait_for(manager._tasks[job_id], timeout=3.0)

    final_snap = manager.get_snapshot(job_id)
    assert final_snap is not None
    assert final_snap["state"] == JobState.FAILED.value
    assert "timeout" in (final_snap.get("error") or "").lower()
    record = store.fetch_run(job_id)
    assert record is not None
    assert record.status == JobState.FAILED.value
    (listed,), _ = JobManager(store=store).list_jobs()
    assert listed["error"] and listed["error"] == final_snap["error"]


@pytest.mark.asyncio
async def test_late_runner_result_cannot_complete_timed_out_job(tmp_path: Path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))

    async def runner(**kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner, job_timeout_seconds=1)
    try:
        job = await manager.create_job(JobCreateRequest(url="https://example.com/late-result"))
        await manager._tasks[job["id"]]
        record = store.fetch_run(job["id"])
        assert record is not None and record.status == JobState.FAILED
        events = store.read_job_events(job["id"], owner=None)
        assert events[-1]["snapshot"]["error"] == "Job timeout after 1s"
        assert all(event.get("snapshot", {}).get("state") != JobState.DONE for event in events)
    finally:
        await store.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline_seconds", [0, 600])
async def test_runner_timeout_keeps_its_own_error(tmp_path: Path, deadline_seconds):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))

    async def runner(**kwargs):
        raise TimeoutError("OCR provider read timed out")

    manager = JobManager(store=store, runner=runner, job_timeout_seconds=deadline_seconds)
    try:
        job = await manager.create_job(JobCreateRequest(url="https://example.com/provider-timeout"))
        with pytest.raises(TimeoutError, match="OCR provider read timed out"):
            await manager._tasks[job["id"]]
        record = store.fetch_run(job["id"])
        assert record is not None and record.status == JobState.FAILED
        assert (
            store.read_job_events(job["id"], owner=None)[-1]["snapshot"]["error"]
            == "OCR provider read timed out"
        )
    finally:
        await store.aclose()


@pytest.mark.asyncio
async def test_job_manager_shutdown_cancels_active_tasks(tmp_path: Path):
    """JobManager.shutdown cancels all in-flight tasks and stops the watchdog."""
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)
    started = asyncio.Event()

    async def _blocking_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        started.set()
        await asyncio.sleep(30.0)
        return await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )

    manager = JobManager(store=store, runner=_blocking_runner)
    manager.start_watchdog()
    snap = await manager.create_job(JobCreateRequest(url="https://example.com/shutdown"))
    job_id = snap["id"]
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await manager.shutdown(timeout_s=2.0)
    assert manager._tasks == {}
    final_snap = manager.get_snapshot(job_id)
    assert final_snap is not None
    assert final_snap["state"] == JobState.CAPTURING.value
    assert store.dispatch_backend(job_id) == "local"
    assert store.dispatch_cancel_reason(job_id) is None


@pytest.mark.asyncio
async def test_cache_lifecycle_accounting_invalidation_and_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify miss -> hit -> refresh accounting, URL invalidation, and clear without deleting files."""
    from httpx import ASGITransport, AsyncClient
    import app.main as main_module

    base_settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module,
        "global_settings",
        replace(base_settings, ocr=replace(base_settings.ocr, local_url="")),
    )
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)
    manager = JobManager(store=store, runner=_fake_runner)
    monkeypatch.setattr(main_module, "store", store)
    monkeypatch.setattr(main_module, "JOB_MANAGER", manager)

    url = "https://example.com/cache-lifecycle"

    # 1. Cold miss
    miss_snap = await manager.create_job(JobCreateRequest(url=url))
    assert miss_snap["cache_hit"] is False
    await manager._tasks[miss_snap["id"]]
    miss_final = manager.get_snapshot(miss_snap["id"])
    assert miss_final is not None
    assert miss_final["cache_hit"] is False
    manifest_file = Path(miss_final["manifest_path"])
    assert manifest_file.exists()

    # 2. Warm hit
    hit_snap = await manager.create_job(JobCreateRequest(url=url))
    assert hit_snap["state"] == JobState.DONE.value
    assert hit_snap["cache_hit"] is True
    assert hit_snap["cache_source_job_id"] == miss_snap["id"]
    assert hit_snap["manifest"]["cache_hit"] is True
    assert hit_snap["manifest"]["cache_source_job_id"] == miss_snap["id"]

    # 3. Forced refresh (reuse_cache=False) -> miss
    refresh_snap = await manager.create_job(JobCreateRequest(url=url, reuse_cache=False))
    assert refresh_snap["cache_hit"] is False
    await manager._tasks[refresh_snap["id"]]

    # Verify list_jobs and /metrics/cache agree
    jobs_list, total_jobs = manager.list_jobs(limit=20)
    assert total_jobs == 3
    by_id = {item["id"]: item for item in jobs_list}
    assert by_id[miss_snap["id"]]["cache_hit"] is False
    assert by_id[hit_snap["id"]]["cache_hit"] is True
    assert by_id[hit_snap["id"]]["cache_source_job_id"] == miss_snap["id"]
    assert by_id[refresh_snap["id"]]["cache_hit"] is False

    # Captures and the application lifespan must share their task-owning loop.
    async with (
        main_module.app.router.lifespan_context(main_module.app),
        AsyncClient(
            transport=ASGITransport(app=main_module.app), base_url="http://testserver"
        ) as client,
    ):
        metrics_resp = await client.get("/metrics/cache")
        assert metrics_resp.status_code == 200
        metrics_data = metrics_resp.json()
        assert metrics_data["enabled"] is True
        assert metrics_data["entries"] == 1
        assert metrics_data["hits"] == 1
        assert metrics_data["misses"] == 2
        assert abs(metrics_data["hit_rate"] - (1 / 3)) < 1e-6

        # 4. Invalidate URL via JSON body and confirm next request is a miss while files remain on disk
        inv_resp = await client.post("/admin/cache/invalidate", json={"url": url})
        assert inv_resp.status_code == 200
        inv_data = inv_resp.json()
        assert inv_data["removed"] is True
        assert inv_data["invalidated_entries"] >= 1
        assert manifest_file.exists(), "Cache invalidation must never delete artifact files"

        metrics_after_inv = (await client.get("/metrics/cache")).json()
        assert metrics_after_inv["entries"] == 0

        post_inv_snap = await manager.create_job(JobCreateRequest(url=url))
        assert post_inv_snap["cache_hit"] is False
        await manager._tasks[post_inv_snap["id"]]

        # 5. Clear all cache entries and confirm non-destructive metadata invalidation
        clear_resp = await client.post("/admin/cache/clear")
        assert clear_resp.status_code == 200
        clear_data = clear_resp.json()
        assert clear_data["cleared_entries"] >= 1
        assert manifest_file.exists(), "Cache clear must never delete artifact files"
        assert (await client.get("/metrics/cache")).json()["entries"] == 0


def test_cache_key_sensitive_to_style_blocklist_prompt_semantic_and_profile_state(
    tmp_path: Path,
) -> None:
    """Verify cache seed/key changes across all capture, blocklist, OCR, semantic-post, and profile inputs."""
    import json

    from app.blocklist import cached_blocklist
    from app.cache import compute_cache_key_from_config
    from app.capture import CaptureConfig, _profile_storage_state_path

    bl_v1 = tmp_path / "blocklist_v1.json"
    bl_v1.write_text(
        '{"version": "v1", "global": ["#cookie"], "domains": {"example.com": [".ad-v1"]}}',
        encoding="utf-8",
    )
    bl_v2 = tmp_path / "blocklist_v2.json"
    bl_v2.write_text(
        '{"version": "v2", "global": ["#cookie"], "domains": {"example.com": [".ad-v2"]}}',
        encoding="utf-8",
    )
    cached_blocklist.cache_clear()

    profiles_root = tmp_path / "profiles"
    profile_state_file = _profile_storage_state_path(profiles_root, "prof1")
    profile_state_file.parent.mkdir(parents=True, exist_ok=True)
    profile_state = {
        "cookies": [
            {
                "name": "sid",
                "value": "111",
                "domain": "example.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [],
    }
    profile_state_file.write_text(json.dumps(profile_state), encoding="utf-8")

    base_settings = replace(
        jobs_module.global_settings,
        browser=replace(
            jobs_module.global_settings.browser,
            blocklist_path=bl_v1,
        ),
        storage=replace(
            jobs_module.global_settings.storage,
            profiles_root=profiles_root,
        ),
        ocr=replace(jobs_module.global_settings.ocr, local_url=""),
    )
    base_cfg = CaptureConfig(url="https://example.com/page", profile_id="prof1")
    base_key = compute_cache_key_from_config(base_cfg, base_settings)

    # 1. Blocklist selector/version change
    settings_bl2 = replace(
        base_settings,
        browser=replace(base_settings.browser, blocklist_path=bl_v2),
    )
    assert compute_cache_key_from_config(base_cfg, settings_bl2) != base_key

    # 2. Scroll settle ms change
    settings_settle = replace(
        base_settings,
        browser=replace(base_settings.browser, scroll_settle_ms=999),
    )
    assert compute_cache_key_from_config(base_cfg, settings_settle) != base_key

    # 3. Screenshot style hash change
    settings_style = replace(
        base_settings,
        browser=replace(base_settings.browser, screenshot_style_hash="custom-style-v9"),
    )
    assert compute_cache_key_from_config(base_cfg, settings_style) != base_key

    # 4. OCR model change. Identity is settings.ocr.model on the origin cache seed.
    settings_ocr = replace(
        base_settings,
        ocr=replace(base_settings.ocr, model="glm-ocr"),
    )
    assert compute_cache_key_from_config(base_cfg, settings_ocr) != base_key

    # 5. Semantic post-processing settings change
    cfg_sem1 = replace(base_cfg, semantic_post_enabled=True, semantic_post_max_chars=4000)
    cfg_sem2 = replace(base_cfg, semantic_post_enabled=True, semantic_post_max_chars=8000)
    key_sem1 = compute_cache_key_from_config(cfg_sem1, base_settings)
    key_sem2 = compute_cache_key_from_config(cfg_sem2, base_settings)
    assert key_sem1 != base_key
    assert key_sem1 != key_sem2

    # 6. Profile storage_state.json mutation on disk
    profile_state["cookies"][0]["value"] = "222"
    profile_state_file.write_text(json.dumps(profile_state), encoding="utf-8")
    assert compute_cache_key_from_config(base_cfg, base_settings) != base_key


@pytest.mark.asyncio
async def test_cache_hit_rejects_failed_truncated_and_expired_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Runs with validation failures, truncated sweeps, or expired TTL must never hit cache."""
    base_settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module,
        "global_settings",
        replace(base_settings, ocr=replace(base_settings.ocr, local_url="")),
    )
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)

    mode = {"kind": "validation_failure"}

    async def _flawed_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        res, artifacts = await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )
        if mode["kind"] == "validation_failure":
            res.manifest.validation_failures = ["tile 0 checksum mismatch"]
        elif mode["kind"] == "truncated":
            res.manifest.sweep_stats.truncated_by_max_steps = True
        store.write_manifest(job_id=job_id, manifest=res.manifest)
        return res, artifacts

    manager = JobManager(store=store, runner=_flawed_runner)
    url = "https://example.com/flawed"

    # 1. Run with validation failure -> not eligible for cache hit
    first = await manager.create_job(JobCreateRequest(url=url, reuse_cache=False))
    await manager._tasks[first["id"]]
    rec1 = store.fetch_run(first["id"])
    assert rec1 is not None
    assert store.find_cache_hit(rec1.cache_key) is None

    # 2. Run with truncated_by_max_steps -> not eligible for cache hit
    mode["kind"] = "truncated"
    second = await manager.create_job(JobCreateRequest(url=url))
    assert second["cache_hit"] is False
    await manager._tasks[second["id"]]
    rec2 = store.fetch_run(second["id"])
    assert rec2 is not None
    assert store.find_cache_hit(rec2.cache_key) is None

    # 3. Clean run -> eligible, then expired when TTL=0
    mode["kind"] = "clean"
    third = await manager.create_job(JobCreateRequest(url=url))
    assert third["cache_hit"] is False
    await manager._tasks[third["id"]]
    rec3 = store.fetch_run(third["id"])
    assert rec3 is not None
    assert store.find_cache_hit(rec3.cache_key) is not None

    store.cache_ttl_hours = 0
    assert store.find_cache_hit(rec3.cache_key) is None


def test_failover_served_model_partitions_runtime_cache_key() -> None:
    """When served_ocr_model differs from requested ocr_model, runtime cache key is partitioned."""
    primary_manifest = types.SimpleNamespace(
        cache_seed="seed-123",
        backend_id="olmocr-remote-openai",
        backend_mode="openai-compatible",
        hardware_path="remote",
        fallback_chain=["olmocr-remote-openai"],
        ocr_model="olmOCR-2-7B-1025-FP8",
        served_ocr_model="olmOCR-2-7B-1025-FP8",
        cache_key="initial",
    )
    failover_manifest = types.SimpleNamespace(
        cache_seed="seed-123",
        backend_id="olmocr-remote-openai",
        backend_mode="openai-compatible",
        hardware_path="remote",
        fallback_chain=["olmocr-remote-openai"],
        ocr_model="olmOCR-2-7B-1025-FP8",
        served_ocr_model="glm-ocr-fallback",
        cache_key="initial",
    )
    jobs_module._refresh_manifest_cache_key(cast(Any, primary_manifest))
    jobs_module._refresh_manifest_cache_key(cast(Any, failover_manifest))
    assert primary_manifest.cache_key != failover_manifest.cache_key


@pytest.mark.asyncio
async def test_inflight_duplicate_request_reuses_primary_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Concurrent identical requests with reuse_cache=True coalesce onto the primary in-flight run."""
    base_settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module,
        "global_settings",
        replace(base_settings, ocr=replace(base_settings.ocr, local_url="")),
    )
    config = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = Store(config)
    gate = asyncio.Event()
    run_calls = 0

    async def _gated_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        nonlocal run_calls
        run_calls += 1
        await gate.wait()
        return await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )

    manager = JobManager(store=store, runner=_gated_runner)
    url = "https://example.com/inflight-coalesce"

    first = await manager.create_job(JobCreateRequest(url=url, reuse_cache=True))
    second = await manager.create_job(JobCreateRequest(url=url, reuse_cache=True))

    assert second["cache_source_job_id"] == first["id"]
    gate.set()

    await asyncio.gather(
        manager._tasks[first["id"]],
        manager._tasks[second["id"]],
    )

    assert run_calls == 1
    first_final = manager.get_snapshot(first["id"])
    second_final = manager.get_snapshot(second["id"])
    assert first_final is not None and first_final["state"] == JobState.DONE.value
    assert first_final["cache_hit"] is False
    assert second_final is not None and second_final["state"] == JobState.DONE.value
    assert second_final["cache_hit"] is True
    assert second_final["cache_source_job_id"] == first["id"]

    stats = store.cache_stats()
    assert stats["misses"] == 1
    assert stats["hits"] == 1
    assert stats["entries"] == 1


@pytest.mark.asyncio
async def test_capture_stage_callbacks_reach_global_and_job_streams(tmp_path: Path):
    """Controlled capture callbacks prove lifecycle wiring, not hosted OCR quality."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def runner(*, job_id: str, url: str, store: Store, config: CaptureConfig, request):
        for stage in ("BROWSER_STARTING", "NAVIGATING", "CAPTURING", "TILING", "OCR_SUBMITTING"):
            config.report_stage(stage)
        config.report_stage("OCR_WAITING", 0, 1)
        entered.set()
        await release.wait()
        config.report_stage("OCR_WAITING", 1, 1)
        config.report_stage("STITCHING")
        config.report_stage("PERSISTING")
        return await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=runner)
    global_queue = manager.subscribe_all()
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/stages", reuse_cache=False)
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    queue = manager.subscribe(job_id)
    second_queue = manager.subscribe(job_id)
    await asyncio.wait_for(entered.wait(), 2)
    waiting = manager.get_snapshot(job_id)
    assert waiting is not None and waiting["state"] == "OCR_WAITING"
    assert waiting["progress"] == {"done": 0, "total": 1}
    release.set()
    await asyncio.wait_for(task, 2)
    events = manager.get_events(job_id)
    stages = [event["snapshot"]["state"] for event in events if event["event"] == "snapshot"]
    for stage in (
        "NAVIGATING",
        "TILING",
        "OCR_SUBMITTING",
        "OCR_WAITING",
        "STITCHING",
        "PERSISTING",
        "DONE",
    ):
        assert stage in stages
    assert stages.index("STITCHING") < stages.index("PERSISTING") < stages.index("DONE")
    assert [event["sequence"] for event in events] == list(range(len(events)))
    observed = []
    while not global_queue.empty():
        observed.append(global_queue.get_nowait())
    assert observed == events
    updates = []
    while not queue.empty():
        updates.append(queue.get_nowait())
    assert updates[-1]["state"] == "DONE"
    assert updates[-1]["progress"] == {"done": 1, "total": 1}
    assert updates[-1]["sequence"] == events[-1]["sequence"]
    second_updates = []
    while not second_queue.empty():
        second_updates.append(second_queue.get_nowait())
    assert second_updates == updates
    record = store.fetch_run(job_id)
    assert record is not None and record.status == "DONE"
    reopened = JobManager(store=Store(store.config))
    persisted = reopened.get_snapshot(job_id)
    assert persisted is not None and persisted["state"] == "DONE"
    assert persisted["progress"] == {"done": 1, "total": 1}
    manager.unsubscribe_all(global_queue)
    manager.unsubscribe(job_id, queue)
    manager.unsubscribe(job_id, second_queue)
    assert not manager._global_subscribers and not manager._subscribers


@pytest.mark.parametrize(
    ("response_kind", "reason"),
    [
        ("blank", "empty_markdown"),
        ("incomplete", "incomplete_response"),
        ("provenance", "provenance_changed"),
        ("accepted", None),
    ],
)
async def test_semantic_cleanup_preserves_published_evidence_and_index(
    tmp_path,
    monkeypatch,
    response_kind,
    reason,
):
    """A real OCR/stitch/cleanup capture keeps usable output after a bad model reply."""
    import json
    import re

    import httpx
    from app import main, ocr_client, semantic_post

    url = "https://example.com/semantic-archive"
    source = await _checkpoint_fixture(tmp_path, url)
    source.tiles = [
        replace(
            source.tiles[0],
            source_y_offset=0.0,
            viewport_y_offset=0.0,
            device_scale_factor=1.0,
        )
    ]
    source.abandoned_tiles = []
    source.dom_snapshot = b"<html><body></body></html>"
    source.dom_overlay = []
    source.document_url = url
    source.manifest.viewport_width = source.manifest.viewport_height = 100
    source.manifest.device_scale_factor = 1
    source.manifest.long_side_px = 100
    source.manifest.scroll_policy = replace(
        source.manifest.scroll_policy,
        max_steps=1,
        viewport_overlap_px=0,
        viewport_step_px=100,
    )
    source.manifest.sweep_stats = replace(
        source.manifest.sweep_stats,
        sweep_count=1,
        total_scroll_height=100,
    )
    source.manifest.seam_markers = []
    original_sentence = "Invoice 7319 reports fourty two observations."
    cleaned_sentence = "Invoice 7319 reports forty two observations."
    ocr_markdown = (
        f"# Sensor archive\n\n{original_sentence}\n\n[Reference](https://example.com/reference)\n"
    )
    provider_calls = []
    semantic_inputs: list[tuple[str, float]] = []

    async def capture(config):
        assert (config.viewport_width, config.viewport_height, config.device_scale_factor) == (
            100,
            100,
            1,
        )
        return copy.deepcopy(source)

    async def ocr_provider(request):
        payload = json.loads(request.content)
        assert payload["model"] == "olmOCR-2-7B-1025-FP8"
        provider_calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"x-request-id": "semantic-input-ocr"},
            json={"model": payload["model"], "choices": [{"message": {"content": ocr_markdown}}]},
        )

    async def submit_ocr(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(ocr_provider)) as client:
            return await ocr_client.submit_tiles(client=client, **kwargs)

    async def cleanup_provider(endpoint, payload, headers, timeout):
        assert endpoint == "https://semantic.example/v1/chat/completions"
        assert payload["model"] == "fixture-cleaner"
        original = payload["messages"][-1]["content"]
        assert original_sentence in original and "<!-- source: tile_0000," in original
        semantic_inputs.append((original, timeout))
        candidate = original.replace(original_sentence, cleaned_sentence)
        if response_kind == "blank":
            candidate = " \n\t"
        elif response_kind == "provenance":
            candidate = re.sub(r"<!-- source:[\s\S]*?-->", "", original)
        return {
            "choices": [
                {
                    "finish_reason": "length" if response_kind == "incomplete" else "stop",
                    "message": {"content": candidate},
                }
            ]
        }

    settings = replace(
        jobs_module.global_settings,
        browser=replace(
            jobs_module.global_settings.browser,
            viewport_width=100,
            viewport_height=100,
            device_scale_factor=1,
            long_side_px=100,
            viewport_overlap_px=0,
            tile_overlap_px=0,
            scroll_settle_ms=300,
            max_viewport_sweeps=1,
        ),
        ocr=replace(
            jobs_module.global_settings.ocr,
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
        embedders=replace(jobs_module.global_settings.embedders, default_model="hash-bucket-v1"),
        REQUIRE_API_KEY=False,
    )
    for name, value in {
        "SEMANTIC_POST_ENDPOINT": "https://semantic.example/v1",
        "SEMANTIC_POST_MODEL": "fixture-cleaner",
        "SEMANTIC_POST_API_KEY": "",
        "SEMANTIC_POST_TIMEOUT_MS": "1750",
        "SEMANTIC_POST_MAX_CHARS": "100000",
        "REQUIRE_API_KEY": "false",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    monkeypatch.setattr(jobs_module, "capture_tiles", capture)
    monkeypatch.setattr(jobs_module, "submit_tiles", submit_ocr)
    monkeypatch.setattr(semantic_post, "_post_semantic_payload", cleanup_provider)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    try:
        job = await manager.create_job(
            JobCreateRequest(
                url=url,
                reuse_cache=False,
                semantic_post_enabled=True,
                ocr_policy="olmOCR-2-7B-1025-FP8",
                viewport_width=100,
                viewport_height=100,
                device_scale_factor=1,
                long_side_px=100,
            )
        )
        job_id = job["id"]
        await asyncio.wait_for(manager._tasks[job_id], 10)
        await manager.wait_for_job_cleanup(job_id)
        snapshot = manager.get_snapshot(job_id)
        assert snapshot is not None and snapshot["state"] == "DONE"
        assert len(provider_calls) == len(semantic_inputs) == 1
        original, timeout = semantic_inputs[0]
        assert timeout == 1.75
        expected = original if reason else original.replace(original_sentence, cleaned_sentence)
        canonical = store.read_markdown(job_id)
        body, appendix = canonical.split("\n\n## Links Appendix\n", 1)
        assert body == expected.rstrip()
        assert "https://example.com/reference" in appendix
        assert store.resolve_artifact(job_id, "out.md").read_text() == canonical
        assert re.findall(r"<!-- source:[\s\S]*?-->", canonical) == re.findall(
            r"<!-- source:[\s\S]*?-->",
            original,
        )
        links = store.read_links(job_id)
        assert isinstance(links, list)
        assert any(
            link["href"] == "https://example.com/reference" and link["source"] == "OCR"
            for link in links
        )
        manifest = store.read_manifest(job_id)
        summary = manifest["semantic_post_summary"]
        assert summary["applied"] is (reason is None)
        if reason:
            assert summary["status"] == "error"
            assert summary["preserved_original"] is True
            assert summary["error"] == summary["reason"] == reason
        else:
            assert summary["status"] == "success"
            assert original_sentence not in canonical and cleaned_sentence in canonical
        assert manifest["embedding_status"] == "indexed" and manifest["sections_embedded"] >= 1

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://test",
        ) as client:
            public_markdown = await client.get(f"/jobs/{job_id}/result.md")
            assert public_markdown.status_code == 200 and public_markdown.text == canonical
            search = await client.post(
                "/jobs/search",
                json={
                    "query": "Invoice 7319",
                    "mode": "vector",
                    "model": "hash-bucket-v1",
                    "job_id": job_id,
                },
            )
            assert search.status_code == 200, search.text
            result = search.json()
            assert result["matches"] and not result["partial"]
            for hit in result["matches"]:
                assert hit["job_id"] == job_id
                assert hit["markdown_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
                assert hit["quote"] == canonical[hit["match_start"] : hit["match_end"]]
            citation = await client.post(
                f"/jobs/{job_id}/cite",
                json={
                    "span": original_sentence if reason else cleaned_sentence,
                },
            )
            if reason:
                assert citation.status_code == 200, citation.text
                assert citation.json()["support"] == "tile"
                assert citation.json()["tile_sha256"] == source.tiles[0].sha256
            else:
                assert citation.status_code == 409, citation.text
                assert citation.json()["detail"]["code"] == "source_unavailable"
                assert "independent OCR line or DOM support" in citation.json()["detail"]["message"]
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    "operation",
    [
        "extract_headings_from_html",
        "extract_dom_text_overlays",
        "stitch_markdown",
        "extract_links_from_markdown",
    ],
)
@pytest.mark.parametrize("cancel", [False, True])
async def test_ocr_postprocessing_keeps_health_and_stream_live_and_drains_capacity(
    tmp_path, monkeypatch, operation, cancel
):
    """Real DOM/stitch/store work with authored capture and inference fixtures."""
    import copy
    import json
    from threading import get_ident

    import httpx
    from starlette.requests import Request
    from app import main

    fixture_store = Store(StorageConfig(tmp_path / "fixture-cache", tmp_path / "fixture.db"))
    fixture_store.allocate_run(
        job_id="fixture", url="https://example.com/article", started_at=datetime.now(timezone.utc)
    )
    source, _ = await _fake_runner(
        job_id="fixture", url="https://example.com/article", store=fixture_store
    )
    source.dom_snapshot = b'<h2>Invoice</h2><p>Invoice 7319: 42.</p><a href="/guide">Guide</a>'
    await fixture_store.aclose()
    entered, release, finished = Event(), Event(), Event()
    loop_thread = get_ident()
    work_threads = []
    capture_calls = []
    stage_threads = []
    original = getattr(jobs_module, operation)

    def gated_operation(*args, **kwargs):
        if not entered.is_set():
            work_threads.append(get_ident())
            entered.set()
            try:
                assert release.wait(60), "postprocessing barrier was not released"
                return original(*args, **kwargs)
            finally:
                finished.set()
        return original(*args, **kwargs)

    async def fixture_capture(config):
        capture_calls.append(config.url)
        result = copy.deepcopy(source)
        result.manifest.url = config.url
        return result

    async def fixture_ocr(
        *, requests, settings, on_progress, on_preview=None, checkpoint_store=None
    ):
        on_progress(1, 1)
        return SubmitTilesResult(
            markdown_chunks=["# Invoice\n\nInvoice 7319: 42.\n\n[Guide](/guide)"],
            batches=[],
            quota=OCRQuotaStatus(limit=None, used=1, threshold_ratio=0.7, warning_triggered=False),
        )

    monkeypatch.setattr(jobs_module, operation, gated_operation)
    monkeypatch.setattr(jobs_module, "capture_tiles", fixture_capture)
    monkeypatch.setattr(jobs_module, "submit_tiles", fixture_ocr)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, max_active_jobs=1, max_waiting_jobs=1)
    original_record = manager._record_event

    def record_event(job_id, payload):
        stage_threads.append(get_ident())
        original_record(job_id, payload)

    monkeypatch.setattr(manager, "_record_event", record_event)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/article", reuse_cache=False)
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    second = None
    iterator = None
    try:
        assert await asyncio.to_thread(entered.wait, 30)
        assert len(work_threads) == 1 and work_threads[0] != loop_thread
        assert not task.done() and not finished.is_set()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            # The work waits until it is released below. So an answer before its end shows that
            # it doesn't hold up the server, however slow this computer is.
            health = await asyncio.wait_for(client.get("/health/live"), 10)
            assert health.status_code == 200
            assert not finished.is_set()
        await manager.flush_events()

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
        stream = await asyncio.wait_for(main.job_stream(job_id, request), 10)
        iterator = aiter(stream.body_iterator)
        assert isinstance(iterator, AsyncGenerator)
        async with asyncio.timeout(10):
            async for frame in iterator:
                if isinstance(frame, str) and frame.startswith("event: job-event\n"):
                    event = json.loads(frame.split("data: ", 1)[1])
                    if event.get("snapshot", {}).get("state") == "STITCHING":
                        assert event["snapshot"]["progress"] == {"done": 1, "total": 1}
                        break
            else:
                pytest.fail("SSE ended before publishing the live stitching stage")
        assert not finished.is_set()

        if cancel:
            assert await manager.cancel_job(job_id)
            task.cancel()  # Repeated cancellation must not abandon the CPU thread.
            await asyncio.sleep(0)
            assert not task.done() and manager._capture_slots.locked()
            waiting = await manager.create_job(
                JobCreateRequest(url="https://example.com/next", reuse_cache=False)
            )
            second = manager._tasks[waiting["id"]]
            await asyncio.sleep(0)
            assert len(capture_calls) == 1 and not second.done()
        release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 30)
            assert second is not None
            await asyncio.wait_for(second, 30)
            assert len(capture_calls) == 2
        else:
            await asyncio.wait_for(task, 30)
            markdown = store.read_markdown(job_id)
            assert "## Invoice" in markdown
            assert "Invoice 7319: 42." in markdown
            assert "[Guide](https://example.com/guide)" in markdown
            assert (
                "<!-- source: tile_0000," in markdown
                and f"sha256={hashlib.sha256(_FIXTURE_TILE_PNG).hexdigest()}" in markdown
            )
            manifest = store.read_manifest(job_id)
            assert manifest["tiles_total"] == 1 and manifest["sections_embedded"] >= 1
            assert manifest["stitch_ms"] >= 0
        assert finished.is_set()
        states = [
            event["snapshot"]["state"]
            for event in manager.get_events(job_id)
            if event["event"] == "snapshot"
        ]
        if cancel:
            assert states[-1] == "CANCELLED" and "PERSISTING" not in states and "DONE" not in states
        else:
            assert states.index("OCR_WAITING") < states.index("STITCHING")
            assert states.index("STITCHING") < states.index("PERSISTING") < states.index("DONE")
        assert set(stage_threads) == {loop_thread}
    finally:
        release.set()
        if iterator is not None:
            await iterator.aclose()
        await asyncio.gather(
            task, *([second] if second is not None else []), return_exceptions=True
        )
        await manager.shutdown()
        await store.aclose()


async def test_stage_publication_uses_hydrated_seam_counts_without_storage_reads(
    tmp_path, monkeypatch
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    job = await manager.create_job(
        JobCreateRequest(url="https://example.com/seams", reuse_cache=False)
    )
    await manager._tasks[job["id"]]
    reads = []

    def unexpected_read(job_id):
        reads.append(job_id)
        raise RuntimeError("stage publication cannot acquire a database connection")

    monkeypatch.setattr(store, "fetch_run", unexpected_read)
    try:
        manager._broadcast(job["id"])
        assert reads == []
        await manager.flush_events()
        snapshot = manager._snapshot_payload(job["id"])
        assert snapshot["seam_marker_count"] == snapshot["seam_hash_count"] == 2
        assert reads == []
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("cancel", [False, True])
async def test_pending_webhook_persistence_stays_off_loop_and_drains_before_cancellation(
    tmp_path, monkeypatch, cancel
):
    from threading import get_ident
    from app import main

    allocating, allocate_release = Event(), Event()
    writing, write_release, finished = Event(), Event(), Event()
    loop_thread = get_ident()
    write_threads = []

    class GatedStore(Store):
        def allocate_run(self, **kwargs):
            allocating.set()
            assert allocate_release.wait(5), "allocation barrier was not released"
            return super().allocate_run(**kwargs)

        def register_webhook(self, *, job_id, url, events):
            if self.fetch_run(job_id) is not None:
                write_threads.append(get_ident())
                writing.set()
                try:
                    assert write_release.wait(5), "webhook barrier was not released"
                    return super().register_webhook(job_id=job_id, url=url, events=events)
                finally:
                    finished.set()
            return super().register_webhook(job_id=job_id, url=url, events=events)

    async def sender(url, payload):
        pass  # Controlled callback transport; no external request is sent.

    store = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner, webhook_sender=sender)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    # Explicit unreserved deliveries still exercise pending registration;
    # default local HTTP admissions now allocate atomically before returning.
    snapshot = await manager._submit_job(
        JobCreateRequest(url="https://example.com/pending-hook", reuse_cache=False),
        job_id="pending-webhook-delivery",
        tags=None,
        owner=None,
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    try:
        assert await asyncio.to_thread(allocating.wait, 2)
        manager.register_webhook(job_id, url="https://example.com/hook", events=["DONE"])
        assert manager._pending_webhooks[job_id]
        allocate_release.set()
        assert await asyncio.to_thread(writing.wait, 2)
        assert not finished.is_set() and write_threads[0] != loop_thread
        health = await asyncio.wait_for(main.health_live(), 0.2)
        assert health["status"] == "ok"
        if cancel:
            assert await manager.cancel_job(job_id)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not finished.is_set()
        write_release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        else:
            await asyncio.wait_for(task, 3)
        assert finished.is_set()
        records = store.list_webhooks(job_id)
        assert len(records) == 1
        assert manager._webhooks[job_id][0]["id"] == records[0].id
        terminal = manager.get_snapshot(job_id)
        assert terminal is not None
        assert terminal["state"] == ("CANCELLED" if cancel else "DONE")
    finally:
        allocate_release.set()
        write_release.set()
        await asyncio.gather(task, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("write_fails", [False, True])
async def test_capture_artifact_write_keeps_api_responsive_and_drains_before_cancel(
    tmp_path, monkeypatch, cancel, write_fails
):
    """Actual execute/store boundary; upstream capture/OCR are explicit fixtures."""
    from app import main

    fixture_store = Store(StorageConfig(tmp_path / "fixture-cache", tmp_path / "fixture.db"))
    fixture_store.allocate_run(
        job_id="fixture", url="https://example.com/artifacts", started_at=datetime.now(timezone.utc)
    )
    fixture_result, _ = await _fake_runner(
        job_id="fixture", url="https://example.com/artifacts", store=fixture_store
    )
    fixture_store.engine.dispose()
    entered, release, finished = Event(), Event(), Event()

    class GatedStore(Store):
        def write_tiles(self, *, job_id, tiles, abandoned_tiles=None):
            entered.set()
            try:
                assert release.wait(60), "artifact barrier was not released"
                if write_fails:
                    raise OSError("controlled artifact write failure")
                return super().write_tiles(
                    job_id=job_id, tiles=tiles, abandoned_tiles=abandoned_tiles
                )
            finally:
                finished.set()

    async def fixture_capture(config):
        return fixture_result

    async def fixture_ocr(**kwargs):
        return "# Artifact fixture\n\nInvoice 7319: 42.", 1, 1, []

    monkeypatch.setattr(jobs_module, "capture_tiles", fixture_capture)
    monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", fixture_ocr)
    store = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/artifacts", reuse_cache=False)
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    try:
        assert await asyncio.to_thread(entered.wait, 30)
        assert not task.done() and not finished.is_set()
        # Exercise the actual API handler while the real filesystem/DB writer
        # is waiting. An inline persistence mutant finishes/fails before here.
        response = await asyncio.wait_for(main.fetch_job(job_id), 10)
        assert response.state == "CAPTURING" and not finished.is_set()
        if cancel:
            assert await manager.cancel_job(job_id)
            await asyncio.sleep(0)
            assert await manager.cancel_job(job_id)  # Durable intent remains acknowledged.
            assert store.dispatch_cancel_reason(job_id) == "cancelled by user"
            task.cancel()  # Shutdown may cancel an already draining task again.
            await asyncio.sleep(0)
            assert not task.done() and not finished.is_set()
            # Acceptance is durable, but a native artifact write is still
            # admitted. Terminal state must wait for that writer to drain.
            assert (await main.fetch_job(job_id)).state == "CAPTURING"
    finally:
        release.set()
    try:
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 30)
            expected = "CANCELLED"
        elif write_fails:
            with pytest.raises(OSError, match="controlled artifact"):
                await asyncio.wait_for(task, 30)
            expected = "FAILED"
        else:
            await asyncio.wait_for(task, 30)
            expected = "DONE"
            assert "Invoice 7319: 42." in store.read_markdown(job_id)
            assert store.read_manifest(job_id)["tiles_total"] == 1
        assert finished.is_set()
        record = store.fetch_run(job_id)
        assert record is not None and record.status == expected and record.finished_at is not None
        final_snapshot = manager.get_snapshot(job_id)
        assert final_snapshot is not None and final_snapshot["state"] == expected
        assert job_id not in manager._tasks
        if cancel:
            assert not any(
                entry.get("snapshot", {}).get("state") == "DONE"
                for entry in manager.get_events(job_id)
            )
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("terminal", ["DONE", "CANCELLED", "FAILED"])
async def test_per_job_event_history_reopens_with_identical_sequences_and_suffix(
    tmp_path, terminal
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered = asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        if terminal == "FAILED":
            raise OSError("controlled failure before reopening")
        if terminal == "CANCELLED":
            await asyncio.Event().wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/restart", reuse_cache=False)
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    await asyncio.wait_for(entered.wait(), 3)
    if terminal == "CANCELLED":
        assert await manager.cancel_job(job_id)
        with pytest.raises(asyncio.CancelledError):
            await task
    elif terminal == "FAILED":
        with pytest.raises(OSError, match="controlled failure before reopening"):
            await task
    else:
        await task
    original = manager.get_events(job_id)
    cursor = original[1]["sequence"]
    reopened_store = Store(store.config)
    reopened = JobManager(store=reopened_store)
    try:
        await reopened.restore_job_history(job_id)
        assert reopened.get_events(job_id) == original
        restored = reopened.get_snapshot(job_id)
        assert restored is not None and restored["state"] == terminal
        backlog, queue = reopened.subscribe_events(job_id, min_sequence=cursor)
        assert backlog == original[2:]
        assert queue.empty()
        reopened.unsubscribe_events(job_id, queue)
    finally:
        reopened_store.engine.dispose()
        store.engine.dispose()


async def test_event_publication_waits_for_commit_and_pending_memory_is_bounded(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(jobs_module, "_PENDING_EVENT_LIMIT", 3)
    entered, release = Event(), Event()

    class GatedStore(Store):
        gate = False

        def append_job_event(self, **kwargs):
            if self.gate:
                entered.set()
                assert release.wait(4), "journal barrier was not released"
            return super().append_job_event(**kwargs)

    store = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    job = await manager.create_job(
        JobCreateRequest(url="https://example.com/journal", reuse_cache=False)
    )
    await manager._tasks[job["id"]]
    original = manager.get_events(job["id"])
    cursor = original[-1]["sequence"]
    _, queue = manager.subscribe_events(job["id"], min_sequence=cursor)
    global_queue = manager.subscribe_all()
    store.gate = True
    try:
        manager._record_custom_event(job["id"], "probe", {"value": "admitted"})
        assert await asyncio.to_thread(entered.wait, 2)
        assert queue.empty() and global_queue.empty()
        assert store.read_job_events(job["id"], owner=None) == original
        for value in range(3):
            manager._record_custom_event(job["id"], "probe", {"value": value})
        assert manager._pending_events.qsize() == 3
        with pytest.raises(jobs_module.EventPersistenceError, match="backlog"):
            manager._record_custom_event(job["id"], "probe", {"value": "overflow"})
        assert manager._pending_events.qsize() == 3
    finally:
        release.set()
        await manager.flush_events()
        manager.unsubscribe_events(job["id"], queue)
        manager.unsubscribe_all(global_queue)
    persisted = store.read_job_events(job["id"], owner=None)
    assert [entry["data"]["value"] for entry in persisted[len(original) :]] == ["admitted", 0, 1, 2]
    assert queue.qsize() == global_queue.qsize() == 4
    assert manager._pending_events.empty()
    assert manager._event_writer is not None and manager._event_writer.done()
    store.engine.dispose()


async def test_failed_event_commit_refuses_admission_and_never_broadcasts_success(tmp_path):
    class FailingStore(Store):
        def _append_event_in_session(self, *args, **kwargs):
            raise OSError("controlled event disk failure")

    store = FailingStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    global_queue = manager.subscribe_all()
    try:
        with pytest.raises(jobs_module.EventPersistenceError, match="journal"):
            await manager.create_job(
                JobCreateRequest(url="https://example.com/no-admission", reuse_cache=False)
            )
        assert manager._tasks == {} and global_queue.empty()
        assert store.read_global_events(owner=None)[2] == []
        assert manager._event_writer is None
        assert manager._submitting == 0
        assert store.pending_dispatches(backend="local") == []
        assert store.list_runs()[1] == 0
    finally:
        manager.unsubscribe_all(global_queue)
        store.engine.dispose()


async def test_status_and_history_reads_do_not_drain_pending_journal_writes(tmp_path, monkeypatch):
    from app import main

    entered, release = Event(), Event()

    class GatedStore(Store):
        gate = False

        def append_job_event(self, **kwargs):
            if self.gate:
                entered.set()
                if not release.wait(4):
                    raise TimeoutError("journal barrier was not released")
            return super().append_job_event(**kwargs)

    store = GatedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    job = await manager.create_job(
        JobCreateRequest(url="https://example.com/committed-prefix", reuse_cache=False)
    )
    job_id = job["id"]
    await manager._tasks[job_id]
    original = manager.get_events(job_id)
    cursor = manager.global_cursor()
    _, queue = manager.subscribe_events(job_id, min_sequence=original[-1]["sequence"])
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    store.gate = True
    reads = []
    try:
        manager._record_custom_event(job_id, "probe", {"value": "pending"})
        assert await asyncio.to_thread(entered.wait, 2)
        status = asyncio.create_task(main.fetch_job(job_id))
        events = asyncio.create_task(main.job_events_json(job_id))
        history = asyncio.create_task(manager.restore_global_history())
        reads = [status, events, history]
        _, pending = await asyncio.wait(reads, timeout=0.2)
        assert not pending, "status/history reads waited for an uncommitted event"
        assert status.result().state == "DONE"
        assert events.result().events == original
        history.result()
        assert manager.global_cursor() == cursor
        assert manager.get_events(job_id) == original
        assert queue.empty()
        assert store.read_job_events(job_id, owner=None) == original
    finally:
        release.set()
        await asyncio.gather(*reads, return_exceptions=True)
        await manager.flush_events()
        manager.unsubscribe_events(job_id, queue)
        await manager.shutdown()
        await store.aclose()
    assert queue.get_nowait()["data"] == {"value": "pending"}


async def test_cold_status_and_history_reads_remain_responsive_with_a_held_sqlite_writer(
    tmp_path, monkeypatch
):
    from app import main

    storage = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(storage)
    manager = JobManager(store=store, runner=_fake_runner)
    job = await manager.create_job(
        JobCreateRequest(url="https://example.com/wal-reader", reuse_cache=False)
    )
    job_id = job["id"]
    await manager._tasks[job_id]
    original = manager.get_events(job_id)
    cursor = manager.global_cursor()
    reopened_store = Store(storage)
    reopened = JobManager(store=reopened_store)
    monkeypatch.setattr(main, "JOB_MANAGER", reopened)
    writer = store.engine.connect()
    reads = []
    try:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        writer.exec_driver_sql("UPDATE runs SET url = url WHERE id = ?", (job_id,))
        status = asyncio.create_task(main.fetch_job(job_id))
        events = asyncio.create_task(main.job_events_json(job_id))
        history = asyncio.create_task(reopened.restore_global_history())
        reads = [status, events, history]
        _, pending = await asyncio.wait(reads, timeout=0.2)
        assert not pending, "cold status/history reads tried to acquire SQLite's writer lock"
        assert status.result().state == "DONE"
        assert events.result().events == original
        history.result()
        assert reopened.global_cursor() == cursor
        assert reopened.get_events(job_id) == original
    finally:
        writer.rollback()
        writer.close()
        await asyncio.gather(*reads, return_exceptions=True)
        await reopened.shutdown()
        await manager.shutdown()
        await reopened_store.aclose()
        await store.aclose()


async def test_restore_cancellation_cannot_resurrect_as_capturing_and_purged_runs_stay_missing(
    tmp_path,
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    store.allocate_run(
        job_id="cancelled",
        url="https://example.com/cancelled",
        started_at=datetime.now(timezone.utc),
    )
    store.update_status(job_id="cancelled", status="CAPTURING")
    store.append_job_event(
        job_id="cancelled",
        owner=None,
        entry={
            "event": "snapshot",
            "snapshot": {
                "id": "cancelled",
                "url": "https://example.com/cancelled",
                "state": "CANCELLED",
                "progress": {"done": 0, "total": 1},
            },
        },
    )
    manager = JobManager(store=store)
    snapshot = manager.get_snapshot("cancelled")
    assert snapshot is not None and snapshot["state"] == "CANCELLED"
    # Model a metadata purge without invoking any filesystem deletion API.
    from sqlalchemy import delete
    from sqlmodel import col
    from app.store import RunRecord

    with store.session() as session:
        session.exec(delete(RunRecord).where(col(RunRecord.id) == "cancelled"))
        session.commit()
    reopened = JobManager(store=Store(store.config))
    try:
        await reopened.restore_job_history("cancelled")
        assert reopened.get_snapshot("cancelled") is None
        with pytest.raises(KeyError):
            reopened.get_events("cancelled")
    finally:
        reopened.store.engine.dispose()
        store.engine.dispose()


async def test_event_cursor_replays_exact_successor_and_refuses_lost_history(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/reconnect", reuse_cache=False)
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    original = manager.get_events(job_id)
    cursor = original[1]["sequence"]
    backlog, queue = manager.subscribe_events(job_id, min_sequence=cursor)
    try:
        assert backlog == original[2:]
        manager._record_custom_event(job_id, "probe", {"value": "live"})
        await manager.flush_events()
        live = queue.get_nowait()
        assert live["sequence"] == original[-1]["sequence"] + 1
        assert live["data"] == {"value": "live"}
    finally:
        manager.unsubscribe_events(job_id, queue)
    for index in range(650):
        manager._record_custom_event(job_id, "probe", {"value": index})
    await manager.flush_events()
    retained = manager.get_events(job_id)
    assert len(retained) == 500
    with pytest.raises(jobs_module.EventHistoryGap) as lost:
        manager.subscribe_events(job_id, min_sequence=cursor)
    assert lost.value.detail["first_available"] == retained[0]["sequence"]
    assert lost.value.detail["last_available"] == retained[-1]["sequence"]
    assert job_id not in manager._event_subscribers
    with pytest.raises(jobs_module.EventHistoryGap):
        manager.get_events(job_id, min_sequence=retained[-1]["sequence"] + 1)
    assert manager.get_events(job_id, min_sequence=retained[-1]["sequence"]) == []
    store.engine.dispose()


@pytest.mark.parametrize("event_count", [150, 650])
async def test_ndjson_stalled_consumer_recovers_or_reports_history_gap(
    tmp_path, monkeypatch, event_count
):
    import json
    from collections.abc import AsyncGenerator
    from starlette.requests import Request
    from app import main

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/slow-events", reuse_cache=False)
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    cursor = manager.get_events(job_id)[-1]["sequence"]
    monkeypatch.setattr(main, "JOB_MANAGER", manager)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
    response = await main.job_events(job_id, request, after=cursor)
    for index in range(event_count):
        manager._record_custom_event(job_id, "probe", {"value": index})
    await manager.flush_events()
    queue = manager._event_subscribers[job_id][0]
    assert queue.qsize() == 128
    iterator = aiter(response.body_iterator)
    assert isinstance(iterator, AsyncGenerator)

    async def next_entry():
        fragment = await anext(iterator)
        return json.loads(fragment if isinstance(fragment, str) else bytes(fragment))

    try:
        if event_count == 150:
            recovered = [await next_entry() for _ in range(event_count)]
            assert [e["sequence"] for e in recovered] == list(
                range(cursor + 1, cursor + event_count + 1)
            )
            assert [e["data"]["value"] for e in recovered] == list(range(event_count))
        else:
            gap = await next_entry()
            assert gap["event"] == "gap" and gap["code"] == "event-history-gap"
            assert gap["after"] == cursor
            assert gap["first_available"] == cursor + event_count - 499
            with pytest.raises(StopAsyncIteration):
                await anext(iterator)
    finally:
        await iterator.aclose()
        store.engine.dispose()
    assert manager._event_subscribers == {}


@pytest.mark.parametrize("transport", ["html", "global"])
@pytest.mark.parametrize("event_count", [150, 650])
async def test_sse_stalled_consumer_replays_or_explicitly_reports_gap(
    tmp_path, monkeypatch, transport, event_count
):
    import json
    from starlette.requests import Request
    from app import main

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/sse-recovery", reuse_cache=False)
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    cursor = manager.get_events(job_id)[-1]["sequence"]
    global_cursor = manager.global_cursor()
    monkeypatch.setattr(main, "JOB_MANAGER", manager)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
    if transport == "html":
        response = await main.job_stream(job_id, request, after=cursor)
    else:
        response = await main.jobs_global_stream(request, after=global_cursor)
    for index in range(event_count):
        manager._record_custom_event(job_id, "probe", {"value": index})
    await manager.flush_events()
    queue = (
        manager._event_subscribers[job_id][0]
        if transport == "html"
        else next(iter(manager._global_subscribers))
    )
    assert queue.qsize() == 128
    iterator = aiter(response.body_iterator)
    assert isinstance(iterator, AsyncGenerator)

    async def next_entry():
        while True:
            frame = await anext(iterator)
            assert isinstance(frame, str)
            if frame.startswith("event: gap"):
                assert "\nid:" not in frame
                return json.loads(frame.split("data: ", 1)[1])
            if transport == "html" and frame.startswith("event: job-event"):
                entry = json.loads(frame.split("data: ", 1)[1])
                assert f"\nid: {entry['sequence']}\n" in frame
                return entry
            if transport == "global" and frame.startswith("id:"):
                entry = json.loads(frame.split("data: ", 1)[1])
                if entry["event"] != "subscribed":
                    assert frame.startswith(f"id: {entry['cursor']}\n")
                    return entry

    try:
        if event_count == 150:
            recovered = [await next_entry() for _ in range(event_count)]
            assert [entry["sequence"] for entry in recovered] == list(
                range(cursor + 1, cursor + event_count + 1)
            )
            assert [entry["data"]["value"] for entry in recovered] == list(range(event_count))
        else:
            gap = await next_entry()
            assert gap["code"] == "event-history-gap"
            assert gap["after"] == (cursor if transport == "html" else global_cursor)
            with pytest.raises(StopAsyncIteration):
                await anext(iterator)
    finally:
        await iterator.aclose()
        store.engine.dispose()
    assert manager._event_subscribers == {} and manager._global_subscribers == {}


@pytest.mark.parametrize("transport", ["global", "ndjson", "html"])
async def test_live_cursor_does_not_skip_interleaved_worker_commits(
    tmp_path, monkeypatch, transport
):
    import json
    from starlette.requests import Request
    from app import main

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    api = JobManager(store=Store(config), runner=_fake_runner)
    worker = JobManager(store=Store(config))
    monkeypatch.setattr(main, "JOB_MANAGER", api)
    snapshot = await api.create_job(
        JobCreateRequest(url="https://example.com/events", reuse_cache=False)
    )
    job_id = snapshot["id"]
    await api._tasks[job_id]
    sequence = api.get_events(job_id)[-1]["sequence"]

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
    if transport == "global":
        response = await main.jobs_global_stream(request, after=api.global_cursor())
    elif transport == "ndjson":
        response = await main.job_events(job_id, request, after=sequence)
    else:
        response = await main.job_stream(job_id, request, after=sequence)
    iterator = aiter(response.body_iterator)
    assert isinstance(iterator, AsyncGenerator)
    try:
        # Only the second commit wakes the API's in-memory subscriber.
        for producer, label in [(worker, "worker"), (api, "api")]:
            producer._record_custom_event(job_id, "probe", {"producer": label})
            await producer.flush_events()
        received = []
        async with asyncio.timeout(3):
            async for frame in iterator:
                assert isinstance(frame, str)
                if transport == "ndjson":
                    event = json.loads(frame)
                elif transport == "global" or frame.startswith("event: job-event\n"):
                    event = json.loads(frame.split("data: ", 1)[1])
                else:
                    continue
                if event["event"] == "probe":
                    received.append((event["sequence"], event["data"]["producer"]))
                    if len(received) == 2:
                        break
        assert received == [(sequence + 1, "worker"), (sequence + 2, "api")]
    finally:
        await iterator.aclose()
        for manager in (api, worker):
            await manager.shutdown()
            await manager.store.aclose()


async def test_ndjson_since_filter_survives_live_delivery_and_poll(tmp_path, monkeypatch):
    import json
    from starlette.requests import Request
    from app import main

    manager = JobManager(
        store=Store(StorageConfig(tmp_path / "c", tmp_path / "db")), runner=_fake_runner
    )
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    job = await manager.create_job(JobCreateRequest(url="https://example.com/", reuse_cache=False))
    job_id = job["id"]
    await manager._tasks[job_id]

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
    response = await main.job_events(job_id, request, since="2100-01-01T00:00:00Z")
    iterator = aiter(response.body_iterator)
    assert isinstance(iterator, AsyncGenerator)
    try:
        manager._record_custom_event(job_id, "probe", {"before": "cutoff"})
        await manager.flush_events()
        frame = await asyncio.wait_for(anext(iterator), 3)
        assert isinstance(frame, str)
        assert json.loads(frame)["event"] == "heartbeat"
    finally:
        await iterator.aclose()
        await manager.shutdown()
        await manager.store.aclose()


async def test_html_stream_commits_cursor_after_raw_and_replays_incomplete_group(
    tmp_path, monkeypatch
):
    from starlette.requests import Request
    from app import main

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/sse-group", reuse_cache=False)
    )
    job_id = snapshot["id"]
    await manager._tasks[job_id]
    store.write_markdown(job_id=job_id, content="# Sample output\n\nInvoice 7319: 42.")
    # Locate the real DONE entry in the shared event log, then disconnect after
    # state delivery but before the Markdown and cursor commit have arrived.
    done = next(
        entry
        for entry in manager.get_events(job_id)
        if entry.get("snapshot", {}).get("state") == "DONE"
    )
    cursor = done["sequence"] - 1
    monkeypatch.setattr(main, "JOB_MANAGER", manager)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
    response = await main.job_stream(job_id, request, after=cursor)
    iterator = aiter(response.body_iterator)
    assert isinstance(iterator, AsyncGenerator)
    first = await anext(iterator)
    assert isinstance(first, str)
    assert first == "event: state\ndata: DONE\n\n" and "id:" not in first
    await iterator.aclose()
    assert manager._event_subscribers == {}

    # Native reconnect's Last-Event-ID overrides the original query cursor.
    reconnect = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"last-event-id", str(cursor).encode())],
        },
        receive,
    )
    response = await main.job_stream(job_id, reconnect, after=-1)
    iterator = aiter(response.body_iterator)
    assert isinstance(iterator, AsyncGenerator)
    frames = []
    try:
        while True:
            frame = await anext(iterator)
            assert isinstance(frame, str)
            frames.append(frame)
            if str(frame).startswith("event: job-event"):
                break
        assert frames[0] == first
        raw_index = next(
            index for index, frame in enumerate(frames) if str(frame).startswith("event: raw")
        )
        assert "Sample output" in frames[raw_index]
        assert raw_index < len(frames) - 1
        assert all("\nid:" not in frame for frame in frames[:-1])
        assert f"\nid: {done['sequence']}\n" in frames[-1]
    finally:
        await iterator.aclose()
        store.engine.dispose()


def test_sse_error_text_is_escaped_and_cannot_inject_protocol_fields():
    from app import main

    error = '<img src=x onerror="window.injected=1">\r\n\r\nevent: forged\rdata: attack'
    event, payload = main._snapshot_events({"state": "FAILED", "error": error})[-1]
    assert event == "log" and "<img" not in payload and "&lt;img" in payload
    frame = main._sse_frame(event, payload)
    lines = frame.rstrip("\n").split("\n")
    assert lines[0] == "event: log"
    assert all(line.startswith("data: ") for line in lines[1:])
    assert "\nevent: forged" not in frame


async def test_global_cursors_survive_restart_and_refuse_foreign_and_future(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    alice = AuthContext(
        api_key_id=1, api_key_name="Alice", api_key_prefix="a", owner="alice", rate_limit=100
    )
    bob = AuthContext(
        api_key_id=2, api_key_name="Bob", api_key_prefix="b", owner="bob", rate_limit=100
    )
    cursors = []
    for owner in (alice, bob):
        token = AUTH_CONTEXT.set(owner)
        try:
            await manager.restore_global_history()
            initial = manager.global_cursor()
            job = await manager.create_job(
                JobCreateRequest(url="https://example.com/owner", reuse_cache=False)
            )
            await manager._tasks[job["id"]]
            events = manager.get_global_events(after=initial)
            assert events and all(entry["job_id"] == job["id"] for entry in events)
            assert events == manager.get_events(job["id"])
            assert manager.get_global_events(after=manager.global_cursor()) == []
            cursors.append(manager.global_cursor())
        finally:
            AUTH_CONTEXT.reset(token)
    token = AUTH_CONTEXT.set(bob)
    try:
        with pytest.raises(jobs_module.GlobalEventHistoryGap):
            manager.subscribe_global_events(after=cursors[0])
        future = cursors[1].split(":")[0] + ":999999"
        with pytest.raises(jobs_module.GlobalEventHistoryGap):
            manager.subscribe_global_events(after=future)
        reopened = JobManager(store=store, runner=_fake_runner)
        await reopened.restore_global_history()
        assert reopened.global_cursor() == cursors[1]
        backlog, queue, cursor = reopened.subscribe_global_events(after=cursors[1])
        assert backlog == [] and cursor == cursors[1] and queue.empty()
        reopened.unsubscribe_all(queue)
        resumed = await reopened.create_job(
            JobCreateRequest(url="https://example.com/restarted", reuse_cache=False)
        )
        await reopened._tasks[resumed["id"]]
        suffix = reopened.get_global_events(after=cursors[1])
        assert suffix and all(entry["job_id"] == resumed["id"] for entry in suffix)
        assert not manager._global_subscribers and not reopened._global_subscribers
        for invalid in (
            "",
            "123",
            "x:1",
            "0" * 32 + ":-2",
            "0" * 32 + ":1:2",
            "0" * 32 + ":" + "9" * 5000,
        ):
            with pytest.raises(ValueError, match="Invalid global"):
                manager.subscribe_global_events(after=invalid)
    finally:
        AUTH_CONTEXT.reset(token)
        store.engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_runner_cannot_report_late_success(tmp_path: Path):
    entered = asyncio.Event()

    async def runner(*, job_id: str, url: str, store: Store, config: CaptureConfig, request):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            config.report_stage("OCR_WAITING", 1, 1)
            return await _fake_runner(
                job_id=job_id, url=url, store=store, config=config, request=request
            )

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/cancel", reuse_cache=False)
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    await asyncio.wait_for(entered.wait(), 2)
    assert await manager.cancel_job(job_id)
    with pytest.raises(asyncio.CancelledError):
        await task
    final = manager.get_snapshot(job_id)
    assert final is not None and final["state"] == "CANCELLED"
    record = store.fetch_run(job_id)
    assert record is not None and record.status == "CANCELLED" and record.finished_at
    assert not await manager.cancel_job(job_id)
    assert not await manager.cancel_job("unknown")
    assert job_id not in manager._tasks


@pytest.mark.asyncio
async def test_cancellation_during_allocation_leaves_no_queued_ghost(tmp_path: Path):
    entered, release = Event(), Event()

    class DelayedStore(Store):
        def allocate_run(self, **kwargs):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("allocation barrier was not released")
            return super().allocate_run(**kwargs)

    store = DelayedStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager._submit_job(
        JobCreateRequest(url="https://example.com/allocation", reuse_cache=False),
        job_id="unreserved-allocation",
        tags=None,
        owner=None,
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert await manager.cancel_job(job_id)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    record = store.fetch_run(job_id)
    assert record is not None and record.status == "CANCELLED"
    assert record.finished_at and record.tiles_total is None


@pytest.mark.asyncio
async def test_allocation_failure_surfaces_without_stuck_task(tmp_path: Path):
    class FailingStore(Store):
        def allocate_run(self, **kwargs):
            raise OSError("controlled allocation failure")

    store = FailingStore(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager._submit_job(
        JobCreateRequest(url="https://example.com/failure", reuse_cache=False),
        job_id="unreserved-allocation-failure",
        tags=None,
        owner=None,
    )
    job_id = snapshot["id"]
    with pytest.raises(OSError, match="controlled allocation failure"):
        await manager._tasks[job_id]
    final = manager.get_snapshot(job_id)
    assert final is not None and final["state"] == "FAILED"
    assert final["error"] == "controlled allocation failure"
    assert store.fetch_run(job_id) is None and job_id not in manager._tasks


@pytest.mark.asyncio
async def test_global_stream_is_bounded_and_owner_scoped(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(jobs_module, "_SUBSCRIBER_BACKLOG", 3)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    alice = AuthContext(
        api_key_id=1, api_key_name="Alice", api_key_prefix="mdwb_a", owner="alice", rate_limit=100
    )
    bob = AuthContext(
        api_key_id=2, api_key_name="Bob", api_key_prefix="mdwb_b", owner="bob", rate_limit=100
    )
    token = AUTH_CONTEXT.set(alice)
    try:
        alice_queue = manager.subscribe_all()
        snapshot = await manager.create_job(
            JobCreateRequest(url="https://example.com/private", reuse_cache=False)
        )
        await manager._tasks[snapshot["id"]]
    finally:
        AUTH_CONTEXT.reset(token)
    token = AUTH_CONTEXT.set(bob)
    try:
        bob_queue = manager.subscribe_all()
        assert manager.get_snapshot(snapshot["id"]) is None
    finally:
        AUTH_CONTEXT.reset(token)
    for index in range(20):
        manager._record_custom_event(snapshot["id"], "bounded", {"index": index})
    await manager.flush_events()
    assert alice_queue.qsize() == 3 and bob_queue.empty()
    assert [alice_queue.get_nowait()["data"]["index"] for _ in range(3)] == [17, 18, 19]
    manager.unsubscribe_all(alice_queue)
    manager.unsubscribe_all(bob_queue)
    assert not manager._global_subscribers


def test_manifest_replay_preserves_capture_and_policy_options():
    options = JobCreateRequest(
        url="https://example.com/options",
        priority="high",
        profile_id="research",
        viewport_width=800,
        viewport_height=900,
        device_scale_factor=3,
        color_scheme="dark",
        ocr_policy="olmOCR-2-7B-1025",
        semantic_post_enabled=True,
        semantic_post_max_chars=1200,
        reuse_cache=False,
        tags=["dataset:real"],
    )
    rebuilt = jobs_module.request_from_manifest(
        {"url": options.url, "request_options": options.model_dump()}
    )
    assert rebuilt == options
    for invalid in (
        {"url": options.url, "request_options": {"url": "https://different.example"}},
        {"url": options.url, "request_options": []},
        {"url": options.url, "profile_id": "../escape"},
        {"url": options.url, "requested_ocr_policy": "unknown-policy"},
    ):
        with pytest.raises(ValueError):
            jobs_module.request_from_manifest(invalid)


def test_priority_preserves_default_request_identity_and_content_cache():
    from pydantic import ValidationError
    from app.schemas import (
        BatchJobRequest,
        CrawlRequest,
        JobReplayRequest,
        JobReprocessRequest,
        ReplayRequest,
    )

    url = "https://example.com/priority"
    settings = jobs_module.global_settings
    keys = set()
    for priority in ("critical", "high", "normal", "low"):
        request = JobCreateRequest(url=url, priority=priority)
        serialized = request.model_dump(mode="json")
        assert serialized.get("priority", "normal") == priority
        assert ("priority" in serialized) == (priority != "normal")
        config = jobs_module._build_capture_config(request, settings)
        keys.add(jobs_module._build_cache_key(config=config, settings=settings))
    assert len(keys) == 1
    for model, body in (
        (JobCreateRequest, {"url": url}),
        (BatchJobRequest, {"urls": [url]}),
        (CrawlRequest, {"url": url}),
    ):
        omitted = model.model_validate(body)
        explicit = model.model_validate({**body, "priority": "normal"})
        assert omitted.model_dump_json() == explicit.model_dump_json()
        assert "priority" not in omitted.model_dump(mode="json")
        with pytest.raises(ValidationError):
            model.model_validate({**body, "priority": "urgent"})
    for model, body in (
        (ReplayRequest, {"manifest": {"url": url}}),
        (JobReplayRequest, {}),
        (JobReprocessRequest, {}),
    ):
        assert "priority" not in model.model_validate(body).model_dump(mode="json")
        assert "priority" not in model.model_validate({**body, "priority": None}).model_dump(
            mode="json"
        )
        reset = model.model_validate({**body, "priority": "normal"})
        assert reset.model_dump(mode="json")["priority"] == "normal"


def test_semantic_processing_changes_cache_identity():
    request = JobCreateRequest(url="https://example.com/semantic-cache")
    settings = jobs_module.global_settings
    plain = jobs_module._build_capture_config(request, settings)
    enabled = jobs_module._build_capture_config(
        request.model_copy(update={"semantic_post_enabled": True}), settings
    )
    bounded = jobs_module._build_capture_config(
        request.model_copy(update={"semantic_post_enabled": True, "semantic_post_max_chars": 1200}),
        settings,
    )
    assert (
        len(
            {
                jobs_module._build_cache_key(config=config, settings=settings)
                for config in (plain, enabled, bounded)
            }
        )
        == 3
    )


async def test_done_is_not_published_before_terminal_database_write(tmp_path, monkeypatch):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, release = Event(), Event()
    update = store.update_status

    def gated_update(**kwargs):
        if kwargs.get("status") == JobState.DONE:
            entered.set()
            assert release.wait(5), "test did not release final persistence"
        return update(**kwargs)

    monkeypatch.setattr(store, "update_status", gated_update)
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/persist"))
    task = manager._tasks[snapshot["id"]]
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        current = manager.get_snapshot(snapshot["id"])
        record = store.fetch_run(snapshot["id"])
        assert current is not None and current["state"] != JobState.DONE
        assert record is not None and record.status != JobState.DONE
    finally:
        release.set()
        await task
        store.engine.dispose()
    final = manager.get_snapshot(snapshot["id"])
    assert final is not None and final["state"] == JobState.DONE


@pytest.mark.parametrize("blocked_status", [JobState.CAPTURING, JobState.DONE])
async def test_cancellation_drains_status_write_before_terminal_commit(
    tmp_path, monkeypatch, blocked_status
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, release = Event(), Event()
    update = store.update_status

    def gated_update(**kwargs):
        if kwargs.get("status") == blocked_status:
            entered.set()
            assert release.wait(5), "test did not release status write"
        return update(**kwargs)

    monkeypatch.setattr(store, "update_status", gated_update)
    manager = JobManager(store=store, runner=_fake_runner)
    snapshot = await manager.create_job(
        JobCreateRequest(url="https://example.com/cancel-write", reuse_cache=False)
    )
    job_id = snapshot["id"]
    task = manager._tasks[job_id]
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert await manager.cancel_job(job_id)
        # A second cancellation must not interrupt the draining wait and allow
        # the blocked CAPTURING/DONE transaction to overwrite CANCELLED later.
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    reopened = Store(store.config)
    try:
        record = reopened.fetch_run(job_id)
        assert record is not None and record.status == "CANCELLED" and record.finished_at
        events = manager.get_events(job_id)
        states = [e["snapshot"]["state"] for e in events if e["event"] == "snapshot"]
        assert states[-1] == "CANCELLED" and "DONE" not in states
        assert manager._tasks == {}
    finally:
        reopened.engine.dispose()
        store.engine.dispose()


async def test_shutdown_deadline_prevents_late_success_from_cancellation_swallowing_runner(
    tmp_path,
):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stubborn_runner(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        return await _fake_runner(**kwargs)

    manager = JobManager(store=store, runner=stubborn_runner, shutdown_timeout_seconds=0.02)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/shutdown"))
    task = manager._tasks[snapshot["id"]]
    try:
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(manager.stop_watchdog(), 1)
        assert cancelled.is_set() and not task.done()
        current = manager.get_snapshot(snapshot["id"])
        assert current is not None and current["state"] == JobState.CAPTURING
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    record = store.fetch_run(snapshot["id"])
    assert record is not None and record.status == JobState.CAPTURING
    assert store.dispatch_cancel_reason(snapshot["id"]) is None
    assert manager._tasks == {}
    store.engine.dispose()


async def test_shutdown_cancels_and_reaps_tracked_webhook_tasks(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def sender(url, payload):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    manager = JobManager(store=store, runner=_fake_runner, webhook_sender=sender)
    snapshot = await manager.create_job(JobCreateRequest(url="https://example.com/webhook"))
    await manager._tasks[snapshot["id"]]
    await manager.aregister_webhook(snapshot["id"], url="https://example.com/hook", events=["DONE"])
    await asyncio.wait_for(started.wait(), 5)
    assert len(manager._webhook_tasks) == 1
    await manager.stop_watchdog()
    assert cancelled.is_set() and manager._webhook_tasks == set()
    store.engine.dispose()


async def test_shutdown_deadline_includes_watchdog_cleanup(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def draining_watchdog():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()

    manager = JobManager(store=store, shutdown_timeout_seconds=0.02)
    watchdog = asyncio.create_task(draining_watchdog())
    manager._watchdog_task = watchdog
    try:
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(manager.stop_watchdog(), 0.5)
        assert cancelled.is_set() and not watchdog.done()
    finally:
        release.set()
        await asyncio.gather(watchdog, return_exceptions=True)
        store.engine.dispose()


async def test_anonymous_submission_cannot_reuse_owned_artifacts_with_matching_key(
    tmp_path, monkeypatch
):
    from app.store import RunRecord

    settings = jobs_module.global_settings
    monkeypatch.setattr(
        jobs_module, "global_settings", replace(settings, ocr=replace(settings.ocr, local_url=""))
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    request = JobCreateRequest(url="https://example.com/shared")
    try:
        seed = await manager.create_job(request)
        await manager._tasks[seed["id"]]
        # Older/imported runs can have matching lookup keys across owners.
        with store.session() as session:
            record = session.get(RunRecord, seed["id"])
            assert record is not None
            record.owner_key = "owner:alice"
            session.add(record)
            session.commit()
        fresh = await manager.create_job(request)
        assert fresh["cache_hit"] is False
        await manager._tasks[fresh["id"]]
        reused = await manager.create_job(request)
        assert reused["cache_hit"] is True
        assert reused["cache_source_job_id"] == fresh["id"]
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
def test_repeated_shutdown_preserves_closed_loop_drain_failure(tmp_path, monkeypatch, error_type):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store)
    attempts = 0

    async def fail_drain():
        nonlocal attempts
        attempts += 1
        raise error_type("interrupted shutdown")

    monkeypatch.setattr(manager, "_drain_shutdown", fail_drain)
    try:
        for _ in range(2):
            with pytest.raises(error_type) as raised:
                asyncio.run(manager.shutdown())
            if error_type is RuntimeError:
                assert str(raised.value) == "interrupted shutdown"
        assert attempts == 1
    finally:
        asyncio.run(store.aclose())


async def test_ocr_preview_streams_source_bound_text_before_completion_and_survives_cancel(
    tmp_path, monkeypatch
):
    import json

    from starlette.requests import Request

    from app import main

    storage = Store(StorageConfig(tmp_path / "preview-cache", tmp_path / "preview.db"))
    ready = asyncio.Event()
    hold = asyncio.Event()

    async def controlled_ocr(*, requests, settings, on_progress, on_preview):
        on_preview(
            "markdown-reset",
            {
                "backend_attempt": 1,
                "backend_id": "fixture",
                "total": 2,
            },
        )
        on_preview(
            "markdown-chunk",
            {
                "backend_attempt": 1,
                "backend_id": "fixture",
                "request_index": 0,
                "tile_id": requests[0].tile_id,
                "markdown": "# Read before completion",
                "truncated": False,
            },
        )
        on_progress(1, 2)
        ready.set()
        await hold.wait()
        raise AssertionError("The test cancels before the second tile completes")

    async def runner(*, job_id, url, store, config, request):
        result, artifacts = await _fake_runner(
            job_id=job_id,
            url=url,
            store=store,
            config=config,
            request=request,
            write_markdown=False,
        )
        result.tiles = [result.tiles[0], replace(result.tiles[0], index=1, source_y_offset=100)]
        result.manifest.tiles_total = 2
        await jobs_module._run_ocr_pipeline(
            job_id=job_id, capture_result=result, config=config, request=request
        )
        return result, artifacts

    monkeypatch.setattr(jobs_module, "submit_tiles", controlled_ocr)
    manager = JobManager(store=storage, runner=runner)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "store", storage)
    job = await manager.create_job(
        JobCreateRequest(url="https://example.com/live-preview", reuse_cache=False)
    )
    task = manager._tasks[job["id"]]
    iterators = []
    try:
        await asyncio.wait_for(ready.wait(), 2)
        await manager.flush_events()
        assert not task.done()
        preview = await asyncio.to_thread(storage.read_markdown_preview, job["id"])
        assert preview["state"] == "OCR_WAITING"
        assert preview["markdown"] == "# Read before completion"
        assert preview["completed_tiles"] == 1 and preview["total_tiles"] == 2
        tile = storage.read_artifacts(job["id"])[0]
        source_digest = hashlib.sha256(
            storage.resolve_artifact(job["id"], tile["path"]).read_bytes()
        ).hexdigest()
        assert preview["chunks"][0]["source_sha256"] == source_digest
        assert preview["chunks"][0]["source_y_offset"] == 0
        with pytest.raises(FileNotFoundError):
            storage.read_markdown(job["id"])

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        request = Request({"type": "http", "method": "GET", "path": "/", "headers": []}, receive)
        for route, sse in ((main.job_stream, True), (main.job_events, False)):
            response = await route(job["id"], request)
            iterator = cast(AsyncGenerator[str, None], response.body_iterator)
            iterators.append(iterator)
            async with asyncio.timeout(2):
                async for frame in iterator:
                    if sse:
                        if not frame.startswith("event: markdown-chunk\n"):
                            continue
                        data = json.loads(frame.split("data: ", 1)[1])
                    else:
                        entry = json.loads(frame)
                        if entry.get("event") != "markdown-chunk":
                            continue
                        data = entry["data"]
                    assert data["markdown"] == "# Read before completion"
                    assert data["generation"] == preview["generation"]
                    assert data["source_sha256"] == source_digest and data["incomplete"] is True
                    break
                else:
                    pytest.fail("Stream ended without provisional Markdown")
        assert not task.done()
        assert await manager.cancel_job(job["id"])
        await asyncio.gather(task, return_exceptions=True)
        await manager.flush_events()
        cancelled = storage.read_markdown_preview(job["id"])
        assert cancelled["state"] == "CANCELLED"
        assert cancelled["markdown"] == preview["markdown"]
        before = len(manager.get_events(job["id"]))
        manager.report_preview(
            job["id"],
            "markdown-chunk",
            {
                "generation": preview["generation"],
                "index": 1,
                "markdown": "late text",
            },
        )
        await manager.flush_events()
        assert len(manager.get_events(job["id"])) == before
        assert cancelled["final_url"] is None
    finally:
        for iterator in iterators:
            await iterator.aclose()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.shutdown()
        await storage.aclose()


async def test_source_identity_survives_redirect_persistence_restart_and_agent_watch(
    tmp_path, monkeypatch
):
    import hashlib
    import json
    from contextlib import nullcontext

    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    import app.main as main
    from scripts import mdwb_cli

    requested = "https://start.example/story"
    document = "https://news.example/archive/2026/landing"
    job_id = "attribution"
    dom = (
        '<html lang="fr-CA"><head><title>  Étude &amp; Résultats  </title>'
        '<base href="../editions/"><link rel="alternate CANONICAL" href="edition">'
        '<meta property="article:modified_time" content="2025-04-01">'
        '<meta property="article:published_time" content="2025-03-04T10:12:00-05:00">'
        "</head><body>Retained text</body></html>"
    ).encode()
    cfg = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    storage = Store(cfg)
    storage.allocate_run(job_id=job_id, url=requested, started_at=datetime.now(timezone.utc))
    monkeypatch.setattr(jobs_module, "append_warning_log", lambda **kwargs: None)
    result, _ = await _fake_runner(job_id=job_id, url=requested, store=storage)
    result.dom_snapshot, result.document_url = dom, document
    result.manifest.navigation = {
        "document_url": document,
        "response_url": "https://news.example/intermediate",
    }
    jobs_module._persist_capture_artifacts(
        storage=storage,
        job_id=job_id,
        url=requested,
        capture_result=result,
        markdown="Retained text",
        ocr_links=[],
    )
    storage.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))
    await storage.aclose()
    reopened = Store(cfg)
    manager = JobManager(store=reopened)
    monkeypatch.setattr(main, "store", reopened)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    try:
        persisted = reopened.read_manifest(job_id)
        source = persisted["source_metadata"]
        assert source == {
            "requested_url": requested,
            "document_url": document,
            "canonical_url": "https://news.example/archive/editions/edition",
            "title": "Étude & Résultats",
            "language": "fr-CA",
            "published_at": "2025-03-04T10:12:00-05:00",
            "dom_artifact": "artifact/dom.html",
            "dom_sha256": hashlib.sha256(dom).hexdigest(),
            "declarations": {
                "title": "head title",
                "canonical_url": 'link[rel~="canonical"]',
                "language": "html[lang]",
                "published_at": 'meta[property="article:published_time" i]',
            },
        }
        with TestClient(main.app) as client:
            detail = client.get(f"/jobs/{job_id}/result.json")
            assert detail.status_code == 200, detail.text
            assert detail.json()["source_metadata"] == source and detail.json()["url"] == requested
            evidence = client.get(f"/jobs/{job_id}/artifact/" + source["dom_artifact"])
            assert evidence.status_code == 200 and evidence.content == dom
            monkeypatch.setattr(
                mdwb_cli, "_client_ctx", lambda *args, **kwargs: nullcontext(client)
            )
            watched = CliRunner().invoke(
                mdwb_cli.cli, ["agent", "watch", job_id, "--once", "--api-base", "http://test"]
            )
            assert watched.exit_code == 0, watched.output
            assert json.loads(watched.stdout)["data"]["source_metadata"] == source

        # Pre-existing captures have the raw artifact and navigation record but no new manifest field.
        persisted.pop("source_metadata")
        reopened.write_manifest(job_id=job_id, manifest=persisted)
        legacy = JobManager(store=reopened)
        try:
            assert legacy.get_structured_result(job_id)["source_metadata"] == source
            assert "source_metadata" not in reopened.read_manifest(job_id)
        finally:
            await legacy.shutdown()
    finally:
        await manager.shutdown()
        await reopened.aclose()
