from __future__ import annotations

from collections.abc import MutableMapping
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import io
import json
import sqlite3
import tarfile
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine, select
import zstandard as zstd

from app.store import (
    CAPTURE_ADMISSION_RESULT_MAX_BYTES,
    CaptureAdmission,
    CaptureAdmissionConflict,
    CaptureAdmissionGone,
    CaptureAdmissionRecord,
    CaptureDispatch,
    CaptureSourceCheckpoint,
    DispatchCapacityError,
    LinkRecord,
    OCRTileCheckpoint,
    RunRecord,
    StorageConfig,
    Store,
    _build_runtime_cache_key,
)
from app.tiler import TileSlice
from app.schemas import (
    ConcurrencyWindow,
    JobCreateRequest,
    ManifestEnvironment,
    ManifestMetadata,
    ManifestOCRBatch,
    ManifestOCRQuota,
    ManifestScrollPolicy,
    ManifestSweepStats,
    ManifestTimings,
    ViewportSettings,
)


@pytest.mark.parametrize("use_async", [False, True])
async def test_run_pages_count_without_loading_history_and_keep_filters(tmp_path, use_async):
    from sqlalchemy import event
    from app.auth import AUTH_CONTEXT, AuthContext
    from app.store import RunRecord

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    actor = AuthContext(
        api_key_id=1, api_key_name="Alice", api_key_prefix="a", owner="alice", rate_limit=100
    )
    token = AUTH_CONTEXT.set(actor)
    started = datetime.now(timezone.utc)
    with store.session() as session:
        for index in range(128):
            for owner in (actor.owner_key, "other-owner"):
                session.add(
                    RunRecord(
                        id=f"{owner}-{index:04d}",
                        url=(
                            "https://example.com/literal%_needle"
                            if index == 5
                            else f"https://example.com/CAPTURE/{index}"
                        ),
                        owner_key=owner,
                        started_at=started,
                        status="DONE",
                        profile_id="main",
                        tags=["ready", "quote'and%_"],
                        cache_path=str(tmp_path),
                        manifest_path=str(tmp_path / "manifest.json"),
                    )
                )
        session.commit()
    loaded = []

    def on_load(record, context):
        loaded.append(record.id)

    event.listen(RunRecord, "load", on_load)
    options = dict(
        owner="other-owner",
        enforce_owner=True,
        state="DONE",
        profile_id="main",
        tag="quote'and%_",
        cache_hit=False,
        limit=7,
        offset=14,
    )

    async def listing(**filters):
        if use_async:
            return await store.alist_runs(**filters)
        return store.list_runs(**filters)

    try:
        rows, total = await listing(**options)
        assert total == 128
        assert [row.id for row in rows] == [f"{actor.owner_key}-{i:04d}" for i in range(14, 21)]
        # A seven-row page must not hydrate all matching records for COUNT.
        assert len(loaded) == 7
        loaded.clear()
        rows, total = await listing(**{**options, "offset": 0, "url_contains": "%_"})
        assert total == 1
        assert [row.id for row in rows] == [f"{actor.owner_key}-0005"]
        assert len(loaded) == 1
        rows, total = await listing(**{**options, "offset": 500})
        assert rows == [] and total == 128
        rows, total = await listing(**{**options, "profile_id": ""})
        assert rows == [] and total == 0
        rows, total = await listing(**{**options, "tag": "quote'and%"})
        assert rows == [] and total == 0
    finally:
        event.remove(RunRecord, "load", on_load)
        AUTH_CONTEXT.reset(token)
        await store.aclose()


async def test_async_cache_metrics_use_completion_ttl_and_real_artifacts(tmp_path):
    from datetime import timedelta
    from app.store import RunRecord

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"), cache_ttl_hours=24)
    now = datetime.now(timezone.utc)
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    with store.session() as session:
        for name, changes in {
            "long-capture": {"started_at": now - timedelta(days=3)},
            "duplicate-key": {"cache_key": "long-capture"},
            "cache-hit": {"cache_hit": True},
            "expired": {"finished_at": now - timedelta(days=2)},
            "invalidated": {"cache_invalidated": True},
            "failed-validation": {"validation_failure_count": 1},
            "missing-file": {"manifest_path": str(tmp_path / "missing.json")},
            "directory": {"manifest_path": str(tmp_path)},
            "not-finished": {"finished_at": None},
            "failed": {"status": "FAILED"},
        }.items():
            values = dict(
                id=name,
                url=f"https://example.com/{name}",
                started_at=now,
                finished_at=now,
                status="DONE",
                cache_key=name,
                manifest_path=str(manifest),
                cache_path=str(tmp_path),
            )
            session.add(RunRecord.model_validate({**values, **changes}))
        session.commit()
    expected = {
        "entries": 1,
        "hits": 1,
        "misses": 8,
        "invalidated": 1,
        "ttl_seconds": 86400,
        "enabled": True,
    }
    try:
        assert await store.acache_stats() == expected
        assert store.cache_stats() == expected
        store.cache_ttl_hours = -1
        assert await store.acache_stats() == {
            **expected,
            "entries": 0,
            "ttl_seconds": 0,
            "enabled": False,
        }
    finally:
        await store.aclose()


async def test_cancelled_artifact_reads_keep_io_admission_until_thread_exits(tmp_path, monkeypatch):
    import asyncio
    import threading

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    store._io_semaphore = asyncio.Semaphore(1)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_read(job_id):
        calls.append(job_id)
        started.set()
        assert release.wait(5), "test must release the worker thread"
        return "captured markdown"

    monkeypatch.setattr(store, "read_markdown", slow_read)
    first = asyncio.create_task(store.aread_markdown("first"))
    second = None
    try:
        assert await asyncio.to_thread(started.wait, 2)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        second = asyncio.create_task(store.aread_markdown("second"))
        await asyncio.sleep(0.02)
        assert not first.done()
        assert calls == ["first"]
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await asyncio.wait_for(second, 2) == "captured markdown"
        assert calls == ["first", "second"]
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )
        await store.aclose()


def test_bundle_refresh_includes_exports_created_after_first_download(tmp_path):
    import os

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    paths = store.allocate_run(
        job_id="exported", url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.write_manifest(job_id="exported", manifest={"job_id": "exported", "tiles_total": 0})
    store.update_status(job_id="exported", status="DONE")
    archive = store.resolve_artifact("exported", "bundle.tar.zst")
    assert not any(
        row["path"].startswith("exports/") for row in store.load_bundle(archive)["files"]
    )
    exported = paths.root / "exports" / "source-hash" / "out.html"
    exported.parent.mkdir(parents=True)
    exported.write_text("<!doctype html><h1>Captured article</h1>", encoding="utf-8")
    os.utime(archive, ns=(1, 1))
    refreshed = store.resolve_artifact("exported", "bundle.tar.zst")
    assert refreshed == archive
    assert any(
        row["path"] == "exports/source-hash/out.html"
        for row in store.load_bundle(refreshed)["files"]
    )


def test_bundle_refresh_detects_atomic_export_published_during_compression(tmp_path, monkeypatch):
    import os
    from threading import Event

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    paths = store.allocate_run(
        job_id="late-export", url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.write_manifest(job_id="late-export", manifest={"job_id": "late-export", "tiles_total": 0})
    store.update_status(job_id="late-export", status="DONE")
    destination = paths.root / "exports" / "source-hash" / "fmd-0.9.0-v1" / "html"
    destination.parent.mkdir(parents=True)
    prepared = tmp_path / "prepared-export"
    prepared.mkdir()
    for name, content in (
        ("out.html", "<!doctype html><h1>Late export</h1>"),
        ("receipt.json", "{}"),
    ):
        path = prepared / name
        path.write_text(content, encoding="utf-8")
        os.utime(path, ns=(1, 1))
    os.utime(prepared, ns=(1, 1))

    scanned, release = Event(), Event()
    original_add = tarfile.TarFile.add

    def hold_after_scan(archive, name, *args, **kwargs):
        result = original_add(archive, name, *args, **kwargs)
        if Path(name) == paths.root:
            scanned.set()
            assert release.wait(5), "test must release compression"
        return result

    with ThreadPoolExecutor(max_workers=1) as executor:
        with monkeypatch.context() as patch:
            patch.setattr(tarfile.TarFile, "add", hold_after_scan)
            first = executor.submit(store.build_bundle, job_id="late-export")
            try:
                assert scanned.wait(3)
                # Atomic publication changes the parent directory timestamp;
                # the document and receipt retain their pre-render timestamps.
                prepared.rename(destination)
            finally:
                release.set()
            archive = first.result(timeout=3)

    expected = "exports/source-hash/fmd-0.9.0-v1/html/out.html"
    assert not any(row["path"] == expected for row in store.load_bundle(archive)["files"])
    # Freshness must not depend on archive/source wall-clock ordering.
    future_stamp = archive.stat().st_mtime_ns + 10**12
    os.utime(archive, ns=(future_stamp, future_stamp))
    refreshed = store.resolve_artifact("late-export", "bundle.tar.zst")
    assert any(row["path"] == expected for row in store.load_bundle(refreshed)["files"])
    stable_stat = refreshed.stat()
    assert store.resolve_artifact("late-export", "bundle.tar.zst") == refreshed
    assert refreshed.stat().st_ino == stable_stat.st_ino
    assert refreshed.stat().st_mtime_ns == stable_stat.st_mtime_ns
    store.engine.dispose()


def test_event_journal_is_atomic_durable_and_owner_scoped(tmp_path):
    from app.auth import AUTH_CONTEXT, AuthContext, claim_resource

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    owner = AuthContext(
        api_key_id=1, api_key_name="Alice", api_key_prefix="a", owner="alice", rate_limit=100
    )
    token = AUTH_CONTEXT.set(owner)
    try:
        claim_resource(store, "job:journal")
        store.allocate_run(
            job_id="journal",
            url="https://example.com/journal",
            started_at=datetime.now(timezone.utc),
        )
        first = store.append_job_event(
            job_id="journal",
            owner=owner.owner_key,
            entry={"event": "snapshot", "snapshot": {"state": "NAVIGATING"}},
        )
        second = store.append_job_event(
            job_id="journal",
            owner=owner.owner_key,
            entry={"event": "probe", "data": {"invoice": 7319}},
        )
        assert first["sequence"] == first["snapshot"]["sequence"] == 0
        assert second["sequence"] == 1
        assert first["cursor"].split(":")[0] == second["cursor"].split(":")[0]
        assert second["cursor"].endswith(":1")
        reopened = Store(store.config)
        try:
            assert reopened.read_job_events("journal", owner=owner.owner_key) == [first, second]
            epoch, sequence, events = reopened.read_global_events(owner=owner.owner_key)
            assert sequence == 2 and events == [first, second] and second["cursor"] == f"{epoch}:1"
            assert reopened.read_job_events("journal", owner="owner:bob") == []
            with pytest.raises(PermissionError):
                reopened.append_job_event(
                    job_id="journal", owner="owner:bob", entry={"event": "forged"}
                )
            with pytest.raises(ValueError):
                reopened.append_job_event(
                    job_id="journal",
                    owner=owner.owner_key,
                    entry={"event": "invalid", "value": float("nan")},
                )
            for limit in (0, 501):
                with pytest.raises(ValueError):
                    reopened.read_job_events("journal", owner=owner.owner_key, limit=limit)
                with pytest.raises(ValueError):
                    reopened.read_global_events(owner=owner.owner_key, limit=limit)
            assert reopened.read_global_events(owner=owner.owner_key) == (epoch, sequence, events)
        finally:
            reopened.engine.dispose()
    finally:
        AUTH_CONTEXT.reset(token)
        store.engine.dispose()


@pytest.mark.parametrize("owner", [None, "owner:first-subscription"])
def test_empty_global_feed_is_read_only_and_keeps_epoch_after_first_event(tmp_path, owner):
    from concurrent.futures import ThreadPoolExecutor
    import sqlite3
    from uuid import uuid4

    from app.store import EventCursorRecord

    store = _storage(tmp_path)
    store.allocate_run(
        job_id="first-event",
        url="https://example.com/first-event",
        started_at=datetime.now(timezone.utc),
        owner=owner,
    )
    legacy_epoch = uuid4().hex
    with store.session() as session:
        session.add(EventCursorRecord(scope_key="owner:legacy", epoch=legacy_epoch))
        session.commit()
    peer = Store(store.config)
    writer = sqlite3.connect(store.db_path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                first_read = pool.submit(store.read_global_events, owner=owner)
                peer_read = pool.submit(peer.read_global_events, owner=owner)
                first = first_read.result(timeout=0.5)
                assert peer_read.result(timeout=0.5) == first
                epoch, sequence, entries = first
                assert sequence == 0 and entries == []
                if owner is not None:
                    assert (
                        writer.execute(
                            "SELECT count(*) FROM event_cursors WHERE scope_key = ?", (owner,)
                        ).fetchone()[0]
                        == 0
                    )
            finally:
                writer.rollback()

        committed = peer.append_job_event(
            job_id="first-event", owner=owner, entry={"event": "first"}
        )
        assert committed["cursor"] == f"{epoch}:0"
        assert store.read_global_events(owner=owner) == (epoch, 1, [committed])
        other_epoch, other_sequence, other_entries = store.read_global_events(owner="owner:other")
        assert other_epoch != epoch and other_sequence == 0 and other_entries == []
        assert peer.read_global_events(owner="owner:legacy") == (legacy_epoch, 0, [])

        separate = _storage(tmp_path / "separate-database")
        try:
            assert separate.read_global_events(owner=owner)[0] != epoch
        finally:
            separate.engine.dispose()
    finally:
        writer.close()
        peer.engine.dispose()
        store.engine.dispose()


def test_competing_journal_writers_allocate_unique_dense_sequences(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    store = Store(config)
    store.allocate_run(
        job_id="shared", url="https://example.com/shared", started_at=datetime.now(timezone.utc)
    )
    writers = [Store(config) for _ in range(4)]
    barrier = Barrier(4)

    def append(worker):
        barrier.wait(timeout=5)
        return [
            writers[worker].append_job_event(
                job_id="shared",
                owner=None,
                entry={"event": "probe", "data": {"worker": worker, "value": index}},
            )
            for index in range(12)
        ]

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(append, range(4)))
        records = [entry for group in results for entry in group]
        assert sorted(entry["sequence"] for entry in records) == list(range(48))
        assert sorted(int(entry["cursor"].split(":")[1]) for entry in records) == list(range(48))
        assert len({entry["cursor"].split(":")[0] for entry in records}) == 1
        persisted = store.read_job_events("shared", owner=None)
        assert [entry["sequence"] for entry in persisted] == list(range(48))
        assert {(entry["data"]["worker"], entry["data"]["value"]) for entry in persisted} == {
            (worker, value) for worker in range(4) for value in range(12)
        }
    finally:
        for writer in writers:
            writer.engine.dispose()
        store.engine.dispose()


@pytest.mark.parametrize("terminal", ["DONE", "FAILED", "CANCELLED"])
def test_terminal_crash_recovery_appends_one_current_observation(tmp_path, terminal):
    from concurrent.futures import ThreadPoolExecutor

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    store.allocate_run(
        job_id="crash", url="https://example.com/crash", started_at=datetime.now(timezone.utc)
    )
    previous = store.append_job_event(
        job_id="crash",
        owner=None,
        entry={
            "event": "snapshot",
            "snapshot": {
                "id": "crash",
                "url": "https://example.com/crash",
                "state": "PERSISTING",
                "progress": {"done": 1, "total": 1},
            },
        },
    )
    store.update_status(job_id="crash", status=terminal, finished_at=datetime.now(timezone.utc))
    peers = [Store(store.config) for _ in range(2)]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda peer: peer.recover_terminal_event(job_id="crash", owner=None), peers
                )
            )
        recovered = [result for result in results if result is not None]
        assert len(recovered) == 1
        event = recovered[0]
        assert event["sequence"] == previous["sequence"] + 1
        assert event["snapshot"]["state"] == terminal
        assert event["data"] == {
            "reason": "terminal-record-recovery",
            "previous_sequence": previous["sequence"],
        }
        assert store.read_job_events("crash", owner=None) == [previous, event]
        assert store.recover_terminal_event(job_id="crash", owner=None) is None
        assert store.recover_terminal_event(job_id="crash", owner="owner:foreign") is None
    finally:
        for peer in peers:
            peer.engine.dispose()
        store.engine.dispose()


def test_acknowledged_cancellation_recovery_updates_run_without_duplicate_event(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    store.allocate_run(
        job_id="cancel-window",
        url="https://example.com/cancel",
        started_at=datetime.now(timezone.utc),
    )
    store.update_status(job_id="cancel-window", status="CAPTURING")
    cancelled = store.append_job_event(
        job_id="cancel-window",
        owner=None,
        entry={"event": "snapshot", "snapshot": {"state": "CANCELLED"}},
    )
    try:
        assert store.recover_terminal_event(job_id="cancel-window", owner=None) is None
        record = store.fetch_run("cancel-window")
        assert (
            record is not None and record.status == "CANCELLED" and record.finished_at is not None
        )
        assert store.read_job_events("cancel-window", owner=None) == [cancelled]
    finally:
        store.engine.dispose()


def _storage(tmp_path: Path) -> Store:
    cache_root = tmp_path / "cache"
    db_path = tmp_path / "runs.db"
    config = StorageConfig(cache_root=cache_root, db_path=db_path)
    return Store(config=config)


def _allocate_run(
    store: Store,
    *,
    job_id: str = "run-123",
    started_at: datetime | None = None,
    cache_key: str | None = None,
) -> tuple[str, Path]:
    started = started_at or datetime(2025, 11, 8, 8, 0, tzinfo=timezone.utc)
    paths = store.allocate_run(
        job_id=job_id,
        url="https://example.com",
        started_at=started,
        cache_key=cache_key,
    )
    return job_id, paths.root


def _reserve_capture_dispatch(store: Store, job_id: str, *, backend: str = "redis") -> dict:
    request = JobCreateRequest(
        url=f"https://example.com/{job_id}", tags=["retained"], reuse_cache=False
    ).model_dump(mode="json")
    assert store.reserve_dispatch(
        job_id=job_id,
        owner="alice",
        request=request,
        cache_key=f"key-{job_id}",
        snapshot={"id": job_id, "url": request["url"], "state": "QUEUED"},
        limit=1000,
        backend=backend,
    )
    return request


def _capture_admission_identity(*, key: str = "one-client-request") -> CaptureAdmission:
    return CaptureAdmission(
        key_sha256=hashlib.sha256(key.encode()).hexdigest(),
        request_sha256=hashlib.sha256(b"validated public request").hexdigest(),
        operation="capture",
    )


def _reserve_capture_admission(
    store: Store,
    *,
    job_id: str = "admitted",
    owner: str | None = "alice",
    admission: CaptureAdmission | None = None,
    result: dict[str, Any] | None = None,
    snapshot: dict[str, Any] | None = None,
    limit: int = 1000,
    backend: str = "local",
) -> bool:
    request = JobCreateRequest(
        url="https://example.com/idempotent#route",
        tags=["retained"],
        reuse_cache=False,
    ).model_dump(mode="json")
    return store.reserve_dispatch(
        job_id=job_id,
        owner=owner,
        request=request,
        cache_key=f"admission-{job_id}",
        snapshot=snapshot
        if snapshot is not None
        else {
            "id": job_id,
            "url": request["url"],
            "state": "QUEUED",
        },
        limit=limit,
        backend=backend,
        admission=admission or _capture_admission_identity(),
        admission_result={} if result is None else result,
    )


@pytest.mark.parametrize("owner", ["alice", None])
@pytest.mark.parametrize("backend", ["local", "redis"])
def test_capture_admission_survives_restart_and_replays_one_immutable_result(
    tmp_path, owner, backend
):
    store = _storage(tmp_path)
    admission = _capture_admission_identity()
    metadata: dict[str, Any] = {"new_job_id": "admitted", "nested": {"values": ["saved"]}}
    expected = deepcopy(metadata)
    try:
        assert store.fetch_capture_admission(owner=owner, admission=admission) is None
        assert _reserve_capture_admission(store, owner=owner, backend=backend, result=metadata)
        metadata["nested"]["values"].append("not retained")
        receipt = store.fetch_capture_admission(owner=owner, admission=admission)
        assert receipt is not None and receipt.job_id == "admitted" and receipt.result == expected
        receipt.result["nested"]["values"].append("not written back")
        record = store.fetch_run("admitted")
        assert record is not None
        manifest_path = record.manifest_path
        events = store.read_job_events("admitted", owner=owner)
        assert len(events) == 1
    finally:
        store.engine.dispose()
    reopened = Store(store.config)
    try:
        restored = reopened.fetch_capture_admission(owner=owner, admission=admission)
        assert restored is not None and restored.result == expected
        snapshot: dict[str, Any] = {}
        assert not _reserve_capture_admission(
            reopened,
            owner=owner,
            backend=backend,
            result=expected,
            snapshot=snapshot,
            limit=0,
        )
        assert snapshot == {"manifest_path": manifest_path, "state": "QUEUED"}
        assert reopened.read_job_events("admitted", owner=owner) == events
        with reopened.session() as session:
            rows = session.exec(select(CaptureAdmissionRecord)).all()
            assert len(rows) == 1
            assert rows[0].owner_key == owner
            assert rows[0].key_sha256 == admission.key_sha256
            assert b"one-client-request" not in rows[0].result_json
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize("same_job", [False, True])
def test_capture_admission_serializes_competing_store_instances(tmp_path, same_job):
    from threading import Barrier

    first = _storage(tmp_path)
    second = Store(first.config)
    stores = [first, second]
    ready = Barrier(2)
    admission = _capture_admission_identity()

    def reserve(index: int) -> bool | str:
        ready.wait(timeout=10)
        try:
            return _reserve_capture_admission(
                stores[index],
                job_id="shared" if same_job else f"candidate-{index}",
                admission=admission,
            )
        except CaptureAdmissionConflict:
            return "conflict"

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(reserve, range(2)))
        assert outcomes.count(True) == 1
        assert outcomes.count(False if same_job else "conflict") == 1
        receipt = first.fetch_capture_admission(owner="alice", admission=admission)
        assert receipt is not None
        with first.session() as session:
            assert len(session.exec(select(CaptureAdmissionRecord)).all()) == 1
            assert len(session.exec(select(RunRecord)).all()) == 1
            assert len(session.exec(select(CaptureDispatch)).all()) == 1
        assert len(first.read_job_events(receipt.job_id, owner="alice")) == 1
    finally:
        first.engine.dispose()
        second.engine.dispose()


def test_capture_admission_owner_namespaces_include_anonymous_without_collisions(tmp_path):
    store = _storage(tmp_path)
    admission = _capture_admission_identity()
    owners = [None, "null", "alice", "bob"]
    try:
        for index, owner in enumerate(owners):
            assert store.fetch_capture_admission(owner=owner, admission=admission) is None
            assert _reserve_capture_admission(store, job_id=f"owner-{index}", owner=owner)
        for index, owner in enumerate(owners):
            receipt = store.fetch_capture_admission(owner=owner, admission=admission)
            assert receipt is not None and receipt.job_id == f"owner-{index}"
        with store.session() as session:
            rows = session.exec(select(CaptureAdmissionRecord)).all()
            assert len({row.owner_scope for row in rows}) == len(owners)
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("changed", ["request", "operation", "target", "metadata"])
def test_capture_admission_conflicts_do_not_allocate_or_overwrite(tmp_path, changed):
    store = _storage(tmp_path)
    admission = _capture_admission_identity()
    conflicting = replace(
        admission,
        request_sha256="f" * 64 if changed == "request" else admission.request_sha256,
        operation="reprocess" if changed == "operation" else admission.operation,
    )
    try:
        assert _reserve_capture_admission(store)
        if changed in {"request", "operation"}:
            with pytest.raises(CaptureAdmissionConflict):
                store.fetch_capture_admission(owner="alice", admission=conflicting)
        with pytest.raises(CaptureAdmissionConflict):
            _reserve_capture_admission(
                store,
                job_id="other" if changed == "target" else "admitted",
                admission=conflicting,
                result={"changed": True} if changed == "metadata" else {},
                limit=0,
            )
        assert store.fetch_run("other") is None
        receipt = store.fetch_capture_admission(owner="alice", admission=admission)
        assert receipt is not None and receipt.job_id == "admitted" and receipt.result == {}
        assert len(store.read_job_events("admitted", owner="alice")) == 1
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("status", ["DONE", "FAILED", "CANCELLED"])
def test_capture_admission_terminal_target_remains_consumed(tmp_path, status):
    store = _storage(tmp_path)
    try:
        assert _reserve_capture_admission(store)
        with store.session() as session:
            run = session.get(RunRecord, "admitted")
            assert run is not None
            run.status = status
            run.finished_at = datetime.now(timezone.utc)
            session.add(run)
            session.commit()
        receipt = store.fetch_capture_admission(
            owner="alice", admission=_capture_admission_identity()
        )
        assert receipt is not None and receipt.job_id == "admitted"
        snapshot: dict[str, Any] = {}
        assert not _reserve_capture_admission(store, snapshot=snapshot, limit=0)
        assert snapshot["state"] == status
        assert len(store.read_job_events("admitted", owner="alice")) == 1
    finally:
        store.engine.dispose()


def test_capture_admission_deletion_retains_a_tombstone_across_restart(tmp_path):
    store = _storage(tmp_path)
    admission = _capture_admission_identity()
    try:
        assert _reserve_capture_admission(store)
        assert store.delete_run("admitted")
        with store.session() as session:
            assert len(session.exec(select(CaptureAdmissionRecord)).all()) == 1
            assert session.get(RunRecord, "admitted") is None
            assert session.get(CaptureDispatch, "admitted") is None
    finally:
        store.engine.dispose()
    reopened = Store(store.config)
    try:
        with pytest.raises(CaptureAdmissionGone):
            reopened.fetch_capture_admission(owner="alice", admission=admission)
        with pytest.raises(CaptureAdmissionGone):
            _reserve_capture_admission(reopened, job_id="replacement")
        assert reopened.fetch_run("replacement") is None
        assert _reserve_capture_admission(
            reopened,
            job_id="explicit-new-request",
            admission=_capture_admission_identity(key="another key"),
        )
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize(
    "owner,damage",
    [
        ("alice", "missing_grant"),
        ("alice", "foreign_grant"),
        (None, "foreign_grant"),
        ("alice", "run_owner"),
        (None, "run_owner"),
    ],
)
def test_capture_admission_refuses_revoked_or_reassigned_target(tmp_path, owner, damage):
    from app.auth import ResourceOwner

    store = _storage(tmp_path)
    try:
        assert _reserve_capture_admission(store, owner=owner)
        with store.session() as session:
            if damage == "run_owner":
                run = session.get(RunRecord, "admitted")
                assert run is not None
                run.owner_key = "another-owner"
                session.add(run)
            else:
                grant = session.get(ResourceOwner, "job:admitted")
                if damage == "missing_grant":
                    assert grant is not None
                    session.delete(grant)
                elif grant is not None:
                    grant.owner_key = "another-owner"
                    session.add(grant)
                else:
                    session.add(ResourceOwner(resource="job:admitted", owner_key="another-owner"))
            session.commit()
        with pytest.raises(CaptureAdmissionGone):
            store.fetch_capture_admission(owner=owner, admission=_capture_admission_identity())
        with pytest.raises(CaptureAdmissionGone):
            _reserve_capture_admission(store, owner=owner, job_id="replacement")
        assert store.fetch_run("replacement") is None
    finally:
        store.engine.dispose()


def test_capture_admission_capacity_failure_does_not_consume_a_key(tmp_path):
    store = _storage(tmp_path)
    admission = _capture_admission_identity()
    try:
        _reserve_capture_dispatch(store, "occupied")
        with pytest.raises(DispatchCapacityError):
            _reserve_capture_admission(store, limit=1)
        assert store.fetch_capture_admission(owner="alice", admission=admission) is None
        assert store.fetch_run("admitted") is None
        assert store.read_job_events("admitted", owner="alice") == []
        with store.session() as session:
            run = session.get(RunRecord, "occupied")
            assert run is not None
            run.status = "FAILED"
            session.add(run)
            session.commit()
        assert _reserve_capture_admission(store, limit=1)
        assert store.fetch_capture_admission(owner="alice", admission=admission) is not None
    finally:
        store.engine.dispose()


def test_capture_admission_event_failure_rolls_back_receipt_run_dispatch_and_grant(
    tmp_path, monkeypatch
):
    from app.auth import ResourceOwner

    store = _storage(tmp_path)

    def fail_after_flush(session: Session, **kwargs) -> None:
        assert session.get(RunRecord, "admitted") is not None
        assert session.get(CaptureDispatch, "admitted") is not None
        assert session.get(ResourceOwner, "job:admitted") is not None
        assert len(session.exec(select(CaptureAdmissionRecord)).all()) == 1
        raise OSError("event persistence interrupted")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_append_event_in_session", fail_after_flush)
            with pytest.raises(OSError, match="event persistence interrupted"):
                _reserve_capture_admission(store)
        with store.session() as session:
            assert session.get(RunRecord, "admitted") is None
            assert session.get(CaptureDispatch, "admitted") is None
            assert session.get(ResourceOwner, "job:admitted") is None
            assert session.exec(select(CaptureAdmissionRecord)).all() == []
        assert store.read_job_events("admitted", owner="alice") == []
        assert _reserve_capture_admission(store)
        assert len(store.read_job_events("admitted", owner="alice")) == 1
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    "field,value",
    [
        ("key_sha256", "a" * 63),
        ("key_sha256", "A" * 64),
        ("request_sha256", "g" * 64),
        ("operation", "unknown"),
    ],
)
def test_capture_admission_rejects_invalid_identity_before_writing(tmp_path, field, value):
    store = _storage(tmp_path)
    admission = replace(_capture_admission_identity(), **{field: value})
    try:
        with pytest.raises(ValueError):
            store.fetch_capture_admission(owner="alice", admission=admission)
        with pytest.raises(ValueError):
            _reserve_capture_admission(store, admission=admission)
        assert store.fetch_run("admitted") is None
        with store.session() as session:
            assert session.exec(select(CaptureAdmissionRecord)).all() == []
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    "result",
    [
        {"new_job_id": "another-target"},
        {"number": float("nan")},
        {"nested": {1: "not a JSON key"}},
        {"text": "x" * CAPTURE_ADMISSION_RESULT_MAX_BYTES},
        {"text": "\ud800"},
    ],
)
def test_capture_admission_rejects_invalid_or_oversized_result_before_writing(tmp_path, result):
    store = _storage(tmp_path)
    try:
        with pytest.raises(ValueError):
            _reserve_capture_admission(store, result=result)
        assert store.fetch_run("admitted") is None
        assert (
            store.fetch_capture_admission(owner="alice", admission=_capture_admission_identity())
            is None
        )
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("damage", ["digest", "invalid_json", "oversized", "owner"])
def test_capture_admission_damaged_receipt_is_not_an_unused_key(tmp_path, damage):
    store = _storage(tmp_path)
    try:
        assert _reserve_capture_admission(store)
        with store.session() as session:
            row = session.exec(select(CaptureAdmissionRecord)).one()
            if damage == "owner":
                row.owner_key = "another-owner"
            else:
                row.result_json = (
                    b"[]"
                    if damage == "digest"
                    else b"xx"
                    if damage == "invalid_json"
                    else b" " * (CAPTURE_ADMISSION_RESULT_MAX_BYTES + 1)
                )
                row.result_size = len(row.result_json)
                if damage != "digest":
                    row.result_sha256 = hashlib.sha256(row.result_json).hexdigest()
            session.add(row)
            session.commit()
        with pytest.raises(CaptureAdmissionGone):
            store.fetch_capture_admission(owner="alice", admission=_capture_admission_identity())
        with pytest.raises(CaptureAdmissionGone):
            _reserve_capture_admission(store, job_id="replacement")
        assert store.fetch_run("replacement") is None
    finally:
        store.engine.dispose()


