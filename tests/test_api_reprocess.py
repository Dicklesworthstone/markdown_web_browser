"""Public OCR-only reprocessing options, ownership, and admission failures."""

import asyncio
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest

from app import main
from app.auth import claim_resource, create_api_key, current_owner, queued_owner
import app.jobs as jobs
from app.jobs import EventPersistenceError, JobCapacityError
from app.schemas import JobReprocessRequest
from app.store import StorageConfig, Store
from tests.test_job_reprocess import _forbid_browser_and_credentials, _saved_source


_RECEIPT = {
    "original_job_id": "source-job",
    "new_job_id": "processed-job",
    "url": "https://example.com/captured-article",
    "state": "QUEUED",
    "source_checkpoint_sha256": "a" * 64,
}


class _ReprocessManager:
    def __init__(self):
        self.calls: list[tuple[str, JobReprocessRequest, str | None, str | None]] = []
        self.error: Exception | None = None

    async def reprocess_job(
        self,
        source_job_id: str,
        request: JobReprocessRequest,
        *,
        owner: str | None = None,
    ) -> dict:
        self.calls.append((source_job_id, request, owner, current_owner()))
        if self.error is not None:
            raise self.error
        return dict(_RECEIPT)


@pytest.fixture
def reprocess_api(monkeypatch):
    manager = _ReprocessManager()
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=False))
    client = TestClient(main.app)
    try:
        yield client, manager
    finally:
        client.close()


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"priority": "normal"},
        {"priority": "critical"},
        {"semantic_post_enabled": False},
        {"ocr_policy": "luna", "semantic_post_enabled": True, "semantic_post_max_chars": 25000},
        {"ocr_policy": None, "semantic_post_enabled": None, "semantic_post_max_chars": None},
    ],
)
def test_reprocess_admits_once_and_preserves_explicit_overrides(reprocess_api, body):
    client, manager = reprocess_api
    response = client.post("/jobs/source-job/reprocess", json=body)
    assert response.status_code == 202
    assert response.json() == _RECEIPT
    assert len(manager.calls) == 1
    source_id, request, owner, context_owner = manager.calls[0]
    assert source_id == "source-job" and owner is None and context_owner is None
    assert request.model_fields_set == set(body)
    assert request.model_dump(exclude_unset=True) == body


@pytest.mark.parametrize(
    "body",
    [
        {"url": "https://example.com/new-page"},
        {"profile_id": "different-login"},
        {"viewport_width": 1024},
        {"long_side_px": 1024},
        {"reuse_cache": True},
        {"tags": ["changed"]},
        {"priority": "urgent"},
        {"priority": 0},
        {"ocr_policy": "unknown-policy"},
        {"semantic_post_enabled": "false"},
        {"semantic_post_enabled": 0},
        {"semantic_post_max_chars": 0},
        {"semantic_post_max_chars": 200001},
        {"semantic_post_max_chars": True},
        {"semantic_post_max_chars": 1.5},
    ],
)
def test_reprocess_rejects_capture_overrides_and_invalid_values_before_admission(
    reprocess_api, body
):
    client, manager = reprocess_api
    response = client.post("/jobs/source-job/reprocess", json=body)
    assert response.status_code == 422
    assert manager.calls == []


@pytest.mark.parametrize(
    "error,expected_status",
    [
        (KeyError("foreign source must not be revealed"), 404),
        (ValueError("Source job is still active"), 409),
        (ValueError("Source checkpoint is unavailable"), 409),
        (ValueError("Source checkpoint digest changed"), 409),
        (JobCapacityError("Capture queue unavailable"), 503),
        (EventPersistenceError("Capture admission journal is unavailable"), 503),
    ],
)
def test_reprocess_maps_failure_without_retrying_admission(reprocess_api, error, expected_status):
    client, manager = reprocess_api
    manager.error = error
    response = client.post("/jobs/source-job/reprocess", json={})
    assert response.status_code == expected_status
    assert len(manager.calls) == 1
    if expected_status == 404:
        assert response.json() == {"detail": "Job not found"}
    elif expected_status == 409:
        assert response.json() == {"detail": str(error)}
    elif isinstance(error, JobCapacityError):
        assert response.headers["Retry-After"] == "1"
        assert response.json() == {"detail": {"code": "capture-queue-full"}}
    else:
        assert response.json() == {"detail": {"code": "event-journal-unavailable"}}


def test_reprocess_propagates_authenticated_owner_and_hides_foreign_sources(tmp_path, monkeypatch):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = _ReprocessManager()
    settings = replace(main.settings, REQUIRE_API_KEY=True, API_KEY_HEADER="X-Reprocess-Key")
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "settings", settings)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    with queued_owner("owner:alice"):
        claim_resource(store, "job:source-job")
    client = TestClient(main.app)
    try:
        for path, key, expected in (
            ("source-job", bob, 404),
            ("missing-job", alice, 404),
            ("source-job", alice, 202),
        ):
            response = client.post(
                f"/jobs/{path}/reprocess",
                json={},
                headers={settings.API_KEY_HEADER: key},
            )
            assert response.status_code == expected
        assert len(manager.calls) == 1
        assert manager.calls[0][2:] == ("owner:alice", "owner:alice")
    finally:
        client.close()
        store.engine.dispose()


