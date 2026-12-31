"""OCR HTTP contracts and explicitly credentialed hosted probes.

MockTransport cases test request/response contracts; only hosted probes count
as live provider evidence.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Iterator

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont

import app.ocr_client as ocr_client_module
from app.hardware import (
    GPUDeviceCapability,
    HardwareCapabilitySnapshot,
    reset_host_capabilities_cache,
)
from app.ocr_client import (
    OCRRequest,
    OCRCheckpointError,
    OCRResponseError,
    build_glm_maas_payload,
    build_glm_openai_chat_payload,
    extract_glm_maas_markdown,
    extract_glm_openai_markdown,
    healthcheck_ocr_backend,
    normalize_glm_file_reference,
    probe_ocr_backend,
    reset_policy_runtime_state,
    reset_circuit_breakers,
    reset_quota_tracker,
    resolve_ocr_backend,
    submit_tiles,
)
from app.settings import get_settings, load_config


NATIVE_CASES = [
    ("luna", "openai-responses", "gpt-6-luna", "https://api.openai.com/v1/responses"),
    ("haiku", "anthropic-messages", "claude-haiku-5-5", "https://api.anthropic.com/v1/messages"),
    (
        "hydrogen",
        "gemini-interactions",
        "gemini-4-hydrogen",
        "https://generativelanguage.googleapis.com/v1beta/interactions",
    ),
]


def _native_settings(alias):
    from app.ocr_policy import settings_for_policy
    from app.settings import RemoteOCRSettings

    base = get_settings()
    return settings_for_policy(
        replace(
            base,
            ocr=replace(
                base.ocr,
                local_url="http://localhost:8001/v1",
                api_key="olm-key-must-not-leave",
                min_concurrency=2,
                max_concurrency=2,
                remote=RemoteOCRSettings(
                    openai_api_key="openai-fixture",
                    anthropic_api_key="anthropic-fixture",
                    gemini_api_key="gemini-fixture",
                    transport="httpx",
                ),
            ),
        ),
        alias,
    )


def _native_response(mode, model, text):
    common = {"model": model, "usage": {"input_tokens": 17, "output_tokens": 11}}
    if mode == "openai-responses":
        return {
            **common,
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text}],
                },
            ],
        }
    if mode == "anthropic-messages":
        return {
            **common,
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}],
        }
    return {
        **common,
        "status": "completed",
        "steps": [
            {"type": "model_output", "content": [{"type": "text", "text": text}]},
        ],
        "usage": {"total_input_tokens": 17, "total_output_tokens": 11},
    }


def _native_image(payload, mode):
    if mode == "openai-responses":
        encoded = payload["input"][0]["content"][1]["image_url"].split(",", 1)[1]
    elif mode == "anthropic-messages":
        encoded = payload["messages"][0]["content"][0]["source"]["data"]
    else:
        encoded = payload["input"][1]["data"]
    return base64.b64decode(encoded, validate=True)


@pytest.mark.parametrize("alias,mode,model,endpoint", NATIVE_CASES)
async def test_native_submit_preserves_order_limits_and_manifest_telemetry(
    alias, mode, model, endpoint
):
    from dataclasses import asdict

    from app.schemas import ManifestOCRBatch

    settings = _native_settings(alias)
    images = [create_real_test_image(width=256, height=192, text=str(i)) for i in range(3)]
    both_started = asyncio.Event()
    second_started = asyncio.Event()
    active = peak = 0
    completed = []

    async def handle(request):
        nonlocal active, peak
        assert str(request.url) == endpoint
        payload = json.loads(request.content)
        assert payload["model"] == model
        index = images.index(_native_image(payload, mode))
        active += 1
        peak = max(peak, active)
        try:
            # File-lock admission can start either worker first. Force overlap
            # before deliberately completing tile 1 before tile 0.
            if active == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2)
            if index == 0:
                await asyncio.wait_for(second_started.wait(), timeout=2)
            elif index == 1:
                second_started.set()
            completed.append(index)
            return httpx.Response(
                200,
                headers={"x-request-id": f"provider-{index}"},
                json=_native_response(mode, model, f"# Tile {index}"),
            )
        finally:
            active -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await submit_tiles(
            requests=[
                OCRRequest(tile_id=f"tile-{i}", tile_bytes=img) for i, img in enumerate(images)
            ],
            settings=settings,
            client=client,
        )
    assert completed[0] == 1
    assert peak == 2 and active == 0
    assert result.markdown_chunks == ["# Tile 0", "# Tile 1", "# Tile 2"]
    assert result.backend.backend_mode == mode
    assert result.backend.hardware_path == "remote"
    assert result.local_service is None
    assert result.prompt_template == "generic_ocr"
    assert result.served_model == model
    for batch in result.batches:
        persisted = ManifestOCRBatch.model_validate(asdict(batch)).model_dump()
        assert persisted["requested_model"] == model
        assert persisted["served_model"] == model
        assert persisted["usage"] == {"input_tokens": 17, "output_tokens": 11}
        assert persisted["request_id"] == "provider-" + persisted["tile_ids"][0].split("-")[1]


@pytest.mark.parametrize("alias,mode,model,endpoint", NATIVE_CASES)
async def test_native_probe_health_and_unknown_served_identity(alias, mode, model, endpoint):
    settings = _native_settings(alias)
    probe = await probe_ocr_backend(settings=settings)
    assert probe.endpoint == endpoint
    assert probe.model == model
    assert probe.capabilities["supports_submit"] is True
    assert probe.capabilities["transport"] == "httpx"
    assert probe.capabilities["reasoning_effort"] == "low"

    seen = []

    def handle(request):
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(401, json={"error": "fixture auth failure"})
        payload = _native_response(mode, model, "# Visible text")
        payload.pop("model")
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        auth=("wrong-provider", "wrong-key"),
        cookies={"session": "must-not-leave"},
        headers={"X-Ambient": "must-not-leave"},
        follow_redirects=True,
    ) as client:
        health = await healthcheck_ocr_backend(settings=settings, client=client)
        assert health.healthy is False and health.status_code == 401
        result = await submit_tiles(
            requests=[OCRRequest(tile_id="tile", tile_bytes=create_real_test_image())],
            settings=settings,
            client=client,
        )
    assert seen[0].url.path.endswith("/models")
    for request in seen:
        assert "cookie" not in request.headers and "x-ambient" not in request.headers
        if mode == "openai-responses":
            assert request.headers["Authorization"] == "Bearer openai-fixture"
        else:
            assert "authorization" not in request.headers
            header = "x-api-key" if mode == "anthropic-messages" else "x-goog-api-key"
            assert request.headers[header] == (
                "anthropic-fixture" if mode == "anthropic-messages" else "gemini-fixture"
            )
    assert result.served_model is None and result.batches[0].served_model is None
    empty = await submit_tiles(requests=[], settings=settings)
    assert empty.served_model is None and empty.prompt_template == "generic_ocr"


async def test_native_incomplete_output_cancels_and_drains_sibling_requests():
    from app.remote_ocr import RemoteOCRError

    settings = _native_settings("luna")
    second_started = asyncio.Event()
    sibling_drained = asyncio.Event()
    count = 0

    async def handle(request):
        nonlocal count
        count += 1
        if count == 1:
            await asyncio.wait_for(second_started.wait(), timeout=2)
            return httpx.Response(200, json={"status": "incomplete", "output": []})
        second_started.set()
        try:
            await asyncio.Future()
        finally:
            sibling_drained.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(RemoteOCRError, match="incomplete"):
            await submit_tiles(
                requests=[
                    OCRRequest(tile_id=str(i), tile_bytes=create_real_test_image())
                    for i in range(3)
                ],
                settings=settings,
                client=client,
            )
    assert count == 2 and sibling_drained.is_set()


# Load environment variables using decouple
decouple_config = load_config()
OLMOCR_API_KEY = decouple_config("OLMOCR_API_KEY", default="")
if OLMOCR_API_KEY == "sk-***":  # The placeholder that install.sh copies from .env.example
    OLMOCR_API_KEY = ""


@pytest.fixture(autouse=True)
def _reset_quota_tracker_fixture() -> Iterator[None]:
    reset_quota_tracker()
    reset_circuit_breakers()
    reset_policy_runtime_state()
    reset_host_capabilities_cache()
    yield
    reset_quota_tracker()
    reset_circuit_breakers()
    reset_policy_runtime_state()
    reset_host_capabilities_cache()


def create_real_test_image(width: int = 1280, height: int = 720, text: str = "Test") -> bytes:
    """Create a real PNG image with text for testing."""
    # Create white image
    img = Image.new("RGB", (width, height), color="white")
    draw = ImageDraw.Draw(img)

    # Try to use a system font, fall back to default if not available
    font_size = 48
    font = None

    # Try multiple font paths for cross-platform compatibility
    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",  # Linux
        "/System/Library/Fonts/Helvetica.ttc",  # macOS
        "C:\\Windows\\Fonts\\Arial.ttf",  # Windows
    ]

    for font_path in font_paths:
        try:
            font = ImageFont.truetype(font_path, font_size)
            break
        except (IOError, OSError):
            continue

    if font is None:
        # Use default font as last resort
        try:
            font = ImageFont.load_default(size=font_size)
        except TypeError:
            # Older PIL versions don't support size parameter
            font = ImageFont.load_default()

    # Add some text
    draw.text((50, 50), text, fill="black", font=font)
    draw.text((50, 150), "This is a real test image", fill="black", font=font)
    draw.text((50, 250), "Generated for testing OCR", fill="black", font=font)

    # Convert to PNG bytes
    img_bytes = io.BytesIO()
    img.save(img_bytes, format="PNG")
    img_bytes.seek(0)  # Important: seek to beginning
    return img_bytes.getvalue()


def _mock_local_service_ready(
    monkeypatch: pytest.MonkeyPatch,
    *,
    action: str = "reused",
    reason: str | None = "service-healthy",
) -> None:
    class _Status:
        def __init__(self) -> None:
            self.healthy = True
            self.action = action
            self.reason = reason

        def to_dict(self) -> dict[str, object]:
            payload: dict[str, object] = {
                "enabled": True,
                "endpoint": "http://localhost:8001/v1",
                "healthy": True,
                "action": self.action,
                "managed": False,
                "launch_attempts": 0,
                "restart_count": 0,
                "reason": self.reason,
            }
            return payload

    async def _fake_ensure_local_ocr_service(**_: object) -> _Status:
        return _Status()

    monkeypatch.setattr("app.ocr_client.ensure_local_ocr_service", _fake_ensure_local_ocr_service)


def _mock_local_service_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
    *,
    action: str = "start-failed",
    reason: str = "startup-timeout",
    status_code: int | None = None,
) -> None:
    class _Status:
        def __init__(self) -> None:
            self.healthy = False
            self.action = action
            self.reason = reason

        def to_dict(self) -> dict[str, object]:
            payload: dict[str, object] = {
                "enabled": True,
                "endpoint": "http://localhost:8001/v1",
                "healthy": False,
                "action": self.action,
                "managed": True,
                "launch_attempts": 1,
                "restart_count": 0,
                "reason": self.reason,
            }
            if status_code is not None:
                payload["status_code"] = status_code
            return payload

    async def _fake_ensure_local_ocr_service(**_: object) -> _Status:
        return _Status()

    monkeypatch.setattr("app.ocr_client.ensure_local_ocr_service", _fake_ensure_local_ocr_service)


class _MemoryOCRCheckpoints:
    """Exercise the asynchronous client contract using serialized provider receipts."""

    def __init__(self) -> None:
        self.rows: dict[tuple[int, str, str, str], dict[str, Any]] = {}

    async def load(
        self,
        *,
        request_index: int,
        tile_id: str,
        tile_sha256: str,
        request_fingerprint: str,
    ) -> dict[str, Any] | None:
        saved = self.rows.get((request_index, tile_id, tile_sha256, request_fingerprint))
        return json.loads(json.dumps(saved)) if saved is not None else None

    async def save(
        self,
        *,
        request_index: int,
        tile_id: str,
        tile_sha256: str,
        request_fingerprint: str,
        result: dict[str, Any],
    ) -> None:
        self.rows[(request_index, tile_id, tile_sha256, request_fingerprint)] = json.loads(
            json.dumps(result)
        )


@pytest.mark.parametrize("alias,mode,model,endpoint", NATIVE_CASES)
async def test_checkpoint_recovery_reuses_full_and_empty_native_tiles_without_rebilling(
    alias,
    mode,
    model,
    endpoint,
    tmp_path,
    monkeypatch,
):
    settings = _native_settings(alias)
    settings = replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(settings.ocr, min_concurrency=1, max_concurrency=1, daily_quota_tiles=100),
    )
    images = [b"\x89PNG\r\n\x1a\n" + bytes([index]) for index in range(3)]
    requests = [OCRRequest(f"tile-{index}", image) for index, image in enumerate(images)]
    outputs = ["# Full receipt\n" + "雪" * 5000, "", "# Last tile"]
    checkpoint_store = _MemoryOCRCheckpoints()
    last_started = asyncio.Event()
    blocked = asyncio.Event()
    calls: list[tuple[int, int]] = []
    phase = 1

    async def handle(request):
        index = images.index(_native_image(json.loads(request.content), mode))
        calls.append((phase, index))
        if phase == 1 and index == 2:
            last_started.set()
            await blocked.wait()
        return httpx.Response(
            200,
            headers={"x-request-id": f"receipt-{phase}-{index}"},
            json=_native_response(mode, model, outputs[index]),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        first = asyncio.create_task(
            submit_tiles(
                requests=requests,
                settings=settings,
                client=client,
                checkpoint_store=checkpoint_store,
            )
        )
        try:
            await asyncio.wait_for(last_started.wait(), 5)
            assert len(checkpoint_store.rows) == 2
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first, 5)
        finally:
            blocked.set()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)

        phase = 2
        reset_quota_tracker()
        previews = []
        fresh_policy_batches = []

        def reevaluate(**kwargs):
            fresh_policy_batches.extend(kwargs["batches"])
            return False, None, None

        monkeypatch.setattr(ocr_client_module, "_evaluate_runtime_policy_reevaluation", reevaluate)
        recovered = await submit_tiles(
            requests=requests,
            settings=settings,
            client=client,
            checkpoint_store=checkpoint_store,
            on_preview=lambda event, payload: previews.append((event, payload)),
        )
        assert recovered.markdown_chunks == outputs
        assert recovered.reused_tiles == 2 and recovered.quota.used == 1
        assert [batch.tile_ids for batch in fresh_policy_batches] == [("tile-2",)]
        receipts = {batch.tile_ids[0]: batch for batch in recovered.batches}
        assert receipts["tile-0"].request_id == "receipt-1-0" and receipts["tile-0"].reused
        assert receipts["tile-1"].request_id == "receipt-1-1" and receipts["tile-1"].reused
        assert receipts["tile-2"].request_id == "receipt-2-2" and not receipts["tile-2"].reused
        chunks = [payload for event, payload in previews if event == "markdown-chunk"]
        assert [chunk["request_index"] for chunk in chunks] == [0, 1, 2]
        assert chunks[0]["truncated"] is True and chunks[1]["markdown"] == ""

        # A fully saved attempt needs neither credentials nor a healthy circuit.
        phase = 3
        backend_id = recovered.backend.backend_id
        ocr_client_module._circuit_breaker.record_failure(backend_id)
        ocr_client_module._circuit_breaker.record_failure(backend_id)
        no_keys = replace(
            settings,
            ocr=replace(
                settings.ocr,
                remote=replace(
                    settings.ocr.remote,
                    openai_api_key=None,
                    anthropic_api_key=None,
                    gemini_api_key=None,
                ),
            ),
        )
        complete = await submit_tiles(
            requests=requests,
            settings=no_keys,
            checkpoint_store=checkpoint_store,
        )
        assert complete.markdown_chunks == outputs and complete.reused_tiles == 3
        assert complete.quota.used == 1 and len(fresh_policy_batches) == 1
        assert ocr_client_module._circuit_breaker.is_open(backend_id)
    assert calls == [(1, 0), (1, 1), (1, 2), (2, 2)]


@pytest.mark.parametrize(
    "change", ["image", "model", "endpoint", "prompt", "reasoning", "tokens", "protocol"]
)
async def test_checkpoint_fingerprint_rejects_changed_effective_native_request(
    change, tmp_path, monkeypatch
):
    import app.remote_ocr as remote_ocr

    settings = _native_settings("haiku")
    settings = replace(settings, storage=replace(settings.storage, db_path=tmp_path / "runs.db"))
    request = OCRRequest("same-tile", b"\x89PNG\r\n\x1a\nimage-one")
    checkpoint_store = _MemoryOCRCheckpoints()
    calls = []

    def handle(http_request):
        payload = json.loads(http_request.content)
        calls.append(payload)
        return httpx.Response(
            200,
            json=_native_response(
                "anthropic-messages",
                payload["model"],
                f"# Result {len(calls)}",
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        await submit_tiles(
            requests=[request], settings=settings, client=client, checkpoint_store=checkpoint_store
        )
        if change == "image":
            request = replace(request, tile_bytes=b"\x89PNG\r\n\x1a\nimage-two")
        elif change == "model":
            request = replace(request, model="claude-other-exact-model")
        elif change == "endpoint":
            settings = replace(
                settings,
                ocr=replace(
                    settings.ocr,
                    remote=replace(
                        settings.ocr.remote,
                        anthropic_base_url="https://other-provider.example/v1",
                    ),
                ),
            )
        elif change == "prompt":
            monkeypatch.setattr(
                remote_ocr, "OCR_PROMPT", remote_ocr.OCR_PROMPT + " Preserve punctuation."
            )
        elif change in {"reasoning", "tokens"}:
            options = (
                {"reasoning_effort": "high"}
                if change == "reasoning"
                else {"max_output_tokens": 4096}
            )
            settings = replace(
                settings, ocr=replace(settings.ocr, remote=replace(settings.ocr.remote, **options))
            )
        else:
            monkeypatch.setattr(
                remote_ocr,
                "_protocol_headers",
                lambda mode: {"anthropic-version": "fixture-revision"},
            )
        result = await submit_tiles(
            requests=[request],
            settings=settings,
            client=client,
            checkpoint_store=checkpoint_store,
        )
    assert result.markdown_chunks == ["# Result 2"] and result.reused_tiles == 0
    assert len(calls) == 2 and len(checkpoint_store.rows) == 2


def _checkpoint_local_settings(tmp_path):
    settings = get_settings()
    return replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            server_url="https://remote.example/v1",
            model="glm-ocr",
            remote_provider=None,
            backend="auto",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )


@pytest.mark.parametrize("reported_model", [None, "provider-reported-revision"])
async def test_checkpoint_preserves_actual_alias_and_independent_provider_model(
    reported_model,
    tmp_path,
    monkeypatch,
):
    settings = _checkpoint_local_settings(tmp_path)
    settings = replace(settings, ocr=replace(settings.ocr, model="zai-org/GLM-4.1V-9B-Thinking"))
    _mock_local_service_ready(monkeypatch)
    checkpoint_store = _MemoryOCRCheckpoints()
    request = OCRRequest("alias-tile", b"png")
    models = []

    def handle(http_request):
        payload = json.loads(http_request.content)
        models.append(payload["model"])
        if len(models) == 1:
            return httpx.Response(404, json={"error": "model not found"})
        body = {"choices": [{"message": {"content": "# Local result"}}]}
        if reported_model is not None:
            body["model"] = reported_model
        return httpx.Response(200, headers={"x-request-id": "original-local-receipt"}, json=body)

    async def unavailable(**kwargs):
        raise AssertionError("A fully saved local result must not require model startup")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        initial = await submit_tiles(
            requests=[request],
            settings=settings,
            client=client,
            checkpoint_store=checkpoint_store,
        )
        monkeypatch.setattr(ocr_client_module, "ensure_local_ocr_service", unavailable)
        restored = await submit_tiles(
            requests=[request], settings=settings, checkpoint_store=checkpoint_store
        )
    assert models == ["zai-org/GLM-4.1V-9B-Thinking", "GLM-4.1V-9B-Thinking"]
    assert initial.served_model == restored.served_model == models[-1]
    assert restored.markdown_chunks == ["# Local result"] and restored.reused_tiles == 1
    assert restored.batches[0].requested_model == models[-1]
    assert restored.batches[0].served_model == reported_model
    assert restored.batches[0].request_id == "original-local-receipt"


async def test_checkpoint_fingerprints_deepinfra_rewrite_without_recording_credentials(tmp_path):
    settings = _checkpoint_local_settings(tmp_path)
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url=None,
            server_url="https://api.deepinfra.com/v1/openai",
            model="olmOCR-2-7B-1025-FP8",
            api_key="fixture-secret-never-persist",
        ),
    )
    checkpoint_store = _MemoryOCRCheckpoints()
    calls = []

    def handle(request):
        calls.append(json.loads(request.content)["model"])
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "# Rewritten model"}}]}
        )

    requests = [OCRRequest("rewrite-tile", b"png")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        await submit_tiles(
            requests=requests, settings=settings, client=client, checkpoint_store=checkpoint_store
        )
        rotated = replace(settings, ocr=replace(settings.ocr, api_key="rotated-fixture-secret"))
        restored = await submit_tiles(
            requests=requests, settings=rotated, checkpoint_store=checkpoint_store
        )
    assert calls == ["allenai/olmOCR-2-7B-1025"]
    assert restored.reused_tiles == 1 and restored.batches[0].requested_model == calls[0]
    assert "fixture-secret" not in repr(checkpoint_store.rows)


@pytest.mark.parametrize("fallback_state", ["complete", "partial", "corrupt"])
async def test_checkpoint_failover_never_mixes_saved_local_and_remote_outputs(
    tmp_path,
    monkeypatch,
    fallback_state,
):
    settings = _checkpoint_local_settings(tmp_path)
    _mock_local_service_ready(monkeypatch)
    checkpoint_store = _MemoryOCRCheckpoints()
    requests = [OCRRequest(f"tile-{index}", bytes([index])) for index in range(3)]
    calls = []

    def handle(request):
        payload = json.loads(request.content)
        encoded = payload["messages"][0]["content"][1]["image_url"]["url"].split(",", 1)[1]
        index = base64.b64decode(encoded)[0]
        backend = "local" if request.url.host == "localhost" else "remote"
        calls.append((backend, index))
        if backend == "local" and index == 1:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]},
            )
        return httpx.Response(
            200,
            headers={"x-request-id": f"{backend}-{index}"},
            json={"choices": [{"message": {"content": f"# {backend} {index}"}}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        first = await submit_tiles(
            requests=requests,
            settings=settings,
            client=client,
            checkpoint_store=checkpoint_store,
        )
        assert first.markdown_chunks == [f"# remote {index}" for index in range(3)]
        assert first.reused_tiles == 0 and len(checkpoint_store.rows) == 4
        reset_circuit_breakers()
        calls.clear()
        previews, progress = [], []
        last = next(key for key in checkpoint_store.rows if key[0] == 2)
        if fallback_state == "partial":
            checkpoint_store.rows.pop(last)
        else:

            async def refuse_probe(**kwargs):
                pytest.fail(
                    "A completed fallback must be verified before probing earlier providers"
                )

            monkeypatch.setattr(ocr_client_module, "ensure_local_ocr_service", refuse_probe)
        if fallback_state == "corrupt":
            checkpoint_store.rows[last]["telemetry"]["tile_ids"] = ["another-tile"]
            with pytest.raises(OCRCheckpointError, match="invalid"):
                await submit_tiles(
                    requests=requests,
                    settings=settings,
                    client=client,
                    checkpoint_store=checkpoint_store,
                    on_preview=lambda event, data: previews.append((event, data)),
                )
            assert not calls and not previews
            return
        recovered = await submit_tiles(
            requests=requests,
            settings=settings,
            client=client,
            checkpoint_store=checkpoint_store,
            on_preview=lambda event, data: previews.append((event, data)),
            on_progress=lambda done, total: progress.append((done, total)),
        )
    assert recovered.markdown_chunks == first.markdown_chunks
    assert recovered.backend.backend_id.endswith("-remote-openai")
    assert [batch.request_id for batch in recovered.batches] == ["remote-0", "remote-1", "remote-2"]
    if fallback_state == "complete":
        assert calls == [] and recovered.reused_tiles == 3
        assert all(batch.reused for batch in recovered.batches)
        assert progress == [(1, 3), (2, 3), (3, 3)]
        assert all(data["backend_id"] == recovered.backend.backend_id for _, data in previews)
        assert [event.event for event in recovered.failover_events] == [
            "backend_skipped",
            "backend_selected",
        ]
        assert recovered.failover_events[0].reason_code == "runtime.failover.complete-checkpoint"
        assert recovered.failover_events[0].next_backend_id == recovered.backend.backend_id
    else:
        assert calls == [("local", 1), ("remote", 2)]
        assert recovered.reused_tiles == 2
        assert [batch.reused for batch in recovered.batches] == [True, True, False]


@pytest.mark.parametrize(
    "damage", ["identity", "cardinality", "counter", "nonfinite", "model", "preview", "reused"]
)
async def test_invalid_checkpoint_refuses_before_another_provider_request(
    damage, tmp_path, monkeypatch
):
    settings = _native_settings("luna")
    settings = replace(settings, storage=replace(settings.storage, db_path=tmp_path / "runs.db"))
    checkpoint_store = _MemoryOCRCheckpoints()
    requests = [OCRRequest("verified-tile", b"\x89PNG\r\n\x1a\n")]
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200, json=_native_response("openai-responses", "gpt-6-luna", "# Verified")
        )

    def failover(*args):
        raise AssertionError("Invalid saved output is not evidence of a provider failure")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        await submit_tiles(
            requests=requests, settings=settings, client=client, checkpoint_store=checkpoint_store
        )
        saved = next(iter(checkpoint_store.rows.values()))
        if damage == "identity":
            saved["telemetry"]["tile_ids"] = ["different-tile"]
        elif damage == "cardinality":
            saved["telemetry"]["tile_ids"] *= 2
        elif damage == "counter":
            saved["telemetry"]["attempts"] = True
        elif damage == "nonfinite":
            saved["telemetry"]["usage"]["input_tokens"] = float("nan")
        elif damage == "model":
            saved["telemetry"]["requested_model"] = "another-provider-model"
        elif damage == "preview":
            saved["truncated"] = True
        else:
            saved["telemetry"]["reused"] = True
        monkeypatch.setattr(ocr_client_module._circuit_breaker, "record_failure", failover)
        with pytest.raises(OCRCheckpointError, match="invalid"):
            await submit_tiles(
                requests=requests,
                settings=settings,
                client=client,
                checkpoint_store=checkpoint_store,
            )
    assert len(calls) == 1


@pytest.mark.parametrize("operation", ["load", "save"])
async def test_checkpoint_storage_failure_never_bills_fallback_provider(
    operation, tmp_path, monkeypatch
):
    settings = _checkpoint_local_settings(tmp_path)
    _mock_local_service_ready(monkeypatch)
    checkpoint_store = _MemoryOCRCheckpoints()
    calls = []

    async def broken(**kwargs):
        raise OSError("private-storage-diagnostic")

    def failover(*args):
        raise AssertionError("Storage errors must not trigger provider failover")

    def handle(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "# Valid response"}}]})

    monkeypatch.setattr(checkpoint_store, operation, broken)
    monkeypatch.setattr(ocr_client_module._circuit_breaker, "record_failure", failover)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(OCRCheckpointError) as caught:
            await submit_tiles(
                requests=[OCRRequest("tile", b"png")],
                settings=settings,
                client=client,
                checkpoint_store=checkpoint_store,
            )
    assert "private-storage-diagnostic" not in str(caught.value)
    assert calls == ([] if operation == "load" else ["localhost"])


async def test_checkpoint_save_finishes_before_preview_and_progress(tmp_path):
    settings = _native_settings("luna")
    settings = replace(settings, storage=replace(settings.storage, db_path=tmp_path / "runs.db"))
    entered, release = asyncio.Event(), asyncio.Event()

    class GatedCheckpointStore(_MemoryOCRCheckpoints):
        async def save(self, **kwargs):
            entered.set()
            await release.wait()
            await super().save(**kwargs)

    checkpoint_store = GatedCheckpointStore()
    chunks, progress = [], []

    def preview(event, payload):
        if event == "markdown-chunk":
            assert checkpoint_store.rows
            chunks.append(payload)

    def handle(request):
        return httpx.Response(
            200, json=_native_response("openai-responses", "gpt-6-luna", "# Durable result")
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        submission = asyncio.create_task(
            submit_tiles(
                requests=[OCRRequest("tile", b"\x89PNG\r\n\x1a\n")],
                settings=settings,
                client=client,
                checkpoint_store=checkpoint_store,
                on_preview=preview,
                on_progress=lambda done, total, metadata: progress.append(done),
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not submission.done() and chunks == [] and progress == []
            release.set()
            result = await asyncio.wait_for(submission, 5)
        finally:
            release.set()
            if not submission.done():
                submission.cancel()
            await asyncio.gather(submission, return_exceptions=True)
    assert result.markdown_chunks == ["# Durable result"]
    assert len(chunks) == 1 and progress == [1]


async def test_checkpoint_survives_cancellation_during_post_response_autotune(
    tmp_path, monkeypatch
):
    settings = _native_settings("luna")
    settings = replace(settings, storage=replace(settings.storage, db_path=tmp_path / "runs.db"))
    checkpoint_store = _MemoryOCRCheckpoints()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    original_record = ocr_client_module._AdaptiveLimiter.record

    async def hold_autotune(self, telemetry):
        entered.set()
        await release.wait()
        return await original_record(self, telemetry)

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200, json=_native_response("openai-responses", "gpt-6-luna", "# Saved before autotune")
        )

    monkeypatch.setattr(ocr_client_module._AdaptiveLimiter, "record", hold_autotune)
    requests = [OCRRequest("tile", b"\x89PNG\r\n\x1a\n")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        submission = asyncio.create_task(
            submit_tiles(
                requests=requests,
                settings=settings,
                client=client,
                checkpoint_store=checkpoint_store,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert len(checkpoint_store.rows) == 1
            submission.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(submission, 5)
        finally:
            release.set()
            if not submission.done():
                submission.cancel()
            await asyncio.gather(submission, return_exceptions=True)
        restored = await submit_tiles(
            requests=requests, settings=settings, checkpoint_store=checkpoint_store
        )
    assert len(calls) == 1 and restored.reused_tiles == 1
    assert restored.markdown_chunks == ["# Saved before autotune"]


def test_normalize_glm_file_reference_wraps_raw_base64() -> None:
    raw = base64.b64encode(b"abc123").decode("ascii")
    normalized = normalize_glm_file_reference(raw)
    assert normalized == f"data:image/png;base64,{raw}"


def test_normalize_glm_file_reference_keeps_urls_and_data_uris() -> None:
    url_value = "https://example.com/image.png"
    data_value = "data:image/png;base64,AAA="
    assert normalize_glm_file_reference(url_value) == url_value
    assert normalize_glm_file_reference(data_value) == data_value


def test_build_glm_maas_payload_wraps_raw_base64_file() -> None:
    raw = base64.b64encode(b"tile-bytes").decode("ascii")
    payload = build_glm_maas_payload(file_ref=raw, model="glm-ocr")
    assert payload["model"] == "glm-ocr"
    assert payload["file"] == f"data:image/png;base64,{raw}"


def test_build_glm_openai_chat_payload_shapes_contract() -> None:
    raw = base64.b64encode(b"tile-bytes").decode("ascii")
    payload = build_glm_openai_chat_payload(image_b64=raw, model="glm-ocr")
    assert payload["model"] == "glm-ocr"
    assert payload["max_tokens"] == 4096
    assert payload["temperature"] == pytest.approx(0.01)
    messages = payload["messages"]
    assert isinstance(messages, list) and len(messages) == 1
    content = messages[0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"] == f"data:image/png;base64,{raw}"


@pytest.mark.parametrize("model", ["olmOCR-2-7B-1025-FP8", "olmOCR-2-7B-1025"])
async def test_custom_remote_preserves_policy_model_and_served_identity(model):
    """Actual HTTP formatting contract; fixture responses do not prove model availability."""
    settings = get_settings()
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://ocr.example/v1",
            local_url=None,
            model=model,
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload["model"])
        return httpx.Response(
            200,
            json={
                "model": "served-fixture-model",
                "choices": [{"message": {"content": "# Actual response fixture"}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await submit_tiles(
            requests=[OCRRequest(tile_id="tile-model", tile_bytes=b"tile")],
            settings=settings,
            client=client,
        )
    assert seen == [model]
    assert result.markdown_chunks == ["# Actual response fixture"]
    assert result.batches[0].requested_model == model
    assert result.batches[0].served_model == "served-fixture-model"


@pytest.mark.parametrize(
    "payload",
    [
        {
            "choices": [
                {"finish_reason": "length", "message": {"content": "private-partial-output"}}
            ]
        },
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": "partial", "refusal": "private-refusal"},
                }
            ]
        },
        {"markdown": None},
        {"markdown": {"detail": "private-malformed-output"}},
        {"error": {"detail": "private-provider-error"}, "text": "partial"},
        ["private-nonobject-output"],
        b"private-invalid-json",
    ],
)
async def test_invalid_success_responses_never_publish_or_retry_the_same_request(
    payload,
    tmp_path,
    monkeypatch,
):
    settings = get_settings()
    settings = replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(settings.ocr, server_url="https://ocr.example/v1", local_url=None),
    )
    calls = 0
    sleeps = []
    progress = []
    preview = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(ocr_client_module, "_sleep", record_sleep)

    def handle(request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            200, **({"content": payload} if isinstance(payload, bytes) else {"json": payload})
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(OCRResponseError) as failure:
            await submit_tiles(
                requests=[OCRRequest("tile", b"tile")],
                settings=settings,
                client=client,
                on_progress=lambda done, total: progress.append((done, total)),
                on_preview=lambda event, data: preview.append(event),
            )
    assert "private-" not in str(failure.value)
    assert calls == 1 and sleeps == []
    assert progress == [] and preview == ["markdown-reset"]


async def test_incomplete_compatible_output_drains_siblings_before_returning(tmp_path):
    settings = get_settings()
    settings = replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(
            settings.ocr,
            server_url="https://ocr.example/v1",
            local_url=None,
            min_concurrency=2,
            max_concurrency=2,
        ),
    )
    sibling_started = asyncio.Event()
    sibling_drained = asyncio.Event()
    calls = []

    async def handle(request):
        payload = json.loads(request.content)
        encoded = payload["messages"][0]["content"][1]["image_url"]["url"].split(",", 1)[1]
        index = int(base64.b64decode(encoded))
        calls.append(index)
        if index == 0:
            await asyncio.wait_for(sibling_started.wait(), 2)
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "length", "message": {"content": "Partial"}}],
                },
            )
        sibling_started.set()
        try:
            await asyncio.Future()
        finally:
            sibling_drained.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(OCRResponseError, match="incomplete"):
            await asyncio.wait_for(
                submit_tiles(
                    requests=[OCRRequest(str(i), str(i).encode()) for i in range(3)],
                    settings=settings,
                    client=client,
                ),
                5,
            )
    assert set(calls) == {0, 1} and len(calls) == 2
    assert sibling_drained.is_set()


@pytest.mark.parametrize(
    "status,retry",
    [
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (422, False),
        (408, True),
        (409, True),
        (429, True),
        (500, True),
        (503, True),
    ],
)
async def test_compatible_http_retries_only_transient_failures(
    status, retry, tmp_path, monkeypatch
):
    settings = get_settings()
    settings = replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(settings.ocr, server_url="https://ocr.example/v1", local_url=None),
    )
    calls = 0
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(ocr_client_module, "_sleep", record_sleep)

    def handle(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(status, json={"error": "fixture-error"})
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "Complete invoice"}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        submission = submit_tiles(
            requests=[OCRRequest("tile", b"tile")],
            settings=settings,
            client=client,
        )
        if retry:
            result = await submission
            assert result.markdown_chunks == ["Complete invoice"]
            assert result.batches[0].attempts == 2
        else:
            with pytest.raises(RuntimeError, match="failover exhausted") as failure:
                await submission
            assert isinstance(failure.value.__cause__, httpx.HTTPStatusError)
            assert failure.value.__cause__.response.status_code == status
    assert calls == (2 if retry else 1)
    assert sleeps == ([3.0] if retry else [])


def test_extract_glm_openai_markdown_from_string_content() -> None:
    response = {"choices": [{"message": {"content": "# Parsed"}}]}
    assert extract_glm_openai_markdown(response) == "# Parsed"


def test_extract_glm_openai_markdown_from_content_list() -> None:
    response = {
        "choices": [
            {
                "message": {
                    "content": [
                        {"type": "text", "text": "Line 1"},
                        {"type": "text", "text": "Line 2"},
                    ]
                }
            }
        ]
    }
    assert extract_glm_openai_markdown(response) == "Line 1\nLine 2"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"markdown": "Top-level markdown"}, "Top-level markdown"),
        ({"data": {"result": {"content": "Nested content"}}}, "Nested content"),
        ({"result": [{"text": "From list"}]}, "From list"),
    ],
)
def test_extract_glm_maas_markdown_common_response_shapes(
    payload: dict[str, object], expected: str
) -> None:
    assert extract_glm_maas_markdown(payload) == expected


def test_resolve_ocr_backend_produces_contract_v2_fields() -> None:
    runtime = resolve_ocr_backend(get_settings())
    assert runtime.backend_id
    assert runtime.backend_mode in {"openai-compatible", "maas"}
    assert runtime.hardware_path
    assert runtime.fallback_chain
    assert runtime.fallback_chain[0] == runtime.backend_id
    assert runtime.reason_codes
    assert runtime.reevaluate_after_s >= 1


def test_resolve_ocr_backend_local_auto_uses_gpu_when_available() -> None:
    settings = get_settings()
    mutated = replace(settings, ocr=replace(settings.ocr, local_url="http://localhost:8001/v1"))
    snapshot = HardwareCapabilitySnapshot(
        os_platform="linux",
        architecture="x86_64",
        cpu_physical_cores=8,
        cpu_logical_cores=16,
        memory_total_mb=64000,
        memory_available_mb=32000,
        gpu_devices=(
            GPUDeviceCapability(
                index=0,
                vendor="nvidia",
                name="A100",
                memory_total_mb=40536,
                driver_version="550.54.15",
                runtime_version="12.4",
            ),
        ),
        detection_sources=("nvidia-smi",),
        detection_warnings=(),
    )
    runtime = resolve_ocr_backend(mutated, capabilities=snapshot)
    assert runtime.hardware_path == "gpu"
    assert runtime.backend_id.endswith("-local-openai")
    assert "policy.local.gpu-preferred" in runtime.reason_codes


@pytest.mark.asyncio
async def test_probe_ocr_backend_exposes_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_local_service_ready(monkeypatch)
    probe = await probe_ocr_backend(settings=get_settings())
    assert probe.endpoint
    assert probe.model
    assert "supports_submit" in probe.capabilities
    assert "supports_health" in probe.capabilities
    assert "reason_codes" in probe.capabilities
    assert "reevaluate_after_s" in probe.capabilities


@pytest.mark.asyncio
async def test_healthcheck_ocr_backend_treats_reachable_4xx_as_healthy() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(405))
    async with httpx.AsyncClient(transport=transport) as client:
        health = await healthcheck_ocr_backend(settings=get_settings(), client=client)
    assert health.healthy is True
    assert health.status_code == 405


@pytest.mark.asyncio
async def test_submit_tiles_glm_maas_contract_and_telemetry() -> None:
    settings = get_settings()
    maas_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://open.bigmodel.cn/api/paas/v4/layout_parsing",
            local_url=None,
            api_key="test-maas-key",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    requests = [
        OCRRequest(tile_id="tile-001", tile_bytes=b"tile-one"),
        OCRRequest(tile_id="tile-002", tile_bytes=b"tile-two"),
    ]
    seen_urls: list[str] = []
    seen_auth_headers: list[str | None] = []
    seen_models: list[object] = []
    seen_files: list[object] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_urls.append(str(request.url))
        seen_auth_headers.append(request.headers.get("Authorization"))
        if isinstance(body, dict):
            seen_models.append(body.get("model"))
            seen_files.append(body.get("file"))
        else:
            seen_models.append(None)
            seen_files.append(None)
        idx = len(seen_urls)
        return httpx.Response(
            200,
            json={
                "id": f"task-{idx}",
                "request_id": f"maas-{idx}",
                "model": "GLM-OCR",
                "md_results": f"# tile {idx}",
                "layout_details": [],
            },
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=requests, settings=maas_settings, client=client)

    assert result.backend.backend_mode == "maas"
    assert result.backend.backend_id == "glm-ocr-maas"
    assert result.markdown_chunks == ["# tile 1", "# tile 2"]
    assert len(result.batches) == 2
    assert [batch.request_id for batch in result.batches] == ["maas-1", "maas-2"]
    assert len(seen_urls) == 2
    assert seen_urls == ["https://open.bigmodel.cn/api/paas/v4/layout_parsing"] * 2
    assert seen_auth_headers == ["Bearer test-maas-key"] * 2
    assert seen_models == ["glm-ocr", "glm-ocr"]
    for file_value in seen_files:
        assert isinstance(file_value, str)
        assert file_value.startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_submit_tiles_glm_maas_retries_5xx_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    maas_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://open.bigmodel.cn/api/paas/v4/layout_parsing",
            local_url=None,
            api_key="test-maas-key",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    request = OCRRequest(tile_id="tile-001", tile_bytes=b"tile-retry")
    attempt_count = 0
    slept: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("app.ocr_client._sleep", _fake_sleep)

    def _handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(
            200, json={"task_id": "maas-ok", "data": {"result": {"content": "Recovered"}}}
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=[request], settings=maas_settings, client=client)

    assert attempt_count == 2
    assert slept == [3.0]
    assert result.markdown_chunks == ["Recovered"]
    assert len(result.batches) == 1
    assert result.batches[0].attempts == 2
    assert result.batches[0].request_id == "maas-ok"


@pytest.mark.asyncio
async def test_submit_tiles_local_openai_keeps_configured_served_model_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            api_key="should-not-be-sent-for-local",
            model="olmOCR-2-7B-1025-FP8",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    request = OCRRequest(tile_id="tile-local-001", tile_bytes=b"tile-local")
    seen_url: str | None = None
    seen_auth: str | None = None
    seen_model: object = None

    def _handler(http_request: httpx.Request) -> httpx.Response:
        nonlocal seen_url, seen_auth, seen_model
        seen_url = str(http_request.url)
        seen_auth = http_request.headers.get("Authorization")
        payload = json.loads(http_request.content.decode("utf-8"))
        if isinstance(payload, dict):
            seen_model = payload.get("model")
        return httpx.Response(200, json={"choices": [{"message": {"content": "local-ocr"}}]})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=[request], settings=local_settings, client=client)

    assert seen_url == "http://localhost:8001/v1/chat/completions"
    assert seen_auth is None
    assert seen_model == "olmOCR-2-7B-1025-FP8"
    assert result.markdown_chunks == ["local-ocr"]
    assert len(result.batches) == 1
    assert result.local_service is not None
    assert result.local_service["action"] == "reused"


@pytest.mark.asyncio
async def test_submit_tiles_local_glm_alias_fallback_on_model_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="zai-org/GLM-4.1V-9B-Thinking",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    request = OCRRequest(tile_id="tile-local-002", tile_bytes=b"tile-local")
    slept: list[float] = []
    seen_models: list[str] = []

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("app.ocr_client._sleep", _fake_sleep)

    def _handler(http_request: httpx.Request) -> httpx.Response:
        payload = json.loads(http_request.content.decode("utf-8"))
        model_value = ""
        if isinstance(payload, dict):
            maybe_model = payload.get("model")
            if isinstance(maybe_model, str):
                model_value = maybe_model
                seen_models.append(maybe_model)
        if len(seen_models) == 1:
            return httpx.Response(
                404,
                json={"error": {"message": f"model {model_value} does not exist"}},
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "alias-ok"}}]})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=[request], settings=local_settings, client=client)

    assert len(seen_models) >= 2
    assert seen_models[0] == "zai-org/GLM-4.1V-9B-Thinking"
    assert seen_models[1] == "GLM-4.1V-9B-Thinking"
    assert slept == []
    assert result.markdown_chunks == ["alias-ok"]
    assert result.batches[0].attempts == 1


@pytest.mark.asyncio
async def test_submit_tiles_local_openai_extracts_content_list_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    request = OCRRequest(tile_id="tile-local-content-list", tile_bytes=b"tile-local")

    def _handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "Line 1"},
                                {"type": "text", "text": "Line 2"},
                            ]
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=[request], settings=local_settings, client=client)

    assert result.markdown_chunks == ["Line 1\nLine 2"]


@pytest.mark.asyncio
async def test_submit_tiles_openai_results_entry_accepts_text_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )
    request = OCRRequest(tile_id="tile-local-results-text", tile_bytes=b"tile-local")

    def _handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{"text": "Result text"}]})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=[request], settings=local_settings, client=client)

    assert result.markdown_chunks == ["Result text"]


@pytest.mark.asyncio
async def test_probe_ocr_backend_local_gpu_exposes_adaptive_tuning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=2,
            max_concurrency=8,
        ),
    )
    gpu_snapshot = HardwareCapabilitySnapshot(
        os_platform="linux",
        architecture="x86_64",
        cpu_physical_cores=16,
        cpu_logical_cores=32,
        memory_total_mb=128000,
        memory_available_mb=96000,
        gpu_devices=(
            GPUDeviceCapability(
                index=0,
                vendor="nvidia",
                name="A100",
                memory_total_mb=40536,
                driver_version="550.54.15",
                runtime_version="12.4",
            ),
            GPUDeviceCapability(
                index=1,
                vendor="nvidia",
                name="A100",
                memory_total_mb=40536,
                driver_version="550.54.15",
                runtime_version="12.4",
            ),
            GPUDeviceCapability(
                index=2,
                vendor="nvidia",
                name="A100",
                memory_total_mb=40536,
                driver_version="550.54.15",
                runtime_version="12.4",
            ),
        ),
        detection_sources=("nvidia-smi",),
        detection_warnings=(),
    )
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", lambda: gpu_snapshot)

    probe = await probe_ocr_backend(settings=local_settings)

    assert probe.backend.backend_id.endswith("-local-openai")
    assert probe.backend.hardware_path == "gpu"
    assert probe.capabilities["tuning_profile"] == "local-gpu-adaptive"
    assert probe.capabilities["min_concurrency"] == 2
    assert probe.capabilities["max_concurrency"] == 12
    aliases = probe.capabilities["model_aliases"]
    assert isinstance(aliases, list)
    assert "glm-ocr" in aliases
    assert isinstance(probe.capabilities["local_service"], dict)


@pytest.mark.asyncio
async def test_probe_ocr_backend_local_cpu_exposes_conservative_tuning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=2,
            max_concurrency=8,
        ),
    )
    cpu_snapshot = HardwareCapabilitySnapshot(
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
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", lambda: cpu_snapshot)

    probe = await probe_ocr_backend(settings=local_settings)

    assert probe.backend.backend_id.endswith("-local-openai")
    assert probe.backend.hardware_path == "cpu"
    assert probe.capabilities["tuning_profile"] == "local-cpu-conservative"
    assert probe.capabilities["min_concurrency"] == 1
    assert probe.capabilities["max_concurrency"] == 4
    assert isinstance(probe.capabilities["local_service"], dict)


@pytest.mark.asyncio
async def test_submit_tiles_local_cpu_retry_triggers_policy_reevaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=2,
        ),
    )
    cpu_snapshot = HardwareCapabilitySnapshot(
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
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", lambda: cpu_snapshot)

    slept: list[float] = []
    attempts = 0

    async def _fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("app.ocr_client._sleep", _fake_sleep)

    def _handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "cpu-ok"}}]})

    request = OCRRequest(tile_id="tile-local-cpu-001", tile_bytes=b"tile-local")
    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=[request], settings=local_settings, client=client)

    assert slept == [3.0]
    assert result.backend.hardware_path == "cpu"
    assert result.markdown_chunks == ["cpu-ok"]
    assert result.batches[0].attempts == 2
    assert result.reevaluate_policy is True
    assert result.reevaluation_reason_code == "policy.reeval.failure"


@pytest.mark.asyncio
async def test_submit_tiles_local_cpu_latency_uses_hysteresis_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_local_service_ready(monkeypatch)
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=2,
        ),
    )
    cpu_snapshot = HardwareCapabilitySnapshot(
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
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", lambda: cpu_snapshot)

    async def _fake_submit_batch(  # noqa: ANN001
        tile_batch,
        *,
        endpoint: str,
        headers,
        http_client,
        use_fp8: bool,
        backend_mode: str,
        backend_id: str,
        capacity,
    ):
        del endpoint, headers, http_client, use_fp8, backend_mode, backend_id, capacity
        tile_ids = tuple(tile.tile_id for tile in tile_batch)
        telemetry = ocr_client_module.OCRBatchTelemetry(
            tile_ids=tile_ids,
            latency_ms=25_000,
            status_code=200,
            request_id="req-latency",
            payload_bytes=1024,
            attempts=1,
        )
        return ocr_client_module._BatchResult(
            tile_ids=tile_ids,
            markdown=["cpu-ok" for _ in tile_ids],
            telemetry=telemetry,
        )

    monkeypatch.setattr(ocr_client_module, "_submit_batch", _fake_submit_batch)

    request = OCRRequest(tile_id="tile-local-cpu-latency", tile_bytes=b"tile-local")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    ) as client:
        first = await submit_tiles(requests=[request], settings=local_settings, client=client)
        second = await submit_tiles(requests=[request], settings=local_settings, client=client)

    assert first.reevaluate_policy is True
    assert first.reevaluation_reason_code == "policy.reeval.latency"
    assert second.reevaluate_policy is False
    assert second.reevaluation_reason_code == "policy.reeval.suppressed.cooldown"
    assert second.autotune is not None
    assert second.autotune.policy_suppression_count >= 1
    assert second.autotune.policy_cooldown_suppression_count >= 1


@pytest.mark.asyncio
async def test_submit_tiles_failover_from_local_to_remote_on_unhealthy_local(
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
    cpu_snapshot = HardwareCapabilitySnapshot(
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
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", lambda: cpu_snapshot)
    _mock_local_service_unhealthy(monkeypatch, reason="startup-timeout", status_code=503)

    seen_urls: list[str] = []
    seen_auth: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_auth.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "remote-ok"}}]})

    request = OCRRequest(tile_id="tile-failover-001", tile_bytes=b"tile")
    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await submit_tiles(requests=[request], settings=failover_settings, client=client)

    assert result.backend.backend_id.endswith("-remote-openai")
    assert result.markdown_chunks == ["remote-ok"]
    assert seen_urls == ["https://remote.example.com/api/chat/completions"]
    assert seen_auth == ["Bearer remote-key"]
    assert result.failover_events
    first_event = result.failover_events[0]
    assert first_event.event == "backend_failed"
    assert first_event.reason_code == "runtime.failover.local-unhealthy"
    assert first_event.next_backend_id == "glm-ocr-remote-openai"
    assert first_event.status_code == 503
    assert result.failover_events[-1].event == "backend_selected"
    assert result.failover_events[-1].reason_code == "runtime.failover.promoted"


async def test_cancellation_bounds_encoding_and_drains_inflight_ocr(monkeypatch):
    settings = get_settings()
    settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            server_url="https://ocr.example/v1",
            local_url=None,
            min_concurrency=2,
            max_concurrency=2,
        ),
    )
    two_inflight = asyncio.Event()
    encoded = []
    encode_request = ocr_client_module._encode_request

    def record_encoding(request, settings):
        encoded.append(request.tile_id)
        return encode_request(request, settings)

    monkeypatch.setattr(ocr_client_module, "_encode_request", record_encoding)
    active = set()

    async def handle(request):
        active.add(request)
        if len(active) == 2:
            two_inflight.set()
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        existing_tasks = asyncio.all_tasks()
        job = asyncio.create_task(
            submit_tiles(
                requests=[OCRRequest(str(i), b"tile") for i in range(128)],
                settings=settings,
                client=client,
            )
        )
        try:
            await asyncio.wait_for(two_inflight.wait(), 2)
            assert encoded == ["0", "1"]
            # One submission, two workers, and two cancellation-drained HTTP
            # tasks; task count remains bounded by concurrency, not tile count.
            assert len(asyncio.all_tasks() - existing_tasks) == 5
        finally:
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        assert not active and not client.is_closed
        assert not asyncio.all_tasks() - existing_tasks


@pytest.mark.asyncio
async def test_submit_tiles_failover_skips_open_circuit_backend(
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
    cpu_snapshot = HardwareCapabilitySnapshot(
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
    monkeypatch.setattr("app.ocr_client.get_host_capabilities", lambda: cpu_snapshot)

    local_attempts = 0

    class _UnhealthyStatus:
        healthy = False
        action = "start-failed"
        reason = "startup-timeout"

        def to_dict(self) -> dict[str, object]:
            return {
                "enabled": True,
                "endpoint": "http://localhost:8001/v1",
                "healthy": False,
                "action": "start-failed",
                "reason": "startup-timeout",
            }

    async def _fake_ensure_local_ocr_service(**_: object) -> _UnhealthyStatus:
        nonlocal local_attempts
        local_attempts += 1
        return _UnhealthyStatus()

    monkeypatch.setattr("app.ocr_client.ensure_local_ocr_service", _fake_ensure_local_ocr_service)

    request = OCRRequest(tile_id="tile-circuit-001", tile_bytes=b"tile")

    def _handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "remote-ok"}}]})

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        first = await submit_tiles(requests=[request], settings=failover_settings, client=client)
        second = await submit_tiles(requests=[request], settings=failover_settings, client=client)
        third = await submit_tiles(requests=[request], settings=failover_settings, client=client)

    assert first.backend.backend_id.endswith("-remote-openai")
    assert second.backend.backend_id.endswith("-remote-openai")
    assert third.backend.backend_id.endswith("-remote-openai")
    assert local_attempts == 2
    skip_events = [event for event in third.failover_events if event.event == "backend_skipped"]
    assert skip_events
    assert skip_events[0].reason_code == "runtime.failover.circuit-open"
    assert skip_events[0].circuit_open is True


@pytest.mark.asyncio
async def test_healthcheck_local_backend_returns_local_service_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    local_settings = replace(
        settings,
        ocr=replace(
            settings.ocr,
            local_url="http://localhost:8001/v1",
            model="glm-ocr",
            min_concurrency=1,
            max_concurrency=1,
        ),
    )

    class _UnhealthyStatus:
        healthy = False
        action = "start-failed"
        reason = "startup-timeout"

        def to_dict(self) -> dict[str, object]:
            return {
                "enabled": True,
                "endpoint": "http://localhost:8001/v1",
                "healthy": False,
                "action": "start-failed",
                "reason": "startup-timeout",
                "launch_attempts": 2,
                "restart_count": 1,
            }

    async def _fake_ensure_local_ocr_service(**_: object) -> _UnhealthyStatus:
        return _UnhealthyStatus()

    monkeypatch.setattr("app.ocr_client.ensure_local_ocr_service", _fake_ensure_local_ocr_service)

    health = await healthcheck_ocr_backend(settings=local_settings)
    assert health.healthy is False
    assert health.reason_code == "local-service-unhealthy"
    assert health.local_service is not None
    assert health.local_service["action"] == "start-failed"


@pytest.mark.asyncio
@pytest.mark.skipif(not OLMOCR_API_KEY, reason="Requires real OCR API key")
async def test_real_ocr_api_single_image():
    """Test with real OCR API using a real image."""
    settings = get_settings()

    # Create a real test image
    test_image = create_real_test_image(text="Hello OCR API")

    # Create OCR request
    request = OCRRequest(tile_id="test_tile_001", tile_bytes=test_image)

    # Submit to real OCR API
    result = await submit_tiles(requests=[request], settings=settings)

    # Verify real response
    assert len(result.batches) == 1
    assert len(result.markdown_chunks) == 1

    # The real OCR should detect some text
    markdown = result.markdown_chunks[0]
    assert len(markdown) > 0
    # Real OCR might detect "Hello" or "OCR" or "API" from our test image
    # but we can't predict exact output


@pytest.mark.asyncio
@pytest.mark.skipif(not OLMOCR_API_KEY, reason="Requires real OCR API key")
async def test_real_ocr_api_multiple_images():
    """Test with real OCR API using multiple real images."""
    settings = get_settings()

    # Create multiple real test images
    requests = []
    for i in range(3):
        test_image = create_real_test_image(text=f"Page {i + 1}")
        requests.append(OCRRequest(tile_id=f"tile_{i:03d}", tile_bytes=test_image))

    # Submit to real OCR API
    result = await submit_tiles(requests=requests, settings=settings)

    # Verify real response
    assert len(result.batches) == 3
    assert len(result.markdown_chunks) == 3

    # Each section should have some content from real OCR
    for section in result.markdown_chunks:
        assert len(section) > 0


@pytest.mark.asyncio
@pytest.mark.skipif(not OLMOCR_API_KEY, reason="Requires real OCR API key")
async def test_real_ocr_api_with_actual_webpage_screenshot(tmp_path, monkeypatch):
    """Test with a real screenshot from an actual website."""
    settings = get_settings()

    from dataclasses import asdict, replace
    from bs4 import BeautifulSoup
    from app import capture

    # Exercise the supported viewport-only capture path, with verified CfT,
    # fonts and public-only connection enforcement. Retain its actual evidence.
    active = replace(
        settings,
        NETWORK_PRIVATE_CIDRS=(),
        NETWORK_TRUSTED_OWNERS=(),
        NETWORK_TRUST_LOCAL_OPERATOR=False,
    )
    monkeypatch.setattr(capture, "get_settings", lambda: active)
    captured = await capture.capture_tiles(
        capture.CaptureConfig(url="https://example.com", viewport_height=900, device_scale_factor=1)
    )
    assert captured.tiles and captured.manifest.cft_pin_verified
    assert captured.manifest.browser_transport == "cdp"
    assert captured.dom_snapshot and b"Example Domain" in captured.dom_snapshot
    # The current site's title is in <head>, while the viewport shows an icon
    # and multilingual paragraphs. Bind the OCR oracle to visible body input,
    # not to an obsolete assumption that the document title is a heading.
    document = BeautifulSoup(captured.dom_snapshot, "html.parser")
    paragraph = next(
        (
            node.get_text(" ", strip=True)
            for node in document.select("body p")
            if node.get_text(" ", strip=True).startswith("This domain is for use")
        ),
        None,
    )
    assert paragraph is not None
    with (tmp_path / "capture-manifest.json").open("x") as handle:
        json.dump(asdict(captured.manifest), handle, indent=2)
    screenshot_bytes = captured.tiles[0].png_bytes
    with (tmp_path / "ocr-input.png").open("xb") as handle:
        handle.write(screenshot_bytes)

    # Submit real screenshot to OCR
    request = OCRRequest(tile_id="real_webpage_001", tile_bytes=screenshot_bytes)

    result = await submit_tiles(requests=[request], settings=settings)
    with (tmp_path / "ocr-evidence.json").open("x") as handle:
        json.dump(
            {
                "batches": [asdict(batch) for batch in result.batches],
                "markdown": result.markdown_chunks,
            },
            handle,
            indent=2,
        )

    # Verify real response
    assert len(result.batches) == 1
    assert len(result.markdown_chunks) == 1

    # Real OCR should detect content from example.com
    markdown = result.markdown_chunks[0]
    assert len(markdown) > 0
    expected = " ".join(paragraph.casefold().split())
    actual = " ".join(markdown.casefold().split())
    assert expected in actual
    for bad in (
        "",
        "# Example Domain",
        actual.replace("documentation examples", "fabricated nonsense"),
    ):
        with pytest.raises(AssertionError):
            assert expected in " ".join(bad.casefold().split())


@pytest.mark.asyncio
@pytest.mark.skipif(not OLMOCR_API_KEY, reason="Requires real OCR API key")
async def test_real_ocr_api_error_handling():
    """Test error handling with real OCR API."""
    settings = get_settings()

    # Create an invalid image (too small, might cause issues)
    tiny_image = create_real_test_image(width=1, height=1)

    request = OCRRequest(tile_id="tiny_tile", tile_bytes=tiny_image)

    # Submit to real OCR API - might fail or return empty
    result = await submit_tiles(requests=[request], settings=settings)

    # Should handle gracefully even with weird input
    assert len(result.batches) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not OLMOCR_API_KEY, reason="Requires real OCR API key")
async def test_real_ocr_api_concurrent_requests():
    """Test concurrent requests to real OCR API."""
    settings = get_settings()

    # Create multiple images for concurrent processing
    requests = []
    for i in range(5):
        test_image = create_real_test_image(width=1280, height=720, text=f"Concurrent Test {i}")
        requests.append(OCRRequest(tile_id=f"concurrent_{i:03d}", tile_bytes=test_image))

    # Submit all at once - tests real concurrency handling
    result = await submit_tiles(requests=requests, settings=settings)

    # Verify all were processed
    assert len(result.batches) == 5
    assert len(result.markdown_chunks) == 5

    # All should have content
    for section in result.markdown_chunks:
        assert len(section) > 0


def test_build_payload_selects_prompt_template_by_model() -> None:
    tile_glm = ocr_client_module._EncodedTile(
        tile_id="t1",
        image_b64="YWJj",
        size_bytes=4,
        model="GLM-OCR-Local-OpenAI",
    )
    glm_payload = ocr_client_module._build_payload(
        [tile_glm],
        use_fp8=False,
        backend_mode="openai-compatible",
        backend_id="glm-ocr-local-openai",
    )
    glm_text = glm_payload["messages"][0]["content"][0]["text"]
    assert glm_text == ocr_client_module.GLM_DEFAULT_PROMPT
    assert "primary_language" not in glm_text

    tile_olm = ocr_client_module._EncodedTile(
        tile_id="t2",
        image_b64="YWJj",
        size_bytes=4,
        model="olmOCR-2-7B-1025-FP8",
    )
    olm_payload = ocr_client_module._build_payload(
        [tile_olm],
        use_fp8=True,
        backend_mode="openai-compatible",
        backend_id="olmocr-remote-openai",
        endpoint="https://api.deepinfra.com/v1/openai",
    )
    olm_text = olm_payload["messages"][0]["content"][0]["text"]
    assert olm_text == ocr_client_module.OLMOCR_V4_YAML_PROMPT
    assert olm_payload["model"] == "allenai/olmOCR-2-7B-1025"


@pytest.mark.parametrize("alias,mode,model,endpoint", NATIVE_CASES)
async def test_native_preview_arrives_before_completion_and_preserves_source_order(
    alias, mode, model, endpoint
):
    """A later tile can be read while the first request is still in flight."""
    settings = _native_settings(alias)
    images = [create_real_test_image(width=256, height=192, text=str(i)) for i in range(2)]
    requests = [
        OCRRequest(tile_id="source-first", tile_bytes=images[0]),
        OCRRequest(tile_id="source-second", tile_bytes=images[1]),
    ]
    release_first = asyncio.Event()
    preview_ready = asyncio.Event()
    events = []

    def preview(event, payload):
        events.append((event, payload.copy()))
        if event == "markdown-chunk":
            preview_ready.set()

    async def handle(request):
        assert str(request.url) == endpoint
        image = _native_image(json.loads(request.content), mode)
        if image == images[0]:
            await release_first.wait()
            text = "# First source"
        else:
            assert image == images[1]
            text = "# Second source"
        return httpx.Response(200, json=_native_response(mode, model, text))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        job = asyncio.create_task(
            submit_tiles(requests=requests, settings=settings, client=client, on_preview=preview)
        )
        try:
            await asyncio.wait_for(preview_ready.wait(), 2)
            assert not job.done()
            assert events[0][0] == "markdown-reset"
            assert events[0][1]["backend_attempt"] == 1
            assert events[0][1]["total"] == 2
            assert events[1][0] == "markdown-chunk"
            assert events[1][1]["request_index"] == 1
            assert events[1][1]["tile_id"] == "source-second"
            assert events[1][1]["markdown"] == "# Second source"
            release_first.set()
            result = await asyncio.wait_for(job, 2)
        finally:
            release_first.set()
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    chunks = [payload for event, payload in events if event == "markdown-chunk"]
    assert [chunk["request_index"] for chunk in chunks] == [1, 0]
    assert all(chunk["backend_id"] == result.backend.backend_id for chunk in chunks)
    assert all(chunk["backend_attempt"] == 1 and chunk["total"] == 2 for chunk in chunks)
    assert all(chunk["truncated"] is False for chunk in chunks)
    assert result.markdown_chunks == ["# First source", "# Second source"]


async def test_preview_limits_tiles_and_utf8_bytes_without_truncating_final_output():
    settings = _native_settings("luna")
    texts = ["a" * 8192, "b" * 8193, "🙂" * 3000]
    images = [create_real_test_image(width=256, height=192, text=str(i)) for i in range(65)]
    requests = [
        OCRRequest(tile_id=f"source-{i}", tile_bytes=image) for i, image in enumerate(images)
    ]
    events = []

    def handle(request):
        index = images.index(_native_image(json.loads(request.content), "openai-responses"))
        return httpx.Response(
            200, json=_native_response("openai-responses", "gpt-6-luna", texts[index % 3])
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await submit_tiles(
            requests=requests,
            settings=settings,
            client=client,
            on_preview=lambda event, payload: events.append((event, payload.copy())),
        )

    assert events[0][0] == "markdown-reset"
    assert events[0][1]["max_tiles"] == 64
    assert events[0][1]["max_tile_bytes"] == 8192
    chunks = [payload for event, payload in events if event == "markdown-chunk"]
    assert len(chunks) == 64
    assert {chunk["request_index"] for chunk in chunks} == set(range(64))
    for chunk in chunks:
        index = chunk["request_index"]
        original = texts[index % 3]
        assert chunk["tile_id"] == requests[index].tile_id
        assert chunk["total"] == 65
        assert len(chunk["markdown"].encode("utf-8")) <= 8192
        assert original.startswith(chunk["markdown"])
        assert chunk["truncated"] == (len(original.encode("utf-8")) > 8192)
    assert result.markdown_chunks == [texts[index % 3] for index in range(65)]


async def test_cancelling_preview_drains_pending_requests_and_stops_publication():
    settings = _native_settings("luna")
    images = [create_real_test_image(width=256, height=192, text=str(i)) for i in range(2)]
    preview_ready = asyncio.Event()
    pending_started = asyncio.Event()
    pending_drained = asyncio.Event()
    events = []

    def preview(event, payload):
        events.append((event, payload.copy()))
        if event == "markdown-chunk":
            preview_ready.set()

    async def handle(request):
        image = _native_image(json.loads(request.content), "openai-responses")
        if image == images[0]:
            return httpx.Response(
                200, json=_native_response("openai-responses", "gpt-6-luna", "# Provisional")
            )
        assert image == images[1]
        pending_started.set()
        try:
            await asyncio.Future()
        finally:
            pending_drained.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        job = asyncio.create_task(
            submit_tiles(
                requests=[
                    OCRRequest("ready-source", images[0]),
                    OCRRequest("pending-source", images[1]),
                ],
                settings=settings,
                client=client,
                on_preview=preview,
            )
        )
        try:
            await asyncio.wait_for(preview_ready.wait(), 2)
            await asyncio.wait_for(pending_started.wait(), 2)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        finally:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    assert pending_drained.is_set()
    assert [event for event, _ in events] == ["markdown-reset", "markdown-chunk"]
    assert events[-1][1]["tile_id"] == "ready-source"
    before = list(events)
    await asyncio.sleep(0)
    assert events == before


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_focr_preview_waits_for_actual_batch_output(monkeypatch, outcome):
    from app.focr import FocrBatchResult, FocrError

    base = get_settings()
    settings = replace(base, ocr=replace(base.ocr, backend="focr", model="unlimited-ocr"))
    started = asyncio.Event()
    release = asyncio.Event()
    drained = asyncio.Event()
    events = []
    requests = [OCRRequest("first-source", b"first"), OCRRequest("second-source", b"second")]

    async def batch(**kwargs):
        assert kwargs["requests"] is requests
        assert kwargs["model"] == "unlimited-ocr"
        started.set()
        try:
            await release.wait()
            if outcome == "failure":
                raise FocrError("controlled batch failure")
            return FocrBatchResult(["# First", "# Second"], {"fixture": True})
        finally:
            drained.set()

    monkeypatch.setattr("app.focr.run_focr_batch", batch)
    job = asyncio.create_task(
        submit_tiles(
            requests=requests,
            settings=settings,
            on_preview=lambda event, payload: events.append((event, payload.copy())),
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not job.done()
        assert [event for event, _ in events] == ["markdown-reset"]
        assert events[0][1]["backend_id"] == "focr"
        if outcome == "cancel":
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        elif outcome == "failure":
            release.set()
            with pytest.raises(FocrError, match="controlled batch failure"):
                await asyncio.wait_for(job, 2)
        else:
            release.set()
            result = await asyncio.wait_for(job, 2)
            assert result.markdown_chunks == ["# First", "# Second"]
    finally:
        release.set()
        if not job.done():
            job.cancel()
        await asyncio.gather(job, return_exceptions=True)

    assert drained.is_set()
    chunks = [payload for event, payload in events if event == "markdown-chunk"]
    if outcome == "success":
        assert [chunk["request_index"] for chunk in chunks] == [0, 1]
        assert [chunk["tile_id"] for chunk in chunks] == ["first-source", "second-source"]
        assert [chunk["markdown"] for chunk in chunks] == ["# First", "# Second"]
        assert all(
            chunk["backend_id"] == "focr" and chunk["backend_attempt"] == 1 for chunk in chunks
        )
    else:
        assert chunks == []


async def test_empty_submission_does_not_publish_preview():
    events = []
    result = await submit_tiles(
        requests=[],
        settings=_native_settings("luna"),
        on_preview=lambda event, payload: events.append((event, payload)),
    )
    assert result.markdown_chunks == []
    assert events == []


@pytest.mark.parametrize("publication", ["preview", "checkpoint"])
async def test_preview_publication_failure_takes_precedence_over_concurrent_provider_failure(
    monkeypatch,
    publication,
):
    settings = _native_settings("luna")
    images = [create_real_test_image(width=256, height=192, text=str(i)) for i in range(2)]
    ready = asyncio.Event()
    release = asyncio.Event()
    started = 0
    published = []
    completed = 0
    both_completed = asyncio.Event()
    original_submit = ocr_client_module.submit_remote_tile

    async def complete_together(**kwargs):
        # Admission cleanup can finish on different executor turns. Align the
        # actual adapter outcomes so both intended worker failures occur before
        # TaskGroup cancellation; a merely pending preview is not a failure.
        nonlocal completed
        try:
            outcome = await original_submit(**kwargs)
        except ocr_client_module.RemoteOCRError as exc:
            outcome = exc
        completed += 1
        if completed == 2:
            both_completed.set()
        await both_completed.wait()
        if isinstance(outcome, ocr_client_module.RemoteOCRError):
            raise outcome
        return outcome

    monkeypatch.setattr(ocr_client_module, "submit_remote_tile", complete_together)

    def preview(event, payload):
        if event == "markdown-chunk":
            published.append(payload["tile_id"])
            raise RuntimeError("controlled publication failure")

    class BrokenCheckpointStore(_MemoryOCRCheckpoints):
        async def save(self, **kwargs):
            raise RuntimeError("controlled checkpoint failure")

    def record_provider_failure(*args):
        raise AssertionError("A concurrent preview failure must prevent provider failover")

    monkeypatch.setattr(
        ocr_client_module._circuit_breaker, "record_failure", record_provider_failure
    )

    async def handle(request):
        nonlocal started
        image = _native_image(json.loads(request.content), "openai-responses")
        started += 1
        if started == 2:
            ready.set()
        await release.wait()
        if image == images[0]:
            return httpx.Response(200, json={"status": "incomplete", "output": []})
        assert image == images[1]
        return httpx.Response(
            200, json=_native_response("openai-responses", "gpt-6-luna", "# Source")
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        job = asyncio.create_task(
            submit_tiles(
                requests=[
                    OCRRequest("provider", images[0]),
                    OCRRequest("publisher", images[1]),
                ],
                settings=settings,
                client=client,
                on_preview=preview if publication == "preview" else None,
                checkpoint_store=BrokenCheckpointStore() if publication == "checkpoint" else None,
            )
        )
        try:
            await asyncio.wait_for(ready.wait(), 2)
            release.set()
            expected = (
                ocr_client_module.OCRPreviewError
                if publication == "preview"
                else OCRCheckpointError
            )
            with pytest.raises(expected):
                await asyncio.wait_for(job, 2)
        finally:
            release.set()
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
    assert published == (["publisher"] if publication == "preview" else [])


async def test_ocr_global_budget_across_processes_and_fifty_tiles(tmp_path):
    """Two actual Python processes send fifty HTTP requests through one budget."""
    active = peak = completed = 0
    overlapping = asyncio.Event()
    connections = set()

    async def handle(reader, writer):
        nonlocal active, peak, completed
        task = asyncio.current_task()
        connections.add(task)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            payload = json.loads(await reader.readexactly(length))
            assert payload["model"] == "gpt-6-luna"
            active += 1
            peak = max(peak, active)
            if active >= 2:
                overlapping.set()
            try:
                await asyncio.wait_for(overlapping.wait(), 15)
                await asyncio.sleep(0.02)
            finally:
                active -= 1
            body = json.dumps(_native_response("openai-responses", "gpt-6-luna", "# Tile")).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
            completed += 1
        finally:
            writer.close()
            await writer.wait_closed()
            connections.discard(task)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    address = server.sockets[0].getsockname()
    image = base64.b64encode(create_real_test_image(width=64, height=64)).decode()
    program = """
