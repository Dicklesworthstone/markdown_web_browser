from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from dataclasses import replace
from datetime import datetime, timezone
from threading import Barrier, Event

from httpx import ASGITransport, AsyncClient
import pytest
import sys
import types

from fastapi.testclient import TestClient

from app import main as app_main
from app import jobs as jobs_module
from app import store as store_module
from app.auth import ResourceOwner, create_api_key
from app.jobs import JobManager, JobShutdownTimeout, build_signed_webhook_sender
from app.store import StorageConfig, Store, WebhookRegistrationUnavailableError
from tests.test_auth import _controlled_http
from tests.test_job_manager import _fake_runner

if "pyvips" not in sys.modules:
    sys.modules["pyvips"] = types.ModuleType("pyvips")


class StubJobManager:
    def __init__(self, *, deleted: int = 1, error: Exception | None = None) -> None:
        self.deleted = deleted
        self.error = error
        self.calls: list[tuple[str, int | None, str | None]] = []

    def delete_webhook(
        self, job_id: str, *, webhook_id: int | None = None, url: str | None = None
    ) -> int:
        self.calls.append((job_id, webhook_id, url))
        if self.error:
            raise self.error
        return self.deleted


def get_client(monkeypatch, stub_manager: StubJobManager) -> TestClient:
    monkeypatch.setattr(app_main, "JOB_MANAGER", stub_manager)
    return TestClient(app_main.app)


def test_delete_webhook_success(monkeypatch):
    stub = StubJobManager(deleted=2)
    client = get_client(monkeypatch, stub)

    response = client.request(
        "DELETE",
        "/jobs/job-1/webhooks",
        json={"url": "https://example.com/hook"},
    )

    assert response.status_code == 200
    assert response.json() == {"job_id": "job-1", "deleted": 2}
    assert stub.calls == [("job-1", None, "https://example.com/hook")]


def test_delete_webhook_missing_identifier(monkeypatch):
    stub = StubJobManager()
    client = get_client(monkeypatch, stub)

    response = client.request("DELETE", "/jobs/job-1/webhooks", json={})

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert any("Provide id or url" in entry.get("msg", "") for entry in detail)


@pytest.mark.parametrize(
    "error,expected_status", [(KeyError("missing"), 404), (ValueError("bad"), 400)]
)
def test_delete_webhook_errors(monkeypatch, error, expected_status):
    stub = StubJobManager(error=error)
    client = get_client(monkeypatch, stub)

    response = client.request(
        "DELETE",
        "/jobs/job-x/webhooks",
        json={"id": 1},
    )

    assert response.status_code == expected_status


def test_artifact_highlight_page(monkeypatch, tmp_path):
    tile_path = tmp_path / "tile.png"
    tile_path.write_bytes(b"fake")

    class StubStore:
        def resolve_artifact(self, job_id: str, relative_path: str):
            assert job_id == "job-123"
            assert relative_path == "artifact/tiles/tile_0001.png"
            return tile_path

    monkeypatch.setattr(app_main, "store", StubStore())
    client = TestClient(app_main.app)

    response = client.get(
        "/jobs/job-123/artifact/highlight",
        params={"tile": "artifact/tiles/tile_0001.png", "y0": 5, "y1": 25},
    )

    assert response.status_code == 200
    assert "y=5 → y=25" in response.text


@pytest.fixture
async def real_webhook_api(tmp_path, monkeypatch, operator_network_settings):
    """Real persistence and signed HTTP delivery to an explicitly allowed local peer."""
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    settings = replace(
        operator_network_settings,
        webhook_secret="controlled-late-webhook-secret",
        ocr=replace(operator_network_settings.ocr, local_url=""),
    )
    manager = JobManager(
        store=store,
        runner=_fake_runner,
        webhook_sender=build_signed_webhook_sender(settings.webhook_secret),
    )
    monkeypatch.setattr(app_main, "store", store)
    monkeypatch.setattr(app_main, "JOB_MANAGER", manager)
    monkeypatch.setattr(app_main, "settings", settings)
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_main.app), base_url="http://api.local"
        ) as client:
            yield client, store, manager
    finally:
        await manager.shutdown()
        await store.aclose()


def _completed_job(store, job_id, *, state="DONE", owner=None, journal=True):
    store.allocate_run(
        job_id=job_id,
        url="https://example.com/completion",
        owner=owner,
        started_at=datetime.now(timezone.utc),
    )
    if owner is not None:
        with store.session() as session:
            session.add(ResourceOwner(resource=f"job:{job_id}", owner_key=owner))
            session.commit()
    store.update_status(job_id=job_id, status=state, finished_at=datetime.now(timezone.utc))
    if journal:
        return store.append_job_event(
            job_id=job_id,
            owner=owner,
            entry={
                "event": "snapshot",
                "timestamp": "2026-12-11T01:02:03+00:00",
                "snapshot": {
                    "id": job_id,
                    "url": "https://example.com/completion",
                    "state": state,
                    "progress": {"done": 7, "total": 7},
                    "tags": ["original-completion"],
                },
            },
        )
    return None


