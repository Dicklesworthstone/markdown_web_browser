"""Recover uncertain crawl submissions without starting another frontier."""

import json
from pathlib import Path
import shlex
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from scripts import mdwb_cli


_SEED = "https://example.org/start"


def _receipt(**changes):
    return {
        "crawl_id": "crawl-operation", "seed_url": _SEED, "status": "running",
        "started_at": "2026-12-08T14:00:00+00:00", "max_concurrency": 1,
        "child_job_ids": [], "queued_urls": [_SEED], **changes,
    }


def _status(status="completed", **changes):
    done = status == "completed"
    return {
        "crawl_id": "crawl-operation", "seed_url": _SEED, "status": status,
        "started_at": "2026-12-08T14:00:00+00:00",
        "finished_at": "2026-12-08T14:01:00+00:00" if done else None,
        "error": None, "cancel_requested": False,
        "max_pages": 10, "max_depth": 1, "max_concurrency": 1,
        "visited": 1, "active": 0 if done else 1, "completed": int(done),
        "failed": 0, "pending": 0, "queued_urls": [],
        "results": [{
            "url": _SEED, "status": "success" if done else "pending", "job_id": "capture-operation",
            "depth": 0, "discovered_links": 0, "error": None,
        }], **changes,
    }


@pytest.fixture
def install_http(monkeypatch):
    def install(handler, *, api_base="https://api.example"):
        settings = mdwb_cli.APISettings(
            base_url=api_base, api_key="private-key", warning_log_path=Path("warnings"),
        )
        clients, options, sleeps = [], [], []

        def client_factory(settings, **kwargs):
            client = httpx.Client(base_url=settings.base_url, transport=httpx.MockTransport(handler))
            clients.append(client)
            options.append(kwargs)
            return client

        def sleep(seconds):
            sleeps.append(seconds)
            assert len(sleeps) < 12, "Crawl observation did not terminate"

        monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda *args: settings)
        monkeypatch.setattr(mdwb_cli, "_client", client_factory)
        monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(sleep=sleep))
        return clients, options, sleeps

    return install


@pytest.mark.parametrize("explicit_key", [None, "fixed-operation"])
@pytest.mark.parametrize("json_output", [False, True])
def test_crawl_retries_identical_admission_and_then_observes_only_the_parent(
    install_http, monkeypatch, explicit_key, json_output,
):
    requests, emitted = [], []
    original_echo = mdwb_cli.typer.echo

    def echo(message=None, **kwargs):
        emitted.append((message, kwargs.get("err", False)))
        return original_echo(message, **kwargs)

    monkeypatch.setattr(mdwb_cli.typer, "echo", echo)

    def serve(request):
        requests.append(request)
        if request.method == "POST":
            assert request.url.path == "/jobs/crawl"
            assert emitted[0] == (f"Idempotency key: {request.headers['Idempotency-Key']}", True)
            if len(requests) < 3:
                raise httpx.ReadTimeout("Receipt lost after admission", request=request)
            return httpx.Response(202, json=_receipt())
        assert request.url.path == "/crawl/crawl-operation"
        return httpx.Response(200, json=_status())

    clients, options, sleeps = install_http(serve)
    arguments = ["crawl", _SEED, "--no-http2"]
    if explicit_key is not None:
        arguments += ["--idempotency-key", explicit_key]
    if json_output:
        arguments.append("--json")
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == 0, result.output
    assert [request.method for request in requests] == ["POST", "POST", "POST", "GET"]
    keys = {request.headers["Idempotency-Key"] for request in requests[:3]}
    assert len(keys) == 1 and len({request.content for request in requests[:3]}) == 1
    if explicit_key is not None:
        assert keys == {explicit_key}
    if json_output:
        output = json.loads(result.stdout)
        assert {key: value for key, value in output.items() if key not in {"idempotency_key", "next_actions"}} == _status()
        assert keys == {output["idempotency_key"]}
        assert shlex.split(output["next_actions"][0])[:4] == ["mdwb", "crawls", "show", "crawl-operation"]
    assert "Idempotency key:" in result.stderr
    assert sleeps == [0.25, 0.5]
    assert options[0]["http2"] is False and all(client.is_closed for client in clients)


