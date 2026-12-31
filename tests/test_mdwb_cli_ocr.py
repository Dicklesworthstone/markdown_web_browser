from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from app.rendering import FMD_VERSION
from app.schemas import AgentEnvelope
from scripts import mdwb_cli

REPO = Path(__file__).resolve().parents[1]
runner = CliRunner()


@pytest.fixture
def doctor(monkeypatch, tmp_path):
    """Run `mdwb doctor` with replaced settings; real programs stand in for the engines.

    Only the browser check is skipped: tests/test_full_capture.py starts the pinned browser.
    """
    import app.settings as settings_module

    original = settings_module.get_settings()

    async def browser(settings):
        return mdwb_cli._Check("Browser", True, "skipped")

    monkeypatch.setattr(mdwb_cli, "_check_browser", browser)
    monkeypatch.setattr(
        mdwb_cli,
        "_load_env_settings",
        lambda: mdwb_cli.APISettings(
            "http://user:secret@127.0.0.1:9",
            None,
            tmp_path / "warnings",
        ),
    )

    def run(
        *arguments: str,
        rendering: dict[str, Any] | None = None,
        group: tuple[str, ...] = (),
        **ocr: Any,
    ):
        cfg = replace(
            original,
            ocr=replace(original.ocr, **ocr),
            rendering=replace(original.rendering, **(rendering or {"executable": "no-such-fmd"})),
            storage=replace(original.storage, db_path=tmp_path / "runs.db"),
        )
        monkeypatch.setattr(settings_module, "get_settings", lambda: cfg)
        result = runner.invoke(mdwb_cli.cli, [*group, "doctor", *arguments])
        assert "secret" not in result.output
        return result

    return run


def _program(path: Path, script: str) -> str:
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return str(path)


def test_doctor_fails_when_the_engine_is_installed_but_cannot_read(doctor, tmp_path):
    focr = _program(tmp_path / "focr", "[ \"$1\" = --version ] && echo 'focr 0.10.0' || exit 5")
    result = doctor(
        "--ocr-policy", "focr", "--json", focr_executable=focr, focr_model="unlimited-ocr"
    )
    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert [(check["name"], check["ok"]) for check in report["checks"]] == [
        ("Browser", True),
        ("OCR", False),
        ("Exports", None),
        ("Server", None),
    ]


def test_agents_get_the_checks_in_their_usual_envelope(doctor, tmp_path):
    focr = _program(tmp_path / "focr", "[ \"$1\" = --version ] && echo 'focr 0.10.0' || exit 5")
    result = doctor(
        "--ocr-policy", "focr", group=("agent",), focr_executable=focr, focr_model="unlimited-ocr"
    )
    envelope = AgentEnvelope.model_validate_json(result.stdout)
    assert (result.exit_code, envelope.verb, envelope.status) == (1, "doctor", "error")
    assert envelope.diagnostics.error and envelope.diagnostics.error.code == "not_ready"
    assert envelope.diagnostics.error.message.startswith("OCR: ")
    [reading] = [check for check in envelope.data["checks"] if check["ok"] is False]
    assert reading["name"] == "OCR" and reading["fix"]
    if not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract unavailable")
    result = doctor("--ocr-policy", "tesseract", group=("agent",))
    envelope = AgentEnvelope.model_validate_json(result.stdout)
    assert (result.exit_code, envelope.status) == (0, "complete"), result.output
    assert {check["name"]: check["ok"] for check in envelope.data["checks"]} == {
        "Browser": True,
        "OCR": True,
        "Exports": None,
        "Server": None,
    }


