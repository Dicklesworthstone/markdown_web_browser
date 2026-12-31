"""Shared execution capacity, without spending Arq attempts while waiting.

The Redis cases use real named queues and controlled worker functions. They
verify admission/lifecycle behavior, not browser rendering or OCR quality.
"""

import asyncio
from dataclasses import replace
from pathlib import Path
import sys
from threading import Event, Lock

from arq import Retry
from arq.constants import in_progress_key_prefix, retry_key_prefix
from arq.jobs import JobStatus
from arq.worker import func
import pytest

from app.queue import (
    JobPriority,
    QueueConfig,
    SharedCaptureWorker,
    capture_writer_lock,
    create_arq_worker,
    process_capture_job,
    run_arq_workers,
    worker_startup,
)
from app.worker_capacity import (
    CapacityConfigurationError,
    SharedResourceCapacity,
    async_capacity_slot,
)
from tests.test_worker_queue import redis_queue as redis_queue


@pytest.mark.parametrize("resource", ["capture", "browser", "ocr", "ocr-local"])
def test_slots_are_shared_and_live_worker_limits_must_agree(tmp_path, resource):
    database = tmp_path / "runs.db"
    first = SharedResourceCapacity(database, 2, resource=resource)
    second = SharedResourceCapacity(database, 2, resource=resource)
    incompatible = SharedResourceCapacity(database, 1, resource=resource)
    first_slot = first.try_acquire()
    second_slot = second.try_acquire()
    assert first_slot is not None and second_slot is not None
    try:
        assert first.try_acquire() is None
        assert second.try_acquire() is None
        with pytest.raises(CapacityConfigurationError, match=f"same {resource} limit"):
            incompatible.try_acquire()
        first_slot.close()
        replacement = second.try_acquire()
        assert replacement is not None
        replacement.close()
        # An idle but live worker still fixes the deployment's shared budget.
        second_slot.close()
        with pytest.raises(CapacityConfigurationError, match=f"same {resource} limit"):
            incompatible.try_acquire()
        first.close()
        second.close()
        changed = incompatible.try_acquire()
        assert changed is not None
        with pytest.raises(RuntimeError, match="active jobs"):
            incompatible.close()
        changed.close()
    finally:
        first_slot.close()
        second_slot.close()
        first.close()
        second.close()
        incompatible.close()


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_capacity_is_refused(tmp_path, limit):
    with pytest.raises(ValueError, match="positive integer"):
        SharedResourceCapacity(tmp_path / "runs.db", limit)


@pytest.mark.parametrize("resource", ["capture", "browser", "ocr", "ocr-local"])
async def test_process_death_releases_slots_without_a_lease_timeout(tmp_path, resource):
    database = tmp_path / "runs.db"
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from app.worker_capacity import SharedResourceCapacity\n"
        "from pathlib import Path\n"
        "import sys\n"
        "capacity = SharedResourceCapacity(Path(sys.argv[1]), 2, resource=sys.argv[2])\n"
        "first = capacity.try_acquire()\n"
        "second = capacity.try_acquire()\n"
        "assert first is not None and second is not None\n"
        "print('ready', flush=True)\n"
        "sys.stdin.read()\n",
        str(database),
        resource,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        cwd=Path(__file__).resolve().parents[1],
    )
    capacity = SharedResourceCapacity(database, 2, resource=resource)
    leases = []
    try:
        assert child.stdout is not None
        assert await asyncio.wait_for(child.stdout.readline(), 30) == b"ready\n"
        assert capacity.try_acquire() is None
        slot_path = capacity.directory / "slot-0.lock"
        inode = slot_path.stat().st_ino
        child.kill()
        await asyncio.wait_for(child.wait(), 5)
        for _ in range(2):
            lease = capacity.try_acquire()
            assert lease is not None
            leases.append(lease)
        assert capacity.try_acquire() is None
        assert slot_path.stat().st_ino == inode
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        for lease in leases:
            lease.close()
        capacity.close()


def test_ocr_and_capture_budgets_are_independent_and_follow_database_identity(tmp_path):
    database = tmp_path / "runs.db"
    capture = SharedResourceCapacity(database, 1)
    ocr = SharedResourceCapacity(database, 2, resource="ocr")
    same_database = SharedResourceCapacity(tmp_path / "." / "runs.db", 2, resource="ocr")
    other_database = SharedResourceCapacity(tmp_path / "other.db", 1, resource="ocr")
    leases = []
    try:
        for capacity in (capture, ocr, same_database, other_database):
            lease = capacity.try_acquire()
            assert lease is not None
            leases.append(lease)
        assert capture.try_acquire() is None
        assert ocr.try_acquire() is None and same_database.try_acquire() is None
        assert other_database.try_acquire() is None
        assert capture.directory != ocr.directory
        assert ocr.directory == same_database.directory
        assert ocr.directory != other_database.directory
    finally:
        for lease in leases:
            lease.close()
        for capacity in (capture, ocr, same_database, other_database):
            capacity.close()


@pytest.mark.parametrize("resource", ["../ocr", "", "gpu"])
def test_resource_names_cannot_create_arbitrary_capacity_directories(tmp_path, resource):
    with pytest.raises(ValueError, match="resource must be"):
        SharedResourceCapacity(tmp_path / "runs.db", 1, resource=resource)


