"""Portable archives become usable captures through the authenticated public API."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
from threading import BoundedSemaphore, Event
from types import SimpleNamespace

from fastapi import HTTPException, Request, Response
from fastapi.testclient import TestClient
import httpx
import pytest

from app import bundle_replay
from app.auth import authenticate, create_api_key, queued_owner
from app.jobs import JobManager
from app.schemas import BundleImportResponse
from app.store import StorageConfig, Store
from tests.test_bundle_import import _run_ids, portable_capture as portable_capture


@pytest.fixture
def api(tmp_path, monkeypatch, portable_capture):
    from app import main

    store = Store(StorageConfig(tmp_path / "api-cache", tmp_path / "api.db"))
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", JobManager(store=store))
    monkeypatch.setattr(
        main, "settings", replace(main.settings, REQUIRE_API_KEY=True, API_KEY_HEADER="X-API-Key")
    )
    monkeypatch.setattr(main, "_BUNDLE_IMPORT_SLOTS", BoundedSemaphore(2))
    with store.session() as session:
        alice, _ = create_api_key(session, "importer", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "reader", owner="bob", rate_limit=1000)
    owner = authenticate(alice, store, main.settings).owner_key
    client = TestClient(main.app)
    client.headers["X-API-Key"] = alice
    opened = [store]
    try:
        yield SimpleNamespace(
            main=main,
            store=store,
            opened=opened,
            client=client,
            source=portable_capture,
            payload=portable_capture.archive.read_bytes(),
            alice=alice,
            bob=bob,
            owner=owner,
        )
    finally:
        client.close()
        for item in opened:
            item.engine.dispose()


def _upload(api, *, key="archive-copy", payload=None, **options):
    headers = {"Content-Type": "application/zstd", "Idempotency-Key": key}
    headers.update(options.pop("headers", {}))
    return api.client.post(
        "/jobs/import",
        content=api.payload if payload is None else payload,
        headers=headers,
        **options,
    )


def test_imported_capture_is_readable_citable_searchable_and_durable_through_api(api, monkeypatch):
    imported = _upload(api)
    assert imported.status_code == 201, imported.text
    receipt = BundleImportResponse.model_validate_json(imported.content)
    assert receipt.bundle_sha256 == hashlib.sha256(api.payload).hexdigest()
    assert receipt.markdown_sha256 == hashlib.sha256(api.source.markdown).hexdigest()
    assert (
        receipt.source_manifest_sha256
        == hashlib.sha256(api.source.paths.manifest_path.read_bytes()).hexdigest()
    )
    assert receipt.source_job_id == "archive-source" and receipt.job_id != receipt.source_job_id
    assert imported.headers["cache-control"] == "private, no-store"
    assert not receipt.reused and not receipt.partial and receipt.tiles_verified == 2

    # A second Store and manager have no warmed snapshots or source objects.
    restored = Store(api.store.config)
    api.opened.append(restored)
    monkeypatch.setattr(api.main, "store", restored)
    monkeypatch.setattr(api.main, "JOB_MANAGER", JobManager(store=restored))
    prefix = f"/jobs/{receipt.job_id}"
    status = api.client.get(prefix)
    assert status.status_code == 200, status.text
    assert status.json()["state"] == "DONE"
    assert api.client.get(prefix + "/result.md").content == api.source.markdown
    read = api.client.post(prefix + "/read", json={"max_chars": 8192})
    assert read.status_code == 200, read.text
    assert read.json()["markdown_sha256"] == receipt.markdown_sha256
    text = api.source.markdown.decode("utf-8")
    for span in read.json()["spans"]:
        assert text[span["start_char"] : span["end_char"]] == span["quote"]
    citation = api.client.post(
        prefix + "/cite",
        json={
            "span": "Revenue is €42.50.",
            "markdown_sha256": receipt.markdown_sha256,
        },
    )
    assert citation.status_code == 200, citation.text
    assert citation.json()["tile_sha256"] == api.source.tiles[0].sha256
    assert citation.json()["support"] == "dom_element"
    search = api.client.post("/jobs/search", json={"query": "Revenue", "job_id": receipt.job_id})
    assert search.status_code == 200, search.text
    assert search.json()["matches"]
    assert all(hit["job_id"] == receipt.job_id for hit in search.json()["matches"])
    events = api.client.get(prefix + "/events.json")
    assert events.status_code == 200, events.text
    assert events.json()["count"] >= 1
    manifest = api.client.get(prefix + "/manifest.json").json()
    assert manifest["bundle_import"]["bundle_sha256"] == receipt.bundle_sha256
    assert manifest["bundle_import"]["reprocess_available"] is False
    catalog = api.client.get("/jobs").json()
    assert receipt.job_id in {row["id"] for row in catalog["items"]}
    replay = _upload(api)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {**imported.json(), "reused": True}


def test_import_authorization_and_idempotency_are_scoped_to_current_owner(api):
    first = _upload(api)
    assert first.status_code == 201, first.text
    original_id = first.json()["job_id"]
    assert api.client.get(f"/jobs/{original_id}", headers={"X-API-Key": api.bob}).status_code == 404
    second = _upload(api, headers={"X-API-Key": api.bob})
    assert second.status_code == 201, second.text
    assert second.json()["job_id"] != original_id
    assert api.client.get(f"/jobs/{second.json()['job_id']}").status_code == 404
    assert len(_run_ids(api.store)) == 2
    missing = _upload(api, headers={"X-API-Key": "invalid"})
    assert missing.status_code == 401
    assert len(_run_ids(api.store)) == 2


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "application/json"},
        {"Content-Type": "text/plain"},
        {"Content-Encoding": "gzip"},
    ],
)
def test_import_refuses_non_archive_transport_before_publication(api, headers):
    response = _upload(api, headers=headers)
    assert response.status_code == 415
    assert response.json()["detail"]["code"] == "bundle_media_type"
    assert _run_ids(api.store) == set()


@pytest.mark.parametrize("payload", [b"", b"not a zstd archive", b"\x28\xb5\x2f\xfd"])
def test_invalid_or_empty_archives_never_publish_a_capture(api, payload):
    response = _upload(api, payload=payload)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "bundle_invalid"
    assert _run_ids(api.store) == set()
    assert str(api.store.config.cache_root) not in response.text


@pytest.mark.parametrize(
    "length,status", [(str(128 * 1024 * 1024 + 1), 413), ("-1", 400), ("1", 400)]
)
def test_declared_upload_limits_and_actual_length_are_enforced(api, length, status):
    response = _upload(api, headers={"Content-Length": length})
    assert response.status_code == status, response.text
    assert _run_ids(api.store) == set()


async def test_chunked_upload_cannot_bypass_the_compressed_limit(api, monkeypatch):
    monkeypatch.setattr(bundle_replay, "MAX_BUNDLE_IMPORT_BYTES", 5)

    async def chunks():
        yield b"abc"
        yield b"def"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.main.app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/jobs/import",
            content=chunks(),
            headers={
                "X-API-Key": api.alice,
                "Content-Type": "application/zstd",
            },
        )
    assert response.status_code == 413, response.text
    assert response.json()["detail"]["code"] == "bundle_too_large"
    assert _run_ids(api.store) == set()


async def test_import_processing_is_off_loop_and_admission_covers_the_worker(api, monkeypatch):
    entered, release = Event(), Event()
    original = bundle_replay.import_bundle
    monkeypatch.setattr(api.main, "_BUNDLE_IMPORT_SLOTS", BoundedSemaphore(1))

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(bundle_replay, "import_bundle", held)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.main.app), base_url="http://test"
    ) as client:
        headers = {
            "X-API-Key": api.alice,
            "Content-Type": "application/zstd",
            "Idempotency-Key": "first",
        }
        first = asyncio.create_task(
            client.post("/jobs/import", content=api.payload, headers=headers)
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert _run_ids(api.store) == set()
            health = await asyncio.wait_for(client.get("/health/live"), 0.5)
            assert health.status_code == 200
            second = await client.post(
                "/jobs/import",
                content=api.payload,
                headers={**headers, "Idempotency-Key": "second"},
            )
            assert second.status_code == 429, second.text
            assert second.json()["detail"]["code"] == "import_capacity"
            release.set()
            result = await asyncio.wait_for(first, 5)
            assert result.status_code == 201, result.text
            assert len(_run_ids(api.store)) == 1
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)


def _body_request(payload):
    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/jobs/import",
            "headers": [
                (b"content-type", b"application/zstd"),
                (b"idempotency-key", b"cancelled-import"),
            ],
        },
        receive=receive,
    )


@pytest.mark.parametrize("values", [[b"oops"], [b"1", b"1"]])
async def test_import_handler_refuses_malformed_or_duplicate_content_length(api, values):
    # A native HTTP server rejects these before ASGI. Exercise the route guard
    # directly without making the metrics middleware parse an invalid integer.
    request = _body_request(api.payload)
    request.scope["headers"].extend((b"content-length", value) for value in values)
    with queued_owner(api.owner), pytest.raises(HTTPException) as caught:
        await api.main.import_capture_bundle(request, Response())
    assert caught.value.status_code == 400
    assert isinstance(caught.value.detail, dict)
    assert caught.value.detail["code"] == "bundle_invalid"
    assert _run_ids(api.store) == set()


async def test_repeated_import_cancellation_drains_before_releasing_capacity(api, monkeypatch):
    entered, release, cancelled_seen = Event(), Event(), Event()
    original = bundle_replay.import_bundle
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(api.main, "_BUNDLE_IMPORT_SLOTS", slots)

    def held(*args, **kwargs):
        entered.set()
        if kwargs["cancelled"].wait(5):
            cancelled_seen.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(bundle_replay, "import_bundle", held)
    with queued_owner(api.owner):
        pending = asyncio.create_task(
            api.main.import_capture_bundle(_body_request(api.payload), Response())
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            pending.cancel()
            assert await asyncio.to_thread(cancelled_seen.wait, 2)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
            assert not slots.acquire(blocking=False)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert _run_ids(api.store) == set()
            assert slots.acquire(blocking=False)
            slots.release()
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)


async def test_import_timeout_signals_worker_and_preserves_retry_capacity(api, monkeypatch):
    cancelled_seen = Event()
    original = bundle_replay.import_bundle
    monkeypatch.setattr(api.main, "BUNDLE_IMPORT_TIMEOUT_SECONDS", 0.05)

    def held(*args, **kwargs):
        assert kwargs["cancelled"].wait(2)
        cancelled_seen.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(bundle_replay, "import_bundle", held)
    with queued_owner(api.owner), pytest.raises(HTTPException) as caught:
        await api.main.import_capture_bundle(_body_request(api.payload), Response())
    assert caught.value.status_code == 408
    assert isinstance(caught.value.detail, dict)
    assert caught.value.detail["code"] == "import_timeout"
    assert cancelled_seen.is_set() and _run_ids(api.store) == set()