def test_capture_admission_cannot_retroactively_claim_an_existing_target(tmp_path):
    store = _storage(tmp_path)
    try:
        _reserve_capture_dispatch(store, "admitted")
        with pytest.raises(CaptureAdmissionConflict):
            _reserve_capture_admission(store)
        assert (
            store.fetch_capture_admission(owner="alice", admission=_capture_admission_identity())
            is None
        )
        assert len(store.read_job_events("admitted", owner="alice")) == 1
    finally:
        store.engine.dispose()


def _capture_checkpoint_fixture(
    store: Store, *, backend: str = "local", profile_id=None, owner="alice"
):
    import pyvips

    from app.capture import CaptureManifest, CaptureResult, ScrollPolicy, SweepStats
    from app.capture_warnings import CaptureWarningEntry
    from app.tiler import _slice_sync

    request = JobCreateRequest(
        url="https://example.com/article#original",
        profile_id=profile_id,
        reuse_cache=False,
    ).model_dump(mode="json")
    identity = {
        "schema_version": 1,
        "request": request,
        "capture_cache_seed": "b" * 64,
        "capture_cache_key": "c" * 64,
        "profile_state_sha256": "a" * 64 if profile_id else None,
    }
    store.reserve_dispatch(
        job_id="checkpoint",
        owner=owner,
        request=request,
        cache_key="c" * 64,
        snapshot={"id": "checkpoint", "url": request["url"], "state": "QUEUED"},
        limit=10,
        backend=backend,
    )
    assert store.claim_dispatch(
        job_id="checkpoint",
        owner=owner,
        request=request,
        recover_interrupted=False,
        expected_backend=backend,
    )
    image = (pyvips.Image.black(160, 250, bands=3) + [17, 34, 51]).cast("uchar")
    tiles = _slice_sync(image.pngsave_buffer(), 32, 0, 0, 160, 1)
    manifest = CaptureManifest(
        url=request["url"],
        cft_label="controlled-fixture",
        cft_version="chrome-130.0.6723.69",
        playwright_channel="chromium",
        playwright_version="1.51.0",
        browser_transport="cdp",
        screenshot_style_hash="d" * 64,
        viewport_width=160,
        viewport_height=250,
        device_scale_factor=1,
        long_side_px=160,
        capture_ms=12,
        tiles_total=len(tiles),
        scroll_policy=ScrollPolicy(0, 10, 32, 218),
        sweep_stats=SweepStats(1, 250, 0, 0, 1, 1.0),
        user_agent="controlled-fixture",
        shrink_retry_limit=2,
        blocklist_version="test",
        blocklist_hits={},
        warnings=[CaptureWarningEntry("retained", "Source warning", 1, 1)],
        overlap_match_ratio=1.0,
        validation_failures=[],
        profile_id=profile_id,
        profile_state_sha256=identity["profile_state_sha256"],
        request_options=request,
        source_metadata={"title": "Original article"},
    )
    capture = CaptureResult(
        tiles=tiles,
        manifest=manifest,
        abandoned_tiles=[replace(tiles[0], index=5)],
        dom_snapshot=b"<html><a href='/source'>Original article</a></html>",
        dom_overlay=[{"href": "/source", "text": "Original article", "y": 21.5}],
        document_url="https://example.com/final/article#original",
    )
    return request, identity, capture


def _ocr_checkpoint_fixture(store, *, owner="alice", backend="local", markdown="Captured text"):
    request, identity, capture = _capture_checkpoint_fixture(store, owner=owner, backend=backend)
    digest = store.write_capture_source(
        job_id="checkpoint", capture=capture, request_identity=identity
    )
    key = {
        "job_id": "checkpoint",
        "owner": owner,
        "source_sha256": digest,
        "tile_index": 0,
        "tile_sha256": capture.tiles[0].sha256,
        "request_sha256": "e" * 64,
    }
    result = {
        "markdown": markdown,
        "telemetry": {
            "tile_ids": ("checkpoint-tile-0000",),
            "latency_ms": 12,
            "status_code": 200,
            "request_id": "original-request",
            "payload_bytes": 321,
            "attempts": 2,
            "requested_model": "requested-model",
            "served_model": None,
            "usage": {"input_tokens": 7, "output_tokens": 5},
            "reused": False,
        },
        "served_model": "requested-model",
        "prompt_template": "generic-ocr",
    }
    return request, capture, key, result


@pytest.mark.parametrize("backend", ["local", "redis"])
@pytest.mark.parametrize("owner", ["alice", None])
async def test_ocr_tile_checkpoint_survives_restart_without_preview_truncation(
    tmp_path, backend, owner
):
    store = _storage(tmp_path)
    markdown = "# Complete OCR\n" + "Long retained text: λ文字.\n" * 1000
    request, capture, key, result = _ocr_checkpoint_fixture(
        store,
        owner=owner,
        backend=backend,
        markdown=markdown,
    )
    assert store.read_ocr_tile_checkpoint(**key) is None
    store.write_ocr_tile_checkpoint(**key, result=result)
    original = store.fetch_run("checkpoint")
    assert original is not None
    original_root = original.cache_path
    await store.aclose()
    reopened = Store(store.config)
    try:
        assert reopened.claim_dispatch(
            job_id="checkpoint",
            owner=owner,
            request=request,
            recover_interrupted=True,
            expected_backend=backend,
        )
        current = reopened.fetch_run("checkpoint")
        assert current is not None and current.cache_path != original_root
        expected = json.loads(json.dumps(result))
        restored = reopened.read_ocr_tile_checkpoint(**key)
        assert restored is not None
        assert restored == expected and restored["markdown"] == markdown
        assert restored["served_model"] == "requested-model"
        assert restored["telemetry"]["served_model"] is None
        restored["telemetry"]["usage"]["input_tokens"] = 999
        assert reopened.read_ocr_tile_checkpoint(**key) == expected
        # A different request fingerprint or tile is a miss, never borrowed output.
        assert (
            reopened.read_ocr_tile_checkpoint(
                job_id=key["job_id"],
                owner=owner,
                source_sha256=key["source_sha256"],
                tile_index=0,
                tile_sha256=capture.tiles[0].sha256,
                request_sha256="f" * 64,
            )
            is None
        )
        assert len(capture.tiles) > 1
        assert (
            reopened.read_ocr_tile_checkpoint(
                job_id=key["job_id"],
                owner=owner,
                source_sha256=key["source_sha256"],
                tile_index=1,
                tile_sha256=capture.tiles[1].sha256,
                request_sha256=key["request_sha256"],
            )
            is None
        )
        with reopened.session() as session:
            rows = session.exec(select(OCRTileCheckpoint)).all()
            assert len(rows) == 1
            row = rows[0]
            assert row.owner_key == owner and row.source_sha256 == key["source_sha256"]
            assert row.result_size == len(row.result_json) > 8192
            assert row.result_sha256 == hashlib.sha256(row.result_json).hexdigest()
    finally:
        await reopened.aclose()


async def test_ocr_tile_checkpoint_publication_is_idempotent_and_immutable(tmp_path):
    store = _storage(tmp_path)
    _, _, key, result = _ocr_checkpoint_fixture(store, markdown="")
    try:
        # Concurrent identical successful receipts must converge on one row.
        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [
                workers.submit(store.write_ocr_tile_checkpoint, **key, result=result)
                for _ in range(2)
            ]
            for future in futures:
                future.result(timeout=10)
        store.write_ocr_tile_checkpoint(**key, result=dict(reversed(list(result.items()))))
        changed = {**result, "markdown": "A different provider response"}
        with pytest.raises(ValueError, match="cannot be replaced"):
            store.write_ocr_tile_checkpoint(**key, result=changed)
        assert store.read_ocr_tile_checkpoint(**key) == json.loads(json.dumps(result))
        with store.session() as session:
            assert len(session.exec(select(OCRTileCheckpoint)).all()) == 1
    finally:
        await store.aclose()


@pytest.mark.parametrize(
    "mismatch", ["foreign_owner", "anonymous_owner", "missing_grant", "changed_grant"]
)
async def test_ocr_tile_checkpoint_rechecks_ownership_on_every_operation(tmp_path, mismatch):
    from app.auth import ResourceOwner

    store = _storage(tmp_path)
    _, _, key, result = _ocr_checkpoint_fixture(store)
    try:
        store.write_ocr_tile_checkpoint(**key, result=result)
        if mismatch in {"foreign_owner", "anonymous_owner"}:
            key["owner"] = "other-owner" if mismatch == "foreign_owner" else None
        else:
            with store.session() as session:
                grant = session.get(ResourceOwner, "job:checkpoint")
                assert grant is not None
                if mismatch == "missing_grant":
                    session.delete(grant)
                else:
                    grant.owner_key = "other-owner"
                    session.add(grant)
                session.commit()
        with pytest.raises(KeyError):
            store.read_ocr_tile_checkpoint(**key)
        with pytest.raises(KeyError):
            store.write_ocr_tile_checkpoint(**key, result=result)
    finally:
        await store.aclose()


@pytest.mark.parametrize(
    "mismatch", ["source", "tile", "tile_index", "descriptor", "cancelled", "terminal"]
)
async def test_ocr_tile_checkpoint_rechecks_source_and_publication_intent(tmp_path, mismatch):
    store = _storage(tmp_path)
    _, _, key, result = _ocr_checkpoint_fixture(store)
    try:
        store.write_ocr_tile_checkpoint(**key, result=result)
        if mismatch in {"source", "tile", "tile_index"}:
            field = {"source": "source_sha256", "tile": "tile_sha256", "tile_index": "tile_index"}[
                mismatch
            ]
            key[field] = 999 if mismatch == "tile_index" else "f" * 64
        elif mismatch == "descriptor":
            with store.session() as session:
                checkpoint = session.get(CaptureSourceCheckpoint, "checkpoint")
                assert checkpoint is not None
                path = store.config.cache_root / checkpoint.artifact_root / "capture.json"
            path.write_bytes(path.read_bytes() + b" ")
        elif mismatch == "cancelled":
            assert store.request_dispatch_cancel(
                job_id="checkpoint", owner="alice", reason="User cancelled"
            )
        else:
            with store.session() as session:
                run = session.get(RunRecord, "checkpoint")
                assert run is not None
                run.status = "DONE"
                session.add(run)
                session.commit()
        if mismatch in {"cancelled", "terminal"}:
            # Existing evidence remains readable; late writes cannot revive the job.
            assert store.read_ocr_tile_checkpoint(**key) == json.loads(json.dumps(result))
            key["request_sha256"] = "f" * 64
        else:
            with pytest.raises(ValueError):
                store.read_ocr_tile_checkpoint(**key)
        with pytest.raises(ValueError):
            store.write_ocr_tile_checkpoint(**key, result=result)
        with store.session() as session:
            assert len(session.exec(select(OCRTileCheckpoint)).all()) == 1
    finally:
        await store.aclose()


@pytest.mark.parametrize(
    "corruption", ["digest", "invalid_json", "size", "text_blob", "owner", "tile"]
)
async def test_ocr_tile_checkpoint_corruption_is_not_a_cache_miss(tmp_path, corruption):
    from sqlalchemy import event

    store = _storage(tmp_path)
    _, _, key, result = _ocr_checkpoint_fixture(store)
    queries = []

    def observe(connection, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    try:
        store.write_ocr_tile_checkpoint(**key, result=result)
        with store.session() as session:
            row = session.exec(select(OCRTileCheckpoint)).one()
            if corruption == "digest":
                row.result_sha256 = "0" * 64
            elif corruption == "invalid_json":
                row.result_json = b"{}"
                row.result_size = 2
                row.result_sha256 = hashlib.sha256(row.result_json).hexdigest()
            elif corruption == "size":
                row.result_size = 20 * 1024 * 1024 + 1
            elif corruption == "owner":
                row.owner_key = "other-owner"
            elif corruption == "tile":
                row.tile_sha256 = "f" * 64
            if corruption == "text_blob":
                session.connection().exec_driver_sql(
                    "UPDATE ocr_tile_checkpoints SET result_json = CAST(result_json AS TEXT)",
                )
            else:
                session.add(row)
            session.commit()
        event.listen(store.engine, "before_cursor_execute", observe)
        with pytest.raises(ValueError):
            store.read_ocr_tile_checkpoint(**key)
        with pytest.raises(ValueError):
            store.write_ocr_tile_checkpoint(**key, result=result)
        if corruption in {"size", "text_blob", "owner", "tile"}:
            assert not any(
                query.startswith("SELECT result_json FROM ocr_tile_checkpoints")
                for query in queries
            )
    finally:
        event.remove(store.engine, "before_cursor_execute", observe)
        await store.aclose()


async def test_ocr_tile_checkpoint_failed_commit_rolls_back_the_entire_receipt(
    tmp_path, monkeypatch
):
    store = _storage(tmp_path)
    _, _, key, result = _ocr_checkpoint_fixture(store)
    original_commit = Session.commit

    def interrupted_commit(session):
        if any(isinstance(row, OCRTileCheckpoint) for row in session.new):
            session.flush()
            raise OSError("simulated loss before OCR commit")
        return original_commit(session)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Session, "commit", interrupted_commit)
            with pytest.raises(OSError, match="before OCR commit"):
                store.write_ocr_tile_checkpoint(**key, result=result)
        assert store.read_ocr_tile_checkpoint(**key) is None
        assert (
            store.capture_source_digest(job_id="checkpoint", owner="alice") == key["source_sha256"]
        )
        store.write_ocr_tile_checkpoint(**key, result=result)
        assert store.read_ocr_tile_checkpoint(**key) == json.loads(json.dumps(result))
    finally:
        await store.aclose()


@pytest.mark.parametrize(
    "malformation", ["utf8_size", "reused", "bool_attempts", "failed_response", "foreign_tile"]
)
async def test_ocr_tile_checkpoint_rejects_incomplete_or_oversize_results(
    tmp_path, monkeypatch, malformation
):
    store = _storage(tmp_path)
    _, _, key, result = _ocr_checkpoint_fixture(store)
    try:
        if malformation == "utf8_size":
            # The cap is on encoded bytes, not characters, and refuses instead of truncating.
            monkeypatch.setattr("app.store.OCR_TILE_CHECKPOINT_MAX_BYTES", 64 * 1024)
            result["markdown"] = "文" * 32_000
        elif malformation == "reused":
            result["telemetry"]["reused"] = True
        elif malformation == "bool_attempts":
            result["telemetry"]["attempts"] = True
        elif malformation == "failed_response":
            result["telemetry"]["status_code"] = 500
        else:
            result["telemetry"]["tile_ids"] = ["another-job-tile-0000"]
        with pytest.raises(ValueError):
            store.write_ocr_tile_checkpoint(**key, result=result)
        with store.session() as session:
            assert not session.exec(select(OCRTileCheckpoint)).all()
    finally:
        await store.aclose()


async def test_ocr_tile_checkpoint_deletion_removes_receipts_without_removing_source_files(
    tmp_path,
):
    store = _storage(tmp_path)
    _, _, key, result = _ocr_checkpoint_fixture(store)
    try:
        store.write_ocr_tile_checkpoint(**key, result=result)
        with store.session() as session:
            source = session.get(CaptureSourceCheckpoint, "checkpoint")
            assert source is not None
            descriptor = store.config.cache_root / source.artifact_root / "capture.json"
        assert store.delete_run("checkpoint")
        with store.session() as session:
            assert not session.exec(select(OCRTileCheckpoint)).all()
            assert session.get(CaptureSourceCheckpoint, "checkpoint") is None
            assert session.get(RunRecord, "checkpoint") is None
        assert descriptor.is_file()
    finally:
        await store.aclose()