@pytest.fixture
def browser_capture_controls(tmp_path, monkeypatch):
    """Exercise the real capture lifetime with controllable browser boundaries."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import app.capture as capture_module
    from app.capture import SweepStats
    from app.settings import get_settings

    base = get_settings()
    settings = replace(
        base,
        browser=replace(base.browser, max_concurrent_browsers=1),
        storage=replace(base.storage, db_path=tmp_path / "configured.db"),
    )
    control = SimpleNamespace(
        settings=settings,
        entered=asyncio.Queue(),
        closing=asyncio.Queue(),
        finish=asyncio.Event(),
        release_close=asyncio.Event(),
        browsers=[],
        active=0,
        peak=0,
        drivers=0,
        failure=None,
    )
    control.release_close.set()

    @asynccontextmanager
    async def playwright():
        control.drivers += 1
        try:
            yield object()
        finally:
            control.drivers -= 1

    class Browser:
        version = "130.0.6723.69"

        def __init__(self):
            self.closed = False

        async def close(self):
            control.closing.put_nowait(self)
            await control.release_close.wait()
            if not self.closed:
                self.closed = True
                control.active -= 1

    class Context:
        def __init__(self, browser):
            self.browser = browser
            self.closed = False

        async def close(self):
            self.closed = True

    async def launch(*args, **kwargs):
        browser = Browser()
        control.browsers.append(browser)
        control.active += 1
        control.peak = max(control.peak, control.active)
        return browser, "chromium", "cdp"

    async def context(browser, *args, **kwargs):
        return Context(browser), None

    async def sweep(context, *args, **kwargs):
        control.entered.put_nowait(context.browser)
        await control.finish.wait()
        if control.failure is not None:
            raise control.failure
        return [], SweepStats(1, 600, 0, 0, 0, 0.0), "fixture", {}, [], b"fixture", [], []

    monkeypatch.setattr(capture_module, "get_settings", lambda: settings)
    monkeypatch.setattr(capture_module, "async_playwright", playwright)
    monkeypatch.setattr(capture_module, "_launch_browser", launch)
    monkeypatch.setattr(capture_module, "_build_context", context)
    monkeypatch.setattr(capture_module, "_perform_viewport_sweeps", sweep)
    return control


async def test_local_capture_budget_is_shared_and_waiters_do_not_start_browsers(
    tmp_path, browser_capture_controls
):
    from app.capture import CaptureConfig, capture_tiles

    control = browser_capture_controls
    database = tmp_path / "actual-store.db"
    worker_capacity = SharedResourceCapacity(database, 1)
    browser_capacity = SharedResourceCapacity(database, 1, resource="browser")
    worker_slot = worker_capacity.try_acquire()
    assert worker_slot is not None
    config = CaptureConfig(url="https://example.com/capacity", capacity_db_path=database)
    first = asyncio.create_task(capture_tiles(config))
    tasks = [first]
    try:
        await asyncio.wait_for(control.entered.get(), 5)
        assert browser_capacity.try_acquire() is None
        # The separate worker slot is already occupied, as it is in an
        # admitted Arq job; browser admission must not acquire it again.
        tasks.extend(asyncio.create_task(capture_tiles(config)) for _ in range(4))
        await asyncio.sleep(0.1)
        assert control.entered.empty() and len(control.browsers) == 1
        tasks[1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tasks[1], 3)
        assert len(control.browsers) == 1 and control.active == 1
        control.finish.set()
        results = await asyncio.wait_for(asyncio.gather(first, *tasks[2:]), 5)
        assert control.peak == 1 and control.active == 0 and control.drivers == 0
        assert len(control.browsers) == 4
        assert all(result.manifest.browser_max_concurrency == 1 for result in results)
        waits = [result.manifest.browser_capacity_wait_ms for result in results]
        assert all(wait is not None and wait >= 0 for wait in waits)
        assert any(wait is not None and wait >= 50 for wait in waits[1:])
        replacement = browser_capacity.try_acquire()
        assert replacement is not None
        replacement.close()
    finally:
        control.finish.set()
        control.release_close.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        worker_slot.close()
        worker_capacity.close()
        browser_capacity.close()


async def test_repeated_capture_cancellation_keeps_browser_slot_until_driver_cleanup(
    browser_capture_controls,
):
    from app.capture import CaptureConfig, capture_tiles

    control = browser_capture_controls
    capacity = SharedResourceCapacity(control.settings.storage.db_path, 1, resource="browser")
    config = CaptureConfig(url="https://example.com/drain")
    control.release_close.clear()
    capture = asyncio.create_task(capture_tiles(config))
    try:
        browser = await asyncio.wait_for(control.entered.get(), 5)
        capture.cancel()
        assert await asyncio.wait_for(control.closing.get(), 5) is browser
        capture.cancel()
        capture.cancel()
        await asyncio.sleep(0)
        assert not capture.done() and not browser.closed
        assert control.drivers == 1 and capacity.try_acquire() is None
        control.release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(capture, 5)
        assert browser.closed and control.drivers == 0 and control.active == 0
        lease = capacity.try_acquire()
        assert lease is not None
        lease.close()
    finally:
        control.finish.set()
        control.release_close.set()
        capture.cancel()
        await asyncio.gather(capture, return_exceptions=True)
        capacity.close()


@pytest.mark.parametrize("finished", [True, False])
async def test_browser_that_never_closes_neither_costs_the_result_nor_keeps_the_slot(
    browser_capture_controls,
    monkeypatch,
    finished,
):
    from app import capture as capture_module

    control = browser_capture_controls
    capacity = SharedResourceCapacity(control.settings.storage.db_path, 1, resource="browser")
    monkeypatch.setattr(capture_module, "_CLOSE_LIMIT_S", 0.1)
    monkeypatch.setattr(capture_module, "_STAGE_LIMIT_S", 0.5)
    control.release_close.clear()
    if finished:
        control.finish.set()
    try:
        capture = capture_module.capture_tiles(
            capture_module.CaptureConfig(url="https://example.com/stuck")
        )
        if finished:
            assert (await asyncio.wait_for(capture, 5)).dom_snapshot == b"fixture"
        else:
            with pytest.raises(capture_module.CaptureStalledError, match="while it was starting"):
                await asyncio.wait_for(capture, 5)
        assert control.drivers == 0
        lease = capacity.try_acquire()
        assert lease is not None
        lease.close()
    finally:
        control.finish.set()
        control.release_close.set()
        capacity.close()


async def test_browser_limit_conflict_refuses_before_playwright_and_failure_releases_slot(
    browser_capture_controls,
):
    from app.capture import CaptureConfig, capture_tiles

    control = browser_capture_controls
    database = control.settings.storage.db_path
    incompatible = SharedResourceCapacity(database, 2, resource="browser")
    holder = incompatible.try_acquire()
    assert holder is not None
    config = CaptureConfig(url="https://example.com/limit-conflict")
    try:
        with pytest.raises(CapacityConfigurationError, match="MAX_CONCURRENT_BROWSERS"):
            await capture_tiles(config)
        assert not control.browsers and control.drivers == 0
    finally:
        holder.close()
        incompatible.close()

    control.failure = OSError("controlled capture failure")
    control.finish.set()
    with pytest.raises(OSError, match="controlled capture failure"):
        await capture_tiles(config)
    assert control.active == 0 and control.drivers == 0
    capacity = SharedResourceCapacity(database, 1, resource="browser")
    try:
        lease = capacity.try_acquire()
        assert lease is not None
        lease.close()
    finally:
        capacity.close()


@pytest.mark.parametrize("occupied", [False, True])
async def test_ocr_admission_cancellation_drains_the_executor(tmp_path, monkeypatch, occupied):
    database = tmp_path / "runs.db"
    holder = SharedResourceCapacity(database, 1, resource="ocr")
    held = holder.try_acquire() if occupied else None
    capacity = SharedResourceCapacity(database, 1, resource="ocr")
    entered, release = Event(), Event()
    original = capacity.try_acquire
    executed = False

    def delayed_acquire():
        lease = original()
        entered.set()
        assert release.wait(5), "OCR acquisition barrier was not released"
        return lease

    monkeypatch.setattr(capacity, "try_acquire", delayed_acquire)

    async def submit():
        nonlocal executed
        async with async_capacity_slot(capacity):
            executed = True

    waiting = asyncio.create_task(submit())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        waiting.cancel()
        await asyncio.sleep(0)
        waiting.cancel()
        await asyncio.sleep(0)
        assert not waiting.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiting, 5)
        assert not executed
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        capacity.close()
        if held is not None:
            held.close()
        holder.close()
    # A different ceiling also proves the cancelled participant's live
    # registration was closed, not merely its active request descriptor.
    replacement = SharedResourceCapacity(database, 2, resource="ocr")
    lease = replacement.try_acquire()
    assert lease is not None
    lease.close()
    replacement.close()


async def test_waiting_ocr_capacity_is_cancellable_without_provider_work(tmp_path):
    capacity = SharedResourceCapacity(tmp_path / "runs.db", 1, resource="ocr")
    held = capacity.try_acquire()
    assert held is not None
    entered = asyncio.Event()

    async def submit():
        async with async_capacity_slot(capacity, poll_interval=0.01):
            entered.set()

    waiting = asyncio.create_task(submit())
    try:
        await asyncio.sleep(0.04)
        assert not entered.is_set()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiting, 2)
        held.close()
        await asyncio.wait_for(submit(), 2)
        assert entered.is_set()
    finally:
        held.close()
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        capacity.close()


async def test_slots_go_out_in_the_order_of_asking(tmp_path, monkeypatch):
    database = tmp_path / "runs.db"
    holder = SharedResourceCapacity(database, 2, resource="browser")
    held = [holder.try_acquire(), holder.try_acquire()]
    # Every capture brings an object of its own.
    capacities = [SharedResourceCapacity(database, 2, resource="browser") for _ in range(12)]
    asking, served = [], []
    original = SharedResourceCapacity.try_acquire

    def try_acquire(capacity):
        asking.append(capacities.index(capacity))
        return original(capacity)

    monkeypatch.setattr(SharedResourceCapacity, "try_acquire", try_acquire)

    async def submit(number):
        async with async_capacity_slot(capacities[number], poll_interval=0.01):
            served.append(number)
            await asyncio.sleep(0.03 if number % 2 else 0.05)

    waiting = [asyncio.create_task(submit(number)) for number in range(12)]
    try:
        await asyncio.sleep(0.1)
        assert set(asking) == {0} and not served
        # Whoever gives up, first in line or not, doesn't hold up the others.
        waiting[0].cancel()
        waiting[5].cancel()
        await asyncio.sleep(0.05)
        assert set(asking) == {0, 1} and not served
        for lease in held:
            assert lease is not None
            lease.close()
        await asyncio.wait_for(asyncio.gather(*waiting, return_exceptions=True), 5)
        assert served == [1, 2, 3, 4, 6, 7, 8, 9, 10, 11]
    finally:
        for lease in held:
            if lease is not None:
                lease.close()
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        for capacity in [*capacities, holder]:
            capacity.close()


async def test_ocr_release_keeps_loop_responsive_and_drains_repeated_cancellation(
    tmp_path, monkeypatch
):
    from app.worker_capacity import CapacityLease

    database = tmp_path / "runs.db"
    capacity = SharedResourceCapacity(database, 1, resource="ocr")
    contender = SharedResourceCapacity(database, 1, resource="ocr")
    close_entered, allow_close, close_finished = Event(), Event(), Event()
    original_close = CapacityLease.close

    def slow_close(lease):
        if lease._capacity is not capacity:
            return original_close(lease)
        close_entered.set()
        try:
            assert allow_close.wait(5), "OCR release barrier was not released"
        finally:
            original_close(lease)
            close_finished.set()

    monkeypatch.setattr(CapacityLease, "close", slow_close)

    async def submit():
        async with async_capacity_slot(capacity):
            pass

    submission = asyncio.create_task(submit())
    try:
        assert await asyncio.to_thread(close_entered.wait, 2)
        ticked = asyncio.Event()
        asyncio.get_running_loop().call_soon(ticked.set)
        await asyncio.wait_for(ticked.wait(), 1)
        assert not submission.done() and not close_finished.is_set()
        assert contender.try_acquire() is None
        submission.cancel()
        await asyncio.sleep(0)
        submission.cancel()
        await asyncio.sleep(0)
        assert not submission.done() and not close_finished.is_set()
        assert contender.try_acquire() is None
        allow_close.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(submission, 5)
        assert close_finished.is_set()
        replacement = contender.try_acquire()
        assert replacement is not None
        replacement.close()
    finally:
        allow_close.set()
        await asyncio.gather(submission, return_exceptions=True)
        capacity.close()
        contender.close()


async def test_ocr_registration_close_stays_responsive_through_repeated_cancellation(
    tmp_path, monkeypatch
):
    database = tmp_path / "runs.db"
    capacity = SharedResourceCapacity(database, 1, resource="ocr")
    replacement = SharedResourceCapacity(database, 2, resource="ocr")
    lease = capacity.try_acquire()
    assert lease is not None
    lease.close()
    close_entered, allow_close, close_finished = Event(), Event(), Event()
    original_close = capacity.close

    def slow_close():
        close_entered.set()
        assert allow_close.wait(5), "OCR registration-close barrier was not released"
        original_close()
        close_finished.set()

    monkeypatch.setattr(capacity, "close", slow_close)
    closing = asyncio.create_task(capacity.aclose())
    try:
        assert await asyncio.to_thread(close_entered.wait, 2)
        ticked = asyncio.Event()
        asyncio.get_running_loop().call_soon(ticked.set)
        await asyncio.wait_for(ticked.wait(), 1)
        assert not closing.done() and not close_finished.is_set()
        with pytest.raises(CapacityConfigurationError, match="OCR_GLOBAL_MAX_CONCURRENCY"):
            replacement.try_acquire()
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done() and not close_finished.is_set()
        with pytest.raises(CapacityConfigurationError, match="OCR_GLOBAL_MAX_CONCURRENCY"):
            replacement.try_acquire()
        allow_close.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 5)
        assert close_finished.is_set()
        new_lease = replacement.try_acquire()
        assert new_lease is not None
        new_lease.close()
    finally:
        allow_close.set()
        await asyncio.gather(closing, return_exceptions=True)
        original_close()
        replacement.close()


@pytest.mark.parametrize("value", ["0", "-1", "invalid", "1.5"])
def test_global_ocr_limit_rejects_invalid_configuration(tmp_path, monkeypatch, value):
    from app.settings import get_settings

    monkeypatch.setenv("OCR_GLOBAL_MAX_CONCURRENCY", value)
    with pytest.raises(ValueError):
        get_settings(str(tmp_path / "capacity.env"))


def test_global_ocr_limit_is_server_owned_and_echoed_in_manifests(tmp_path, monkeypatch):
    from app.ocr_policy import settings_for_policy
    from app.settings import get_settings

    monkeypatch.setenv("OCR_GLOBAL_MAX_CONCURRENCY", "3")
    monkeypatch.setenv("MDWB_FOCR_MODEL", "fixture-model")
    settings = get_settings(str(tmp_path / "capacity.env"))
    for policy in ("olmocr-2-7b-1025", "luna", "haiku", "hydrogen", "focr"):
        selected = settings_for_policy(settings, policy)
        assert selected.ocr.global_max_concurrency == 3
        assert selected.manifest_environment().ocr_global_max_concurrency == 3


@pytest.fixture
def ocr_capacity_settings(tmp_path):
    from app.ocr_client import (
        reset_circuit_breakers,
        reset_policy_runtime_state,
        reset_quota_tracker,
    )
    from app.settings import get_settings

    reset_circuit_breakers()
    reset_policy_runtime_state()
    reset_quota_tracker()
    base = get_settings()
    yield replace(
        base,
        storage=replace(base.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(
            base.ocr,
            server_url="https://ocr.capacity.invalid/api",
            model="olmOCR-2-7B-1025-FP8",
            api_key="fixture-only",
            backend="auto",
            remote_provider=None,
            local_url=None,
            min_concurrency=1,
            max_concurrency=4,
            global_max_concurrency=2,
        ),
    )
    reset_circuit_breakers()
    reset_policy_runtime_state()
    reset_quota_tracker()


async def test_simultaneous_capture_submissions_obey_global_ocr_limit(ocr_capacity_settings):
    import httpx
    from app.ocr_client import OCRRequest, submit_tiles

    active = peak = calls = 0

    async def provider(request):
        nonlocal active, peak, calls
        calls += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "# Captured"}, "finish_reason": "stop"}],
                },
            )
        finally:
            active -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        results = await asyncio.wait_for(
            asyncio.gather(
                *(
                    submit_tiles(
                        requests=[
                            OCRRequest(tile_id=f"{job}-{tile}", tile_bytes=b"tile")
                            for tile in range(6)
                        ],
                        settings=ocr_capacity_settings,
                        client=client,
                    )
                    for job in range(5)
                )
            ),
            10,
        )
    assert calls == 30
    assert peak == 2 and active == 0
    assert all(result.markdown_chunks == ["# Captured"] * 6 for result in results)
    replacement = SharedResourceCapacity(ocr_capacity_settings.storage.db_path, 1, resource="ocr")
    lease = replacement.try_acquire()
    assert lease is not None
    lease.close()
    replacement.close()


@pytest.mark.parametrize("operation", ["batch", "healthcheck"])
async def test_http_requests_and_focr_inference_share_one_ocr_budget(
    ocr_capacity_settings, monkeypatch, operation
):
    import httpx
    from app.focr import FocrBatchResult
    from app.ocr_client import (
        OCRBackendHealth,
        OCRRequest,
        SubmitTilesResult,
        healthcheck_ocr_backend,
        submit_tiles,
    )

    settings = replace(
        ocr_capacity_settings,
        ocr=replace(ocr_capacity_settings.ocr, global_max_concurrency=1),
    )
    local_settings = replace(settings, ocr=replace(settings.ocr, backend="focr"))
    http_entered, release_http = asyncio.Event(), asyncio.Event()
    batch_entered = asyncio.Event()

    async def provider(request):
        http_entered.set()
        await release_http.wait()
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "# HTTP"}, "finish_reason": "stop"}],
            },
        )

    async def local_batch(**kwargs):
        batch_entered.set()
        return FocrBatchResult(["# Local"] * len(kwargs["requests"]), {})

    async def binary_version(**kwargs):
        return "0.10.0"

    monkeypatch.setattr("app.focr.run_focr_batch", local_batch)
    monkeypatch.setattr("app.focr.probe_focr_version", binary_version)
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        remote = asyncio.create_task(
            submit_tiles(
                requests=[OCRRequest(tile_id="remote", tile_bytes=b"tile")],
                settings=settings,
                client=client,
            )
        )
        local = None
        try:
            await asyncio.wait_for(http_entered.wait(), 2)
            local = asyncio.create_task(
                submit_tiles(
                    requests=[
                        OCRRequest(tile_id=f"local-{i}", tile_bytes=b"tile") for i in range(3)
                    ],
                    settings=local_settings,
                )
                if operation == "batch"
                else healthcheck_ocr_backend(settings=local_settings)
            )
            await asyncio.sleep(0.04)
            assert not batch_entered.is_set()
            release_http.set()
            remote_result, local_result = await asyncio.wait_for(asyncio.gather(remote, local), 5)
            assert remote_result.markdown_chunks == ["# HTTP"]
            if operation == "batch":
                assert isinstance(local_result, SubmitTilesResult)
                assert local_result.markdown_chunks == ["# Local"] * 3
            else:
                assert isinstance(local_result, OCRBackendHealth)
                assert local_result.healthy
                assert local_result.local_service is not None
                assert local_result.local_service["model_inference_verified"] is True
            assert batch_entered.is_set()
        finally:
            release_http.set()
            tasks = [remote] if local is None else [remote, local]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def test_incompatible_ocr_ceiling_refuses_before_provider_or_failover(
    ocr_capacity_settings, monkeypatch
):
    import httpx
    import app.ocr_client as ocr

    capacity = SharedResourceCapacity(ocr_capacity_settings.storage.db_path, 1, resource="ocr")
    held = capacity.try_acquire()
    assert held is not None
    provider_calls, failures = [], []

    def provider(request):
        provider_calls.append(request)
        return httpx.Response(500)

    def failed_backend(*args):
        failures.append(args)
        return False, None

    monkeypatch.setattr(ocr._circuit_breaker, "record_failure", failed_backend)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            with pytest.raises(CapacityConfigurationError, match="OCR_GLOBAL_MAX_CONCURRENCY"):
                await ocr.submit_tiles(
                    requests=[ocr.OCRRequest(tile_id="wrong-limit", tile_bytes=b"tile")],
                    settings=ocr_capacity_settings,
                    client=client,
                )
        assert provider_calls == [] and failures == []
    finally:
        held.close()
        capacity.close()


async def test_cancelled_ocr_request_retains_capacity_until_transport_drains(
    ocr_capacity_settings,
):
    import httpx
    from app.jobs import _await_admitted_task
    from app.ocr_client import OCRRequest, submit_tiles

    settings = replace(
        ocr_capacity_settings,
        ocr=replace(ocr_capacity_settings.ocr, global_max_concurrency=1),
    )
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    contender = SharedResourceCapacity(settings.storage.db_path, 1, resource="ocr")
    finished = False

    async def provider(request):
        nonlocal finished
        entered.set()
        try:
            await asyncio.Future()
        finally:
            draining.set()
            await _await_admitted_task(asyncio.create_task(release.wait()))
            finished = True

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        capture = asyncio.create_task(
            submit_tiles(
                requests=[OCRRequest(tile_id="cancelled", tile_bytes=b"tile")],
                settings=settings,
                client=client,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            capture.cancel()
            await asyncio.wait_for(draining.wait(), 2)
            capture.cancel()
            await asyncio.sleep(0)
            assert not capture.done() and not finished
            assert contender.try_acquire() is None
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(capture, 5)
            assert finished
            lease = contender.try_acquire()
            assert lease is not None
            lease.close()
        finally:
            release.set()
            capture.cancel()
            await asyncio.gather(capture, return_exceptions=True)
            contender.close()


@pytest.mark.parametrize(("max_jobs", "max_browsers"), [(5, 2), (2, 5)])
async def test_parallel_workers_share_a_limit_under_fifty_submissions(
    redis_queue, tmp_path, max_jobs, max_browsers
):
    config = replace(
        redis_queue.config, max_jobs=max_jobs, max_browsers=max_browsers, max_retries=0
    )
    running = 0
    peak = 0
    attempts = {}

    async def probe(ctx, job_id):
        nonlocal running, peak
        attempts[job_id] = ctx["job_try"]
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.02)
            return job_id
        finally:
            running -= 1

    jobs = [await redis_queue.enqueue("probe", job_id=f"shared-{index}") for index in range(50)]
    workers = [
        create_arq_worker(
            config,
            [func(probe, name="probe")],
            burst=True,
            handle_signals=False,
            poll_delay=0.01,
            capacity_db_path=tmp_path / "runs.db",
        )
        for _ in range(2)
    ]
    try:
        completed = await asyncio.wait_for(
            asyncio.gather(*(worker.run_check() for worker in workers)), 30
        )
        assert sum(completed) == 50
        assert peak == 2 and running == 0
        assert len(attempts) == 50 and set(attempts.values()) == {1}
        for job in jobs:
            assert await job.result(timeout=1) == job.job_id
    finally:
        await asyncio.gather(*(worker.close() for worker in workers))


async def test_waiting_capacity_never_claims_a_job_or_spends_an_attempt(redis_queue, tmp_path):
    database = tmp_path / "runs.db"
    holder = SharedResourceCapacity(database, 1)
    held = holder.try_acquire()
    assert held is not None
    entered = asyncio.Event()

    async def probe(ctx, job_id):
        entered.set()
        assert ctx["job_try"] == 1
        return job_id

    queued = await redis_queue.enqueue("probe", job_id="capacity-wait")
    worker = create_arq_worker(
        replace(redis_queue.config, max_jobs=1, max_browsers=1, max_retries=0),
        [func(probe, name="probe")],
        burst=True,
        handle_signals=False,
        poll_delay=0.01,
        capacity_db_path=database,
    )
    assert isinstance(worker, SharedCaptureWorker)
    running = asyncio.create_task(worker.run_check())
    try:
        async with asyncio.timeout(5):
            while worker._capacity is None:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        assert not entered.is_set()
        assert await queued.status() == JobStatus.queued
        pool = await redis_queue.get_pool()
        assert await pool.get(retry_key_prefix + queued.job_id) is None
        assert await pool.get(in_progress_key_prefix + queued.job_id) is None
        held.close()
        assert await asyncio.wait_for(running, 10) == 1
        assert entered.is_set()
        assert await queued.result(timeout=1) == "capacity-wait"
    finally:
        held.close()
        await worker.close()
        await asyncio.gather(running, return_exceptions=True)
        holder.close()


async def test_cancelled_admission_drains_and_releases_an_acquired_descriptor(
    tmp_path, monkeypatch
):
    entered, release = Event(), Event()
    original = SharedResourceCapacity.try_acquire

    def gated_acquire(capacity):
        lease = original(capacity)
        entered.set()
        assert release.wait(5), "slot acquisition barrier was not released"
        return lease

    async def probe(ctx):
        return None

    monkeypatch.setattr(SharedResourceCapacity, "try_acquire", gated_acquire)
    worker = create_arq_worker(
        QueueConfig(max_jobs=1, max_browsers=1),
        [probe],
        handle_signals=False,
        capacity_db_path=tmp_path / "runs.db",
    )
    assert isinstance(worker, SharedCaptureWorker)
    admission = asyncio.create_task(worker._acquire_capacity())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        admission.cancel()
        await asyncio.sleep(0)
        assert not admission.done()
        admission.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(admission, 5)
        other = SharedResourceCapacity(tmp_path / "runs.db", 1)
        lease = other.try_acquire()
        assert lease is not None
        lease.close()
        other.close()
    finally:
        release.set()
        await asyncio.gather(admission, return_exceptions=True)
        await worker.close()


async def test_close_during_admission_survives_repeated_cancellation(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    original = SharedResourceCapacity.try_acquire

    def gated_acquire(capacity):
        lease = original(capacity)
        entered.set()
        assert release.wait(5), "slot acquisition barrier was not released"
        return lease

    async def probe(ctx):
        return None

    monkeypatch.setattr(SharedResourceCapacity, "try_acquire", gated_acquire)
    database = tmp_path / "runs.db"
    worker = create_arq_worker(
        QueueConfig(max_jobs=1, max_browsers=1),
        [probe],
        handle_signals=False,
        capacity_db_path=database,
    )
    assert isinstance(worker, SharedCaptureWorker)

    async def admit():
        lease = await worker._acquire_capacity()
        if lease is not None:
            lease.close()

    worker.main_task = asyncio.create_task(admit())
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        closing = asyncio.create_task(worker.close())
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 5)
        # A different limit proves idle worker registration also closed.
        replacement = SharedResourceCapacity(database, 2)
        lease = replacement.try_acquire()
        assert lease is not None
        lease.close()
        replacement.close()
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await worker.close()


@pytest.mark.parametrize("failure", ["job", "health", "shutdown"])
async def test_close_releases_store_pool_and_registration_after_errors(tmp_path, failure):
    closed = []

    async def probe(ctx):
        return None

    class Pool:
        async def delete(self, key):
            if failure == "health":
                raise RuntimeError("broken health key")

        async def aclose(self, **kwargs):
            closed.append("pool")

    async def shutdown(ctx):
        closed.append("store")
        if failure == "shutdown":
            raise RuntimeError("broken store shutdown")

    async def failed_job():
        raise RuntimeError("broken job finalization")

    database = tmp_path / "runs.db"
    worker = create_arq_worker(
        QueueConfig(max_jobs=1, max_browsers=1),
        [probe],
        handle_signals=False,
        capacity_db_path=database,
        on_shutdown=shutdown,
    )
    assert isinstance(worker, SharedCaptureWorker)
    lease = await worker._acquire_capacity()
    assert lease is not None
    lease.close()
    worker._pool = Pool()
    if failure == "job":
        worker.tasks["failed"] = asyncio.create_task(failed_job())
        await asyncio.sleep(0)
    with pytest.raises(ExceptionGroup if failure == "job" else RuntimeError):
        await worker.close()
    assert closed == ["store", "pool"]
    assert worker._pool is None
    replacement = SharedResourceCapacity(database, 2)
    lease = replacement.try_acquire()
    assert lease is not None
    lease.close()
    replacement.close()


async def test_supervisor_serializes_store_initialization(redis_queue, tmp_path, monkeypatch):
    import app.store as store_module

    entered, release, build_lock = Event(), Event(), Lock()
    all_started = asyncio.Event()
    startup_calls = 0
    built, closed = [], []

    class Store:
        db_path = tmp_path / "runs.db"

        async def aclose(self):
            closed.append(self)

    def build():
        store = Store()
        with build_lock:
            built.append(store)
        entered.set()
        assert release.wait(5), "Store construction barrier was not released"
        return store

    async def startup(ctx):
        nonlocal startup_calls
        startup_calls += 1
        if startup_calls == len(JobPriority):
            all_started.set()
        await worker_startup(ctx)

    monkeypatch.setattr(store_module, "build_store", build)
    supervisor = asyncio.create_task(
        run_arq_workers(redis_queue.config, burst=True, on_startup=startup)
    )
    try:
        await asyncio.wait_for(all_started.wait(), 5)
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.sleep(0.05)
        assert len(built) == 1
        release.set()
        await asyncio.wait_for(supervisor, 5)
        assert len(built) == len(JobPriority)
        assert set(built) == set(closed)
    finally:
        release.set()
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)


async def test_cancelled_startup_drains_store_construction_before_close(
    redis_queue, tmp_path, monkeypatch
):
    import app.store as store_module

    entered, release = Event(), Event()
    closed = asyncio.Event()

    class Store:
        db_path = tmp_path / "runs.db"

        async def aclose(self):
            closed.set()

    def build():
        entered.set()
        assert release.wait(5), "Store construction barrier was not released"
        return Store()

    monkeypatch.setattr(store_module, "build_store", build)
    worker = create_arq_worker(redis_queue.config, handle_signals=False)
    running = asyncio.create_task(worker.async_run())
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        closing = asyncio.create_task(worker.close())
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        assert not closing.done() and not closed.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 5)
        assert closed.is_set()
        assert worker._pool is None
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await worker.close()
        await asyncio.gather(running, return_exceptions=True)


async def test_all_priority_supervisor_drains_every_queue_without_starving_low(
    redis_queue, tmp_path
):
    started = []

    async def probe(ctx, job_id):
        started.append(job_id.split("-", 1)[0])
        await asyncio.sleep(0.04)
        return job_id

    for priority in JobPriority:
        for index in range(4):
            await redis_queue.enqueue("probe", job_id=f"{priority.name}-{index}", priority=priority)
    workers = await asyncio.wait_for(
        run_arq_workers(
            replace(redis_queue.config, max_jobs=1, max_browsers=1, max_retries=0),
            [func(probe, name="probe")],
            burst=True,
            poll_delay=0.01,
            capacity_db_path=tmp_path / "runs.db",
        ),
        30,
    )
    assert sum(worker.jobs_complete for worker in workers) == 16
    assert not any(worker.jobs_failed or worker.jobs_retried for worker in workers)
    assert set(started[:4]) == {priority.name for priority in JobPriority}
    assert not any(
        queue["pending"] for queue in (await redis_queue.get_queue_stats())["queues"].values()
    )


async def test_supervisor_cancellation_releases_execution_capacity(redis_queue, tmp_path):
    entered = asyncio.Event()
    finished = asyncio.Event()

    async def probe(ctx, job_id):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    await redis_queue.enqueue("probe", job_id="cancel-supervisor")
    database = tmp_path / "runs.db"
    supervisor = asyncio.create_task(
        run_arq_workers(
            replace(redis_queue.config, max_jobs=1, max_browsers=1),
            [func(probe, name="probe")],
            priorities=[JobPriority.NORMAL],
            poll_delay=0.01,
            capacity_db_path=database,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        supervisor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(supervisor, 5)
        assert finished.is_set()
        capacity = SharedResourceCapacity(database, 1)
        lease = capacity.try_acquire()
        assert lease is not None
        lease.close()
        capacity.close()
    finally:
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)


async def test_capture_startup_refuses_an_unbounded_arq_factory():
    with pytest.raises(RuntimeError, match="scripts/run_worker.py"):
        await worker_startup({"handles_capture": True})


async def test_cancelled_timeout_write_finishes_before_capture_writer_unlocks(
    tmp_path, monkeypatch
):
    import app.jobs as jobs_module

    entered, release, committed = Event(), Event(), Event()
    job_id = "cancelled-timeout-write"
    database = tmp_path / "runs.db"

    class Store:
        db_path = database

        def has_dispatch(self, job_id):
            return True

        def fail_dispatch_setup(self, **kwargs):
            entered.set()
            assert release.wait(5), "terminal write barrier was not released"
            committed.set()

    class Manager:
        def __init__(self, **kwargs):
            pass

        async def run_queued_capture(self, *args, **kwargs):
            raise TimeoutError

        async def wait_for_webhooks(self):
            pass

        async def shutdown(self):
            pass

        async def flush_events(self):
            pass

    monkeypatch.setattr(jobs_module, "JobManager", Manager)
    task = asyncio.create_task(
        process_capture_job(
            {"capture_store": Store(), "capture_timeout": 1, "job_id": job_id, "job_try": 1},
            job_id,
            "https://example.com/timeout",
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not committed.is_set()
        with pytest.raises(Retry):
            with capture_writer_lock(database, job_id, retry_delay=1):
                pytest.fail("capture writer escaped while its terminal write was running")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert committed.is_set()
        with capture_writer_lock(database, job_id, retry_delay=1):
            pass
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_watchdog_preserves_completion_committed_before_timeout(tmp_path, monkeypatch):
    import app.jobs as jobs_module
    from app.jobs import JobManager, JobState
    from app.queue import JobQueue
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store
    from tests.test_job_dispatch import UndeliveredAbortQueue
    from tests.test_job_manager import _fake_runner
    from typing import cast

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    api = JobManager(store=store, dispatch_queue=cast(JobQueue, UndeliveredAbortQueue()))
    worker = JobManager(
        store=store, runner=_fake_runner, job_timeout_seconds=3600, max_active_jobs=1
    )
    request = JobCreateRequest(url="https://example.com/watchdog-completion", reuse_cache=False)
    job_id = (await api.create_job(request))["id"]
    committed, release = Event(), Event()
    watchdog_cycle = asyncio.Event()
    update = store.update_status
    sleep = asyncio.sleep
    watchdog_ticks = 0

    def gated_update(**kwargs):
        effective = update(**kwargs)
        if kwargs["status"] == JobState.DONE:
            # SQLite has committed success, but the runner has not yet received
            # its result or published the terminal snapshot.
            committed.set()
            assert release.wait(5), "completion barrier was not released"
        return effective

    async def accelerated_watchdog_sleep(delay):
        nonlocal watchdog_ticks
        if delay == 60:
            watchdog_ticks += 1
            if watchdog_ticks > 1:
                watchdog_cycle.set()
                await asyncio.Event().wait()
            else:
                await sleep(0)
        else:
            await sleep(delay)

    monkeypatch.setattr(store, "update_status", gated_update)

    async def deliver():
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            return await worker.run_queued_capture(job_id, request, retry=False, cache_key=None)

    attempt = asyncio.create_task(deliver())
    watchdog = None
    try:
        assert await asyncio.to_thread(committed.wait, 3)
        worker._job_timeout_seconds = 1
        worker._capture_started[job_id] = jobs_module.time.monotonic() - 2
        monkeypatch.setattr(jobs_module.asyncio, "sleep", accelerated_watchdog_sleep)
        watchdog = asyncio.create_task(worker._watchdog_loop())
        await asyncio.wait_for(watchdog_cycle.wait(), 3)
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "DONE"
        # Inspect live state before any accessor can reconcile it from storage.
        assert worker._snapshots[job_id]["state"] == "DONE"
        assert worker._snapshots[job_id]["error"] is None
        assert not worker._tasks[job_id].cancelling()
        assert not attempt.done() and worker._capture_slots.locked()
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("terminal reconciliation released a writer still returning from its commit")
        release.set()
        completed = await asyncio.wait_for(attempt, 3)
        assert completed["state"] == "DONE"
        assert not worker._capture_slots.locked()
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pass
        await worker.flush_events()
        events = store.read_job_events(job_id, owner=None)
        states = [event.get("snapshot", {}).get("state") for event in events]
        assert states[-1] == "DONE" and "FAILED" not in states
        assert not any(event.get("snapshot", {}).get("error") for event in events)
    finally:
        release.set()
        if watchdog is not None:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await worker.shutdown()
        await api.shutdown()
        await store.aclose()


@pytest.mark.parametrize("terminal", ["FAILED", "CANCELLED"])
async def test_watchdog_preserves_committed_failure_or_cancellation_reason(
    tmp_path, monkeypatch, terminal
):
    from datetime import datetime, timezone
    import app.jobs as jobs_module
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, job_timeout_seconds=1)
    job_id = f"committed-{terminal.lower()}"
    store.allocate_run(
        job_id=job_id, url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.update_status(job_id=job_id, status=terminal)
    reason = "model unavailable" if terminal == "FAILED" else "cancelled by owner"
    store.append_job_event(
        job_id=job_id,
        owner=None,
        entry={"event": "snapshot", "snapshot": {"id": job_id, "state": terminal, "error": reason}},
    )
    manager._snapshots[job_id] = {
        "id": job_id,
        "url": "https://example.com",
        "state": "CAPTURING",
        "error": None,
    }
    manager._capture_started[job_id] = jobs_module.time.monotonic() - 2

    async def pending_cleanup() -> None:
        await asyncio.Event().wait()

    idle = asyncio.create_task(pending_cleanup())
    manager._tasks[job_id] = idle
    cycle = asyncio.Event()
    ticks = 0
    sleep = asyncio.sleep

    async def tick(delay):
        nonlocal ticks
        if delay == 60:
            ticks += 1
            if ticks > 1:
                cycle.set()
                await asyncio.Event().wait()
        await sleep(0)

    monkeypatch.setattr(jobs_module.asyncio, "sleep", tick)
    watchdog = asyncio.create_task(manager._watchdog_loop())
    try:
        await asyncio.wait_for(cycle.wait(), 3)
        assert manager._snapshots[job_id]["state"] == terminal
        assert manager._snapshots[job_id]["error"] == reason
        assert not idle.cancelling()
        assert job_id not in manager._timed_out_jobs
        await manager.flush_events()
        events = store.read_job_events(job_id, owner=None)
        assert events[-1]["snapshot"]["state"] == terminal
        assert events[-1]["snapshot"]["error"] == reason
    finally:
        watchdog.cancel()
        idle.cancel()
        await asyncio.gather(watchdog, idle, return_exceptions=True)
        manager._tasks.clear()
        await manager.shutdown()
        await store.aclose()


async def test_watchdog_actual_timeout_keeps_writer_fenced_until_cleanup_finishes(
    tmp_path, monkeypatch
):
    import app.jobs as jobs_module
    from app.jobs import JobManager
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def running(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    manager = JobManager(store=store, runner=running, job_timeout_seconds=3600, max_active_jobs=1)
    created = await manager.create_job(
        JobCreateRequest(url="https://example.com/timeout", reuse_cache=False)
    )
    job_id = created["id"]
    attempt = manager._tasks[job_id]
    await asyncio.wait_for(entered.wait(), 3)
    manager._job_timeout_seconds = 1
    manager._capture_started[job_id] = jobs_module.time.monotonic() - 2
    cycle = asyncio.Event()
    ticks = 0
    sleep = asyncio.sleep

    async def tick(delay):
        nonlocal ticks
        if delay == 60:
            ticks += 1
            if ticks > 1:
                cycle.set()
                await asyncio.Event().wait()
        await sleep(0)

    monkeypatch.setattr(jobs_module.asyncio, "sleep", tick)
    watchdog = asyncio.create_task(manager._watchdog_loop())
    try:
        await asyncio.wait_for(cycle.wait(), 3)
        await asyncio.wait_for(cleaning.wait(), 3)
        assert not attempt.done() and manager._capture_slots.locked()
        error = manager._snapshots[job_id]["error"]
        assert isinstance(error, str) and "timeout" in error.lower()
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CAPTURING"
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("watchdog released capture ownership before cleanup drained")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 3)
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "FAILED"
        assert manager._snapshots[job_id]["state"] == "FAILED"
        assert not manager._capture_slots.locked()
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pass
    finally:
        release.set()
        watchdog.cancel()
        await asyncio.gather(watchdog, attempt, return_exceptions=True)
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("blocked_status", ["CAPTURING", "DONE"])
async def test_shutdown_deadline_retains_admitted_native_write_and_writer_fence(
    tmp_path,
    monkeypatch,
    blocked_status,
):
    from app.jobs import JobCapacityError, JobManager, JobShutdownTimeout
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner, max_active_jobs=1)
    entered, release = Event(), Event()
    update = store.update_status

    def gated_update(**kwargs):
        effective = update(**kwargs)
        if kwargs["status"] == blocked_status:
            entered.set()
            assert release.wait(10), "test must release the admitted status write"
        return effective

    monkeypatch.setattr(store, "update_status", gated_update)
    waiter = None
    try:
        job_id = (
            await manager.create_job(
                JobCreateRequest(
                    url="https://example.com/shutdown-native-write",
                    reuse_cache=False,
                )
            )
        )["id"]
        capture = manager._tasks[job_id]
        assert await asyncio.to_thread(entered.wait, 3)
        waiter = asyncio.create_task(manager.shutdown(timeout_s=0.03))
        done, _ = await asyncio.wait({waiter}, timeout=0.5)
        assert done, "the caller deadline must not wait for a running native write"
        with pytest.raises(JobShutdownTimeout):
            waiter.result()
        drain = manager._shutdown_task
        assert drain is not None and not drain.done() and not manager.shutdown_complete
        assert manager._tasks[job_id] is capture and not capture.done()
        assert manager._capture_slots.locked()
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("shutdown abandoned a writer still returning from its commit")
        with pytest.raises(JobCapacityError):
            await manager.create_job(JobCreateRequest(url="https://example.com/after-shutdown"))
        with pytest.raises(RuntimeError, match="shutdown is draining"):
            manager.start_watchdog()
        with pytest.raises(JobShutdownTimeout):
            await manager.shutdown(timeout_s=0)
        assert manager._shutdown_task is drain

        release.set()
        await asyncio.wait_for(manager.wait_closed(), 3)
        assert manager.shutdown_complete and not manager._tasks
        assert not manager._capture_slots.locked()
        record = store.fetch_run(job_id)
        assert record is not None and record.status == blocked_status
        assert store.dispatch_cancel_reason(job_id) is None
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pass
        await manager.shutdown(timeout_s=0)
    finally:
        release.set()
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)
        await manager.wait_closed()
        await store.aclose()


async def test_cancelling_shutdown_waiter_preserves_shared_cleanup(tmp_path):
    from app.jobs import JobManager, JobShutdownTimeout
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await release.wait()

    manager = JobManager(store=store, runner=runner, job_timeout_seconds=0, max_active_jobs=1)
    waiter = None
    try:
        job_id = (
            await manager.create_job(
                JobCreateRequest(
                    url="https://example.com/cancel-shutdown",
                    reuse_cache=False,
                )
            )
        )["id"]
        capture = manager._tasks[job_id]
        await asyncio.wait_for(entered.wait(), 3)
        waiter = asyncio.create_task(manager.shutdown(timeout_s=30))
        await asyncio.wait_for(draining.wait(), 3)
        drain = manager._shutdown_task
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 1)
        assert drain is not None and not drain.done() and not drain.cancelling()
        with pytest.raises(JobShutdownTimeout):
            await manager.shutdown(timeout_s=0.03)
        assert manager._shutdown_task is drain
        assert not capture.done() and capture.cancelling() == 1
        assert manager._capture_slots.locked()
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("a cancelled shutdown waiter released the active writer")
        release.set()
        await asyncio.wait_for(manager.wait_closed(), 3)
        assert manager.shutdown_complete and not manager._tasks
    finally:
        release.set()
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)
        await manager.wait_closed()
        await store.aclose()


async def test_shutdown_tracks_writer_release_after_capture_completed(tmp_path, monkeypatch):
    import app.jobs as jobs_module
    from app.jobs import JobManager, JobShutdownTimeout
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = JobManager(store=store, runner=_fake_runner)
    entered, release = Event(), Event()
    acquire = jobs_module._try_capture_lease

    class DelayedRelease:
        def __init__(self, lease):
            self.lease = lease

        def __exit__(self, *args):
            entered.set()
            assert release.wait(10), "test must release the writer fence"
            return self.lease.__exit__(*args)

    async def gated_acquire(*args):
        lease = await acquire(*args)
        return DelayedRelease(lease) if lease is not None else None

    monkeypatch.setattr(jobs_module, "_try_capture_lease", gated_acquire)
    try:
        job_id = (
            await manager.create_job(
                JobCreateRequest(
                    url="https://example.com/shutdown-unlock",
                    reuse_cache=False,
                )
            )
        )["id"]
        capture = manager._tasks[job_id]
        assert await asyncio.to_thread(entered.wait, 3)
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "DONE"
        assert manager._tasks[job_id] is capture and not capture.done()
        with pytest.raises(JobShutdownTimeout):
            await manager.shutdown(timeout_s=0.03)
        assert not manager.shutdown_complete
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("shutdown ignored the outer writer release")
        release.set()
        await asyncio.wait_for(manager.wait_closed(), 3)
        assert manager.shutdown_complete and not manager._tasks
        assert store.read_job_events(job_id, owner=None)[-1]["snapshot"]["state"] == "DONE"
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pass
    finally:
        release.set()
        await manager.wait_closed()
        await store.aclose()


async def test_shutdown_cancels_recovered_dispatch_once_and_drains_its_child(tmp_path):
    from app.jobs import JobManager, JobShutdownTimeout
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    started = asyncio.Event()

    async def interrupted_runner(**kwargs):
        started.set()
        await asyncio.Event().wait()

    initial = JobManager(store=store, runner=interrupted_runner, job_timeout_seconds=0)
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def recovered_runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await release.wait()

    recovered = JobManager(store=store, runner=recovered_runner, job_timeout_seconds=0)
    try:
        job_id = (
            await initial.create_job(
                JobCreateRequest(
                    url="https://example.com/recovered-shutdown",
                    reuse_cache=False,
                )
            )
        )["id"]
        await asyncio.wait_for(started.wait(), 3)
        await initial.shutdown()
        await recovered.recover_dispatches()
        await asyncio.wait_for(entered.wait(), 3)
        wrapper, capture = recovered._dispatch_tasks[job_id], recovered._tasks[job_id]
        with pytest.raises(JobShutdownTimeout):
            await recovered.shutdown(timeout_s=0.03)
        assert draining.is_set() and not wrapper.done() and not capture.done()
        assert wrapper.cancelling() == 1 and capture.cancelling() == 1
        with pytest.raises(JobShutdownTimeout):
            await recovered.shutdown(timeout_s=0)
        assert capture.cancelling() == 1
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("the recovered dispatch released its child's writer fence")
        release.set()
        await asyncio.wait_for(recovered.wait_closed(), 3)
        assert (
            recovered.shutdown_complete and not recovered._tasks and not recovered._dispatch_tasks
        )
        record = store.fetch_run(job_id)
        assert record is not None and record.status == "CAPTURING"
        assert store.dispatch_cancel_reason(job_id) is None
        with capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pass
    finally:
        release.set()
        await initial.wait_closed()
        await recovered.wait_closed()
        await store.aclose()


async def test_worker_finalizer_retains_execution_capacity_after_shutdown_deadline(
    tmp_path,
    monkeypatch,
):
    from app.jobs import JobManager
    from app.queue import _finalize_job_manager
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await release.wait()

    manager = JobManager(store=store, runner=runner, job_timeout_seconds=0)
    shutdown = manager.shutdown

    async def short_shutdown():
        await shutdown(timeout_s=0.03)

    monkeypatch.setattr(manager, "shutdown", short_shutdown)
    capacity = SharedResourceCapacity(store.db_path, 1)
    slot = capacity.try_acquire()
    assert slot is not None

    async def finish_worker():
        try:
            await _finalize_job_manager(manager)
        finally:
            slot.close()

    finalizer = None
    try:
        job_id = (
            await manager.create_job(
                JobCreateRequest(
                    url="https://example.com/worker-drain",
                    reuse_cache=False,
                )
            )
        )["id"]
        await asyncio.wait_for(entered.wait(), 3)
        finalizer = asyncio.create_task(finish_worker())
        await asyncio.wait_for(draining.wait(), 3)
        done, _ = await asyncio.wait({finalizer}, timeout=0.1)
        assert not done and not manager.shutdown_complete
        finalizer.cancel()
        await asyncio.sleep(0)
        finalizer.cancel()
        await asyncio.sleep(0)
        assert not finalizer.done() and capacity.try_acquire() is None
        with pytest.raises(Retry), capture_writer_lock(store.db_path, job_id, retry_delay=1):
            pytest.fail("the worker released capture ownership before admitted work drained")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(finalizer, 3)
        assert manager.shutdown_complete
        replacement = capacity.try_acquire()
        assert replacement is not None
        replacement.close()
    finally:
        release.set()
        if finalizer is not None:
            await asyncio.gather(finalizer, return_exceptions=True)
        await manager.wait_closed()
        slot.close()
        capacity.close()
        await store.aclose()


def test_worker_launcher_defaults_to_all_priorities(monkeypatch):
    from scripts import run_worker

    calls = []

    async def run_all(config):
        calls.append(config)

    monkeypatch.setattr(sys, "argv", ["run_worker.py"])
    monkeypatch.setattr(run_worker, "_run_all", run_all)
    run_worker.main()
    assert len(calls) == 1 and isinstance(calls[0], QueueConfig)
