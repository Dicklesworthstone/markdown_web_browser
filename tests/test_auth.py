"""Real SQLite/API admission and controlled browser/network boundary tests.

No OCR or production-network qualification is claimed by these fixtures.
"""

from __future__ import annotations

import asyncio
import hashlib
import base64
import re
import socket
import secrets
import time
from contextlib import asynccontextmanager, suppress
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, AsyncGenerator

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app import main
from app.auth import (
    APIKey,
    AUTH_CONTEXT,
    AuthContext,
    authenticate,
    claim_resource,
    cli_generate_key,
    create_api_key,
    owns_resource,
    revoke_api_key,
    verify_api_key,
)
from app.capture import _profile_storage_state_path
from app.jobs import JobManager
from app.rate_limit import consume_shared
from app.schemas import BatchJobRequest, CrawlRequest, JobCreateRequest
from app.store import StorageConfig, Store
from app.egress import (
    EgressDenied,
    EgressProxy,
    NetworkPolicy,
    network_policy,
    validate_network_url,
)


@pytest.fixture
def secured_api(tmp_path, monkeypatch):
    from app.crawler import CrawlOrchestrator

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    settings = replace(
        main.settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-Research-Key",
        webhook_secret=secrets.token_urlsafe(32),
        storage=replace(main.settings.storage, profiles_root=tmp_path / "profiles"),
        telemetry=replace(main.settings.telemetry, prometheus_port=0),
    )
    manager = JobManager(store=store)

    async def wait_for_cancel(**kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(manager, "_run_job", wait_for_cancel)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "_crawler", CrawlOrchestrator(job_manager=manager))
    monkeypatch.setattr(main, "settings", settings)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
        admin, _ = create_api_key(session, "Ops", is_admin=True, rate_limit=1000)
    with TestClient(main.app) as client:
        yield client, store, manager, settings, alice, bob, admin
    store.engine.dispose()


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/jobs", None),
        ("POST", "/jobs", {"url": "https://example.com"}),
        ("POST", "/jobs/crawl", {"url": "https://example.com"}),
        ("GET", "/jobs/private/artifacts", None),
        ("GET", "/jobs/private/result.md", None),
        ("POST", "/jobs/private/embeddings/store", {}),
        ("POST", "/jobs/private/webhooks", {}),
        ("GET", "/admin/stats", None),
        ("GET", "/metrics", None),
        ("GET", "/profiles", None),
        ("GET", "/profiles/research", None),
        ("PUT", "/profiles/research", {"storage_state": {"cookies": [], "origins": []}}),
        ("POST", "/replay", {"manifest": {}}),
    ],
)
def test_missing_key_fails_before_admission(secured_api, method, path, body):
    client, store, manager, *_ = secured_api
    for headers in ({}, {"X-Research-Key": "mdwb_" + "z" * 32}):
        response = client.request(method, path, json=body, headers=headers)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "ApiKey"
    assert manager._snapshots == {}
    assert store.list_runs()[1] == 0
    with store.session() as session:
        assert all(key.last_used_at is None for key in session.exec(select(APIKey)))


def test_key_roundtrip_revocation_and_admin_boundary(secured_api):
    client, store, _, settings, alice, _, admin = secured_api
    assert client.get("/jobs", headers={settings.API_KEY_HEADER: alice}).status_code == 200
    assert client.get("/jobs", headers={"Authorization": f"Bearer {alice}"}).status_code == 200
    assert client.get("/admin/stats", headers={settings.API_KEY_HEADER: alice}).status_code == 403
    assert client.get("/admin/stats", headers={settings.API_KEY_HEADER: admin}).status_code == 200
    with store.session() as session:
        record = verify_api_key(session, alice)
        assert record is not None and record.id is not None
        assert record.key_hash == hashlib.sha256(alice.encode()).hexdigest()
        assert alice not in record.model_dump_json()
        assert revoke_api_key(session, record.id)
        assert verify_api_key(session, alice) is None
    response = client.post(
        "/jobs", json={"url": "https://example.com"}, headers={settings.API_KEY_HEADER: alice}
    )
    assert response.status_code == 401
    assert alice not in response.text


def test_documented_key_command_creates_a_usable_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RUNS_DB_PATH", str(tmp_path / "runs.db"))
    monkeypatch.setenv("CACHE_ROOT", str(tmp_path / "cache"))
    cli_generate_key("research", owner="research-team")
    keys = re.findall(r"^  (mdwb_[0-9a-f]{32})$", capsys.readouterr().out, re.M)
    assert len(keys) == 1
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    context = authenticate(keys[0], store, replace(main.settings, REQUIRE_API_KEY=True))
    assert context.owner_key == "owner:research-team" and not context.is_admin


