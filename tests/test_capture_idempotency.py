"""Durable HTTP admission receipts across replicas, cancellation, and retries."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from app import jobs, main
from app.auth import ResourceOwner, claim_resource, create_api_key, queued_owner
from app.jobs import JobManager
from app.schemas import JobCreateRequest
from app.store import StorageConfig, Store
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
            store=store, runner=runner, max_active_jobs=active, max_waiting_jobs=waiting,
            dispatch_queue=dispatch_queue,
        )
        stores.append(store)
        managers.append(manager)
        return manager

    manager = reopen()
    settings = replace(
        main.settings, REQUIRE_API_KEY=False,
        storage=replace(main.settings.storage, profiles_root=tmp_path / "profiles"),
        ocr=replace(
            main.settings.ocr, backend="auto", model="olmOCR-2-7B-1025-FP8",
            local_url=None, local_autostart=False, remote_provider=None,
        ),
    )
    monkeypatch.setenv("REQUIRE_API_KEY", "false")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(main, "store", manager.store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test",
    ) as client:
        try:
            yield SimpleNamespace(
                store=manager.store, manager=manager, client=client,
                calls=calls, entered=entered, release=release, reopen=reopen,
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
            "dispatches": connection.exec_driver_sql("SELECT count(*) FROM capture_dispatch").scalar_one(),
            "receipts": connection.exec_driver_sql("SELECT count(*) FROM capture_admission_receipts").scalar_one(),
        }


def _assert_one_admission(store, job_id, *, owner=None):
    with store.engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT count(*) FROM capture_admission_receipts WHERE job_id=?", (job_id,),
        ).scalar_one() == 1
        assert connection.exec_driver_sql(
            "SELECT count(*) FROM capture_dispatch WHERE job_id=?", (job_id,),
        ).scalar_one() == 1
    events = store.read_job_events(job_id, owner=owner)
    assert sum(event.get("snapshot", {}).get("state") == "QUEUED" for event in events) == 1


async def test_concurrent_public_retries_admit_and_execute_one_capture(capture_api):
    api = capture_api
    responses = await asyncio.gather(*(
        api.client.post("/jobs", headers={"Idempotency-Key": "!"}, json=_BODY)
        for _ in range(6)
    ))
    assert all(response.status_code == 202 for response in responses), [response.text for response in responses]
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


async def test_independent_managers_share_one_owner_scoped_admission(capture_api):
    api = capture_api
    peer = api.reopen()
    request = JobCreateRequest.model_validate(_BODY)
    with queued_owner("owner:alice"):
        responses = await asyncio.gather(*(
            manager.create_job(request, owner="owner:alice", idempotency_key="two-replicas")
            for manager in (api.manager, peer, peer, api.manager)
        ))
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


async def test_reopened_api_replays_before_full_capacity_and_changed_configuration(capture_api, monkeypatch):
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
        "/jobs", headers={"Idempotency-Key": "different-operation"},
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
        {"url": "https://example.com/other"}, {"reuse_cache": True}, {"tags": ["another-tag"]},
        {"profile_id": "another-login"}, {"semantic_post_enabled": True}, {"viewport_width": 900},
    ):
        response = await api.client.post("/jobs", headers=headers, json={**_BODY, **changes})
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "idempotency-key-conflict"
    other_operation = await api.client.post(f"/jobs/{job_id}/reprocess", headers=headers, json={})
    assert other_operation.status_code == 409, other_operation.text
    assert other_operation.json()["detail"]["code"] == "idempotency-key-conflict"
    assert _counts(api.store) == {"runs": 1, "dispatches": 1, "receipts": 1}


@pytest.mark.parametrize("values", [
    [b""], [b" "], [b"two words"], [b"x" * 201], [b"tab\tkey"], [b"non-ascii-\xff"],
    [b"first", b"second"],
])
async def test_invalid_or_duplicate_header_is_rejected_before_admission(capture_api, values):
    api = capture_api
    headers = [(b"Idempotency-Key", value) for value in values]
    response = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert response.status_code == 400, response.text
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    assert api.calls == []


async def test_no_key_keeps_distinct_capture_admissions(capture_api):
    api = capture_api
    responses = await asyncio.gather(*(
        api.client.post("/jobs", json=_BODY) for _ in range(2)
    ))
    assert all(response.status_code == 202 for response in responses)
    identities = {response.json()["id"] for response in responses}
    assert len(identities) == 2
    api.release.set()
    for job_id in identities:
        await _state(api.manager, job_id, "DONE")
    assert set(api.calls) == identities and len(api.calls) == 2
    assert _counts(api.store) == {"runs": 2, "dispatches": 2, "receipts": 0}


async def test_same_key_isolated_between_owners_and_shared_by_rotated_keys(capture_api, monkeypatch):
    api = capture_api
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", replace(main.settings, REQUIRE_API_KEY=True))
    with api.store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        rotated, _ = create_api_key(session, "Alice rotated", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)

    def headers(key):
        return {main.settings.API_KEY_HEADER: key, "Idempotency-Key": "shared-opaque-key"}

    denied = await api.client.post("/jobs", headers={"Idempotency-Key": "shared-opaque-key"}, json=_BODY)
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
    assert sum(
        event.get("snapshot", {}).get("state") == "CANCELLED"
        for event in api.store.read_job_events(job_id, owner=None)
    ) == 1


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
    async with httpx.AsyncClient(transport=DropReceipt(app=main.app), base_url="http://test") as lost:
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


async def test_cancelled_admission_drains_committed_native_write_before_peer_retry(capture_api, monkeypatch):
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
    first = asyncio.create_task(api.manager.create_job(
        JobCreateRequest.model_validate(_BODY), idempotency_key="cancel-after-commit",
    ))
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
        second = asyncio.create_task(api.client.post(
            "/jobs", headers={"Idempotency-Key": "cancel-after-commit"}, json=_BODY,
        ))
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
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)


async def test_failed_admission_rolls_back_receipt_and_same_key_can_retry(capture_api, monkeypatch):
    api = capture_api
    append = api.store._append_event_in_session

    def fail_event(*args, **kwargs):
        raise OSError("The initial event could not commit")

    monkeypatch.setattr(api.store, "_append_event_in_session", fail_event)
    headers = {"Idempotency-Key": "atomic-admission"}
    refused = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["code"] == "event-journal-unavailable"
    assert _counts(api.store) == {"runs": 0, "dispatches": 0, "receipts": 0}
    assert api.calls == []
    monkeypatch.setattr(api.store, "_append_event_in_session", append)
    accepted = await api.client.post("/jobs", headers=headers, json=_BODY)
    assert accepted.status_code == 202, accepted.text
    _assert_one_admission(api.store, accepted.json()["id"])


async def test_keyed_cache_hit_keeps_a_durable_dispatch_and_reusable_receipt(capture_api, monkeypatch):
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
    capture_api, tmp_path, monkeypatch,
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
    responses = await asyncio.gather(*(
        api.client.post("/jobs/source/reprocess", headers=headers, json=body) for _ in range(3)
    ))
    assert all(response.status_code == 202 for response in responses), [response.text for response in responses]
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
    capture_api, tmp_path, monkeypatch, retired_source,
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
        "/jobs/source/reprocess", json=body,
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
            job_id=target, owner="owner:alice", request_identity=identity,
        )
        assert frozen is not None and frozen.dom_snapshot == source.dom_snapshot
        assert [tile.png_bytes for tile in frozen.tiles] == [tile.png_bytes for tile in source.tiles]
    fresh = await api.client.post(
        "/jobs/source/reprocess", json=body,
        headers={**headers, "Idempotency-Key": "new-source-request"},
    )
    assert fresh.status_code == 404, fresh.text
    assert api.calls == [target]
    assert _counts(cold.store) == {
        "runs": 1 if retired_source == "deleted" else 2, "dispatches": 1, "receipts": 1,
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


async def test_concurrent_existing_receipts_reserve_local_recovery_capacity(capture_api, monkeypatch):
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
            assert response.status_code == 202 and response.json()["state"] == "QUEUED", response.text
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
        second = asyncio.create_task(api.client.post("/jobs", headers=second_headers, json=second_body))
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
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)


async def test_lost_redis_acknowledgement_replays_saved_backend_and_delivery(capture_api, monkeypatch):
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