def _assert_signed_completion(request, delivery, event):
    assert request["request"].startswith("POST ")
    assert request["headers"]["x-mdwb-delivery-id"] == delivery.id
    assert hmac.compare_digest(
        request["headers"]["x-mdwb-signature"],
        "v1="
        + hmac.new(b"controlled-late-webhook-secret", request["body"], hashlib.sha256).hexdigest(),
    )
    assert "authorization" not in request["headers"]
    assert "x-api-key" not in request["headers"]
    assert json.loads(request["body"]) == {
        "delivery_id": delivery.id,
        "job_id": delivery.job_id,
        "state": delivery.state,
        "event_sequence": event["sequence"],
        "timestamp": event["timestamp"],
        "snapshot": event["snapshot"],
    }


async def test_cache_hit_webhook_catches_up_once_with_original_signed_completion(real_webhook_api):
    client, store, manager = real_webhook_api
    first = await client.post("/jobs", json={"url": "https://example.com/cached-webhook"})
    assert first.status_code == 202
    await manager._tasks[first.json()["id"]]
    await manager.flush_events()
    cached = await client.post("/jobs", json={"url": "https://example.com/cached-webhook"})
    assert cached.status_code == 202
    job = cached.json()
    assert job["state"] == "DONE" and job["cache_hit"] is True
    job_id = job["id"]
    await manager.flush_events()
    original = next(
        event
        for event in store.read_job_events(job_id, owner=None)
        if event.get("event") == "snapshot" and event["snapshot"]["state"] == "DONE"
    )
    assert (
        await client.post(f"/jobs/{job_id}/tags", json={"tags": ["later-metadata"]})
    ).status_code == 200
    await manager.flush_events()
    async with _controlled_http() as (url, received):
        responses = await asyncio.gather(
            *(
                client.post(f"/jobs/{job_id}/webhooks", json={"url": url, "events": states})
                for states in (["DONE", "FAILED"], ["FAILED", "DONE", "DONE"], ["DONE", "FAILED"])
            )
        )
        assert all(response.status_code == 202 for response in responses)
        assert responses[0].json() == {"job_id": job_id, "registered": True}
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(received) == 1
        assert len(store.list_webhooks(job_id)) == 1
        rows, total = store.list_webhook_deliveries(job_id)
        assert total == 1 and rows[0].status == "delivered" and rows[0].attempts == 1
        _assert_signed_completion(received[0], rows[0], original)

        assert (
            await client.post(f"/jobs/{job_id}/tags", json={"tags": ["after-delivery"]})
        ).status_code == 200
        await manager.wait_for_webhooks(timeout_s=3)
        receipts = await client.get(f"/jobs/{job_id}/webhooks/deliveries")
        assert receipts.status_code == 200 and receipts.json()["total"] == 1
        assert len(received) == 1


@pytest.mark.parametrize("state", ["DONE", "FAILED", "CANCELLED"])
async def test_cold_terminal_webhook_registration_wakes_signed_delivery(real_webhook_api, state):
    client, store, manager = real_webhook_api
    job_id = f"cold-{state.lower()}"
    original = _completed_job(store, job_id, state=state)
    assert manager._snapshots == {} and manager._webhook_dispatcher is None
    async with _controlled_http() as (url, received):
        payload = {"url": url, **({"events": [state]} if state == "CANCELLED" else {})}
        response = await client.post(f"/jobs/{job_id}/webhooks", json=payload)
        assert response.status_code == 202
        assert manager._webhook_service and manager._snapshots == {}
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(received) == 1
        delivery = store.list_webhook_deliveries(job_id)[0][0]
        assert delivery.status == "delivered" and delivery.owner_key is None
        _assert_signed_completion(received[0], delivery, original)
        assert [
            event
            for event in store.read_job_events(job_id, owner=None)
            if event["event"] == "snapshot"
        ] == [original]