def _login_state(secret="private-session-cookie"):
    return {
        "cookies": [
            {
                "name": "session",
                "value": secret,
                "domain": "example.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [
            {"origin": "https://example.com", "localStorage": [{"name": "token", "value": secret}]}
        ],
    }


def test_profile_api_metadata_is_private_and_owner_scoped(secured_api):
    client, _, _, settings, alice, bob, admin = secured_api
    headers = {settings.API_KEY_HEADER: alice}
    body = {"storage_state": _login_state()}
    created = client.put("/profiles/research", json=body, headers=headers)
    assert created.status_code == 200, created.text
    metadata = created.json()
    assert set(metadata) == {"id", "revision", "updated_at", "cookie_count", "origin_count"}
    assert metadata["id"] == "research"
    assert metadata["cookie_count"] == metadata["origin_count"] == 1
    assert "private-session-cookie" not in created.text
    assert created.headers["cache-control"] == "private, no-store"
    listed = client.get("/profiles", headers=headers)
    assert listed.json() == {"profiles": [metadata]}
    assert listed.headers["cache-control"] == "private, no-store"
    assert client.get("/profiles/research", headers=headers).json() == metadata
    for other in (bob, admin):
        other_headers = {settings.API_KEY_HEADER: other}
        assert client.get("/profiles", headers=other_headers).json() == {"profiles": []}
        assert client.get("/profiles/research", headers=other_headers).status_code == 404
    bob_created = client.put(
        "/profiles/research",
        json={"storage_state": _login_state("bob-session")},
        headers={settings.API_KEY_HEADER: bob},
    )
    assert bob_created.status_code == 200
    assert bob_created.json()["revision"] != metadata["revision"]
    assert client.get("/profiles/research", headers=headers).json() == metadata
    files = list(settings.storage.profiles_root.glob("*/research/storage_state.json"))
    assert len(files) == 2 and all(file.stat().st_mode & 0o777 == 0o600 for file in files)


def test_profile_api_replacement_requires_the_current_revision(secured_api):
    client, _, _, settings, alice, *_ = secured_api
    headers = {settings.API_KEY_HEADER: alice}
    first = client.put(
        "/profiles/default", json={"storage_state": _login_state()}, headers=headers
    ).json()
    body = {"storage_state": _login_state("renewed-private-session")}
    assert client.put("/profiles/default", json=body, headers=headers).status_code == 409
    body["expected_revision"] = first["revision"]
    updated = client.put("/profiles/default", json=body, headers=headers)
    assert updated.status_code == 200
    assert updated.json()["revision"] != first["revision"]
    assert client.put("/profiles/default", json=body, headers=headers).status_code == 409
    assert client.get("/profiles/default", headers=headers).json() == updated.json()


@pytest.mark.parametrize(
    "payload",
    [
        {"storage_state": {"cookies": "private-input-secret", "origins": []}},
        {"storage_state": _login_state(), "expected_revision": "private-input-secret"},
        {"storage_state": _login_state(), "extra": "private-input-secret"},
        {"storage_state": "private-input-secret"},
    ],
)
def test_profile_api_validation_never_echoes_credentials(secured_api, payload):
    client, _, _, settings, alice, *_ = secured_api
    response = client.put(
        "/profiles/research", json=payload, headers={settings.API_KEY_HEADER: alice}
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_state"
    assert "private-input-secret" not in response.text
    assert "private-session-cookie" not in response.text
    assert not list(settings.storage.profiles_root.glob("*/research/storage_state.json"))


def test_profile_api_bounds_streamed_imports_and_malformed_json(secured_api):
    client, _, _, settings, alice, *_ = secured_api
    headers = {settings.API_KEY_HEADER: alice, "Content-Type": "application/json"}
    malformed = client.put(
        "/profiles/research", content=b'{"private-input-secret":', headers=headers
    )
    assert malformed.status_code == 422 and "private-input-secret" not in malformed.text
    chunks = (b"x" * (1024 * 1024) for _ in range(3))
    oversized = client.put("/profiles/research", content=chunks, headers=headers)
    assert oversized.status_code == 413
    wrong_type = client.put(
        "/profiles/research", content=b"{}", headers={settings.API_KEY_HEADER: alice}
    )
    assert wrong_type.status_code == 415
    assert not list(settings.storage.profiles_root.glob("*/research/storage_state.json"))


def test_valid_job_admission_and_owner_isolation(secured_api):
    client, store, manager, settings, alice, bob, _ = secured_api
    headers = {settings.API_KEY_HEADER: alice}
    response = client.post(
        "/jobs", json={"url": "https://example.com", "profile_id": "research"}, headers=headers
    )
    assert response.status_code == 202
    job_id = response.json()["id"]
    assert job_id in manager._snapshots
    token = AUTH_CONTEXT.set(authenticate(alice, store, settings))
    try:
        # Admission already persists the run and its tenant before returning.
        record = store.fetch_run(job_id)
        assert record is not None and record.owner_key == "owner:alice"
        assert record.profile_id == "research"
        paths = store._paths_for_job(job_id)
        paths.ensure_directories()
        paths.markdown_path.write_text("# Alice private result", encoding="utf-8")
        paths.dom_snapshot_path.write_text("<script>window.marker=1</script>", encoding="utf-8")
    finally:
        AUTH_CONTEXT.reset(token)
    assert client.get(f"/jobs/{job_id}/result.md", headers=headers).text == "# Alice private result"
    artifact = client.get(f"/jobs/{job_id}/artifact/artifact/dom.html", headers=headers)
    assert artifact.status_code == 200
    assert "sandbox" in artifact.headers["content-security-policy"]
    assert [row["id"] for row in client.get("/jobs", headers=headers).json()["items"]] == [job_id]
    bob_headers = {settings.API_KEY_HEADER: bob}
    assert client.get("/jobs", headers=bob_headers).json()["total"] == 0
    for suffix in ("", "/result.md", "/manifest.json", "/artifacts", "/stream", "/webhooks"):
        assert client.get(f"/jobs/{job_id}{suffix}", headers=bob_headers).status_code == 404
    assert client.post(f"/jobs/{job_id}/cancel", headers=bob_headers).status_code == 404
    assert (
        client.post("/jobs/search", headers=bob_headers, json={"query": "Alice"}).json()["matches"]
        == []
    )
    assert client.post(f"/jobs/{job_id}/cancel", headers=headers).status_code == 200


def test_cold_webhook_registration_preserves_owner_boundary(secured_api):
    client, store, manager, settings, alice, bob, _ = secured_api
    job_id = "cold-webhook-job"
    token = AUTH_CONTEXT.set(authenticate(alice, store, settings))
    try:
        store.allocate_run(
            job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
        )
        claim_resource(store, f"job:{job_id}")
    finally:
        AUTH_CONTEXT.reset(token)
    assert manager._snapshots == {}

    response = client.post(
        f"/jobs/{job_id}/webhooks",
        headers={settings.API_KEY_HEADER: alice},
        json={"url": "https://example.com/callback", "events": ["DONE"]},
    )
    assert response.status_code == 202
    assert manager._snapshots == {}
    assert len(store.list_webhooks(job_id)) == 1
    assert (
        client.get(f"/jobs/{job_id}/webhooks", headers={settings.API_KEY_HEADER: alice}).status_code
        == 200
    )
    assert (
        client.post(
            f"/jobs/{job_id}/webhooks",
            headers={settings.API_KEY_HEADER: bob},
            json={"url": "https://example.com/foreign"},
        ).status_code
        == 404
    )
    # Direct manager access must enforce the same cold-registration boundary.
    token = AUTH_CONTEXT.set(authenticate(bob, store, settings))
    try:
        with pytest.raises(KeyError):
            manager.register_webhook(job_id, url="https://example.com/foreign")
    finally:
        AUTH_CONTEXT.reset(token)
    assert len(store.list_webhooks(job_id)) == 1


def test_webhook_delivery_receipts_are_owner_scoped_paginated_and_redacted(
    secured_api, monkeypatch
):
    import app.store as store_module

    client, store, _, settings, alice, bob, _ = secured_api
    job_id = "private-callback-receipts"
    # Refused obligations remain inspectable without admitting network work.
    monkeypatch.setattr(store_module, "WEBHOOK_BACKLOG_LIMIT", 0)
    token = AUTH_CONTEXT.set(authenticate(alice, store, settings))
    try:
        store.allocate_run(
            job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
        )
        claim_resource(store, f"job:{job_id}")
        for index in range(3):
            store.register_webhook(
                job_id=job_id,
                url=f"https://example.com/private-hook/{index}?token=sensitive",
                events=["DONE"],
            )
        store.append_job_event(
            job_id=job_id,
            owner="owner:alice",
            entry={
                "event": "snapshot",
                "timestamp": "2026-12-02T00:00:00Z",
                "snapshot": {"state": "DONE", "private": "private-marker"},
            },
        )
    finally:
        AUTH_CONTEXT.reset(token)

    path = f"/jobs/{job_id}/webhooks/deliveries"
    headers = {settings.API_KEY_HEADER: alice}
    first = client.get(path, headers=headers, params={"limit": 1}).json()
    second = client.get(path, headers=headers, params={"limit": 1, "offset": 1}).json()
    assert first["total"] == second["total"] == 3
    assert first["limit"] == second["limit"] == 1 and second["offset"] == 1
    assert len(first["deliveries"]) == len(second["deliveries"]) == 1
    row = first["deliveries"][0]
    assert row["id"] != second["deliveries"][0]["id"]
    assert row["status"] == "failed" and row["last_error"] == "backlog_full"
    assert row["attempts"] == 0 and row["finished_at"] is not None
    assert {"url", "owner_key", "lease_token", "claimed_slot", "snapshot"}.isdisjoint(row)
    assert "sensitive" not in str(first) and "private-marker" not in str(first)
    assert client.get(path, headers={settings.API_KEY_HEADER: bob}).status_code == 404
    assert client.get(path, headers=headers, params={"limit": 0}).status_code == 422
    assert client.get(path, headers=headers, params={"offset": -1}).status_code == 422
    token = AUTH_CONTEXT.set(authenticate(bob, store, settings))
    try:
        with pytest.raises(KeyError):
            store.list_webhook_deliveries(job_id)
    finally:
        AUTH_CONTEXT.reset(token)


def test_browser_cookie_custom_header_csrf_and_revocation(secured_api):
    client, store, _, settings, alice, *_ = secured_api
    config = client.get("/auth/config").json()
    assert config == {"required": True, "header": "X-Research-Key"}
    response = client.post("/auth/session", headers={settings.API_KEY_HEADER: alice})
    assert response.status_code == 204
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    assert client.get("/jobs").status_code == 200
    assert client.post("/jobs", json={"url": "https://example.com"}).status_code == 403
    assert (
        client.post(
            "/jobs",
            json={"url": "https://example.com"},
            headers={"Origin": "https://attacker.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/jobs", json={"url": "https://example.com"}, headers={"Origin": "http://testserver"}
        ).status_code
        == 202
    )
    with store.session() as session:
        record = verify_api_key(session, alice)
        assert record is not None and record.id is not None
        revoke_api_key(session, record.id)
    assert client.get("/jobs").status_code == 401
    assert client.delete("/auth/session").status_code == 204
    assert "mdwb_session" not in client.cookies


def test_api_quota_returns_retry_after(secured_api):
    client, store, _, settings, *_ = secured_api
    with store.session() as session:
        key, _ = create_api_key(session, "Small quota", rate_limit=1)
    headers = {settings.API_KEY_HEADER: key}
    assert client.get("/jobs", headers=headers).status_code == 200
    response = client.get("/jobs", headers=headers)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) >= 1
    assert response.headers["x-ratelimit-remaining"] == "0"


def test_quota_atomic_across_connections(tmp_path):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    first, second = Store(config), Store(config)
    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(
            executor.map(
                lambda index: consume_shared(
                    (first if index % 2 else second).engine, "same-key", 5
                )[0],
                range(24),
            )
        )
    assert sum(outcomes) == 5
    assert consume_shared(second.engine, "other-key", 5)[0]
    first.engine.dispose()
    second.engine.dispose()


@pytest.mark.parametrize("profile", ["", ".", "..", "../other", "a/b", "a b", "a\\b", "x" * 129])
def test_profile_refusal_at_all_entry_points(tmp_path, profile):
    for model, payload in (
        (JobCreateRequest, {"url": "https://example.com"}),
        (BatchJobRequest, {"urls": ["https://example.com"]}),
        (CrawlRequest, {"url": "https://example.com"}),
    ):
        with pytest.raises(ValueError):
            model.model_validate({**payload, "profile_id": profile})
    with pytest.raises(ValueError):
        _profile_storage_state_path(tmp_path, profile)


def test_profile_namespaces_and_symlink_escape(secured_api, tmp_path):
    _, store, _, settings, alice, bob, _ = secured_api
    paths = []
    for key in (alice, bob):
        token = AUTH_CONTEXT.set(authenticate(key, store, settings))
        try:
            paths.append(_profile_storage_state_path(tmp_path / "profiles", "research"))
        finally:
            AUTH_CONTEXT.reset(token)
    assert paths[0] != paths[1]
    assert all(path.is_relative_to(tmp_path / "profiles") for path in paths)
    paths[0].parent.parent.mkdir(parents=True)
    paths[0].parent.symlink_to(tmp_path, target_is_directory=True)
    token = AUTH_CONTEXT.set(authenticate(alice, store, settings))
    try:
        with pytest.raises(ValueError, match="escapes"):
            _profile_storage_state_path(tmp_path / "profiles", "research")
    finally:
        AUTH_CONTEXT.reset(token)


def test_profile_state_files_cannot_alias_another_profile(tmp_path):
    first = _profile_storage_state_path(tmp_path, "research", owner="alice")
    second = _profile_storage_state_path(tmp_path, "research", owner="bob")
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    second.write_text("{}", encoding="utf-8")
    first.symlink_to(second)
    with pytest.raises(ValueError, match="assigned owner or profile"):
        _profile_storage_state_path(tmp_path, "research", owner="alice")


def test_crawl_owner_grant_is_durable(secured_api):
    client, store, _, settings, alice, bob, _ = secured_api
    token = AUTH_CONTEXT.set(authenticate(alice, store, settings))
    try:
        claim_resource(store, "crawl:private-crawl")
    finally:
        AUTH_CONTEXT.reset(token)
    reopened = Store(store.config)
    try:
        alice_owner = authenticate(alice, reopened, settings).owner_key
        bob_owner = authenticate(bob, reopened, settings).owner_key
        assert alice_owner is not None and bob_owner is not None
        assert owns_resource(reopened, "crawl:private-crawl", alice_owner)
        assert not owns_resource(reopened, "crawl:private-crawl", bob_owner)
        assert not owns_resource(reopened, "crawl:missing", alice_owner)
    finally:
        reopened.engine.dispose()
    assert (
        client.get("/crawl/private-crawl", headers={settings.API_KEY_HEADER: bob}).status_code
        == 404
    )


async def test_event_replay_survives_two_cold_api_processes_and_observes_another_writer(tmp_path):
    """Actual cold TCP APIs and SQLite; capture/provider text is an explicit fixture."""
    import json
    import os
    import subprocess
    import sys
    import time
    import httpx
    from app.schemas import JobCreateRequest
    from tests.test_job_manager import _fake_runner

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    cfg = replace(main.settings, REQUIRE_API_KEY=True, API_KEY_HEADER="X-Research-Key")
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    context = authenticate(alice, store, cfg)
    manager = JobManager(store=store, runner=_fake_runner)
    token = AUTH_CONTEXT.set(context)
    try:
        job = await manager.create_job(
            JobCreateRequest(url="https://example.com/cold-replay", reuse_cache=False)
        )
        await manager._tasks[job["id"]]
        store.write_markdown(job_id=job["id"], content="Invoice 7319: 42.")
        original = manager.get_events(job["id"])
    finally:
        AUTH_CONTEXT.reset(token)
    script = """import json, socket, sys, uvicorn
from pathlib import Path
from app import main
listener = socket.socket()
listener.bind(('127.0.0.1', 0))
listener.listen()
with Path(sys.argv[1]).open('x') as handle:
    json.dump({'port': listener.getsockname()[1]}, handle)
uvicorn.Server(uvicorn.Config(main.app, log_level='warning', lifespan='on')).run(sockets=[listener])
"""
    child_env = {
        **os.environ,
        "RUNS_DB_PATH": str(store.config.db_path),
        "CACHE_ROOT": str(store.config.cache_root),
        "REQUIRE_API_KEY": "true",
        "API_KEY_HEADER": "X-Research-Key",
        "PROMETHEUS_PORT": "0",
    }
    headers = {
        "X-Research-Key": alice,
        "User-Agent": "mdwb (+https://github.com/Dicklesworthstone/markdown_web_browser)",
    }
    cursor = original[1]["sequence"]
    expected = original[2:]
    try:
        for launch in range(2):
            receipt = tmp_path / f"api-port-{launch}.json"
            log = tmp_path / f"api-process-{launch}.log"
            with log.open("x") as output:
                process = subprocess.Popen(
                    [sys.executable, "-u", "-c", script, str(receipt)],
                    env=child_env,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                )
                try:
                    async with httpx.AsyncClient(
                        headers=headers, trust_env=False, timeout=5
                    ) as client:
                        deadline = time.monotonic() + 20
                        base = None
                        while time.monotonic() < deadline and process.poll() is None:
                            if receipt.exists():
                                base = f"http://127.0.0.1:{json.loads(receipt.read_text())['port']}"
                                try:
                                    response = await client.get(base + "/health")
                                    if response.status_code == 200:
                                        break
                                except httpx.HTTPError:
                                    pass
                            await asyncio.sleep(0.05)
                        else:
                            raise AssertionError("cold API failed to start: " + log.read_text())
                        assert base is not None
                        response = await client.get(
                            base + f"/jobs/{job['id']}/events.json", params={"after": cursor}
                        )
                        assert response.status_code == 200, response.text
                        assert response.json()["events"] == expected
                        foreign = await client.get(
                            base + f"/jobs/{job['id']}/events.json", headers={"X-Research-Key": bob}
                        )
                        assert foreign.status_code == 404
                        async with client.stream(
                            "GET",
                            base + "/jobs/stream",
                            headers={"Last-Event-ID": original[1 if launch == 0 else -1]["cursor"]},
                        ) as response:
                            assert response.status_code == 200
                            replay = []
                            async for line in response.aiter_lines():
                                if line.startswith("data: "):
                                    replay.append(json.loads(line[6:]))
                                    if len(replay) == len(expected):
                                        break
                            assert replay == expected
                        if launch == 0:
                            async with client.stream("GET", base + "/jobs/stream") as response:
                                lines = response.aiter_lines()
                                async for line in lines:
                                    if line.startswith("data: "):
                                        assert json.loads(line[6:])["event"] == "subscribed"
                                        break
                                manager._record_custom_event(job["id"], "probe", {"invoice": 8831})
                                await manager.flush_events()
                                async for line in lines:
                                    if line.startswith("data: "):
                                        update = json.loads(line[6:])
                                        break
                                else:
                                    raise AssertionError(
                                        "cold API missed the other writer's committed event"
                                    )
                                assert update == manager.get_events(job["id"])[-1]
                                assert update["data"] == {"invoice": 8831}
                            cursor = original[-1]["sequence"]
                            expected = [update]
                finally:
                    process.terminate()
                    await asyncio.to_thread(process.wait, 10)
                    assert process.poll() is not None, "owned API process leaked"
    finally:
        await manager.stop_watchdog()
        store.engine.dispose()


@pytest.mark.parametrize(
    "reader,endpoint",
    [
        ("read_job_events", "events.json"),
        ("recover_terminal_event", "events"),
        ("read_global_events", None),
    ],
)
def test_event_journal_read_failure_is_a_typed_503(secured_api, monkeypatch, reader, endpoint):
    client, store, manager, settings, alice, _, _ = secured_api
    headers = {settings.API_KEY_HEADER: alice}
    job = client.post(
        "/jobs",
        headers=headers,
        json={"url": "https://example.com/journal-failure", "reuse_cache": False},
    )
    assert job.status_code == 202
    if reader == "recover_terminal_event":

        async def retire_admission_fixture():
            task = manager._tasks.pop(job.json()["id"])
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert client.portal is not None
        client.portal.call(retire_admission_fixture)

    def fails(*args, **kwargs):
        raise OSError("controlled journal read failure")

    monkeypatch.setattr(store, reader, fails)
    url = f"/jobs/{job.json()['id']}/{endpoint}" if endpoint else "/jobs/stream"
    response = client.get(url, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "event-journal-unavailable"}}


def test_unknown_event_routes_are_404_in_anonymous_operator_mode(secured_api, monkeypatch):
    client, _, _, cfg, _, _, _ = secured_api
    monkeypatch.setattr(main, "settings", replace(cfg, REQUIRE_API_KEY=False))
    for suffix in ("", "/raw", "/events.json", "/events", "/stream"):
        response = client.get("/jobs/missing-operator-job" + suffix)
        assert response.status_code == 404


def _history_until(client, job_id, state, headers=None):
    """Starting and cancelling finish in the background; the history stands still after."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        events = client.get(f"/jobs/{job_id}/events.json", headers=headers).json()["events"]
        if events and events[-1].get("snapshot", {}).get("state") == state:
            return events
        time.sleep(0.02)
    pytest.fail(f"the job never became {state}")


def test_authenticated_event_cursors_preserve_first_entry_and_refuse_gaps(secured_api):
    client, _, manager, settings, alice, bob, _ = secured_api
    headers = {settings.API_KEY_HEADER: alice}
    result = client.post(
        "/jobs", headers=headers, json={"url": "https://example.com/events", "reuse_cache": False}
    )
    assert result.status_code == 202
    job_id = result.json()["id"]
    original = _history_until(client, job_id, "BROWSER_STARTING", headers)
    assert original[0]["sequence"] == 0
    cursor = original[-1]["sequence"]

    async def emit(count):
        for index in range(count):
            manager._record_custom_event(
                job_id, "probe", {"value": "next" if count == 1 else index}
            )
        await manager.flush_events()

    assert client.portal is not None
    client.portal.call(emit, 1)
    resumed = client.get(f"/jobs/{job_id}/events.json?after={cursor}", headers=headers)
    assert resumed.status_code == 200
    assert resumed.json()["count"] == 1
    entry = resumed.json()["events"][0]
    assert entry["sequence"] == cursor + 1 and entry["data"] == {"value": "next"}
    assert (
        client.get(
            f"/jobs/{job_id}/events.json", headers={settings.API_KEY_HEADER: bob}
        ).status_code
        == 404
    )
    assert client.get("/jobs/missing/events.json", headers=headers).status_code == 404
    assert client.get(f"/jobs/{job_id}/events?after=-2", headers=headers).status_code == 400
    assert client.get(f"/jobs/{job_id}/stream?after=-2", headers=headers).status_code == 400
    assert (
        client.get(
            f"/jobs/{job_id}/stream", headers={**headers, "Last-Event-ID": "invalid"}
        ).status_code
        == 400
    )
    assert client.get("/jobs/missing/stream", headers=headers).status_code == 404
    assert (
        client.get(
            f"/jobs/{job_id}/stream", headers={**headers, "Last-Event-ID": "9" * 5000}
        ).status_code
        == 400
    )
    assert client.get("/jobs/stream?after=invalid", headers=headers).status_code == 400
    client.portal.call(emit, 650)
    for endpoint in ("events", "events.json", "stream"):
        lost = client.get(f"/jobs/{job_id}/{endpoint}?after={cursor}", headers=headers)
        assert lost.status_code == 409
        detail = lost.json()["detail"]
        assert detail["code"] == "event-history-gap" and detail["after"] == cursor
        assert detail["first_available"] == cursor + 152
        assert detail["last_available"] == cursor + 651
        assert detail["snapshot_url"] == f"/jobs/{job_id}"
    assert manager._event_subscribers == {}


def test_cli_exports_owned_history_of_active_job_without_waiting(secured_api, monkeypatch):
    import json
    from contextlib import nullcontext

    from typer.testing import CliRunner
    from scripts import mdwb_cli

    client, _, manager, settings, alice, bob, _ = secured_api
    client.headers[settings.API_KEY_HEADER] = alice
    job = client.post(
        "/jobs", json={"url": "https://example.com/active", "reuse_cache": False}
    ).json()
    job_id = job["id"]

    history = _history_until(client, job_id, "BROWSER_STARTING")
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *args, **kwargs: nullcontext(client))

    def unexpected_subscription(*args):
        pytest.fail("a single-shot request opened a live subscription")

    monkeypatch.setattr(manager, "subscribe_live_job_events", unexpected_subscription)
    runner = CliRunner()
    for command in (["events", job_id], ["watch", job_id, "--once", "--raw"]):
        result = runner.invoke(mdwb_cli.cli, command)
        assert result.exit_code == 0, result.exception
        assert [json.loads(line) for line in result.stdout.splitlines()] == history
        resumed = runner.invoke(mdwb_cli.cli, [*command, "--after", str(history[-1]["sequence"])])
        assert resumed.exit_code == 0 and resumed.stdout == ""

    assert client.post(f"/jobs/{job_id}/cancel").status_code == 200
    final = _history_until(client, job_id, "CANCELLED")
    resumed = runner.invoke(
        mdwb_cli.cli,
        [
            "watch",
            job_id,
            "--raw",
            "--after",
            str(final[-1]["sequence"]),
        ],
    )
    assert resumed.exit_code == 1 and resumed.stdout == ""
    assert "Capture cancelled" in resumed.stderr

    client.headers[settings.API_KEY_HEADER] = bob
    denied = runner.invoke(mdwb_cli.cli, ["events", job_id])
    assert denied.exit_code != 0 and not denied.stdout


def test_public_shell_and_health_require_no_key(secured_api):
    client, *_ = secured_api
    for path in ("/", "/browser", "/health", "/health/live", "/static/client.js"):
        assert client.get(path).status_code == 200


def test_share_is_redacted_and_binary_signature_is_unambiguous(secured_api):
    client, _, manager, settings, alice, bob, _ = secured_api
    headers = {settings.API_KEY_HEADER: alice}
    result = client.post(
        "/jobs",
        headers=headers,
        json={
            "url": "https://name:secret@example.com/page?token=private#private",
            "profile_id": "private-profile",
            "tags": ["private-tag"],
        },
    )
    assert result.status_code == 202
    job_id = result.json()["id"]
    manager._snapshots[job_id]["manifest"] = {
        "api_key": alice,
        "profile_id": "private-profile",
        "artifact_root": "/private",
        "tiles_total": 3,
        "selected_ocr_model": "olmOCR-2-7B-1025-FP8",
    }
    assert (
        client.post(f"/jobs/{job_id}/share", headers={settings.API_KEY_HEADER: bob}).status_code
        == 404
    )
    found_binary_dot = False
    for ttl in range(60, 572):
        shared = client.post(f"/jobs/{job_id}/share", headers=headers, params={"ttl_seconds": ttl})
        assert shared.status_code == 200
        token = shared.json()["token"]
        decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        if b"." not in decoded[-32:]:
            continue
        found_binary_dot = True
        public = client.get(shared.json()["share_url"])
        assert public.status_code == 200
        body = public.json()
        assert body["url"] == "https://example.com/page"
        assert body["profile_id"] is None and body["tags"] == []
        assert body["manifest"] == {"tiles_total": 3, "selected_ocr_model": "olmOCR-2-7B-1025-FP8"}
        for secret in (
            alice,
            "private-profile",
            "private-tag",
            "token=private",
            "name:secret",
            "/private",
        ):
            assert secret not in public.text
        tampered = decoded[:-1] + bytes([decoded[-1] ^ 1])
        tampered_token = base64.urlsafe_b64encode(tampered).decode().rstrip("=")
        assert (
            base64.urlsafe_b64decode(tampered_token + "=" * (-len(tampered_token) % 4)) != decoded
        )
        assert client.get(f"/jobs/share/{tampered_token}").status_code == 404
        break
    assert found_binary_dot, "No binary-delimiter regression control was generated"


def test_share_link_stops_working_when_it_expires(secured_api, monkeypatch):
    client, _, _, settings, alice, *_ = secured_api
    headers = {settings.API_KEY_HEADER: alice}
    created = client.post("/jobs", headers=headers, json={"url": "https://example.com"})
    shared = client.post(
        f"/jobs/{created.json()['id']}/share", headers=headers, params={"ttl_seconds": 60}
    ).json()
    expires = datetime.fromisoformat(shared["expires_at"]).timestamp()
    monkeypatch.setattr(time, "time", lambda: expires - 1)
    assert client.get(shared["share_url"]).status_code == 200
    monkeypatch.setattr(time, "time", lambda: expires + 1)
    response = client.get(shared["share_url"])
    assert response.status_code == 404
    assert response.json()["detail"] == "Share token expired"


@asynccontextmanager
async def _controlled_http(
    *,
    host: str = "127.0.0.1",
    body: bytes = b"Known controlled response7319",
    content_type: str = "text/plain",
    redirect: str | None = None,
    port: int = 0,
    response_status: int = 200,
    content_encoding: str | None = None,
) -> AsyncGenerator[tuple[str, list[dict]], None]:
    received: list[dict] = []

    async def handle(reader, writer):
        try:
            async with asyncio.timeout(5):
                head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
                lines = head.split("\r\n")
                headers = dict(line.split(":", 1) for line in lines[1:] if line)
                headers = {name.lower(): value.strip() for name, value in headers.items()}
                payload = await reader.readexactly(int(headers.get("content-length", "0")))
                received.append({"request": lines[0], "headers": headers, "body": payload})
                if headers.get("upgrade", "").lower() == "websocket":
                    accept = base64.b64encode(
                        hashlib.sha1(
                            (
                                headers["sec-websocket-key"]
                                + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                            ).encode()
                        ).digest()
                    )
                    writer.write(
                        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: "
                        + accept
                        + b"\r\n\r\n\x81\x06WS7319"
                    )
                    await writer.drain()
                    await reader.read(256)
                else:
                    status = "302 Found" if redirect else f"{response_status} Controlled"
                    location = f"Location: {redirect}\r\n" if redirect else ""
                    encoding = (
                        f"Content-Encoding: {content_encoding}\r\n" if content_encoding else ""
                    )
                    writer.write(
                        (
                            f"HTTP/1.1 {status}\r\n{location}{encoding}Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                        ).encode()
                        + body
                    )
                    await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, host, port)
    port = server.sockets[0].getsockname()[1]
    address = f"[{host}]" if ":" in host else host
    async with server:
        yield f"http://{address}:{port}", received


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "100.100.100.200",
        "::1",
        "fd00:ec2::254",
        "fe80::1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
        "0.0.0.0",
        "224.0.0.1",
        "fe80::1%eth0",
        "::127.0.0.1",
        "fec0::1",
    ],
)
def test_public_policy_refuses_nonpublic_and_metadata(address):
    assert not NetworkPolicy().allows(address)
    if address not in {"127.0.0.1", "10.0.0.1", "::1", "fec0::1"}:
        assert not NetworkPolicy(("127.0.0.0/8", "10.0.0.0/8", "169.254.0.0/16", "::/0")).allows(
            address
        )


async def test_this_machines_public_address_needs_a_grant(monkeypatch):
    """The kernel delivers such connections locally, past the server's firewall."""
    import psutil
    from types import SimpleNamespace

    from app.egress import own_addresses, resolve_addresses

    assert "127.0.0.1" in {str(address) for address in own_addresses()}
    assert await resolve_addresses("1.1.1.1", 80, NetworkPolicy()) == ["1.1.1.1"]
    interface = [
        SimpleNamespace(family=socket.AF_INET, address="1.1.1.1"),
        SimpleNamespace(family=socket.AF_INET6, address="2606:4700:4700::1111%eth0"),
    ]
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: {"eth0": interface})
    for address in ("1.1.1.1", "2606:4700:4700::1111"):
        with pytest.raises(EgressDenied, match="without-server-grant"):
            await resolve_addresses(address, 80, NetworkPolicy())
        prefix = 128 if ":" in address else 32
        granted = NetworkPolicy((f"{address}/{prefix}",))
        assert await resolve_addresses(address, 80, granted) == [address]


