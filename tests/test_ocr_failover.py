from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, replace
import json
from typing import Any, Iterator

import httpx
import pytest

from app.hardware import HardwareCapabilitySnapshot, reset_host_capabilities_cache
from app.ocr_client import (
    OCRRequest,
    OCRResponseError,
    reset_circuit_breakers,
    reset_policy_runtime_state,
    reset_quota_tracker,
    submit_tiles,
)
from app.settings import get_settings


@pytest.fixture(autouse=True)
def _reset_runtime_state() -> Iterator[None]:
    reset_quota_tracker()
    reset_circuit_breakers()
    reset_policy_runtime_state()
    reset_host_capabilities_cache()
    yield
    reset_quota_tracker()
    reset_circuit_breakers()
    reset_policy_runtime_state()
    reset_host_capabilities_cache()


def _cpu_snapshot() -> HardwareCapabilitySnapshot:
    return HardwareCapabilitySnapshot(
        os_platform="linux",
        architecture="x86_64",
        cpu_physical_cores=8,
        cpu_logical_cores=16,
        memory_total_mb=64000,
        memory_available_mb=48000,
        gpu_devices=(),
        detection_sources=("psutil",),
        detection_warnings=(),
    )


def _mock_local_service_status(
    monkeypatch: pytest.MonkeyPatch, *, healthy: bool = False, status_code: int = 503
) -> None:
    @dataclass(slots=True)
    class _Status:
        managed: bool
        healthy: bool
        endpoint: str
        action: str
        launch_attempts: int
        restart_count: int
        reason: str | None
        status_code: int | None

        def to_dict(self) -> dict[str, object]:
            return {
                "managed": self.managed,
                "healthy": self.healthy,
                "endpoint": self.endpoint,
                "action": self.action,
                "launch_attempts": self.launch_attempts,
                "restart_count": self.restart_count,
                "reason": self.reason,
                "status_code": self.status_code,
            }

    async def _fake_ensure_local_ocr_service(**_: object) -> _Status:
        return _Status(
            managed=False,
            healthy=healthy,
            endpoint="http://localhost:8001/v1",
            action="reused" if healthy else "unhealthy",
            launch_attempts=1,
            restart_count=0,
            reason=None if healthy else "startup-timeout",
            status_code=status_code,
        )

    monkeypatch.setattr("app.ocr_client.ensure_local_ocr_service", _fake_ensure_local_ocr_service)


@pytest.mark.asyncio
async def test_failover_events_use_stable_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    failover_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://remote.example.com/api",
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            api_key="remote-key",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", _cpu_snapshot)
    _mock_local_service_status(monkeypatch, status_code=503)

    def _handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "remote-ok"}}]})

    request = OCRRequest(tile_id="tile-failover-schema", tile_bytes=b"tile")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        result = await submit_tiles(requests=[request], settings=failover_settings, client=client)

    assert result.backend.backend_id == "glm-ocr-remote-openai"
    assert result.failover_events
    event = result.failover_events[0].to_dict()
    assert set(event).issuperset(
        {"event", "backend_id", "backend_mode", "hardware_path", "reason_code", "circuit_open"}
    )
    assert event["reason_code"] == "runtime.failover.local-unhealthy"


@pytest.mark.asyncio
async def test_local_failures_open_circuit_and_next_run_skips_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    failover_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://remote.example.com/api",
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            api_key="remote-key",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", _cpu_snapshot)
    _mock_local_service_status(monkeypatch, status_code=503)

    def _handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "remote-ok"}}]})

    request = OCRRequest(tile_id="tile-circuit", tile_bytes=b"tile")
    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        first = await submit_tiles(requests=[request], settings=failover_settings, client=client)
        second = await submit_tiles(requests=[request], settings=failover_settings, client=client)
        third = await submit_tiles(requests=[request], settings=failover_settings, client=client)

    assert first.failover_events[0].event == "backend_failed"
    assert second.failover_events[0].event == "backend_failed"
    assert second.failover_events[0].circuit_open is True
    assert third.failover_events[0].event == "backend_skipped"
    assert third.failover_events[0].reason_code == "runtime.failover.circuit-open"


