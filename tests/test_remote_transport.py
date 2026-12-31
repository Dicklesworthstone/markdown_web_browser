from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import sys
import textwrap
from pathlib import Path

import httpx
import pytest
from decouple import config

from app import remote_transport
from app.remote_transport import AsupersyncTransport, PROTOCOL


@pytest.fixture
def helper(tmp_path):
    """Run actual child processes to exercise pipe, cancellation and reap behavior."""
    count = 0

    def create(source: str) -> str:
        nonlocal count
        path = tmp_path / f"http-helper-{count}.py"
        count += 1
        path.write_text(
            f"#!{sys.executable}\n"
            + "import json, os, signal, sys, time\n"
            + textwrap.dedent(source),
            encoding="utf-8",
        )
        path.chmod(0o700)
        return str(path)

    return create


async def _wait_pid(path: Path) -> int:
    async with asyncio.timeout(3):
        while True:
            if path.exists():
                text = path.read_text()
                if text:
                    return int(text)
            await asyncio.sleep(0.005)


def _assert_reaped(pid: int) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_round_trip_preserves_utf8_and_isolates_credentials(helper, monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "PYTHONPATH",
        "MDWB_TRANSPORT_SENTINEL",
    ):
        monkeypatch.setenv(name, "parent-only-test-sentinel")
    executable = helper(
        """
        request = json.load(sys.stdin)
        print(json.dumps({
            "protocol": "mdwb.http.v1",
            "status": 201,
            "headers": [["Content-Type", "application/json"], ["X-Request-Id", "req-1"]],
            "body": json.dumps({
                "request": request,
                "argv": sys.argv[1:],
                "inherited_sensitive": any(name in os.environ for name in (
                    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "PYTHONPATH",
                    "MDWB_TRANSPORT_SENTINEL",
                )),
                "has_search_path": "PATH" in os.environ,
            }, ensure_ascii=False),
        }, ensure_ascii=False))
        """
    )
    transport = AsupersyncTransport(executable)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.post(
            "https://api.example.test/v1",
            headers={"Authorization": "Bearer private-test-token"},
            json={"text": "Grüße\n日本語"},
        )
    assert response.status_code == 201
    assert response.headers["x-request-id"] == "req-1"
    echoed = response.json()
    assert echoed["argv"] == ["http"]
    assert echoed["inherited_sensitive"] is False
    assert echoed["has_search_path"] is True
    assert json.loads(echoed["request"]["body"]) == {"text": "Grüße\n日本語"}
    headers = {name.lower(): value for name, value in echoed["request"]["headers"]}
    assert headers["authorization"] == "Bearer private-test-token"
    assert echoed["request"]["timeout_ms"] == 90_000
    assert not transport._spawns


@pytest.mark.parametrize(
    ("changes", "returncode"),
    [
        ({"protocol": "different.protocol"}, 0),
        ({"status": True}, 0),
        ({"status": 999}, 0),
        ({"headers": [["X-Test", "ok\r\nInjected: yes"]]}, 0),
        ({"headers": [["X-Test"]]}, 0),
        ({"body": "x" * 129}, 0),
        ({"headers": [["Content-Encoding", "deflate"]], "body": "\x03\x00"}, 0),
        ({}, 2),
        ({"error": {"code": "http", "message": "private-test-token private-test-body"}}, 2),
    ],
)
async def test_rejects_malformed_or_failed_helper_output_without_leaking(
    helper, changes, returncode, capsys
):
    message = {"protocol": PROTOCOL, "status": 200, "headers": [], "body": "{}"}
    message.update(changes)
    output = json.dumps(message)
    executable = helper(
        f"""
        json.load(sys.stdin)
        sys.stderr.write("private-test-token private-test-body")
        sys.stdout.write({output!r})
        sys.exit({returncode})
        """
    )
    async with httpx.AsyncClient(
        transport=AsupersyncTransport(executable, max_response_bytes=128)
    ) as client:
        with pytest.raises(httpx.RemoteProtocolError) as raised:
            await client.get("https://api.example.test/")
    assert "private-test-token" not in str(raised.value)
    assert "private-test-body" not in str(raised.value)
    captured = capsys.readouterr()
    assert "private-test-token" not in captured.out + captured.err


