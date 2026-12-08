"""Frozen-source reprocessing keeps overrides precise and reports final outcomes."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from scripts import mdwb_cli


_RECEIPT = {
    "original_job_id": "source-job",
    "new_job_id": "processed-job",
    "url": "https://example.com/captured-article",
    "state": "QUEUED",
    "source_checkpoint_sha256": "a" * 64,
}


@pytest.fixture
def install_http(monkeypatch):
    resolved = []
    clients = []
    options = []
    sleeps = []

    def resolve(base=None):
        resolved.append(base)
        return mdwb_cli.APISettings(
            base_url=base or "https://api.example", api_key=None, warning_log_path=Path("warnings"),
        )

    def install(handler):
        def client_factory(settings, **kwargs):
            client = httpx.Client(transport=httpx.MockTransport(handler))
            clients.append(client)
            options.append(kwargs)
            return client

        def sleep(seconds):
            sleeps.append(seconds)
            assert len(sleeps) < 5, "Reprocessing never reached a terminal CLI outcome"

        monkeypatch.setattr(mdwb_cli, "_resolve_settings", resolve)
        monkeypatch.setattr(mdwb_cli, "_client", client_factory)
        monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(sleep=sleep))
        return clients, options, sleeps, resolved

    return install


@pytest.mark.parametrize("arguments,body", [
    ([], {}),
    (["--no-semantic-post"], {"semantic_post_enabled": False}),
    (["--semantic-post"], {"semantic_post_enabled": True}),
    (["--ocr-policy", "luna", "--semantic-post-max-chars", "25000"],
     {"ocr_policy": "luna", "semantic_post_max_chars": 25000}),
])
def test_reprocess_sends_only_supplied_overrides_and_no_watch_does_not_poll(
    install_http, arguments, body,
):
    calls = []

    def serve(request):
        calls.append(request)
        assert request.method == "POST"
        assert request.url == "https://custom-api.example/jobs/source-job/reprocess"
        assert json.loads(request.content) == body
        return httpx.Response(202, json=_RECEIPT)

    clients, options, sleeps, resolved = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, [
        "jobs", "reprocess", "source-job", "--api-base", "https://custom-api.example",
        "--no-watch", "--json", "--no-http2", *arguments,
    ])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == _RECEIPT and result.stderr == ""
    assert len(calls) == 1 and not sleeps
    assert resolved == ["https://custom-api.example"]
    assert all(client.is_closed for client in clients)
    assert options == [{"http2": False, "timeout": 30.0}]


@pytest.mark.parametrize("terminal", ["DONE", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("json_output", [False, True])
def test_reprocess_waits_by_default_and_reports_final_outcome(install_http, terminal, json_output):
    calls = []
    states = ["OCR_WAITING", terminal]

    def serve(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            assert request.url.path == "/jobs/source-job/reprocess"
            assert json.loads(request.content) == {}
            return httpx.Response(202, json=_RECEIPT)
        assert request.url.path == "/jobs/processed-job"
        state = states.pop(0)
        return httpx.Response(200, json={
            "id": "processed-job", "state": state, "url": _RECEIPT["url"],
            "error": None if state in {"OCR_WAITING", "DONE"} else f"Capture {state.lower()}",
        })

    clients, options, sleeps, _ = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, [
        "jobs", "reprocess", "source-job", "--no-http2", *(["--json"] if json_output else []),
    ])
    assert result.exit_code == (0 if terminal == "DONE" else 1), result.output
    assert calls == [
        ("POST", "/jobs/source-job/reprocess"),
        ("GET", "/jobs/processed-job"), ("GET", "/jobs/processed-job"),
    ]
    assert sleeps == [1.0] and not states
    assert all(client.is_closed for client in clients)
    assert [option["http2"] for option in options] == [False, False]
    if json_output:
        payload = json.loads(result.stdout)
        assert result.stderr == ""
        assert {key: value for key, value in payload.items() if key != "completion"} == _RECEIPT
        assert payload["completion"]["ok"] is (terminal == "DONE")
        assert payload["completion"]["items"][0]["job_id"] == "processed-job"
        assert payload["completion"]["items"][0]["state"] == terminal
    else:
        assert "Reprocess submitted" in result.stdout and "Completion:" in result.stdout
        assert terminal.lower() in result.stdout


@pytest.mark.parametrize("status_code", [404, 409, 422, 503])
@pytest.mark.parametrize("json_output", [False, True])
def test_reprocess_admission_errors_are_readable_and_never_retried(
    install_http, status_code, json_output,
):
    calls = []
    detail = "The saved capture cannot be reprocessed"

    def serve(request):
        calls.append(request)
        assert request.method == "POST"
        return httpx.Response(status_code, json={"detail": detail})

    clients, _, sleeps, _ = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, [
        "jobs", "reprocess", "source-job", *(["--json"] if json_output else []),
    ])
    assert result.exit_code == 1
    assert len(calls) == 1 and not sleeps
    assert all(client.is_closed for client in clients)
    if json_output:
        assert json.loads(result.stdout) == {
            "status": "error", "detail": detail, "http_status": status_code,
        }
        assert result.stderr == ""
    else:
        assert "Reprocess failed" in result.stdout and detail in result.stdout


@pytest.mark.parametrize("json_output", [False, True])
def test_reprocess_lost_receipt_does_not_resubmit(install_http, json_output):
    calls = []

    def serve(request):
        calls.append(request)
        raise httpx.ReadError("Connection lost after request", request=request)

    clients, _, sleeps, _ = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, [
        "jobs", "reprocess", "source-job", *(["--json"] if json_output else []),
    ])
    assert result.exit_code == 1
    assert len(calls) == 1 and not sleeps
    assert all(client.is_closed for client in clients)
    if json_output:
        payload = json.loads(result.stdout)
        assert payload["status"] == "error"
        assert "inspect your jobs" in payload["detail"]
    else:
        assert "Reprocess failed" in result.stdout and "inspect your jobs" in result.stdout


@pytest.mark.parametrize("limit", ["0", "200001"])
def test_reprocess_invalid_character_limit_never_submits(install_http, limit):
    def serve(request):
        pytest.fail("Invalid semantic limits must be rejected before network IO")

    clients, _, _, _ = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, [
        "jobs", "reprocess", "source-job", "--semantic-post-max-chars", limit,
    ])
    assert result.exit_code == 2
    assert not clients