@pytest.mark.parametrize("backend", ["local", "redis"])
async def test_capture_source_survives_reopen_and_fresh_attempt_paths(tmp_path, backend):
    store = _storage(tmp_path)
    request, identity, capture = _capture_checkpoint_fixture(store, backend=backend)
    original = store.fetch_run("checkpoint")
    assert original is not None
    original_root = Path(original.cache_path)
    digest = store.write_capture_source(
        job_id="checkpoint",
        capture=capture,
        request_identity=identity,
    )
    assert len(digest) == 64
    await store.aclose()
    reopened = Store(store.config)
    try:
        assert reopened.claim_dispatch(
            job_id="checkpoint",
            owner="alice",
            request=request,
            recover_interrupted=True,
            expected_backend=backend,
        )
        current = reopened.fetch_run("checkpoint")
        assert current is not None and Path(current.cache_path) != original_root
        assert reopened.has_capture_source(job_id="checkpoint", owner="alice")
        assert reopened.capture_source_digest(job_id="checkpoint", owner="alice") == digest
        restored = reopened.read_capture_source(
            job_id="checkpoint",
            request_identity=identity,
            owner="alice",
        )
        assert restored is not None and asdict(restored) == asdict(capture)
        assert list(original_root.glob("capture-source/*/capture.json"))
        assert not list(Path(current.cache_path).glob("capture-source/*/capture.json"))
        # Downstream OCR changes never alter the published source revision.
        restored.manifest.warnings[0].message = "changed by OCR"
        restored.dom_overlay[0]["text"] = "changed by DOM assist"
        again = reopened.read_capture_source(
            job_id="checkpoint",
            request_identity=identity,
            owner="alice",
        )
        assert again is not None and asdict(again) == asdict(capture)
    finally:
        await reopened.aclose()


async def test_capture_source_rejects_changed_request_owner_url_and_profile(tmp_path):
    store = _storage(tmp_path)
    request, identity, capture = _capture_checkpoint_fixture(store, profile_id="browser-login")
    try:
        assert (
            store.read_capture_source(
                job_id="checkpoint",
                request_identity=identity,
                owner="alice",
            )
            is None
        )
        mismatched_revision = deepcopy(identity)
        mismatched_revision["profile_state_sha256"] = "e" * 64
        with pytest.raises(ValueError, match="profile revision"):
            store.write_capture_source(
                job_id="checkpoint",
                capture=capture,
                request_identity=mismatched_revision,
            )
        store.write_capture_source(job_id="checkpoint", capture=capture, request_identity=identity)
        for owner in ("other-owner", None):
            with pytest.raises(KeyError):
                store.read_capture_source(
                    job_id="checkpoint", request_identity=identity, owner=owner
                )
            with pytest.raises(KeyError):
                store.capture_source_identity(job_id="checkpoint", owner=owner)
        changed = deepcopy(identity)
        changed["request"]["viewport_height"] = 123
        with pytest.raises(ValueError, match="identity changed"):
            store.read_capture_source(job_id="checkpoint", request_identity=changed, owner="alice")
        for field, value in (("url", "https://example.com/changed"), ("profile_id", "changed")):
            with store.session() as session:
                run = session.get(RunRecord, "checkpoint")
                assert run is not None
                setattr(run, field, value)
                session.add(run)
                session.commit()
            with pytest.raises(ValueError, match="admitted run"):
                store.read_capture_source(
                    job_id="checkpoint", request_identity=identity, owner="alice"
                )
            with store.session() as session:
                run = session.get(RunRecord, "checkpoint")
                assert run is not None
                setattr(run, field, request[field])
                session.add(run)
                session.commit()
    finally:
        await store.aclose()


@pytest.mark.parametrize("corruption", ["png", "missing", "symlink", "escape", "descriptor"])
async def test_published_capture_source_corruption_never_becomes_a_cache_miss(tmp_path, corruption):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    try:
        store.write_capture_source(job_id="checkpoint", capture=capture, request_identity=identity)
        with store.session() as session:
            checkpoint = session.get(CaptureSourceCheckpoint, "checkpoint")
            assert checkpoint is not None
            root = store.config.cache_root / checkpoint.artifact_root
            if corruption == "escape":
                checkpoint.artifact_root = "../outside"
                session.add(checkpoint)
                session.commit()
        png = root / "tiles" / "000000.png"
        if corruption == "png":
            png.write_bytes(png.read_bytes() + b"changed")
        elif corruption == "missing":
            png.rename(root / "retained-original.png")
        elif corruption == "symlink":
            retained = root / "retained-original.png"
            png.rename(retained)
            png.symlink_to(retained)
        elif corruption == "descriptor":
            (root / "capture.json").write_text("{}", encoding="utf-8")
        assert store.has_capture_source(job_id="checkpoint", owner="alice")
        with pytest.raises(ValueError, match="published capture source"):
            store.read_capture_source(job_id="checkpoint", request_identity=identity, owner="alice")
    finally:
        await store.aclose()


async def test_capture_source_publication_is_atomic_and_immutable(tmp_path, monkeypatch):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    run = store.fetch_run("checkpoint")
    assert run is not None
    source_parent = Path(run.cache_path) / "capture-source"
    original_sync = store._sync_capture_source_directory

    def interrupted_sync(path):
        raise OSError("interrupted before durable publication")

    try:
        monkeypatch.setattr(store, "_sync_capture_source_directory", interrupted_sync)
        with pytest.raises(OSError, match="interrupted"):
            store.write_capture_source(
                job_id="checkpoint", capture=capture, request_identity=identity
            )
        unpublished = list(source_parent.glob("*/capture.json"))
        assert len(unpublished) == 1
        assert not store.has_capture_source(job_id="checkpoint", owner="alice")
        assert (
            store.read_capture_source(
                job_id="checkpoint",
                request_identity=identity,
                owner="alice",
            )
            is None
        )
        monkeypatch.setattr(store, "_sync_capture_source_directory", original_sync)
        digest = store.write_capture_source(
            job_id="checkpoint", capture=capture, request_identity=identity
        )
        assert (
            store.write_capture_source(
                job_id="checkpoint",
                capture=capture,
                request_identity=identity,
            )
            == digest
        )
        assert len(list(source_parent.glob("*/capture.json"))) == 2
        changed = deepcopy(capture)
        changed.dom_snapshot = b"Changed live page must not replace captured evidence"
        with pytest.raises(ValueError, match="cannot be replaced"):
            store.write_capture_source(
                job_id="checkpoint", capture=changed, request_identity=identity
            )
        assert unpublished[0].exists()
        restored = store.read_capture_source(
            job_id="checkpoint",
            request_identity=identity,
            owner="alice",
        )
        assert restored is not None and asdict(restored) == asdict(capture)
    finally:
        await store.aclose()


async def test_capture_source_identity_excludes_credentials_and_verifies_original_receipt(tmp_path):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store, profile_id="browser-login")
    try:
        for private in ("profile_snapshot", "storage_state"):
            bad = deepcopy(identity)
            bad["request"][private] = {"cookies": [{"value": "secret-not-to-echo"}]}
            with pytest.raises(ValueError) as failure:
                store.write_capture_source(
                    job_id="checkpoint", capture=capture, request_identity=bad
                )
            assert "secret-not-to-echo" not in str(failure.value)
            assert not store.has_capture_source(job_id="checkpoint", owner="alice")
        store.write_capture_source(job_id="checkpoint", capture=capture, request_identity=identity)
        receipt = store.capture_source_identity(job_id="checkpoint", owner="alice")
        assert receipt == identity
        assert receipt is not None
        receipt["request"]["tags"].append("mutation of reader copy")
        assert store.capture_source_identity(job_id="checkpoint", owner="alice") == identity
        with store.session() as session:
            row = session.get(CaptureSourceCheckpoint, "checkpoint")
            assert row is not None
            modified = deepcopy(row.request_identity)
            modified["profile_state_sha256"] = "f" * 64
            row.request_identity = modified
            session.add(row)
            session.commit()
        with pytest.raises(ValueError, match="receipt changed"):
            store.capture_source_identity(job_id="checkpoint", owner="alice")
        with pytest.raises(ValueError, match="receipt changed"):
            store.read_capture_source(job_id="checkpoint", request_identity=identity, owner="alice")
    finally:
        await store.aclose()


@pytest.mark.parametrize("mismatch", ["request", "cache_key"])
async def test_capture_source_publication_requires_the_durable_admission(tmp_path, mismatch):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    if mismatch == "request":
        identity["request"] = {**identity["request"], "viewport_width": 161}
    else:
        identity["capture_cache_key"] = "f" * 64
    try:
        with pytest.raises(ValueError, match="conflicts with its admission"):
            store.write_capture_source(
                job_id="checkpoint", capture=capture, request_identity=identity
            )
        assert not store.has_capture_source(job_id="checkpoint", owner="alice")
        assert (
            store.read_capture_source(
                job_id="checkpoint",
                request_identity=identity,
                owner="alice",
            )
            is None
        )
    finally:
        await store.aclose()


async def test_capture_source_internal_files_do_not_enter_public_bundles(tmp_path):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    try:
        run = store.fetch_run("checkpoint")
        assert run is not None
        root = Path(run.cache_path)
        before = store._bundle_source_fingerprint(root, include_tiles=False)
        before_full = store._bundle_source_fingerprint(root, include_tiles=True)
        store.write_capture_source(job_id="checkpoint", capture=capture, request_identity=identity)
        assert store._bundle_source_fingerprint(root, include_tiles=False) == before
        assert store._bundle_source_fingerprint(root, include_tiles=True) == before_full
        store.write_tiles(job_id="checkpoint", tiles=capture.tiles)
        store.write_dom_snapshot(job_id="checkpoint", html=capture.dom_snapshot)
        for include_tiles in (False, True):
            archive = store.build_bundle(job_id="checkpoint", include_tiles=include_tiles)
            members = _tar_members(archive)
            assert not any("/capture-source" in member for member in members)
            assert any(member.endswith("/dom.html") for member in members)
            assert (
                any(member.endswith("/tiles/tile_0000.png") for member in members) == include_tiles
            )
        assert store.delete_run("checkpoint")
        with store.session() as session:
            assert session.get(CaptureSourceCheckpoint, "checkpoint") is None
        assert list(root.glob("capture-source/*/capture.json"))
    finally:
        await store.aclose()


def _reprocess_checkpoint_identity(identity, digest):
    target = deepcopy(identity)
    target["request"]["semantic_post_enabled"] = not target["request"]["semantic_post_enabled"]
    target["request"]["reuse_cache"] = False
    target["capture_cache_seed"] = "e" * 64
    target["capture_cache_key"] = "f" * 64
    target["reprocess_source_sha256"] = digest
    return target


def _reserve_prepared_source(store, prepared, *, backend="local", limit=10):
    identity = prepared.checkpoint.request_identity
    return store.reserve_dispatch(
        job_id=prepared.run.id,
        owner=prepared.run.owner_key,
        request=identity["request"],
        cache_key=identity["capture_cache_key"],
        snapshot={"id": prepared.run.id, "url": prepared.run.url, "state": "QUEUED"},
        limit=limit,
        backend=backend,
        prepared_source=prepared,
    )


@pytest.mark.parametrize(
    ("source_status", "backend"),
    [("DONE", "local"), ("FAILED", "redis"), ("CANCELLED", "local")],
)
async def test_reprocess_source_copy_is_independent_and_survives_recovery_and_purge(
    tmp_path,
    source_status,
    backend,
):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store, profile_id="expired-login")
    capture.manifest.source_capture_job_id = "checkpoint"
    digest = store.write_capture_source(
        job_id="checkpoint",
        capture=capture,
        request_identity=identity,
    )
    store.update_status(job_id="checkpoint", status=source_status)
    source = store.fetch_run("checkpoint")
    assert source is not None
    original_root = Path(source.cache_path)
    original_output = original_root / "out.md"
    original_output.write_text("Original OCR stays unchanged", encoding="utf-8")
    target_identity = _reprocess_checkpoint_identity(identity, digest)
    prepared = store.prepare_capture_source_admission(
        job_id="reprocessed",
        source_job_id="checkpoint",
        owner="alice",
        request_identity=target_identity,
    )
    target_root = Path(prepared.run.cache_path)
    with store.session() as session:
        checkpoint = session.get(CaptureSourceCheckpoint, "checkpoint")
        assert checkpoint is not None
        source_files = store.config.cache_root / checkpoint.artifact_root
    target_files = store.config.cache_root / prepared.checkpoint.artifact_root
    assert source_files != target_files
    assert prepared.checkpoint.descriptor_sha256 == digest
    assert prepared.checkpoint.request_identity == target_identity
    assert store.fetch_run("reprocessed") is None
    assert not store.has_dispatch("reprocessed")
    assert store.read_job_events("reprocessed", owner="alice") == []
    for path in source_files.rglob("*"):
        if path.is_file():
            copied = target_files / path.relative_to(source_files)
            assert copied.read_bytes() == path.read_bytes()
            assert (copied.stat().st_dev, copied.stat().st_ino) != (
                path.stat().st_dev,
                path.stat().st_ino,
            )
    assert _reserve_prepared_source(store, prepared, backend=backend)
    assert not _reserve_prepared_source(store, prepared, backend=backend)
    # The prepared object remains usable after its SQL counterparts commit.
    assert prepared.run.id == "reprocessed" and prepared.checkpoint.descriptor_sha256 == digest
    with store.session() as session:
        dispatch = session.get(CaptureDispatch, "reprocessed")
        assert dispatch is not None and dispatch.reprocess_source_sha256 == digest
        assert dispatch.request == target_identity["request"]
    assert len(store.read_job_events("reprocessed", owner="alice")) == 1
    assert original_output.read_text(encoding="utf-8") == "Original OCR stays unchanged"
    original_after = store.fetch_run("checkpoint")
    assert original_after is not None and original_after.model_dump() == source.model_dump()
    assert store.delete_run("checkpoint")
    original_root.rename(original_root.with_name(original_root.name + "-retained"))
    await store.aclose()
    reopened = Store(store.config)
    try:
        assert (
            reopened.capture_source_identity(job_id="reprocessed", owner="alice") == target_identity
        )
        assert reopened.claim_dispatch(
            job_id="reprocessed",
            owner="alice",
            request=target_identity["request"],
            recover_interrupted=False,
            expected_backend=backend,
        )
        assert reopened.claim_dispatch(
            job_id="reprocessed",
            owner="alice",
            request=target_identity["request"],
            recover_interrupted=True,
            expected_backend=backend,
        )
        current = reopened.fetch_run("reprocessed")
        assert current is not None and Path(current.cache_path) != target_root
        restored = reopened.read_capture_source(
            job_id="reprocessed",
            owner="alice",
            request_identity=target_identity,
        )
        assert restored is not None and asdict(restored) == asdict(capture)
        assert restored.manifest.source_capture_job_id == "checkpoint"
        assert restored.manifest.request_options == identity["request"]
        assert reopened.capture_source_digest(job_id="reprocessed", owner="alice") == digest
    finally:
        await reopened.aclose()


async def test_reprocess_requires_owned_terminal_source_and_valid_public_identity(tmp_path):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store, profile_id="browser-login")
    try:
        digest = store.write_capture_source(
            job_id="checkpoint",
            capture=capture,
            request_identity=identity,
        )
        target = _reprocess_checkpoint_identity(identity, digest)
        with pytest.raises(ValueError, match="terminal"):
            store.prepare_capture_source_admission(
                job_id="new",
                source_job_id="checkpoint",
                owner="alice",
                request_identity=target,
            )
        store.update_status(job_id="checkpoint", status="DONE")
        for owner in (None, "bob"):
            with pytest.raises(KeyError):
                store.prepare_capture_source_admission(
                    job_id="new",
                    source_job_id="checkpoint",
                    owner=owner,
                    request_identity=target,
                )
        invalid = [
            {key: value for key, value in target.items() if key != "reprocess_source_sha256"},
            {**target, "reprocess_source_sha256": "unknown"},
            {**target, "reprocess_source_sha256": "0" * 64},
            {**target, "profile_state_sha256": "0" * 64},
            {**target, "request": {**target["request"], "reuse_cache": True}},
            {**target, "request": {**target["request"], "url": "https://other.example/page"}},
            {**target, "request": {**target["request"], "profile_id": "other-profile"}},
            {**target, "storage_state": {"cookies": [{"value": "secret-not-to-echo"}]}},
        ]
        for options in invalid:
            with pytest.raises(ValueError) as failure:
                store.prepare_capture_source_admission(
                    job_id="new",
                    source_job_id="checkpoint",
                    owner="alice",
                    request_identity=options,
                )
            assert "secret-not-to-echo" not in str(failure.value)
        with pytest.raises(ValueError, match="new job ID"):
            store.prepare_capture_source_admission(
                job_id="checkpoint",
                source_job_id="checkpoint",
                owner="alice",
                request_identity=target,
            )
        assert store.fetch_run("new") is None and not store.has_dispatch("new")
        _reserve_capture_dispatch(store, "no-source", backend="local")
        store.update_status(job_id="no-source", status="FAILED")
        with pytest.raises(ValueError, match="published capture source"):
            store.prepare_capture_source_admission(
                job_id="new",
                source_job_id="no-source",
                owner="alice",
                request_identity=target,
            )
    finally:
        await store.aclose()


@pytest.mark.parametrize("race", ["purge", "owner", "receipt", "capacity", "event_failure"])
async def test_reprocess_admission_revalidates_source_and_rolls_back_all_metadata(
    tmp_path,
    monkeypatch,
    race,
):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    digest = store.write_capture_source(
        job_id="checkpoint", capture=capture, request_identity=identity
    )
    store.update_status(job_id="checkpoint", status="DONE")
    prepared = store.prepare_capture_source_admission(
        job_id="new",
        source_job_id="checkpoint",
        owner="alice",
        request_identity=_reprocess_checkpoint_identity(identity, digest),
    )
    try:
        if race == "purge":
            assert store.delete_run("checkpoint")
        elif race in {"owner", "receipt"}:
            with store.session() as session:
                if race == "owner":
                    source = session.get(RunRecord, "checkpoint")
                    assert source is not None
                    source.owner_key = "bob"
                    session.add(source)
                else:
                    checkpoint = session.get(CaptureSourceCheckpoint, "checkpoint")
                    assert checkpoint is not None
                    checkpoint.descriptor_sha256 = "0" * 64
                    session.add(checkpoint)
                session.commit()
        elif race == "event_failure":

            def interrupted_event(*args, **kwargs):
                raise OSError("interrupted atomic admission")

            monkeypatch.setattr(store, "_append_event_in_session", interrupted_event)
        expected = (
            DispatchCapacityError
            if race == "capacity"
            else OSError
            if race == "event_failure"
            else ValueError
        )
        with pytest.raises(expected):
            _reserve_prepared_source(store, prepared, limit=0 if race == "capacity" else 10)
        assert store.fetch_run("new") is None and not store.has_dispatch("new")
        assert store.read_job_events("new", owner="alice") == []
        with store.session() as session:
            assert session.get(CaptureSourceCheckpoint, "new") is None
        assert (
            store.config.cache_root / prepared.checkpoint.artifact_root / "capture.json"
        ).exists()
    finally:
        await store.aclose()


@pytest.mark.parametrize("revocation", ["delete", "reassign"])
async def test_capture_admission_reprocess_rechecks_source_grant_after_copy(tmp_path, revocation):
    from app.auth import ResourceOwner

    store = _storage(tmp_path)
    try:
        _, identity, capture = _capture_checkpoint_fixture(store)
        digest = store.write_capture_source(
            job_id="checkpoint",
            capture=capture,
            request_identity=identity,
        )
        store.update_status(job_id="checkpoint", status="DONE")
        target_identity = _reprocess_checkpoint_identity(identity, digest)
        prepared = store.prepare_capture_source_admission(
            job_id="new",
            source_job_id="checkpoint",
            owner="alice",
            request_identity=target_identity,
        )
        admission = replace(_capture_admission_identity(), operation="reprocess")

        def reserve() -> bool:
            return store.reserve_dispatch(
                job_id="new",
                owner="alice",
                request=target_identity["request"],
                cache_key=target_identity["capture_cache_key"],
                limit=10,
                backend="local",
                snapshot={"id": "new", "url": prepared.run.url, "state": "QUEUED"},
                prepared_source=prepared,
                admission=admission,
                admission_result={
                    "original_job_id": "checkpoint",
                    "new_job_id": "new",
                    "url": prepared.run.url,
                    "source_checkpoint_sha256": digest,
                },
            )

        with store.session() as session:
            grant = session.get(ResourceOwner, "job:checkpoint")
            assert grant is not None
            if revocation == "delete":
                session.delete(grant)
            else:
                grant.owner_key = "another-owner"
                session.add(grant)
            session.commit()
        with pytest.raises(KeyError, match="Reprocessing source is unavailable"):
            reserve()
        assert store.fetch_capture_admission(owner="alice", admission=admission) is None
        assert store.fetch_run("new") is None and not store.has_dispatch("new")
        assert store.read_job_events("new", owner="alice") == []
        with store.session() as session:
            assert session.get(ResourceOwner, "job:new") is None
            assert session.get(CaptureSourceCheckpoint, "new") is None
            grant = session.get(ResourceOwner, "job:checkpoint")
            if grant is None:
                grant = ResourceOwner(resource="job:checkpoint", owner_key="alice")
            else:
                grant.owner_key = "alice"
            session.add(grant)
            session.commit()
        assert reserve()
        receipt = store.fetch_capture_admission(owner="alice", admission=admission)
        assert receipt is not None and receipt.job_id == "new"
        assert receipt.result["source_checkpoint_sha256"] == digest
    finally:
        await store.aclose()


async def test_reprocess_copy_must_be_durable_before_any_job_is_admitted(tmp_path, monkeypatch):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    digest = store.write_capture_source(
        job_id="checkpoint", capture=capture, request_identity=identity
    )
    store.update_status(job_id="checkpoint", status="DONE")

    def interrupted_sync(path):
        raise OSError("interrupted durable copy")

    monkeypatch.setattr(store, "_sync_capture_source_directory", interrupted_sync)
    try:
        with pytest.raises(OSError, match="durable copy"):
            store.prepare_capture_source_admission(
                job_id="new",
                source_job_id="checkpoint",
                owner="alice",
                request_identity=_reprocess_checkpoint_identity(identity, digest),
            )
        assert store.fetch_run("new") is None and not store.has_dispatch("new")
        assert store.read_job_events("new", owner="alice") == []
        restored = store.read_capture_source(
            job_id="checkpoint", owner="alice", request_identity=identity
        )
        assert restored is not None and asdict(restored) == asdict(capture)
    finally:
        await store.aclose()


async def test_reprocess_full_durable_queue_rejects_before_copying_source(tmp_path, monkeypatch):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    digest = store.write_capture_source(
        job_id="checkpoint", capture=capture, request_identity=identity
    )
    store.update_status(job_id="checkpoint", status="DONE")
    _reserve_capture_dispatch(store, "queued-elsewhere", backend="redis")

    def forbidden_copy(**kwargs):
        raise AssertionError("A full shared queue must reject before retaining another source copy")

    monkeypatch.setattr(store, "_persist_capture_source_files", forbidden_copy)
    try:
        with pytest.raises(DispatchCapacityError):
            store.prepare_capture_source_admission(
                job_id="new",
                source_job_id="checkpoint",
                owner="alice",
                request_identity=_reprocess_checkpoint_identity(identity, digest),
                limit=1,
            )
        assert store.fetch_run("new") is None and not store.has_dispatch("new")
        assert store.read_job_events("new", owner="alice") == []
    finally:
        await store.aclose()