async def test_terminal_signed_callback_preserves_persisted_owner(real_webhook_api, monkeypatch):
    client, store, manager = real_webhook_api
    settings = replace(
        app_main.settings, REQUIRE_API_KEY=True, NETWORK_TRUSTED_OWNERS=("owner:alice",)
    )
    monkeypatch.setattr(app_main, "settings", settings)
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
    original = _completed_job(store, "owned-terminal", owner="owner:alice")
    async with _controlled_http() as (url, received):
        response = await client.post(
            "/jobs/owned-terminal/webhooks",
            headers={settings.API_KEY_HEADER: alice},
            json={"url": url},
        )
        assert response.status_code == 202
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(received) == 1
        row = store.list_webhook_deliveries("owned-terminal")[0][0]
        assert row.owner_key == "owner:alice" and row.status == "delivered"
        _assert_signed_completion(received[0], row, original)


async def test_deleted_terminal_job_cannot_register_from_stale_snapshot(real_webhook_api):
    client, store, manager = real_webhook_api
    created = await client.post("/jobs", json={"url": "https://example.com/deleted-hook"})
    job_id = created.json()["id"]
    await manager._tasks[job_id]
    await manager.flush_events()
    assert manager._snapshots[job_id]["state"] == "DONE"
    # A second process can purge database metadata while this API still caches
    # the completed snapshot. Persisted admission history must not revive it.
    assert store.delete_run(job_id)
    assert store.read_local_admission(job_id=job_id, owner=None) is None
    response = await client.post(
        f"/jobs/{job_id}/webhooks",
        json={"url": "https://example.com/no-callback", "events": ["DONE"]},
    )
    assert response.status_code == 404
    assert manager._pending_webhooks == {} and manager._webhooks == {}


async def test_registration_replays_only_matching_terminal_state(real_webhook_api):
    client, store, manager = real_webhook_api
    _completed_job(store, "failed-job", state="FAILED")
    store.allocate_run(
        job_id="active-job", url="https://example.com/active", started_at=datetime.now(timezone.utc)
    )
    entry = {
        "event": "snapshot",
        "timestamp": "2026-12-11T01:02:03+00:00",
        "snapshot": {"state": "OCR_WAITING", "progress": {"done": 1, "total": 3}},
    }
    store.append_job_event(job_id="active-job", owner=None, entry=entry)
    async with _controlled_http() as (url, received):
        for job_id, events in (("failed-job", ["DONE"]), ("active-job", ["OCR_WAITING"])):
            response = await client.post(
                f"/jobs/{job_id}/webhooks", json={"url": url, "events": events}
            )
            assert response.status_code == 202
            assert store.list_webhook_deliveries(job_id) == ([], 0)
        current = store.append_job_event(job_id="active-job", owner=None, entry=entry)
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(received) == 1
        delivery = store.list_webhook_deliveries("active-job")[0][0]
        _assert_signed_completion(received[0], delivery, current)


async def test_terminal_registration_refuses_full_outbox_atomically_and_can_retry(
    real_webhook_api, monkeypatch
):
    client, store, manager = real_webhook_api
    _completed_job(store, "occupied-job")
    original = _completed_job(store, "waiting-job")
    monkeypatch.setattr(store_module, "WEBHOOK_BACKLOG_LIMIT", 1)
    async with _controlled_http() as (url, received):
        store.register_webhook(job_id="occupied-job", url=url, events=["DONE"])
        assert store.pending_webhook_deliveries() == 1
        response = await client.post(
            "/jobs/waiting-job/webhooks", json={"url": url, "events": ["DONE"]}
        )
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert response.json()["detail"] == "webhook-backlog-full"
        assert store.list_webhooks("waiting-job") == []
        assert store.list_webhook_deliveries("waiting-job") == ([], 0)
        assert store.read_job_events("waiting-job", owner=None) == [original]

        manager.start_webhook_dispatcher()
        await manager.wait_for_webhooks(timeout_s=3)
        retried = await client.post(
            "/jobs/waiting-job/webhooks", json={"url": url, "events": ["DONE"]}
        )
        assert retried.status_code == 202
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(received) == 2
        delivery = store.list_webhook_deliveries("waiting-job")[0][0]
        _assert_signed_completion(received[1], delivery, original)
        monkeypatch.setattr(store_module, "WEBHOOK_BACKLOG_LIMIT", 0)
        duplicate = await client.post(
            "/jobs/waiting-job/webhooks", json={"url": url, "events": ["DONE", "DONE"]}
        )
        assert duplicate.status_code == 202
        assert len(store.list_webhooks("waiting-job")) == 1
        assert store.list_webhook_deliveries("waiting-job")[1] == 1


