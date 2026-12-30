from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, Dict, cast

import httpx
import pytest
from typer.testing import CliRunner

from scripts import run_server
from scripts.mdwb_cli import cli


runner = CliRunner()


def test_mdwb_serve_starts_configured_app(monkeypatch):
    calls = []
    monkeypatch.setattr(run_server.uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    result = runner.invoke(cli, ["serve", "--server", "uvicorn", "--port", "8112", "--no-reload"])
    assert result.exit_code == 0, result.output
    [(target, options)] = calls
    assert target == "app.main:app"
    assert options["port"] == 8112
    assert options["reload"] is False


@pytest.mark.parametrize("server", ["uvicorn", "granian"])
def test_real_server_stops_while_a_web_page_listens(tmp_path, server):
    """An open web page keeps /jobs/stream open; Ctrl+C has to end the server anyway."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ, "RUNS_DB_PATH": str(tmp_path / "runs.db"),
        "CACHE_ROOT": str(tmp_path / "cache"), "PROMETHEUS_PORT": "0",
    }
    command = [sys.executable, "-m", "scripts.mdwb_cli", "serve", "--server", server,
               "--port", str(port), "--no-reload"]
    # Its own session, so that the signal reaches this server's processes only.
    process = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            for _ in range(120):
                try:
                    client.get("/health")
                    break
                except httpx.ConnectError:
                    assert process.poll() is None
                    time.sleep(0.25)
            with client.stream("GET", "/jobs/stream") as events:
                lines = events.iter_lines()  # httpx hangs up once this is dropped
                assert next(lines).startswith("id:")
                os.killpg(process.pid, signal.SIGINT)
                process.wait(timeout=15)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def test_run_server_uvicorn(monkeypatch):
    calls: Dict[str, Any] = {}

    class FakeUvicorn:
        def run(self, app, host, port, reload, workers, log_level, **_options):  # noqa: D401
            calls.update(
                {
                    "app": app,
                    "host": host,
                    "port": port,
                    "reload": reload,
                    "workers": workers,
                    "log_level": log_level,
                }
            )

    monkeypatch.setattr(run_server, "uvicorn", FakeUvicorn())

    result = runner.invoke(
        run_server.app,
        [
            "--server",
            "uvicorn",
            "--host",
            "0.0.0.0",
            "--port",
            "9001",
            "--app",
            "app.main:app",
            "--workers",
            "2",
            "--no-reload",
            "--log-level",
            "debug",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert calls["app"] == "app.main:app"
    assert calls["host"] == "0.0.0.0"
    assert calls["port"] == 9001
    assert calls["reload"] is False
    assert calls["workers"] == 2
    assert calls["log_level"] == "debug"


def test_run_server_granian(monkeypatch):
    captured: Dict[str, Any] = {}

    class FakeGranian:
        def __init__(self, target, **kwargs):  # noqa: D401
            captured["target"] = target
            captured["kwargs"] = kwargs

        def serve(self):  # noqa: D401
            captured["served"] = True

    fake_constants = SimpleNamespace(
        Interfaces=SimpleNamespace(ASGI="ASGI"),
        Loops=SimpleNamespace(auto="auto"),
    )

    monkeypatch.setitem(sys.modules, "granian", SimpleNamespace(Granian=FakeGranian))
    monkeypatch.setitem(sys.modules, "granian.constants", fake_constants)
    monkeypatch.setattr(run_server, "_granian_log_level", lambda value: value)

    result = runner.invoke(
        run_server.app,
        [
            "--server",
            "granian",
            "--host",
            "0.0.0.0",
            "--port",
            "9100",
            "--workers",
            "3",
            "--granian-runtime-threads",
            "2",
            "--no-reload",
        ],
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    assert captured["target"] == "app.main:app"
    kwargs = cast(Dict[str, Any], captured["kwargs"])
    assert kwargs["address"] == "0.0.0.0"
    assert kwargs["port"] == 9100
    assert kwargs["workers"] == 3
    assert kwargs["runtime_threads"] == 2
    assert kwargs["reload"] is False
    assert captured["served"] is True