async def test_reprocess_chain_preserves_the_original_frozen_evidence_digest(tmp_path):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    capture.manifest.source_capture_job_id = "checkpoint"
    digest = store.write_capture_source(
        job_id="checkpoint", capture=capture, request_identity=identity
    )
    store.update_status(job_id="checkpoint", status="DONE")
    previous_job_id = "checkpoint"
    try:
        for job_id in ("first-reprocess", "second-reprocess"):
            identity = _reprocess_checkpoint_identity(identity, digest)
            prepared = store.prepare_capture_source_admission(
                job_id=job_id,
                source_job_id=previous_job_id,
                owner="alice",
                request_identity=identity,
            )
            assert _reserve_prepared_source(store, prepared)
            restored = store.read_capture_source(
                job_id=job_id, owner="alice", request_identity=identity
            )
            assert restored is not None and asdict(restored) == asdict(capture)
            assert store.capture_source_digest(job_id=job_id, owner="alice") == digest
            store.update_status(job_id=job_id, status="DONE")
            assert store.delete_run(previous_job_id)
            previous_job_id = job_id
        assert restored.manifest.source_capture_job_id == "checkpoint"
    finally:
        await store.aclose()


@pytest.mark.parametrize("corruption", ["missing", "digest", "identity", "marker"])
async def test_reprocess_dispatch_never_falls_back_when_checkpoint_evidence_is_lost(
    tmp_path,
    corruption,
):
    store = _storage(tmp_path)
    _, identity, capture = _capture_checkpoint_fixture(store)
    digest = store.write_capture_source(
        job_id="checkpoint", capture=capture, request_identity=identity
    )
    store.update_status(job_id="checkpoint", status="DONE")
    target_identity = _reprocess_checkpoint_identity(identity, digest)
    prepared = store.prepare_capture_source_admission(
        job_id="new",
        source_job_id="checkpoint",
        owner="alice",
        request_identity=target_identity,
    )
    assert _reserve_prepared_source(store, prepared)
    with store.session() as session:
        checkpoint = session.get(CaptureSourceCheckpoint, "new")
        assert checkpoint is not None
        if corruption == "missing":
            session.delete(checkpoint)
        elif corruption == "digest":
            checkpoint.descriptor_sha256 = "0" * 64
            session.add(checkpoint)
        elif corruption == "identity":
            session.connection().exec_driver_sql(
                "UPDATE capture_source_checkpoints SET request_identity = '[]' WHERE job_id = 'new'"
            )
        else:
            dispatch = session.get(CaptureDispatch, "new")
            assert dispatch is not None
            dispatch.reprocess_source_sha256 = None
            session.add(dispatch)
        session.commit()
    await store.aclose()
    reopened = Store(store.config)
    try:
        with pytest.raises(ValueError):
            reopened.has_capture_source(job_id="new", owner="alice")
        with pytest.raises(ValueError):
            reopened.capture_source_identity(job_id="new", owner="alice")
        with pytest.raises(ValueError):
            reopened.read_capture_source(
                job_id="new", owner="alice", request_identity=target_identity
            )
    finally:
        await reopened.aclose()


def _save_legacy_vectors(db_path: Path) -> list[tuple]:
    """Create the vec0 table that versions before 2026-12-30 kept embeddings in."""
    import sqlite_vec

    rows = [
        (
            f"run-{page}",
            f"s{part}",
            part,
            part + 1,
            sqlite_vec.serialize_float32([page + 1.0, part] * 768),
        )
        for page in range(3)
        for part in range(2)
    ]
    with sqlite3.connect(db_path) as conn:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.execute(
            "CREATE VIRTUAL TABLE section_embeddings USING vec0(run_id TEXT NOT NULL, "
            "section_id TEXT NOT NULL, tile_start INTEGER, tile_end INTEGER, embedding FLOAT[1536])"
        )
        conn.executemany(
            "INSERT INTO section_embeddings(run_id, section_id, tile_start, tile_end, embedding) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )
    return rows


@pytest.mark.parametrize("legacy", [False, True])
def test_parallel_store_startup_shares_one_complete_schema(tmp_path, legacy):
    from threading import Barrier

    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    vectors = _save_legacy_vectors(config.db_path) if legacy else []
    if legacy:
        with sqlite3.connect(config.db_path) as conn:
            conn.execute("CREATE TABLE api_keys (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO api_keys VALUES (7)")
    barrier = Barrier(8)

    def open_replica(_):
        barrier.wait(timeout=30)
        replica = Store(config)
        try:
            with replica.engine.connect() as conn:
                assert [
                    tuple(row)
                    for row in conn.exec_driver_sql(
                        "SELECT * FROM section_embeddings ORDER BY run_id, section_id"
                    )
                ] == vectors
                # Finding one page must not read the vectors of all others.
                assert "idx_section_embeddings_run" in str(
                    conn.exec_driver_sql(
                        "EXPLAIN QUERY PLAN SELECT embedding FROM section_embeddings WHERE run_id = 'run-1'"
                    ).all()
                )
                assert (
                    conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE name LIKE 'section_embeddings_%'"
                    ).all()
                    == []
                )
                if legacy:
                    assert (
                        conn.exec_driver_sql(
                            "SELECT is_admin FROM api_keys WHERE id=7"
                        ).scalar_one()
                        == 0
                    )
                return conn.exec_driver_sql(
                    "SELECT epoch FROM event_cursors WHERE scope_key=''"
                ).scalar_one()
        finally:
            replica.engine.dispose()

    with ThreadPoolExecutor(8) as replicas:
        assert len(set(replicas.map(open_replica, range(8)))) == 1