@pytest.mark.parametrize("metadata_callback", [False, True])
async def test_failover_progress_is_monotonic_and_retains_winning_backend_output(
    monkeypatch: pytest.MonkeyPatch, metadata_callback: bool
) -> None:
    """Real submission/retry paths, with controlled HTTP responses for each tile."""
    settings = get_settings()
    failover_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://remote.example.com/api",
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", _cpu_snapshot)
    _mock_local_service_status(monkeypatch, healthy=True, status_code=200)

    async def no_retry_delay(_: float) -> None:
        pass

    monkeypatch.setattr("app.ocr_client._sleep", no_retry_delay)
    attempted: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        image = next(
            part["image_url"]["url"]
            for part in body["messages"][0]["content"]
            if part["type"] == "image_url"
        )
        tile = int(base64.b64decode(image.split(",", 1)[1]))
        backend = "local" if request.url.host == "localhost" else "remote"
        attempted.append((backend, tile))
        if backend == "local" and tile >= 2:
            return httpx.Response(503, json={"error": "controlled backend failure"})
        return httpx.Response(
            200,
            headers={"x-request-id": f"{backend}-{tile}"},
            json={"choices": [{"message": {"content": f"{backend} output {tile}"}}]},
        )

    counts: list[tuple[int, int]] = []
    details: list[dict[str, Any]] = []

    def basic_progress(done: int, total: int) -> None:
        counts.append((done, total))

    def detailed_progress(done: int, total: int, metadata: dict[str, Any]) -> None:
        basic_progress(done, total)
        details.append(metadata.copy())

    requests = [OCRRequest(tile_id=f"tile-{i}", tile_bytes=str(i).encode()) for i in range(4)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await submit_tiles(
            requests=requests,
            settings=failover_settings,
            client=client,
            on_progress=detailed_progress if metadata_callback else basic_progress,
        )

    assert counts[:2] == [(1, 4), (2, 4)]
    assert all(total == 4 for _, total in counts)
    assert [done for done, _ in counts] == sorted(done for done, _ in counts)
    assert counts[-1] == (4, 4) and counts.count((4, 4)) == 1
    assert attempted.count(("local", 2)) == 3  # The original retry budget is preserved.
    assert result.markdown_chunks == [f"remote output {i}" for i in range(4)]
    assert result.backend.backend_id == "glm-ocr-remote-openai"
    assert [batch.request_id for batch in result.batches] == [f"remote-{i}" for i in range(4)]
    if metadata_callback:
        retry = next(
            detail
            for detail in details
            if detail["backend_id"] == "glm-ocr-remote-openai" and detail["attempt_done"] == 1
        )
        assert retry["done"] == 2 and retry["retrying"] is True
        assert retry["backend_attempt"] == 2
        assert details[-1]["attempt_done"] == 4 and details[-1]["retrying"] is False


async def test_ocr_result_finalization_failure_does_not_report_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even a successful last HTTP response cannot acknowledge an unreturned result."""
    settings = get_settings()
    remote_settings = replace(
        settings,
        ocr=replace(settings.ocr, local_url="", model="olmOCR-2-7B-1025-FP8"),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", _cpu_snapshot)

    def fail_finalization(*args: object, **kwargs: object) -> None:
        raise OSError("controlled result finalization failure")

    monkeypatch.setattr("app.ocr_client._quota_tracker.record", fail_finalization)
    counts: list[tuple[int, int]] = []

    def progress(done: int, total: int) -> None:
        counts.append((done, total))

    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"choices": [{"message": {"content": "a tile"}}]})
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(RuntimeError, match="failover exhausted") as failure:
            await submit_tiles(
                requests=[OCRRequest(tile_id="single", tile_bytes=b"tile")],
                settings=remote_settings,
                client=client,
                on_progress=progress,
            )
    assert isinstance(failure.value.__cause__, OSError)
    assert counts == []


async def test_preview_reset_discards_failed_backend_chunks_before_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://remote.example.com/api",
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", _cpu_snapshot)
    _mock_local_service_status(monkeypatch, healthy=True, status_code=200)

    async def no_retry_delay(_: float) -> None:
        pass

    monkeypatch.setattr("app.ocr_client._sleep", no_retry_delay)
    events: list[tuple[str, dict[str, Any]]] = []
    attempted: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        image = next(
            part["image_url"]["url"]
            for part in body["messages"][0]["content"]
            if part["type"] == "image_url"
        )
        index = int(base64.b64decode(image.split(",", 1)[1]))
        backend = "local" if request.url.host == "localhost" else "remote"
        attempted.append((backend, index))
        if backend == "local" and index == 1:
            return httpx.Response(503, json={"error": "controlled backend failure"})
        if backend == "remote":
            assert any(
                event == "markdown-reset" and payload["backend_attempt"] == 2
                for event, payload in events
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": f"{backend} source {index}"}}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await submit_tiles(
            requests=[OCRRequest(f"source-{i}", str(i).encode()) for i in range(3)],
            settings=settings,
            client=client,
            on_preview=lambda event, payload: events.append((event, payload.copy())),
        )

    assert [event for event, _ in events] == [
        "markdown-reset",
        "markdown-chunk",
        "markdown-reset",
        "markdown-chunk",
        "markdown-chunk",
        "markdown-chunk",
    ]
    assert events[1][1]["markdown"] == "local source 0"
    resets = [payload for event, payload in events if event == "markdown-reset"]
    assert [payload["backend_attempt"] for payload in resets] == [1, 2]
    assert [payload["backend_id"] for payload in resets] == [
        "glm-ocr-local-openai",
        "glm-ocr-remote-openai",
    ]
    winning = [
        payload
        for event, payload in events
        if event == "markdown-chunk" and payload["backend_attempt"] == 2
    ]
    assert [payload["request_index"] for payload in winning] == [0, 1, 2]
    assert [payload["tile_id"] for payload in winning] == ["source-0", "source-1", "source-2"]
    assert attempted.count(("local", 1)) == 3
    assert result.markdown_chunks == [f"remote source {index}" for index in range(3)]


@pytest.mark.parametrize("failed_event", ["markdown-reset", "markdown-chunk"])
@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_preview_publication_failure_never_retries_provider_or_marks_circuit_failed(
    monkeypatch: pytest.MonkeyPatch,
    failed_event: str,
    error_type: type[BaseException],
) -> None:
    from app.ocr_client import OCRPreviewError

    settings = get_settings()
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://remote.example.com/api",
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", _cpu_snapshot)
    _mock_local_service_status(monkeypatch, healthy=True, status_code=200)
    attempted = []

    def record_provider_failure(*args: object) -> None:
        raise AssertionError("Preview publication must not count as a provider failure")

    monkeypatch.setattr("app.ocr_client._circuit_breaker.record_failure", record_provider_failure)

    def preview(event: str, payload: dict[str, Any]) -> None:
        if event == failed_event:
            raise error_type("controlled publication failure")

    def handler(request: httpx.Request) -> httpx.Response:
        attempted.append(request.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "# Source"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(OCRPreviewError, match="publication failed") as failure:
            await submit_tiles(
                requests=[OCRRequest("source", b"source")],
                settings=settings,
                client=client,
                on_preview=preview,
            )
    assert isinstance(failure.value.__cause__, error_type)
    assert attempted == ([] if failed_event == "markdown-reset" else ["localhost"])


async def test_incomplete_local_transcription_fails_over_without_publishing_bad_tile(
    tmp_path,
    monkeypatch,
) -> None:
    settings = get_settings()
    settings = replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(
            settings.ocr,
            server_url="https://remote.example/api",
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", _cpu_snapshot)
    _mock_local_service_status(monkeypatch, healthy=True, status_code=200)
    attempts = []
    previews = []
    progress = []

    async def forbid_repeated_request(delay):
        pytest.fail("Invalid completion must fail over without repeating a paid request")

    monkeypatch.setattr("app.ocr_client._sleep", forbid_repeated_request)

    def handle(request):
        backend = "local" if request.url.host == "localhost" else "remote"
        body = json.loads(request.content)
        encoded = body["messages"][0]["content"][1]["image_url"]["url"].split(",", 1)[1]
        index = int(base64.b64decode(encoded))
        attempts.append((backend, index))
        incomplete = backend == "local" and index == 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length" if incomplete else "stop",
                        "message": {
                            "content": "discarded partial"
                            if incomplete
                            else f"{backend} page {index}"
                        },
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await submit_tiles(
            requests=[OCRRequest(str(i), str(i).encode()) for i in range(3)],
            settings=settings,
            client=client,
            on_preview=lambda event, data: previews.append((event, data.copy())),
            on_progress=lambda done, total: progress.append((done, total)),
        )
    assert attempts == [("local", 0), ("local", 1), ("remote", 0), ("remote", 1), ("remote", 2)]
    assert result.markdown_chunks == [f"remote page {i}" for i in range(3)]
    assert all(data.get("markdown") != "discarded partial" for _, data in previews)
    assert [event for event, _ in previews] == [
        "markdown-reset",
        "markdown-chunk",
        "markdown-reset",
        "markdown-chunk",
        "markdown-chunk",
        "markdown-chunk",
    ]
    assert [done for done, _ in progress] == sorted(done for done, _ in progress)
    assert progress[-1] == (3, 3) and progress.count((3, 3)) == 1
    assert result.failover_events[0].event == "backend_failed"
    assert "incomplete" in (result.failover_events[0].detail or "")
    assert result.backend.backend_id == "glm-ocr-remote-openai"


@pytest.mark.parametrize(
    "bad_output",
    [
        {"choices": [{"finish_reason": "length", "message": {"content": "Truncated total 123"}}]},
        {
            "choices": [
                {"finish_reason": "stop", "message": {"content": "Partial", "refusal": "No"}}
            ]
        },
        {"markdown": None},
    ],
)
async def test_invalid_ocr_cannot_finish_or_poison_capture_cache(bad_output, tmp_path, monkeypatch):
    """Real JobManager/SQLite/stitch/cache, with authored browser and HTTP fixtures."""
    from copy import deepcopy
    from datetime import datetime, timezone

    from app import jobs
    from app.jobs import JobManager
    from app.schemas import JobCreateRequest
    from app.store import StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    settings = get_settings()
    settings = replace(
        settings,
        storage=replace(
            settings.storage, db_path=tmp_path / "runs.db", cache_root=tmp_path / "cache"
        ),
        ocr=replace(
            settings.ocr,
            server_url="https://ocr.example/v1",
            local_url=None,
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    store = Store(StorageConfig(settings.storage.cache_root, settings.storage.db_path))
    manager = JobManager(store=store)
    url = "https://example.com/complete-invoice"
    store.allocate_run(job_id="source-fixture", url=url, started_at=datetime.now(timezone.utc))
    captured, _ = await _fake_runner(job_id="source-fixture", url=url, store=store)
    captured.manifest.cft_version = settings.browser.cft_version
    capture_count = 0
    provider_calls = 0

    async def capture(config):
        nonlocal capture_count
        capture_count += 1
        return deepcopy(captured)

    def handle(request):
        nonlocal provider_calls
        provider_calls += 1
        return httpx.Response(
            200,
            json=bad_output
            if provider_calls == 1
            else {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "# Invoice\n\nTotal 123.45"}}
                ],
            },
        )

    monkeypatch.setattr(jobs, "capture_tiles", capture)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:

            async def transcribe(**kwargs):
                return await submit_tiles(client=client, **kwargs)

            monkeypatch.setattr(jobs, "submit_tiles", transcribe)
            bad = await manager.create_job(JobCreateRequest(url=url, reuse_cache=True))
            with pytest.raises(OCRResponseError):
                await asyncio.wait_for(manager._tasks[bad["id"]], 10)
            failed = store.fetch_run(bad["id"])
            assert failed is not None and failed.status == "FAILED"
            assert store.find_cache_hit(failed.cache_key) is None
            with pytest.raises(FileNotFoundError):
                store.read_markdown(bad["id"])
            events = manager.get_events(bad["id"])
            assert all(event.get("snapshot", {}).get("state") != "DONE" for event in events)
            assert all(event.get("event") != "markdown-chunk" for event in events)

            good = await manager.create_job(JobCreateRequest(url=url, reuse_cache=True))
            await asyncio.wait_for(manager._tasks[good["id"]], 10)
            complete = store.fetch_run(good["id"])
            assert complete is not None and complete.status == "DONE"
            assert "Total 123.45" in store.read_markdown(good["id"])
            assert capture_count == 2 and provider_calls == 2
            cached = await manager.create_job(JobCreateRequest(url=url, reuse_cache=True))
            assert cached["state"] == "DONE" and cached["cache_hit"]
            assert cached["cache_source_job_id"] == good["id"]
            assert capture_count == 2 and provider_calls == 2
    finally:
        await manager.shutdown()
        await store.aclose()