def test_reprocess_is_discoverable_with_strict_override_schema(reprocess_api):
    client, _ = reprocess_api
    response = client.get("/schema")
    assert "POST /jobs/{id}/reprocess" in response.json()["endpoints"]["capture"]
    openapi = client.get("/openapi.json").json()
    request = openapi["components"]["schemas"]["JobReprocessRequest"]
    assert request["additionalProperties"] is False
    assert set(request["properties"]) == {
        "ocr_policy",
        "semantic_post_enabled",
        "semantic_post_max_chars",
        "priority",
    }
    endpoint = openapi["paths"]["/jobs/{job_id}/reprocess"]["post"]
    assert endpoint["responses"]["202"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/JobReprocessResponse",
    }


async def test_authenticated_cache_hit_reprocesses_through_public_api_and_replays_receipt(
    tmp_path,
    monkeypatch,
):
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=storage)
    settings = replace(
        jobs.global_settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-Reprocess-Key",
        browser=replace(
            jobs.global_settings.browser, cft_version="chrome-130", browser_transport="cdp"
        ),
        ocr=replace(jobs.global_settings.ocr, local_url=""),
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", storage)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    with storage.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    entered, release = asyncio.Event(), asyncio.Event()
    ocr_calls = 0
    try:
        with queued_owner("owner:alice"):
            request, source, _, digest = await _saved_source(
                tmp_path,
                monkeypatch,
                storage,
                priority="high",
            )
            claim_resource(storage, "job:source")
        async with AsyncClient(
            transport=ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            headers = {settings.API_KEY_HEADER: alice}
            accepted = request.model_copy(
                update={
                    "url": "https://EXAMPLE.com/frozen-invoice",
                    "reuse_cache": True,
                    "priority": "low",
                    "tags": ["cache:accepted"],
                }
            )
            response = await client.post("/jobs", json=accepted.model_dump(), headers=headers)
            assert response.status_code == 202
            alias = response.json()
            assert alias["state"] == "DONE" and alias["cache_hit"] is True
            alias_id = alias["id"]
            tagged = await client.post(
                f"/jobs/{alias_id}/tags",
                json={"tags": ["cache:latest"]},
                headers=headers,
            )
            assert tagged.status_code == 200
            _forbid_browser_and_credentials(monkeypatch, manager)

            async def reprocess_ocr(**kwargs):
                nonlocal ocr_calls
                ocr_calls += 1
                assert kwargs["capture_result"].tiles[0].png_bytes == source.tiles[0].png_bytes
                assert kwargs["capture_result"].dom_snapshot == source.dom_snapshot
                assert kwargs["request"].url == accepted.url
                assert kwargs["request"].priority == "low"
                assert kwargs["request"].tags == ["cache:accepted", "cache:latest"]
                assert kwargs["request"].semantic_post_enabled is False
                entered.set()
                await release.wait()
                return "# Reprocessed invoice\nVerified saved capture.", 1, 1, []

            monkeypatch.setattr(jobs, "_run_ocr_pipeline", reprocess_ocr)
            endpoint = f"/jobs/{alias_id}/reprocess"
            body = {"semantic_post_enabled": False}
            foreign = await client.post(endpoint, json=body, headers={settings.API_KEY_HEADER: bob})
            assert foreign.status_code == 404 and foreign.json() == {"detail": "Resource not found"}
            keyed_headers = {**headers, "Idempotency-Key": "cached-invoice-ocr-1"}
            admitted = await client.post(endpoint, json=body, headers=keyed_headers)
            assert admitted.status_code == 202
            receipt = admitted.json()
            target = receipt["new_job_id"]
            assert receipt["original_job_id"] == alias_id
            assert receipt["url"] == accepted.url and receipt["source_checkpoint_sha256"] == digest
            await asyncio.wait_for(entered.wait(), 5)
            release.set()
            await manager.wait_for_job_cleanup(target)
            final = await client.get(f"/jobs/{target}", headers=headers)
            assert final.status_code == 200 and final.json()["state"] == "DONE"
            manifest_response = await client.get(f"/jobs/{target}/manifest.json", headers=headers)
            assert manifest_response.status_code == 200
            manifest = manifest_response.json()
            assert manifest["source_capture_job_id"] == "source"
            assert manifest["source_checkpoint_sha256"] == digest
            assert manifest["request_options"]["priority"] == "low"
            assert manifest["request_options"]["tags"] == ["cache:accepted", "cache:latest"]

            # A completed admission is recoverable without reopening the shared
            # original directory, and the new result owns independent evidence.
            with queued_owner("owner:alice"):
                original = storage.fetch_run("source")
                assert original is not None
                original_root = Path(original.cache_path)
            original_root.rename(original_root.with_name(original_root.name + "-retained"))
            replayed = await client.post(endpoint, json=body, headers=keyed_headers)
            assert replayed.status_code == 202
            assert replayed.json() == {**receipt, "state": "DONE"}
            markdown = await client.get(f"/jobs/{target}/result.md", headers=headers)
            assert markdown.status_code == 200 and "Verified saved capture." in markdown.text
            foreign_target = await client.get(
                f"/jobs/{target}", headers={settings.API_KEY_HEADER: bob}
            )
            assert foreign_target.status_code == 404
            assert ocr_calls == 1
    finally:
        release.set()
        await manager.shutdown()
        await storage.aclose()