def test_server_grants_are_bound_to_owners_and_cache_identity(operator_network_settings):
    from app import jobs

    settings = replace(
        operator_network_settings, REQUIRE_API_KEY=True, NETWORK_TRUSTED_OWNERS=("owner:alice",)
    )
    assert NetworkPolicy().allows("1.1.1.1") and NetworkPolicy().allows("2606:4700:4700::1111")
    assert not network_policy(settings, owner=None).allows("127.0.0.1")
    assert not network_policy(settings, owner="owner:bob").allows("127.0.0.1")
    assert network_policy(settings, owner="owner:alice").allows("127.0.0.1")
    assert not network_policy(settings, owner="owner:alice").allows("127.0.0.2")
    config = jobs._build_capture_config(JobCreateRequest(url="https://example.com"), settings)
    token = AUTH_CONTEXT.set(AuthContext(1, "Alice", "prefix", None, "alice"))
    try:
        approved = jobs._build_cache_seed(config=config, settings=settings)
        withdrawn = jobs._build_cache_seed(
            config=config, settings=replace(settings, NETWORK_TRUSTED_OWNERS=())
        )
        assert approved != withdrawn
    finally:
        AUTH_CONTEXT.reset(token)


@pytest.mark.parametrize(
    "url",
    [
        "https://name:secret@example.com/",
        "file:///private",
        "http://[fe80::1%eth0]/",
        "https://example.com\n/",
    ],
)
def test_network_url_rejects_credentials_and_non_http_inputs(url):
    with pytest.raises(EgressDenied):
        validate_network_url(url)


