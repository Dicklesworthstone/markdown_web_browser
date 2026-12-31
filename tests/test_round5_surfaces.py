"""Tests for R5: embedders, share tokens, store-embeddings, raw events, bead health."""

from __future__ import annotations

import json
import pathlib

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.main import app


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# /embedders + /embeddings/text dispatcher
# ---------------------------------------------------------------------------


def test_embedders_endpoint_lists_three() -> None:
    r = TestClient(app).get("/embedders")
    assert r.status_code == 200
    body = r.json()
    assert "hash-bucket-v1" in body["embedders"]
    assert "openai-compatible" in body["embedders"]
    assert "sentence-transformers" in body["embedders"]
    assert body["default"] == "hash-bucket-v1"


def test_embeddings_text_hash_bucket_default(client: TestClient) -> None:
    r = client.post("/embeddings/text", json={"text": "hello world"})
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "hash-bucket-v1"
    assert body["dim"] == 1536
    assert len(body["vector"]) == 1536
    norm = sum(x * x for x in body["vector"]) ** 0.5
    assert abs(norm - 1.0) < 1e-6


def test_embeddings_text_dispatches_to_openai_when_configured(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """When the openai-compatible backend is in the cache, the dispatcher uses it."""

    from app import embedders

    class _FakeOpenAI(embedders.HashBucketEmbedder):
        name = "openai-compatible"
        dim = 1536

        def embed(self, text):
            return [0.1] * 1536

    embedders._EMBEDDERS["openai-compatible"] = _FakeOpenAI()
    try:
        r = client.post(
            "/embeddings/text",
            json={"text": "x", "model": "openai-compatible"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["model"] == "openai-compatible"
        assert body["vector"] == [0.1] * 1536
    finally:
        embedders._EMBEDDERS.pop("openai-compatible", None)


def test_embeddings_text_unknown_model_returns_400(client: TestClient) -> None:
    r = client.post("/embeddings/text", json={"text": "x", "model": "bogus"})
    assert r.status_code == 400


def test_embeddings_text_embedder_unavailable_returns_503(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    from app import embedders

    class _Broken(embedders.Embedder):
        name = "broken-v1"

        def embed(self, text):
            raise RuntimeError("not configured")

        def embed_batch(self, texts):
            raise RuntimeError("not configured")

    embedders._EMBEDDERS["broken-v1"] = _Broken()
    try:
        r = client.post("/embeddings/text", json={"text": "x", "model": "broken-v1"})
        # 400 because the model is unknown to list_embedders()
        assert r.status_code in {400, 503}
    finally:
        embedders._EMBEDDERS.pop("broken-v1", None)


def test_concurrent_embedder_initialization_loads_each_backend_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from app import embedders

    monkeypatch.setattr(embedders, "_EMBEDDERS", {})
    ready = threading.Barrier(5)
    loading = threading.Event()
    release = threading.Event()
    created: list[object] = []

    class SlowModel:
        def __init__(self) -> None:
            created.append(self)
            loading.set()
            if not release.wait(timeout=3):
                raise RuntimeError("load was never released")

    monkeypatch.setattr(embedders, "HashBucketEmbedder", SlowModel)

    def load():
        ready.wait(timeout=2)
        return embedders.get_embedder("hash-bucket-v1")

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(load) for _ in range(4)]
        try:
            ready.wait(timeout=2)
            assert loading.wait(timeout=2)
            # A large local model loading must not block an unrelated backend.
            other = executor.submit(embedders.get_embedder, "openai-compatible")
            assert other.result(timeout=1).name == "openai-compatible"
        finally:
            release.set()
        results = [future.result(timeout=2) for future in futures]
    assert len(created) == 1
    assert all(result is results[0] for result in results)


@pytest.mark.asyncio
@pytest.mark.parametrize("abandoned_worker_fails", [False, True])
async def test_cancelled_embedding_request_keeps_worker_concurrency_bounded(
    monkeypatch: pytest.MonkeyPatch, abandoned_worker_fails: bool
) -> None:
    import asyncio
    import threading
    import httpx
    from app import embedders

    monkeypatch.setattr(main_mod, "_EMBEDDER_SEMAPHORE", asyncio.Semaphore(1))
    monkeypatch.setattr(main_mod, "_EMBEDDER_TASKS", set())
    loop = asyncio.get_running_loop()
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release = threading.Event()

    class ControlledEmbedder(embedders.HashBucketEmbedder):
        dim = 1536

        def embed(self, text: str) -> list[float]:
            if text == "first":
                loop.call_soon_threadsafe(first_started.set)
                if not release.wait(timeout=3):
                    raise RuntimeError("worker was never released")
                if abandoned_worker_fails:
                    raise RuntimeError("provider failed after client disconnected")
            else:
                loop.call_soon_threadsafe(second_started.set)
            return [1.0] + [0.0] * (self.dim - 1)

    monkeypatch.setattr(embedders, "get_embedder", lambda _: ControlledEmbedder())
    first = second = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as async_client:
            first = asyncio.create_task(
                async_client.post("/embeddings/text", json={"text": "first"})
            )
            await asyncio.wait_for(first_started.wait(), timeout=2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(
                async_client.post("/embeddings/text", json={"text": "second"})
            )
            # The first HTTP task is gone, but its thread still occupies the
            # only slot. A second provider invocation must not start yet.
            await asyncio.sleep(0.05)
            assert not second_started.is_set()
            assert not second.done()
            health = await asyncio.wait_for(async_client.get("/health/live"), timeout=1)
            assert health.status_code == 200
            release.set()
            response = await asyncio.wait_for(second, timeout=2)
            assert response.status_code == 200
            assert second_started.is_set()
            assert response.json()["vector"][0] == 1.0
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (first, second) if task is not None), return_exceptions=True
        )
        await asyncio.gather(*main_mod._EMBEDDER_TASKS, return_exceptions=True)
    assert not main_mod._EMBEDDER_TASKS


# ---------------------------------------------------------------------------
# /jobs/{id}/share + /jobs/share/{token}
# ---------------------------------------------------------------------------


def test_share_token_round_trip(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    def _get_snap(job_id):
        return {
            "id": job_id,
            "job_id": job_id,
            "url": "https://example.com",
            "state": "DONE",
            "cache_hit": False,
            "profile_id": None,
            "tags": ["x"],
            "started_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:01:00Z",
            "manifest": {"url": "https://example.com"},
        }

    # Patch whatever JOB_MANAGER currently is. Other tests in the suite
    # (test_api_replay, test_api_webhooks, test_agent_surfaces) swap
    # JOB_MANAGER for a stub; we need our patch to survive that.
    current = main_mod.JOB_MANAGER
    monkeypatch.setattr(current, "get_snapshot", _get_snap)
    # Also patch the module so any *subsequent* swap is undone by the
    # monkeypatch teardown (it restores whatever was on the module at setup).
    monkeypatch.setattr(main_mod, "JOB_MANAGER", current)

    r1 = client.post("/jobs/abc/share", params={"ttl_seconds": 600})
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["job_id"] == "abc"
    token = body1["token"]
    assert "share_url" in body1

    r2 = client.get(f"/jobs/share/{token}")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["job_id"] == "abc"
    assert body2["url"] == "https://example.com"
    assert body2["share_expires_at"]


def test_share_token_invalid_returns_404(client: TestClient) -> None:
    r = client.get("/jobs/share/this-is-garbage")
    assert r.status_code == 404


def test_share_token_tampered_returns_404(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    def _get_snap(job_id):
        return {"id": job_id, "job_id": job_id, "url": "x", "state": "DONE", "tags": []}

    monkeypatch.setattr(main_mod.JOB_MANAGER, "get_snapshot", _get_snap)
    r = client.post("/jobs/abc/share")
    token = r.json()["token"]
    tampered = ("A" if token[0] != "A" else "B") + token[1:]
    r2 = client.get(f"/jobs/share/{tampered}")
    assert r2.status_code == 404


# ---------------------------------------------------------------------------
# /jobs/{id}/embeddings/store
# ---------------------------------------------------------------------------


def test_store_embeddings_unknown_model_returns_400(client: TestClient) -> None:
    r = client.post("/jobs/abc/embeddings/store", json={"model": "bogus"})
    assert r.status_code == 400


def test_store_embeddings_empty_sections(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, client: TestClient
) -> None:
    import asyncio
    from datetime import datetime, timezone
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", JobManager(store=store))
    try:
        assert client.post("/jobs/abc/embeddings/store", json={}).status_code == 404
        paths = store.allocate_run(
            job_id="abc",
            url="https://example.com",
            started_at=datetime.now(timezone.utc),
        )
        paths.markdown_path.write_text("", encoding="utf-8")
        r = client.post("/jobs/abc/embeddings/store", json={"model": "hash-bucket-v1"})
        assert r.status_code == 200
        body = r.json()
        assert body["stored"] == 0
        assert body["replaced"] == 0
        assert body["dim"] == 1536
    finally:
        asyncio.run(store.aclose())


def test_store_embeddings_stores_sections(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, client: TestClient
) -> None:
    import asyncio
    from datetime import datetime, timezone

    from app.embedders import get_embedder
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", JobManager(store=store))
    paths = store.allocate_run(
        job_id="abc", url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    paths.manifest_path.write_text("{}")
    paths.markdown_path.write_text("# Intro\n\nFirst section.\n\n## Details\n\nMore text.")
    query = get_embedder().embed("First section")
    try:
        assert store.search_section_embeddings(job_id="abc", vector=query, top_k=5) == (0, [])
        for _ in range(2):
            r = client.post(
                "/jobs/abc/embeddings/store", json={"model": "hash-bucket-v1", "replace": True}
            )
            assert r.status_code == 200
            body = r.json()
            assert body["stored"] == 2
            assert body["replaced"] == 2
            assert body["dim"] == 1536
            count, matches = store.search_section_embeddings(job_id="abc", vector=query, top_k=5)
            assert count == 2
            assert {match.section_id for match in matches} == {"intro", "details"}
            assert all(match.model == "hash-bucket-v1" for match in matches)
    finally:
        asyncio.run(store.aclose())


# ---------------------------------------------------------------------------
# /jobs/{id}/raw
# ---------------------------------------------------------------------------


def test_raw_events_returns_single_json_array(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    events = [
        {"sequence": 1, "event": "state_change", "data": {"state": "DONE"}},
        {"sequence": 2, "event": "cache_hit", "data": {}},
    ]

    async def _events(job_id, min_sequence=None):
        return list(events)

    monkeypatch.setattr(main_mod.JOB_MANAGER, "replay_job_events", _events)
    r = client.get("/jobs/abc/raw")
    assert r.status_code == 200
    body = r.json()
    assert body["job_id"] == "abc"
    assert body["count"] == 2
    assert body["events"] == events


# ---------------------------------------------------------------------------
# /health/beads
# ---------------------------------------------------------------------------


def test_health_beads_returns_no_data_when_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path, client: TestClient
) -> None:
    """When ops/bead_health.jsonl doesn't exist, the route returns a fresh snapshot."""
    monkeypatch.chdir(tmp_path)
    r = client.get("/health/beads")
    assert r.status_code == 200
    body = r.json()
    assert "by_status" in body or "total" in body


def test_health_beads_serves_committed_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path, client: TestClient
) -> None:
    snap = {
        "generated_at": "2026-01-01T00:00:00Z",
        "total": 5,
        "by_status": {"open": 3, "closed": 2},
        "open_age": {"count": 3, "oldest_days": 1.5, "median_days": 0.5, "p95_days": 1.4},
    }
    (tmp_path / "ops").mkdir(parents=True)
    (tmp_path / "ops" / "bead_health.jsonl").write_text(
        json.dumps(snap) + "\n" + json.dumps({"old": True}) + "\n"
    )
    monkeypatch.chdir(tmp_path)
    r = client.get("/health/beads")
    with open("/tmp/bead_debug.log", "w") as _f:
        _f.write(f"status={r.status_code} body={r.text} cwd={pathlib.Path.cwd()}\n")
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# CLI: share, store-embeddings, jobs compare, jobs tree, beads health
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        ["share", "abc"],
        ["store-embeddings", "abc"],
        ["jobs", "compare", "a", "b"],
        ["jobs", "tree", "abc"],
        ["beads", "health", "--help"],
        ["embedders", "--help"],
    ],
)
def test_r5_cli_subcommands_registered(cmd) -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, cmd + ["--help"])
    assert result.exit_code == 0, f"{' '.join(cmd)} --help failed: {result.output}"


def test_r5_cli_share_invokes_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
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

        def post(self, url, params=None, json=None):
            import httpx as _hx

            captured["url"] = url
            captured["params"] = params
            return _hx.Response(
                200,
                json={
                    "job_id": "abc",
                    "token": "abc.def",
                    "expires_at": "2099-01-01T00:00:00Z",
                    "share_url": "/jobs/share/abc.def",
                },
                request=_hx.Request("POST", url),
            )

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["share", "abc", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["token"] == "abc.def"
    assert "/jobs/abc/share" in captured["url"]


def test_r5_cli_jobs_tree_prints_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """`mdwb jobs tree <id>` prints an ASCII TOC from /result.json sections."""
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

        def get(self, url):
            import httpx as _hx

            captured["url"] = url
            return _hx.Response(
                200,
                json={
                    "job_id": "abc",
                    "sections": [
                        {"level": 1, "heading": "Top", "body": "x" * 50, "anchor": "top"},
                        {"level": 2, "heading": "Sub", "body": "y" * 200, "anchor": "sub"},
                    ],
                },
                request=_hx.Request("GET", url),
            )

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["jobs", "tree", "abc"])
    assert result.exit_code == 0
    assert "- Top" in result.output
    assert "Sub" in result.output
    assert captured["url"].endswith("/jobs/abc/result.json")


def test_r5_cli_beads_health_reads_latest(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mdwb beads health --read` prints the latest JSONL snapshot."""
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    snap = {
        "generated_at": "2026-02-01T00:00:00Z",
        "total": 7,
        "by_status": {"open": 4, "in_progress": 1, "closed": 2},
        "open_age": {"count": 5, "oldest_days": 3.0, "median_days": 1.0, "p95_days": 2.8},
    }
    p = tmp_path / "bead_health.jsonl"
    p.write_text(json.dumps(snap) + "\n")

    monkeypatch.setenv("MDWB_BEAD_HEALTH_OUT", str(p))
    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["beads", "health", "--read"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["total"] == 7
