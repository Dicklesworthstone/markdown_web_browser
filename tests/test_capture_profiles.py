"""Private browser state admission, cross-process publication, and cache identity."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
import json
from pathlib import Path
import stat
import sys
from threading import Event
from typing import Any, cast

import pytest

from app.auth import queued_owner
import app.capture as capture
from app.capture import CaptureConfig, bind_profile_snapshot
import app.jobs as jobs
from app.profiles import (
    MAX_PROFILE_STATE_BYTES,
    ProfileError,
    import_profile,
    list_profiles,
    profile_metadata,
    profile_state_path,
    publish_profile,
    read_profile,
)
from app.schemas import JobCreateRequest
from app.store import StorageConfig, Store


def _state(token: str = "private-session-token") -> dict:
    return {
        "cookies": [{
            "name": "session", "value": token, "domain": ".example.com", "path": "/",
            "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax",
            "partitionKey": "https://example.com", "_crHasCrossSiteAncestor": False,
        }],
        "origins": [{
            "origin": "https://example.com",
            "localStorage": [{"name": "session", "value": token}],
            "indexedDB": [{
                "name": "firebaseLocalStorageDb", "version": 1,
                "stores": [{
                    "name": "firebaseLocalStorage", "autoIncrement": False, "keyPath": "id",
                    "records": [{"value": {"id": "login", "token": token}}],
                    "indexes": [{"name": "id", "keyPath": "id", "unique": True, "multiEntry": False}],
                }],
            }],
            "opfs": [],
        }],
        "credentials": [],
    }


def test_profile_import_lists_only_metadata_and_isolates_owners(tmp_path):
    with queued_owner("owner:alice"):
        first = import_profile(tmp_path, "work", _state(), expected_revision=None)
        path = profile_state_path(tmp_path, "work")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert list_profiles(tmp_path) == [first]
        assert profile_metadata(tmp_path, "work") == first
        assert set(asdict(first)) == {"id", "revision", "updated_at", "cookie_count", "origin_count"}
        assert (first.cookie_count, first.origin_count) == (1, 1)
        snapshot = read_profile(tmp_path, "work")
        assert snapshot.storage_state == _state()
        assert "private-session-token" not in repr(snapshot) + json.dumps(asdict(first))
        mutable = snapshot.storage_state
        assert mutable is not None
        mutable["cookies"][0]["value"] = "tampered"
        assert snapshot.storage_state == _state()

    with queued_owner("owner:bob"):
        assert list_profiles(tmp_path) == []
        assert read_profile(tmp_path, "work").revision is None
        with pytest.raises(ProfileError) as missing:
            profile_metadata(tmp_path, "work")
        assert missing.value.code == "not_found"
        second = import_profile(tmp_path, "work", _state("bob-secret"), expected_revision=None)
        assert second.revision != first.revision
        assert list_profiles(tmp_path) == [second]
    assert profile_metadata(tmp_path, "work", owner="owner:alice") == first


def test_profile_replacement_is_atomic_and_compare_and_swap(tmp_path, monkeypatch):
    import app.profiles as profiles

    first = import_profile(tmp_path, "work", _state("first"), expected_revision=None)
    snapshot = read_profile(tmp_path, "work")
    path = profile_state_path(tmp_path, "work")
    lock_inode = (path.parent / ".profile.lock").stat().st_ino
    with pytest.raises(ProfileError) as conflict:
        import_profile(tmp_path, "work", _state("wrong-create"), expected_revision=None)
    assert conflict.value.code == "conflict"

    original_replace = profiles.os.replace
    observed = []

    def inspect_replace(source, destination):
        assert Path(destination) == path
        assert json.loads(path.read_bytes()) == _state("first")
        assert stat.S_IMODE(Path(source).stat().st_mode) == 0o600
        assert json.loads(Path(source).read_bytes()) == _state("imported")
        observed.append(True)
        original_replace(source, destination)

    monkeypatch.setattr(profiles.os, "replace", inspect_replace)
    second = import_profile(tmp_path, "work", _state("imported"), expected_revision=first.revision)
    monkeypatch.setattr(profiles.os, "replace", original_replace)
    assert observed == [True]
    assert second.revision != first.revision
    assert (path.parent / ".profile.lock").stat().st_ino == lock_inode
    assert publish_profile(tmp_path, snapshot, _state("late-capture")) is False
    assert read_profile(tmp_path, "work").storage_state == _state("imported")

    def interrupted_replace(*args):
        raise OSError("private-session-token must not appear in the error")

    monkeypatch.setattr(profiles.os, "replace", interrupted_replace)
    with pytest.raises(ProfileError) as failed:
        import_profile(tmp_path, "work", _state("unfinished"), expected_revision=second.revision)
    assert failed.value.code == "unavailable"
    assert "private-session-token" not in str(failed.value)
    assert read_profile(tmp_path, "work").storage_state == _state("imported")
    assert list_profiles(tmp_path) == [second]


@pytest.mark.parametrize("kind", [
    "unknown", "cookie", "origin", "nonfinite", "indexeddb", "passkey", "opfs", "large", "deep",
])
def test_profile_validation_rejects_invalid_or_excessive_state_without_echoing_values(tmp_path, kind):
    state = _state("private-invalid-token")
    if kind == "unknown":
        state["private-invalid-token"] = "not a Playwright field"
    elif kind == "cookie":
        state["cookies"][0]["secure"] = "private-invalid-token"
    elif kind == "origin":
        state["origins"][0]["origin"] = "https://user:private-invalid-token@example.com"
    elif kind == "nonfinite":
        state["cookies"][0]["expires"] = float("nan")
    elif kind == "indexeddb":
        state["origins"][0]["indexedDB"][0]["stores"][0]["records"][0]["valueEncoded"] = {}
    elif kind == "passkey":
        state["credentials"] = [{"privateKey": "private-invalid-token"}]
    elif kind == "opfs":
        state["origins"][0]["opfs"] = [{"path": "private-invalid-token", "type": "file"}]
    elif kind == "large":
        state["cookies"][0]["value"] = "x" * MAX_PROFILE_STATE_BYTES
    elif kind == "deep":
        value: Any = "private-invalid-token"
        for _ in range(40):
            value = [value]
        state["origins"][0]["indexedDB"][0]["stores"][0]["records"][0]["value"] = value
    with pytest.raises(ProfileError) as rejected:
        import_profile(tmp_path, "work", state, expected_revision=None)
    assert rejected.value.code == ("too_large" if kind in {"large", "deep"} else "invalid_state")
    assert "private-invalid-token" not in str(rejected.value)
    assert list_profiles(tmp_path) == []


def test_profile_reads_are_bounded_and_do_not_ignore_corrupt_state(tmp_path):
    path = profile_state_path(tmp_path, "work")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x" * (MAX_PROFILE_STATE_BYTES + 1))
    with pytest.raises(ProfileError) as excessive:
        read_profile(tmp_path, "work")
    assert excessive.value.code == "too_large"
    path.write_text('{"cookies": "private-broken-token"}')
    settings = replace(jobs.global_settings, storage=replace(jobs.global_settings.storage, profiles_root=tmp_path))
    with pytest.raises(ProfileError) as corrupt:
        jobs._build_cache_seed(config=CaptureConfig(url="https://example.com", profile_id="work"), settings=settings)
    assert corrupt.value.code == "invalid_state"
    assert "private-broken-token" not in str(corrupt.value)


async def test_two_processes_cannot_replace_the_same_profile_revision(tmp_path):
    first = import_profile(tmp_path, "work", _state("first"), expected_revision=None)
    child_code = (
        "import json,sys\n"
        "from pathlib import Path\n"
        "import app.profiles as profiles\n"
        "from app.profiles import import_profile, ProfileError\n"
        "original_read=profiles._read\n"
        "first_read=[True]\n"
        "def paused_read(*args):\n"
        "    result=original_read(*args)\n"
        "    if first_read[0]:\n"
        "        first_read[0]=False\n"
        "        print('read', flush=True)\n"
        "        sys.stdin.readline()\n"
        "    return result\n"
        "profiles._read=paused_read\n"
        "print('ready', flush=True)\n"
        "state=json.loads(sys.stdin.readline())\n"
        "try:\n"
        "    result=import_profile(Path(sys.argv[1]), 'work', state, expected_revision=sys.argv[2])\n"
        "    print(json.dumps({'code':'saved','revision':result.revision}), flush=True)\n"
        "except ProfileError as exc:\n"
        "    print(json.dumps({'code':exc.code}), flush=True)\n"
    )
    children = []
    try:
        for _ in range(2):
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", child_code, str(tmp_path), first.revision,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=Path(__file__).resolve().parents[1],
            )
            children.append(child)
            assert child.stdout is not None
            assert await asyncio.wait_for(child.stdout.readline(), 30) == b"ready\n"
        for index, child in enumerate(children):
            assert child.stdin is not None
            child.stdin.write((json.dumps(_state(f"process-{index}")) + "\n").encode())
            await child.stdin.drain()
            if index == 0:
                assert child.stdout is not None
                assert await asyncio.wait_for(child.stdout.readline(), 10) == b"read\n"
        # The first writer is paused between comparison and publication. The
        # second process must not read a revision until that writer releases.
        assert children[1].stdout is not None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(children[1].stdout.readline(), 0.2)
        outcomes = []
        for index, child in enumerate(children):
            if index == 1:
                assert child.stdout is not None
                assert await asyncio.wait_for(child.stdout.readline(), 10) == b"read\n"
            assert child.stdin is not None
            child.stdin.write(b"release\n")
            await child.stdin.drain()
            stdout, stderr = await asyncio.wait_for(child.communicate(), 30)
            assert child.returncode == 0, stderr.decode()
            outcomes.append(json.loads(stdout))
        assert sorted(outcome["code"] for outcome in outcomes) == ["conflict", "saved"]
        winner = next(outcome for outcome in outcomes if outcome["code"] == "saved")
        assert profile_metadata(tmp_path, "work").revision == winner["revision"]
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
            await child.wait()


async def test_context_uses_admitted_snapshot_and_late_save_preserves_new_import(tmp_path):
    first = import_profile(tmp_path, "work", _state("admitted-token"), expected_revision=None)
    config = CaptureConfig(url="https://example.com", profile_id="work")
    bind_profile_snapshot(config, tmp_path)
    imported = import_profile(tmp_path, "work", _state("new-import-token"), expected_revision=first.revision)
    seen = {}

    class Context:
        async def storage_state(self, **kwargs):
            seen["save_options"] = kwargs
            return _state("rotated-capture-token")

    class Browser:
        version = "155.0.8059.39"

        async def new_context(self, **kwargs):
            seen["context_options"] = kwargs
            return Context()

    context, path = await capture._build_context(cast(Any, Browser()), config, profiles_root=tmp_path)
    assert seen["context_options"]["storage_state"] == _state("admitted-token")
    assert path == profile_state_path(tmp_path, "work")
    assert await capture._save_profile_context(context, config, tmp_path) == "conflict"
    assert seen["save_options"] == {"indexed_db": True}
    assert profile_metadata(tmp_path, "work") == imported
    assert "admitted-token" not in repr(config)


async def test_profile_context_failures_are_redacted(tmp_path, caplog):
    import_profile(tmp_path, "work", _state(), expected_revision=None)
    config = CaptureConfig(url="https://example.com", profile_id="work")

    class Browser:
        version = "155.0.8059.39"

        async def new_context(self, **kwargs):
            raise RuntimeError("browser rejected private-session-token")

    with pytest.raises(ProfileError) as error:
        await capture._build_context(cast(Any, Browser()), config, profiles_root=tmp_path)
    assert "private-session-token" not in str(error.value)

    class Context:
        async def storage_state(self, **kwargs):
            raise RuntimeError("browser exported private-session-token")

    assert await capture._save_profile_context(cast(Any, Context()), config, tmp_path) == "unavailable"
    assert "private-session-token" not in caplog.text


async def test_cancelled_profile_publication_drains_before_returning(tmp_path, monkeypatch):
    import_profile(tmp_path, "work", _state(), expected_revision=None)
    config = CaptureConfig(url="https://example.com", profile_id="work")
    bind_profile_snapshot(config, tmp_path)
    started, release = Event(), Event()
    real_publish = capture.publish_profile

    def paused_publish(*args):
        started.set()
        assert release.wait(10)
        return real_publish(*args)

    class Context:
        async def storage_state(self, **kwargs):
            return _state("refreshed")

    monkeypatch.setattr(capture, "publish_profile", paused_publish)
    task = asyncio.create_task(capture._save_profile_context(cast(Any, Context()), config, tmp_path))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert read_profile(tmp_path, "work").storage_state == _state("refreshed")


async def test_job_admission_keeps_private_revision_and_durable_request_has_no_credentials(tmp_path, monkeypatch):
    from tests.test_job_manager import _fake_runner

    root = tmp_path / "profiles"
    settings = replace(jobs.global_settings, storage=replace(jobs.global_settings.storage, profiles_root=root))
    monkeypatch.setattr(jobs, "global_settings", settings)
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    admitted, proceed = asyncio.Event(), asyncio.Event()
    observed = {}

    async def runner(**kwargs):
        config = kwargs["config"]
        observed["config"] = config
        admitted.set()
        await proceed.wait()
        assert config.profile_snapshot.storage_state == _state("admitted-secret")
        return await _fake_runner(**kwargs)

    manager = jobs.JobManager(store=storage, runner=runner)
    with queued_owner("owner:alice"):
        try:
            first = import_profile(root, "work", _state("admitted-secret"), expected_revision=None)
            request = JobCreateRequest(url="https://example.com/private", profile_id="work", reuse_cache=False)
            created = await manager.create_job(request)
            await asyncio.wait_for(admitted.wait(), 5)
            config = observed["config"]
            assert config.profile_snapshot.revision == first.revision
            imported = import_profile(root, "work", _state("newer-secret"), expected_revision=first.revision)
            saved = storage.fetch_dispatch(job_id=created["id"], owner="owner:alice")
            assert saved is not None
            assert saved[0]["profile_id"] == "work"
            assert "admitted-secret" not in json.dumps(saved[0]) + json.dumps(created)
            assert jobs._build_cache_seed(config=config, settings=settings) == config.cache_seed
            assert jobs._build_cache_seed(
                config=CaptureConfig(url=request.url, profile_id="work"), settings=settings
            ) != config.cache_seed
            proceed.set()
            await manager._tasks[created["id"]]
            assert profile_metadata(root, "work") == imported
            events = storage.read_job_events(job_id=created["id"], owner="owner:alice")
            assert "admitted-secret" not in json.dumps(events)
        finally:
            proceed.set()
            await manager.shutdown()
            await storage.aclose()


async def test_final_cache_seed_keeps_input_revision_and_observed_browser_build(tmp_path, monkeypatch):
    from tests.test_job_manager import _fake_runner

    root = tmp_path / "profiles"
    settings = replace(jobs.global_settings, storage=replace(jobs.global_settings.storage, profiles_root=root))
    monkeypatch.setattr(jobs, "global_settings", settings)
    storage = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    storage.allocate_run(job_id="capture", url="https://example.com", started_at=jobs.datetime.now())
    first = import_profile(root, "work", _state("input-secret"), expected_revision=None)
    config = CaptureConfig(url="https://example.com", profile_id="work")
    bind_profile_snapshot(config, root)
    input_seed = jobs._build_cache_seed(config=config, settings=settings)

    async def captured(bound):
        assert bound.profile_snapshot.revision == first.revision
        import_profile(root, "work", _state("rotated-secret"), expected_revision=first.revision)
        result, _ = await _fake_runner(job_id="capture", url=bound.url, store=storage, config=bound)
        result.manifest.cft_version = "chrome-155.0.8059.39"
        result.manifest.profile_state_sha256 = bound.profile_snapshot.revision
        return result

    async def ocr(**kwargs):
        return "# Captured page", 1, 1, []

    monkeypatch.setattr(jobs, "capture_tiles", captured)
    monkeypatch.setattr(jobs, "_run_ocr_pipeline", ocr)
    monkeypatch.setattr(jobs, "_persist_capture_artifacts", lambda **kwargs: [])
    try:
        result, _ = await jobs.execute_capture_job(job_id="capture", url=config.url, store=storage, config=config)
        observed_settings = replace(settings, browser=replace(settings.browser, cft_version=result.manifest.cft_version))
        assert result.manifest.cache_seed != input_seed
        assert result.manifest.cache_seed == jobs._build_cache_seed(config=config, settings=observed_settings)
        assert result.manifest.cache_seed != jobs._build_cache_seed(
            config=CaptureConfig(url=config.url, profile_id="work"), settings=observed_settings
        )
        assert result.manifest.profile_state_sha256 == first.revision
        serialized = json.dumps(asdict(result.manifest))
        assert "input-secret" not in serialized and "rotated-secret" not in serialized
    finally:
        await storage.aclose()