async def test_proxy_denies_actual_private_http_and_connect_before_connection():
    import httpx

    async with _controlled_http() as (url, received), EgressProxy(NetworkPolicy()) as proxy:
        async with httpx.AsyncClient(proxy=proxy.url, trust_env=False, timeout=5) as client:
            assert (await client.get(url)).status_code == 403
            with pytest.raises(httpx.ProxyError):
                await client.get(url.replace("http:", "https:"))
        assert received == [] and proxy.opened == 0
        assert sum(proxy.denials.values()) == 2
        # Tenants see the summary in the manifest: a refused address and a name
        # that doesn't exist look alike there. The reasons are for the server log.
        async with EgressProxy(NetworkPolicy()) as other:
            async with httpx.AsyncClient(proxy=other.url, trust_env=False, timeout=5) as client:
                for _ in range(2):
                    assert (await client.get("http://no-such-host.invalid/")).status_code == 403
            assert other.summary() == proxy.summary() and other.denials != proxy.denials
    assert proxy.tasks == set()


@pytest.mark.parametrize("moment", ["a connection just came in", "a website doesn't take the rest"])
@pytest.mark.parametrize("loop", ["asyncio", "uvloop"])
def test_proxy_closes_even_if_a_handler_is_cancelled_before_it_closed_its_connection(loop, moment):
    """Python waits for every open connection when a server closes; one left open held a finished capture."""

    class Website:
        """Has sent everything, but never reads the end of the request."""

        def __init__(self):
            self.waited_for = asyncio.Event()

        def write(self, data):
            pass

        async def drain(self):
            pass

        def can_write_eof(self):
            return False

        def close(self):
            pass

        async def wait_closed(self):
            self.waited_for.set()
            await asyncio.Event().wait()

    async def scenario():
        proxy, website, answer = EgressProxy(NetworkPolicy()), Website(), asyncio.StreamReader()
        accept, came_in = proxy._accept, asyncio.Event()
        closing: list[asyncio.Task[None]] = []

        def accept_while_closing(reader, writer):
            # The handler's task exists when the proxy closes, but hasn't begun.
            closing.append(asyncio.ensure_future(proxy.__aexit__()))
            accept(reader, writer)
            came_in.set()

        async def connect(host, port):
            return answer, website

        if moment == "a connection just came in":
            setattr(proxy, "_accept", accept_while_closing)
        setattr(proxy, "_connect", connect)
        await proxy.__aenter__()
        _, browser = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
        if moment == "a connection just came in":
            await asyncio.wait_for(came_in.wait(), 3)
        else:
            browser.write(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
            browser.write_eof()
            answer.feed_eof()
            await asyncio.wait_for(website.waited_for.wait(), 3)
            closing.append(asyncio.ensure_future(proxy.__aexit__()))
        try:
            await asyncio.wait_for(closing[0], 3)
        finally:
            browser.close()
        assert proxy.tasks == set()

    factory = (
        asyncio.new_event_loop
        if loop == "asyncio"
        else pytest.importorskip("uvloop").new_event_loop
    )
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(scenario())


async def test_proxy_uses_one_dns_answer_set_and_pins_actual_peer(monkeypatch):
    import httpx

    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    resolutions = []
    async with _controlled_http() as (url, received):
        port = int(url.rsplit(":", 1)[1])
        async with _controlled_http(
            host="127.0.0.2", port=port, body=b"Rebound destination8831"
        ) as (_, wrong):

            async def rebound(host, target_port, **options):
                if host == "fixture.test":
                    resolutions.append(host)
                    selected = "127.0.0.1" if len(resolutions) == 1 else "127.0.0.2"
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (selected, target_port))]
                return await original(host, target_port, **options)

            monkeypatch.setattr(loop, "getaddrinfo", rebound)
            async with EgressProxy(NetworkPolicy(("127.0.0.1/32",))) as proxy:
                async with httpx.AsyncClient(proxy=proxy.url, trust_env=False, timeout=5) as client:
                    response = await client.get(f"http://fixture.test:{port}/")
                    assert response.content == b"Known controlled response7319"
                assert proxy.opened == 1 and resolutions == ["fixture.test"]
            assert len(received) == 1 and wrong == []