@pytest.mark.parametrize("output", [b"not-json", b"\xff", b"{}{}"])
async def test_rejects_non_json_helper_output(helper, output):
    executable = helper(f"json.load(sys.stdin)\nsys.stdout.buffer.write({output!r})\n")
    async with httpx.AsyncClient(transport=AsupersyncTransport(executable)) as client:
        with pytest.raises(httpx.RemoteProtocolError):
            await client.get("https://api.example.test/")


@pytest.mark.parametrize(
    ("code", "exception"),
    [("timeout", httpx.ReadTimeout), ("connect", httpx.ConnectError)],
)
async def test_maps_native_failure_codes_without_echoing_details(helper, code, exception):
    message = json.dumps(
        {"protocol": PROTOCOL, "error": {"code": code, "message": "private-test-token"}}
    )
    executable = helper(f"json.load(sys.stdin)\nsys.stdout.write({message!r})\nsys.exit(2)\n")
    async with httpx.AsyncClient(transport=AsupersyncTransport(executable)) as client:
        with pytest.raises(exception) as raised:
            await client.get("https://api.example.test/")
    assert "private-test-token" not in str(raised.value)


@pytest.mark.skipif(os.name != "posix", reason="Exercises POSIX process signals")
async def test_cancellation_kills_uncooperative_helper_and_reaps_it(helper, tmp_path):
    pid_path = tmp_path / "cancel-pid"
    executable = helper(
        """
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        request = json.load(sys.stdin)
        with open(request["body"], "w") as output:
            output.write(str(os.getpid()))
        while True:
            time.sleep(1)
        """
    )
    transport = AsupersyncTransport(executable)
    async with httpx.AsyncClient(transport=transport) as client:
        task = asyncio.create_task(client.post("https://api.example.test/", content=str(pid_path)))
        try:
            pid = await _wait_pid(pid_path)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
            _assert_reaped(pid)
            assert not transport._spawns
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.skipif(os.name != "posix", reason="Inherited flock descriptors require POSIX")
async def test_http_helper_retains_ocr_capacity_after_python_worker_is_killed(helper, tmp_path):
    from app.worker_capacity import CapacityConfigurationError, SharedResourceCapacity

    database = tmp_path / "runs.db"
    pid_path = tmp_path / "orphan-http-pid"
    release_path = tmp_path / "release-http-helper"
    executable = helper(
        f"""
        request = json.load(sys.stdin)
        with open({str(pid_path)!r}, "w") as output:
            output.write(str(os.getpid()))
        while not os.path.exists({str(release_path)!r}):
            time.sleep(0.01)
        os._exit(0)
        """
    )
    parent = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio, base64, sys\n"
        "from dataclasses import replace\n"
        "from pathlib import Path\n"
        "from app.settings import get_settings, RemoteOCRSettings\n"
        "from app.remote_ocr import remote_client, submit_remote_tile\n"
        "from app.worker_capacity import SharedResourceCapacity\n"
        "async def run():\n"
        "    settings = replace(get_settings().ocr, remote=RemoteOCRSettings(\n"
        "        openai_api_key='fixture-key', runtime_binary=sys.argv[2]))\n"
        "    capacity = SharedResourceCapacity(Path(sys.argv[1]), 1, resource='ocr')\n"
        "    tile = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC')\n"
        "    async with remote_client(settings=settings) as client:\n"
        "        await submit_remote_tile(tile_bytes=tile, model='fixture-model',\n"
        "            settings=settings, backend_mode='openai-responses',\n"
        "            client=client, capacity=capacity)\n"
        "asyncio.run(run())\n",
        str(database),
        executable,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=Path(__file__).resolve().parents[1],
    )
    native_pid = None
    native_exited = False
    try:
        native_pid = await _wait_pid(pid_path)
        parent.kill()
        await asyncio.wait_for(parent.wait(), 5)
        os.kill(native_pid, 0)
        capacity = SharedResourceCapacity(database, 1, resource="ocr")
        lease = None
        try:
            lease = capacity.try_acquire()
            assert lease is None, "inflight native HTTP exchange lost its global OCR slot"
        finally:
            if lease is not None:
                lease.close()
            capacity.close()
        incompatible = SharedResourceCapacity(database, 2, resource="ocr")
        lease = None
        try:
            with pytest.raises(CapacityConfigurationError, match="same ocr limit"):
                lease = incompatible.try_acquire()
        finally:
            if lease is not None:
                lease.close()
            incompatible.close()
        release_path.touch()
        replacement = SharedResourceCapacity(database, 2, resource="ocr")
        lease = None
        try:
            async with asyncio.timeout(5):
                while lease is None:
                    try:
                        lease = replacement.try_acquire()
                    except CapacityConfigurationError:
                        pass
                    if lease is None:
                        await asyncio.sleep(0.01)
        finally:
            if lease is not None:
                lease.close()
            replacement.close()
        native_exited = True
    finally:
        release_path.touch()
        if parent.returncode is None:
            parent.kill()
        await parent.wait()
        if native_pid is not None and not native_exited:
            try:
                os.kill(native_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(os.name != "posix", reason="Exercises POSIX process signals")
async def test_timeout_reaps_process_and_raises_httpx_timeout(helper, tmp_path):
    pid_path = tmp_path / "timeout-pid"
    executable = helper(
        """
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        request = json.load(sys.stdin)
        with open(request["body"], "w") as output:
            output.write(str(os.getpid()))
        time.sleep(30)
        """
    )
    transport = AsupersyncTransport(executable, timeout_s=0.3)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout):
            await asyncio.wait_for(
                client.post("https://api.example.test/", content=str(pid_path)), 4
            )
    _assert_reaped(int(pid_path.read_text()))
    assert not transport._spawns