def test_interrupted_store_bootstrap_rolls_back_and_can_retry(tmp_path, monkeypatch):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")

    def interrupt(*args):
        raise RuntimeError("interrupted after schema creation")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_ensure_indexes", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            Store(config)
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []

    # The same interruption while saved embeddings move must leave them where they were.
    vectors = _save_legacy_vectors(config.db_path)
    with monkeypatch.context() as patch:
        patch.setattr(Store, "_ensure_indexes", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            Store(config)
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute(
            "SELECT sql LIKE 'CREATE VIRTUAL%' FROM sqlite_master WHERE name='section_embeddings'"
        ).fetchall() == [(1,)]
        assert conn.execute("SELECT count(*) FROM section_embeddings_rowids").fetchall() == [(6,)]
    reopened = Store(config)
    try:
        assert reopened.pending_dispatches() == []
        with reopened.engine.connect() as conn:
            assert [
                tuple(row)
                for row in conn.exec_driver_sql(
                    "SELECT * FROM section_embeddings ORDER BY run_id, section_id"
                )
            ] == vectors
    finally:
        reopened.engine.dispose()


def test_dispatch_backend_migrates_existing_table_and_preserves_legacy_rows(tmp_path):
    config = StorageConfig(tmp_path / "cache", tmp_path / "runs.db")
    options = {"url": "https://example.com/legacy", "tags": ["legacy"], "reuse_cache": False}
    legacy_engine = create_engine(f"sqlite:///{config.db_path}")
    # Build the previous schema directly: create_all does not add columns to it.
    SQLModel.metadata.tables["runs"].create(legacy_engine)
    with Session(legacy_engine) as session:
        session.add(
            RunRecord(
                id="legacy",
                url=options["url"],
                started_at=datetime.now(timezone.utc),
                status="CAPTURING",
                cache_path=str(tmp_path / "legacy"),
                manifest_path=str(tmp_path / "legacy" / "manifest.json"),
                owner_key="alice",
            )
        )
        session.commit()
    legacy_engine.dispose()
    with sqlite3.connect(config.db_path) as connection:
        connection.execute(
            "CREATE TABLE capture_dispatch ("
            "job_id VARCHAR NOT NULL PRIMARY KEY REFERENCES runs(id), "
            "request JSON NOT NULL, cancel_reason VARCHAR, cache_key VARCHAR NOT NULL)"
        )
        connection.execute(
            "INSERT INTO capture_dispatch VALUES (?, ?, ?, ?)",
            ("legacy", json.dumps(options), "operator requested stop", "original-key"),
        )
    for _ in range(2):
        store = Store(config)
        try:
            assert store.dispatch_backend("legacy") == "redis"
            assert store.pending_dispatches() == [("legacy", "alice", options, "original-key")]
            assert store.pending_dispatches(backend="local") == []
            with store.session() as session:
                dispatch = session.get(CaptureDispatch, "legacy")
                assert dispatch is not None
                assert dispatch.request == options
                assert dispatch.cache_key == "original-key"
                assert dispatch.cancel_reason == "operator requested stop"
                assert dispatch.reprocess_source_sha256 is None
                columns = (
                    session.connection()
                    .exec_driver_sql("PRAGMA table_info(capture_dispatch)")
                    .fetchall()
                )
                backend_columns = [column for column in columns if column[1] == "backend"]
                assert len(backend_columns) == 1
                assert backend_columns[0][3:5] == (1, "'redis'")
        finally:
            store.engine.dispose()


@pytest.mark.parametrize("backend", ["local", "redis"])
def test_dispatch_backend_persists_and_stable_id_cannot_switch_executor(tmp_path, backend):
    store = _storage(tmp_path)
    request = _reserve_capture_dispatch(store, "stable-child", backend=backend)
    original = store.fetch_run("stable-child")
    assert original is not None
    before = original.model_dump()
    events = store.read_job_events("stable-child", owner="alice")
    store.engine.dispose()
    reopened = Store(store.config)
    try:
        assert reopened.dispatch_backend("stable-child") == backend
        assert reopened.dispatch_backend("missing") is None
        snapshot = {}
        assert not reopened.reserve_dispatch(
            job_id="stable-child",
            owner="alice",
            request=request,
            cache_key="must-not-replace-original",
            snapshot=snapshot,
            limit=0,
            backend=backend,
        )
        assert snapshot == {"manifest_path": before["manifest_path"], "state": "QUEUED"}
        with pytest.raises(ValueError, match="conflicts"):
            reopened.reserve_dispatch(
                job_id="stable-child",
                owner="alice",
                request=request,
                cache_key="must-not-replace-original",
                snapshot={},
                limit=1000,
                backend="redis" if backend == "local" else "local",
            )
        assert reopened.fetch_dispatch("stable-child", owner="alice") == (
            request,
            "key-stable-child",
        )
        retained = reopened.fetch_run("stable-child")
        assert retained is not None
        assert retained.model_dump() == before
        assert reopened.read_job_events("stable-child", owner="alice") == events
        assert len(events) == 1
    finally:
        reopened.engine.dispose()


def test_pending_dispatches_isolates_backends_and_bounds_oldest_first_scan(tmp_path):
    store = _storage(tmp_path)
    started = datetime(2025, 11, 8, tzinfo=timezone.utc)
    requests = {}
    entries = [
        ("local-new", "local", 4, "QUEUED"),
        ("redis-active", "redis", 1, "CAPTURING"),
        ("local-b", "local", 2, "CAPTURING"),
        ("local-a", "local", 2, "QUEUED"),
        ("redis-old", "redis", 0, "QUEUED"),
        ("local-done", "local", -1, "DONE"),
        ("redis-cancelled", "redis", -1, "CANCELLED"),
        ("local-failed", "local", -2, "FAILED"),
    ]
    try:
        for job_id, backend, age, state in entries:
            requests[job_id] = _reserve_capture_dispatch(store, job_id, backend=backend)
            with store.session() as session:
                run = session.get(RunRecord, job_id)
                assert run is not None
                run.started_at = started + timedelta(seconds=age)
                run.status = state
                session.add(run)
                session.commit()

        def expected(*job_ids):
            return [(job_id, "alice", requests[job_id], f"key-{job_id}") for job_id in job_ids]

        assert store.pending_dispatches() == expected("redis-old", "redis-active")
        assert store.pending_dispatches(backend="local") == expected(
            "local-a", "local-b", "local-new"
        )
        assert store.pending_dispatches(backend="local", limit=1) == expected("local-a")
        assert store.pending_dispatches(backend="local", limit=2) == expected("local-a", "local-b")
        assert store.pending_dispatches(backend="redis", limit=1) == expected("redis-old")
        for invalid_limit in (0, 1001):
            with pytest.raises(ValueError, match="limit"):
                store.pending_dispatches(backend="local", limit=invalid_limit)
        with pytest.raises(ValueError, match="backend"):
            store.pending_dispatches(backend="other")
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("backend", ["local", "redis"])
@pytest.mark.parametrize("cancel_requested", [False, True])
def test_wrong_backend_claim_preserves_active_attempt_and_cancellation(
    tmp_path, backend, cancel_requested
):
    store = _storage(tmp_path)
    request = _reserve_capture_dispatch(store, "active", backend=backend)
    try:
        assert store.claim_dispatch(
            job_id="active",
            owner="alice",
            request=request,
            recover_interrupted=True,
            expected_backend=backend,
        )
        links_path = store.write_links(
            job_id="active", links=[{"href": "https://example.com/source", "text": "Retain me"}]
        )
        markdown_path = store.write_markdown(
            job_id="active",
            content="# Partial capture\nRetain this attempt.\n",
            index_sections=False,
        )
        if cancel_requested:
            assert store.request_dispatch_cancel(
                job_id="active", owner="alice", reason="user stopped"
            )
        active = store.fetch_run("active")
        assert active is not None
        before = active.model_dump()
        events = store.read_job_events("active", owner="alice")
        files = {path.relative_to(tmp_path) for path in tmp_path.rglob("*")}
        with store.session() as session:
            dispatch = session.get(CaptureDispatch, "active")
            assert dispatch is not None
            dispatch_before = dispatch.model_dump()
            links_before = [row.model_dump() for row in session.exec(select(LinkRecord))]
        assert len(links_before) == 1
        wrong_backend = "redis" if backend == "local" else "local"
        with pytest.raises(ValueError, match="conflicts"):
            store.claim_dispatch(
                job_id="active",
                owner="alice",
                request=request,
                recover_interrupted=True,
                expected_backend=wrong_backend,
            )
        retained = store.fetch_run("active")
        assert retained is not None
        assert retained.model_dump() == before
        assert store.read_job_events("active", owner="alice") == events
        assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == files
        assert markdown_path.read_text() == "# Partial capture\nRetain this attempt.\n"
        assert json.loads(links_path.read_text())[0]["text"] == "Retain me"
        with store.session() as session:
            dispatch = session.get(CaptureDispatch, "active")
            assert dispatch is not None
            assert dispatch.model_dump() == dispatch_before
            assert [row.model_dump() for row in session.exec(select(LinkRecord))] == links_before
        claimed = store.claim_dispatch(
            job_id="active",
            owner="alice",
            request=request,
            recover_interrupted=True,
            expected_backend=backend,
        )
        after = store.fetch_run("active")
        assert after is not None
        if cancel_requested:
            assert not claimed
            assert after.status == "CANCELLED"
            assert after.cache_path == before["cache_path"]
        else:
            assert claimed
            assert after.status == "CAPTURING"
            assert after.cache_path != before["cache_path"]
            assert after.cache_key == "key-active"
            assert after.started_at == before["started_at"]
        assert markdown_path.read_text() == "# Partial capture\nRetain this attempt.\n"
    finally:
        store.engine.dispose()


def test_allocate_run_uses_cache_key_path(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    started = datetime(2025, 11, 9, 12, 0, tzinfo=timezone.utc)
    cache_key = "ABCDEF1234567890"
    paths = store.allocate_run(
        job_id="run-cache",
        url="https://example.com/cache-path",
        started_at=started,
        cache_key=cache_key,
    )

    relative = paths.root.relative_to(tmp_path / "cache")
    parts = relative.parts
    assert parts[2] == "cache"
    assert parts[3] == cache_key[:2].lower()
    assert parts[4] == cache_key.lower()
    assert parts[-1] == started.astimezone(timezone.utc).strftime("%Y-%m-%d_%H%M%S")


def test_allocate_run_without_cache_key_preserves_timestamp_layout(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    started = datetime(2025, 11, 9, 12, 30, tzinfo=timezone.utc)
    paths = store.allocate_run(
        job_id="run-nocache",
        url="https://example.com/no-cache",
        started_at=started,
    )

    relative = paths.root.relative_to(tmp_path / "cache")
    parts = relative.parts
    assert "cache" not in parts[:3]
    assert parts[-1] == started.astimezone(timezone.utc).strftime("%Y-%m-%d_%H%M%S")


@pytest.mark.parametrize("cache_key", [None, "shared-content-key"])
def test_same_second_captures_keep_independent_artifacts(tmp_path: Path, cache_key) -> None:
    store = _storage(tmp_path)
    started = datetime.now(timezone.utc)

    def allocate(owner: str) -> Path:
        paths = store.allocate_run(
            job_id=owner,
            owner=owner,
            url="https://example.com/report",
            started_at=started,
            cache_key=cache_key,
        )
        store.write_markdown(job_id=owner, content=f"Report for {owner}")
        return paths.root

    owners = ["alice", "bob", "carol", "dave"]
    with ThreadPoolExecutor(max_workers=len(owners)) as pool:
        roots = list(pool.map(allocate, owners))

    assert len(set(roots)) == len(owners)
    reopened = _storage(tmp_path)
    for owner, root in zip(owners, roots, strict=True):
        assert reopened.read_markdown(owner) == f"Report for {owner}"
        record = reopened.fetch_run(owner)
        assert record is not None
        assert record.cache_path == str(root)
        assert reopened.cache_path_references(owner) == []


def test_store_records_profile_id(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-profile"
    profile_id = "agent.alpha"
    store.allocate_run(
        job_id=job_id,
        url="https://example.com/profile",
        started_at=datetime(2025, 11, 8, 7, 0, tzinfo=timezone.utc),
        profile_id=profile_id,
    )
    manifest = {
        "profile_id": profile_id,
        "environment": {"cft_version": "chrome-130", "viewport": {"device_scale_factor": 2}},
    }
    store.write_manifest(job_id=job_id, manifest=manifest)

    record = store.fetch_run(job_id)
    assert record is not None
    assert record.profile_id == profile_id


def test_store_read_artifacts(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-artifacts"
    store.allocate_run(
        job_id=job_id,
        url="https://example.com/art",
        started_at=datetime(2025, 11, 8, 6, 0, tzinfo=timezone.utc),
    )
    tiles = [
        TileSlice(
            index=0,
            png_bytes=b"tile",
            sha256="sha0",
            width=100,
            height=200,
            scale=1.0,
            source_y_offset=0,
            viewport_y_offset=0,
            overlap_px=0,
            top_overlap_sha256=None,
            bottom_overlap_sha256=None,
        )
    ]
    store.write_tiles(job_id=job_id, tiles=tiles)

    artifacts = store.read_artifacts(job_id)
    assert artifacts and artifacts[0]["index"] == 0


def test_store_persists_sweep_and_validation_metadata(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    store.allocate_run(
        job_id="run-123",
        url="https://example.com",
        started_at=datetime(2025, 11, 8, 8, 0, tzinfo=timezone.utc),
    )

    manifest = {
        "environment": {
            "cft_version": "chrome-130",
            "cft_label": "Stable-1",
            "server_runtime": "granian",
            "playwright_channel": "cft",
            "playwright_version": "1.55.0",
            "browser_transport": "cdp",
            "viewport": {
                "width": 1280,
                "height": 2000,
                "device_scale_factor": 2,
                "color_scheme": "light",
            },
            "viewport_overlap_px": 120,
            "tile_overlap_px": 120,
            "scroll_settle_ms": 350,
            "max_viewport_sweeps": 200,
            "screenshot_style_hash": "demo",
            "screenshot_mask_selectors": [],
            "ocr_model": "olmOCR-2-7B-1025-FP8",
            "ocr_provider": "olmocr",
            "ocr_use_fp8": True,
            "ocr_concurrency": {"min": 2, "max": 8},
            "ocr_backend_id": "olmocr-remote-openai",
            "ocr_backend_mode": "openai-compatible",
            "ocr_hardware_path": "remote",
            "ocr_fallback_chain": ["olmocr-remote-openai"],
        },
        "timings": {"capture_ms": 1500, "ocr_ms": 3200, "stitch_ms": 400},
        "tiles_total": 8,
        "long_side_px": 1288,
        "sweep_stats": {
            "sweep_count": 5,
            "total_scroll_height": 14000,
            "shrink_events": 2,
            "retry_attempts": 1,
            "overlap_pairs": 6,
            "overlap_match_ratio": 0.87,
        },
        "overlap_match_ratio": 0.87,
        "validation_failures": ["tile 3 checksum mismatch", "tile 5 decode failed"],
        "seam_markers": [
            {"tile_index": 0, "position": "top", "hash": "aaa111"},
            {"tile_index": 1, "position": "bottom", "hash": "bbb222"},
            {"tile_index": 2, "position": "top", "hash": "bbb222"},
        ],
    }

    store.write_manifest(job_id="run-123", manifest=manifest)
    record = store.fetch_run("run-123")
    assert record is not None
    assert record.server_runtime == "granian"
    assert record.backend_id == "olmocr-remote-openai"
    assert record.backend_mode == "openai-compatible"
    assert record.hardware_path == "remote"
    assert record.fallback_chain == ["olmocr-remote-openai"]
    assert record.sweep_shrink_events == 2
    assert record.sweep_retry_attempts == 1
    assert record.sweep_overlap_pairs == 6
    assert record.overlap_match_ratio == 0.87
    assert record.validation_failure_count == 2
    assert record.seam_marker_count == 3
    assert record.seam_hash_count == 2
    assert getattr(record, "seam_markers_summary") == {
        "count": 3,
        "unique_tiles": 3,
        "unique_hashes": 2,
        "sample": [
            {"tile_index": 0, "position": "top", "hash": "aaa111"},
            {"tile_index": 1, "position": "bottom", "hash": "bbb222"},
            {"tile_index": 2, "position": "top", "hash": "bbb222"},
        ],
    }


def _sample_manifest_metadata() -> ManifestMetadata:
    return ManifestMetadata(
        environment=ManifestEnvironment(
            cft_version="chrome-130",
            cft_label="Stable-1",
            playwright_channel="cft",
            playwright_version="1.55.0",
            browser_transport="cdp",
            viewport=ViewportSettings(
                width=1280, height=2000, device_scale_factor=2, color_scheme="light"
            ),
            viewport_overlap_px=120,
            tile_overlap_px=120,
            scroll_settle_ms=350,
            max_viewport_sweeps=200,
            screenshot_style_hash="demo",
            screenshot_mask_selectors=(),
            ocr_model="olmOCR-2-7B-1025-FP8",
            ocr_provider="olmocr",
            ocr_use_fp8=True,
            ocr_concurrency=ConcurrencyWindow(min=2, max=8),
            ocr_backend_id="olmocr-remote-openai",
            ocr_backend_mode="openai-compatible",
            ocr_hardware_path="remote",
            ocr_fallback_chain=("olmocr-remote-openai",),
        ),
        sweep_stats=ManifestSweepStats(
            sweep_count=3,
            total_scroll_height=13000,
            shrink_events=1,
            retry_attempts=0,
            overlap_pairs=4,
            overlap_match_ratio=0.91,
        ),
        scroll_policy=ManifestScrollPolicy(
            settle_ms=350,
            max_steps=200,
            viewport_overlap_px=40,
            viewport_step_px=144,
            inner_scrollport=(32, 216),
            inner_scrollport_rect=(100, 32, 400, 216),
            capture_scope="reading_pane",
        ),
        tiles_total=10,
        long_side_px=1288,
        overlap_match_ratio=0.91,
        validation_failures=["tile 0002 checksum mismatch"],
        timings=ManifestTimings(capture_ms=2100, ocr_ms=4200, stitch_ms=500),
        ocr_batches=[
            ManifestOCRBatch(
                tile_ids=["tile_0001"],
                latency_ms=900,
                status_code=200,
                request_id="req-1",
                payload_bytes=1_200_000,
                attempts=1,
            )
        ],
        ocr_quota=ManifestOCRQuota(
            limit=100000, used=6000, threshold_ratio=0.7, warning_triggered=False
        ),
        seam_markers=[
            {"tile_index": 0, "position": "top", "hash": "ccc111"},
            {"tile_index": 1, "position": "bottom", "hash": "ddd222"},
        ],
    )


def test_store_accepts_pydantic_manifest(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-meta"
    store.allocate_run(
        job_id=job_id,
        url="https://example.com/docs",
        started_at=datetime(2025, 11, 8, 9, 0, tzinfo=timezone.utc),
    )
    metadata = _sample_manifest_metadata()

    manifest_path = store.write_manifest(job_id=job_id, manifest=metadata)
    assert manifest_path.exists()

    record = store.fetch_run(job_id)
    assert record is not None
    assert record.long_side_px == 1288
    assert record.device_scale_factor == 2
    assert record.tiles_total == 10
    assert record.capture_ms == 2100
    assert record.ocr_ms == 4200
    assert record.overlap_match_ratio == 0.91
    assert record.validation_failure_count == 1
    assert record.backend_id == "olmocr-remote-openai"
    assert record.backend_mode == "openai-compatible"
    assert record.hardware_path == "remote"
    assert record.fallback_chain == ["olmocr-remote-openai"]
    assert record.seam_marker_count == 2
    assert record.seam_hash_count == 2
    assert getattr(record, "seam_markers_summary") == {
        "count": 2,
        "unique_tiles": 2,
        "unique_hashes": 2,
        "sample": [
            {"tile_index": 0, "position": "top", "hash": "ccc111"},
            {"tile_index": 1, "position": "bottom", "hash": "ddd222"},
        ],
    }

    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved["environment"]["viewport"]["device_scale_factor"] == 2
    assert saved["sweep_stats"]["overlap_match_ratio"] == 0.91
    assert saved["scroll_policy"]["capture_scope"] == "reading_pane"
    assert saved["scroll_policy"]["inner_scrollport_rect"] == [100, 32, 400, 216]
    restored = ManifestMetadata.model_validate(saved)
    assert restored.scroll_policy == metadata.scroll_policy


def test_store_read_manifest_roundtrip(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-read"
    store.allocate_run(
        job_id=job_id,
        url="https://example.org",
        started_at=datetime(2025, 11, 8, 9, 30, tzinfo=timezone.utc),
    )
    manifest_dict = {
        "environment": {"cft_version": "chrome-131", "viewport": {"device_scale_factor": 2}},
        "timings": {"capture_ms": 1000},
        "tiles_total": 4,
        "long_side_px": 1200,
    }
    store.write_manifest(job_id=job_id, manifest=manifest_dict)

    loaded = store.read_manifest(job_id)
    assert loaded["environment"]["cft_version"] == "chrome-131"
    assert loaded["timings"]["capture_ms"] == 1000


def test_manifest_publication_receipt_survives_reopen_and_cache_aliases(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    paths = store.allocate_run(
        job_id="published",
        url="https://example.org",
        started_at=datetime.now(timezone.utc),
    )
    paths.markdown_path.write_bytes("# Résumé\r\nOriginal capture\r\n".encode("utf-8"))
    paths.artifacts_manifest_path.write_text("[]", encoding="utf-8")
    store.write_manifest(
        job_id="published",
        manifest={
            "tiles_total": 0,
            "artifact_sha256": store.capture_file_hashes("published"),
        },
    )
    store.update_status(job_id="published", status="DONE", finished_at=datetime.now(timezone.utc))
    source = store.fetch_run("published")
    assert source is not None
    digest = hashlib.sha256(paths.manifest_path.read_bytes()).hexdigest()
    assert source.manifest_sha256 == digest
    assert store._cache_artifacts_intact(source)
    store.register_cached_run(job_id="alias", source=source)
    reopened = Store(store.config)
    try:
        alias = reopened.fetch_run("alias")
        assert alias is not None and alias.manifest_sha256 == digest
        assert reopened._cache_artifacts_intact(alias)
        paths.markdown_path.write_bytes(b"Coordinated replacement")
        manifest = json.loads(paths.manifest_path.read_bytes())
        manifest["artifact_sha256"] = store.capture_file_hashes("published")
        paths.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        assert not reopened._cache_artifacts_intact(alias)
        retained = reopened.fetch_run("published")
        assert retained is not None and retained.manifest_sha256 == digest
    finally:
        reopened.engine.dispose()
        store.engine.dispose()


def test_legacy_manifest_receipt_migration_preserves_unverified_files(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    paths = store.allocate_run(
        job_id="legacy",
        url="https://example.org",
        started_at=datetime.now(timezone.utc),
    )
    paths.markdown_path.write_bytes(b"Old capture remains available")
    store.write_manifest(job_id="legacy", manifest={"tiles_total": 0})
    published = paths.manifest_path.read_bytes()
    with store.engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE runs DROP COLUMN manifest_sha256")
    store.engine.dispose()
    # Repeated upgrades must never invent evidence by trusting mutable files.
    for _ in range(2):
        reopened = Store(store.config)
        try:
            retained = reopened.fetch_run("legacy")
            assert retained is not None and retained.manifest_sha256 is None
            assert not reopened._cache_artifacts_intact(retained)
            assert paths.manifest_path.read_bytes() == published
            assert paths.markdown_path.read_bytes() == b"Old capture remains available"
        finally:
            reopened.engine.dispose()


def test_failed_manifest_commit_keeps_the_previous_publication_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    store = _storage(tmp_path)
    paths = store.allocate_run(
        job_id="interrupted",
        url="https://example.org",
        started_at=datetime.now(timezone.utc),
    )
    paths.markdown_path.write_bytes(b"Original source")
    paths.artifacts_manifest_path.write_text("[]", encoding="utf-8")
    manifest = {"tiles_total": 0, "artifact_sha256": store.capture_file_hashes("interrupted")}
    store.write_manifest(job_id="interrupted", manifest=manifest)
    before = hashlib.sha256(paths.manifest_path.read_bytes()).hexdigest()

    def fail_commit(self):
        raise RuntimeError("Injected interrupted database publication")

    monkeypatch.setattr(Session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="Injected interrupted"):
        store.write_manifest(
            job_id="interrupted", manifest={**manifest, "url": "https://example.org/new"}
        )
    retained = store.fetch_run("interrupted")
    assert retained is not None and retained.manifest_sha256 == before
    assert hashlib.sha256(paths.manifest_path.read_bytes()).hexdigest() != before
    assert not store._cache_artifacts_intact(retained)
    store.engine.dispose()


def test_store_infers_backend_fields_for_legacy_manifest(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-legacy-backend"
    store.allocate_run(
        job_id=job_id,
        url="https://example.org/legacy",
        started_at=datetime(2025, 11, 8, 9, 35, tzinfo=timezone.utc),
    )
    manifest_dict = {
        "environment": {
            "cft_version": "chrome-131",
            "ocr_model": "olmOCR-2-7B-1025-FP8",
            "viewport": {"device_scale_factor": 2},
        }
    }
    store.write_manifest(job_id=job_id, manifest=manifest_dict)

    record = store.fetch_run(job_id)
    assert record is not None
    assert record.backend_id == "olmocr-remote-openai"
    assert record.backend_mode == "openai-compatible"
    assert record.hardware_path == "remote"
    assert record.fallback_chain == ["olmocr-remote-openai"]


def test_store_recomputes_cache_key_from_runtime_backend(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-runtime-cache"
    store.allocate_run(
        job_id=job_id,
        url="https://example.org/runtime-cache",
        started_at=datetime(2025, 11, 8, 9, 50, tzinfo=timezone.utc),
        cache_key="stale-pre-ocr-key",
    )
    manifest_dict = {
        "url": "https://example.org/runtime-cache",
        "cache_seed": "seed-xyz",
        "cache_key": "stale-pre-ocr-key",
        "backend_id": "glm-ocr-remote-openai",
        "backend_mode": "openai-compatible",
        "hardware_path": "remote",
        "fallback_chain": ["glm-ocr-local-openai", "glm-ocr-remote-openai"],
        "environment": {
            "cft_version": "chrome-131",
            "viewport": {"device_scale_factor": 2},
        },
    }
    store.write_manifest(job_id=job_id, manifest=manifest_dict)

    expected = _build_runtime_cache_key(
        cache_seed="seed-xyz",
        backend_id="glm-ocr-remote-openai",
        backend_mode="openai-compatible",
        hardware_path="remote",
        fallback_chain=["glm-ocr-local-openai", "glm-ocr-remote-openai"],
    )
    record = store.fetch_run(job_id)
    assert record is not None
    assert record.cache_key == expected
    loaded = store.read_manifest(job_id)
    assert loaded["cache_key"] == expected


def test_store_preserves_cache_key_for_legacy_manifests_without_seed(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-legacy-cache-key"
    store.allocate_run(
        job_id=job_id,
        url="https://example.org/legacy-cache",
        started_at=datetime(2025, 11, 8, 9, 55, tzinfo=timezone.utc),
        cache_key="legacy-cache-key",
    )
    manifest_dict = {
        "url": "https://example.org/legacy-cache",
        "cache_key": "legacy-cache-key",
        "backend_id": "olmocr-remote-openai",
        "backend_mode": "openai-compatible",
        "hardware_path": "remote",
        "fallback_chain": ["olmocr-remote-openai"],
    }
    store.write_manifest(job_id=job_id, manifest=manifest_dict)

    record = store.fetch_run(job_id)
    assert record is not None
    assert record.cache_key == "legacy-cache-key"
    loaded = store.read_manifest(job_id)
    assert loaded["cache_key"] == "legacy-cache-key"


def test_store_persists_ocr_batches_and_quota(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id = "run-ocr"
    store.allocate_run(
        job_id=job_id,
        url="https://example.com/ocr",
        started_at=datetime(2025, 11, 8, 10, 0, tzinfo=timezone.utc),
    )
    manifest = {
        "environment": {
            "cft_version": "chrome-130",
            "viewport": {
                "width": 1280,
                "height": 2000,
                "device_scale_factor": 2,
                "color_scheme": "light",
            },
        },
        "timings": {"capture_ms": 1800, "ocr_ms": 3600, "stitch_ms": 700},
        "ocr_batches": [
            {
                "tile_ids": ["tile_0001", "tile_0002"],
                "latency_ms": 950,
                "status_code": 200,
                "request_id": "req-123",
                "payload_bytes": 2456789,
                "attempts": 1,
            },
            {
                "tile_ids": ["tile_0003"],
                "latency_ms": 1250,
                "status_code": 429,
                "request_id": "req-124",
                "payload_bytes": 1056789,
                "attempts": 2,
            },
        ],
        "ocr_quota": {
            "limit": 100000,
            "used": 70000,
            "threshold_ratio": 0.7,
            "warning_triggered": True,
        },
    }

    store.write_manifest(job_id=job_id, manifest=manifest)
    record = store.fetch_run(job_id)
    assert record is not None
    assert record.ocr_ms == 3600

    loaded = store.read_manifest(job_id)
    assert len(loaded["ocr_batches"]) == 2
    assert loaded["ocr_batches"][0]["request_id"] == "req-123"
    assert loaded["ocr_batches"][1]["status_code"] == 429
    assert loaded["ocr_quota"]["warning_triggered"] is True


def test_resolve_artifact_allows_descendant_paths(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store)
    target = root / "artifact" / "tiles"
    target.mkdir(parents=True, exist_ok=True)
    tile = target / "tile.png"
    tile.write_text("data", encoding="utf-8")

    resolved = store.resolve_artifact(job_id, "artifact/tiles/tile.png")

    assert resolved == tile


def test_resolve_artifact_blocks_path_escape(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store)
    sibling = root.parent / f"{root.name}-sibling"
    sibling.mkdir(parents=True, exist_ok=True)
    secret = sibling / "secret.txt"
    secret.write_text("secret", encoding="utf-8")

    with pytest.raises(FileNotFoundError):
        store.resolve_artifact(job_id, f"../{sibling.name}/secret.txt")


def _tar_members(bundle: Path) -> list[str]:
    dctx = zstd.ZstdDecompressor()
    with open(bundle, "rb") as bundle_file:
        with dctx.stream_reader(bundle_file) as reader:
            decompressed = reader.read()
    with tarfile.open(fileobj=io.BytesIO(decompressed), mode="r:") as tar:
        return sorted(member.name for member in tar.getmembers())


def _seed_run_files(root: Path) -> None:
    (root / "out.md").write_text("markdown", encoding="utf-8")
    manifest = root / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    dom = root / "artifact" / "dom.html"
    dom.parent.mkdir(parents=True, exist_ok=True)
    dom.write_text("<html></html>", encoding="utf-8")
    tile_dir = root / "artifact" / "tiles"
    tile_dir.mkdir(parents=True, exist_ok=True)
    (tile_dir / "tile_0000.png").write_bytes(b"tile-data")


def test_build_bundle_includes_tiles_by_default(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store, job_id="run-bundle")
    _seed_run_files(root)

    bundle = store.build_bundle(job_id=job_id)

    names = _tar_members(bundle)
    assert any(name.endswith("tile_0000.png") for name in names)
    assert any(name.endswith("out.md") for name in names)


def test_build_bundle_excludes_tiles_when_requested(tmp_path: Path) -> None:
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store, job_id="run-bundle-no-tiles")
    _seed_run_files(root)

    bundle = store.build_bundle(job_id=job_id, include_tiles=False)

    names = _tar_members(bundle)
    assert not any("tiles" in name for name in names)
    assert any(name.endswith("out.md") for name in names)

    store.update_status(job_id=job_id, status="DONE")
    full = store.resolve_artifact(job_id, "bundle.tar.zst")
    assert full != bundle
    assert any(name.endswith("tile_0000.png") for name in _tar_members(full))
    assert not any(name.endswith(".tar.zst") for name in _tar_members(full))


@pytest.mark.parametrize("variant", ["bundle.tar.zst", "bundle-no-tiles.tar.zst"])
@pytest.mark.parametrize("change", ["rewrite", "replace", "remove"])
def test_bundle_refresh_tracks_source_identity_with_preserved_mtimes(tmp_path, variant, change):
    import os

    store = _storage(tmp_path)
    job_id, root = _allocate_run(store, job_id="changed-export")
    _seed_run_files(root)
    exported = root / "exports" / "out.html"
    exported.parent.mkdir()
    original = "<h1>Old export</h1>"
    replacement = "<h1>New export</h1>"
    assert len(original) == len(replacement)
    exported.write_text(original)
    source_stat = exported.stat()
    store.update_status(job_id=job_id, status="DONE")
    try:
        archive = store.resolve_artifact(job_id, variant)
        future_stamp = archive.stat().st_mtime_ns + 10**12
        os.utime(archive, ns=(future_stamp, future_stamp))
        original_archive_inode = archive.stat().st_ino
        if change == "rewrite":
            exported.write_text(replacement)
        else:
            # Retain the prior bytes outside the archived tree in both cases.
            exported.rename(tmp_path / "retained-export.html")
            if change == "replace":
                prepared = tmp_path / "replacement.html"
                prepared.write_text(replacement)
                prepared.rename(exported)
        if change != "remove":
            os.utime(exported, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            assert exported.stat().st_mtime_ns == source_stat.st_mtime_ns

        refreshed = store.resolve_artifact(job_id, variant)
        assert refreshed == archive
        assert refreshed.stat().st_ino != original_archive_inode
        files = {entry["path"]: entry for entry in store.load_bundle(refreshed)["files"]}
        if change == "remove":
            assert "exports/out.html" not in files
        else:
            assert (
                files["exports/out.html"]["sha256"]
                == hashlib.sha256(replacement.encode()).hexdigest()
            )
        stable_inode = refreshed.stat().st_ino
        assert store.resolve_artifact(job_id, variant).stat().st_ino == stable_inode
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("receipt", ["missing", "invalid", "corrupt-archive"])
def test_bundle_refresh_replaces_unverifiable_archives(tmp_path, receipt):
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store, job_id="old-bundle")
    _seed_run_files(root)
    store.update_status(job_id=job_id, status="DONE")
    archive = root / "bundle.tar.zst"
    if receipt == "corrupt-archive":
        archive.write_bytes(b"invalid zstd archive")
    else:
        payload = io.BytesIO()
        headers = {"mdwb.source-fingerprint.v1": "invalid"} if receipt == "invalid" else {}
        with tarfile.open(
            mode="w", fileobj=payload, format=tarfile.PAX_FORMAT, pax_headers=headers
        ) as tar:
            tar.add(root, arcname=root.name)
        archive.write_bytes(zstd.ZstdCompressor().compress(payload.getvalue()))
    old_inode = archive.stat().st_ino
    try:
        refreshed = store.resolve_artifact(job_id, "bundle.tar.zst")
        assert refreshed.stat().st_ino != old_inode
        assert store.load_bundle(refreshed)["markdown"] == "markdown"
        stable_inode = refreshed.stat().st_ino
        assert store.resolve_artifact(job_id, "bundle.tar.zst").stat().st_ino == stable_inode
    finally:
        store.engine.dispose()


def test_bundle_variants_ignore_each_other_and_no_tiles_ignores_only_tile_subtree(tmp_path):
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store, job_id="bundle-variants")
    _seed_run_files(root)
    exported = root / "exports" / "artifact" / "tiles" / "notes.txt"
    exported.parent.mkdir(parents=True)
    exported.write_text("This export is not a screenshot tile.")
    store.update_status(job_id=job_id, status="DONE")
    try:
        full = store.resolve_artifact(job_id, "bundle.tar.zst")
        full_inode = full.stat().st_ino
        compact = store.resolve_artifact(job_id, "bundle-no-tiles.tar.zst")
        compact_inode = compact.stat().st_ino
        assert store.resolve_artifact(job_id, "bundle.tar.zst").stat().st_ino == full_inode
        compact_files = {row["path"] for row in store.load_bundle(compact)["files"]}
        assert "exports/artifact/tiles/notes.txt" in compact_files
        assert "artifact/tiles/tile_0000.png" not in compact_files

        tile = root / "artifact" / "tiles" / "tile_0000.png"
        tile.write_bytes(b"changed screenshot bytes")
        assert (
            store.resolve_artifact(job_id, "bundle-no-tiles.tar.zst").stat().st_ino == compact_inode
        )
        assert store.resolve_artifact(job_id, "bundle.tar.zst").stat().st_ino != full_inode
        files = {row["path"]: row for row in store.load_bundle(full)["files"]}
        assert (
            files["artifact/tiles/tile_0000.png"]["sha256"]
            == hashlib.sha256(tile.read_bytes()).hexdigest()
        )
        assert (
            store.resolve_artifact(job_id, "bundle-no-tiles.tar.zst").stat().st_ino == compact_inode
        )
    finally:
        store.engine.dispose()


def test_bundle_endpoint_waits_until_capture_has_finished_writing(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    store = _storage(tmp_path)
    job_id, root = _allocate_run(store, job_id="publishing")
    monkeypatch.setattr(main, "store", store)
    (root / "manifest.json").write_text("{}")
    client = TestClient(main.app)
    url = f"/jobs/{job_id}/artifact/bundle.tar.zst"
    assert client.get(url).status_code == 409
    assert not (root / "bundle.tar.zst").exists()
    store.write_markdown(job_id=job_id, content="Final Markdown")
    store.update_status(job_id=job_id, status="DONE")
    response = client.get(url)
    assert response.status_code == 200
    downloaded = tmp_path / "downloaded.tar.zst"
    downloaded.write_bytes(response.content)
    assert Store.load_bundle(downloaded)["markdown"] == "Final Markdown"


def test_failed_bundle_rebuild_preserves_last_download(tmp_path: Path, monkeypatch) -> None:
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store, job_id="interrupted-bundle")
    _seed_run_files(root)
    store.update_status(job_id=job_id, status="DONE")
    published = store.build_bundle(job_id=job_id)
    previous = published.read_bytes()

    def fail_mid_build(*args, **kwargs):
        assert store.resolve_artifact(job_id, "bundle.tar.zst").read_bytes() == previous
        raise OSError("interrupted write")

    monkeypatch.setattr(tarfile.TarFile, "add", fail_mid_build)
    with pytest.raises(OSError, match="interrupted write"):
        store.build_bundle(job_id=job_id)
    assert published.read_bytes() == previous


def test_artifact_inventory_fresh_and_cached_matches_sha_and_bundle_replays_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.dom_links import LinkRecord as DomLink, blend_dom_with_ocr, serialize_links
    from app.jobs import JobManager

    store = _storage(tmp_path)
    jm = JobManager(store=store)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", jm)

    job_id, root = _allocate_run(store, job_id="run-fresh", cache_key="inv-key-1")
    tile_bytes = b"\x89PNG\r\n\x1a\nfaketile"
    tile_sha = hashlib.sha256(tile_bytes).hexdigest()
    store.write_tiles(
        job_id=job_id,
        tiles=[
            TileSlice(
                index=0,
                png_bytes=tile_bytes,
                width=1280,
                height=1000,
                scale=1.0,
                source_y_offset=0,
                viewport_y_offset=0,
                overlap_px=120,
                top_overlap_px=0,
                bottom_overlap_px=0,
                sha256=tile_sha,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
            )
        ],
    )
    store.write_dom_snapshot(
        job_id=job_id, html=b"<html><body><a href='https://a.example'>A</a></body></html>"
    )
    blended = blend_dom_with_ocr(
        dom_links=[DomLink(text="Alpha", href="https://a.example", source="DOM", delta="✓")],
        ocr_links=[
            DomLink(text="Alpha", href="https://a.example", source="OCR", delta="✓"),
            DomLink(text="Beta", href="https://b.example", source="OCR", delta="OCR only"),
        ],
    )
    store.write_links(job_id=job_id, links=serialize_links(blended))
    store.write_markdown(
        job_id=job_id, content="# Overview\n\nBody text with [Alpha](https://a.example).\n"
    )
    store.write_manifest(
        job_id=job_id,
        manifest={
            "url": "https://example.com/fresh",
            "cft_label": "Stable-1",
            "cft_version": "chrome-130.0.6723.69",
            "playwright_version": "1.55.0",
            "browser_transport": "cdp",
            "screenshot_style_hash": "style-hash-1",
            "long_side_px": 1288,
            "tiles_total": 1,
            "capture_ms": 100,
            "ocr_ms": 200,
            "stitch_ms": 10,
        },
    )
    store.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))

    source_rec = store.fetch_run(job_id)
    assert source_rec is not None
    store.register_cached_run(job_id="run-cached", source=source_rec)

    client = TestClient(main_mod.app)
    resp_fresh = client.get("/jobs/run-fresh/artifacts")
    assert resp_fresh.status_code == 200
    body_fresh = resp_fresh.json()
    assert body_fresh["file_count"] >= 5
    assert body_fresh["artifact_root"] == "/jobs/run-fresh/artifact"
    assert str(tmp_path) not in json.dumps(body_fresh)
    assert body_fresh["shared_with_job_ids"] == ["run-cached"]
    assert body_fresh["purge_at"] is not None

    resp_cached = client.get("/jobs/run-cached/artifacts")
    assert resp_cached.status_code == 200
    body_cached = resp_cached.json()
    assert body_cached["cache_hit"] is True
    assert body_cached["cache_source_job_id"] == "run-fresh"
    assert body_cached["shared_with_job_ids"] == ["run-fresh"]
    assert {f["sha256"] for f in body_fresh["files"]} == {f["sha256"] for f in body_cached["files"]}

    # Verify pagination
    resp_page = client.get("/jobs/run-fresh/artifacts?limit=2&offset=1")
    assert resp_page.status_code == 200
    page_body = resp_page.json()
    assert page_body["file_count"] == body_fresh["file_count"]
    assert len(page_body["files"]) == 2
    assert page_body["files"] == body_fresh["files"][1:3]
    assert page_body["offset"] == 1 and page_body["limit"] == 2
    assert page_body["has_more"] is True
    empty_page = client.get("/jobs/run-fresh/artifacts?offset=1000").json()
    assert empty_page["files"] == [] and empty_page["has_more"] is False
    assert empty_page["file_count"] == body_fresh["file_count"]
    for item in body_fresh["files"]:
        downloaded = client.get(item["url"])
        assert downloaded.status_code == 200
        assert hashlib.sha256(downloaded.content).hexdigest() == item["sha256"]

    # On-demand bundle download and independent bundle inspection
    bundle_resp = client.get("/jobs/run-fresh/artifact/bundle.tar.zst")
    assert bundle_resp.status_code == 200
    bundle_file = tmp_path / "downloaded-bundle.tar.zst"
    bundle_file.write_bytes(bundle_resp.content)
    loaded_bundle = Store.load_bundle(bundle_file)
    assert loaded_bundle["manifest"]["url"] == "https://example.com/fresh"
    assert "Overview" in loaded_bundle["markdown"]
    assert len(loaded_bundle["links"]) == 2


def test_artifact_inventory_and_bundle_reject_corrupt_files_with_typed_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.jobs import JobManager

    store = _storage(tmp_path)
    jm = JobManager(store=store)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", jm)

    job_id, root = _allocate_run(store, job_id="run-corrupt")
    _seed_run_files(root)
    (root / "artifact" / "artifacts.json").write_text(
        json.dumps([{"index": 0, "path": "artifact/tiles/tile_0000.png", "sha256": "deadbeef"}]),
        encoding="utf-8",
    )

    client = TestClient(main_mod.app)
    # Corrupt tile SHA mismatch -> 422
    resp = client.get(f"/jobs/{job_id}/artifacts")
    assert resp.status_code == 422
    assert "SHA256 mismatch" in resp.json()["detail"]

    bundle_path = store.build_bundle(job_id=job_id)
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        Store.load_bundle(bundle_path)

    # Corrupt links.json -> 422
    (root / "links.json").write_text("{corrupt-json", encoding="utf-8")
    links_resp = client.get(f"/jobs/{job_id}/links.json")
    assert links_resp.status_code == 422

    # Corrupt manifest.json -> 422
    (root / "manifest.json").write_text("{not-valid-json", encoding="utf-8")
    manifest_resp = client.get(f"/jobs/{job_id}/manifest.json")
    assert manifest_resp.status_code == 422
    art_resp = client.get(f"/jobs/{job_id}/artifacts")
    assert art_resp.status_code == 422


@pytest.mark.parametrize("listed", [False, True])
def test_artifact_inventory_refuses_links_outside_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listed: bool
) -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.jobs import JobManager

    store = _storage(tmp_path)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", JobManager(store=store))
    job_id, root = _allocate_run(store, job_id="run-contained")
    _seed_run_files(root)
    private_file = tmp_path / "private.txt"
    private_file.write_text("private data must never be inventoried")
    escaped = root / "artifact" / "outside.txt"
    escaped.symlink_to(private_file)
    if listed:
        (root / "artifact" / "artifacts.json").write_text(
            json.dumps([{"path": "artifact/outside.txt"}])
        )

    response = TestClient(main_mod.app).get(f"/jobs/{job_id}/artifacts")
    if listed:
        assert response.status_code == 422
        assert "escapes" in response.json()["detail"]
    else:
        assert response.status_code == 200
        assert "artifact/outside.txt" not in {item["path"] for item in response.json()["files"]}
    assert "private data must never be inventoried" not in response.text
    assert str(tmp_path) not in response.text
    assert private_file.read_text() == "private data must never be inventoried"


@pytest.mark.asyncio
async def test_artifact_inventory_does_not_block_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading
    import httpx
    import app.main as main_mod
    from app.jobs import JobManager

    store = _storage(tmp_path)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", JobManager(store=store))
    job_id, root = _allocate_run(store, job_id="run-inventory")
    _seed_run_files(root)
    inventory = store.inventory_artifacts
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    event_loop_thread = threading.get_ident()

    def slow_inventory(target: str) -> dict:
        assert threading.get_ident() != event_loop_thread
        loop.call_soon_threadsafe(started.set)
        if not release.wait(timeout=3):
            raise RuntimeError("inventory was never released")
        return inventory(target)

    monkeypatch.setattr(store, "inventory_artifacts", slow_inventory)
    pending = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main_mod.app), base_url="http://test"
        ) as client:
            pending = asyncio.create_task(client.get(f"/jobs/{job_id}/artifacts"))
            await asyncio.wait_for(started.wait(), timeout=2)
            health = await asyncio.wait_for(client.get("/health/live"), timeout=1)
            assert health.status_code == 200 and not pending.done()
            release.set()
            response = await pending
            assert response.status_code == 200
            assert response.json()["file_count"] > 0
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await store.aclose()


@pytest.mark.parametrize("failure", ["provider", "invalid_vector"])
def test_failed_reembedding_preserves_the_searchable_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    import app.embedders as embedders_mod
    from app.jobs import JobManager

    store = _storage(tmp_path)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", JobManager(store=store))
    job_id, _ = _allocate_run(store, job_id="run-reembed")
    store.write_markdown(job_id=job_id, content="# Original\n\nThe searchable original text.")
    base = embedders_mod.get_embedder()
    query = base.embed("searchable original text")
    before = store.search_section_embeddings(job_id=job_id, vector=query, top_k=5)
    assert before[0] == 1

    class FailingEmbedder(embedders_mod.HashBucketEmbedder):
        dim = 1536

        def embed(self, text: str) -> list[float]:
            if failure == "provider":
                raise RuntimeError("provider unavailable")
            return [0.0] * self.dim

    monkeypatch.setattr(embedders_mod, "get_embedder", lambda _: FailingEmbedder())
    response = TestClient(main_mod.app).post(
        f"/jobs/{job_id}/embeddings/store",
        json={"sections": ["replacement content"], "replace": True},
    )
    assert response.status_code == (503 if failure == "provider" else 400)
    assert store.search_section_embeddings(job_id=job_id, vector=query, top_k=5) == before
    stored_run = store.fetch_run(job_id)
    assert stored_run is not None
    assert stored_run.embedding_model == "hash-bucket-v1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "payload"),
    [
        ("/embeddings/text", {"text": "test"}),
        ("/embeddings/text/batch", {"texts": ["test", "more text"]}),
        ("/jobs/run-load/embeddings/store", {"sections": ["test"]}),
        ("/jobs/run-load/embeddings/search", {"query": "test"}),
    ],
)
async def test_model_initialization_does_not_block_api_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, payload: dict
) -> None:
    import asyncio
    import threading
    import httpx
    import app.main as main_mod
    import app.embedders as embedders_mod
    from app.jobs import JobManager

    store = _storage(tmp_path)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", JobManager(store=store))
    monkeypatch.setattr(main_mod, "_EMBEDDER_SEMAPHORE", asyncio.Semaphore(1))
    job_id, _ = _allocate_run(store, job_id="run-load")
    store.write_markdown(job_id=job_id, content="# Test\n\nTest content for retrieval.")
    base = embedders_mod.get_embedder()
    loop = asyncio.get_running_loop()
    event_loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()

    def slow_load(_: str):
        assert threading.get_ident() != event_loop_thread
        loop.call_soon_threadsafe(started.set)
        if not release.wait(timeout=3):
            raise RuntimeError("model load was never released")
        return base

    monkeypatch.setattr(embedders_mod, "get_embedder", slow_load)
    pending = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main_mod.app), base_url="http://test"
        ) as client:
            pending = asyncio.create_task(client.post(route, json=payload))
            await asyncio.wait_for(started.wait(), timeout=2)
            health = await asyncio.wait_for(client.get("/health/live"), timeout=1)
            assert health.status_code == 200 and not pending.done()
            release.set()
            response = await pending
            assert response.status_code == 200, response.text
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await store.aclose()


def test_all_nine_links_endpoints_and_sqlite_link_records_work_on_list_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.dom_links import LinkRecord as DomLink, blend_dom_with_ocr, serialize_links
    from app.jobs import JobManager
    from tests.test_agent_surfaces import _publish_source_fixture

    store = _storage(tmp_path)
    jm = JobManager(store=store)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", jm)

    job_id, _ = _allocate_run(store, job_id="run-links-1", cache_key="links-key-1")
    other_id, _ = _allocate_run(store, job_id="run-links-2", cache_key="links-key-2")
    blended = blend_dom_with_ocr(
        dom_links=[
            DomLink(text="Docs", href="https://example.com/docs", source="DOM", delta="✓"),
            DomLink(text="Shared", href="https://example.com/shared", source="DOM", delta="✓"),
        ],
        ocr_links=[
            DomLink(text="Shared", href="https://example.com/shared", source="OCR", delta="✓"),
            DomLink(
                text="OCR Only", href="https://example.com/ocr", source="OCR", delta="OCR only"
            ),
        ],
    )
    store.write_links(job_id=job_id, links=serialize_links(blended))
    store.write_markdown(
        job_id=job_id, content="# Guide\n\nSee [Docs](https://example.com/docs).\n"
    )
    store.write_manifest(job_id=job_id, manifest={"url": "https://example.com"})
    _publish_source_fixture(store, job_id)
    store.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))

    store.write_links(
        job_id=other_id,
        links=[{"text": "Shared", "href": "https://example.com/shared", "source": "DOM"}],
    )
    store.write_markdown(job_id=other_id, content="# Guide\n\nUpdated.\n")
    store.write_manifest(job_id=other_id, manifest={"url": "https://example.com"})
    _publish_source_fixture(store, other_id)
    store.update_status(job_id=other_id, status="DONE", finished_at=datetime.now(timezone.utc))

    # Verify LinkRecord rows persisted in SQLite
    with store.session() as session:
        rows = list(session.exec(select(LinkRecord).where(LinkRecord.run_id == job_id)))
        assert len(rows) == 3

    client = TestClient(main_mod.app)
    # 1. GET /jobs/{id}/result.json (JobManager.get_structured_result)
    r1 = client.get(f"/jobs/{job_id}/result.json")
    assert r1.status_code == 200
    assert len(r1.json()["links"]) == 3

    # 2. POST /jobs/{id}/diff
    r2 = client.post(f"/jobs/{job_id}/diff", json={"other_job_id": other_id, "include_links": True})
    assert r2.status_code == 200
    assert "https://example.com/shared" in r2.json()["links_common"]
    assert "https://example.com/docs" in r2.json()["links_a_only"]

    # 3. GET /jobs/{id}/headings/{heading}
    r3 = client.get(f"/jobs/{job_id}/headings/Guide")
    assert r3.status_code == 200
    assert "https://example.com/docs" in r3.json()["outbound_links"]

    # 4. POST /jobs/{id}/queries
    r4 = client.post(f"/jobs/{job_id}/queries", json={"queries": ["links", "toc", "summary"]})
    assert r4.status_code == 200, r4.text
    assert len(r4.json()["results"]["links"]) == 3
    assert "https://example.com/docs" in r4.json()["results"]["toc"]["outbound_links"]

    # 5. GET /jobs/{id}/extract
    r5 = client.get(f"/jobs/{job_id}/extract")
    assert r5.status_code == 200
    assert len(r5.json()["links"]) == 3

    # 6. GET /jobs/{id}/links/{query}
    r6 = client.get(f"/jobs/{job_id}/links/docs")
    assert r6.status_code == 200
    assert len(r6.json()["matches"]) == 1

    # 7. GET /jobs/{id}/toc
    r7 = client.get(f"/jobs/{job_id}/toc")
    assert r7.status_code == 200
    assert len(r7.json()["outbound_links"]) == 3

    # 8. GET /jobs/{id}/summary
    r8 = client.get(f"/jobs/{job_id}/summary")
    assert r8.status_code == 200
    assert r8.json()["outbound_link_count"] == 3

    # 9. GET /jobs/{id}/links
    r9 = client.get(f"/jobs/{job_id}/links")
    assert r9.status_code == 200
    b9 = r9.json()
    assert b9["total"] == 3
    assert b9["counts"]["dom"] == 1
    assert b9["counts"]["ocr"] == 1
    assert b9["counts"]["both"] == 1


def test_retention_delete_and_admin_prune_preserve_shared_cache_and_cleanup_db_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta
    from fastapi.testclient import TestClient
    import app.main as main_mod
    from app.jobs import JobManager
    from app.store import WebhookRecord

    store = _storage(tmp_path)
    jm = JobManager(store=store)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", jm)

    old_dt = datetime.now(timezone.utc) - timedelta(days=15)
    src_id, src_root = _allocate_run(
        store, job_id="run-old-src", started_at=old_dt, cache_key="shared-k"
    )
    _seed_run_files(src_root)
    store.write_links(
        job_id=src_id, links=[{"href": "https://example.com/a", "text": "A", "source": "DOM"}]
    )
    store.write_markdown(job_id=src_id, content="# Shared Heading\n\nShared content body.\n")
    store.write_manifest(job_id=src_id, manifest={"url": "https://example.com"})
    store.update_status(job_id=src_id, status="DONE", finished_at=old_dt)
    with store.session() as session:
        session.add(
            WebhookRecord(job_id=src_id, url="https://hooks.example.com/cb", events=["DONE"])
        )
        session.commit()

    src_rec = store.fetch_run(src_id)
    assert src_rec is not None
    # Register a recent cached alias that shares src_root
    store.register_cached_run(job_id="run-recent-alias", source=src_rec)
    store.update_status(
        job_id="run-recent-alias",
        status="DONE",
        finished_at=datetime.now(timezone.utc),
    )

    client = TestClient(main_mod.app)
    # 1. Dry-run prune identifies run-old-src and notes it is shared-protected by run-recent-alias
    prune_dry = client.post("/admin/jobs/prune", json={"older_than_days": 7, "dry_run": True})
    assert prune_dry.status_code == 200
    pd_body = prune_dry.json()
    assert pd_body["candidates"] == 1
    assert pd_body["deleted"] == 0
    assert pd_body["candidate_job_ids"] == ["run-old-src"]
    assert pd_body["shared_protected_job_ids"] == ["run-old-src"]

    # 2. Execute prune (dry_run=False) -> awaits job_delete, cleans up SQLite rows for run-old-src, preserves shared files
    prune_exec = client.post("/admin/jobs/prune", json={"older_than_days": 7, "dry_run": False})
    assert prune_exec.status_code == 200
    pe_body = prune_exec.json()
    assert pe_body["candidates"] == 1
    assert pe_body["deleted"] == 1

    assert store.fetch_run("run-old-src") is None
    with store.session() as session:
        assert (
            list(session.exec(select(LinkRecord).where(LinkRecord.run_id == "run-old-src"))) == []
        )
        assert (
            list(session.exec(select(WebhookRecord).where(WebhookRecord.job_id == "run-old-src")))
            == []
        )

    # 3. Alias run still has full access to all shared files on disk!
    alias_art = client.get("/jobs/run-recent-alias/artifacts")
    assert alias_art.status_code == 200
    assert alias_art.json()["file_count"] >= 4
    alias_md = client.get("/jobs/run-recent-alias/result.md")
    assert alias_md.status_code == 200
    assert "Shared Heading" in alias_md.text


@pytest.mark.asyncio
async def test_async_connections_preserve_sqlite_settings_and_vector_queries(
    tmp_path: Path,
) -> None:
    from sqlalchemy import text

    store = _storage(tmp_path)
    try:
        async with store.async_session() as session:
            assert await session.scalar(text("PRAGMA journal_mode")) == "wal"
            assert await session.scalar(text("PRAGMA synchronous")) == 1
            assert await session.scalar(text("PRAGMA busy_timeout")) == 30000
            assert await session.scalar(text("SELECT vec_length('[1,2,3]')")) == 3
            # The driver must also work with SQLAlchemy's registered functions.
            assert await session.scalar(text("SELECT 'capture-42' REGEXP '^capture-[0-9]+$'")) == 1
    finally:
        await store.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_step", ["connect", "configure"])
async def test_async_connection_cancellation_drains_initialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocked_step: str,
) -> None:
    """A cancelled pool checkout must not abandon a native connection or worker."""
    import asyncio
    import sqlite3
    import threading

    store = _storage(tmp_path)
    started = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    workers: list[threading.Thread] = []
    native_connect = sqlite3.connect

    def block() -> None:
        started.set()
        assert release.wait(5), "test must release connection initialization"

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if blocked_step == "configure" and sql == "PRAGMA journal_mode=WAL":
                block()
            return super().execute(sql, parameters)

        def close(self) -> None:
            try:
                super().close()
            finally:
                closed.set()

    def connect(*args, **kwargs):
        connection = native_connect(*args, **kwargs, factory=ObservedConnection)
        workers.append(threading.current_thread())
        if blocked_step == "connect":
            block()
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect)
    query = asyncio.create_task(store.afetch_run("missing"))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        query.cancel()
        await asyncio.sleep(0)
        query.cancel()
        await asyncio.sleep(0)
        # Cancellation must retain ownership until native setup can be drained.
        assert not query.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(query, 2)
        assert closed.is_set()
        assert not store._active_task_sessions
        for worker in workers:
            await asyncio.to_thread(worker.join, 2)
            assert not worker.is_alive()
    finally:
        release.set()
        await asyncio.gather(query, return_exceptions=True)
        await store.aclose()