async def test_proxy_refuses_mixed_dns_answers_before_admission(monkeypatch):
    import httpx

    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    async with _controlled_http() as (url, received):
        port = int(url.rsplit(":", 1)[1])

        async def mixed(host, target_port, **options):
            if host == "fixture.test":
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, target_port))
                    for ip in ("127.0.0.1", "1.1.1.1", "127.0.0.2")
                ]
            return await original(host, target_port, **options)

        monkeypatch.setattr(loop, "getaddrinfo", mixed)
        async with EgressProxy(NetworkPolicy(("127.0.0.1/32",))) as proxy:
            async with httpx.AsyncClient(proxy=proxy.url, trust_env=False, timeout=5) as client:
                assert (await client.get(f"http://fixture.test:{port}/")).status_code == 403
            assert proxy.opened == 0 and received == []


async def test_browser_proxy_controls_redirect_subresources_and_websockets():
    from playwright.async_api import async_playwright
    from app.capture import _launch_browser
    from app.settings import get_settings

    async with _controlled_http(host="127.0.0.2") as (blocked, received):
        html = f"""<body>Known browser network fixture7319<script>
        window.denied = [];
        fetch('{blocked}/fetch').then(r => denied.push(r.ok ? 'escaped' : 'blocked')).catch(() => denied.push('blocked'));
        const socket = new WebSocket('{blocked.replace("http:", "ws:")}/socket');
        socket.onopen = () => denied.push('escaped'); socket.onerror = () => denied.push('blocked');
        const image = new Image(); image.src = '{blocked}/image'; document.body.append(image);
        </script></body>""".encode()
        async with (
            _controlled_http(body=html, content_type="text/html") as (allowed, positive),
            EgressProxy(NetworkPolicy(("127.0.0.1/32",))) as proxy,
            async_playwright() as playwright,
        ):
            settings = get_settings().browser
            browser, channel, transport = await _launch_browser(
                playwright,
                "cft",
                expected_build=settings.cft_version,
                executable=settings.cft_executable,
                fontconfig_file=settings.fontconfig_file,
                proxy_url=proxy.url,
            )
            try:
                page = await browser.new_page()
                await page.goto(allowed)
                content = await page.text_content("body")
                assert content is not None and "fixture7319" in content
                await page.wait_for_function("denied.length === 2")
                assert await page.evaluate("denied") == ["blocked", "blocked"]
                ws = allowed.replace("http:", "ws:") + "/positive-socket"
                assert (
                    await page.evaluate(
                        """url => new Promise(resolve => {const s = new WebSocket(url); s.onmessage = e => {s.close(); resolve(e.data)}; s.onerror = () => resolve('failed')})""",
                        ws,
                    )
                    == "WS7319"
                )
                async with _controlled_http(redirect=blocked) as (redirect, hits):
                    result = await page.goto(redirect)
                    assert result is not None and result.status == 403
                    assert len(hits) == 1
                assert len(positive) >= 2 and received == []
                assert sum(proxy.denials.values()) >= 4
                assert channel == "cft" and transport == "cdp"
            finally:
                await browser.close()


