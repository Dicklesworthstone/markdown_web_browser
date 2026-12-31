"""Durable HTTP admission receipts across replicas, cancellation, and retries."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app import jobs, main
from app.auth import ResourceOwner, claim_resource, create_api_key, queued_owner
from app.crawler import CrawlOrchestrator
from app.jobs import JobManager
from app.schemas import BatchJobRequest, CrawlRequest, JobCreateRequest
from app.store import DispatchCapacityError, StorageConfig, Store
from tests.test_job_manager import _fake_runner


_BODY = {"url": "https://example.com/admission", "reuse_cache": False}


@pytest.fixture
async def capture_api(tmp_path, monkeypatch):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    stores, managers = [], []
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def runner(**kwargs):
        calls.append(kwargs["job_id"])
        entered.set()
        await release.wait()
        return await _fake_runner(**kwargs)

    def reopen(*, active=4, waiting=8, dispatch_queue=None):
        store = Store(config)
        manager = JobManager(
            store=store,
            runner=runner,
            max_active_jobs=active,
            max_waiting_jobs=waiting,
            dispatch_queue=dispatch_queue,
        )
        stores.append(store)
        managers.append(manager)
        return manager

    manager = reopen()
    settings = replace(
        main.settings,
        REQUIRE_API_KEY=False,
        storage=replace(main.settings.storage, profiles_root=tmp_path / "profiles"),
        ocr=replace(
            main.settings.ocr,
            backend="auto",
            model="olmOCR-2-7B-1025-FP8",
            local_url=None,
            local_autostart=False,
            remote_provider=None,
        ),
    )
    monkeypatch.setenv("REQUIRE_API_KEY", "false")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(main, "store", manager.store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app),
        base_url="http://test",
    ) as client:
        try:
            yield SimpleNamespace(
                store=manager.store,
                manager=manager,
                client=client,
                calls=calls,
                entered=entered,
                release=release,
                reopen=reopen,
            )
        finally:
            release.set()
            for active_manager in managers:
                await active_manager.shutdown()
            for store in stores:
                await store.aclose()


async def _state(manager, job_id, expected, *, owner=None):
    async with asyncio.timeout(5):
        while True:
            with queued_owner(owner):
                await manager.restore_job_history(job_id)
                snapshot = await asyncio.to_thread(manager.get_snapshot, job_id)
            if snapshot is not None and snapshot["state"] == expected:
                return snapshot
            await asyncio.sleep(0.02)


def _counts(store):
    with store.engine.connect() as connection:
        return {
            "runs": connection.exec_driver_sql("SELECT count(*) FROM runs").scalar_one(),
            "dispatches": connection.exec_driver_sql(
                "SELECT count(*) FROM capture_dispatch"
            ).scalar_one(),
            "receipts": connection.exec_driver_sql(
                "SELECT count(*) FROM capture_admission_receipts"
            ).scalar_one(),
        }


def _assert_one_admission(store, job_id, *, owner=None):
    with store.engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM capture_admission_receipts WHERE job_id=?",
                (job_id,),
            ).scalar_one()
            == 1
        )
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM capture_dispatch WHERE job_id=?",
                (job_id,),
            ).scalar_one()
            == 1
        )
    events = store.read_job_events(job_id, owner=owner)
    assert sum(event.get("snapshot", {}).get("state") == "QUEUED" for event in events) == 1


async def test_concurrent_public_retries_admit_and_execute_one_capture(capture_api):
    api = capture_api
    responses = await asyncio.gather(
        *(api.client.post("/jobs", headers={"Idempotency-Key": "!"}, json=_BODY) for _ in range(6))
    )
    assert all(response.status_code == 202 for response in responses), [
        response.text for response in responses
    ]
    identities = {response.json()["id"] for response in responses}
    assert len(identities) == 1
    job_id = identities.pop()
    await asyncio.wait_for(api.entered.wait(), 3)
    assert api.calls == [job_id]
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}
    _assert_one_admission(api.store, job_id)
    api.release.set()
    await _state(api.manager, job_id, "DONE")
    await api.manager.wait_for_job_cleanup(job_id)
    replay = await api.client.post("/jobs", headers={"Idempotency-Key": "!"}, json=_BODY)
    assert replay.status_code == 202 and replay.json()["id"] == job_id
    assert replay.json()["state"] == "DONE"
    events = api.store.read_job_events(job_id, owner=None)
    assert sum(event.get("snapshot", {}).get("state") == "DONE" for event in events) == 1
    assert api.calls == [job_id]


@pytest.mark.parametrize("keyed", [True, False])
async def test_submission_hooks_cover_the_first_event_and_an_immediate_cache_hit(
    capture_api, keyed
):
    api = capture_api
    api.release.set()
    body = {**_BODY, "reuse_cache": True}
    source = await api.client.post("/jobs", json=body)
    source_id = source.json()["id"]
    await _state(api.manager, source_id, "DONE")
    await api.manager.wait_for_job_cleanup(source_id)
    sent = []

    async def sender(url, payload):
        sent.append((url, payload))

    api.manager._webhook_sender = sender
    callback = "https://hooks.example/complete?token=private-callback"
    body["webhooks"] = [
        {"url": "https://hooks.example/admitted", "events": ["QUEUED"]},
        {"url": callback},
    ]
    headers = {"Idempotency-Key": "immediate-webhook"} if keyed else {}
    response = await api.client.post("/jobs", headers=headers, json=body)
    assert response.status_code == 202, response.text
    target = response.json()["id"]
    result = await _state(api.manager, target, "DONE")
    assert result["cache_hit"] and result["cache_source_job_id"] == source_id
    await api.manager.wait_for_job_cleanup(target)
    await api.manager.wait_for_webhooks()
    assert api.calls == [source_id]
    assert {url: payload["state"] for url, payload in sent} == {
        "https://hooks.example/admitted": "QUEUED",
        callback: "DONE",
    }
    assert len(sent) == 2
    events = api.store.read_job_events(target, owner=None)
    for _, payload in sent:
        assert payload["job_id"] == target
        assert payload["snapshot"] == events[payload["event_sequence"]]["snapshot"]
        if payload["state"] == "QUEUED":
            assert payload["event_sequence"] == 0
    assert api.store.list_webhooks(source_id) == []
    assert len(api.store.list_webhooks(target)) == 2
    saved = api.store.fetch_dispatch(job_id=target, owner=None)
    assert saved is not None and "webhooks" not in saved[0]
    assert "private-callback" not in response.text + json.dumps(events) + json.dumps(saved)
    receipts = await api.client.get(f"/jobs/{target}/webhooks/deliveries")
    assert receipts.status_code == 200 and receipts.json()["total"] == 2
    assert {row["status"] for row in receipts.json()["deliveries"]} == {"delivered"}
    assert "private-callback" not in receipts.text


async def test_submission_webhook_retry_restores_job_without_duplicate_or_resurrected_hooks(
    capture_api,
    monkeypatch,
):
    api = capture_api
    headers = {"Idempotency-Key": "hooks-once"}
    hook = {"url": "https://hooks.example/done", "events": ["DONE"]}
    body = {**_BODY, "webhooks": [hook]}
    attempts = await asyncio.gather(
        *(api.client.post("/jobs", headers=headers, json=body) for _ in range(4))
    )
    assert {response.status_code for response in attempts} == {202}
    ids = {response.json()["id"] for response in attempts}
    assert len(ids) == 1
    job_id = ids.pop()
    await asyncio.wait_for(api.entered.wait(), 3)
    peer = api.reopen()
    monkeypatch.setattr(main, "store", peer.store)
    monkeypatch.setattr(main, "JOB_MANAGER", peer)
    assert len(peer.store.list_webhooks(job_id)) == 1
    equivalent = await api.client.post(
        "/jobs",
        headers=headers,
        json={**body, "webhooks": [hook, {**hook, "events": ["DONE", "DONE"]}]},
    )
    assert equivalent.status_code == 202 and equivalent.json()["id"] == job_id
    assert len(peer.store.list_webhooks(job_id)) == 1
    for changed in (
        [],
        [{**hook, "events": ["FAILED"]}],
        [{**hook, "url": "https://other.example"}],
    ):
        conflict = await api.client.post(
            "/jobs", headers=headers, json={**body, "webhooks": changed}
        )
        assert conflict.status_code == 409, conflict.text
    removed = await api.client.request(
        "DELETE",
        f"/jobs/{job_id}/webhooks",
        json={"url": hook["url"]},
    )
    assert removed.status_code == 200 and removed.json()["deleted"] == 1
    replay = await api.client.post("/jobs", headers=headers, json=body)
    assert replay.status_code == 202 and replay.json()["id"] == job_id
    assert peer.store.list_webhooks(job_id) == []
    api.release.set()
    await _state(api.manager, job_id, "DONE")
    assert peer.store.list_webhook_deliveries(job_id)[1] == 0
    assert api.calls == [job_id]


async def test_invalid_callback_set_rejects_the_entire_submission(capture_api):
    api = capture_api
    valid = {"url": "https://hooks.example/done"}
    for hooks, expected in (
        ([valid, {"url": "https://user:secret@hooks.example/path"}], 400),
        ([valid, {**valid, "events": ["BAD_STATE"]}], 400),
        ([valid] * 33, 422),
    ):
        response = await api.client.post("/jobs", json={**_BODY, "webhooks": hooks})
        assert response.status_code == expected, response.text
        assert "user:secret" not in response.text
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    assert api.calls == []


async def test_agent_navigation_pins_the_selected_link_and_recovers_a_lost_child_receipt(
    capture_api,
    monkeypatch,
):
    import shlex

    from typer.testing import CliRunner

    from app.schemas import AgentEnvelope
    from scripts import mdwb_cli

    api = capture_api
    api.release.set()
    source = (await api.client.post("/jobs", json=_BODY)).json()["id"]
    await _state(api.manager, source, "DONE")
    await api.manager.wait_for_job_cleanup(source)
    links = [
        {"href": "/privacy", "text": "Privacy", "source": "DOM"},
        {"href": "/fees", "text": "Annual fees", "source": "DOM"},
        {"href": "/wrong", "text": "Fee example", "source": "OCR"},
        {"href": "/costs?a=b&y=2", "text": "Fee schedule", "source": "DOM"},
    ]
    api.store.write_links(job_id=source, links=links)
    loop = asyncio.get_running_loop()
    admissions = []

    # Keep the actual API and its background workers on their owning loop.
    # Only the response after the first successful child admission is lost.
    def exchange(request: httpx.Request) -> httpx.Response:
        response = asyncio.run_coroutine_threadsafe(
            api.client.request(
                request.method,
                str(request.url),
                headers=request.headers,
                content=request.content,
            ),
            loop,
        ).result(timeout=10)
        if request.method == "POST" and request.url.path == "/jobs":
            admissions.append((request.headers["Idempotency-Key"], response.json()["id"]))
            if len(admissions) == 1:
                raise httpx.ReadError("Receipt lost after commit", request=request)
        return httpx.Response(response.status_code, content=response.content)

    monkeypatch.setattr(
        mdwb_cli, "_resolve_settings", lambda base: SimpleNamespace(base_url="http://test")
    )
    monkeypatch.setattr(
        mdwb_cli,
        "_client_ctx",
        lambda *a, **kw: httpx.Client(
            base_url="http://test",
            transport=httpx.MockTransport(exchange),
        ),
    )
    runner = CliRunner()

    async def invoke(command: str, expected: int = 0) -> AgentEnvelope:
        result = await asyncio.to_thread(runner.invoke, mdwb_cli.cli, shlex.split(command)[1:])
        assert result.exit_code == expected, (result.output, result.exception)
        return AgentEnvelope.model_validate_json(result.stdout)

    first = await invoke(f"mdwb agent links {source} --query fee --source dom --limit 1")
    assert first.data["total"] == 2 and first.data["links"][0]["index"] == 1
    second = await invoke(next(cmd for cmd in first.next_actions if shlex.split(cmd)[2] == "links"))
    assert second.data["links"][0]["index"] == 3 and second.data["next_offset"] is None
    follow = next(cmd for cmd in second.next_actions if shlex.split(cmd)[2] == "follow")
    assert "/costs" not in follow and second.data["links_sha256"] in follow
    captured = await invoke(follow)
    child = captured.data["job_id"]
    assert captured.data["source_job_id"] == source
    assert captured.data["selected_link"]["index"] == 3
    assert captured.data["snapshot"]["url"] == "https://example.com/costs?a=b&y=2"
    assert captured.data["markdown"] == "Fixture article"
    assert admissions == [(captured.data["idempotency_key"], child)] * 2
    assert api.calls == [source, child]
    _assert_one_admission(api.store, child)

    # A mutation outside the filter also invalidates a saved follow action.
    api.store.write_links(job_id=source, links=[{**links[0], "href": "/unrelated"}, *links[1:]])
    refused = await invoke(follow, expected=1)
    assert refused.diagnostics.error and refused.diagnostics.error.code == "stale_links"
    assert len(admissions) == 2 and api.calls == [source, child]


async def test_independent_managers_share_one_owner_scoped_admission(capture_api):
    api = capture_api
    peer = api.reopen()
    request = JobCreateRequest.model_validate(_BODY)
    with queued_owner("owner:alice"):
        responses = await asyncio.gather(
            *(
                manager.create_job(request, owner="owner:alice", idempotency_key="two-replicas")
                for manager in (api.manager, peer, peer, api.manager)
            )
        )
    identities = {snapshot["id"] for snapshot in responses}
    assert len(identities) == 1
    job_id = identities.pop()
    await asyncio.wait_for(api.entered.wait(), 3)
    assert api.calls == [job_id]
    assert _counts(peer.store) == {"runs": 1, "dispatches": 1, "receipts": 1}
    with peer.store.session() as session:
        grant = session.get(ResourceOwner, f"job:{job_id}")
        assert grant is not None and grant.owner_key == "owner:alice"
    _assert_one_admission(peer.store, job_id, owner="owner:alice")
    api.release.set()
    await _state(peer, job_id, "DONE", owner="owner:alice")
    assert api.calls == [job_id]


async def test_reopened_api_replays_before_full_capacity_and_changed_configuration(
    capture_api, monkeypatch
):
    api = capture_api
    headers = {"Idempotency-Key": "reopen-full-queue"}
    first = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert first.status_code == 202, first.text
    job_id = first.json()["id"]
    await asyncio.wait_for(api.entered.wait(), 3)
    cold = api.reopen(active=1, waiting=0)
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    overflow = await api.client.post(
        "/jobs",
        headers={"Idempotency-Key": "different-operation"},
        json={**_BODY, "url": "https://example.com/overflow"},
    )
    assert overflow.status_code == 503 and overflow.headers["Retry-After"] == "1"

    def changed_configuration(*args, **kwargs):
        raise AssertionError("An existing receipt must not read new capture configuration")

    monkeypatch.setattr(jobs, "_build_capture_config", changed_configuration)
    monkeypatch.setattr(jobs, "bind_profile_snapshot", changed_configuration)
    monkeypatch.setattr(cold, "_find_reusable_cache", changed_configuration)
    replay = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert replay.status_code == 202 and replay.json()["id"] == job_id, replay.text
    assert api.calls == [job_id]
    assert _counts(cold.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


async def test_changed_request_or_operation_conflicts_without_new_work(capture_api):
    api = capture_api
    headers = {"Idempotency-Key": "~" * 200}
    first = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert first.status_code == 202, first.text
    job_id = first.json()["id"]
    for changes in (
        {"url": "https://example.com/other"},
        {"reuse_cache": True},
        {"tags": ["another-tag"]},
        {"profile_id": "another-login"},
        {"semantic_post_enabled": True},
        {"viewport_width": 900},
    ):
        response = await api.client.post("/jobs", headers=headers, json={**_BODY, **changes})
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "idempotency-key-conflict"
    other_operation = await api.client.post(f"/jobs/{job_id}/reprocess", headers=headers, json={})
    assert other_operation.status_code == 409, other_operation.text
    assert other_operation.json()["detail"]["code"] == "idempotency-key-conflict"
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


@pytest.mark.parametrize(
    "values",
    [
        [b""],
        [b" "],
        [b"two words"],
        [b"x" * 201],
        [b"tab\tkey"],
        [b"non-ascii-\xff"],
        [b"first", b"second"],
    ],
)
async def test_invalid_or_duplicate_header_is_rejected_before_admission(capture_api, values):
    api = capture_api
    headers = [(b"Idempotency-Key", value) for value in values]
    response = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert response.status_code == 400, response.text
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    assert api.calls == []


async def test_no_key_keeps_distinct_capture_admissions(capture_api):
    api = capture_api
    responses = await asyncio.gather(*(api.client.post("/jobs", json=_BODY) for _ in range(2)))
    assert all(response.status_code == 202 for response in responses)
    identities = {response.json()["id"] for response in responses}
    assert len(identities) == 2
    api.release.set()
    for job_id in identities:
        await _state(api.manager, job_id, "DONE")
    assert set(api.calls) == identities and len(api.calls) == 2
    assert _counts(api.store) == {"runs": 2, "dispatches": 2, "receipts": 0}


async def test_same_key_isolated_between_owners_and_shared_by_rotated_keys(
    capture_api, monkeypatch
):
    api = capture_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        rotated, _ = create_api_key(session, "Alice rotated", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)

    def headers(key):
        return {main.settings.API_KEY_HEADER: key, "Idempotency-Key": "shared-opaque-key"}

    denied = await api.client.post(
        "/jobs", headers={"Idempotency-Key": "shared-opaque-key"}, json=_BODY
    )
    assert denied.status_code == 401
    initial = await api.client.post("/jobs", headers=headers(alice), json=_BODY)
    foreign = await api.client.post("/jobs", headers=headers(bob), json=_BODY)
    replay = await api.client.post("/jobs", headers=headers(rotated), json=_BODY)
    assert initial.status_code == foreign.status_code == replay.status_code == 202
    alice_id, bob_id = initial.json()["id"], foreign.json()["id"]
    assert alice_id != bob_id and replay.json()["id"] == alice_id
    assert (await api.client.get(f"/jobs/{alice_id}", headers=headers(bob))).status_code == 404
    assert _counts(api.store) == {"runs": 2, "dispatches": 2, "receipts": 2}
    _assert_one_admission(api.store, alice_id, owner="owner:alice")
    _assert_one_admission(api.store, bob_id, owner="owner:bob")


async def test_replay_still_obeys_authenticated_rate_limit(capture_api, monkeypatch):
    api = capture_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        key, _ = create_api_key(session, "Limited owner", owner="limited", rate_limit=1)
    headers = {main.settings.API_KEY_HEADER: key, "Idempotency-Key": "one-request"}
    first = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert first.status_code == 202, first.text
    replay = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert replay.status_code == 429 and int(replay.headers["Retry-After"]) >= 1
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


async def test_cancelled_capture_replays_its_terminal_identity(capture_api):
    api = capture_api
    headers = {"Idempotency-Key": "cancelled-request"}
    first = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert first.status_code == 202, first.text
    job_id = first.json()["id"]
    await asyncio.wait_for(api.entered.wait(), 3)
    cancelled = await api.client.post(f"/jobs/{job_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    await _state(api.manager, job_id, "CANCELLED")
    await api.manager.wait_for_job_cleanup(job_id)
    replay = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert replay.status_code == 202 and replay.json()["id"] == job_id
    assert replay.json()["state"] == "CANCELLED"
    assert api.calls == [job_id]
    _assert_one_admission(api.store, job_id)
    assert (
        sum(
            event.get("snapshot", {}).get("state") == "CANCELLED"
            for event in api.store.read_job_events(job_id, owner=None)
        )
        == 1
    )


async def test_lost_http_receipt_reopens_the_original_job(capture_api, monkeypatch):
    api = capture_api
    admitted = []

    class DropReceipt(httpx.ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            await response.aread()
            assert response.status_code == 202, response.text
            admitted.append(response.json()["id"])
            await response.aclose()
            raise httpx.ReadError("The admitted response was lost", request=request)

    headers = {"Idempotency-Key": "lost-receipt"}
    async with httpx.AsyncClient(
        transport=DropReceipt(app=main.app), base_url="http://test"
    ) as lost:
        with pytest.raises(httpx.ReadError, match="response was lost"):
            await lost.post("/jobs", headers=headers, json=_BODY)
    assert len(admitted) == 1
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    replay = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert replay.status_code == 202 and replay.json()["id"] == admitted[0], replay.text
    api.release.set()
    await _state(cold, admitted[0], "DONE")
    assert api.calls == admitted
    assert _counts(cold.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


async def test_cancelled_admission_drains_committed_native_write_before_peer_retry(
    capture_api, monkeypatch
):
    api = capture_api
    entered, release, completed = Event(), Event(), Event()
    reserve = api.store.reserve_dispatch
    committed = []

    def gated_commit(**kwargs):
        result = reserve(**kwargs)
        committed.append(kwargs["job_id"])
        entered.set()
        assert release.wait(5), "the test must release the committed admission"
        completed.set()
        return result

    monkeypatch.setattr(api.store, "reserve_dispatch", gated_commit)
    first = asyncio.create_task(
        api.manager.create_job(
            JobCreateRequest.model_validate(_BODY),
            idempotency_key="cancel-after-commit",
        )
    )
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert len(committed) == 1
        _assert_one_admission(api.store, committed[0])
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        cold = api.reopen()
        monkeypatch.setattr(main, "store", cold.store)
        monkeypatch.setattr(main, "JOB_MANAGER", cold)
        second = asyncio.create_task(
            api.client.post(
                "/jobs",
                headers={"Idempotency-Key": "cancel-after-commit"},
                json=_BODY,
            )
        )
        await asyncio.sleep(0.03)
        assert not first.done() and not completed.is_set() and not second.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 3)
        replay = await asyncio.wait_for(second, 3)
        assert replay.status_code == 202 and replay.json()["id"] == committed[0], replay.text
        assert completed.is_set()
        api.release.set()
        await _state(cold, committed[0], "DONE")
        assert api.calls == committed
        assert _counts(cold.store) == {"runs": 1, "dispatches": 1, "receipts": 1}
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )


async def test_failed_admission_rolls_back_receipt_and_same_key_can_retry(capture_api, monkeypatch):
    api = capture_api
    append = api.store._append_event_in_session

    def fail_event(*args, **kwargs):
        append(*args, **kwargs)
        args[0].flush()
        raise OSError("The initial event could not commit")

    monkeypatch.setattr(api.store, "_append_event_in_session", fail_event)
    headers = {"Idempotency-Key": "atomic-admission"}
    body = {**_BODY, "webhooks": [{"url": "https://hooks.example/queued", "events": ["QUEUED"]}]}
    refused = await api.client.post("/jobs", headers=headers, json=body)
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["code"] == "event-journal-unavailable"
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    with api.store.engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM webhooks").scalar_one() == 0
        assert (
            connection.exec_driver_sql("SELECT count(*) FROM webhook_deliveries").scalar_one() == 0
        )
    assert api.calls == []
    monkeypatch.setattr(api.store, "_append_event_in_session", append)
    sent = []

    async def sender(url, payload):
        sent.append(payload["state"])

    api.manager._webhook_sender = sender
    accepted = await api.client.post("/jobs", headers=headers, json=body)
    assert accepted.status_code == 202, accepted.text
    _assert_one_admission(api.store, accepted.json()["id"])
    await api.manager.wait_for_webhooks()
    assert sent == ["QUEUED"]


async def test_keyed_cache_hit_keeps_a_durable_dispatch_and_reusable_receipt(
    capture_api, monkeypatch
):
    api = capture_api
    api.release.set()
    body = {**_BODY, "reuse_cache": True}
    source = await api.client.post("/jobs", json=body)
    assert source.status_code == 202, source.text
    source_id = source.json()["id"]
    await _state(api.manager, source_id, "DONE")
    await api.manager.wait_for_job_cleanup(source_id)
    headers = {"Idempotency-Key": "cached-admission"}
    initial = await api.client.post("/jobs", headers=headers, json=body)
    assert initial.status_code == 202, initial.text
    target = initial.json()["id"]
    assert target != source_id
    result = await _state(api.manager, target, "DONE")
    await api.manager.wait_for_job_cleanup(target)
    assert result["cache_hit"] is True and result["cache_source_job_id"] == source_id
    assert api.calls == [source_id]
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    replay = await api.client.post("/jobs", headers=headers, json=body)
    assert replay.status_code == 202 and replay.json()["id"] == target
    assert replay.json()["cache_hit"] is True
    _assert_one_admission(cold.store, target)
    assert _counts(cold.store) == {"runs": 2, "dispatches": 2, "receipts": 1}


async def test_cold_cache_snapshot_uses_committed_identity_before_completion_publication(
    capture_api,
    monkeypatch,
):
    api = capture_api
    api.release.set()
    body = {**_BODY, "reuse_cache": True}
    source = await api.client.post("/jobs", json=body)
    assert source.status_code == 202, source.text
    source_id = source.json()["id"]
    await _state(api.manager, source_id, "DONE")
    await api.manager.wait_for_job_cleanup(source_id)
    entered, release = Event(), Event()
    update_status = api.store.update_status

    def hold_after_terminal_commit(**kwargs):
        result = update_status(**kwargs)
        status = getattr(kwargs["status"], "value", kwargs["status"])
        if kwargs["job_id"] != source_id and status == "DONE":
            entered.set()
            assert release.wait(5), "the cached completion publisher must be released"
        return result

    monkeypatch.setattr(api.store, "update_status", hold_after_terminal_commit)
    try:
        admitted = await api.client.post(
            "/jobs",
            headers={"Idempotency-Key": "cached-terminal-publication-window"},
            json=body,
        )
        assert admitted.status_code == 202, admitted.text
        target = admitted.json()["id"]
        assert target != source_id
        assert await asyncio.to_thread(entered.wait, 3)
        cold = api.reopen()
        record = cold.store.fetch_run(target)
        assert record is not None and record.status == "DONE" and record.cache_hit

        # A fresh process can see the committed run before its live publisher
        # has populated cache metadata or appended its terminal snapshot.
        snapshot = await asyncio.to_thread(cold.get_snapshot, target)
        assert snapshot is not None and snapshot["state"] == "DONE"
        assert snapshot["cache_hit"] is True and snapshot["cache_source_job_id"] == source_id
        await cold.restore_job_history(target)
        snapshots = cold.store.read_job_events(target, owner=None)
        recovered = snapshots[-1]
        assert recovered["data"]["reason"] == "terminal-record-recovery"
        assert recovered["snapshot"]["state"] == "DONE"
        assert recovered["snapshot"]["cache_hit"] is True
        assert recovered["snapshot"]["cache_source_job_id"] == source_id

        # An older reader may already have journaled DONE with the original
        # admission's false cache fields. Restoring it must still use the run.
        await asyncio.to_thread(
            cold.store.append_job_event,
            job_id=target,
            owner=None,
            entry={
                "event": "snapshot",
                "timestamp": recovered["timestamp"],
                "snapshot": {
                    **recovered["snapshot"],
                    "cache_hit": False,
                    "cache_source_job_id": None,
                },
            },
        )
        another = api.reopen()
        await another.restore_job_history(target)
        restored = await asyncio.to_thread(another.get_snapshot, target)
        assert restored is not None and restored["state"] == "DONE"
        assert restored["cache_hit"] is True and restored["cache_source_job_id"] == source_id
        assert (
            another.store.read_job_events(target, owner=None)[-1]["snapshot"]["cache_hit"] is False
        )
        assert not release.is_set() and api.calls == [source_id]
        release.set()
        await api.manager.wait_for_job_cleanup(target)
        terminal = await _state(api.manager, target, "DONE")
        assert terminal["cache_hit"] is True and terminal["cache_source_job_id"] == source_id
        assert api.calls == [source_id]
        assert _counts(api.store) == {"runs": 2, "dispatches": 2, "receipts": 1}
    finally:
        release.set()


@pytest.mark.parametrize("retired", ["deleted", "revoked"])
async def test_retired_admission_never_allocates_a_replacement(capture_api, monkeypatch, retired):
    api = capture_api
    api.release.set()
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        key, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
    headers = {main.settings.API_KEY_HEADER: key, "Idempotency-Key": "consumed-operation"}
    initial = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert initial.status_code == 202, initial.text
    job_id = initial.json()["id"]
    await _state(api.manager, job_id, "DONE", owner="owner:alice")
    await api.manager.wait_for_job_cleanup(job_id)
    with queued_owner("owner:alice"):
        record = api.store.fetch_run(job_id)
        assert record is not None
        artifact = api.store.resolve_artifact(job_id, "out.md")
        if retired == "deleted":
            assert api.store.delete_run(job_id)  # Database metadata only; artifacts are preserved.
        else:
            with api.store.session() as session:
                grant = session.get(ResourceOwner, f"job:{job_id}")
                assert grant is not None
                grant.owner_key = "owner:revoked"
                session.add(grant)
                session.commit()
    assert artifact.exists()
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    replay = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert replay.status_code in {404, 410}, replay.text
    if replay.status_code == 410:
        assert replay.json()["detail"]["code"] == "idempotency-result-unavailable"
    assert _counts(cold.store)["receipts"] == 1
    assert _counts(cold.store)["runs"] == (0 if retired == "deleted" else 1)
    assert api.calls == [job_id]


async def test_reprocess_key_reuses_frozen_source_receipt_and_rejects_changed_scope(
    capture_api,
    tmp_path,
    monkeypatch,
):
    from tests.test_job_reprocess import _saved_source

    api = capture_api
    request, source, _, digest = await _saved_source(tmp_path, monkeypatch, api.store)
    prepare = api.store.prepare_capture_source_admission
    copies = []

    def counted_copy(**kwargs):
        copies.append(kwargs["job_id"])
        return prepare(**kwargs)

    monkeypatch.setattr(api.store, "prepare_capture_source_admission", counted_copy)
    body = {"semantic_post_enabled": False, "semantic_post_max_chars": 25000}
    headers = {"Idempotency-Key": "frozen-reprocess"}
    responses = await asyncio.gather(
        *(api.client.post("/jobs/source/reprocess", headers=headers, json=body) for _ in range(3))
    )
    assert all(response.status_code == 202 for response in responses), [
        response.text for response in responses
    ]
    identities = {response.json()["new_job_id"] for response in responses}
    assert len(identities) == 1
    target = identities.pop()
    assert copies == [target]
    assert all(response.json()["source_checkpoint_sha256"] == digest for response in responses)
    await asyncio.wait_for(api.entered.wait(), 3)
    identity = api.store.capture_source_identity(job_id=target, owner=None)
    assert identity is not None
    assert identity["reprocess_source_sha256"] == digest
    assert identity["request"]["url"] == request.url and identity["request"]["tags"] == request.tags
    assert identity["request"]["semantic_post_enabled"] is False
    assert identity["request"]["semantic_post_max_chars"] == 25000
    frozen = api.store.read_capture_source(job_id=target, owner=None, request_identity=identity)
    assert frozen is not None and frozen.dom_snapshot == source.dom_snapshot
    assert [tile.png_bytes for tile in frozen.tiles] == [tile.png_bytes for tile in source.tiles]
    _assert_one_admission(api.store, target)
    cold = api.reopen()

    def no_new_source(*args, **kwargs):
        raise AssertionError("A reprocess replay must not read or copy its original source again")

    monkeypatch.setattr(cold, "_reprocess_job", no_new_source)
    monkeypatch.setattr(cold.store, "prepare_capture_source_admission", no_new_source)
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    replay = await api.client.post("/jobs/source/reprocess", headers=headers, json=body)
    assert replay.status_code == 202, replay.text
    assert replay.json()["original_job_id"] == "source" and replay.json()["new_job_id"] == target
    assert replay.json()["source_checkpoint_sha256"] == digest
    for path, changed in (
        ("/jobs/source/reprocess", {**body, "semantic_post_enabled": True}),
        (f"/jobs/{target}/reprocess", body),
        ("/jobs", {"url": request.url}),
    ):
        conflict = await api.client.post(path, headers=headers, json=changed)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "idempotency-key-conflict"
    assert copies == [target] and api.calls == [target]
    assert _counts(cold.store) == {"runs": 2, "dispatches": 1, "receipts": 1}


@pytest.mark.parametrize("retired_source", ["deleted", "revoked"])
async def test_reprocess_receipt_outlives_source_but_requires_its_target_grant(
    capture_api,
    tmp_path,
    monkeypatch,
    retired_source,
):
    from tests.test_job_reprocess import _saved_source

    api = capture_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    with queued_owner("owner:alice"):
        _, source, _, digest = await _saved_source(tmp_path, monkeypatch, api.store)
        claim_resource(api.store, "job:source")
    body = {"semantic_post_enabled": False}
    headers = {main.settings.API_KEY_HEADER: alice, "Idempotency-Key": "independent-source"}
    foreign = await api.client.post(
        "/jobs/source/reprocess",
        json=body,
        headers={main.settings.API_KEY_HEADER: bob, "Idempotency-Key": "foreign-source"},
    )
    assert foreign.status_code == 404, foreign.text
    initial = await api.client.post("/jobs/source/reprocess", headers=headers, json=body)
    assert initial.status_code == 202, initial.text
    target = initial.json()["new_job_id"]
    await asyncio.wait_for(api.entered.wait(), 3)
    with queued_owner("owner:alice"):
        if retired_source == "deleted":
            assert api.store.delete_run("source")  # Metadata only; no artifact files removed.
        else:
            with api.store.session() as session:
                grant = session.get(ResourceOwner, "job:source")
                assert grant is not None
                grant.owner_key = "owner:revoked"
                session.add(grant)
                session.commit()
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    replay = await api.client.post("/jobs/source/reprocess", headers=headers, json=body)
    assert replay.status_code == 202, replay.text
    assert replay.json()["new_job_id"] == target
    assert replay.json()["source_checkpoint_sha256"] == digest
    with queued_owner("owner:alice"):
        identity = cold.store.capture_source_identity(job_id=target, owner="owner:alice")
        assert identity is not None
        frozen = cold.store.read_capture_source(
            job_id=target,
            owner="owner:alice",
            request_identity=identity,
        )
        assert frozen is not None and frozen.dom_snapshot == source.dom_snapshot
        assert [tile.png_bytes for tile in frozen.tiles] == [
            tile.png_bytes for tile in source.tiles
        ]
    fresh = await api.client.post(
        "/jobs/source/reprocess",
        json=body,
        headers={**headers, "Idempotency-Key": "new-source-request"},
    )
    assert fresh.status_code == 404, fresh.text
    assert api.calls == [target]
    assert _counts(cold.store) == {
        "runs": 1 if retired_source == "deleted" else 2,
        "dispatches": 1,
        "receipts": 1,
    }
    api.release.set()
    await _state(cold, target, "DONE", owner="owner:alice")
    await api.manager.wait_for_job_cleanup(target)
    with cold.store.session() as session:
        grant = session.get(ResourceOwner, f"job:{target}")
        assert grant is not None
        grant.owner_key = "owner:revoked"
        session.add(grant)
        session.commit()
    unavailable = await api.client.post("/jobs/source/reprocess", headers=headers, json=body)
    assert unavailable.status_code == 410, unavailable.text
    assert unavailable.json()["detail"]["code"] == "idempotency-result-unavailable"
    assert api.calls == [target] and _counts(cold.store)["receipts"] == 1


async def test_concurrent_existing_receipts_reserve_local_recovery_capacity(
    capture_api, monkeypatch
):
    from app.queue import capture_writer_lock

    api = capture_api
    leases = []
    reserve = api.store.reserve_dispatch

    def reserve_behind_external_writer(**kwargs):
        result = reserve(**kwargs)
        lease = capture_writer_lock(api.store.db_path, kwargs["job_id"], retry_delay=1)
        lease.__enter__()
        leases.append(lease)
        return result

    monkeypatch.setattr(api.store, "reserve_dispatch", reserve_behind_external_writer)
    entries = []
    try:
        for index in range(2):
            body = {**_BODY, "url": f"https://example.com/recover-{index}"}
            headers = {"Idempotency-Key": f"recover-existing-{index}"}
            response = await api.client.post("/jobs", headers=headers, json=body)
            assert response.status_code == 202 and response.json()["state"] == "QUEUED", (
                response.text
            )
            entries.append((response.json()["id"], headers, body))
        assert api.calls == []
    finally:
        for lease in leases:
            lease.__exit__(None, None, None)
        monkeypatch.setattr(api.store, "reserve_dispatch", reserve)

    cold = api.reopen(active=1, waiting=0)
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    fetch = cold.store.fetch_dispatch
    entered, release = Event(), Event()
    fetches = []

    def gated_fetch(**kwargs):
        fetches.append(kwargs["job_id"])
        entered.set()
        assert release.wait(5), "the test must release the recovery handoff"
        return fetch(**kwargs)

    monkeypatch.setattr(cold.store, "fetch_dispatch", gated_fetch)
    first_id, first_headers, first_body = entries[0]
    second_id, second_headers, second_body = entries[1]
    first = asyncio.create_task(api.client.post("/jobs", headers=first_headers, json=first_body))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        second = asyncio.create_task(
            api.client.post("/jobs", headers=second_headers, json=second_body)
        )
        async with asyncio.timeout(3):
            while not second.done() and len(fetches) == 1:
                await asyncio.sleep(0.01)
        # Another saved receipt is readable while the first handoff is blocked,
        # but must not start a second handoff into a manager with one slot.
        assert second.done() and fetches == [first_id]
        second_response = await second
        assert second_response.status_code == 202 and second_response.json()["id"] == second_id
        assert not first.done() and api.calls == []
        release.set()
        first_response = await asyncio.wait_for(first, 3)
        assert first_response.status_code == 202 and first_response.json()["id"] == first_id
        await asyncio.wait_for(api.entered.wait(), 3)
        assert set(cold._dispatch_tasks) == {first_id}
        assert cold._occupied_jobs() == 1 and api.calls == [first_id]
        assert _counts(cold.store) == {"runs": 2, "dispatches": 2, "receipts": 2}
        api.release.set()
        await _state(cold, first_id, "DONE")
        await cold.wait_for_job_cleanup(first_id)
        resumed = await api.client.post("/jobs", headers=second_headers, json=second_body)
        assert resumed.status_code == 202 and resumed.json()["id"] == second_id
        await _state(cold, second_id, "DONE")
        assert api.calls == [first_id, second_id]
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )


async def test_lost_redis_acknowledgement_replays_saved_backend_and_delivery(
    capture_api, monkeypatch
):
    from unittest.mock import create_autospec

    from app.queue import JobQueue

    api = capture_api
    queue = create_autospec(JobQueue, instance=True)
    deliveries = []

    async def enqueue(name, **kwargs):
        deliveries.append((name, kwargs))
        if len(deliveries) == 1:
            raise ConnectionError("Redis admitted the delivery but its acknowledgement was lost")
        return kwargs["job_id"]

    queue.enqueue.side_effect = enqueue
    queue.needs_redelivery.return_value = True
    front = api.reopen(dispatch_queue=queue)
    monkeypatch.setattr(main, "store", front.store)
    monkeypatch.setattr(main, "JOB_MANAGER", front)
    headers = {"Idempotency-Key": "lost-redis-ack"}
    first = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert first.status_code == 202 and first.json()["state"] == "QUEUED", first.text
    job_id = first.json()["id"]
    assert front.store.dispatch_backend(job_id) == "redis"
    assert len(deliveries) == 1 and api.calls == []

    # Even an API process configured without Redis must not execute a saved
    # Redis dispatch locally when answering the original admission receipt.
    local = api.reopen()
    monkeypatch.setattr(main, "store", local.store)
    monkeypatch.setattr(main, "JOB_MANAGER", local)
    replay = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert replay.status_code == 202 and replay.json()["id"] == job_id, replay.text
    assert api.calls == [] and local._dispatch_tasks == {}

    cold = api.reopen(dispatch_queue=queue)
    await cold.recover_dispatches()
    assert len(deliveries) == 2 and deliveries[0] == deliveries[1]
    assert deliveries[1][1]["job_id"] == job_id and deliveries[1][1]["existing_ok"] is True
    assert cold.store.dispatch_backend(job_id) == "redis" and api.calls == []
    assert _counts(cold.store) == {"runs": 1, "dispatches": 1, "receipts": 1}
    _assert_one_admission(cold.store, job_id)


_BATCH_BODY: dict[str, Any] = {
    "urls": ["https://example.com/batch-first", "https://example.com/batch-second"],
    "reuse_cache": False,
    "tags": ["dataset:durable-batch"],
}


async def _batch_state(client, batch_id, expected, *, headers=None):
    async with asyncio.timeout(8):
        while True:
            response = await client.get(f"/batches/{batch_id}", headers=headers)
            assert response.status_code == 200, response.text
            result = response.json()
            if result["state"] == expected:
                return result
            await asyncio.sleep(0.02)


def _batch_item_ids(result, urls):
    assert isinstance(result["batch_id"], str) and result["batch_id"]
    assert result["submitted"] == len(urls)
    assert [item["index"] for item in result["items"]] == list(range(len(urls)))
    assert [item["url"] for item in result["items"]] == urls
    identities = [item["job_id"] for item in result["items"]]
    assert all(isinstance(job_id, str) and job_id for job_id in identities)
    assert len(set(identities)) == len(urls)
    return identities


def _assert_batch_children_once(store, identities, *, owner=None):
    with store.engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM batch_runs").scalar_one() == 1
        assert connection.exec_driver_sql("SELECT count(*) FROM batch_members").scalar_one() == len(
            identities
        )
        for job_id in identities:
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM capture_dispatch WHERE job_id=?",
                    (job_id,),
                ).scalar_one()
                == 1
            )
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM runs WHERE id=?",
                    (job_id,),
                ).scalar_one()
                == 1
            )
    for job_id in identities:
        events = store.read_job_events(job_id, owner=owner)
        assert sum(event.get("snapshot", {}).get("state") == "QUEUED" for event in events) == 1


@pytest.mark.parametrize("keyed", [True, False])
async def test_batch_preserves_auto_capture_mode_for_each_child(capture_api, monkeypatch, keyed):
    api = capture_api
    urls = ["https://example.com/document.PDF", "https://example.com/?format=.pdf"]
    headers = {"Idempotency-Key": "mixed-document-batch"} if keyed else {}
    observed = {}
    original = jobs._build_capture_config

    def capture_options(request, settings):
        config = original(request, settings)
        observed[request.url] = config.capture_mode
        return config

    monkeypatch.setattr(jobs, "_build_capture_config", capture_options)
    api.release.set()
    body = {**_BATCH_BODY, "urls": urls, "capture_mode": "auto"}
    response = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert response.is_success, response.text
    if keyed:
        await _batch_state(api.client, response.json()["batch_id"], "completed")
        changed = await api.client.post(
            "/jobs/batch",
            headers=headers,
            json={**body, "capture_mode": "pdf"},
        )
        assert changed.status_code == 409
    assert observed == dict.fromkeys(urls, "auto")


async def test_keyed_batch_drains_beyond_capture_capacity_and_preserves_duplicate_slots(
    capture_api,
    monkeypatch,
):
    api = capture_api
    bounded = api.reopen(active=1, waiting=0)
    monkeypatch.setattr(main, "store", bounded.store)
    monkeypatch.setattr(main, "JOB_MANAGER", bounded)
    urls = [*_BATCH_BODY["urls"], _BATCH_BODY["urls"][0], "https://example.com/batch-last"]
    body = {**_BATCH_BODY, "urls": urls}
    headers = {"Idempotency-Key": "larger-than-the-worker-queue"}
    admitted = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert admitted.status_code == 202, admitted.text
    initial = admitted.json()
    identities = _batch_item_ids(initial, urls)
    await asyncio.wait_for(api.entered.wait(), 3)
    running = await api.client.get(f"/batches/{initial['batch_id']}")
    assert running.status_code == 200, running.text
    snapshot = running.json()
    assert snapshot["state"] == "running" and snapshot["pending"] == len(urls) - 1
    assert snapshot["failed"] == snapshot["completed"] == 0
    assert sum(item["admission_status"] == "admitted" for item in snapshot["items"]) == 1
    assert len(api.calls) == 1 and _counts(bounded.store)["runs"] == 1
    assert _batch_item_ids(snapshot, urls) == identities

    api.release.set()
    completed = await _batch_state(api.client, initial["batch_id"], "completed")
    assert completed["completed"] == len(urls)
    assert completed["pending"] == completed["failed"] == completed["cancelled"] == 0
    assert all(item["state"] == "DONE" for item in completed["items"])
    assert _batch_item_ids(completed, urls) == identities
    assert set(api.calls) == set(identities) and len(api.calls) == len(identities)
    _assert_batch_children_once(bounded.store, identities)
    assert _counts(bounded.store) == {"runs": len(urls), "dispatches": len(urls), "receipts": 1}
    replay = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert replay.status_code == 202 and replay.json()["state"] == "completed", replay.text
    assert _batch_item_ids(replay.json(), urls) == identities


async def test_independent_managers_replay_one_batch_and_one_set_of_children(capture_api):
    api = capture_api
    peer = api.reopen()
    request = BatchJobRequest.model_validate(_BATCH_BODY)
    with queued_owner("owner:alice"):
        results = await asyncio.gather(
            *(
                manager.create_batch(request, idempotency_key="concurrent-batch")
                for manager in (api.manager, peer, api.manager, peer)
            )
        )
    assert len({result["batch_id"] for result in results}) == 1
    identities = _batch_item_ids(results[0], _BATCH_BODY["urls"])
    assert all(_batch_item_ids(result, _BATCH_BODY["urls"]) == identities for result in results)
    api.release.set()
    for job_id in identities:
        await _state(peer, job_id, "DONE", owner="owner:alice")
    assert set(api.calls) == set(identities) and len(api.calls) == len(identities)
    _assert_batch_children_once(peer.store, identities, owner="owner:alice")
    assert _counts(peer.store) == {
        "runs": len(identities),
        "dispatches": len(identities),
        "receipts": 1,
    }
    with peer.store.session() as session:
        grant = session.get(ResourceOwner, f"batch:{results[0]['batch_id']}")
        assert grant is not None and grant.owner_key == "owner:alice"


async def test_keyed_batch_fingerprints_full_ordered_request_and_operation(capture_api):
    api = capture_api
    headers = {"Idempotency-Key": "batch-payload-contract"}
    initial = await api.client.post("/jobs/batch", headers=headers, json=_BATCH_BODY)
    assert initial.status_code == 202, initial.text
    for changes in (
        {"urls": list(reversed(_BATCH_BODY["urls"]))},
        {"urls": _BATCH_BODY["urls"][:1]},
        {"urls": [*_BATCH_BODY["urls"], _BATCH_BODY["urls"][0]]},
        {"reuse_cache": True},
        {"profile_id": "another-login"},
        {"tags": ["dataset:different"]},
    ):
        response = await api.client.post(
            "/jobs/batch", headers=headers, json={**_BATCH_BODY, **changes}
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "idempotency-key-conflict"
    capture = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert capture.status_code == 409, capture.text
    assert capture.json()["detail"]["code"] == "idempotency-key-conflict"
    await asyncio.wait_for(api.entered.wait(), 3)
    child_id = api.calls[0]
    reprocess = await api.client.post(f"/jobs/{child_id}/reprocess", headers=headers, json={})
    assert reprocess.status_code == 409, reprocess.text
    assert reprocess.json()["detail"]["code"] == "idempotency-key-conflict"
    assert _counts(api.store)["receipts"] == 1


async def test_capture_key_cannot_be_reused_as_a_batch_key(capture_api):
    api = capture_api
    headers = {"Idempotency-Key": "capture-before-batch"}
    capture = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert capture.status_code == 202, capture.text
    batch = await api.client.post("/jobs/batch", headers=headers, json=_BATCH_BODY)
    assert batch.status_code == 409, batch.text
    assert batch.json()["detail"]["code"] == "idempotency-key-conflict"
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


@pytest.mark.parametrize(
    "values",
    [
        [b""],
        [b" "],
        [b"two words"],
        [b"x" * 201],
        [b"tab\tkey"],
        [b"non-ascii-\xff"],
        [b"first", b"second"],
    ],
)
async def test_batch_invalid_or_duplicate_header_cannot_admit_children(capture_api, values):
    api = capture_api
    response = await api.client.post(
        "/jobs/batch",
        headers=[(b"Idempotency-Key", value) for value in values],
        json=_BATCH_BODY,
    )
    assert response.status_code == 400, response.text
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    assert api.calls == []


async def test_lost_batch_http_receipt_reopens_the_same_ordered_children(capture_api, monkeypatch):
    api = capture_api
    receipts = []

    class DropBatchReceipt(httpx.ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            await response.aread()
            assert response.status_code == 202, response.text
            receipts.append(response.json())
            await response.aclose()
            raise httpx.ReadError("The admitted batch response was lost", request=request)

    headers = {"Idempotency-Key": "lost-batch-receipt"}
    async with httpx.AsyncClient(
        transport=DropBatchReceipt(app=main.app), base_url="http://test"
    ) as lost:
        with pytest.raises(httpx.ReadError, match="batch response was lost"):
            await lost.post("/jobs/batch", headers=headers, json=_BATCH_BODY)
    assert len(receipts) == 1
    identities = _batch_item_ids(receipts[0], _BATCH_BODY["urls"])
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    replay = await api.client.post("/jobs/batch", headers=headers, json=_BATCH_BODY)
    assert replay.status_code == 202, replay.text
    assert replay.json()["batch_id"] == receipts[0]["batch_id"]
    assert _batch_item_ids(replay.json(), _BATCH_BODY["urls"]) == identities
    api.release.set()
    await _batch_state(api.client, receipts[0]["batch_id"], "completed")
    assert set(api.calls) == set(identities) and len(api.calls) == len(identities)
    _assert_batch_children_once(cold.store, identities)


async def test_batch_parent_survives_restart_before_any_child_admission(capture_api, monkeypatch):
    api = capture_api
    attempted = Event()

    def temporary_capacity(**kwargs):
        attempted.set()
        raise DispatchCapacityError("Capture capacity is temporarily exhausted")

    monkeypatch.setattr(api.store, "reserve_dispatch", temporary_capacity)
    accepted = await api.client.post(
        "/jobs/batch",
        headers={"Idempotency-Key": "parent-before-any-child"},
        json=_BATCH_BODY,
    )
    assert accepted.status_code == 202, accepted.text
    initial = accepted.json()
    identities = _batch_item_ids(initial, _BATCH_BODY["urls"])
    assert await asyncio.to_thread(attempted.wait, 3)
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 1}
    await api.manager.shutdown()

    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    cold.start_batch_dispatcher()
    api.release.set()
    # Recovery must not require another POST or even a parent status request.
    await asyncio.wait_for(api.entered.wait(), 3)
    completed = await _batch_state(api.client, initial["batch_id"], "completed")
    assert _batch_item_ids(completed, _BATCH_BODY["urls"]) == identities
    assert set(api.calls) == set(identities) and len(api.calls) == len(identities)
    _assert_batch_children_once(cold.store, identities)


async def test_batch_restart_after_committed_child_keeps_its_reserved_identity(
    capture_api, monkeypatch
):
    api = capture_api
    entered, release, drained = Event(), Event(), Event()
    reserve = api.store.reserve_dispatch
    committed = []

    def delay_committed_child(**kwargs):
        result = reserve(**kwargs)
        if not entered.is_set():
            committed.append(kwargs["job_id"])
            entered.set()
            try:
                assert release.wait(5), "the committed batch child must be released"
            finally:
                drained.set()
        return result

    monkeypatch.setattr(api.store, "reserve_dispatch", delay_committed_child)
    closing = None
    try:
        admitted = await api.client.post(
            "/jobs/batch",
            headers={"Idempotency-Key": "restart-after-child-commit"},
            json=_BATCH_BODY,
        )
        assert admitted.status_code == 202, admitted.text
        initial = admitted.json()
        identities = _batch_item_ids(initial, _BATCH_BODY["urls"])
        assert await asyncio.to_thread(entered.wait, 3)
        assert committed[0] in identities and _counts(api.store)["runs"] == 1
        closing = asyncio.create_task(api.manager.shutdown())
        await asyncio.sleep(0.03)
        assert not closing.done() and not drained.is_set()
        release.set()
        await asyncio.wait_for(closing, 3)
        assert drained.is_set()

        cold = api.reopen()
        monkeypatch.setattr(main, "store", cold.store)
        monkeypatch.setattr(main, "JOB_MANAGER", cold)
        cold.start_batch_dispatcher()
        api.release.set()
        completed = await _batch_state(api.client, initial["batch_id"], "completed")
        assert _batch_item_ids(completed, _BATCH_BODY["urls"]) == identities
        _assert_batch_children_once(cold.store, identities)
        assert _counts(cold.store) == {
            "runs": len(identities),
            "dispatches": len(identities),
            "receipts": 1,
        }
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)


async def test_batch_cancel_wins_before_delayed_child_reservation(capture_api, monkeypatch):
    api = capture_api
    entered, release, drained = Event(), Event(), Event()
    reserve = api.store.reserve_dispatch

    def delay_uncommitted_child(**kwargs):
        entered.set()
        try:
            assert release.wait(5), "the pending batch reservation must be released"
            return reserve(**kwargs)
        finally:
            drained.set()

    monkeypatch.setattr(api.store, "reserve_dispatch", delay_uncommitted_child)
    try:
        admitted = await api.client.post(
            "/jobs/batch",
            headers={"Idempotency-Key": "cancel-before-child-commit"},
            json=_BATCH_BODY,
        )
        assert admitted.status_code == 202, admitted.text
        initial = admitted.json()
        identities = _batch_item_ids(initial, _BATCH_BODY["urls"])
        assert await asyncio.to_thread(entered.wait, 3)
        cancelled = await api.client.post(f"/batches/{initial['batch_id']}/cancel")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["cancel_requested"] is True
        release.set()
        assert await asyncio.to_thread(drained.wait, 3)
        terminal = await _batch_state(api.client, initial["batch_id"], "cancelled")
        assert terminal["cancelled"] == len(identities) and terminal["pending"] == 0
        assert all(item["admission_status"] == "cancelled" for item in terminal["items"])
        assert api.calls == []
        assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 1}
        replay = await api.client.post(
            "/jobs/batch",
            headers={"Idempotency-Key": "cancel-before-child-commit"},
            json=_BATCH_BODY,
        )
        assert replay.status_code == 202 and replay.json()["state"] == "cancelled", replay.text
        assert _batch_item_ids(replay.json(), _BATCH_BODY["urls"]) == identities
    finally:
        release.set()


async def test_batch_cancel_stops_active_child_and_never_admits_waiting_slots(
    capture_api, monkeypatch
):
    api = capture_api
    bounded = api.reopen(active=1, waiting=0)
    monkeypatch.setattr(main, "store", bounded.store)
    monkeypatch.setattr(main, "JOB_MANAGER", bounded)
    admitted = await api.client.post(
        "/jobs/batch",
        headers={"Idempotency-Key": "cancel-active-batch"},
        json=_BATCH_BODY,
    )
    assert admitted.status_code == 202, admitted.text
    initial = admitted.json()
    await asyncio.wait_for(api.entered.wait(), 3)
    assert len(api.calls) == 1
    cancelled = await api.client.post(f"/batches/{initial['batch_id']}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    terminal = await _batch_state(api.client, initial["batch_id"], "cancelled")
    assert terminal["cancel_requested"] is True
    assert terminal["cancelled"] == len(_BATCH_BODY["urls"])
    assert terminal["pending"] == terminal["completed"] == 0
    await _state(bounded, api.calls[0], "CANCELLED")
    await bounded.wait_for_job_cleanup(api.calls[0])
    assert len(api.calls) == 1
    assert _counts(bounded.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


async def test_batch_parent_catalog_and_receipts_are_owner_scoped(capture_api, monkeypatch):
    api = capture_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        rotated, _ = create_api_key(session, "Alice rotated", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)

    def headers(key):
        return {main.settings.API_KEY_HEADER: key, "Idempotency-Key": "shared-batch-key"}

    denied = await api.client.post(
        "/jobs/batch", headers={"Idempotency-Key": "shared-batch-key"}, json=_BATCH_BODY
    )
    assert denied.status_code == 401
    first = await api.client.post("/jobs/batch", headers=headers(alice), json=_BATCH_BODY)
    other = await api.client.post("/jobs/batch", headers=headers(bob), json=_BATCH_BODY)
    replay = await api.client.post("/jobs/batch", headers=headers(rotated), json=_BATCH_BODY)
    assert first.status_code == other.status_code == replay.status_code == 202
    alice_id, bob_id = first.json()["batch_id"], other.json()["batch_id"]
    assert alice_id != bob_id and replay.json()["batch_id"] == alice_id
    for path, method in ((f"/batches/{alice_id}", "GET"), (f"/batches/{alice_id}/cancel", "POST")):
        response = await api.client.request(method, path, headers=headers(bob))
        assert response.status_code == 404, response.text
    for key, expected_id in ((alice, alice_id), (rotated, alice_id), (bob, bob_id)):
        catalog = await api.client.get("/batches", headers=headers(key))
        assert catalog.status_code == 200, catalog.text
        assert [entry["batch_id"] for entry in catalog.json()["items"]] == [expected_id]
        assert catalog.json()["total"] == 1
    assert (await api.client.get("/batches")).status_code == 401

    # A revoked parent grant makes its consumed receipt unavailable; it never
    # turns that receipt into permission to create a replacement batch.
    api.release.set()
    await _batch_state(api.client, alice_id, "completed", headers=headers(alice))
    await _batch_state(api.client, bob_id, "completed", headers=headers(bob))
    with api.store.session() as session:
        grant = session.get(ResourceOwner, f"batch:{alice_id}")
        assert grant is not None
        grant.owner_key = "owner:revoked"
        session.add(grant)
        session.commit()
    unavailable = await api.client.post("/jobs/batch", headers=headers(alice), json=_BATCH_BODY)
    assert unavailable.status_code == 410, unavailable.text
    assert unavailable.json()["detail"]["code"] == "idempotency-result-unavailable"
    assert (await api.client.get(f"/batches/{alice_id}", headers=headers(alice))).status_code == 404
    catalog = await api.client.get("/batches", headers=headers(alice))
    assert catalog.status_code == 200 and catalog.json()["items"] == []
    assert _counts(api.store) == {"runs": 4, "dispatches": 4, "receipts": 2}


@pytest.mark.parametrize("retirement", ["deleted", "revoked"])
async def test_retired_batch_child_remains_unavailable_and_is_never_recaptured(
    capture_api,
    monkeypatch,
    retirement,
):
    api = capture_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        key, _ = create_api_key(session, "Owner", owner="alice", rate_limit=1000)
    headers = {main.settings.API_KEY_HEADER: key, "Idempotency-Key": "retired-batch-child"}
    api.release.set()
    admitted = await api.client.post("/jobs/batch", headers=headers, json=_BATCH_BODY)
    assert admitted.status_code == 202, admitted.text
    initial = admitted.json()
    identities = _batch_item_ids(initial, _BATCH_BODY["urls"])
    await _batch_state(api.client, initial["batch_id"], "completed", headers=headers)
    await api.manager.shutdown()
    retired_id = identities[0]
    with queued_owner("owner:alice"):
        if retirement == "deleted":
            assert api.store.delete_run(retired_id)  # Metadata only; artifact files remain.
        else:
            with api.store.session() as session:
                grant = session.get(ResourceOwner, f"job:{retired_id}")
                assert grant is not None
                grant.owner_key = "owner:revoked"
                session.add(grant)
                session.commit()
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    cold.start_batch_dispatcher()
    replay = await api.client.post("/jobs/batch", headers=headers, json=_BATCH_BODY)
    assert replay.status_code == 202, replay.text
    assert replay.json()["batch_id"] == initial["batch_id"]
    terminal = await _batch_state(api.client, initial["batch_id"], "failed", headers=headers)
    assert terminal["completed"] == 1 and terminal["failed"] == 1 and terminal["pending"] == 0
    assert terminal["items"][0]["admission_status"] == "unavailable"
    assert terminal["items"][0]["state"] == "UNAVAILABLE" and terminal["items"][0]["error"]
    assert terminal["items"][1]["job_id"] == identities[1]
    assert terminal["items"][1]["state"] == "DONE"
    assert set(api.calls) == set(identities) and len(api.calls) == len(identities)
    assert _counts(cold.store)["runs"] == (1 if retirement == "deleted" else 2)
    assert _counts(cold.store)["receipts"] == 1


async def test_batch_receipt_replays_at_full_capacity_without_new_configuration(
    capture_api, monkeypatch
):
    api = capture_api
    bounded = api.reopen(active=1, waiting=0)
    monkeypatch.setattr(main, "store", bounded.store)
    monkeypatch.setattr(main, "JOB_MANAGER", bounded)
    body = {**_BATCH_BODY, "urls": _BATCH_BODY["urls"][:1]}
    headers = {"Idempotency-Key": "batch-replay-full-capacity"}
    admitted = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert admitted.status_code == 202, admitted.text
    initial = admitted.json()
    identities = _batch_item_ids(initial, body["urls"])
    await asyncio.wait_for(api.entered.wait(), 3)
    cold = api.reopen(active=1, waiting=0)
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    overflow = await api.client.post(
        "/jobs",
        headers={"Idempotency-Key": "no-new-capture-slot"},
        json=_BODY,
    )
    assert overflow.status_code == 503, overflow.text

    def no_new_capture_configuration(*args, **kwargs):
        raise AssertionError(
            "Batch receipt replay must not rebuild an admitted child's configuration"
        )

    monkeypatch.setattr(jobs, "_build_capture_config", no_new_capture_configuration)
    monkeypatch.setattr(jobs, "bind_profile_snapshot", no_new_capture_configuration)
    monkeypatch.setattr(cold, "_find_reusable_cache", no_new_capture_configuration)
    replay = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert replay.status_code == 202, replay.text
    assert replay.json()["batch_id"] == initial["batch_id"]
    assert _batch_item_ids(replay.json(), body["urls"]) == identities
    assert api.calls == identities
    assert _counts(cold.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


async def test_batch_persists_invalid_url_outcome_and_still_completes_valid_siblings(capture_api):
    api = capture_api
    body = {
        **_BATCH_BODY,
        "urls": [_BATCH_BODY["urls"][0], "not a capture URL", _BATCH_BODY["urls"][1]],
    }
    headers = {"Idempotency-Key": "invalid-url-does-not-lose-siblings"}
    admitted = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert admitted.status_code == 202, admitted.text
    initial = admitted.json()
    assert [item["index"] for item in initial["items"]] == [0, 1, 2]
    assert [item["url"] for item in initial["items"]] == body["urls"]
    assert initial["items"][1]["job_id"] is None
    assert initial["items"][1]["admission_status"] == "failed"
    assert initial["items"][1]["error"]
    api.release.set()
    terminal = await _batch_state(api.client, initial["batch_id"], "failed")
    assert terminal["completed"] == 2 and terminal["failed"] == 1 and terminal["pending"] == 0
    assert [item["state"] for item in terminal["items"]] == ["DONE", "FAILED", "DONE"]
    assert set(api.calls) == {terminal["items"][0]["job_id"], terminal["items"][2]["job_id"]}
    assert len(api.calls) == 2
    replay = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert replay.status_code == 202 and replay.json()["batch_id"] == initial["batch_id"], (
        replay.text
    )
    assert replay.json()["items"][1] == terminal["items"][1]
    assert _counts(api.store) == {"runs": 2, "dispatches": 2, "receipts": 1}


async def test_keyed_batch_cache_hits_keep_distinct_durable_children_and_receipt(
    capture_api, monkeypatch
):
    api = capture_api
    api.release.set()
    source_body = {"url": "https://example.com/cached-batch-page", "reuse_cache": True}
    source = await api.client.post("/jobs", json=source_body)
    assert source.status_code == 202, source.text
    source_id = source.json()["id"]
    await _state(api.manager, source_id, "DONE")
    await api.manager.wait_for_job_cleanup(source_id)
    body = {"urls": [source_body["url"], source_body["url"]], "reuse_cache": True}
    headers = {"Idempotency-Key": "two-durable-cache-hits"}
    admitted = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert admitted.status_code == 202, admitted.text
    initial = admitted.json()
    identities = _batch_item_ids(initial, body["urls"])
    assert source_id not in identities
    terminal = await _batch_state(api.client, initial["batch_id"], "completed")
    assert terminal["completed"] == terminal["cache_hits"] == 2
    assert all(item["cache_hit"] is True and item["state"] == "DONE" for item in terminal["items"])
    assert _batch_item_ids(terminal, body["urls"]) == identities
    assert api.calls == [source_id]
    _assert_batch_children_once(api.store, identities)
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    replay = await api.client.post("/jobs/batch", headers=headers, json=body)
    assert replay.status_code == 202 and replay.json()["state"] == "completed", replay.text
    assert _batch_item_ids(replay.json(), body["urls"]) == identities
    assert replay.json()["cache_hits"] == 2 and api.calls == [source_id]
    assert _counts(cold.store) == {"runs": 3, "dispatches": 3, "receipts": 1}


async def test_batch_transient_profile_outage_keeps_slots_and_cannot_starve_healthy_batch(
    capture_api,
    monkeypatch,
):
    from app.profiles import ProfileError

    api = capture_api
    attempted, recovered = Event(), Event()
    bind_profile = jobs.bind_profile_snapshot

    def temporarily_unavailable_profile(config, profiles_root):
        if config.profile_id == "offline-profile" and not recovered.is_set():
            attempted.set()
            raise ProfileError("unavailable", "Profile storage is temporarily unavailable")
        return bind_profile(config, profiles_root)

    monkeypatch.setattr(jobs, "bind_profile_snapshot", temporarily_unavailable_profile)
    # Journal both parents before service startup; the restarted service has
    # only one capture slot and therefore scans just one candidate at a time.
    monkeypatch.setattr(api.manager, "start_batch_dispatcher", lambda: None)
    unavailable_body = {**_BATCH_BODY, "profile_id": "offline-profile"}
    healthy_body = {"urls": ["https://example.com/healthy-later-batch"], "reuse_cache": False}
    first = await api.client.post(
        "/jobs/batch",
        headers={"Idempotency-Key": "profile-outage-batch"},
        json=unavailable_body,
    )
    second = await api.client.post(
        "/jobs/batch",
        headers={"Idempotency-Key": "healthy-later-batch"},
        json=healthy_body,
    )
    assert first.status_code == second.status_code == 202, (first.text, second.text)
    first_ids = _batch_item_ids(first.json(), unavailable_body["urls"])
    healthy_ids = _batch_item_ids(second.json(), healthy_body["urls"])
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 2}
    await api.manager.shutdown()

    cold = api.reopen(active=1, waiting=0)
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    api.release.set()
    cold.start_batch_dispatcher()
    assert await asyncio.to_thread(attempted.wait, 3)
    healthy = await _batch_state(api.client, second.json()["batch_id"], "completed")
    assert _batch_item_ids(healthy, healthy_body["urls"]) == healthy_ids
    waiting = await api.client.get(f"/batches/{first.json()['batch_id']}")
    assert waiting.status_code == 200, waiting.text
    assert waiting.json()["state"] == "running" and waiting.json()["pending"] == len(first_ids)
    assert waiting.json()["failed"] == 0
    assert _batch_item_ids(waiting.json(), unavailable_body["urls"]) == first_ids
    assert api.calls == healthy_ids

    recovered.set()
    completed = await _batch_state(api.client, first.json()["batch_id"], "completed")
    assert _batch_item_ids(completed, unavailable_body["urls"]) == first_ids
    assert completed["completed"] == len(first_ids) and completed["failed"] == 0
    assert set(api.calls) == set(first_ids + healthy_ids) and len(api.calls) == 3
    assert _counts(cold.store) == {"runs": 3, "dispatches": 3, "receipts": 2}


async def _orphaned_redis_batch(capture_api, monkeypatch):
    from unittest.mock import create_autospec

    from app.queue import JobQueue

    api = capture_api
    queue = create_autospec(JobQueue, instance=True)
    deliveries = []

    async def enqueue(name, **kwargs):
        deliveries.append((name, kwargs))
        return kwargs["job_id"]

    queue.enqueue.side_effect = enqueue
    queue.needs_redelivery.return_value = False
    front = api.reopen(dispatch_queue=queue)
    monkeypatch.setattr(main, "store", front.store)
    monkeypatch.setattr(main, "JOB_MANAGER", front)
    admitted = await api.client.post(
        "/jobs/batch",
        headers={"Idempotency-Key": "orphaned-redis-batch"},
        json=_BATCH_BODY,
    )
    assert admitted.status_code == 202, admitted.text
    initial = admitted.json()
    identities = _batch_item_ids(initial, _BATCH_BODY["urls"])
    async with asyncio.timeout(5):
        while True:
            response = await api.client.get(f"/batches/{initial['batch_id']}")
            assert response.status_code == 200, response.text
            if response.json()["pending"] == 0 and len(deliveries) == len(identities):
                break
            await asyncio.sleep(0.02)
    await front.shutdown()
    # This represents a worker that claimed its durable request and died:
    # CAPTURING survives, while no process retains its OS writer fence.
    saved = front.store.fetch_dispatch(identities[0], owner=None)
    assert saved is not None
    assert front.store.claim_dispatch(
        job_id=identities[0],
        owner=None,
        request=saved[0],
        recover_interrupted=False,
        expected_backend="redis",
    )
    assert front.store.fetch_run(identities[0]).status == "CAPTURING"
    assert api.calls == [] and len(deliveries) == len(identities)
    cold = api.reopen()
    monkeypatch.setattr(main, "store", cold.store)
    monkeypatch.setattr(main, "JOB_MANAGER", cold)
    return cold, initial, identities, deliveries


async def test_cold_local_replica_cancels_orphaned_redis_batch_without_redis(
    capture_api,
    monkeypatch,
):
    api = capture_api
    cold, initial, identities, deliveries = await _orphaned_redis_batch(api, monkeypatch)
    assert cold.dispatch_queue is None
    response = await api.client.post(f"/batches/{initial['batch_id']}/cancel")
    assert response.status_code == 200, response.text
    terminal = await _batch_state(api.client, initial["batch_id"], "cancelled")
    assert terminal["cancel_requested"] is True
    assert (
        terminal["cancelled"] == len(identities) and terminal["pending"] == terminal["active"] == 0
    )
    assert _batch_item_ids(terminal, _BATCH_BODY["urls"]) == identities
    assert all(item["state"] == "CANCELLED" for item in terminal["items"])
    assert all(cold.store.dispatch_backend(job_id) == "redis" for job_id in identities)
    assert api.calls == [] and len(deliveries) == len(identities)
    _assert_batch_children_once(cold.store, identities)


async def test_startup_finishes_batch_cancellation_interrupted_after_intent_commit(
    capture_api,
    monkeypatch,
):
    api = capture_api
    cold, initial, identities, deliveries = await _orphaned_redis_batch(api, monkeypatch)
    entered, release = Event(), Event()
    cancel = cold.store.cancel_batch

    def committed_intent_with_lost_acknowledgement(**kwargs):
        result = cancel(**kwargs)
        entered.set()
        assert release.wait(5), "the committed cancellation intent must be released"
        return result

    monkeypatch.setattr(cold.store, "cancel_batch", committed_intent_with_lost_acknowledgement)
    cancelling = asyncio.create_task(cold.cancel_batch(initial["batch_id"]))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert cold.store.dispatch_cancel_reason(identities[0]) == "cancelled with batch"
        assert cold.store.fetch_run(identities[0]).status == "CAPTURING"
        cancelling.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelling, 3)
        await cold.shutdown()
        recovered = api.reopen()
        monkeypatch.setattr(main, "store", recovered.store)
        monkeypatch.setattr(main, "JOB_MANAGER", recovered)
        recovered.start_batch_dispatcher()
        # No repeated cancellation or submission is needed after restart.
        terminal = await _batch_state(api.client, initial["batch_id"], "cancelled")
        assert terminal["cancel_requested"] is True and terminal["cancelled"] == len(identities)
        assert terminal["pending"] == terminal["active"] == 0
        assert _batch_item_ids(terminal, _BATCH_BODY["urls"]) == identities
        assert all(item["state"] == "CANCELLED" for item in terminal["items"])
        assert api.calls == [] and len(deliveries) == len(identities)
        _assert_batch_children_once(recovered.store, identities)
    finally:
        release.set()
        await asyncio.gather(cancelling, return_exceptions=True)


_CRAWL_BODY: dict[str, Any] = {
    "url": "https://example.com/keyed-crawl",
    "max_pages": 1,
    "max_depth": 0,
    "max_concurrency": 1,
    "domain_allowlist": ["example.com"],
    "respect_robots_txt": False,
    "crawl_delay_ms": 0,
    "reuse_cache": False,
}


@pytest.fixture
async def crawl_api(capture_api, monkeypatch):
    api = capture_api
    crawlers = []

    def reopen_crawler(manager=None, *, max_active_crawls=32, activate=True):
        selected = manager if manager is not None else api.reopen()
        crawler = CrawlOrchestrator(job_manager=selected, max_active_crawls=max_active_crawls)
        crawlers.append(crawler)
        if activate:
            monkeypatch.setattr(main, "store", selected.store)
            monkeypatch.setattr(main, "JOB_MANAGER", selected)
            monkeypatch.setattr(main, "_crawler", crawler)
        return crawler

    api.crawler = reopen_crawler(api.manager)
    api.reopen_crawler = reopen_crawler
    try:
        yield api
    finally:
        api.release.set()
        # Traversals must stop before the underlying capture managers and Store.
        for crawler in crawlers:
            await crawler.shutdown()


async def _crawl_state(client, crawl_id, expected, *, headers=None):
    async with asyncio.timeout(8):
        while True:
            response = await client.get(f"/crawl/{crawl_id}", headers=headers)
            assert response.status_code == 200, response.text
            result = response.json()
            if result["status"] == expected:
                return result
            await asyncio.sleep(0.02)


def _crawl_counts(store):
    with store.engine.connect() as connection:
        return {
            "parents": connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one(),
            "pages": connection.exec_driver_sql("SELECT count(*) FROM crawl_pages").scalar_one(),
            "receipts": connection.exec_driver_sql(
                "SELECT count(*) FROM capture_admission_receipts WHERE operation='crawl'",
            ).scalar_one(),
            "grants": connection.exec_driver_sql(
                "SELECT count(*) FROM resourceowner WHERE resource LIKE 'crawl:%'",
            ).scalar_one(),
        }


async def test_lost_crawl_http_receipt_recovers_original_parent_and_discovered_children(
    crawl_api,
    monkeypatch,
):
    api = crawl_api
    body = {**_CRAWL_BODY, "max_pages": 3, "max_depth": 1, "max_concurrency": 2}
    admitted = []

    def links(store, job_id):
        record = store.fetch_run(job_id)
        assert record is not None
        return [{"href": "/child-one"}, {"href": "/child-two"}] if record.url == body["url"] else []

    monkeypatch.setattr(Store, "read_links", links)

    class DropCrawlReceipt(httpx.ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            await response.aread()
            assert response.status_code == 202, response.text
            admitted.append(response.json()["crawl_id"])
            await response.aclose()
            raise httpx.ReadError("The crawl response was lost", request=request)

    headers = {"Idempotency-Key": "lost-crawl-receipt"}
    async with httpx.AsyncClient(
        transport=DropCrawlReceipt(app=main.app), base_url="http://test"
    ) as lost:
        with pytest.raises(httpx.ReadError, match="response was lost"):
            await lost.post("/jobs/crawl", headers=headers, json=body)
    await asyncio.wait_for(api.entered.wait(), 3)
    original_seed = api.calls[0]
    api.reopen_crawler()
    replay = await api.client.post("/jobs/crawl", headers=headers, json=body)
    assert replay.status_code == 202 and replay.json()["crawl_id"] == admitted[0], replay.text
    assert api.calls == [original_seed]
    api.release.set()
    result = await _crawl_state(api.client, admitted[0], "completed")
    assert result["completed"] == 3 and result["failed"] == result["pending"] == 0
    identities = [page["job_id"] for page in result["results"]]
    assert len(identities) == len(set(identities)) == 3
    assert len(api.calls) == 3 and set(api.calls) == set(identities)
    seed = next(page for page in result["results"] if page["url"] == body["url"])
    assert seed["job_id"] == original_seed
    assert {page["url"] for page in result["results"]} == {
        body["url"],
        "https://example.com/child-one",
        "https://example.com/child-two",
    }
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 3, "receipts": 1, "grants": 0}
    assert _counts(api.store) == {"runs": 3, "dispatches": 3, "receipts": 1}


async def test_independent_crawlers_share_one_parent_seed_receipt_and_owner_grant(crawl_api):
    api = crawl_api
    first = api.reopen_crawler(max_active_crawls=1, activate=False)
    second = api.reopen_crawler(max_active_crawls=1, activate=False)
    request = CrawlRequest.model_validate(_CRAWL_BODY)
    with queued_owner("owner:alice"):
        identities = await asyncio.gather(
            *(
                crawler.start_crawl_request(request, idempotency_key="two-crawl-replicas")
                for crawler in (first, second, first, second, second, first)
            )
        )
    assert len(set(identities)) == 1
    crawl_id = identities[0]
    await asyncio.wait_for(api.entered.wait(), 3)
    assert len(api.calls) == 1
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 1}
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}
    with api.store.session() as session:
        grant = session.get(ResourceOwner, f"crawl:{crawl_id}")
        child_grant = session.get(ResourceOwner, f"job:{api.calls[0]}")
        assert grant is not None and grant.owner_key == "owner:alice"
        assert child_grant is not None and child_grant.owner_key == "owner:alice"
    api.release.set()
    await _state(api.manager, api.calls[0], "DONE", owner="owner:alice")
    assert len(api.calls) == 1


async def test_crawl_key_covers_all_options_and_conflicts_with_capture_and_batch(crawl_api):
    api = crawl_api
    headers = {"Idempotency-Key": "shared-crawl-operation"}
    initial = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert initial.status_code == 202, initial.text
    for changes in (
        {"url": "https://example.com/other-seed"},
        {"max_pages": 2},
        {"max_depth": 1},
        {"max_concurrency": 2},
        {"domain_allowlist": ["sub.example.com"]},
        {"respect_robots_txt": True},
        {"crawl_delay_ms": 100},
        {"reuse_cache": True},
        {"profile_id": "other-profile"},
        {"ocr_policy": "olmOCR-2-7B-1025-FP8"},
    ):
        response = await api.client.post(
            "/jobs/crawl", headers=headers, json={**_CRAWL_BODY, **changes}
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "idempotency-key-conflict"
    for path, body in (("/jobs", _BODY), ("/jobs/batch", _BATCH_BODY)):
        response = await api.client.post(path, headers=headers, json=body)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "idempotency-key-conflict"
    await asyncio.wait_for(api.entered.wait(), 3)
    assert len(api.calls) == 1
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 0}
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


async def test_capture_receipt_cannot_be_reused_for_a_crawl(crawl_api):
    api = crawl_api
    headers = {"Idempotency-Key": "capture-then-crawl"}
    capture = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert capture.status_code == 202, capture.text
    response = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "idempotency-key-conflict"
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


@pytest.mark.parametrize(
    "values",
    [
        [b""],
        [b" "],
        [b"two words"],
        [b"x" * 201],
        [b"tab\tkey"],
        [b"non-ascii-\xff"],
        [b"first", b"second"],
    ],
)
async def test_invalid_crawl_idempotency_header_cannot_start_a_parent(crawl_api, values):
    api = crawl_api
    response = await api.client.post(
        "/jobs/crawl",
        headers=[(b"Idempotency-Key", value) for value in values],
        json=_CRAWL_BODY,
    )
    assert response.status_code == 400, response.text
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    assert api.calls == []
    catalog = await api.client.get("/crawl")
    assert catalog.status_code == 200 and catalog.json()["items"] == [], catalog.text


async def test_crawl_receipt_failure_rolls_back_parent_seed_and_owner_grant(crawl_api):
    from sqlalchemy import event

    api = crawl_api
    request = CrawlRequest.model_validate(_CRAWL_BODY)

    def fail_receipt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO capture_admission_receipts"):
            raise RuntimeError("injected crawl receipt failure")

    event.listen(api.store.engine, "before_cursor_execute", fail_receipt)
    try:
        with (
            queued_owner("owner:alice"),
            pytest.raises(RuntimeError, match="injected crawl receipt"),
        ):
            await api.crawler.start_crawl_request(request, idempotency_key="atomic-crawl-admission")
    finally:
        event.remove(api.store.engine, "before_cursor_execute", fail_receipt)
    assert _crawl_counts(api.store) == {"parents": 0, "pages": 0, "receipts": 0, "grants": 0}
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    assert api.calls == []
    with queued_owner("owner:alice"):
        crawl_id = await api.crawler.start_crawl_request(
            request, idempotency_key="atomic-crawl-admission"
        )
        assert await api.crawler.aget_crawl_status(crawl_id) is not None
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 1}


async def test_cold_crawl_receipt_replays_before_full_capacity_and_changed_configuration(
    crawl_api,
    monkeypatch,
):
    api = crawl_api
    api.reopen_crawler(api.manager, max_active_crawls=1)
    headers = {"Idempotency-Key": "crawl-full-capacity"}
    initial = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert initial.status_code == 202, initial.text
    await asyncio.wait_for(api.entered.wait(), 3)
    cold = api.reopen_crawler(max_active_crawls=1)
    overflow = await api.client.post(
        "/jobs/crawl",
        headers={"Idempotency-Key": "another-crawl"},
        json={**_CRAWL_BODY, "url": "https://example.com/overflow"},
    )
    assert overflow.status_code == 503 and overflow.headers["Retry-After"] == "1", overflow.text

    async def new_admission_is_unavailable(*args, **kwargs):
        raise AssertionError(
            "A crawl receipt must replay before building a new crawl configuration"
        )

    def capture_configuration_changed(*args, **kwargs):
        raise AssertionError("An admitted seed must not rebuild its capture configuration")

    monkeypatch.setattr(cold, "start_crawl", new_admission_is_unavailable)
    monkeypatch.setattr(jobs, "_build_capture_config", capture_configuration_changed)
    monkeypatch.setattr(jobs, "bind_profile_snapshot", capture_configuration_changed)
    assert cold._durable is not None
    monkeypatch.setattr(cold._durable, "_ready", capture_configuration_changed)
    # WAL readers can recover a consumed receipt while an unrelated writer is
    # active. A cold schema initialization would instead wait for this lock.
    with api.store.engine.connect() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            replay = await asyncio.wait_for(
                api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY),
                2,
            )
        finally:
            writer.rollback()
    assert replay.status_code == 202 and replay.json()["crawl_id"] == initial.json()["crawl_id"], (
        replay.text
    )
    assert replay.json()["started_at"] == initial.json()["started_at"]
    assert len(api.calls) == 1
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 0}


@pytest.mark.parametrize("terminal", ["completed", "cancelled"])
async def test_terminal_crawl_replay_preserves_empty_frontier_without_rescheduling(
    crawl_api,
    monkeypatch,
    terminal,
):
    api = crawl_api
    headers = {"Idempotency-Key": f"terminal-crawl-{terminal}"}
    first = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert first.status_code == 202, first.text
    crawl_id = first.json()["crawl_id"]
    await asyncio.wait_for(api.entered.wait(), 3)
    child_id = api.calls[0]
    if terminal == "completed":
        api.release.set()
    else:
        cancelled = await api.client.post(f"/crawl/{crawl_id}/cancel")
        assert cancelled.status_code == 200, cancelled.text
    result = await _crawl_state(api.client, crawl_id, terminal)
    assert result["queued_urls"] == [] and result["active"] == result["pending"] == 0
    await api.crawler.shutdown()
    cold = api.reopen_crawler()

    def must_not_reschedule(*args, **kwargs):
        raise AssertionError("A terminal receipt must not restart traversal")

    monkeypatch.setattr(cold, "_schedule_durable", must_not_reschedule)
    replay = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert replay.status_code == 202, replay.text
    assert replay.json()["crawl_id"] == crawl_id and replay.json()["status"] == terminal
    assert replay.json()["queued_urls"] == [] and replay.json()["child_job_ids"] == [child_id]
    assert replay.json()["started_at"] == first.json()["started_at"]
    assert api.calls == [child_id]
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 0}
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


async def test_crawl_receipts_and_parent_catalog_follow_owner_across_key_rotation(
    crawl_api, monkeypatch
):
    api = crawl_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        rotated, _ = create_api_key(session, "Alice rotated", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)

    def headers(key):
        return {main.settings.API_KEY_HEADER: key, "Idempotency-Key": "owner-scoped-crawl"}

    denied = await api.client.post(
        "/jobs/crawl", headers={"Idempotency-Key": "owner-scoped-crawl"}, json=_CRAWL_BODY
    )
    assert denied.status_code == 401
    first = await api.client.post("/jobs/crawl", headers=headers(alice), json=_CRAWL_BODY)
    other = await api.client.post("/jobs/crawl", headers=headers(bob), json=_CRAWL_BODY)
    replay = await api.client.post("/jobs/crawl", headers=headers(rotated), json=_CRAWL_BODY)
    assert first.status_code == other.status_code == replay.status_code == 202
    alice_id, bob_id = first.json()["crawl_id"], other.json()["crawl_id"]
    assert alice_id != bob_id and replay.json()["crawl_id"] == alice_id
    for path, method in ((f"/crawl/{alice_id}", "GET"), (f"/crawl/{alice_id}/cancel", "POST")):
        response = await api.client.request(method, path, headers=headers(bob))
        assert response.status_code == 404, response.text
    for key, crawl_id in ((alice, alice_id), (rotated, alice_id), (bob, bob_id)):
        catalog = await api.client.get("/crawl", headers=headers(key))
        assert catalog.status_code == 200, catalog.text
        assert catalog.json()["total"] == 1
        assert [item["crawl_id"] for item in catalog.json()["items"]] == [crawl_id]
    api.release.set()
    await _crawl_state(api.client, alice_id, "completed", headers=headers(alice))
    await _crawl_state(api.client, bob_id, "completed", headers=headers(bob))
    assert len(api.calls) == len(set(api.calls)) == 2
    assert _crawl_counts(api.store) == {"parents": 2, "pages": 2, "receipts": 2, "grants": 2}


@pytest.mark.parametrize(
    "retirement",
    [
        "deleted",
        "revoked",
        "configuration",
        "options",
        "seed",
        "malformed",
        "status",
        "timestamp",
    ],
)
async def test_retired_or_corrupt_crawl_target_cannot_reuse_its_consumed_key(
    crawl_api,
    monkeypatch,
    retirement,
):
    api = crawl_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        token, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
    headers = {
        main.settings.API_KEY_HEADER: token,
        "Idempotency-Key": f"retired-crawl-{retirement}",
    }
    initial = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert initial.status_code == 202, initial.text
    crawl_id = initial.json()["crawl_id"]
    api.release.set()
    await _crawl_state(api.client, crawl_id, "completed", headers=headers)
    await api.crawler.shutdown()
    if retirement == "revoked":
        with api.store.session() as session:
            grant = session.get(ResourceOwner, f"crawl:{crawl_id}")
            assert grant is not None
            grant.owner_key = "owner:revoked"
            session.add(grant)
            session.commit()
    else:
        with api.store.engine.begin() as connection:
            if retirement in {"deleted", "seed"}:
                connection.exec_driver_sql("DELETE FROM crawl_pages WHERE crawl_id=?", (crawl_id,))
                if retirement == "deleted":
                    connection.exec_driver_sql(
                        "DELETE FROM crawl_runs WHERE crawl_id=?", (crawl_id,)
                    )
            elif retirement in {"configuration", "options"}:
                column = "config" if retirement == "configuration" else "options"
                value = json.loads(
                    connection.exec_driver_sql(
                        f"SELECT {column} FROM crawl_runs WHERE crawl_id=?",
                        (crawl_id,),
                    ).scalar_one()
                )
                value["max_pages" if retirement == "configuration" else "reuse_cache"] = (
                    2 if retirement == "configuration" else True
                )
                connection.exec_driver_sql(
                    f"UPDATE crawl_runs SET {column}=? WHERE crawl_id=?",
                    (json.dumps(value), crawl_id),
                )
            elif retirement == "malformed":
                connection.exec_driver_sql(
                    "UPDATE crawl_runs SET config='{' WHERE crawl_id=?", (crawl_id,)
                )
            elif retirement == "status":
                connection.exec_driver_sql(
                    "UPDATE crawl_runs SET status='running' WHERE crawl_id=?", (crawl_id,)
                )
            else:
                connection.exec_driver_sql(
                    "UPDATE crawl_runs SET started_at='not-a-date' WHERE crawl_id=?", (crawl_id,)
                )
    api.reopen_crawler()
    unavailable = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert unavailable.status_code == 410, unavailable.text
    assert unavailable.json()["detail"]["code"] == "idempotency-result-unavailable"
    assert len(api.calls) == 1
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}
    with api.store.engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM crawl_runs").scalar_one() == (
            0 if retirement == "deleted" else 1
        )


async def test_keyed_crawl_requires_a_durable_manager_before_starting_work():
    crawler = CrawlOrchestrator()
    try:
        with pytest.raises(ValueError, match="durable"):
            await crawler.start_crawl_request(
                CrawlRequest.model_validate(_CRAWL_BODY),
                idempotency_key="durability-required",
            )
        assert crawler._active_crawls == {} and crawler._tasks == {}
    finally:
        await crawler.shutdown()


async def test_crawl_admission_cancelled_after_parent_commit_is_recovered_on_restart(
    crawl_api,
    monkeypatch,
):
    api = crawl_api
    assert api.crawler._durable is not None
    create = api.crawler._durable.create
    entered, release = Event(), Event()
    committed = []

    def committed_without_acknowledgement(**kwargs):
        result = create(**kwargs)
        committed.append(result.crawl_id)
        entered.set()
        assert release.wait(5), "the committed crawl admission must be released"
        return result

    monkeypatch.setattr(api.crawler._durable, "create", committed_without_acknowledgement)
    monkeypatch.setattr(api.crawler, "_start_recovery", lambda: None)
    monkeypatch.setattr(api.crawler, "_schedule_durable", lambda record: None)
    admitting = asyncio.create_task(
        api.crawler.start_crawl_request(
            CrawlRequest.model_validate(_CRAWL_BODY),
            idempotency_key="crawl-parent-commit-lost",
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 0}
        admitting.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(admitting, 3)
        await api.crawler.shutdown()
        assert api.calls == [] and _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 1}
        api.reopen_crawler()
        replay = await api.client.post(
            "/jobs/crawl",
            headers={"Idempotency-Key": "crawl-parent-commit-lost"},
            json=_CRAWL_BODY,
        )
        assert replay.status_code == 202 and replay.json()["crawl_id"] == committed[0], replay.text
        api.release.set()
        terminal = await _crawl_state(api.client, committed[0], "completed")
        assert terminal["completed"] == 1 and terminal["pending"] == terminal["failed"] == 0
        assert api.calls == [terminal["results"][0]["job_id"]]
        assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 0}
        assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}
    finally:
        release.set()
        await asyncio.gather(admitting, return_exceptions=True)


async def test_crawl_receipt_replays_after_its_ocr_policy_is_retired(crawl_api, monkeypatch):
    from app import ocr_policy

    api = crawl_api
    body = {**_CRAWL_BODY, "ocr_policy": "olmOCR-2-7B-1025-FP8"}
    headers = {"Idempotency-Key": "crawl-retired-policy"}
    initial = await api.client.post("/jobs/crawl", headers=headers, json=body)
    assert initial.status_code == 202, initial.text
    await asyncio.wait_for(api.entered.wait(), 3)

    def retired_policy(name):
        raise ValueError(f"OCR policy {name} has been retired")

    monkeypatch.setattr(ocr_policy, "resolve_model_policy", retired_policy)
    replay = await api.client.post("/jobs/crawl", headers=headers, json=body)
    assert replay.status_code == 202 and replay.json()["crawl_id"] == initial.json()["crawl_id"], (
        replay.text
    )
    assert replay.json()["started_at"] == initial.json()["started_at"]
    fresh = await api.client.post(
        "/jobs/crawl",
        headers={"Idempotency-Key": "fresh-retired-policy"},
        json=body,
    )
    assert fresh.status_code == 400, fresh.text
    assert len(api.calls) == 1
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 0}


async def test_shutting_down_crawler_replays_receipts_but_refuses_new_admission(crawl_api):
    api = crawl_api
    headers = {"Idempotency-Key": "crawl-before-shutdown"}
    initial = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert initial.status_code == 202, initial.text
    await asyncio.wait_for(api.entered.wait(), 3)
    await api.crawler.shutdown()
    replay = await api.client.post("/jobs/crawl", headers=headers, json=_CRAWL_BODY)
    assert replay.status_code == 202 and replay.json()["crawl_id"] == initial.json()["crawl_id"], (
        replay.text
    )
    assert replay.json()["child_job_ids"] == api.calls
    fresh = await api.client.post(
        "/jobs/crawl",
        headers={"Idempotency-Key": "crawl-after-shutdown"},
        json=_CRAWL_BODY,
    )
    assert fresh.status_code == 503 and fresh.headers["Retry-After"] == "1", fresh.text
    assert len(api.calls) == 1
    assert _crawl_counts(api.store) == {"parents": 1, "pages": 1, "receipts": 1, "grants": 0}