def test_lost_crawl_receipt_recovery_replays_all_frozen_options_and_safe_api_path(install_http):
    requests = []

    def serve(request):
        requests.append(request)
        assert request.method == "POST" and request.url.path == "/prefix/jobs/crawl"
        if len(requests) <= 3:
            raise httpx.ReadError("secret private-key must not leak", request=request)
        payload = json.loads(request.content)
        return httpx.Response(202, json=_receipt(
            seed_url=payload["url"], queued_urls=[payload["url"]], max_concurrency=3,
        ))

    clients, options, sleeps = install_http(
        serve, api_base="https://name:secret@api.example/prefix?token=hidden#fragment",
    )
    first = CliRunner().invoke(mdwb_cli.cli, [
        "crawl", "https://BÜCHER.example/start?x=1&y=2", "--max-pages", "7", "--max-depth", "2",
        "--max-concurrency", "3", "--crawl-delay-ms", "1200", "--domain-allowlist", "BÜCHER.example.:443,docs.example",
        "--no-respect-robots", "--no-cache", "--profile", "research", "--ocr-policy", "focr",
        "--priority", "high",
        "--no-watch", "--poll-interval", "0.4", "--no-http2", "--json", "--idempotency-key=--opaque-crawl",
    ])
    assert first.exit_code == 1, first.output
    uncertain = json.loads(first.stdout)
    assert uncertain["error"]["code"] == "admission_uncertain"
    assert uncertain["idempotency_key"] == "--opaque-crawl"
    recovery = shlex.split(uncertain["next_actions"][0])
    assert recovery[:2] == ["mdwb", "crawl"]
    assert recovery[recovery.index("--api-base") + 1] == "https://api.example/prefix"
    assert "--idempotency-key=--opaque-crawl" in recovery
    assert all(secret not in first.output for secret in ("secret", "private-key", "hidden", "fragment"))
    second = CliRunner().invoke(mdwb_cli.cli, recovery[1:])
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["crawl_id"] == "crawl-operation"
    assert len({request.content for request in requests}) == 1
    assert {request.headers["Idempotency-Key"] for request in requests} == {"--opaque-crawl"}
    payload = json.loads(requests[0].content)
    assert payload == {
        "url": "https://xn--bcher-kva.example/start?x=1&y=2", "max_pages": 7, "max_depth": 2,
        "max_concurrency": 3, "domain_allowlist": ["xn--bcher-kva.example", "docs.example"],
        "respect_robots_txt": False, "crawl_delay_ms": 1200, "reuse_cache": False,
        "profile_id": "research", "ocr_policy": "focr",
        "priority": "high",
    }
    assert sleeps == [0.25, 0.5] and all(option["http2"] is False for option in options)
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("key", ["", "has space", "x" * 201, "nonascii-é"])
def test_crawl_invalid_key_is_rejected_before_network(install_http, key):
    clients, _, _ = install_http(lambda request: pytest.fail("Invalid key reached HTTP"))
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--idempotency-key", key, "--json"])
    assert result.exit_code == 2 and not clients


@pytest.mark.parametrize("poll_interval", ["nan", "inf"])
def test_crawl_nonfinite_poll_interval_is_rejected_before_network(install_http, poll_interval):
    clients, _, _ = install_http(lambda request: pytest.fail("Invalid interval reached HTTP"))
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--poll-interval", poll_interval])
    assert result.exit_code == 2 and not clients


@pytest.mark.parametrize("status_code", [409, 410, 503])
def test_crawl_http_refusals_are_not_retried(install_http, status_code):
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(status_code, json={"detail": {"code": "crawl-refused", "message": "Inspect the prior crawl"}})

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--idempotency-key", "known-crawl", "--json"])
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["error"]["code"] == "crawl-refused" and output["error"]["http_status"] == status_code
    assert output["idempotency_key"] == "known-crawl" and output["next_actions"]
    assert len(requests) == 1 and not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize("receipt", [
    [], {}, _receipt(crawl_id=""), _receipt(crawl_id=12), _receipt(seed_url="https://other.example/"),
    _receipt(status="unknown"), _receipt(max_concurrency=2), _receipt(started_at="not-a-time"),
])
def test_invalid_initial_receipt_keeps_the_operation_key_without_following_it(install_http, receipt):
    requests = []

    def serve(request):
        requests.append(request)
        assert request.method == "POST"
        return httpx.Response(202, json=receipt)

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--json"])
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["error"]["code"] == "admission_uncertain"
    assert output["idempotency_key"] == requests[0].headers["Idempotency-Key"]
    assert shlex.split(output["next_actions"][0])[:2] == ["mdwb", "crawl"]
    assert len(requests) == 1 and not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize("changes", [
    {"crawl_id": "other-crawl"}, {"seed_url": "https://other.example/"},
    {"max_concurrency": 2}, {"status": "unknown"}, {"completed": "1"}, {"failed": -1},
    {"active": 1}, {"finished_at": None}, {"finished_at": "not-a-time"},
    {"finished_at": "2026-12-08T14:01:00"}, {"started_at": "2026-12-08T15:00:00+00:00"},
])
def test_invalid_parent_status_retains_the_last_acknowledged_crawl(install_http, changes):
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(202 if request.method == "POST" else 200, json=
                              _receipt() if request.method == "POST" else _status(**changes))

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--json"])
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["crawl_id"] == "crawl-operation" and output["seed_url"] == _SEED
    assert output["status"] == "running" and output["error"]["code"] == "invalid_response"
    assert shlex.split(output["next_actions"][0])[:4] == ["mdwb", "crawls", "show", "crawl-operation"]
    assert [request.method for request in requests] == ["POST", "GET"]
    assert not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize("acknowledged", [False, True])