def test_doctor_names_a_wrong_setting_instead_of_crashing():
    result = subprocess.run(
        [sys.executable, "-m", "scripts.mdwb_cli", "doctor", "--json"],
        cwd=REPO,
        env=os.environ | {"MDWB_OCR_BACKEND": "nonsense", "API_BASE_URL": "http://127.0.0.1:9"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1 and "Traceback" not in result.stderr, result.stderr
    [problem, _server] = json.loads(result.stdout)["checks"]
    assert problem["ok"] is False and "MDWB_OCR_BACKEND" in problem["detail"]


def test_doctor_names_a_missing_engine_and_how_to_get_it(doctor):
    result = doctor("--ocr-policy", "tesseract", tesseract_executable="no-such-tesseract")
    assert result.exit_code == 1
    assert "✗ OCR" in result.stdout and "apt-get install tesseract-ocr" in result.stdout
    assert "can capture pages" not in result.stdout


def test_doctor_sends_a_hosted_engine_a_real_request(doctor):
    received = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(401)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        result = doctor(
            server_url=f"http://127.0.0.1:{server.server_port}",
            api_key="sk-refused",
            local_url=None,
            backend="auto",
            remote_provider=None,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert received, "the check must reach the provider, not only resolve its address"
    assert result.exit_code == 1, result.output
    assert "✗ OCR" in result.stdout and "401" in result.stdout and "OLMOCR_API_KEY" in result.stdout
    assert "sk-refused" not in result.output


@pytest.mark.parametrize(("version", "mark"), [("0.0.1", "✗"), (None, "-")])
def test_doctor_reports_an_unusable_exporter_but_not_a_missing_one(doctor, tmp_path, version, mark):
    executable = (
        "no-such-fmd" if version is None else _program(tmp_path / "fmd", f"echo 'fmd {version}'")
    )
    result = doctor(
        "--ocr-policy",
        "tesseract",
        tesseract_executable="no-such-tesseract",
        rendering={"executable": executable},
    )
    [line] = [line for line in result.stdout.splitlines() if " Exports " in line]
    assert line.startswith(mark)
    if version:
        assert FMD_VERSION in line


def test_settings_and_data_stay_with_the_checkout_when_run_from_elsewhere(monkeypatch, tmp_path):
    """The launcher sets MDWB_HOME; another project's own .env must not reach `mdwb`."""
    from app.settings import get_settings
    from app.store import StorageConfig

    checkout, elsewhere = tmp_path / "checkout", tmp_path / "elsewhere"
    checkout.mkdir()
    elsewhere.mkdir()
    (checkout / ".env").write_text(
        "API_BASE_URL=http://from-checkout:1\nRUNS_DB_PATH=data/runs.db\n"
    )
    (elsewhere / ".env").write_text("API_BASE_URL=http://another-project:2\n")
    for name in ("API_BASE_URL", "RUNS_DB_PATH", "CACHE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(elsewhere)

    monkeypatch.setenv("MDWB_HOME", str(checkout))
    storage = get_settings.__wrapped__().storage
    assert mdwb_cli._load_env_settings().base_url == "http://from-checkout:1"
    assert storage.db_path == StorageConfig.from_env().db_path == checkout / "data/runs.db"
    assert storage.cache_root == StorageConfig.from_env().cache_root == checkout / ".cache"

    monkeypatch.delenv("MDWB_HOME")
    assert mdwb_cli._load_env_settings().base_url == "http://another-project:2"
    assert get_settings.__wrapped__().storage.db_path == Path("runs.db")


class StubClient:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses

    def get(self, path: str):  # noqa: ANN001
        return self.responses[path]

    def close(self) -> None:  # pragma: no cover - simple stub
        return None


class StubResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self):  # noqa: ANN001
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _fake_settings():
    return mdwb_cli.APISettings(
        base_url="http://localhost", api_key=None, warning_log_path=Path("ops/warnings.jsonl")
    )


def test_jobs_ocr_metrics_prints_table(monkeypatch):
    manifest = {
        "ocr_batches": [
            {
                "tile_ids": ["job-tile-0001", "job-tile-0002"],
                "latency_ms": 1200,
                "status_code": 200,
                "attempts": 1,
                "request_id": "req-1",
                "payload_bytes": 1024,
            }
        ],
        "ocr_quota": {"limit": 10, "used": 7, "threshold_ratio": 0.7, "warning_triggered": True},
        "seam_markers": [
            {"tile_index": 0, "position": "top", "hash": "abc123"},
            {"tile_index": 0, "position": "bottom", "hash": "def456"},
        ],
    }
    response = StubResponse({"id": "job", "manifest": manifest})
    stub = StubClient({"/jobs/job": response})
    monkeypatch.setattr(mdwb_cli, "_client", lambda settings, http2=True, **_: stub)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(mdwb_cli.cli, ["jobs", "ocr-metrics", "job"])

    assert result.exit_code == 0
    assert "OCR Batches" in result.output
    assert "req-1" in result.output
    assert "70%" in result.output
    assert "Seam Markers" in result.output


def test_jobs_ocr_metrics_json_output(monkeypatch):
    manifest = {
        "ocr_batches": [],
        "ocr_quota": {"limit": None, "used": None, "threshold_ratio": 0.7},
        "seam_markers": [{"tile_index": 2, "position": "top", "hash": "xyz999"}],
    }
    response = StubResponse({"id": "job", "manifest": manifest})
    stub = StubClient({"/jobs/job": response})
    monkeypatch.setattr(mdwb_cli, "_client", lambda settings, http2=True, **_: stub)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(mdwb_cli.cli, ["jobs", "ocr-metrics", "job", "--json"])

    assert result.exit_code == 0
    assert '"batches": []' in result.output
    assert '"seam_markers"' in result.output


def test_jobs_ocr_metrics_errors_when_manifest_missing(monkeypatch):
    response = StubResponse({"id": "job", "manifest": None})
    stub = StubClient({"/jobs/job": response})
    monkeypatch.setattr(mdwb_cli, "_client", lambda settings, http2=True, **_: stub)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(mdwb_cli.cli, ["jobs", "ocr-metrics", "job"])

    assert result.exit_code != 0
    assert "Manifest not available" in result.output


def test_show_command_prints_ocr_metrics(monkeypatch):
    manifest = {
        "ocr_batches": [
            {
                "tile_ids": ["job-tile-0001"],
                "latency_ms": 900,
                "status_code": 200,
                "attempts": 1,
                "payload_bytes": 2048,
            }
        ],
        "ocr_quota": {"limit": None, "used": None, "threshold_ratio": 0.7},
        "seam_markers": [{"tile_index": 5, "position": "bottom", "hash": "tail55"}],
    }
    snapshot = {"id": "job", "manifest": manifest}
    monkeypatch.setattr(
        mdwb_cli, "_fetch_job_snapshot", lambda job_id, settings, http2=True: snapshot
    )
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(mdwb_cli.cli, ["show", "job", "--ocr-metrics"])

    assert result.exit_code == 0
    assert "OCR Batches" in result.output
    assert "Seam Markers" in result.output