@pytest.mark.skipif(os.name != "posix", reason="Exercises POSIX process signals")
async def test_cancellation_during_spawn_waits_for_handle_then_reaps(helper, monkeypatch, tmp_path):
    executable = helper("json.load(sys.stdin)\ntime.sleep(30)\n")
    real_spawn = asyncio.create_subprocess_exec
    created = asyncio.Event()
    release = asyncio.Event()
    processes = []

    async def delayed_spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        processes.append(process)
        created.set()
        await release.wait()
        return process

    monkeypatch.setattr(remote_transport.asyncio, "create_subprocess_exec", delayed_spawn)
    transport = AsupersyncTransport(executable)
    async with httpx.AsyncClient(transport=transport) as client:
        task = asyncio.create_task(client.get("https://api.example.test/"))
        try:
            await asyncio.wait_for(created.wait(), 3)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
            assert len(processes) == 1 and processes[0].returncode is not None
            _assert_reaped(processes[0].pid)
            assert not transport._spawns
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.skipif(os.name != "posix", reason="Exercises POSIX process signals")
async def test_close_drains_an_inflight_helper_and_prevents_new_requests(helper, tmp_path):
    pid_path = tmp_path / "close-pid"
    executable = helper(
        """
        request = json.load(sys.stdin)
        with open(request["body"], "w") as output:
            output.write(str(os.getpid()))
        time.sleep(30)
        """
    )
    transport = AsupersyncTransport(executable)
    client = httpx.AsyncClient(transport=transport)
    task = asyncio.create_task(client.post("https://api.example.test/", content=str(pid_path)))
    try:
        pid = await _wait_pid(pid_path)
        await asyncio.wait_for(transport.aclose(), 4)
        with pytest.raises(httpx.TransportError):
            await task
        _assert_reaped(pid)
        with pytest.raises(httpx.TransportError, match="closed"):
            await client.get("https://api.example.test/")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.aclose()


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.skipif(os.name != "posix", reason="Exercises POSIX process signals")
async def test_excessive_helper_output_is_bounded_drained_and_reaped(helper, tmp_path, stream):
    pid_path = tmp_path / f"overflow-{stream}-pid"
    executable = helper(
        f"""
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        request = json.load(sys.stdin)
        with open(request["body"], "w") as output:
            output.write(str(os.getpid()))
        while True:
            sys.{stream}.buffer.write(b"x" * 65536)
            sys.{stream}.buffer.flush()
        """
    )
    transport = AsupersyncTransport(executable, timeout_s=10, max_response_bytes=16)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.RemoteProtocolError, match="limit"):
            await asyncio.wait_for(
                client.post("https://api.example.test/", content=str(pid_path)), 4
            )
    _assert_reaped(int(pid_path.read_text()))
    assert not transport._spawns