@pytest.mark.asyncio
async def test_async_connection_initialization_failure_closes_native_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import sqlite3
    import threading
    import sqlite_vec
    from sqlalchemy.exc import OperationalError

    store = _storage(tmp_path)
    closed = threading.Event()
    workers: list[threading.Thread] = []
    native_connect = sqlite3.connect

    class ObservedConnection(sqlite3.Connection):
        def close(self) -> None:
            try:
                super().close()
            finally:
                closed.set()

    def connect(*args, **kwargs):
        workers.append(threading.current_thread())
        return native_connect(*args, **kwargs, factory=ObservedConnection)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(
        sqlite_vec, "loadable_path", lambda: str(tmp_path / "missing-vector-extension")
    )
    try:
        with pytest.raises(OperationalError):
            await store.afetch_run("missing")
        assert closed.is_set()
        assert not store._active_task_sessions
        for worker in workers:
            await asyncio.to_thread(worker.join, 2)
            assert not worker.is_alive()
    finally:
        await store.aclose()


@pytest.mark.asyncio
async def test_async_session_task_isolation_cancellation_and_engine_disposal(
    tmp_path: Path,
) -> None:
    import asyncio
    import sqlite3
    from app.store import RunRecord

    store = _storage(tmp_path)
    # Verify workload-driven indexes exist in SQLite schema
    with sqlite3.connect(store.db_path) as conn:
        idx_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
        ).fetchall()
    idx_names = {r[0] for r in idx_rows}
    assert {
        "idx_runs_status_started_at",
        "idx_runs_owner_started_at",
        "idx_runs_cache_lookup",
        "idx_links_run_id",
        "idx_webhooks_job_id",
        "idx_section_embedding_meta_model_dim",
    }.issubset(idx_names)

    seen_session_ids: set[int] = set()
    # Retain completed sessions so later workers cannot reuse their object IDs.
    retained_sessions: list[object] = []

    async def _worker(idx: int) -> str:
        job_id = f"async-sess-{idx}"
        await asyncio.to_thread(
            store.allocate_run,
            job_id=job_id,
            url=f"https://example.com/{idx}",
            started_at=datetime.now(timezone.utc),
        )
        async with store.async_session() as session:
            retained_sessions.append(session)
            seen_session_ids.add(id(session))
            await asyncio.sleep(0.01)
            rec = await session.get(RunRecord, job_id)
            assert rec is not None
            return rec.url

    urls = await asyncio.gather(*(_worker(i) for i in range(8)))
    assert len(urls) == 8
    assert len(seen_session_ids) == 8
    assert store.session_sharing_violations == 0
    assert len(store._active_task_sessions) == 0

    # Verify task cancellation inside async_session rolls back uncommitted changes and cleans up tracking
    entered = asyncio.Event()

    async def _cancelled_writer() -> None:
        async with store.async_session() as session:
            session.add(
                RunRecord(
                    id="cancelled-run",
                    url="https://example.com/cancelled",
                    status="PENDING",
                    started_at=datetime.now(timezone.utc),
                    manifest_path=str(tmp_path / "m.json"),
                    cache_path=str(tmp_path),
                )
            )
            await session.flush()
            entered.set()
            await asyncio.sleep(10.0)

    task = asyncio.create_task(_cancelled_writer())
    await entered.wait()
    assert len(store._active_task_sessions) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(store._active_task_sessions) == 0
    assert await store.afetch_run("cancelled-run") is None

    await store.aclose()