async def test_actual_signed_webhook_obeys_job_owner_and_preserves_signature(
    monkeypatch, operator_network_settings
):
    import hmac
    from app import jobs

    settings = replace(
        operator_network_settings, REQUIRE_API_KEY=True, NETWORK_TRUSTED_OWNERS=("owner:alice",)
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    sender = jobs.build_signed_webhook_sender("controlled-signing-secret")
    async with _controlled_http() as (url, received):
        for owner in ("bob", "alice"):
            token = AUTH_CONTEXT.set(AuthContext(1, owner, "prefix", None, owner))
            try:
                if owner == "bob":
                    with pytest.raises(jobs.EgressDenied):
                        await sender(url, {"marker": 7319})
                else:
                    await sender(url, {"marker": 7319})
            finally:
                AUTH_CONTEXT.reset(token)
        assert len(received) == 1
        request = received[0]
        assert request["body"] == b'{"marker":7319}'
        assert hmac.compare_digest(
            request["headers"]["x-mdwb-signature"],
            "v1="
            + hmac.new(b"controlled-signing-secret", request["body"], hashlib.sha256).hexdigest(),
        )
        assert "authorization" not in request["headers"]
        assert "x-api-key" not in request["headers"]


@pytest.mark.parametrize(
    "status,retryable", [(403, False), (408, True), (425, True), (429, True), (503, True)]
)
async def test_webhook_http_refusals_preserve_retry_classification_and_delivery_id(
    monkeypatch, operator_network_settings, status, retryable
):
    from app import jobs
    import hmac

    monkeypatch.setattr(jobs, "global_settings", operator_network_settings)
    sender = jobs.build_signed_webhook_sender("controlled-signing-secret")
    token = AUTH_CONTEXT.set(None)
    try:
        async with _controlled_http(response_status=status) as (url, received):
            with pytest.raises(jobs.WebhookDeliveryError) as refusal:
                await sender(url, {"delivery_id": "durable-delivery-7319", "marker": 7319})
            assert refusal.value.status == status and refusal.value.retryable is retryable
            assert len(received) == 1
            request = received[0]
            assert request["headers"]["x-mdwb-delivery-id"] == "durable-delivery-7319"
            assert request["body"] == b'{"delivery_id":"durable-delivery-7319","marker":7319}'
            assert hmac.compare_digest(
                request["headers"]["x-mdwb-signature"],
                "v1="
                + hmac.new(
                    b"controlled-signing-secret", request["body"], hashlib.sha256
                ).hexdigest(),
            )
    finally:
        AUTH_CONTEXT.reset(token)


async def test_idle_worker_startup_recovers_signed_webhooks_without_new_captures(
    tmp_path, monkeypatch, operator_network_settings
):
    from app import jobs, queue
    import app.store as store_module
    import hmac
    import json

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    job_id = "worker-startup-callback"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    settings = replace(operator_network_settings, webhook_secret="controlled-worker-secret")
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(queue, "get_settings", lambda: settings)
    monkeypatch.setattr(store_module, "build_store", lambda: store)
    ctx: dict[str, Any] = {
        "handles_capture": True,
        "_capture_capacity_worker": True,
        "capture_timeout": 60,
    }
    async with _controlled_http() as (url, received):
        store.register_webhook(job_id=job_id, url=url, events=["DONE"])
        store.append_job_event(
            job_id=job_id,
            owner=None,
            entry={
                "event": "snapshot",
                "timestamp": "2026-12-02T00:00:00Z",
                "snapshot": {"state": "DONE"},
            },
        )
        await queue.worker_startup(ctx)
        manager = ctx["webhook_manager"]
        assert isinstance(manager, JobManager)
        try:
            async with asyncio.timeout(3):
                while store.pending_webhook_deliveries():
                    await asyncio.sleep(0.01)
            assert len(received) == 1
            assert manager._watchdog_task is None and manager._tasks == {}
            row = store.list_webhook_deliveries(job_id)[0][0]
            request = received[0]
            assert row.status == "delivered" and row.attempts == 1
            assert request["headers"]["x-mdwb-delivery-id"] == row.id
            assert json.loads(request["body"])["delivery_id"] == row.id
            assert hmac.compare_digest(
                request["headers"]["x-mdwb-signature"],
                "v1="
                + hmac.new(
                    b"controlled-worker-secret", request["body"], hashlib.sha256
                ).hexdigest(),
            )
        finally:
            await queue.worker_shutdown(ctx)
        assert manager._webhook_dispatcher is not None and manager._webhook_dispatcher.done()
        assert manager._webhook_slots == set() and manager._webhook_tasks == set()


@pytest.mark.parametrize("cancel", [False, True])
async def test_webhook_total_deadline_and_cancellation_close_trickling_peer(
    monkeypatch, operator_network_settings, cancel
):
    from app import jobs

    monkeypatch.setattr(jobs, "global_settings", operator_network_settings)
    monkeypatch.setattr(jobs, "_WEBHOOK_DELIVERY_TIMEOUT_SECONDS", 5.0 if cancel else 0.1)
    received, closed = asyncio.Event(), asyncio.Event()
    handlers = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        assert task is not None
        handlers.add(task)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            headers = {}
            for line in head.decode("ascii").split("\r\n")[1:]:
                if line:
                    name, value = line.split(":", 1)
                    headers[name.lower()] = value.strip()
            await reader.readexactly(int(headers.get("content-length", "0")))
            received.set()
            writer.write(b"HTTP/1.1 200 OK\r\n")
            # Every individual read can succeed forever without a final header.
            while not reader.at_eof():
                writer.write(b"X-Progress: pending\r\n")
                await writer.drain()
                await asyncio.sleep(0.02)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            handlers.discard(task)
            closed.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    sender = None
    token = AUTH_CONTEXT.set(None)
    try:
        async with asyncio.timeout(3):
            sender = asyncio.create_task(
                jobs._default_webhook_sender(f"http://127.0.0.1:{port}/callback", {"marker": 7319})
            )
            await received.wait()
            if cancel:
                sender.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await sender
            else:
                # The outbox needs the timeout to schedule its bounded retry;
                # the socket must still close before the peer's read deadline.
                with pytest.raises(TimeoutError):
                    await sender
            await asyncio.wait_for(closed.wait(), 1)
    finally:
        AUTH_CONTEXT.reset(token)
        if sender is not None:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        server.close()
        active = tuple(handlers)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await server.wait_closed()


async def test_proxy_controls_actual_ipv6_and_mapped_destinations():
    from urllib.parse import urlsplit

    async def get(proxy, url):
        address = urlsplit(proxy.url)
        reader, writer = await asyncio.open_connection(address.hostname, address.port)
        try:
            authority = urlsplit(url).netloc
            writer.write(
                f"GET {url}/ HTTP/1.1\r\nHost: {authority}\r\nConnection: close\r\n\r\n".encode()
            )
            await writer.drain()
            return await asyncio.wait_for(reader.read(), 5)
        finally:
            writer.close()
            await writer.wait_closed()

    async with _controlled_http(host="::1") as (url, received):
        for policy, status in ((NetworkPolicy(), 403), (NetworkPolicy(("::1/128",)), 200)):
            async with EgressProxy(policy) as proxy:
                response = await get(proxy, url)
                assert response.startswith(f"HTTP/1.1 {status}".encode())
                if status == 200:
                    assert b"Known controlled response7319" in response
                assert proxy.opened == (1 if status == 200 else 0)
        assert len(received) == 1
    async with (
        _controlled_http() as (url, received),
        EgressProxy(NetworkPolicy(("127.0.0.1/32", "::/0"))) as proxy,
    ):
        port = url.rsplit(":", 1)[1]
        assert (await get(proxy, f"http://[::ffff:127.0.0.1]:{port}")).startswith(b"HTTP/1.1 403")
        assert received == [] and proxy.opened == 0


@pytest.mark.parametrize("connections", [1, 10])
async def test_proxy_shutdown_closes_pending_connections_before_wait_closed(connections):
    from urllib.parse import urlsplit

    writers = []
    readers = []
    try:
        async with asyncio.timeout(2):
            async with EgressProxy(NetworkPolicy()) as proxy:
                address = urlsplit(proxy.url)
                for _ in range(connections):
                    reader, writer = await asyncio.open_connection(address.hostname, address.port)
                    writers.append(writer)
                    readers.append(reader)
                    writer.write(b"GET ")  # Keep each header read pending.
                    await writer.drain()
                assert len(proxy.tasks) == connections
            assert proxy.tasks == set()
            for reader in readers:
                # Closing an unread partial request may produce TCP RST or
                # EOF. Both terminate the transport; neither permits a timeout.
                with suppress(ConnectionResetError):
                    assert await reader.read() == b""
    finally:
        for writer in writers:
            writer.close()
            with suppress(ConnectionResetError):
                await writer.wait_closed()


async def test_proxy_closes_an_accept_callback_delivered_during_exit(monkeypatch):
    from urllib.parse import urlsplit

    proxy = EgressProxy(NetworkPolicy())
    accepted = []
    normal_accept = proxy._accept
    monkeypatch.setattr(proxy, "_accept", lambda reader, writer: accepted.append((reader, writer)))
    writer = None
    try:
        async with asyncio.timeout(2):
            async with proxy:
                address = urlsplit(proxy.url)
                reader, writer = await asyncio.open_connection(address.hostname, address.port)
                assert len(accepted) == 1
                # Model an already accepted transport whose connection callback
                # becomes runnable after close() and the handler snapshot.
                asyncio.get_running_loop().call_soon(normal_accept, *accepted[0])
            assert proxy.tasks == set()
            assert await reader.read() == b""
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()


async def test_webhook_uses_recorded_owner_and_refuses_redirect_credentials(
    tmp_path, monkeypatch, operator_network_settings
):
    from app import jobs

    settings = replace(
        operator_network_settings, REQUIRE_API_KEY=True, NETWORK_TRUSTED_OWNERS=("owner:alice",)
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store)
    manager._job_owners["controlled-job"] = "owner:alice"
    from app.auth import ResourceOwner

    with store.session() as session:
        session.add(ResourceOwner(resource="job:controlled-job", owner_key="owner:alice"))
        session.commit()
    # The delivery runs without an API request context, as a watchdog would.
    token = AUTH_CONTEXT.set(None)
    try:
        async with (
            _controlled_http(host="127.0.0.2") as (blocked, wrong),
            _controlled_http(redirect=blocked) as (url, received),
        ):
            sender = jobs.build_signed_webhook_sender(secrets.token_urlsafe(32))
            with pytest.raises(jobs.WebhookDeliveryError) as refusal:
                await manager._deliver_webhook(sender, "controlled-job", url, {"marker": 7319})
            assert refusal.value.retryable is False and refusal.value.status == 302
            assert len(received) == 1 and wrong == []
            event = manager._event_logs["controlled-job"][-1]
            assert event["event"] == "webhook_network_policy"
            assert event["data"]["mode"] == "public-plus-server-grants"
            assert "127.0.0.1" not in str(event)
        async with _controlled_http() as (url, received):
            await manager._deliver_webhook(
                jobs._default_webhook_sender, "controlled-job", url, {"marker": 7319}
            )
            assert len(received) == 1 and "x-mdwb-signature" not in received[0]["headers"]
            secret_url = url.replace("http://", "http://name:secret@")
            with pytest.raises(jobs.EgressDenied):
                await manager._deliver_webhook(
                    sender, "controlled-job", secret_url, {"marker": 7319}
                )
            assert len(received) == 1
    finally:
        AUTH_CONTEXT.reset(token)
        store.engine.dispose()


async def test_capture_refuses_private_navigation_before_tiling(monkeypatch):
    from app import capture
    from app.settings import get_settings

    monkeypatch.setattr(
        capture,
        "get_settings",
        lambda: replace(
            get_settings(), NETWORK_PRIVATE_CIDRS=(), NETWORK_TRUST_LOCAL_OPERATOR=False
        ),
    )
    async with _controlled_http() as (url, received):
        for target in (url, url.replace("http:", "https:")):
            with pytest.raises(
                EgressDenied, match="network policy.*NETWORK_PRIVATE_CIDRS"
            ) as refusal:
                await capture.capture_tiles(capture.CaptureConfig(url=target))
            assert "Call log" not in str(refusal.value)
        assert received == []


async def test_failed_navigation_error_leaves_out_the_url(monkeypatch, operator_network_settings):
    """The server logs this error, and page URLs can hold tokens."""
    from app import capture

    async def hang_up(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.close()

    monkeypatch.setattr(capture, "get_settings", lambda: operator_network_settings)
    async with await asyncio.start_server(hang_up, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(RuntimeError, match="can't be opened: net::ERR_") as failure:
            await capture.capture_tiles(
                capture.CaptureConfig(url=f"http://127.0.0.1:{port}/page?token=secret7319")
            )
    assert "secret7319" not in str(failure.value) and "Call log" not in str(failure.value)


async def test_webrtc_sends_nothing_past_the_proxy():
    """Without the proxy settings the same page does send UDP, so Chrome obeys the switch."""
    from playwright.async_api import async_playwright
    from app.capture import _launch_browser
    from app.settings import get_settings

    packets = []

    class Listener(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            packets.append(data)

    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
        Listener, local_addr=("127.0.0.1", 0)
    )
    port = transport.get_extra_info("sockname")[1]
    settings = get_settings().browser
    seen = {}
    try:
        async with EgressProxy(NetworkPolicy()) as proxy, async_playwright() as playwright:
            for name, proxy_url in (("direct", None), ("proxied", proxy.url)):
                packets.clear()
                browser, _, _ = await _launch_browser(
                    playwright,
                    "cft",
                    expected_build=settings.cft_version,
                    executable=settings.cft_executable,
                    fontconfig_file=settings.fontconfig_file,
                    proxy_url=proxy_url,
                )
                try:
                    page = await browser.new_page()
                    await page.evaluate(
                        """async (port) => {
                            const peer = new RTCPeerConnection(
                                {iceServers: [{urls: `stun:127.0.0.1:${port}`}]});
                            peer.createDataChannel('x');
                            await peer.setLocalDescription(await peer.createOffer());
                            await new Promise(resolve => setTimeout(resolve, 2000));
                            peer.close();
                        }""",
                        port,
                    )
                finally:
                    await browser.close()
                seen[name] = len(packets)
    finally:
        transport.close()
    assert seen["direct"] > 0 and seen["proxied"] == 0, seen


async def test_pinned_webhook_supports_actual_ipv6_without_proxy_authority_rewriting(
    monkeypatch, operator_network_settings
):
    from app import jobs

    settings = replace(
        operator_network_settings,
        REQUIRE_API_KEY=True,
        NETWORK_PRIVATE_CIDRS=("::1/128",),
        NETWORK_TRUSTED_OWNERS=("owner:alice",),
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    async with _controlled_http(host="::1") as (url, received):
        for owner, count in (("bob", 0), ("alice", 1)):
            token = AUTH_CONTEXT.set(AuthContext(1, owner, "prefix", None, owner))
            try:
                if owner == "bob":
                    with pytest.raises(jobs.EgressDenied):
                        await jobs._default_webhook_sender(url, {"marker": 7319})
                else:
                    await jobs._default_webhook_sender(url, {"marker": 7319})
            finally:
                AUTH_CONTEXT.reset(token)
            assert len(received) == count
        assert received[0]["body"] == b'{"marker":7319}'
        assert received[0]["headers"]["host"].startswith("[::1]:")


@pytest.mark.parametrize("mixed", [False, True])
async def test_webhook_backend_pins_dns_and_refuses_mixed_answers(monkeypatch, mixed):
    import httpcore
    from app.egress import PinnedNetworkBackend

    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    resolutions = []
    async with _controlled_http() as (url, received):
        port = int(url.rsplit(":", 1)[1])
        async with _controlled_http(
            host="127.0.0.2", port=port, body=b"Rebound destination8831"
        ) as (_, wrong):

            async def controlled_dns(host, target_port, **options):
                if host == "fixture.test":
                    resolutions.append(host)
                    ips = (
                        ["127.0.0.1", "1.1.1.1", "127.0.0.2"]
                        if mixed
                        else ["127.0.0.1" if len(resolutions) == 1 else "127.0.0.2"]
                    )
                    return [
                        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, target_port)) for ip in ips
                    ]
                return await original(host, target_port, **options)

            monkeypatch.setattr(loop, "getaddrinfo", controlled_dns)
            backend = PinnedNetworkBackend(NetworkPolicy(("127.0.0.1/32",)))
            async with httpcore.AsyncConnectionPool(network_backend=backend) as client:
                if mixed:
                    with pytest.raises(EgressDenied, match="without-server-grant"):
                        await client.request("GET", f"http://fixture.test:{port}/")
                    assert received == [] and backend.opened == 0
                else:
                    response = await client.request("GET", f"http://fixture.test:{port}/")
                    assert response.content == b"Known controlled response7319"
                    assert len(received) == 1 and backend.opened == 1
                    assert received[0]["headers"]["host"] == f"fixture.test:{port}"
            assert resolutions == ["fixture.test"] and wrong == []


async def test_robots_policy_blocks_untrusted_fetch_and_scopes_cached_grants(
    monkeypatch, operator_network_settings
):
    from app import crawler

    active_settings = replace(
        operator_network_settings,
        REQUIRE_API_KEY=True,
        NETWORK_TRUSTED_OWNERS=("owner:alice",),
    )
    monkeypatch.setattr(crawler, "get_settings", lambda: active_settings)
    monkeypatch.setenv("NO_PROXY", "*")
    checker = crawler.RobotsChecker()
    robots = b"User-agent: *\nDisallow: /private\n"
    async with _controlled_http(body=robots) as (url, received):
        token = AUTH_CONTEXT.set(AuthContext(1, "Bob", "prefix", None, "bob"))
        try:
            assert not await checker.can_fetch(f"{url}/public")
        finally:
            AUTH_CONTEXT.reset(token)
        assert received == []

        token = AUTH_CONTEXT.set(AuthContext(2, "Alice", "prefix", None, "alice"))
        try:
            assert await checker.can_fetch(f"{url}/public")
            assert not await checker.can_fetch(f"{url}/private")
        finally:
            AUTH_CONTEXT.reset(token)
        assert len(received) == 1
        assert received[0]["request"] == "GET /robots.txt HTTP/1.1"
        assert received[0]["headers"]["user-agent"] == checker.user_agent
        assert "authorization" not in received[0]["headers"]
        assert "cookie" not in received[0]["headers"]

        # Neither a different tenant nor a withdrawn server grant can reuse
        # the trusted owner's cached permission for this private origin.
        for owner in ("bob", "alice"):
            active_settings = replace(active_settings, NETWORK_TRUSTED_OWNERS=())
            token = AUTH_CONTEXT.set(AuthContext(3, owner, "prefix", None, owner))
            try:
                assert not await checker.can_fetch(f"{url}/public")
            finally:
                AUTH_CONTEXT.reset(token)
            assert len(received) == 1


@pytest.mark.parametrize("blocked_target", [False, True])
async def test_robots_redirects_revalidate_destinations_and_ignore_ambient_proxies(
    monkeypatch, operator_network_settings, blocked_target
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    checker = crawler.RobotsChecker()
    async with (
        _controlled_http(host="127.0.0.2") as (proxy, proxy_hits),
        _controlled_http(
            host="127.0.0.2" if blocked_target else "127.0.0.1",
            body=b"User-agent: *\nDisallow: /private\n",
        ) as (target, target_hits),
        _controlled_http(redirect=f"{target}/rules.txt") as (origin, origin_hits),
    ):
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, proxy)
        monkeypatch.setenv("NO_PROXY", "")
        assert await checker.can_fetch(f"{origin}/public") is not blocked_target
        assert len(origin_hits) == 1
        assert len(target_hits) == (0 if blocked_target else 1)
        assert proxy_hits == []
        if not blocked_target:
            assert not await checker.can_fetch(f"{origin}/private")
            assert len(origin_hits) == len(target_hits) == 1
            assert target_hits[0]["request"] == "GET /rules.txt HTTP/1.1"
            assert target_hits[0]["headers"]["host"] == target.removeprefix("http://")
            assert "authorization" not in target_hits[0]["headers"]
            assert "cookie" not in target_hits[0]["headers"]


@pytest.mark.parametrize("mixed", [False, True])
async def test_robots_pins_dns_and_rejects_all_mixed_answers(
    monkeypatch, operator_network_settings, mixed
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    resolutions = []
    async with _controlled_http(body=b"User-agent: *\nDisallow: /private\n") as (url, received):
        port = int(url.rsplit(":", 1)[1])
        async with _controlled_http(host="127.0.0.2", port=port) as (_, wrong):

            async def controlled_dns(host, target_port, **options):
                if host == "fixture.test":
                    resolutions.append(host)
                    ips = (
                        ["127.0.0.1", "127.0.0.2"]
                        if mixed
                        else ["127.0.0.1" if len(resolutions) == 1 else "127.0.0.2"]
                    )
                    return [
                        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, target_port)) for ip in ips
                    ]
                return await original(host, target_port, **options)

            monkeypatch.setattr(loop, "getaddrinfo", controlled_dns)
            checker = crawler.RobotsChecker()
            assert await checker.can_fetch(f"http://fixture.test:{port}/public") is not mixed
            assert resolutions == ["fixture.test"] and wrong == []
            assert len(received) == (0 if mixed else 1)
            if not mixed:
                assert received[0]["headers"]["host"] == f"fixture.test:{port}"
                assert not await checker.can_fetch(f"http://fixture.test:{port}/private")
                assert resolutions == ["fixture.test"]


@pytest.mark.parametrize("in_redirect", [False, True])
async def test_robots_refuses_embedded_credentials_before_connecting(
    monkeypatch, operator_network_settings, in_redirect
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    checker = crawler.RobotsChecker()
    async with _controlled_http() as (url, received):
        secret_url = url.replace("http://", "http://name:secret@")
        if in_redirect:
            async with _controlled_http(redirect=secret_url) as (origin, origin_hits):
                assert not await checker.can_fetch(f"{origin}/public")
                assert len(origin_hits) == 1
        else:
            assert not await checker.can_fetch(f"{secret_url}/public")
        assert received == []


async def test_robots_enforces_real_ipv6_and_refuses_mapped_loopback(
    monkeypatch, operator_network_settings
):
    from app import crawler

    settings = replace(
        operator_network_settings,
        REQUIRE_API_KEY=True,
        NETWORK_PRIVATE_CIDRS=("::1/128", "127.0.0.1/32"),
        NETWORK_TRUSTED_OWNERS=("owner:alice",),
    )
    monkeypatch.setattr(crawler, "get_settings", lambda: settings)
    checker = crawler.RobotsChecker()
    async with _controlled_http(host="::1") as (url, received):
        for owner, allowed in (("bob", False), ("alice", True)):
            token = AUTH_CONTEXT.set(AuthContext(1, owner, "prefix", None, owner))
            try:
                assert await checker.can_fetch(f"{url}/public") is allowed
            finally:
                AUTH_CONTEXT.reset(token)
            assert len(received) == int(allowed)
        assert received[0]["headers"]["host"].startswith("[::1]:")
    async with _controlled_http() as (url, received):
        port = int(url.rsplit(":", 1)[1])
        token = AUTH_CONTEXT.set(AuthContext(1, "Alice", "prefix", None, "alice"))
        try:
            assert not await checker.can_fetch(f"http://[::ffff:127.0.0.1]:{port}/public")
        finally:
            AUTH_CONTEXT.reset(token)
        assert received == []


@pytest.mark.parametrize(
    "status,allowed,cached",
    [
        (401, False, True),
        (403, False, True),
        (404, True, True),
        (410, True, True),
        (429, False, False),
        (500, False, False),
        (503, False, False),
    ],
)
async def test_robots_status_handling_does_not_cache_transient_failures(
    monkeypatch, operator_network_settings, status, allowed, cached
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    checker = crawler.RobotsChecker()
    async with _controlled_http(response_status=status) as (url, received):
        assert await checker.can_fetch(f"{url}/public") is allowed
        assert await checker.can_fetch(f"{url}/public") is allowed
        assert len(received) == (1 if cached else 2)
        port = int(url.rsplit(":", 1)[1])
    if not cached:
        async with _controlled_http(port=port) as (url, received):
            assert await checker.can_fetch(f"{url}/public")
            assert len(received) == 1


@pytest.mark.parametrize("invalid_body", ["oversized", "compressed"])
async def test_robots_rejects_unbounded_body_without_caching_permission(
    monkeypatch, operator_network_settings, invalid_body
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    checker = crawler.RobotsChecker()
    # Keep the same boundary semantics while avoiding a large test payload.
    monkeypatch.setattr(crawler, "_ROBOTS_MAX_BYTES", 1024)
    async with _controlled_http(
        body=b"#" * 1025,
        content_encoding="gzip" if invalid_body == "compressed" else None,
    ) as (url, received):
        assert not await checker.can_fetch(f"{url}/public")
        assert not await checker.can_fetch(f"{url}/public")
        assert len(received) == 2
        port = int(url.rsplit(":", 1)[1])
    async with _controlled_http(port=port, body=b"#" * 1024) as (url, received):
        assert await checker.can_fetch(f"{url}/public")
        assert len(received) == 1


async def test_robots_limits_redirect_chain_and_does_not_cache_it(
    monkeypatch, operator_network_settings
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    checker = crawler.RobotsChecker()
    async with _controlled_http(redirect="/robots.txt") as (url, received):
        assert not await checker.can_fetch(f"{url}/public")
        assert len(received) == 6
        assert not await checker.can_fetch(f"{url}/public")
        assert len(received) == 12


@pytest.mark.parametrize("cancel", [False, True])
async def test_robots_deadline_and_cancellation_close_partial_response(
    monkeypatch, operator_network_settings, cancel
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    monkeypatch.setattr(crawler, "_ROBOTS_TIMEOUT_S", 0.1 if not cancel else 5.0)
    started = asyncio.Event()
    closed = asyncio.Event()
    handler_tasks = set()

    async def handle(reader, writer):
        handler_tasks.add(asyncio.current_task())
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10000\r\n\r\n# partial")
            await writer.drain()
            started.set()
            assert await reader.read() == b""
        finally:
            writer.close()
            await writer.wait_closed()
            closed.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    checker = crawler.RobotsChecker()
    async with asyncio.timeout(2), server:
        task = asyncio.create_task(checker.can_fetch(f"http://127.0.0.1:{port}/public"))
        await started.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert not await task
        await closed.wait()
        await asyncio.gather(*handler_tasks)
        assert checker._parsers == {}


async def test_robots_deadline_includes_dns_resolution(monkeypatch, operator_network_settings):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    monkeypatch.setattr(crawler, "_ROBOTS_TIMEOUT_S", 0.05)
    cancelled = asyncio.Event()

    async def blocked_dns(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", blocked_dns)
    checker = crawler.RobotsChecker()
    async with asyncio.timeout(2):
        assert not await checker.can_fetch("http://fixture.test/public")
    assert cancelled.is_set()
    assert checker._parsers == {}


async def test_crawl_api_carries_owner_policy_into_robots_fetch(
    tmp_path, monkeypatch, operator_network_settings
):
    import httpx
    from app import crawler
    from app.auth import current_owner
    from tests.test_job_manager import _fake_runner

    settings = replace(
        operator_network_settings,
        REQUIRE_API_KEY=True,
        NETWORK_TRUSTED_OWNERS=("owner:alice",),
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    captures = []

    async def record_capture(**options):
        record = store.fetch_run(options["job_id"])
        assert record is not None
        captures.append((options["url"], record.owner_key, current_owner()))
        return await _fake_runner(**options)

    manager = JobManager(store=store, runner=record_capture)
    orchestrator = crawler.CrawlOrchestrator(job_manager=manager)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "_crawler", orchestrator)
    monkeypatch.setattr(crawler, "get_settings", lambda: settings)
    try:
        async with (
            _controlled_http(body=b"User-agent: *\nDisallow: /private\n") as (url, received),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client,
            asyncio.timeout(5),
        ):
            for key, allowed in ((bob, False), (alice, True), (bob, False)):
                headers = {settings.API_KEY_HEADER: key}
                response = await client.post(
                    "/jobs/crawl",
                    headers=headers,
                    json={
                        "url": f"{url}/public",
                        "max_depth": 0,
                        "max_pages": 1,
                        "crawl_delay_ms": 0,
                        "respect_robots_txt": True,
                        "reuse_cache": False,
                    },
                )
                assert response.status_code == 202
                await asyncio.gather(*tuple(orchestrator._tasks.values()))
                state = await client.get(f"/crawl/{response.json()['crawl_id']}", headers=headers)
                assert state.status_code == 200
                assert state.json()["status"] == "completed"
                assert state.json()["visited"] == int(allowed)
                assert state.json()["completed"] == int(allowed)
                assert len(received) == len(captures)
            assert len(received) == 1
            assert captures == [(f"{url}/public", "owner:alice", "owner:alice")]
    finally:
        await orchestrator.shutdown()
        await manager.shutdown()
        await store.aclose()


async def test_robots_concurrent_crawls_keep_their_configured_user_agent(
    monkeypatch, operator_network_settings
):
    from app import crawler

    monkeypatch.setattr(crawler, "get_settings", lambda: operator_network_settings)
    seed_captured = asyncio.Event()
    release_seed = asyncio.Event()
    captured = []

    async with _controlled_http(
        body=b"User-agent: FirstCrawler\nDisallow:\n\nUser-agent: SecondCrawler\nDisallow: /\n"
    ) as (url, received):

        class LinkStore:
            def read_links(self, job_id):
                return [{"href": f"{url}/next"}] if job_id == "seed" else []

        orchestrator = crawler.CrawlOrchestrator(store=LinkStore())

        async def record_capture(page_url):
            captured.append(page_url)
            if page_url.endswith("/seed"):
                seed_captured.set()
                await release_seed.wait()
                return "seed"
            return "next"

        first = crawler.CrawlConfig(
            seed_url=f"{url}/seed", max_pages=2, crawl_delay_ms=0, user_agent="FirstCrawler"
        )
        second = crawler.CrawlConfig(
            seed_url=f"{url}/other", max_pages=1, crawl_delay_ms=0, user_agent="SecondCrawler"
        )
        tasks = []
        try:
            async with asyncio.timeout(5):
                first_id = await orchestrator.start_crawl(first, capture_fn=record_capture)
                tasks.append(orchestrator._tasks[first_id])
                await seed_captured.wait()
                second_id = await orchestrator.start_crawl(second, capture_fn=record_capture)
                tasks.append(orchestrator._tasks[second_id])
                await tasks[-1]
                release_seed.set()
                await tasks[0]
            assert captured == [f"{url}/seed", f"{url}/next"]
            assert [request["headers"]["user-agent"] for request in received] == [
                "FirstCrawler",
                "SecondCrawler",
            ]
            second_state = orchestrator.get_crawl_status(second_id)
            assert second_state is not None
            assert second_state["visited"] == 0
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