async def test_missing_binary_fails_without_http_fallback(tmp_path):
    transport = AsupersyncTransport(str(tmp_path / "not-installed"))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ConnectError, match="could not be started"):
            await client.get("https://api.example.test/")
    assert not transport._spawns


async def test_input_limit_and_invalid_utf8_fail_before_spawning(monkeypatch):
    started = False

    async def forbidden_spawn(*args, **kwargs):
        nonlocal started
        started = True
        raise AssertionError("Must reject input before spawning")

    monkeypatch.setattr(remote_transport.asyncio, "create_subprocess_exec", forbidden_spawn)
    monkeypatch.setattr(remote_transport, "MAX_INPUT_BYTES", 512)
    async with httpx.AsyncClient(transport=AsupersyncTransport("not-started")) as client:
        for body in (b"x" * 513, b"\x00" * 100, b"\xff"):
            with pytest.raises(httpx.LocalProtocolError):
                await client.post("https://api.example.test/", content=body)
    assert not started


@pytest.mark.parametrize("timeout", [0, -1, 0.0001, float("inf"), float("nan"), 601])
def test_timeout_bounds_are_validated(timeout):
    with pytest.raises(ValueError):
        AsupersyncTransport("mdwb-runtime", timeout_s=timeout)


@pytest.mark.parametrize("limit", [0, -1, True, 16 * 1024 * 1024 + 1])
def test_response_bounds_are_validated(limit):
    with pytest.raises(ValueError):
        AsupersyncTransport("mdwb-runtime", max_response_bytes=limit)


@pytest.fixture
def native_runtime() -> str:
    configured = config("MDWB_RUNTIME_BIN", default="")
    if configured:
        executable = shutil.which(configured) or str(Path(configured).resolve())
        assert Path(executable).is_file(), "Configured MDWB_RUNTIME_BIN must exist"
        return executable
    executable = shutil.which("mdwb-runtime")
    if executable:
        return executable
    candidate = Path(__file__).resolve().parents[1] / "runtime/target/debug/mdwb-runtime"
    if candidate.is_file():
        return str(candidate)
    pytest.skip("Build mdwb-runtime and set MDWB_RUNTIME_BIN to run native HTTP integration")


@pytest.fixture
async def native_http_server():
    requests = []
    active = set()
    writers = set()
    request_seen = asyncio.Event()
    disconnected = asyncio.Event()

    async def serve(reader, writer):
        task = asyncio.current_task()
        active.add(task)
        writers.add(writer)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            rows = head.decode("latin-1").split("\r\n")
            method, path, _ = rows[0].split(" ", 2)
            headers = dict(
                (name.strip().lower(), value.strip())
                for name, value in (line.split(":", 1) for line in rows[1:] if line)
            )
            body = await reader.readexactly(int(headers.get("content-length", 0)))
            requests.append({"method": method, "path": path, "headers": headers, "body": body})
            request_seen.set()
            if path == "/slow":
                await reader.read()
                disconnected.set()
                return
            status, extra = "200 OK", b""
            if path == "/redirect":
                status, extra, response = "302 Found", b"Location: /echo\r\n", b""
            elif path == "/unavailable":
                status, response = "503 Service Unavailable", b'{"error":"unavailable"}'
            elif path == "/oversize":
                response = b"x" * 1024
            elif path == "/compressed":
                extra, response = b"Content-Encoding: deflate\r\n", b"\x03\x00"
            else:
                response = json.dumps(
                    {"method": method, "headers": headers, "body": body.decode("utf-8")},
                    ensure_ascii=False,
                ).encode("utf-8")
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: {len(response)}\r\n".encode()
                + b"Content-Type: application/json\r\nConnection: close\r\n"
                + extra
                + b"\r\n"
                + response
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            writers.discard(writer)
            active.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", requests, request_seen, disconnected
    finally:
        server.close()
        await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        if active:
            await asyncio.gather(*tuple(active), return_exceptions=True)


