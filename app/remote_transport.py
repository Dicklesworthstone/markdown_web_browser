"""Bounded, cancellation-safe HTTPX transport using the Asupersync binary.

Only JSON/UTF-8 API traffic belongs on this transport. Every helper owns one
native request and its deadline; Python owns the helper process and always reaps
it. There is deliberately no fallback to a different HTTP implementation.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import Awaitable
from typing import TypeVar

import httpx

PROTOCOL = "mdwb.http.v1"
CAPACITY_FDS_EXTENSION = "mdwb_capacity_fds"
MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_TIMEOUT_S = 600.0
_STDERR_LIMIT = 16 * 1024
_TERMINATION_GRACE_S = 1.5
_T = TypeVar("_T")


async def _finish_cleanup(awaitable: Awaitable[_T]) -> _T:
    """Drain cleanup under repeated cancellation, then propagate cancellation."""
    task = asyncio.ensure_future(awaitable)
    interrupted = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            interrupted = True
            if task.done():
                result = task.result()
                break
    if interrupted:
        raise asyncio.CancelledError
    return result


class _Child:
    """One process with continuously drained pipes and a shared cleanup task."""

    def __init__(self, process: asyncio.subprocess.Process, payload: bytes, limit: int) -> None:
        assert process.stdin is not None
        assert process.stdout is not None and process.stderr is not None
        self.process = process
        self._stop_task: asyncio.Task[None] | None = None
        self._writer = asyncio.create_task(self._write(payload))
        self._stdout = asyncio.create_task(self._read(process.stdout, limit, keep=True))
        self._stderr = asyncio.create_task(self._read(process.stderr, _STDERR_LIMIT, keep=False))
        self._waiter = asyncio.create_task(process.wait())
        self._exchange = asyncio.gather(self._writer, self._stdout, self._stderr, self._waiter)

    async def _write(self, payload: bytes) -> None:
        assert self.process.stdin is not None
        try:
            self.process.stdin.write(payload)
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            # A rejected request may close stdin before its JSON has arrived.
            pass
        finally:
            self.process.stdin.close()

    async def _read(self, reader: asyncio.StreamReader, limit: int, *, keep: bool) -> bytes:
        count = 0
        output = bytearray()
        exceeded = False
        while chunk := await reader.read(64 * 1024):
            count += len(chunk)
            if count > limit:
                if not exceeded:
                    exceeded = True
                    try:
                        self.process.kill()
                    except ProcessLookupError:
                        pass
                # Keep draining after a limit failure. A paused pipe can
                # otherwise prevent Process.wait() from ever completing.
            elif keep:
                output.extend(chunk)
        if exceeded:
            raise httpx.RemoteProtocolError("Asupersync helper output exceeds limit")
        return bytes(output)

    async def output(self) -> bytes:
        # A caller cancellation must not cancel the readers: shutdown needs
        # them alive until EOF so even a full stdout/stderr pipe is drained.
        await asyncio.shield(self._exchange)
        return self._stdout.result()

    async def stop(self) -> None:
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop())
        await asyncio.shield(self._stop_task)

    async def _stop(self) -> None:
        if self.process.returncode is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(asyncio.shield(self._waiter), _TERMINATION_GRACE_S)
            except TimeoutError:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
        await self._waiter
        # Retrieve every task and the aggregate result, including a protocol
        # failure that happened before the caller received the process handle.
        await asyncio.gather(
            self._writer,
            self._stdout,
            self._stderr,
            self._exchange,
            return_exceptions=True,
        )


async def _spawn_child(
    executable: str, payload: bytes, limit: int, inherited_fds: tuple[int, ...] = ()
) -> _Child:
    child_environment = {"PATH": os.pathsep.join(os.get_exec_path())}
    if os.name == "nt" and "SystemRoot" in os.environ:
        child_environment["SystemRoot"] = os.environ["SystemRoot"]
    process = await asyncio.create_subprocess_exec(
        executable,
        "http",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_environment,
        pass_fds=inherited_fds,
    )
    # No await between obtaining the Process and starting all pipe readers.
    return _Child(process, payload, limit)


async def _stop_spawn(spawn: asyncio.Task[_Child]) -> None:
    try:
        child = await asyncio.shield(spawn)
    except OSError:
        return
    await child.stop()


class AsupersyncTransport(httpx.AsyncBaseTransport):
    """Execute provider HTTP calls through the mdwb-runtime http subcommand.

    executable is one program path, never a command string. Authentication
    stays in the JSON stdin stream and is never placed in process arguments.
    """

    def __init__(
        self,
        executable: str,
        timeout_s: float = 90,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        if not isinstance(executable, str) or not executable or "\x00" in executable:
            raise ValueError("Asupersync executable must be a program path")
        if not math.isfinite(timeout_s) or not 0.001 <= timeout_s <= MAX_TIMEOUT_S:
            raise ValueError("Asupersync timeout must be between 0.001 and 600 seconds")
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError("Asupersync response limit must be between 1 byte and 16 MiB")
        self.executable = executable
        self.timeout_s = timeout_s
        self.max_response_bytes = max_response_bytes
        self._spawns: set[asyncio.Task[_Child]] = set()
        self._closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._closed:
            raise httpx.TransportError("Asupersync transport is closed", request=request)
        if request.method not in {"POST", "GET"} or request.url.scheme not in {"https", "http"}:
            raise httpx.UnsupportedProtocol("Asupersync requires HTTP GET or POST", request=request)
        if not isinstance(request.stream, httpx.AsyncByteStream):
            raise httpx.LocalProtocolError(
                "Asupersync requires an asynchronous request stream", request=request
            )
        body = bytearray()
        async for chunk in request.stream:
            body.extend(chunk)
            if len(body) > MAX_INPUT_BYTES:
                raise httpx.LocalProtocolError("Asupersync request exceeds 32 MiB", request=request)
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            raise httpx.LocalProtocolError(
                "Asupersync request body must be UTF-8", request=request
            ) from None
        payload = json.dumps(
            {
                "protocol": PROTOCOL,
                "method": request.method,
                "url": str(request.url),
                "headers": [
                    [name.decode("ascii"), value.decode("latin-1")]
                    for name, value in request.headers.raw
                ],
                "body": text,
                "timeout_ms": max(1, int(self.timeout_s * 1000)),
                "max_response_bytes": self.max_response_bytes,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(payload) > MAX_INPUT_BYTES:
            raise httpx.LocalProtocolError("Asupersync request exceeds 32 MiB", request=request)
        if self._closed:
            raise httpx.TransportError("Asupersync transport is closed", request=request)
        # JSON may escape each response byte as six ASCII characters.
        limit = self.max_response_bytes * 6 + MAX_HEADER_BYTES * 6 + 4096
        inherited_fds = request.extensions.get(CAPACITY_FDS_EXTENSION, ())
        if not isinstance(inherited_fds, tuple) or any(
            type(fd) is not int or fd < 0 for fd in inherited_fds
        ):
            raise httpx.LocalProtocolError("Invalid local capacity descriptors", request=request)
        spawn = asyncio.create_task(_spawn_child(self.executable, payload, limit, inherited_fds))
        self._spawns.add(spawn)
        try:
            async with asyncio.timeout(self.timeout_s):
                child = await asyncio.shield(spawn)
                if self._closed:
                    raise httpx.TransportError("Asupersync transport is closed", request=request)
                output = await child.output()
                return self._response(output, child.process.returncode, request)
        except TimeoutError:
            raise httpx.ReadTimeout("Asupersync HTTP request timed out", request=request) from None
        except OSError:
            raise httpx.ConnectError(
                "Asupersync HTTP runtime could not be started", request=request
            ) from None
        finally:
            try:
                await _finish_cleanup(_stop_spawn(spawn))
            finally:
                self._spawns.discard(spawn)

    def _response(
        self, output: bytes, returncode: int | None, request: httpx.Request
    ) -> httpx.Response:
        try:
            data = json.loads(output)
        except (ValueError, UnicodeError, RecursionError):
            raise httpx.RemoteProtocolError(
                "Invalid Asupersync helper response", request=request
            ) from None
        if not isinstance(data, dict) or data.get("protocol") != PROTOCOL:
            raise httpx.RemoteProtocolError("Invalid Asupersync helper protocol", request=request)
        if "error" in data:
            error = data["error"]
            code = error.get("code") if isinstance(error, dict) else None
            if code == "timeout":
                raise httpx.ReadTimeout("Asupersync HTTP request timed out", request=request)
            if code == "connect":
                raise httpx.ConnectError("Asupersync HTTP connection failed", request=request)
            if code == "response_too_large":
                raise httpx.RemoteProtocolError(
                    "Asupersync HTTP response exceeds limit", request=request
                )
            # The helper's message is deliberately never copied into errors.
            raise httpx.RemoteProtocolError("Asupersync HTTP exchange failed", request=request)
        status, headers, body = data.get("status"), data.get("headers"), data.get("body")
        if (
            returncode != 0
            or type(status) is not int
            or not 100 <= status <= 599
            or not isinstance(body, str)
            or not isinstance(headers, list)
            or len(headers) > 256
            or any(
                not isinstance(pair, list)
                or len(pair) != 2
                or any(not isinstance(value, str) for value in pair)
                for pair in headers
            )
        ):
            raise httpx.RemoteProtocolError("Invalid Asupersync HTTP response", request=request)
        if any(
            name.lower() == "content-encoding" and value.strip().lower() != "identity"
            for name, value in headers
        ):
            raise httpx.RemoteProtocolError(
                "Asupersync HTTP response must use identity encoding", request=request
            )
        try:
            content = body.encode("utf-8")
            header_bytes = [
                (name.encode("ascii"), value.encode("latin-1")) for name, value in headers
            ]
        except UnicodeError:
            raise httpx.RemoteProtocolError(
                "Invalid Asupersync response encoding", request=request
            ) from None
        if (
            len(content) > self.max_response_bytes
            or sum(len(k) + len(v) for k, v in header_bytes) > MAX_HEADER_BYTES
        ):
            raise httpx.RemoteProtocolError(
                "Asupersync HTTP response exceeds limit", request=request
            )
        if any(b"\r" in k + v or b"\n" in k + v or b"\x00" in k + v for k, v in header_bytes):
            raise httpx.RemoteProtocolError("Invalid Asupersync response headers", request=request)
        return httpx.Response(status, headers=header_bytes, content=content, request=request)

    async def aclose(self) -> None:
        self._closed = True
        await _finish_cleanup(
            asyncio.gather(*(_stop_spawn(spawn) for spawn in tuple(self._spawns)))
        )