@pytest.mark.asyncio
async def test_slow_db_writer_and_slow_embedder_do_not_stall_health_or_sse_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import sqlite3
    import threading
    import time
    import httpx
    import app.main as main_mod
    import app.embedders as embedders_mod
    from app.jobs import JobManager

    store = _storage(tmp_path)
    jm = JobManager(store=store)
    jm.start_watchdog()
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", jm)

    job_id, _ = _allocate_run(store, job_id="run-concurrent")
    store.write_markdown(
        job_id=job_id,
        content="# Concurrency Test\n\n FastAPI event loop stays responsive under load.\n",
    )
    store.write_manifest(job_id=job_id, manifest={"url": "https://example.com/concurrent"})
    store.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))

    orig_get_embedder = embedders_mod.get_embedder

    class _SlowEmbedder(embedders_mod.HashBucketEmbedder):
        dim = 1536

        def __init__(self, base: Any) -> None:
            self._base = base

        def embed(self, text: str) -> list[float]:
            time.sleep(0.28)
            return self._base.embed(text)

    monkeypatch.setattr(
        embedders_mod,
        "get_embedder",
        lambda name="hash-bucket-v1": _SlowEmbedder(orig_get_embedder(name)),
    )

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_write_lock() -> None:
        conn = sqlite3.connect(store.db_path, timeout=30.0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE runs SET status = 'DONE' WHERE id = ?",
                (job_id,),
            )
            lock_acquired.set()
            release_lock.wait(timeout=2.0)
            conn.rollback()
        finally:
            conn.close()

    writer_thread = threading.Thread(target=_hold_write_lock, daemon=True)
    writer_thread.start()
    assert lock_acquired.wait(timeout=2.0)

    try:
        transport = httpx.ASGITransport(app=main_mod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Launch slow embedder call in the background while DB write lock is ALSO held
            slow_embed_task = asyncio.create_task(
                client.post(
                    "/embeddings/text",
                    json={"text": "slow embedding computation", "model": "hash-bucket-v1"},
                )
            )
            await asyncio.sleep(0.02)

            t0 = time.perf_counter()
            live_resp, ready_resp = await asyncio.gather(
                client.get("/health/live"),
                client.get("/health/ready"),
            )
            health_elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert live_resp.status_code == 200
            assert ready_resp.status_code == 200
            assert health_elapsed_ms < 80.0, f"Health probes stalled for {health_elapsed_ms:.1f}ms"

            # HTTPX's ASGI transport buffers until response completion. Drive
            # the real ASGI stream directly so this checks its first frame and
            # disconnects explicitly rather than waiting forever for EOF.
            subscribed = asyncio.Event()
            disconnected = asyncio.Event()
            request_sent = False
            stream_status: list[int] = []
            stream_chunks: list[bytes] = []

            async def receive() -> dict[str, Any]:
                nonlocal request_sent
                if not request_sent:
                    request_sent = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                await disconnected.wait()
                return {"type": "http.disconnect"}

            async def send(message: MutableMapping[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    stream_status.append(message["status"])
                elif message["type"] == "http.response.body":
                    stream_chunks.append(message.get("body", b""))
                    if b'"event":"subscribed"' in b"".join(stream_chunks):
                        subscribed.set()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/jobs/stream",
                "raw_path": b"/jobs/stream",
                "query_string": b"",
                "headers": [],
                "client": ("127.0.0.1", 12345),
                "server": ("test", 80),
            }
            sse_t0 = time.perf_counter()
            stream_task = asyncio.create_task(main_mod.app(scope, receive, send))
            try:
                await asyncio.wait_for(subscribed.wait(), timeout=0.5)
                sse_elapsed_ms = (time.perf_counter() - sse_t0) * 1000.0
                assert stream_status == [200]
                assert b"id: " in stream_chunks[0]
                assert b'data: {"event":"subscribed"}\n\n' in b"".join(stream_chunks)
            finally:
                disconnected.set()
                await asyncio.wait_for(stream_task, timeout=1)
            assert sse_elapsed_ms < 100.0, f"SSE stream stalled for {sse_elapsed_ms:.1f}ms"

            release_lock.set()
            embed_resp = await slow_embed_task
            assert embed_resp.status_code == 200
            assert embed_resp.json()["dim"] == 1536
    finally:
        release_lock.set()
        writer_thread.join(timeout=2.0)
        await jm.stop_watchdog()
        await store.aclose()


@pytest.mark.parametrize(
    "payload",
    [
        [{"href": "https://example.com/guide", "text": "Guide"}],
        {"anchors": [{"href": "https://example.com/guide", "text": "Guide"}], "total": 1},
    ],
)
def test_links_roundtrip_shapes_survive_store_reopen(tmp_path, payload):
    store = _storage(tmp_path)
    job_id, _ = _allocate_run(store)
    path = store.write_links(job_id=job_id, links=payload)
    assert json.loads(path.read_text()) == payload
    reopened = Store(store.config)
    assert reopened.read_links(job_id) == payload
    path.rename(path.with_suffix(".saved.json"))
    anchors = payload["anchors"] if isinstance(payload, dict) else payload
    fallback = reopened.read_links(job_id)
    assert isinstance(fallback, list)
    assert [(link["href"], link["text"]) for link in fallback] == [
        (link["href"], link["text"]) for link in anchors
    ]
    reopened.engine.dispose()
    store.engine.dispose()


@pytest.mark.parametrize("payload", [None, 1, "wrong", ["wrong"], [None]])
def test_invalid_links_document_refuses(tmp_path, payload):
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store)
    (root / "links.json").write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="Invalid links payload"):
        store.read_links(job_id)


def test_read_paths_dont_create_directories_or_follow_outside_links(tmp_path):
    store = _storage(tmp_path)
    job_id, root = _allocate_run(store)
    outside = tmp_path / "secret.md"
    outside.write_text("private")
    (root / "out.md").symlink_to(outside)
    with pytest.raises(FileNotFoundError, match="escapes"):
        store.read_markdown(job_id)
    assert outside.read_text() == "private"


def test_crawl_parallel_upgrade_preserves_children_and_cancels_all_active_pages(tmp_path):
    from app.crawl_store import CrawlStore

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    seed_url = "https://example.com/"
    journal.create(
        crawl_id="upgrade",
        owner="alice",
        options={},
        limit=32,
        config={
            "seed_url": seed_url,
            "max_pages": 8,
            "max_depth": 2,
            "max_concurrency": 2,
            "crawl_delay_ms": 0,
        },
    )
    seed = journal.activate_page("upgrade", seed_url, owner="alice")
    assert seed is not None
    # Recreate the previous schema while it contains a real admitted child.
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX crawl_one_active_page "
            "ON crawl_pages(crawl_id) WHERE status='active'"
        )
    reopened_store = Store(store.config)
    reopened = CrawlStore(reopened_store)
    try:
        assert reopened.active_pages("upgrade", owner="alice") == [seed]
        assert reopened.next_page("upgrade", owner="alice") == seed
        with reopened_store.engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM sqlite_master WHERE name='crawl_one_active_page'"
                ).scalar_one()
                == 0
            )
            assert connection.exec_driver_sql("SELECT count(*) FROM crawl_pages").scalar_one() == 1
        siblings = [f"https://example.com/{letter}" for letter in "abc"]
        reopened.complete_page(
            "upgrade",
            seed,
            owner="alice",
            status="success",
            frontier=siblings,
        )
        first, second = [
            reopened.activate_page("upgrade", url, owner="alice") for url in siblings[:2]
        ]
        assert first is not None and second is not None
        assert first.job_id != second.job_id
        assert reopened.activate_page("upgrade", siblings[2], owner="alice") is None
        assert journal.active_pages("upgrade", owner="alice") == [first, second]
        assert journal.active_pages("upgrade", owner="bob") == []
        assert journal.pending_pages("upgrade", owner="bob", limit=2) == []
        assert not journal.request_cancel("upgrade", owner="bob")
        assert journal.request_cancel("upgrade", owner="alice")
        assert reopened.active_pages("upgrade", owner="alice") == [first, second]
        assert reopened.pending_pages("upgrade", owner="alice", limit=2) == []
        assert reopened.activate_page("upgrade", siblings[2], owner="alice") is None
        assert not reopened.finish_if_idle("upgrade", owner="alice")
        reopened.complete_page(
            "upgrade",
            first,
            owner="alice",
            status="success",
            frontier=["https://example.com/after-cancellation"],
        )
        assert not reopened.finish_if_idle("upgrade", owner="alice")
        reopened.complete_page("upgrade", second, owner="alice", status="cancelled")
        assert reopened.finish_if_idle("upgrade", owner="alice")
        snapshot = journal.snapshot("upgrade", owner="alice")
        assert snapshot is not None
        assert snapshot["status"] == "cancelled"
        assert snapshot["max_concurrency"] == 2
        assert snapshot["active"] == 0
        assert snapshot["visited"] == 3
        assert snapshot["queued_urls"] == [siblings[2]]
        assert [row["job_id"] for row in snapshot["results"]] == [
            seed.job_id,
            first.job_id,
            second.job_id,
        ]
    finally:
        reopened_store.engine.dispose()
        store.engine.dispose()


@pytest.mark.parametrize(
    ("max_concurrency", "max_pages", "expected_active"),
    [(2, 20, 2), (16, 4, 3), (None, 20, 1)],
)
def test_crawl_concurrent_admission_obeys_shared_limits(
    tmp_path,
    max_concurrency,
    max_pages,
    expected_active,
):
    from threading import Barrier
    from app.crawl_store import CrawlStore

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    config = {"seed_url": "https://example.com/", "max_pages": max_pages, "max_depth": 1}
    if max_concurrency is not None:
        config["max_concurrency"] = max_concurrency
    journal.create(crawl_id="racing", owner=None, config=config, options={}, limit=32)
    seed = journal.activate_page("racing", config["seed_url"], owner=None)
    assert seed is not None
    urls = [f"https://example.com/{index:02d}" for index in range(8)]
    journal.complete_page("racing", seed, owner=None, status="success", frontier=urls)
    # Independent journals/connections race the same database transaction.
    journals = [CrawlStore(store) for _ in urls]
    for sibling in journals:
        assert sibling.get("racing", owner=None) is not None
    barrier = Barrier(len(urls))

    def admit(pair):
        sibling, url = pair
        barrier.wait(timeout=5)
        return sibling.activate_page("racing", url, owner=None)

    try:
        with ThreadPoolExecutor(max_workers=len(urls)) as workers:
            results = list(workers.map(admit, zip(journals, urls)))
        admitted = [page for page in results if page is not None]
        assert len(admitted) == expected_active
        assert len({page.job_id for page in admitted}) == expected_active
        assert len(journal.active_pages("racing", owner=None)) == expected_active
        snapshot = journal.snapshot("racing", owner=None)
        assert snapshot is not None
        assert snapshot["max_concurrency"] == (max_concurrency or 1)
        assert snapshot["active"] == expected_active
        assert snapshot["visited"] == expected_active + 1
        assert snapshot["pending"] == len(urls) - expected_active
    finally:
        store.engine.dispose()


def test_crawl_parallel_frontier_waits_for_shallower_active_pages(tmp_path):
    from app.crawl_store import CrawlStore

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    journal.create(
        crawl_id="breadth",
        owner=None,
        options={},
        limit=32,
        config={
            "seed_url": "https://example.com/",
            "max_pages": 10,
            "max_depth": 2,
            "max_concurrency": 2,
        },
    )
    try:
        seed = journal.activate_page("breadth", "https://example.com/", owner=None)
        assert seed is not None
        journal.complete_page(
            "breadth",
            seed,
            owner=None,
            status="success",
            frontier=["https://example.com/a", "https://example.com/b"],
        )
        pending = journal.pending_pages("breadth", owner=None, limit=2)
        assert [page.url for page in pending] == ["https://example.com/a", "https://example.com/b"]
        first, second = [journal.activate_page("breadth", page.url, owner=None) for page in pending]
        assert first is not None and second is not None
        leaf_url = "https://example.com/deep"
        journal.complete_page("breadth", first, owner=None, status="success", frontier=[leaf_url])
        assert journal.pending_pages("breadth", owner=None, limit=2) == []
        # Enforce breadth-first ordering even for callers bypassing frontier selection.
        assert journal.activate_page("breadth", leaf_url, owner=None) is None
        assert not journal.finish_if_idle("breadth", owner=None)
        journal.complete_page("breadth", second, owner=None, status="success", frontier=[leaf_url])
        assert [page.url for page in journal.pending_pages("breadth", owner=None, limit=2)] == [
            leaf_url
        ]
        leaf = journal.activate_page("breadth", leaf_url, owner=None)
        assert leaf is not None and leaf.depth == 2
        assert journal.activate_page("breadth", leaf_url, owner=None) == leaf
        journal.complete_page("breadth", leaf, owner=None, status="success")
        assert journal.finish_if_idle("breadth", owner=None)
        snapshot = journal.snapshot("breadth", owner=None)
        assert snapshot is not None and snapshot["visited"] == 4 and snapshot["completed"] == 4
    finally:
        store.engine.dispose()


def test_crawl_parallel_admission_pacing_survives_reopen(tmp_path, monkeypatch):
    from app import crawl_store

    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(crawl_store, "_now", lambda: now.isoformat())
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = crawl_store.CrawlStore(store)
    journal.create(
        crawl_id="paced",
        owner=None,
        options={},
        limit=32,
        config={
            "seed_url": "https://example.com/",
            "max_pages": 5,
            "max_depth": 1,
            "max_concurrency": 3,
            "crawl_delay_ms": 500,
        },
    )
    try:
        seed = journal.activate_page("paced", "https://example.com/", owner=None)
        assert seed is not None
        journal.complete_page(
            "paced",
            seed,
            owner=None,
            status="success",
            frontier=["https://example.com/a", "https://example.com/b"],
        )
        now += timedelta(milliseconds=499)
        assert journal.activate_page("paced", "https://example.com/a", owner=None) is None
        reopened = crawl_store.CrawlStore(store)
        now += timedelta(milliseconds=1)
        first = reopened.activate_page("paced", "https://example.com/a", owner=None)
        assert first is not None
        # Recovery of an admitted child is exempt from spacing and preserves identity.
        assert journal.activate_page("paced", first.url, owner=None) == first
        assert journal.activate_page("paced", "https://example.com/b", owner=None) is None
        now += timedelta(milliseconds=500)
        second = journal.activate_page("paced", "https://example.com/b", owner=None)
        assert second is not None and first.job_id != second.job_id
        assert first.started_at is not None and second.started_at is not None
        elapsed = datetime.fromisoformat(second.started_at) - datetime.fromisoformat(
            first.started_at
        )
        assert elapsed == timedelta(milliseconds=500)
    finally:
        store.engine.dispose()


def _create_catalog_parent(journal, crawl_id, *, owner=None):
    return journal.create(
        crawl_id=crawl_id,
        owner=owner,
        options={},
        limit=32,
        config={
            "seed_url": f"https://example.com/{crawl_id}/",
            "max_pages": 10_000,
            "max_depth": 2,
            "max_concurrency": 2,
            "crawl_delay_ms": 0,
        },
    )


async def test_crawl_catalog_keeps_owner_status_and_stable_pagination(tmp_path, monkeypatch):
    from app import crawl_store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = crawl_store.CrawlStore(store)
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    monkeypatch.setattr(crawl_store, "_now", lambda: now.isoformat())
    try:
        _create_catalog_parent(journal, "older", owner="alice")
        assert journal.request_cancel("older", owner="alice")
        now += timedelta(days=1)
        _create_catalog_parent(journal, "new-b", owner="alice")
        journal.request_failure("new-b", owner="alice", error="capture admission failed")
        _create_catalog_parent(journal, "new-a", owner="alice")
        _create_catalog_parent(journal, "bob", owner="bob")
        _create_catalog_parent(journal, "anonymous")

        page = journal.list_summaries(owner="alice", limit=1, offset=1)
        assert page["total"] == 3 and page["filtered"] == 1
        assert page["filters"] == {"limit": "1", "offset": "1"}
        assert [item["crawl_id"] for item in page["items"]] == ["new-b"]
        failed = page["items"][0]
        assert failed["status"] == "failed" and failed["error"] == "capture admission failed"
        assert failed["finished_at"] == now.isoformat()
        full = journal.list_summaries(owner="alice")
        assert [item["crawl_id"] for item in full["items"]] == ["new-a", "new-b", "older"]
        assert full["items"][-1]["cancel_requested"] is True
        assert full["items"][-1]["status"] == "cancelled"
        running = journal.list_summaries(owner="alice", status="running", limit=1)
        assert running["total"] == running["filtered"] == 1
        assert [item["crawl_id"] for item in running["items"]] == ["new-a"]
        assert running["filters"] == {"status": "running", "limit": "1", "offset": "0"}
        anonymous = journal.list_summaries(owner=None)
        assert anonymous["total"] == 1
        assert [item["crawl_id"] for item in anonymous["items"]] == ["anonymous"]
        bob = journal.list_summaries(owner="bob")
        assert bob["total"] == 1 and bob["items"][0]["crawl_id"] == "bob"
        assert journal.list_summaries(owner="nobody")["total"] == 0
        assert journal.list_summaries(owner="alice", status="pending")["items"] == []
        for offset in (3, 2**80):
            empty = journal.list_summaries(owner="alice", offset=offset)
            assert empty == {
                "items": [],
                "total": 3,
                "filtered": 0,
                "filters": {"limit": "50", "offset": str(offset)},
            }
    finally:
        await store.aclose()


async def test_crawl_catalog_aggregates_only_selected_frontiers_and_preserves_cancel_counts(
    tmp_path,
    monkeypatch,
):
    from sqlalchemy import event
    from app import crawl_store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = crawl_store.CrawlStore(store)
    _create_catalog_parent(journal, "older", owner="alice")
    parent = _create_catalog_parent(journal, "selected", owner="alice")
    seed = journal.activate_page("selected", parent.config["seed_url"], owner="alice")
    assert seed is not None
    urls = [f"https://example.com/selected/{name}" for name in ("active", "failed", "skipped")]
    journal.complete_page("selected", seed, owner="alice", status="success", frontier=urls)
    active = journal.activate_page("selected", urls[0], owner="alice")
    failed = journal.activate_page("selected", urls[1], owner="alice")
    assert active is not None and failed is not None
    journal.complete_page("selected", failed, owner="alice", status="failed")
    journal.skip_page("selected", urls[2], owner="alice")
    with store.engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO crawl_pages(crawl_id,url,depth,status) VALUES (?,?,1,'pending')",
            [
                (crawl_id, f"https://example.com/{crawl_id}/queued/{index}")
                for crawl_id in ("selected", "older")
                for index in range(5_000)
            ],
        )
    statements = []

    def record_statement(connection, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    def forbidden_detail(*args, **kwargs):
        raise AssertionError("Catalog must aggregate in SQL without hydrating frontier pages")

    monkeypatch.setattr(journal, "snapshot", forbidden_detail)
    monkeypatch.setattr(crawl_store, "_page", forbidden_detail)
    event.listen(store.engine, "before_cursor_execute", record_statement)
    try:
        listing = journal.list_summaries(owner="alice", limit=1)
        assert listing["total"] == 2 and listing["filtered"] == 1
        summary = listing["items"][0]
        assert summary == {
            "crawl_id": "selected",
            "seed_url": parent.config["seed_url"],
            "status": "running",
            "started_at": parent.started_at,
            "finished_at": None,
            "error": None,
            "cancel_requested": False,
            "max_pages": 10_000,
            "source_crawl_id": None,
            "reused_pages": 0,
            "max_depth": 2,
            "max_concurrency": 2,
            "visited": 3,
            "completed": 1,
            "failed": 1,
            "active": 1,
            "pending": 5_000,
        }
        assert len(json.dumps(listing)) < 800
        page_reads = [(sql, params) for sql, params in statements if "FROM crawl_pages" in sql]
        assert len(page_reads) == 1 and page_reads[0][1] == ("selected",)
        assert "GROUP BY crawl_id" in page_reads[0][0]
        assert journal.request_cancel("selected", owner="alice")
        cancelling = journal.list_summaries(owner="alice", limit=1)["items"][0]
        assert cancelling["cancel_requested"] is True and cancelling["status"] == "running"
        assert cancelling["active"] == 1 and cancelling["pending"] == 5_000
        journal.complete_page("selected", active, owner="alice", status="cancelled")
        assert journal.finish_if_idle("selected", owner="alice")
        cancelled = journal.list_summaries(owner="alice", status="cancelled")["items"][0]
        assert cancelled["visited"] == 3 and cancelled["completed"] == cancelled["failed"] == 1
        assert cancelled["active"] == 0 and cancelled["pending"] == 5_000
        assert cancelled["cancel_requested"] is True and cancelled["finished_at"] is not None
    finally:
        event.remove(store.engine, "before_cursor_execute", record_statement)
        await store.aclose()


async def test_crawl_catalog_reads_cold_and_empty_databases_without_schema_writes(
    tmp_path, monkeypatch
):
    from sqlalchemy import event
    from app.crawl_store import CrawlStore

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    statements = []

    def record_statement(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().upper())

    event.listen(store.engine, "before_cursor_execute", record_statement)
    try:
        assert journal.list_summaries(owner=None) == {
            "items": [],
            "total": 0,
            "filtered": 0,
            "filters": {"limit": "50", "offset": "0"},
        }
        with store.engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT count(*) FROM sqlite_master WHERE name IN ('crawl_runs','crawl_pages')"
                ).scalar_one()
                == 0
            )
        assert not any(
            sql.startswith(("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE"))
            for sql in statements
        )
    finally:
        event.remove(store.engine, "before_cursor_execute", record_statement)
    _create_catalog_parent(journal, "persisted", owner="alice")
    reopened = Store(store.config)
    cold = CrawlStore(reopened)
    statements.clear()

    def forbidden_migration():
        raise AssertionError("A catalog read must not enter schema initialization")

    monkeypatch.setattr(cold, "_ready", forbidden_migration)
    event.listen(reopened.engine, "before_cursor_execute", record_statement)
    try:
        listing = cold.list_summaries(owner="alice")
        assert listing["total"] == 1 and listing["items"][0]["crawl_id"] == "persisted"
        assert cold._schema_ready is False
        assert cold.list_summaries(owner=None)["total"] == 0
        assert not any(
            sql.startswith(("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE"))
            for sql in statements
        )
    finally:
        event.remove(reopened.engine, "before_cursor_execute", record_statement)
        await reopened.aclose()
        await store.aclose()


async def test_crawl_catalog_counts_and_page_aggregates_share_a_read_snapshot(tmp_path):
    from sqlalchemy import event
    from app.crawl_store import CrawlStore

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    _create_catalog_parent(journal, "older", owner="alice")
    parent = _create_catalog_parent(journal, "selected", owner="alice")
    peer = Store(store.config)
    writer = CrawlStore(peer)
    writer._ready()
    updated = False

    def change_after_count(connection, cursor, statement, parameters, context, executemany):
        nonlocal updated
        if updated or not statement.startswith("SELECT count(*) FROM crawl_runs WHERE"):
            return
        updated = True
        _create_catalog_parent(writer, "newest", owner="alice")
        writer.skip_page("selected", parent.config["seed_url"], owner="alice")
        writer.request_failure("selected", owner="alice", error="peer failure")

    event.listen(store.engine, "after_cursor_execute", change_after_count)
    try:
        listing = journal.list_summaries(owner="alice", limit=1)
        assert updated and listing["total"] == 2
        assert [item["crawl_id"] for item in listing["items"]] == ["selected"]
        assert listing["items"][0]["status"] == "running"
        assert listing["items"][0]["pending"] == 1
        current = journal.list_summaries(owner="alice")
        assert current["total"] == 3 and current["items"][0]["crawl_id"] == "newest"
        failed = journal.list_summaries(owner="alice", status="failed")
        assert failed["total"] == 1 and failed["items"][0]["pending"] == 0
        assert failed["items"][0]["error"] == "peer failure"
    finally:
        event.remove(store.engine, "after_cursor_execute", change_after_count)
        await peer.aclose()
        await store.aclose()


async def test_crawl_catalog_rejects_invalid_filters_at_storage_and_public_wrapper(tmp_path):
    from app.crawl_store import CrawlStore
    from app.crawler import CrawlOrchestrator, CrawlStatus

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    journal = CrawlStore(store)
    crawler = CrawlOrchestrator()
    invalid_options: tuple[dict[str, Any], ...] = (
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"limit": 1.5},
        {"limit": "5"},
        {"offset": -1},
        {"offset": True},
        {"offset": 1.5},
        {"offset": "1"},
        {"status": "RUNNING"},
        {"status": "unknown"},
    )
    try:
        for options in invalid_options:
            with pytest.raises(ValueError):
                journal.list_summaries(owner=None, **options)
            with pytest.raises(ValueError):
                await crawler.alist_crawls(**options)
        assert await crawler.alist_crawls(status=CrawlStatus.COMPLETED) == {
            "items": [],
            "total": 0,
            "filtered": 0,
            "filters": {"status": "completed", "limit": "50", "offset": "0"},
        }
    finally:
        await store.aclose()


def _batch_submission_fixture(urls=None):
    targets = urls if urls is not None else ["https://example.com/one", "https://example.com/two"]
    request = {
        "urls": list(targets),
        "profile_id": None,
        "ocr_policy": None,
        "reuse_cache": False,
        "tags": ["batch"],
    }
    items = []
    for url in targets:
        try:
            child = JobCreateRequest(
                url=url,
                profile_id=None,
                ocr_policy=None,
                reuse_cache=False,
                tags=["batch"],
            ).model_dump(mode="json")
        except ValueError:
            items.append(
                {"url": url, "request": None, "error": "Do not retain unsafe validation input"}
            )
        else:
            items.append({"url": url, "request": child, "error": None})
    return request, items


