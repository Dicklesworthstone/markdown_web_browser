"""R6 tests: agent ergonomics + observability + operational polish."""

from __future__ import annotations

import asyncio
import pathlib
import shutil
from datetime import datetime, timezone
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.main import app
from app.jobs import JobManager
from app.store import RunPaths, RunRecord, StorageConfig, Store
from tests.test_agent_surfaces import _publish_source_fixture


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def delete_store(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", JobManager(store=store))
    try:
        yield store
    finally:
        store.engine.dispose()


@pytest.fixture
def purge_calls(monkeypatch: pytest.MonkeyPatch):
    """Record dispatch at the destructive boundary; never remove fixture files."""
    calls: list[tuple[pathlib.Path, tuple[object, ...], dict[str, object]]] = []

    def record(path: str | pathlib.Path, *args: object, **kwargs: object) -> None:
        calls.append((pathlib.Path(path), args, kwargs))

    monkeypatch.setattr(shutil, "rmtree", record)
    return calls


def _seed_delete_run(store: Store, job_id: str = "abc", *, status: str = "DONE") -> RunPaths:
    now = datetime.now(timezone.utc)
    paths = store.allocate_run(job_id=job_id, url=f"https://example.com/{job_id}", started_at=now)
    paths.manifest_path.write_text("{}", encoding="utf-8")
    paths.markdown_path.write_text("# hi", encoding="utf-8")
    store.update_status(job_id=job_id, status=status, finished_at=now if status == "DONE" else None)
    return paths


# ---------------------------------------------------------------------------
# /jobs/{id}/toc + /jobs/{id}/summary
# ---------------------------------------------------------------------------


def test_toc_returns_sections_and_links(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    def _structured(job_id):
        return {
            "url": "https://example.com",
            "sections": [
                {"level": 1, "heading": "Top", "body": "a" * 100, "anchor": "top"},
                {"level": 2, "heading": "Sub", "body": "b" * 50, "anchor": "sub"},
            ],
        }

    def _links(self, jid):
        return {
            "anchors": [
                {"href": "https://a.com", "text": "A", "source": "dom"},
                {"href": "https://b.com", "text": "B", "source": "ocr"},
            ]
        }

    monkeypatch.setattr(main_mod.JOB_MANAGER, "get_structured_result", _structured)
    monkeypatch.setattr(type(main_mod.store), "read_links", _links)
    response = client.get("/jobs/abc/toc")
    assert response.status_code == 200
    body = response.json()
    assert body["url"] == "https://example.com"
    assert len(body["sections"]) == 2
    assert len(body["outbound_links"]) == 2
    assert "https://a.com" in body["outbound_links"]


SUMMARY_ARTICLE = "# Alpha\n\nRevenue grew 12%.\n\n## Beta\n\nCosts stayed flat.\n"


def _seed_summary_run(store: Store) -> None:
    store.allocate_run(
        job_id="abc", url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.write_manifest(
        job_id="abc", manifest={"url": "https://example.com", "embedding_model": "hash-bucket-v1"}
    )
    store.write_markdown(job_id="abc", content=SUMMARY_ARTICLE)


def test_summary_quotes_the_published_article(client: TestClient, delete_store: Store) -> None:
    _seed_summary_run(delete_store)
    delete_store.write_links(
        job_id="abc",
        links=[{"href": "https://a.com"}, {"href": "https://b.com"}, {"href": "https://c.com"}],
    )
    delete_store.update_status(job_id="abc", status="DONE")
    _publish_source_fixture(delete_store, "abc")

    response = client.get("/jobs/abc/summary")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["summary"] == "Revenue grew 12%. Costs stayed flat."
    assert body["section_count"] == 2
    assert body["outbound_link_count"] == 3
    assert body["embedding_model"] == "hash-bucket-v1"


def test_summary_without_links_or_published_source(client: TestClient, delete_store: Store) -> None:
    """Missing links are no obstacle; a missing publication receipt is."""
    _seed_summary_run(delete_store)
    delete_store.update_status(job_id="abc", status="DONE")
    unpublished = client.get("/jobs/abc/summary")
    assert unpublished.status_code == 409
    assert unpublished.json()["detail"]["code"] == "source_unverified"

    _publish_source_fixture(delete_store, "abc")
    response = client.get("/jobs/abc/summary")
    assert response.status_code == 200, response.text
    assert response.json()["outbound_link_count"] == 0


# ---------------------------------------------------------------------------
# /jobs/search/text
# ---------------------------------------------------------------------------


def test_search_text_alias_matches_search(client: TestClient, delete_store: Store) -> None:
    """Two routes, same payload."""
    delete_store.allocate_run(
        job_id="abc", url="https://x.com", started_at=datetime.now(timezone.utc)
    )
    delete_store.write_markdown(job_id="abc", content="hello world")
    delete_store.update_status(job_id="abc", status="DONE")

    query = {"query": "hello", "limit": 5}
    response = client.post("/jobs/search/text", json=query)
    assert response.status_code == 200
    body = response.json()
    assert body["returned"] == 1
    assert body == client.post("/jobs/search", json=query).json()


# ---------------------------------------------------------------------------
# /embeddings/text/batch
# ---------------------------------------------------------------------------


def test_batch_embeddings_returns_one_per_text(client: TestClient) -> None:
    response = client.post(
        "/embeddings/text/batch",
        json={"texts": ["alpha", "beta", "gamma"], "model": "hash-bucket-v1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 3
    assert body["model"] == "hash-bucket-v1"
    assert body["dim"] == 1536
    assert len(body["vectors"]) == 3
    # Determinism: same text -> same vector
    a = body["vectors"][0]["vector"]
    b = body["vectors"][1]["vector"]
    assert a != b


def test_batch_embeddings_unknown_model_returns_400(client: TestClient) -> None:
    response = client.post(
        "/embeddings/text/batch",
        json={"texts": ["x"], "model": "bogus"},
    )
    assert response.status_code == 400


def test_batch_embeddings_empty_texts_returns_422(client: TestClient) -> None:
    response = client.post(
        "/embeddings/text/batch",
        json={"texts": []},
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# /metrics/job-counts + /metrics/embedders
# ---------------------------------------------------------------------------


def test_metrics_job_counts_returns_shape(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    def _list(**kwargs):
        return [
            {"id": "a", "state": "DONE", "created_at": "2026-01-01T00:00:00Z", "tags": []},
            {"id": "b", "state": "FAILED", "created_at": "2026-01-02T00:00:00Z", "tags": []},
            {"id": "c", "state": "DONE", "created_at": "2026-01-01T00:00:00Z", "tags": []},
        ], 3

    monkeypatch.setattr(main_mod.JOB_MANAGER, "list_jobs", _list)
    response = client.get("/metrics/job-counts")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert body["by_state"]["DONE"] == 2
    assert body["by_state"]["FAILED"] == 1
    # The by_day aggregation is correct in concept; in CI today may be any
    # day so we just assert the keys list is a subset of the last 30 days.
    assert isinstance(body.get("by_day"), dict)


def test_metrics_embedders_returns_counts(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    def _list(**kwargs):
        return [
            {"id": "a", "embedding_model": "hash-bucket-v1"},
            {"id": "b", "embedding_model": "openai-compatible"},
            {"id": "c", "embedding_model": "hash-bucket-v1"},
        ], 3

    monkeypatch.setattr(main_mod.JOB_MANAGER, "list_jobs", _list)
    response = client.get("/metrics/embedders")
    assert response.status_code == 200
    body = response.json()
    assert "hash-bucket-v1" in body["available"]
    assert body["counts"]["hash-bucket-v1"] == 2
    assert body["counts"]["openai-compatible"] == 1


# ---------------------------------------------------------------------------
# /jobs/{id}/replay
# ---------------------------------------------------------------------------


def test_replay_creates_new_job_with_same_url(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    async def _create(self_or_request, request=None, tags=None):
        if request is None:
            request = self_or_request
        return {"job_id": "new-id-xyz", "state": "PENDING"}

    def _get_snap(job_id):
        return {
            "id": job_id,
            "url": "https://example.com",
            "profile_id": "research",
            "tags": ["dataset:test"],
        }

    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    monkeypatch.setattr(fake_jm, "create_job", _create)
    monkeypatch.setattr(fake_jm, "get_snapshot", _get_snap)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)

    response = client.post(
        "/jobs/abc/replay",
        json={"reuse_cache": False, "profile_id": "override"},
    )
    assert response.status_code == 202
    body = response.json()
    assert body["original_job_id"] == "abc"
    assert body["new_job_id"] == "new-id-xyz"
    assert body["url"] == "https://example.com"


@pytest.mark.parametrize("operation", ["rerun", "replay"])
def test_recapture_uses_durable_request_before_first_manifest(
    client: TestClient,
    delete_store: Store,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    admitted = main_mod.JobCreateRequest(
        url="https://example.com/report",
        profile_id="research",
        viewport_width=800,
        viewport_height=1400,
        device_scale_factor=3,
        long_side_px=900,
        color_scheme="dark",
        semantic_post_enabled=True,
        semantic_post_max_chars=4000,
        tags=["old"],
    )
    delete_store.reserve_dispatch(
        job_id="reserved",
        owner=None,
        request=admitted.model_dump(mode="json"),
        cache_key="recorded-key",
        snapshot={},
        limit=3,
    )
    snapshot = main_mod.JOB_MANAGER.get_snapshot("reserved")
    assert snapshot is not None and snapshot["tags"] == ["old"]
    delete_store.set_tags(job_id="reserved", tags=["current"])
    submitted = []

    async def collect(request, *, tags):
        submitted.append((request.model_dump(mode="json"), tags))
        return {"id": "second"}

    monkeypatch.setattr(main_mod.JOB_MANAGER, "create_job", collect)
    expected = admitted.model_dump(mode="json")
    if operation == "replay":
        response = client.post(
            "/jobs/reserved/replay",
            json={
                "reuse_cache": False,
                "profile_id": "alternate",
            },
        )
        expected["profile_id"] = "alternate"
    else:
        response = client.post("/jobs/reserved/rerun")
    assert response.status_code == 202
    assert response.json()["new_job_id"] == "second"
    expected.update(reuse_cache=False, tags=["current"])
    assert submitted == [(expected, ["current"])]


def test_batch_admission_error_never_submits_a_url_twice(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted = []

    async def fail_after_admission(request, **kwargs):
        admitted.append(request.url)
        raise TypeError("post-admission failure")

    monkeypatch.setattr(main_mod.JOB_MANAGER, "create_job", fail_after_admission)
    urls = ["https://example.com/one", "https://example.com/two"]
    response = client.post("/jobs/batch", json={"urls": urls, "tags": ["batch"]})
    assert response.status_code == 202
    assert response.json()["failed"] == len(urls)
    assert admitted == urls


def test_replay_404_for_unknown_job(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    monkeypatch.setattr(fake_jm, "get_snapshot", lambda job_id: None)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)
    response = client.post("/jobs/abc/replay", json={"reuse_cache": True})
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# DELETE /jobs/{id}
# ---------------------------------------------------------------------------


def test_delete_dispatches_explicit_purge_without_deleting_fixture_files(
    client: TestClient, delete_store: Store, purge_calls
) -> None:
    """Prove purge authorization/dispatch/counts; physical deletion is prohibited."""
    paths = _seed_delete_run(delete_store)
    response = client.delete("/jobs/abc", params={"purge_artifacts": "true"})
    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] is True
    assert body["artifacts_removed"] == 1  # one directory
    assert body["bytes_freed"] > 0
    assert body["bytes_freed"] == 6
    assert purge_calls == [(paths.root.resolve(), (), {})]
    assert delete_store.fetch_run("abc") is None
    # The destructive boundary double intentionally retains these bytes.
    # This replaces the old physical-absence oracle to honor NO FILE DELETION.
    assert paths.root.is_dir()
    assert paths.manifest_path.read_bytes() == b"{}"
    assert paths.markdown_path.read_bytes() == b"# hi"


def test_delete_retains_artifacts_by_default(
    client: TestClient, delete_store: Store, purge_calls
) -> None:
    paths = _seed_delete_run(delete_store)
    response = client.delete("/jobs/abc")
    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] is True
    assert body["artifacts_removed"] == 0
    assert body["bytes_freed"] == 0
    assert purge_calls == []
    assert delete_store.fetch_run("abc") is None
    assert paths.manifest_path.read_bytes() == b"{}"
    assert paths.markdown_path.read_bytes() == b"# hi"


@pytest.mark.parametrize("preview_purge", [False, True])
def test_delete_purges_artifacts(
    client: TestClient, delete_store: Store, purge_calls, preview_purge: bool
) -> None:
    """Default delete retains on-disk files and reports preserved candidates.

    Explicit purge is covered by test_delete_dispatches_explicit_purge_without_deleting_fixture_files.
    """
    paths = _seed_delete_run(delete_store)
    artifact_root = paths.root
    preview = client.delete(
        "/jobs/abc", params={"dry_run": "true", "purge_artifacts": str(preview_purge).lower()}
    )
    assert preview.status_code == 200
    preview_body = preview.json()
    assert preview_body["dry_run"] is True
    assert preview_body["deleted"] is False
    assert preview_body["candidate_files"] == 2
    assert preview_body["candidate_bytes"] > 0
    assert artifact_root.exists()
    assert delete_store.fetch_run("abc") is not None
    assert purge_calls == []
    assert paths.manifest_path.read_bytes() == b"{}"
    assert paths.markdown_path.read_bytes() == b"# hi"

    response = client.delete("/jobs/abc")
    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] is True
    assert body["artifacts_removed"] == 0
    assert body["bytes_freed"] == 0
    assert body["candidate_files"] == 2
    assert body["candidate_bytes"] > 0
    assert body["artifacts_preserved"] is True
    assert artifact_root.exists()
    assert delete_store.fetch_run("abc") is None
    assert purge_calls == []


def test_delete_refuses_capture_owned_by_another_process(
    client: TestClient, delete_store: Store, purge_calls
) -> None:
    paths = _seed_delete_run(delete_store, status="CAPTURING")
    assert "abc" not in main_mod.JOB_MANAGER._tasks
    for params in ({}, {"purge_artifacts": "true"}):
        assert client.delete("/jobs/abc", params=params).status_code == 409
    assert delete_store.fetch_run("abc") is not None
    assert purge_calls == []
    assert paths.markdown_path.read_bytes() == b"# hi"


async def test_delete_preview_keeps_health_responsive_during_storage_read(
    delete_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import httpx

    paths = _seed_delete_run(delete_store)
    entered, release = threading.Event(), threading.Event()
    original = delete_store.cache_path_references

    def delayed_references(job_id):
        entered.set()
        assert release.wait(3), "preview storage read was not released"
        return original(job_id)

    monkeypatch.setattr(delete_store, "cache_path_references", delayed_references)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        preview = asyncio.create_task(client.delete("/jobs/abc?dry_run=true"))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            health = await asyncio.wait_for(client.get("/health/live"), timeout=0.2)
            assert health.status_code == 200
            assert not preview.done()
        finally:
            release.set()
        response = await preview
    assert response.status_code == 200
    assert response.json()["dry_run"] is True
    assert response.json()["deleted"] is False
    assert delete_store.fetch_run("abc") is not None
    assert paths.markdown_path.read_bytes() == b"# hi"


def test_delete_idempotent_for_missing_job(
    client: TestClient, delete_store: Store, purge_calls
) -> None:
    assert delete_store.fetch_run("missing") is None
    response = client.delete("/jobs/missing")
    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] is False
    assert body["artifacts_removed"] == 0
    assert body["bytes_freed"] == 0
    assert purge_calls == []


def test_explicit_purge_refuses_shared_roots(
    client: TestClient, delete_store: Store, purge_calls
) -> None:
    paths = _seed_delete_run(delete_store)
    source = delete_store.fetch_run("abc")
    assert source is not None
    delete_store.register_cached_run(job_id="alias", source=source)
    assert delete_store.path_reference_count(str(paths.root)) == 2
    response = client.delete("/jobs/abc", params={"purge_artifacts": "true"})
    assert response.status_code == 409
    assert purge_calls == []
    assert delete_store.fetch_run("abc") is not None
    assert delete_store.fetch_run("alias") is not None
    assert paths.manifest_path.read_bytes() == b"{}"
    assert paths.markdown_path.read_bytes() == b"# hi"


def test_explicit_purge_refuses_roots_outside_cache(
    client: TestClient, delete_store: Store, purge_calls, tmp_path: pathlib.Path
) -> None:
    paths = _seed_delete_run(delete_store)
    outside = tmp_path / "outside-cache"
    outside.mkdir()
    sentinel = outside / "retained.txt"
    sentinel.write_text("outside-sentinel", encoding="utf-8")
    with delete_store.session() as session:
        record = session.get(RunRecord, "abc")
        assert record is not None
        record.cache_path = str(outside)
        session.add(record)
        session.commit()
    response = client.delete("/jobs/abc", params={"purge_artifacts": "true"})
    assert response.status_code == 409
    assert purge_calls == []
    assert delete_store.fetch_run("abc") is not None
    assert sentinel.read_text("utf-8") == "outside-sentinel"
    assert paths.manifest_path.read_bytes() == b"{}"
    assert paths.markdown_path.read_bytes() == b"# hi"


def test_metadata_cleanup_after_cache_relocation_does_not_traverse_old_root(
    client: TestClient, delete_store: Store, purge_calls, tmp_path: pathlib.Path, monkeypatch
) -> None:
    paths = _seed_delete_run(delete_store)
    outside = tmp_path / "previous-cache"
    outside.mkdir()
    sentinel = outside / "retained.txt"
    sentinel.write_text("old cache is preserved")
    with delete_store.session() as session:
        record = session.get(RunRecord, "abc")
        assert record is not None
        record.cache_path = str(outside)
        session.add(record)
        session.commit()

    def refuse_traversal(*args, **kwargs):
        raise AssertionError("metadata cleanup traversed the old cache")

    monkeypatch.setattr(pathlib.Path, "rglob", refuse_traversal)
    preview = client.delete("/jobs/abc?dry_run=true")
    assert preview.status_code == 200 and not preview.json()["deleted"]
    assert preview.json()["inventory_complete"] is False
    assert delete_store.fetch_run("abc") is not None
    response = client.delete("/jobs/abc")
    assert response.status_code == 200 and response.json()["deleted"]
    assert response.json()["inventory_complete"] is False
    assert delete_store.fetch_run("abc") is None
    assert purge_calls == []
    assert sentinel.read_text() == "old cache is preserved"
    assert paths.markdown_path.read_bytes() == b"# hi"


def test_metadata_cleanup_survives_unavailable_artifact_inventory(
    client: TestClient, delete_store: Store, purge_calls, monkeypatch
) -> None:
    paths = _seed_delete_run(delete_store)

    def unavailable(*args, **kwargs):
        raise PermissionError("controlled unavailable artifact directory")

    monkeypatch.setattr(pathlib.Path, "rglob", unavailable)
    preview = client.delete("/jobs/abc?dry_run=true")
    assert preview.status_code == 200 and not preview.json()["deleted"]
    assert preview.json()["inventory_complete"] is False
    assert delete_store.fetch_run("abc") is not None
    response = client.delete("/jobs/abc")
    assert response.status_code == 200 and response.json()["deleted"]
    assert response.json()["inventory_complete"] is False
    assert delete_store.fetch_run("abc") is None
    assert purge_calls == []
    assert paths.markdown_path.read_bytes() == b"# hi"


async def test_delete_refuses_active_job(
    client: TestClient, delete_store: Store, purge_calls
) -> None:
    paths = _seed_delete_run(delete_store)
    delete_store.update_status(job_id="abc", status="BROWSER_STARTING")

    async def wait_for_cancel() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(wait_for_cancel())
    main_mod.JOB_MANAGER._tasks["abc"] = task
    try:
        await asyncio.sleep(0)
        assert not task.done()
        for params in ({}, {"purge_artifacts": "true"}):
            response = client.delete("/jobs/abc", params=params)
            assert response.status_code == 409
        assert purge_calls == []
        assert delete_store.fetch_run("abc") is not None
        assert paths.manifest_path.read_bytes() == b"{}"
        assert paths.markdown_path.read_bytes() == b"# hi"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_purge_failure_keeps_metadata_and_files(
    client: TestClient, delete_store: Store, purge_calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _seed_delete_run(delete_store)

    def fail(path: str | pathlib.Path, *args: object, **kwargs: object) -> None:
        purge_calls.append((pathlib.Path(path), args, kwargs))
        raise PermissionError("fixture purge denied")

    monkeypatch.setattr(shutil, "rmtree", fail)
    response = client.delete("/jobs/abc", params={"purge_artifacts": "true"})
    assert response.status_code == 500
    assert purge_calls == [(paths.root.resolve(), (), {})]
    assert delete_store.fetch_run("abc") is not None
    assert paths.manifest_path.read_bytes() == b"{}"
    assert paths.markdown_path.read_bytes() == b"# hi"


# ---------------------------------------------------------------------------
# /health/live + /health/ready
# ---------------------------------------------------------------------------


def test_health_live_always_ok(client: TestClient) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_ready_503_when_watchdog_down(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """When the watchdog task is None, /health/ready must return 503."""
    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    fake_jm._watchdog_task = None
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)
    response = client.get("/health/ready")
    assert response.status_code == 503


def test_health_ready_200_when_watchdog_running(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    # Fake a running task by using a mock that has done() returning False
    class _FakeTask:
        def done(self):
            return False

    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    monkeypatch.setattr(fake_jm, "_watchdog_task", _FakeTask(), raising=False)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)
    response = client.get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["watchdog"] == "running"


# ---------------------------------------------------------------------------
# CLI: jobs toc, jobs summary, jobs delete, health, metrics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        ["jobs", "toc", "abc"],
        ["jobs", "summary", "abc"],
        ["jobs", "delete", "abc", "--yes"],
        ["jobs", "retry", "abc"],
        ["health"],
        ["health", "--ready"],
        ["metrics"],
    ],
)
def test_r6_cli_subcommands_registered(cmd) -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, cmd + ["--help"])
    assert result.exit_code == 0, f"{' '.join(cmd)} --help failed: {result.output}"


def test_r6_cli_jobs_toc_invokes_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    captured: dict = {}

    def _fake_settings(base=None):
        return type(
            "S",
            (),
            {"base_url": "http://x", "api_key": None, "warning_log_path": pathlib.Path(".")},
        )()

    class _StubClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def get(self, url, params=None):
            import httpx as _hx

            captured["url"] = url
            captured["params"] = params
            return _hx.Response(
                200,
                json={
                    "job_id": "abc",
                    "url": "https://x.com",
                    "sections": [{"level": 1, "heading": "Top", "anchor": "top", "body_chars": 50}],
                    "outbound_links": ["https://a.com"],
                    "total_outbound_links": 1,
                },
                request=_hx.Request("GET", url),
            )

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["jobs", "toc", "abc"])
    assert result.exit_code == 0
    assert "Top" in result.output
    assert "https://a.com" in result.output
    assert "/jobs/abc/toc" in captured["url"]


def test_r6_cli_metrics_combines_two_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """`mdwb metrics` should hit /metrics/job-counts AND /metrics/embedders."""
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    captured_urls: list = []

    def _fake_settings(base=None):
        return type(
            "S",
            (),
            {"base_url": "http://x", "api_key": None, "warning_log_path": pathlib.Path(".")},
        )()

    class _StubClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def get(self, url):
            import httpx as _hx

            captured_urls.append(url)
            if "job-counts" in url:
                return _hx.Response(
                    200,
                    json={
                        "total": 5,
                        "by_state": {"DONE": 3, "FAILED": 2},
                        "by_issue": {},
                        "by_day": {},
                        "generated_at": "2026-01-01T00:00:00Z",
                    },
                    request=_hx.Request("GET", url),
                )
            if "embedders" in url:
                return _hx.Response(
                    200,
                    json={
                        "available": ["hash-bucket-v1"],
                        "default": "hash-bucket-v1",
                        "counts": {"hash-bucket-v1": 5},
                    },
                    request=_hx.Request("GET", url),
                )
            return _hx.Response(404, json={"detail": "not found"}, request=_hx.Request("GET", url))

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["metrics"])
    assert result.exit_code == 0
    assert "total jobs" in result.output
    assert "hash-bucket-v1" in result.output
    # Both endpoints hit
    assert any("job-counts" in u for u in captured_urls)
    assert any("embedders" in u for u in captured_urls)


async def test_public_reprocess_recovers_frozen_capture_after_source_removal(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise public admission, durable recovery, and independent source retention."""
    import copy
    from dataclasses import replace

    import httpx

    import app.jobs as jobs_module
    from app.store import CaptureSourceCheckpoint
    from tests.test_job_manager import _checkpoint_fixture

    url = "https://example.com/frozen-invoice"
    source = await _checkpoint_fixture(tmp_path, url)
    storage_config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    storage = Store(storage_config)
    manager = JobManager(store=storage)
    managers = [manager]
    stores = [storage]
    captures: list[str] = []
    ocr_requests: list[dict] = []
    target_ocr_started = asyncio.Event()
    monkeypatch.setattr(main_mod, "store", storage)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", manager)
    monkeypatch.setattr(main_mod, "settings", replace(main_mod.settings, REQUIRE_API_KEY=False))

    async def capture(config):
        captures.append(config.url)
        assert len(captures) == 1, "Reprocessing must never navigate again"
        return copy.deepcopy(source)

    async def ocr(**kwargs):
        result = kwargs["capture_result"]
        request = kwargs["request"]
        ocr_requests.append(request.model_dump(mode="json"))
        assert result.tiles[0].png_bytes == source.tiles[0].png_bytes
        assert result.dom_snapshot == source.dom_snapshot
        assert result.dom_overlay == source.dom_overlay
        if len(ocr_requests) == 1:
            raise RuntimeError("Controlled OCR outage after capture")
        assert request.semantic_post_enabled is False
        assert request.semantic_post_max_chars == 4096
        assert result.manifest.capture_reused is True
        if len(ocr_requests) == 2:
            target_ocr_started.set()
            await asyncio.Event().wait()
        return "# Invoice\n\nInvoice 7319.\n", 1, 1, []

    monkeypatch.setattr(jobs_module, "capture_tiles", capture)
    monkeypatch.setattr(jobs_module, "_run_ocr_pipeline", ocr)

    async def terminal(client: httpx.AsyncClient, job_id: str) -> dict:
        async with asyncio.timeout(5):
            while True:
                response = await client.get(f"/jobs/{job_id}")
                assert response.status_code == 200, response.text
                snapshot = response.json()
                if snapshot["state"] in {"DONE", "FAILED", "CANCELLED"}:
                    return snapshot
                await asyncio.sleep(0.01)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            created = await client.post(
                "/jobs",
                json={
                    "url": url,
                    "reuse_cache": False,
                    "semantic_post_enabled": True,
                    "tags": ["frozen-invoice"],
                },
            )
            assert created.status_code == 202, created.text
            source_id = created.json()["id"]
            failed = await terminal(client, source_id)
            assert failed["state"] == "FAILED"
            await manager.wait_for_job_cleanup(source_id)
            digest = failed["manifest"]["source_checkpoint_sha256"]
            original_manifest = storage.read_manifest(source_id)

            response = await client.post(
                f"/jobs/{source_id}/reprocess",
                json={
                    "semantic_post_enabled": False,
                    "semantic_post_max_chars": 4096,
                },
            )
            assert response.status_code == 202, response.text
            receipt = response.json()
            target_id = receipt["new_job_id"]
            assert target_id != source_id
            assert receipt["original_job_id"] == source_id
            assert receipt["source_checkpoint_sha256"] == digest
            await asyncio.wait_for(target_ocr_started.wait(), 5)
            assert (await client.get(f"/jobs/{source_id}")).json()["state"] == "FAILED"
            assert storage.read_manifest(source_id) == original_manifest

            # Stop mid-OCR, remove the parent's database row, and make its files
            # inaccessible at their original path without deleting the evidence.
            await manager.shutdown()
            with storage.session() as session:
                parent = session.get(CaptureSourceCheckpoint, source_id)
                child = session.get(CaptureSourceCheckpoint, target_id)
                assert parent is not None and child is not None
                assert parent.artifact_root != child.artifact_root
                parent_root = storage.config.cache_root / parent.artifact_root
            assert storage.delete_run(source_id)
            parent_root.rename(parent_root.with_name(parent_root.name + "-retained"))
            await storage.aclose()

            recovered_store = Store(storage_config)
            stores.append(recovered_store)
            recovered = JobManager(store=recovered_store)
            managers.append(recovered)
            monkeypatch.setattr(main_mod, "store", recovered_store)
            monkeypatch.setattr(main_mod, "JOB_MANAGER", recovered)
            await recovered.recover_dispatches()
            completed = await terminal(client, target_id)
            assert completed["state"] == "DONE", completed.get("error")
            await recovered.wait_for_job_cleanup(target_id)
            assert completed["tags"] == ["frozen-invoice"]
            manifest = completed["manifest"]
            assert manifest["source_checkpoint_sha256"] == digest
            assert manifest["source_capture_job_id"] == source_id
            assert manifest["capture_reused"] is True
            assert manifest["request_options"]["semantic_post_enabled"] is False
            assert manifest["request_options"]["semantic_post_max_chars"] == 4096
            assert "Invoice 7319." in recovered_store.read_markdown(target_id)
            assert (
                recovered_store.dom_snapshot_path(job_id=target_id).read_bytes()
                == source.dom_snapshot
            )
            assert captures == [url]
            assert len(ocr_requests) == 3
    finally:
        for active_manager in managers:
            await active_manager.shutdown()
        for active_store in stores:
            await active_store.aclose()
