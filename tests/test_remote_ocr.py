"""Native provider HTTP contracts with controlled responses, not live model calls."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from pathlib import Path
import shutil
import traceback

import httpx
import pytest
from decouple import config

from app import remote_ocr
from app.remote_ocr import (
    RemoteOCRError,
    remote_client,
    remote_endpoint,
    remote_headers,
    remote_health_url,
    submit_remote_tile,
)
from app.settings import RemoteOCRSettings, get_settings

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
MODELS = {
    "openai-responses": "gpt-6-luna",
    "anthropic-messages": "claude-haiku-5-5",
    "gemini-interactions": "gemini-4-hydrogen",
}


@pytest.fixture
def settings():
    return replace(
        get_settings().ocr,
        api_key="generic-olm-key-must-not-leave",
        max_batch_bytes=20_000_000,
        remote=RemoteOCRSettings(
            openai_api_key="openai-test-key",
            anthropic_api_key="anthropic-test-key",
            gemini_api_key="gemini-test-key",
            transport="httpx",
            max_output_tokens=1234,
        ),
    )


def response_document(mode):
    common = {"id": "provider-response-id", "model": MODELS[mode]}
    if mode == "openai-responses":
        return {
            **common,
            "status": "completed",
            "output": [
                {"type": "reasoning", "summary": [{"text": "This is not the document"}]},
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": "# Read me"},
                        {"type": "output_text", "text": "Body."},
                    ],
                },
            ],
            "usage": {
                "input_tokens": 10,
                "output_tokens": 20,
                "total_tokens": 30,
                "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 2},
                "output_tokens_details": {"reasoning_tokens": 7},
            },
        }
    if mode == "anthropic-messages":
        return {
            **common,
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "This is not the document", "signature": "opaque"},
                {"type": "text", "text": "# Read me"},
                {"type": "text", "text": "Body."},
            ],
            "usage": {
                "input_tokens": 10,
                "output_tokens": 20,
                "cache_read_input_tokens": 4,
                "cache_creation_input_tokens": 2,
                "output_tokens_details": {"thinking_tokens": 7},
            },
        }
    return {
        **common,
        "status": "completed",
        "steps": [
            {"type": "thought", "summary": [{"type": "text", "text": "This is not the document"}]},
            {
                "type": "model_output",
                "content": [
                    {"type": "text", "text": "# Read me"},
                    {"type": "text", "text": "Body."},
                ],
            },
        ],
        "usage": {
            "total_input_tokens": 10,
            "total_output_tokens": 20,
            "total_thought_tokens": 7,
            "total_cached_tokens": 4,
            "total_tokens": 37,
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODELS)
async def test_native_wire_contract_and_credentials_are_isolated(settings, mode):
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(
            200, json=response_document(mode), headers={"x-request-id": "header-id"}
        )

    # Even an injected client must not add generic or another provider's secrets.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        auth=("bad-default-user", "bad-default-secret"),
        headers={
            "Authorization": "generic-default-key",
            "x-api-key": "wrong-anthropic",
            "x-goog-api-key": "wrong-gemini",
            "Cookie": "wrong-cookie",
            "Accept-Encoding": "gzip, br",
        },
    ) as client:
        result = await submit_remote_tile(
            tile_bytes=PNG, model=MODELS[mode], settings=settings, backend_mode=mode, client=client
        )
    assert len(requests) == 1
    request = requests[0]
    body = json.loads(request.content)
    assert request.method == "POST"
    assert request.headers["User-Agent"] == remote_ocr.USER_AGENT
    assert request.headers["Accept-Encoding"] == "identity"
    assert "cookie" not in request.headers
    assert "generic" not in str(request.headers)
    assert body["model"] == MODELS[mode]
    assert "temperature" not in body
    assert result.markdown == "# Read me\nBody."
    assert result.requested_model == result.served_model == MODELS[mode]
    assert result.request_id == "header-id"
    assert result.attempts == 1 and result.status_code == 200 and result.latency_ms >= 0
    assert result.payload_bytes == len(request.content)
    assert result.usage["input_tokens"] == 10 and result.usage["output_tokens"] == 20
    assert result.usage["reasoning_tokens"] == 7 and result.usage["cached_input_tokens"] == 4
    if mode == "openai-responses":
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["Authorization"] == "Bearer openai-test-key"
        assert "x-api-key" not in request.headers and "x-goog-api-key" not in request.headers
        text, image = body["input"][0]["content"]
        assert text == {"type": "input_text", "text": remote_ocr.OCR_PROMPT}
        assert image["type"] == "input_image"
        assert base64.b64decode(image["image_url"].split(",", 1)[1]) == PNG
        assert body["store"] is False and body["reasoning"] == {"effort": "low"}
        assert body["max_output_tokens"] == 1234 and result.usage["total_tokens"] == 30
    elif mode == "anthropic-messages":
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == "anthropic-test-key"
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert "authorization" not in request.headers and "x-goog-api-key" not in request.headers
        image, text = body["messages"][0]["content"]
        assert image["source"]["type"] == "base64" and image["source"]["media_type"] == "image/png"
        assert base64.b64decode(image["source"]["data"]) == PNG
        assert text == {"type": "text", "text": remote_ocr.OCR_PROMPT}
        assert body["max_tokens"] == 1234 and body["output_config"] == {"effort": "low"}
        assert result.usage["cache_creation_input_tokens"] == 2
        assert "total_tokens" not in result.usage
    else:
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/interactions"
        assert request.headers["x-goog-api-key"] == "gemini-test-key"
        assert request.headers["Api-Revision"] == "2026-05-20"
        assert "authorization" not in request.headers and "x-api-key" not in request.headers
        text, image = body["input"]
        assert text == {"type": "text", "text": remote_ocr.OCR_PROMPT}
        assert image["type"] == "image" and image["mime_type"] == "image/png"
        assert base64.b64decode(image["data"]) == PNG
        assert body["store"] is False
        assert body["generation_config"] == {"thinking_level": "low", "max_output_tokens": 1234}
        assert result.usage["total_tokens"] == 37


@pytest.mark.parametrize("mode", MODELS)
def test_provider_keys_never_fall_back_to_generic_olm_key(settings, mode):
    settings = replace(settings, remote=RemoteOCRSettings())
    with pytest.raises(RemoteOCRError, match="API key") as error:
        remote_headers(settings=settings, backend_mode=mode)
    assert f"{mode.split('-')[0].upper()}_API_KEY" in str(error.value)
    assert remote_health_url(settings=settings, backend_mode=mode).endswith("/models")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODELS)
@pytest.mark.parametrize(
    "key",
    [
        " ",
        "private-key\x00",
        "private-key\t",
        "private-key\r",
        "private-key\n",
        "private-key\x1f",
        "private-key\x7f",
        "private-key\u00e9",
        "private-key\u00a0",
    ],
)
async def test_invalid_provider_keys_fail_before_network_with_safe_env_error(settings, mode, key):
    provider = mode.split("-", 1)[0]
    settings = replace(settings, remote=replace(settings.remote, **{f"{provider}_api_key": key}))
    expected_error = f"Missing or invalid API key for {mode}; configure {provider.upper()}_API_KEY"
    with pytest.raises(RemoteOCRError) as preflight_error:
        remote_headers(settings=settings, backend_mode=mode)
    assert str(preflight_error.value) == expected_error

    async def unexpected(request):
        pytest.fail("Invalid provider credential reached the network")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
        with pytest.raises(RemoteOCRError) as submit_error:
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS[mode],
                settings=settings,
                backend_mode=mode,
                client=client,
            )
    assert str(submit_error.value) == expected_error
    assert submit_error.value.attempts == 0 and submit_error.value.status_code is None
    assert "private-key" not in "".join(traceback.format_exception(submit_error.value))


@pytest.mark.parametrize("mode", MODELS)
def test_printable_ascii_provider_keys_preserve_punctuation_and_trim_spaces(settings, mode):
    provider = mode.split("-", 1)[0]
    settings = replace(
        settings, remote=replace(settings.remote, **{f"{provider}_api_key": "  key~+/=._-  "})
    )
    headers = remote_headers(settings=settings, backend_mode=mode)
    header = {
        "openai-responses": "Authorization",
        "anthropic-messages": "x-api-key",
        "gemini-interactions": "x-goog-api-key",
    }[mode]
    assert headers[header] == ("Bearer " if mode == "openai-responses" else "") + "key~+/=._-"


@pytest.mark.parametrize(
    "base",
    [
        "file:///tmp/provider",
        "https://user:secret@host/v1",
        "http://@host/v1",
        "https://host/v1?key=secret",
        "https://host/v1#secret",
        "https://host:bad/v1",
    ],
)
def test_unsafe_base_url_is_rejected_without_echoing_it(settings, base):
    settings = replace(settings, remote=replace(settings.remote, openai_base_url=base))
    with pytest.raises(RemoteOCRError) as error:
        remote_endpoint(settings=settings, backend_mode="openai-responses")
    assert "secret" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["httpx", "asupersync"])
async def test_client_transport_is_explicit_and_does_not_trust_environment(settings, transport):
    from app.remote_transport import AsupersyncTransport

    settings = replace(settings, remote=replace(settings.remote, transport=transport))
    async with remote_client(settings=settings) as client:
        assert client._trust_env is False
        assert client.follow_redirects is False
        assert isinstance(client._transport, AsupersyncTransport) is (transport == "asupersync")
    with pytest.raises(RemoteOCRError, match="transport"):
        remote_client(
            settings=replace(settings, remote=replace(settings.remote, transport="automatic"))
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODELS)
@pytest.mark.parametrize("fault", ["incomplete", "refusal", "malformed", "missing"])
async def test_invalid_native_outputs_are_not_retried(settings, mode, fault):
    document = response_document(mode)
    if mode == "openai-responses":
        blocks = document["output"][-1]["content"]
        if fault == "incomplete":
            document["status"] = "incomplete"
    elif mode == "anthropic-messages":
        blocks = document["content"]
        if fault == "incomplete":
            document["stop_reason"] = "max_tokens"
        elif fault == "refusal":
            document["stop_reason"] = "refusal"
    else:
        blocks = document["steps"][-1]["content"]
        if fault == "incomplete":
            document["status"] = "requires_continuation"
    if fault == "refusal":
        blocks.append({"type": "refusal", "refusal": "private provider explanation"})
    elif fault == "malformed":
        blocks.append({"type": ["text"], "text": {"not": "a string"}})
    elif fault == "missing":
        blocks.clear()
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json=document)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RemoteOCRError) as error:
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS[mode],
                settings=settings,
                backend_mode=mode,
                client=client,
            )
    assert len(requests) == error.value.attempts == 1
    assert "private provider explanation" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"not JSON secret", b"[]", b'{"status": NaN}', b"\xff"])
async def test_non_json_or_non_object_responses_are_permanent_errors(settings, content):
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RemoteOCRError) as error:
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS["openai-responses"],
                settings=settings,
                backend_mode="openai-responses",
                client=client,
            )
    assert calls == 1
    assert "secret" not in "".join(traceback.format_exception(error.value))


@pytest.mark.asyncio
async def test_complete_serialized_request_budget_includes_prompt_and_utf8(settings):
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, json=response_document("openai-responses"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await submit_remote_tile(
            tile_bytes=PNG,
            model="vision-模版",
            backend_mode="openai-responses",
            client=client,
            settings=settings,
        )
        wire_bytes = len(calls[0].content)
        assert wire_bytes > len(PNG)
        with pytest.raises(RemoteOCRError, match="byte limit") as error:
            await submit_remote_tile(
                tile_bytes=PNG,
                model="vision-模版",
                backend_mode="openai-responses",
                client=client,
                settings=replace(settings, max_batch_bytes=wire_bytes - 1),
            )
        assert error.value.attempts == 0 and len(calls) == 1
        await submit_remote_tile(
            tile_bytes=PNG,
            model="vision-模版",
            backend_mode="openai-responses",
            client=client,
            settings=replace(settings, max_batch_bytes=wire_bytes),
        )
        assert len(calls) == 2


@pytest.mark.asyncio
async def test_anthropic_image_limit_and_global_request_limit_precede_network(
    settings, monkeypatch
):
    async def unexpected(request):
        pytest.fail("Oversized request reached the provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
        with pytest.raises(RemoteOCRError, match="5 MiB"):
            await submit_remote_tile(
                tile_bytes=PNG + b"0" * remote_ocr.ANTHROPIC_MAX_IMAGE_BYTES,
                model=MODELS["anthropic-messages"],
                settings=settings,
                backend_mode="anthropic-messages",
                client=client,
            )
        assert remote_ocr.MAX_BODY_BYTES == 20_000_000
        monkeypatch.setattr(remote_ocr, "MAX_BODY_BYTES", 100)
        with pytest.raises(RemoteOCRError, match="byte limit"):
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS["openai-responses"],
                settings=settings,
                backend_mode="openai-responses",
                client=client,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 429, 500, 503, 599])
async def test_only_transient_http_statuses_retry_with_bounded_retry_after(
    settings, monkeypatch, status
):
    calls, delays = [], []

    async def sleep(delay):
        delays.append(delay)

    async def handler(request):
        calls.append(request)
        if len(calls) < 3:
            return httpx.Response(
                status, headers={"Retry-After": "999999"}, content=b"private error body"
            )
        return httpx.Response(200, json=response_document("openai-responses"))

    monkeypatch.setattr(remote_ocr.asyncio, "sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await submit_remote_tile(
            tile_bytes=PNG,
            model=MODELS["openai-responses"],
            settings=settings,
            backend_mode="openai-responses",
            client=client,
        )
    assert len(calls) == result.attempts == 3
    assert delays == [30.0, 30.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 307, 400, 401, 403, 413, 422])
async def test_permanent_http_errors_and_redirects_never_retry_or_follow(settings, status):
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(
            status,
            headers={"Location": "https://other-provider.test/steal"},
            content=b"secret response",
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        with pytest.raises(RemoteOCRError) as error:
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS["openai-responses"],
                settings=settings,
                backend_mode="openai-responses",
                client=client,
            )
    assert len(calls) == error.value.attempts == 1 and error.value.status_code == status
    assert "secret response" not in "".join(traceback.format_exception(error.value))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["network", "http"])
async def test_retry_exhaustion_is_bounded_and_does_not_expose_secrets(
    settings, monkeypatch, failure
):
    calls, delays = [], []

    async def sleep(delay):
        delays.append(delay)

    async def handler(request):
        calls.append(request)
        if failure == "network":
            raise httpx.ConnectError("openai-test-key sensitive-transport-detail", request=request)
        return httpx.Response(503, content=b"openai-test-key sensitive-provider-detail")

    monkeypatch.setattr(remote_ocr.asyncio, "sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RemoteOCRError) as error:
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS["openai-responses"],
                settings=settings,
                backend_mode="openai-responses",
                client=client,
            )
    assert len(calls) == error.value.attempts == 3 and delays == [1.0, 2.0]
    rendered = "".join(traceback.format_exception(error.value))
    assert "openai-test-key" not in rendered and "sensitive-" not in rendered


def test_retry_after_dates_and_invalid_values_remain_bounded():
    future = format_datetime(datetime.now(timezone.utc) + timedelta(days=1))
    past = format_datetime(datetime.now(timezone.utc) - timedelta(days=1))
    assert remote_ocr._retry_delay(future, 1) == 30.0
    assert remote_ocr._retry_delay(past, 1) == 0.0
    assert remote_ocr._retry_delay("NaN", 2) == 2.0
    assert remote_ocr._retry_delay("invalid", 1) == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["request", "response"])
async def test_cancellation_closes_active_exchange_without_retry(settings, phase):
    started, closed = asyncio.Event(), asyncio.Event()
    calls = []

    class BlockedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"status":'
            started.set()
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    async def handler(request):
        calls.append(request)
        if phase == "response":
            return httpx.Response(200, stream=BlockedBody())
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        task = asyncio.create_task(
            submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS["openai-responses"],
                settings=settings,
                backend_mode="openai-responses",
                client=client,
            )
        )
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert closed.is_set() and len(calls) == 1


@pytest.mark.asyncio
async def test_streamed_response_limit_closes_body_and_is_not_retried(settings, monkeypatch):
    closed, calls = [], []

    class OversizedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * 800
            yield b"y" * 800

        async def aclose(self):
            closed.append(True)

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, stream=OversizedBody())

    monkeypatch.setattr(remote_ocr, "MAX_BODY_BYTES", 1500)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RemoteOCRError, match="response exceeds"):
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS["openai-responses"],
                settings=settings,
                backend_mode="openai-responses",
                client=client,
            )
    assert len(calls) == 1 and closed


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODELS)
@pytest.mark.parametrize(
    "headers",
    [
        pytest.param([("Content-Encoding", "gzip")], id="gzip"),
        pytest.param([("Content-Encoding", "deflate")], id="deflate"),
        pytest.param([("Content-Encoding", "br")], id="brotli"),
        pytest.param([("Content-Encoding", "private-encoding")], id="unknown"),
        pytest.param(
            [("Content-Encoding", "identity"), ("Content-Encoding", "gzip")], id="stacked"
        ),
    ],
)
async def test_encoded_responses_close_before_body_read_without_retry(settings, mode, headers):
    calls, reads, closed = [], [], []

    class UnreadBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            reads.append(True)
            yield b"private-provider-content"

        async def aclose(self):
            closed.append(True)

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, headers=headers, stream=UnreadBody())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RemoteOCRError, match="identity content encoding") as error:
            await submit_remote_tile(
                tile_bytes=PNG,
                model=MODELS[mode],
                settings=settings,
                backend_mode=mode,
                client=client,
            )
    assert len(calls) == error.value.attempts == 1 and error.value.status_code == 200
    assert reads == [] and closed == [True]
    rendered = "".join(traceback.format_exception(error.value))
    assert "private-provider-content" not in rendered and "private-encoding" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODELS)
async def test_explicit_identity_content_encoding_is_accepted(settings, mode):
    async def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Encoding": "Identity"},
            json=response_document(mode),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await submit_remote_tile(
            tile_bytes=PNG,
            model=MODELS[mode],
            settings=settings,
            backend_mode=mode,
            client=client,
        )
    assert result.markdown == "# Read me\nBody." and result.attempts == 1


@pytest.fixture
def native_ocr_runtime():
    configured = config("MDWB_RUNTIME_BIN", default="")
    if not configured:
        pytest.skip("Set MDWB_RUNTIME_BIN to exercise native provider loopback integration")
    executable = shutil.which(configured) or str(Path(configured).resolve())
    assert Path(executable).is_file(), "Configured MDWB_RUNTIME_BIN must exist"
    return executable


@pytest.fixture
async def native_ocr_server(mode):
    """Serve authored provider responses over TCP; this does not test OCR quality."""
    requests, failures = [], []
    active, writers = set(), set()
    response = response_document(mode)
    response["model"] = f"{MODELS[mode]}-fixture-snapshot"
    response_bytes = json.dumps(response).encode("utf-8")

    async def serve(reader, writer):
        task = asyncio.current_task()
        active.add(task)
        writers.add(writer)
        try:
            async with asyncio.timeout(10):
                head = await reader.readuntil(b"\r\n\r\n")
                rows = head.decode("latin-1").split("\r\n")
                method, path, _ = rows[0].split(" ", 2)
                headers = dict(
                    (name.strip().lower(), value.strip())
                    for name, value in (row.split(":", 1) for row in rows[1:] if row)
                )
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                requests.append({"method": method, "path": path, "headers": headers, "body": body})
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Encoding: identity\r\nX-Request-Id: loopback-provider-request\r\n"
                    b"Connection: close\r\n"
                    + f"Content-Length: {len(response_bytes)}\r\n\r\n".encode("ascii")
                    + response_bytes
                )
                await writer.drain()
        except Exception as error:
            failures.append(error)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            writers.discard(writer)
            active.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        yield origin, requests
    finally:
        server.close()
        await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        if active:
            await asyncio.gather(*tuple(active), return_exceptions=True)
        assert not failures, f"Owned provider server failed: {failures}"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODELS)
async def test_submit_tiles_native_runtime_provider_loopback(
    settings,
    mode,
    native_ocr_runtime,
    native_ocr_server,
    monkeypatch,
):
    """Exercise the actual runtime and wire protocol, without any paid provider call."""
    from app.ocr_client import OCRRequest, reset_circuit_breakers, submit_tiles

    origin, requests = native_ocr_server
    provider = mode.split("-", 1)[0]
    remote = replace(
        settings.remote,
        transport="asupersync",
        runtime_binary=native_ocr_runtime,
        timeout_s=10,
        openai_base_url=f"{origin}/native/v1",
        anthropic_base_url=f"{origin}/native/v1",
        gemini_base_url=f"{origin}/native/v1beta",
    )
    cfg = replace(
        get_settings(),
        ocr=replace(
            settings,
            model=MODELS[mode],
            remote_provider=provider,
            remote=remote,
            min_concurrency=1,
            max_concurrency=1,
            local_url=None,
            server_url=f"{origin}/unexpected-generic",
        ),
    )
    real_spawn = asyncio.create_subprocess_exec
    spawned = []

    async def observe_spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        if args and args[0] == native_ocr_runtime:
            spawned.append((args, process))
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
    reset_circuit_breakers()
    async with asyncio.timeout(20):
        result = await submit_tiles(
            requests=[OCRRequest(tile_id="loopback-tile", tile_bytes=PNG)],
            settings=cfg,
        )
    assert len(spawned) == 1
    assert spawned[0][0] == (native_ocr_runtime, "http") and spawned[0][1].returncode == 0
    assert len(requests) == 1
    request = requests[0]
    assert request["method"] == "POST"
    assert (
        request["path"]
        == {
            "openai-responses": "/native/v1/responses",
            "anthropic-messages": "/native/v1/messages",
            "gemini-interactions": "/native/v1beta/interactions",
        }[mode]
    )
    headers, body = request["headers"], json.loads(request["body"])
    assert headers["host"] == origin.removeprefix("http://")
    assert headers["user-agent"].startswith("markdown_web_browser/")
    assert "(+https://github.com/Dicklesworthstone/markdown_web_browser)" in headers["user-agent"]
    assert (
        headers["accept-encoding"] == "identity" and headers["content-type"] == "application/json"
    )
    assert "generic-olm-key" not in str(headers) and "cookie" not in headers
    assert body["model"] == MODELS[mode] and "temperature" not in body
    if mode == "openai-responses":
        assert headers["authorization"] == "Bearer openai-test-key"
        assert "x-api-key" not in headers and "x-goog-api-key" not in headers
        text, image = body["input"][0]["content"]
        assert text == {"type": "input_text", "text": remote_ocr.OCR_PROMPT}
        assert image["type"] == "input_image"
        encoded = image["image_url"].removeprefix("data:image/png;base64,")
        assert body["store"] is False and body["reasoning"] == {"effort": "low"}
        assert body["max_output_tokens"] == 1234
    elif mode == "anthropic-messages":
        assert (
            headers["x-api-key"] == "anthropic-test-key"
            and headers["anthropic-version"] == "2023-06-01"
        )
        assert "authorization" not in headers and "x-goog-api-key" not in headers
        image, text = body["messages"][0]["content"]
        assert text == {"type": "text", "text": remote_ocr.OCR_PROMPT}
        assert image["source"]["type"] == "base64" and image["source"]["media_type"] == "image/png"
        encoded = image["source"]["data"]
        assert body["max_tokens"] == 1234 and body["output_config"] == {"effort": "low"}
    else:
        assert (
            headers["x-goog-api-key"] == "gemini-test-key"
            and headers["api-revision"] == "2026-05-20"
        )
        assert "authorization" not in headers and "x-api-key" not in headers
        text, image = body["input"]
        assert text == {"type": "text", "text": remote_ocr.OCR_PROMPT}
        assert image["type"] == "image" and image["mime_type"] == "image/png"
        encoded = image["data"]
        assert body["store"] is False
        assert body["generation_config"] == {"thinking_level": "low", "max_output_tokens": 1234}
    assert base64.b64decode(encoded, validate=True) == PNG
    assert result.backend.backend_mode == mode and result.backend.provider == provider
    assert result.markdown_chunks == ["# Read me\nBody."]
    assert result.served_model == f"{MODELS[mode]}-fixture-snapshot"
    assert len(result.batches) == 1
    batch = result.batches[0]
    assert batch.tile_ids == ("loopback-tile",) and batch.request_id == "loopback-provider-request"
    assert batch.requested_model == MODELS[mode] and batch.served_model == result.served_model
    assert batch.status_code == 200 and batch.attempts == 1 and batch.latency_ms >= 0
    assert batch.payload_bytes == len(request["body"])
    expected_usage = {
        "input_tokens": 10,
        "output_tokens": 20,
        "reasoning_tokens": 7,
        "cached_input_tokens": 4,
    }
    if mode != "gemini-interactions":
        expected_usage["cache_creation_input_tokens"] = 2
    if mode != "anthropic-messages":
        expected_usage["total_tokens"] = 37 if mode == "gemini-interactions" else 30
    assert batch.usage == expected_usage