def _batch_admission_identity(request, *, key="bulk-request"):
    return replace(
        _capture_admission_identity(key=key),
        operation="batch",
        request_sha256=hashlib.sha256(
            json.dumps(
                {"operation": "batch", "source_job_id": None, "request": request},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        ).hexdigest(),
    )


def _reserve_test_batch(store, *, owner="alice", urls=None, key="bulk-request", limit=1000):
    request, items = _batch_submission_fixture(urls)
    admission = _batch_admission_identity(request, key=key)
    batch_id = store.reserve_batch(
        owner=owner,
        admission=admission,
        request=request,
        items=items,
        limit=limit,
    )
    return batch_id, admission, request, items


def _admit_test_batch_member(
    store, batch_id, index=0, *, owner="alice", backend="local", request_override=None
):
    from app.store import BatchMemberRecord

    with store.session() as session:
        member = session.get(BatchMemberRecord, (batch_id, index))
        assert member is not None and member.job_id is not None and member.request is not None
        job_id, original = member.job_id, deepcopy(member.request)
    effective = original if request_override is None else request_override
    admitted = store.reserve_dispatch(
        job_id=job_id,
        owner=owner,
        request=effective,
        cache_key=f"batch-key-{job_id}",
        snapshot={"id": job_id, "url": effective["url"], "state": "QUEUED"},
        limit=1000,
        backend=backend,
        batch_member=(batch_id, index),
        batch_request=original,
    )
    return job_id, admitted


@pytest.mark.parametrize("owner", [None, "alice"])
def test_batch_frontier_and_duplicate_occurrences_survive_restart(tmp_path, owner):
    from app.store import BatchMemberRecord, BatchRunRecord

    store = _storage(tmp_path)
    batch_id, admission, request, _ = _reserve_test_batch(
        store,
        owner=owner,
        urls=["https://example.com/same", "bad", "https://example.com/same"],
    )
    before = store.fetch_batch(batch_id=batch_id, owner=owner)
    assert before is not None
    assert before["state"] == "running" and before["pending"] == 2 and before["failed"] == 1
    assert [item["index"] for item in before["items"]] == [0, 1, 2]
    assert before["items"][0]["job_id"] != before["items"][2]["job_id"]
    assert before["items"][1]["job_id"] is None
    assert before["items"][1]["error"] == "Invalid capture URL or options"
    with store.session() as session:
        assert len(session.exec(select(BatchRunRecord)).all()) == 1
        assert len(session.exec(select(BatchMemberRecord)).all()) == 3
        assert session.exec(select(RunRecord)).all() == []
        assert session.exec(select(CaptureDispatch)).all() == []
        assert session.get(RunRecord, batch_id) is None
    store.engine.dispose()
    reopened = Store(store.config)
    try:
        assert reopened.fetch_batch(batch_id=batch_id, owner=owner) == before
        receipt = reopened.fetch_capture_admission(owner=owner, admission=admission)
        assert (
            receipt is not None
            and receipt.job_id == batch_id
            and receipt.result == {"batch_id": batch_id}
        )
        assert (
            reopened.reserve_batch(
                owner=owner,
                admission=admission,
                request=request,
                items=[],
                limit=0,
            )
            == batch_id
        )
        pending = reopened.pending_batch_members(limit=10)
        assert [item["ordinal"] for item in pending] == [0, 2]
        assert [item["job_id"] for item in pending] == [
            before["items"][i]["job_id"] for i in (0, 2)
        ]
        assert reopened.pending_batch_members(limit=1, offset=1) == pending[1:]
        invalid_offsets: tuple[Any, ...] = (-1, True, 0.5, "1")
        for invalid_offset in invalid_offsets:
            with pytest.raises(ValueError):
                reopened.pending_batch_members(offset=invalid_offset)
    finally:
        reopened.engine.dispose()


@pytest.mark.parametrize("first_operation", ["batch", "capture"])
def test_batch_and_capture_share_the_consumed_key_namespace(tmp_path, first_operation):
    store = _storage(tmp_path)
    request, items = _batch_submission_fixture()
    batch_identity = _batch_admission_identity(request, key="same-operation-key")
    capture_identity = _capture_admission_identity(key="same-operation-key")

    def batch():
        return store.reserve_batch(
            owner="alice",
            admission=batch_identity,
            request=request,
            items=items,
            limit=10,
        )

    def capture():
        return _reserve_capture_admission(store, admission=capture_identity)

    try:
        first, second = (batch, capture) if first_operation == "batch" else (capture, batch)
        first()
        with pytest.raises(CaptureAdmissionConflict):
            second()
        with store.session() as session:
            assert len(session.exec(select(CaptureAdmissionRecord)).all()) == 1
        if first_operation == "batch":
            changed = {**request, "urls": list(reversed(request["urls"]))}
            with pytest.raises(CaptureAdmissionConflict):
                store.reserve_batch(
                    owner="alice",
                    admission=_batch_admission_identity(changed, key="same-operation-key"),
                    request=changed,
                    items=list(reversed(items)),
                    limit=10,
                )
    finally:
        store.engine.dispose()


def test_batch_parent_reservation_serializes_across_store_instances(tmp_path):
    from threading import Barrier
    from app.store import BatchMemberRecord, BatchRunRecord

    first = _storage(tmp_path)
    second = Store(first.config)
    ready = Barrier(2)

    def reserve(store):
        ready.wait(timeout=10)
        return _reserve_test_batch(store, limit=1)[0]

    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            batch_ids = list(workers.map(reserve, [first, second]))
        assert batch_ids[0] == batch_ids[1]
        with first.session() as session:
            assert len(session.exec(select(BatchRunRecord)).all()) == 1
            assert len(session.exec(select(BatchMemberRecord)).all()) == 2
            assert len(session.exec(select(CaptureAdmissionRecord)).all()) == 1
    finally:
        first.engine.dispose()
        second.engine.dispose()


def test_batch_admission_and_initial_event_commit_or_rollback_together(tmp_path, monkeypatch):
    from app.auth import ResourceOwner
    from app.store import BatchMemberRecord

    store = _storage(tmp_path)
    batch_id, _, _, _ = _reserve_test_batch(store)
    original = store._append_event_in_session
    pending = store.pending_batch_members(limit=1)[0]
    job_id = pending["job_id"]

    def fail_event(session, *, job_id, owner, payload):
        original(session, job_id=job_id, owner=owner, payload=payload)
        member = session.get(BatchMemberRecord, (batch_id, 0))
        assert member is not None and member.admission_status == "admitted"
        assert session.get(RunRecord, job_id) is not None
        assert session.get(CaptureDispatch, job_id) is not None
        assert session.get(ResourceOwner, f"job:{job_id}") is not None
        raise RuntimeError("injected event commit failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_append_event_in_session", fail_event)
            with pytest.raises(RuntimeError, match="injected"):
                _admit_test_batch_member(store, batch_id)
        with store.session() as session:
            member = session.get(BatchMemberRecord, (batch_id, 0))
            assert member is not None and member.admission_status == "pending"
            assert session.get(RunRecord, job_id) is None
            assert session.get(CaptureDispatch, job_id) is None
            assert session.get(ResourceOwner, f"job:{job_id}") is None
        assert store.read_job_events(job_id, owner="alice") == []
        assert _admit_test_batch_member(store, batch_id) == (job_id, True)
        assert _admit_test_batch_member(store, batch_id) == (job_id, False)
        assert len(store.read_job_events(job_id, owner="alice")) == 1
    finally:
        store.engine.dispose()


def test_batch_parent_receipt_failure_rolls_back_frontier_and_grant(tmp_path):
    from sqlalchemy import event
    from app.auth import ResourceOwner
    from app.store import BatchMemberRecord, BatchRunRecord

    store = _storage(tmp_path)

    def fail_receipt(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO capture_admission_receipts"):
            raise RuntimeError("injected receipt failure")

    event.listen(store.engine, "before_cursor_execute", fail_receipt)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            _reserve_test_batch(store)
    finally:
        event.remove(store.engine, "before_cursor_execute", fail_receipt)
    try:
        with store.session() as session:
            assert session.exec(select(BatchRunRecord)).all() == []
            assert session.exec(select(BatchMemberRecord)).all() == []
            assert session.exec(select(CaptureAdmissionRecord)).all() == []
            assert session.exec(select(ResourceOwner)).all() == []
        _reserve_test_batch(store)
    finally:
        store.engine.dispose()


def test_batch_parent_capacity_releases_after_admission_and_ignores_revoked_parents(tmp_path):
    from app.auth import ResourceOwner

    store = _storage(tmp_path)
    first, _, _, _ = _reserve_test_batch(store, limit=1)
    blocked_request, blocked_items = _batch_submission_fixture()
    blocked = _batch_admission_identity(blocked_request, key="second")
    try:
        with pytest.raises(DispatchCapacityError):
            store.reserve_batch(
                owner="alice",
                admission=blocked,
                request=blocked_request,
                items=blocked_items,
                limit=1,
            )
        assert store.fetch_capture_admission(owner="alice", admission=blocked) is None
        _admit_test_batch_member(store, first, 0)
        _admit_test_batch_member(store, first, 1)
        second = store.reserve_batch(
            owner="alice", admission=blocked, request=blocked_request, items=blocked_items, limit=1
        )
        with store.session() as session:
            grant = session.get(ResourceOwner, f"batch:{second}")
            assert grant is not None
            session.delete(grant)
            session.commit()
        third, _, _, _ = _reserve_test_batch(store, key="third", limit=1)
        assert third != second
        assert {item["batch_id"] for item in store.pending_batch_members(limit=10)} == {third}
    finally:
        store.engine.dispose()


def test_batch_owner_scope_applies_to_parent_lists_candidates_and_admission(tmp_path):
    from app.auth import queued_owner

    store = _storage(tmp_path)
    ids = {owner: _reserve_test_batch(store, owner=owner)[0] for owner in (None, "alice", "bob")}
    try:
        for owner, batch_id in ids.items():
            listing, total = store.list_batches(owner=owner)
            assert total == 1 and [item["batch_id"] for item in listing] == [batch_id]
            assert store.fetch_batch(batch_id=batch_id, owner="unrelated") is None
        with queued_owner("alice"):
            assert store.fetch_batch(batch_id=ids["bob"], owner="bob") is None
            assert store.list_batches(owner="bob") == ([], 0)
            assert {item["owner"] for item in store.pending_batch_members(limit=10)} == {"alice"}
            with pytest.raises(CaptureAdmissionGone):
                _admit_test_batch_member(store, ids["bob"], owner="bob")
        assert len(store.pending_batch_members(limit=10)) == 6
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("child_state", ["QUEUED", "CAPTURING"])
def test_batch_cancellation_is_durable_and_fences_late_member_admission(tmp_path, child_state):
    store = _storage(tmp_path)
    batch_id, _, _, _ = _reserve_test_batch(store)
    job_id, _ = _admit_test_batch_member(store, batch_id)
    if child_state != "QUEUED":
        with store.session() as session:
            run = session.get(RunRecord, job_id)
            assert run is not None
            run.status = child_state
            session.add(run)
            session.commit()
    try:
        assert store.cancel_batch(batch_id=batch_id, owner="alice") == [job_id]
        assert store.dispatch_cancel_reason(job_id) == "cancelled with batch"
        snapshot = store.fetch_batch(batch_id=batch_id, owner="alice")
        assert snapshot is not None and snapshot["cancel_requested"]
        assert snapshot["pending"] == 0 and snapshot["items"][1]["admission_status"] == "cancelled"
        assert snapshot["state"] == ("cancelled" if child_state == "QUEUED" else "running")
        with pytest.raises(ValueError, match="cancelled"):
            _admit_test_batch_member(store, batch_id, 1)
        with store.session() as session:
            assert len(session.exec(select(RunRecord)).all()) == 1
            assert len(session.exec(select(CaptureDispatch)).all()) == 1
        events = store.read_job_events(job_id, owner="alice")
        if child_state == "CAPTURING":
            assert [entry["event"] for entry in events].count("cancellation_requested") == 1
            store.cancel_batch(batch_id=batch_id, owner="alice")
            assert store.read_job_events(job_id, owner="alice") == events
            with store.session() as session:
                run = session.get(RunRecord, job_id)
                assert run is not None
                run.status = "CANCELLED"
                session.add(run)
                session.commit()
        final = store.fetch_batch(batch_id=batch_id, owner="alice")
        assert final is not None and final["state"] == "cancelled" and final["cancelled"] == 2
    finally:
        store.engine.dispose()


def test_batch_cancel_event_failure_rolls_back_parent_members_and_child_intent(
    tmp_path, monkeypatch
):
    store = _storage(tmp_path)
    batch_id, _, _, _ = _reserve_test_batch(store)
    job_id, _ = _admit_test_batch_member(store, batch_id)
    before = store.fetch_batch(batch_id=batch_id, owner="alice")
    original = store._append_event_in_session

    def fail_event(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected cancellation event failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(store, "_append_event_in_session", fail_event)
            with pytest.raises(RuntimeError, match="injected"):
                store.cancel_batch(batch_id=batch_id, owner="alice")
        assert store.fetch_batch(batch_id=batch_id, owner="alice") == before
        assert store.dispatch_cancel_reason(job_id) is None
        assert len(store.read_job_events(job_id, owner="alice")) == 1
        assert store.cancel_batch(batch_id=batch_id, owner="alice") == [job_id]
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("damage", ["deleted", "revoked", "reassigned"])
def test_batch_missing_child_is_consumed_and_never_readmitted(tmp_path, damage):
    from app.auth import ResourceOwner

    store = _storage(tmp_path)
    batch_id, admission, request, _ = _reserve_test_batch(store, urls=["https://example.com/only"])
    job_id, _ = _admit_test_batch_member(store, batch_id)
    try:
        if damage == "deleted":
            assert store.delete_run(job_id)
        else:
            with store.session() as session:
                grant = session.get(ResourceOwner, f"job:{job_id}")
                assert grant is not None
                if damage == "revoked":
                    session.delete(grant)
                else:
                    grant.owner_key = "bob"
                    session.add(grant)
                session.commit()
        snapshot = store.fetch_batch(batch_id=batch_id, owner="alice")
        assert snapshot is not None and snapshot["state"] == "failed"
        assert snapshot["failed"] == snapshot["unavailable"] == 1
        assert snapshot["items"][0]["admission_status"] == "unavailable"
        assert snapshot["items"][0]["job_id"] == job_id
        assert store.pending_batch_members(limit=10) == []
        assert (
            store.reserve_batch(
                owner="alice", admission=admission, request=request, items=[], limit=0
            )
            == batch_id
        )
        with pytest.raises(CaptureAdmissionGone):
            _admit_test_batch_member(store, batch_id)
    finally:
        store.engine.dispose()


def test_batch_revoked_parent_receipt_is_gone_and_cannot_admit_children(tmp_path):
    from app.auth import ResourceOwner

    store = _storage(tmp_path)
    batch_id, admission, request, items = _reserve_test_batch(store)
    try:
        with store.session() as session:
            grant = session.get(ResourceOwner, f"batch:{batch_id}")
            assert grant is not None
            session.delete(grant)
            session.commit()
        assert store.fetch_batch(batch_id=batch_id, owner="alice") is None
        assert store.list_batches(owner="alice") == ([], 0)
        assert store.pending_batch_members(limit=10) == []
        with pytest.raises(CaptureAdmissionGone):
            store.reserve_batch(
                owner="alice", admission=admission, request=request, items=items, limit=1000
            )
        with pytest.raises(CaptureAdmissionGone):
            _admit_test_batch_member(store, batch_id)
        with pytest.raises(KeyError):
            store.cancel_batch(batch_id=batch_id, owner="alice")
        with store.session() as session:
            assert session.exec(select(RunRecord)).all() == []
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("damage", ["tags", "reuse_cache", "ordinal", "target"])
def test_batch_member_request_and_ordinal_are_bound_to_its_reserved_identity(tmp_path, damage):
    store = _storage(tmp_path)
    batch_id, _, _, _ = _reserve_test_batch(store)
    pending = store.pending_batch_members(limit=1)[0]
    request = deepcopy(pending["request"])
    original = deepcopy(request)
    ordinal, job_id = 0, pending["job_id"]
    if damage in {"tags", "reuse_cache"}:
        original[damage] = ["changed"] if damage == "tags" else True
    elif damage == "ordinal":
        ordinal = 1
    else:
        job_id = "different-target"
    try:
        with pytest.raises(ValueError, match="conflicts"):
            store.reserve_dispatch(
                job_id=job_id,
                owner="alice",
                request=request,
                cache_key="test-key",
                snapshot={"id": job_id, "url": request["url"], "state": "QUEUED"},
                limit=1000,
                batch_member=(batch_id, ordinal),
                batch_request=original,
            )
        with store.session() as session:
            assert session.exec(select(RunRecord)).all() == []
        pending_snapshot = store.fetch_batch(batch_id=batch_id, owner="alice")
        assert pending_snapshot is not None and pending_snapshot["pending"] == 2
        effective = {**request, "ocr_policy": "focr", "long_side_px": 1288}
        assert _admit_test_batch_member(store, batch_id, request_override=effective)[1]
    finally:
        store.engine.dispose()


def test_batch_failure_progress_and_terminal_totals_follow_owned_children(tmp_path):
    store = _storage(tmp_path)
    batch_id, _, _, _ = _reserve_test_batch(store)
    job_id, _ = _admit_test_batch_member(store, batch_id)
    try:
        store.fail_batch_member(
            batch_id=batch_id, ordinal=1, owner="alice", error="Invalid saved capture options"
        )
        store.fail_batch_member(
            batch_id=batch_id, ordinal=0, owner="alice", error="Must not replace admitted work"
        )
        running = store.fetch_batch(batch_id=batch_id, owner="alice")
        assert running is not None and running["state"] == "running" and running["failed"] == 1
        with store.session() as session:
            run = session.get(RunRecord, job_id)
            assert run is not None
            run.status, run.cache_hit = "DONE", True
            session.add(run)
            session.commit()
        done = store.fetch_batch(batch_id=batch_id, owner="alice")
        assert done is not None and done["state"] == "failed"
        assert done["failed"] == done["completed"] == done["cache_hits"] == done["admitted"] == 1
        assert done["pending"] == done["queued"] == done["cancelled"] == 0
        assert store.cancel_batch(batch_id=batch_id, owner="alice") == []
        assert store.fetch_batch(batch_id=batch_id, owner="alice") == done
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    "invalid", ["empty", "too_many", "oversized", "reordered", "incomplete_child"]
)
def test_batch_ledger_rejects_invalid_or_unbounded_requests_without_consuming_key(
    tmp_path, invalid
):
    from app.store import BATCH_REQUEST_MAX_BYTES, BatchRunRecord

    store = _storage(tmp_path)
    request, items = _batch_submission_fixture()
    admission = _batch_admission_identity(request)
    if invalid == "empty":
        request["urls"], items = [], []
    elif invalid == "too_many":
        request, items = _batch_submission_fixture(["https://example.com/repeated"] * 201)
    elif invalid == "oversized":
        request["tags"] = ["x" * BATCH_REQUEST_MAX_BYTES]
    elif invalid == "reordered":
        items.reverse()
    else:
        items[0]["request"].pop("reuse_cache")
    try:
        with pytest.raises(ValueError):
            store.reserve_batch(
                owner="alice", admission=admission, request=request, items=items, limit=1000
            )
        assert store.fetch_capture_admission(owner="alice", admission=admission) is None
        with store.session() as session:
            assert session.exec(select(BatchRunRecord)).all() == []
    finally:
        store.engine.dispose()


def test_batch_receipt_refuses_a_changed_parent_request(tmp_path):
    from app.store import BatchRunRecord

    store = _storage(tmp_path)
    batch_id, admission, request, items = _reserve_test_batch(store)
    try:
        with store.session() as session:
            parent = session.get(BatchRunRecord, batch_id)
            assert parent is not None
            parent.request = {**parent.request, "reuse_cache": True}
            session.add(parent)
            session.commit()
        with pytest.raises(CaptureAdmissionGone):
            store.fetch_capture_admission(owner="alice", admission=admission)
        with pytest.raises(CaptureAdmissionGone):
            store.reserve_batch(
                owner="alice", admission=admission, request=request, items=items, limit=1000
            )
    finally:
        store.engine.dispose()


@pytest.mark.parametrize(
    "field,value", [("tags", ["changed"]), ("reuse_cache", True), ("viewport_width", 42)]
)
def test_batch_dispatch_rejects_effective_options_drift(tmp_path, field, value):
    store = _storage(tmp_path)
    batch_id, _, _, _ = _reserve_test_batch(store)
    original = store.pending_batch_members(limit=1)[0]["request"]
    try:
        with pytest.raises(ValueError, match="conflicts"):
            _admit_test_batch_member(store, batch_id, request_override={**original, field: value})
        with store.session() as session:
            assert session.exec(select(RunRecord)).all() == []
    finally:
        store.engine.dispose()


def test_batch_cancellation_scan_survives_restart_and_rechecks_live_ownership(tmp_path):
    from app.auth import ResourceOwner, queued_owner

    store = _storage(tmp_path)
    batch_id, _, _, _ = _reserve_test_batch(store)
    children = [
        _admit_test_batch_member(store, batch_id, index, backend="redis")[0] for index in range(2)
    ]
    anonymous, _, _, _ = _reserve_test_batch(
        store, owner=None, urls=["https://example.com/anonymous"]
    )
    anonymous_job, _ = _admit_test_batch_member(store, anonymous, owner=None, backend="local")
    with store.session() as session:
        for job_id in [*children, anonymous_job]:
            run = session.get(RunRecord, job_id)
            assert run is not None
            run.status = "CAPTURING"
            session.add(run)
        session.commit()
    assert store.pending_batch_cancellations() == []
    store.cancel_batch(batch_id=batch_id, owner="alice")
    store.cancel_batch(batch_id=anonymous, owner=None)
    store.engine.dispose()
    reopened = Store(store.config)
    expected = [{"job_id": job_id, "owner": "alice"} for job_id in children]
    expected.append({"job_id": anonymous_job, "owner": None})
    try:
        assert reopened.pending_batch_cancellations() == expected
        assert reopened.pending_batch_cancellations(limit=1, offset=1) == expected[1:2]
        with queued_owner("alice"):
            assert reopened.pending_batch_cancellations() == expected[:2]
        with reopened.session() as session:
            dispatch = session.get(CaptureDispatch, children[0])
            assert dispatch is not None
            dispatch.cancel_reason = None
            session.add(dispatch)
            session.commit()
        assert reopened.pending_batch_cancellations() == expected[1:]
        with reopened.session() as session:
            grant = session.get(ResourceOwner, f"job:{children[1]}")
            assert grant is not None
            session.delete(grant)
            session.commit()
        assert reopened.pending_batch_cancellations() == expected[2:]
        with reopened.session() as session:
            session.add(ResourceOwner(resource=f"batch:{anonymous}", owner_key="different-owner"))
            session.commit()
        assert reopened.pending_batch_cancellations() == []
        with reopened.session() as session:
            grant = session.get(ResourceOwner, f"batch:{anonymous}")
            assert grant is not None
            session.delete(grant)
            run = session.get(RunRecord, anonymous_job)
            assert run is not None
            run.status = "CANCELLED"
            session.add(run)
            session.commit()
        assert reopened.pending_batch_cancellations() == []
        with pytest.raises(ValueError):
            reopened.pending_batch_cancellations(limit=0)
        with pytest.raises(ValueError):
            reopened.pending_batch_cancellations(offset=-1)
    finally:
        reopened.engine.dispose()