import asyncio, base64, json, sys
from dataclasses import replace
from pathlib import Path
from app.ocr_client import OCRRequest, submit_tiles
from app.settings import get_settings
base = get_settings()
settings = replace(base,
    storage=replace(base.storage, db_path=Path(sys.argv[1])),
    ocr=replace(base.ocr, local_url=None, remote_provider='openai', model='gpt-6-luna',
        min_concurrency=2, max_concurrency=2, global_max_concurrency=2,
        remote=replace(base.ocr.remote, transport='httpx', openai_api_key='owned-fixture',
            openai_base_url=sys.argv[2])))
async def main():
    image = base64.b64decode(sys.argv[3])
    jobs = await asyncio.gather(*(
        submit_tiles(requests=[OCRRequest(f'{j}-{i}', image) for i in range(5)], settings=settings)
        for j in range(5)))
    assert all(result.markdown_chunks == ['# Tile'] * 5 for result in jobs)
    print(json.dumps({'completed': sum(len(result.markdown_chunks) for result in jobs)}))
asyncio.run(main())
"""
    children = []
    try:
        for _ in range(2):
            children.append(
                await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    program,
                    str(tmp_path / "runs.db"),
                    f"http://127.0.0.1:{address[1]}/v1",
                    image,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=Path(__file__).resolve().parents[1],
                )
            )
        results = await asyncio.wait_for(
            asyncio.gather(*(child.communicate() for child in children)), 45
        )
        for child, (stdout, stderr) in zip(children, results, strict=True):
            assert child.returncode == 0, stderr.decode()
            assert json.loads(stdout) == {"completed": 25}
        assert completed == 50 and peak == 2 and active == 0
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
            await child.wait()
        server.close()
        await server.wait_closed()
        for task in list(connections):
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)


def _shared_budget_settings(tmp_path, native):
    settings = _native_settings("luna") if native else get_settings()
    return replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(
            settings.ocr,
            server_url="https://ocr.example/v1",
            local_url=None,
            min_concurrency=1,
            max_concurrency=1,
            global_max_concurrency=1,
        ),
    )


@pytest.mark.parametrize("native", [False, True], ids=["compatible", "native"])
async def test_ocr_shared_slot_is_released_during_retry_backoff(tmp_path, monkeypatch, native):
    from app import remote_ocr

    settings = _shared_budget_settings(tmp_path, native)
    sleeping, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def sleep_in_backoff(delay):
        sleeping.set()
        await release.wait()

    if native:
        # Keep the capacity poller's sleep intact while gating provider backoff.
        monkeypatch.setattr(
            remote_ocr,
            "asyncio",
            SimpleNamespace(
                **{
                    **vars(asyncio),
                    "sleep": sleep_in_backoff,
                }
            ),
        )
    else:
        monkeypatch.setattr(ocr_client_module, "_sleep", sleep_in_backoff)

    async def handle(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        body = (
            _native_response("openai-responses", "gpt-6-luna", "# Complete")
            if native
            else {"choices": [{"message": {"content": "# Complete"}}]}
        )
        return httpx.Response(200, json=body)

    requests = [OCRRequest("tile", create_real_test_image(width=64, height=64))]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        first = asyncio.create_task(
            submit_tiles(requests=requests, settings=settings, client=client)
        )
        try:
            await asyncio.wait_for(sleeping.wait(), 5)
            second = await asyncio.wait_for(
                submit_tiles(requests=requests, settings=settings, client=client), 5
            )
            assert second.markdown_chunks == ["# Complete"] and not first.done()
            release.set()
            retried = await asyncio.wait_for(first, 5)
            assert retried.markdown_chunks == ["# Complete"]
            assert retried.batches[0].attempts == 2 and calls == 3
        finally:
            release.set()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)


@pytest.mark.parametrize("native", [False, True], ids=["compatible", "native"])
async def test_ocr_shared_slot_retained_until_cancelled_response_drains(tmp_path, native):
    from app.worker_capacity import SharedResourceCapacity

    settings = _shared_budget_settings(tmp_path, native)
    reading, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    competitor = SharedResourceCapacity(settings.storage.db_path, 1, resource="ocr")

    class GatedResponse(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await asyncio.Future()
            yield b"unreachable"

        async def aclose(self):
            closing.set()
            await release.wait()

    async def handle(request):
        return httpx.Response(200, stream=GatedResponse())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        pending = asyncio.create_task(
            submit_tiles(
                requests=[OCRRequest("tile", create_real_test_image(width=64, height=64))],
                settings=settings,
                client=client,
            )
        )
        try:
            await asyncio.wait_for(reading.wait(), 5)
            pending.cancel()
            await asyncio.wait_for(closing.wait(), 5)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
            assert await asyncio.to_thread(competitor.try_acquire) is None
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 5)
            lease = await asyncio.to_thread(competitor.try_acquire)
            assert lease is not None
            lease.close()
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await competitor.aclose()