def test_crawl_interrupt_keeps_recovery_identity_without_cancellation(install_http, monkeypatch, acknowledged):
    requests = []

    def interrupt(seconds):
        raise KeyboardInterrupt

    def serve(request):
        requests.append(request)
        if not acknowledged:
            raise KeyboardInterrupt
        return httpx.Response(202 if request.method == "POST" else 200, json=
                              _receipt() if request.method == "POST" else _status("running"))

    clients, _, _ = install_http(serve)
    monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(sleep=interrupt))
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--idempotency-key", "interrupted-crawl", "--json"])
    assert result.exit_code == 130, result.output
    output = json.loads(result.stdout)
    assert output["idempotency_key"] == "interrupted-crawl" and output["interrupted"]
    if acknowledged:
        assert output["crawl_id"] == "crawl-operation" and output["active"] == 1
        assert output["error"]["code"] == "interrupted"
        assert shlex.split(output["next_actions"][0])[:4] == ["mdwb", "crawls", "show", "crawl-operation"]
    else:
        assert output["error"]["code"] == "admission_uncertain"
    assert all("cancel" not in request.url.path for request in requests)
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.parametrize("failures", [0, 1])
def test_completed_receipt_reads_member_outcomes_before_claiming_success(install_http, watch, failures):
    requests = []
    final = _status(
        completed=1 - failures, failed=failures,
        results=[{
            "url": _SEED, "status": "failed" if failures else "success", "job_id": "capture-operation",
            "depth": 0, "discovered_links": 0, "error": "Capture failed" if failures else None,
        }],
    )

    def serve(request):
        requests.append(request)
        return httpx.Response(202 if request.method == "POST" else 200, json=
                              _receipt(status="completed") if request.method == "POST" else final)

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--watch" if watch else "--no-watch", "--json"])
    assert result.exit_code == failures, result.output
    output = json.loads(result.stdout)
    assert output["status"] == "completed" and output["failed"] == failures
    assert [request.method for request in requests] == ["POST", "GET"]
    assert not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize("status,exit_code", [("pending", 0), ("running", 0), ("failed", 1), ("cancelled", 1)])
def test_no_watch_preserves_minimal_receipt_without_polling(install_http, status, exit_code):
    initial = {"crawl_id": "crawl-operation", "seed_url": _SEED, "status": status}
    requests = []

    def serve(request):
        requests.append(request)
        assert request.method == "POST"
        return httpx.Response(202, json=initial)

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--no-watch", "--json"])
    assert result.exit_code == exit_code, result.output
    output = json.loads(result.stdout)
    assert {key: value for key, value in output.items() if key not in {"idempotency_key", "next_actions"}} == initial
    assert len(requests) == 1 and not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize("failure", [404, 503, "transport"])
def test_crawl_parent_observation_failure_is_bounded_and_keeps_the_receipt(install_http, failure):
    requests = []

    def serve(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json=_receipt())
        if failure == "transport":
            raise httpx.ReadTimeout("status unavailable", request=request)
        return httpx.Response(failure, json={"detail": "Status unavailable"})

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--json"])
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["crawl_id"] == "crawl-operation" and output["status"] == "running"
    assert output["idempotency_key"] and output["error"]
    attempts = 1 if failure == 404 else 3
    assert [request.method for request in requests] == ["POST", *["GET"] * attempts]
    assert len(sleeps) == attempts - 1 and all(client.is_closed for client in clients)


@pytest.mark.parametrize("api_base", ["not-a-url", "ftp://api.example", "https://[invalid", "https://api.example:bad"])
@pytest.mark.parametrize("json_output", [False, True])
def test_crawl_invalid_api_configuration_has_a_controlled_error_without_http(install_http, api_base, json_output):
    clients, _, _ = install_http(lambda request: pytest.fail("Invalid configuration reached HTTP"), api_base=api_base)
    arguments = ["crawl", _SEED, "--api-base", api_base]
    if json_output:
        arguments.append("--json")
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == 1, result.output
    if json_output:
        assert json.loads(result.stdout)["error"]["code"] == "configuration_error"
    else:
        assert "Could not load a valid API configuration" in result.stderr
    assert not clients


def test_crawl_unreadable_local_configuration_has_a_controlled_json_error(monkeypatch):
    def unreadable(*args):
        raise OSError("private configuration path must not leak")

    monkeypatch.setattr(mdwb_cli, "_resolve_settings", unreadable)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--json"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "configuration_error"
    assert "private configuration path" not in result.output