async def test_terminal_registration_without_journal_refuses_until_history_commits(
    real_webhook_api,
):
    client, store, manager = real_webhook_api
    _completed_job(store, "missing-history", journal=False)
    async with _controlled_http() as (url, received):
        response = await client.post(
            "/jobs/missing-history/webhooks", json={"url": url, "events": ["DONE"]}
        )
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert response.json()["detail"] == "terminal-event-unavailable"
        assert store.list_webhooks("missing-history") == []
        assert store.list_webhook_deliveries("missing-history") == ([], 0)
        original = store.append_job_event(
            job_id="missing-history",
            owner=None,
            entry={
                "event": "snapshot",
                "timestamp": "2026-12-11T01:02:03+00:00",
                "snapshot": {"state": "DONE", "id": "missing-history"},
            },
        )
        retried = await client.post(
            "/jobs/missing-history/webhooks", json={"url": url, "events": ["DONE"]}
        )
        assert retried.status_code == 202
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(received) == 1
        _assert_signed_completion(
            received[0], store.list_webhook_deliveries("missing-history")[0][0], original
        )


async def test_terminal_subscription_rolls_back_when_delivery_commit_fails(
    real_webhook_api, monkeypatch
):
    client, store, manager = real_webhook_api
    original = _completed_job(store, "atomic-registration")
    enqueue = store._enqueue_webhooks_in_session

    def interrupted(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise RuntimeError("controlled outbox interruption")

    async with _controlled_http() as (url, received):
        with monkeypatch.context() as patch:
            patch.setattr(store, "_enqueue_webhooks_in_session", interrupted)
            with pytest.raises(RuntimeError, match="controlled outbox interruption"):
                store.register_webhook(job_id="atomic-registration", url=url, events=["DONE"])
        assert store.list_webhooks("atomic-registration") == []
        assert store.list_webhook_deliveries("atomic-registration") == ([], 0)
        assert store.read_job_events("atomic-registration", owner=None) == [original]
        response = await client.post(
            "/jobs/atomic-registration/webhooks", json={"url": url, "events": ["DONE"]}
        )
        assert response.status_code == 202
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(received) == 1


@pytest.mark.parametrize("order", ["registration-first", "completion-first", "concurrent"])
async def test_registration_completion_race_owns_one_original_delivery(real_webhook_api, order):
    client, store, manager = real_webhook_api
    job_id = "racing-completion"
    store.allocate_run(
        job_id=job_id, url="https://example.com/race", started_at=datetime.now(timezone.utc)
    )
    barrier = Barrier(2)
    registered, completed = Event(), Event()

    def complete():
        barrier.wait(timeout=3)
        if order == "registration-first":
            assert registered.wait(3)
        store.update_status(job_id=job_id, status="DONE")
        event = store.append_job_event(
            job_id=job_id,
            owner=None,
            entry={
                "event": "snapshot",
                "timestamp": "2026-12-11T01:02:03+00:00",
                "snapshot": {"state": "DONE", "id": job_id},
            },
        )
        completed.set()
        return event

    async with _controlled_http() as (url, received):

        def register():
            barrier.wait(timeout=3)
            if order == "completion-first":
                assert completed.wait(3)
            try:
                return store.register_webhook(job_id=job_id, url=url, events=["DONE"])
            except WebhookRegistrationUnavailableError as exc:
                assert str(exc) == "terminal-event-unavailable"
                return None
            finally:
                registered.set()

        original, _ = await asyncio.gather(asyncio.to_thread(complete), asyncio.to_thread(register))
        response = await client.post(
            f"/jobs/{job_id}/webhooks", json={"url": url, "events": ["DONE"]}
        )
        assert response.status_code == 202
        await manager.wait_for_webhooks(timeout_s=3)
        assert len(store.list_webhooks(job_id)) == 1
        rows, total = store.list_webhook_deliveries(job_id)
        assert total == len(received) == 1
        assert rows[0].attempts == 1
        _assert_signed_completion(received[0], rows[0], original)


@pytest.mark.parametrize("old_status", ["delivered", "cancelled"])
@pytest.mark.parametrize("same_url", [False, True])
async def test_unsubscribe_then_subscribe_has_new_identity_and_preserves_receipts(
    real_webhook_api, old_status, same_url
):
    client, store, manager = real_webhook_api
    original = _completed_job(store, "resubscribed-job")
    async with _controlled_http() as (url, received):
        old_hook = store.register_webhook(job_id="resubscribed-job", url=url, events=["DONE"])
        if old_status == "delivered":
            manager.start_webhook_dispatcher()
            await manager.wait_for_webhooks(timeout_s=3)
        assert store.delete_webhooks(job_id="resubscribed-job", webhook_id=old_hook.id) == 1
        old_receipt = store.list_webhook_deliveries("resubscribed-job")[0][0]
        assert old_receipt.status == old_status
        callback = url if same_url else f"{url}/new-subscription"
        response = await client.post(
            "/jobs/resubscribed-job/webhooks", json={"url": callback, "events": ["DONE"]}
        )
        assert response.status_code == 202
        await manager.wait_for_webhooks(timeout_s=3)
        hook = store.list_webhooks("resubscribed-job")[0]
        assert hook.id != old_hook.id
        rows, total = store.list_webhook_deliveries("resubscribed-job")
        assert total == 2
        preserved = next(row for row in rows if row.id == old_receipt.id)
        current = next(row for row in rows if row.webhook_id == hook.id)
        assert preserved.status == old_status and preserved.attempts == old_receipt.attempts
        assert current.status == "delivered" and current.attempts == 1
        assert len(received) == (2 if old_status == "delivered" else 1)
        _assert_signed_completion(received[-1], current, original)


@pytest.mark.parametrize("revoke", [False, True])
async def test_terminal_registration_rechecks_owner_inside_write(
    real_webhook_api, monkeypatch, revoke
):
    client, store, manager = real_webhook_api
    settings = replace(
        app_main.settings, REQUIRE_API_KEY=True, NETWORK_TRUSTED_OWNERS=("owner:alice",)
    )
    monkeypatch.setattr(app_main, "settings", settings)
    monkeypatch.setattr(jobs_module, "global_settings", settings)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    original = _completed_job(store, "private-completion", owner="owner:alice")
    manager._snapshots["private-completion"] = original["snapshot"]
    register = store.register_webhook

    def revoke_before_write(**kwargs):
        with store.session() as session:
            grant = session.get(ResourceOwner, "job:private-completion")
            assert grant is not None
            if revoke:
                session.delete(grant)
            else:
                grant.owner_key = "owner:bob"
                session.add(grant)
            session.commit()
        return register(**kwargs)

    async with _controlled_http() as (url, received):
        forbidden = await client.post(
            "/jobs/private-completion/webhooks",
            headers={settings.API_KEY_HEADER: bob},
            json={"url": url, "events": ["DONE"]},
        )
        assert forbidden.status_code == 404
        monkeypatch.setattr(store, "register_webhook", revoke_before_write)
        refused = await client.post(
            "/jobs/private-completion/webhooks",
            headers={settings.API_KEY_HEADER: alice},
            json={"url": url, "events": ["DONE"]},
        )
        assert refused.status_code == 404
        assert store.list_webhooks("private-completion") == []
        assert store.list_webhook_deliveries("private-completion") == ([], 0)
        assert manager._pending_webhooks == {} and manager._webhooks == {}
        assert received == []


@pytest.mark.parametrize("shutdown", [False, True])
async def test_terminal_registration_retains_writer_until_cancellation_drains(
    real_webhook_api, monkeypatch, shutdown
):
    client, store, manager = real_webhook_api
    original = _completed_job(store, "held-registration")
    entered, release, finished = Event(), Event(), Event()
    register = store.register_webhook

    def held_write(**kwargs):
        entered.set()
        try:
            assert release.wait(5), "registration writer was not released"
            return register(**kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(store, "register_webhook", held_write)
    request = None
    async with _controlled_http() as (url, received):
        try:
            request = asyncio.create_task(
                client.post(
                    "/jobs/held-registration/webhooks", json={"url": url, "events": ["DONE"]}
                )
            )
            assert await asyncio.to_thread(entered.wait, 2)
            assert manager._admission_tasks
            if shutdown:
                with pytest.raises(JobShutdownTimeout):
                    await manager.shutdown(timeout_s=0.01)
                assert not manager.shutdown_complete
            else:
                request.cancel()
                await asyncio.sleep(0)
                request.cancel()
            assert not request.done() and not finished.is_set()
            release.set()
            if shutdown:
                response = await asyncio.wait_for(request, 3)
                assert response.status_code == 503
                assert response.json()["detail"] == "webhook-service-unavailable"
            else:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(request, 3)
            assert finished.is_set() and manager._admission_tasks == set()
            assert len(store.list_webhooks("held-registration")) == 1
            if shutdown:
                await manager.wait_closed()
                assert manager.shutdown_complete
                recovery = JobManager(store=store, webhook_sender=manager._webhook_sender)
                try:
                    recovery.start_webhook_dispatcher()
                    await recovery.wait_for_webhooks(timeout_s=3)
                finally:
                    await recovery.shutdown()
            else:
                await manager.wait_for_webhooks(timeout_s=3)
            assert len(received) == 1
            _assert_signed_completion(
                received[0], store.list_webhook_deliveries("held-registration")[0][0], original
            )
        finally:
            release.set()
            if request is not None:
                await asyncio.gather(request, return_exceptions=True)