async def test_native_http_sends_real_requests_without_redirects_or_retries(
    native_runtime, native_http_server
):
    origin, requests, _, _ = native_http_server
    async with httpx.AsyncClient(transport=AsupersyncTransport(native_runtime)) as client:
        response = await client.post(
            origin + "/echo",
            headers={"Authorization": "Bearer private-test-token"},
            json={"text": "Grüße 日本語"},
        )
        assert response.status_code == 200
        echoed = response.json()
        assert json.loads(echoed["body"]) == {"text": "Grüße 日本語"}
        assert echoed["headers"]["authorization"] == "Bearer private-test-token"
        assert echoed["headers"]["accept-encoding"] == "identity"
        assert echoed["headers"]["user-agent"].startswith("markdown_web_browser/")
        redirect = await client.get(origin + "/redirect")
        assert redirect.status_code == 302
        unavailable = await client.get(origin + "/unavailable")
        assert unavailable.status_code == 503
    assert [item["path"] for item in requests] == ["/echo", "/redirect", "/unavailable"]


async def test_native_http_enforces_response_limit(native_runtime, native_http_server):
    origin, requests, _, _ = native_http_server
    async with httpx.AsyncClient(
        transport=AsupersyncTransport(native_runtime, max_response_bytes=64)
    ) as client:
        with pytest.raises(httpx.RemoteProtocolError, match="limit"):
            await client.get(origin + "/oversize")
    assert len(requests) == 1


async def test_native_http_rejects_unexpected_compression(native_runtime, native_http_server):
    origin, requests, _, _ = native_http_server
    async with httpx.AsyncClient(transport=AsupersyncTransport(native_runtime)) as client:
        with pytest.raises(httpx.RemoteProtocolError):
            await client.get(origin + "/compressed")
    assert len(requests) == 1


def _native_request(url: str, timeout_ms: int) -> bytes:
    return json.dumps(
        {
            "protocol": PROTOCOL,
            "method": "GET",
            "url": url,
            "headers": [],
            "body": "",
            "timeout_ms": timeout_ms,
            "max_response_bytes": 4096,
        }
    ).encode()


async def test_deadline_is_enforced_inside_native_runtime(native_runtime, native_http_server):
    origin, _, _, disconnected = native_http_server
    process = await asyncio.create_subprocess_exec(
        native_runtime,
        "http",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output, errors = await asyncio.wait_for(
        process.communicate(_native_request(origin + "/slow", 100)), 5
    )
    assert process.returncode == 2 and not errors
    assert json.loads(output)["error"]["code"] == "timeout"
    await asyncio.wait_for(disconnected.wait(), 2)


@pytest.mark.skipif(os.name != "posix", reason="Exercises cooperative SIGTERM cancellation")
async def test_native_sigterm_cancels_request_and_drains(native_runtime, native_http_server):
    origin, _, request_seen, disconnected = native_http_server
    process = await asyncio.create_subprocess_exec(
        native_runtime,
        "http",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    exchange = asyncio.create_task(process.communicate(_native_request(origin + "/slow", 10_000)))
    try:
        await asyncio.wait_for(request_seen.wait(), 3)
        process.terminate()
        output, errors = await asyncio.wait_for(asyncio.shield(exchange), 4)
        assert process.returncode == 2 and not errors
        assert json.loads(output)["error"]["code"] == "cancelled"
        await asyncio.wait_for(disconnected.wait(), 2)
    finally:
        if process.returncode is None:
            process.kill()
        await exchange
