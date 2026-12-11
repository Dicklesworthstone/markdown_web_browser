"""Public OCR-only reprocessing options, ownership, and admission failures."""

from dataclasses import replace

from fastapi.testclient import TestClient
import pytest

from app import main
from app.auth import claim_resource, create_api_key, current_owner, queued_owner
from app.jobs import EventPersistenceError, JobCapacityError
from app.schemas import JobReprocessRequest
from app.store import StorageConfig, Store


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
        self, source_job_id: str, request: JobReprocessRequest, *, owner: str | None = None,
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


@pytest.mark.parametrize("body", [
    {},
    {"priority": "normal"},
    {"priority": "critical"},
    {"semantic_post_enabled": False},
    {"ocr_policy": "luna", "semantic_post_enabled": True, "semantic_post_max_chars": 25000},
    {"ocr_policy": None, "semantic_post_enabled": None, "semantic_post_max_chars": None},
])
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


@pytest.mark.parametrize("body", [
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
])
def test_reprocess_rejects_capture_overrides_and_invalid_values_before_admission(reprocess_api, body):
    client, manager = reprocess_api
    response = client.post("/jobs/source-job/reprocess", json=body)
    assert response.status_code == 422
    assert manager.calls == []


@pytest.mark.parametrize("error,expected_status", [
    (KeyError("foreign source must not be revealed"), 404),
    (ValueError("Source job is still active"), 409),
    (ValueError("Source checkpoint is unavailable"), 409),
    (ValueError("Source checkpoint digest changed"), 409),
    (JobCapacityError("Capture queue unavailable"), 503),
    (EventPersistenceError("Capture admission journal is unavailable"), 503),
])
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
                f"/jobs/{path}/reprocess", json={}, headers={settings.API_KEY_HEADER: key},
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
        "ocr_policy", "semantic_post_enabled", "semantic_post_max_chars", "priority",
    }
    endpoint = openapi["paths"]["/jobs/{job_id}/reprocess"]["post"]
    assert endpoint["responses"]["202"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/JobReprocessResponse",
    }
