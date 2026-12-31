"""Tests for the depth-1 crawler, semantic post opt-in, and SLO rollup endpoint."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shlex
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from app import semantic_post
from app.citations import write_inline
from app.main import _compute_live_slo_summary, app
from app.schemas import JobCreateRequest
from scripts import mdwb_cli


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# Crawl endpoint surface
# ---------------------------------------------------------------------------


def test_crawl_request_schema_round_trip() -> None:
    from app.schemas import CrawlRequest

    req = CrawlRequest(
        url="https://example.com",
        max_pages=5,
        max_depth=1,
        max_concurrency=3,
        domain_allowlist=["example.com", "docs.example.com"],
        respect_robots_txt=False,
        crawl_delay_ms=250,
        reuse_cache=False,
    )
    payload = req.model_dump()
    assert payload["max_pages"] == 5
    assert payload["max_concurrency"] == 3
    assert payload["domain_allowlist"] == ["example.com", "docs.example.com"]
    # Round-trip via JSON
    again = CrawlRequest(**payload)
    assert str(again.url).startswith("https://example.com")
    assert CrawlRequest(url="https://example.com").max_concurrency == 1


def test_crawl_domain_scopes_have_one_canonical_api_and_recovery_contract():
    from dataclasses import asdict

    from app.crawler import CrawlConfig
    from app.schemas import CrawlRequest

    domains = [
        " EXAMPLE.com.:443 ",
        "example.com",
        "BÜCHER.de.",
        "xn--bcher-kva.de:8443",
        "[2001:0DB8:0:0:0:0:0:1]:8080",
        "2001:db8::1",
        "127.1:80",
    ]
    expected = ["example.com", "xn--bcher-kva.de", "[2001:db8::1]", "127.0.0.1"]
    request = CrawlRequest(url="https://example.com", domain_allowlist=domains)
    config = CrawlConfig(seed_url=str(request.url), domain_allowlist=domains)
    restored = CrawlConfig(**asdict(config))
    assert (
        request.domain_allowlist == config.domain_allowlist == restored.domain_allowlist == expected
    )
    assert domains[0] == " EXAMPLE.com.:443 "  # Do not mutate the caller's list.


@pytest.mark.parametrize(
    ("domains", "url", "allowed"),
    [
        (["example.com:443"], "https://docs.EXAMPLE.com.:8443/article", True),
        (["example.com"], "https://example.com.attacker.test/article", False),
        (["example.com"], "https://not-example.com/article", False),
        (["BÜCHER.de."], "https://docs.xn--bcher-kva.de/article", True),
        (["xn--bcher-kva.de"], "https://BÜCHER.de.:8443/article", True),
        (["[2001:db8::1]:443"], "https://[2001:0DB8:0:0:0:0:0:1]:8443/article", True),
        (["2001:db8::1"], "https://[2001:db8::2]/article", False),
        (["[2001:db8::1]"], "https://[2001:dead::1]/article", False),
        (["127.0.0.1"], "http://127.1:8080/article", True),
        (["127.0.0.1"], "http://127.0.0.2/article", False),
        (["example.com"], "https://example.com:password@attacker.test/article", False),
        (["example.com"], "https://user@example.com/article", False),
        (["example.com"], "https://example.com\\attacker.test/article", False),
        ([], "https://any.example/article", True),
        ([], "https://user:password@any.example/article", False),
        ([], "https://example.com:0/article", False),
        ([], "https://example.com:bad/article", False),
        ([], "https://example..com/article", False),
        ([], "file:///tmp/article", False),
    ],
)
def test_crawl_scope_uses_the_actual_canonical_host(domains, url, allowed):
    from app.crawler import CrawlConfig, CrawlOrchestrator

    config = CrawlConfig(seed_url="https://example.com", domain_allowlist=domains)
    crawler = CrawlOrchestrator()
    assert crawler._should_crawl(url, config, 1) is allowed
    assert not crawler._should_crawl(url, config, 2)


@pytest.mark.parametrize(
    "domain",
    [
        "",
        " ",
        "https://example.com",
        "example.com/path",
        "example.com?query",
        "example.com#fragment",
        "user@example.com",
        "example.com:password@attacker.test",
        "example.com:0",
        "example.com:65536",
        "example.com:bad",
        "example.com:",
        "[2001:db8::1]:bad",
        "[2001:db8::1",
        "[fe80::1%eth0]",
        "example.com\\other.test",
        ".example.com",
        "example..com",
        "example.com..",
        "*.example.com",
        "exam\nple.com",
    ],
)
def test_crawl_rejects_invalid_domain_scope_before_admission(monkeypatch, client, domain):
    from app.crawler import CrawlConfig

    class NeverAdmit:
        async def start_crawl_request(self, *args, **kwargs):
            raise AssertionError("An invalid domain scope reached admission")

    monkeypatch.setattr("app.main._crawler", NeverAdmit())
    response = client.post(
        "/jobs/crawl",
        json={"url": "https://example.com", "domain_allowlist": [domain]},
    )
    assert response.status_code == 422
    with pytest.raises(ValueError, match="domain allowlist"):
        CrawlConfig(seed_url="https://example.com", domain_allowlist=[domain])


@pytest.mark.parametrize("domains", ["example.com", None, [None], [123]])
def test_recovered_crawl_rejects_malformed_domain_scope_container(domains):
    from app.crawler import CrawlConfig

    with pytest.raises(ValueError, match="domain allowlist"):
        CrawlConfig(seed_url="https://example.com", domain_allowlist=domains)


@pytest.mark.parametrize("limit", [0, 17, True, 1.5, "2"])
def test_crawl_rejects_invalid_concurrency_before_admission(monkeypatch, client, limit):
    class NeverAdmit:
        async def start_crawl_request(self, *args, **kwargs):
            raise AssertionError("An invalid concurrency limit reached admission")

    monkeypatch.setattr("app.main._crawler", NeverAdmit())
    response = client.post(
        "/jobs/crawl",
        json={"url": "https://example.com", "max_concurrency": limit},
    )
    assert response.status_code == 422


def test_crawl_endpoint_returns_crawl_id(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """POST /jobs/crawl should return a crawl_id without actually launching."""
    fake_state: dict[str, object] = {}

    class _FakeOrchestrator:
        async def start_crawl_request(self, request, *, idempotency_key=None):  # noqa: ANN001
            fake_state["seed"] = str(request.url)
            fake_state["max_concurrency"] = request.max_concurrency
            fake_state["options"] = (request.profile_id, request.ocr_policy, request.reuse_cache)
            fake_state["idempotency_key"] = idempotency_key
            return "crawl_test123"

        async def aget_crawl_status(self, crawl_id: str):  # noqa: ANN001
            return {
                "crawl_id": crawl_id,
                "seed_url": fake_state.get("seed", ""),
                "status": "running",
                "started_at": "2026-01-01T00:00:00Z",
                "finished_at": None,
                "max_pages": 10,
                "max_depth": 1,
                "max_concurrency": fake_state["max_concurrency"],
                "active": 2,
                "visited": 0,
                "completed": 0,
                "failed": 0,
                "pending": 1,
                "queued_urls": [fake_state.get("seed", "")],
                "results": [],
            }

    monkeypatch.setattr("app.main._crawler", _FakeOrchestrator())
    response = client.post(
        "/jobs/crawl",
        json={
            "url": "https://example.com",
            "max_pages": 5,
            "max_concurrency": 3,
            "domain_allowlist": ["example.com"],
            "respect_robots_txt": True,
            "crawl_delay_ms": 500,
            "reuse_cache": True,
        },
    )
    assert response.status_code == 202
    body = response.json()
    assert body["crawl_id"] == "crawl_test123"
    assert body["seed_url"].rstrip("/") == "https://example.com"
    assert fake_state["options"] == (None, None, True)
    assert fake_state["idempotency_key"] is None
    assert body["max_concurrency"] == fake_state["max_concurrency"] == 3
    status = client.get("/crawl/crawl_test123")
    assert status.status_code == 200
    assert status.json()["max_concurrency"] == 3
    assert status.json()["active"] == 2


def test_crawl_status_endpoint_returns_not_found(client: TestClient) -> None:
    response = client.get("/crawl/does-not-exist")
    assert response.status_code == 404


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize(
    ("terminal", "exit_code"),
    [
        ("completed", 0),
        ("failed", 1),
        ("cancelled", 1),
    ],
)
def test_crawl_cli_stops_at_terminal_state_and_keeps_json_clean(
    monkeypatch,
    json_output,
    terminal,
    exit_code,
):
    """Exercise the public CLI over controlled HTTP; no live capture is claimed."""
    url = "https://example.org/start"
    result_status = {"completed": "success", "failed": "failed", "cancelled": "cancelled"}[terminal]
    final = {
        "crawl_id": "crawl-fixture",
        "seed_url": url,
        "status": terminal,
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:01:00Z",
        "error": "capture failed" if terminal == "failed" else None,
        "cancel_requested": terminal == "cancelled",
        "max_pages": 3,
        "max_depth": 1,
        "max_concurrency": 3,
        "active": 0,
        "visited": 1,
        "completed": int(terminal == "completed"),
        "failed": int(terminal == "failed"),
        "pending": 0,
        "queued_urls": [],
        "source_crawl_id": None,
        "reused_pages": 0,
        "results": [
            {
                "url": url,
                "status": result_status,
                "job_id": "capture-fixture",
                "depth": 0,
                "discovered_links": 0,
                "error": None,
            }
        ],
    }
    snapshots = [
        {
            **final,
            "status": "running",
            "finished_at": None,
            "error": None,
            "visited": 0,
            "completed": 0,
            "failed": 0,
            "pending": 1,
            "queued_urls": [url],
            "results": [],
        },
        {
            **final,
            "status": "running",
            "finished_at": None,
            "error": None,
            "visited": 1,
            "active": 1,
            "completed": 0,
            "failed": 0,
            "pending": 0,
            "queued_urls": [],
            "results": [],
        },
        final,
    ]
    calls = []
    sleeps = []

    def serve(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            assert request.url.path == "/jobs/crawl"
            assert request.headers["Idempotency-Key"] == "crawl-cli-test"
            assert json.loads(request.content) == {
                "url": url,
                "max_pages": 3,
                "max_depth": 1,
                "max_concurrency": 3,
                "domain_allowlist": ["example.org"],
                "respect_robots_txt": True,
                "crawl_delay_ms": 500,
                "reuse_cache": False,
                "profile_id": "research",
                "ocr_policy": "focr",
            }
            return httpx.Response(
                202,
                json={
                    "crawl_id": "crawl-fixture",
                    "seed_url": url,
                    "status": "running",
                    "queued_urls": [url],
                },
            )
        assert request.method == "GET" and request.url.path == "/crawl/crawl-fixture"
        # An extra request raises immediately instead of hanging the regression.
        assert snapshots, "The CLI polled after observing a terminal crawl"
        return httpx.Response(200, json=snapshots.pop(0))

    settings = mdwb_cli.APISettings(
        base_url="https://api.example",
        api_key=None,
        warning_log_path=Path("warnings"),
    )
    client = httpx.Client(transport=httpx.MockTransport(serve))
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda *args: settings)
    monkeypatch.setattr(mdwb_cli, "_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(sleep=sleeps.append))
    arguments = [
        "crawl",
        url,
        "--watch",
        "--max-pages",
        "3",
        "--domain-allowlist",
        "example.org",
        "--max-concurrency",
        "3",
        "--profile",
        "research",
        "--ocr-policy",
        "focr",
        "--no-cache",
        "--poll-interval",
        "0.01",
        "--idempotency-key",
        "crawl-cli-test",
    ]
    if json_output:
        arguments.append("--json")
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == exit_code, result.output
    assert calls == [
        ("POST", "/jobs/crawl"),
        ("GET", "/crawl/crawl-fixture"),
        ("GET", "/crawl/crawl-fixture"),
        ("GET", "/crawl/crawl-fixture"),
    ]
    assert sleeps == [0.01, 0.01] and not snapshots
    assert client.is_closed
    if json_output:
        # Parsing ALL stdout rejects both initial/progress text and extra JSON.
        output = json.loads(result.stdout)
        assert output.pop("idempotency_key") == "crawl-cli-test"
        assert output.pop("next_actions") == [
            "mdwb crawls show crawl-fixture --api-base https://api.example --json",
        ]
        assert output == final
        assert result.stderr == "Idempotency key: crawl-cli-test\n"
    else:
        assert "status=running" in result.stdout
        assert result.stdout.count("status=running") == 2
        assert "1 active" in result.stdout
        assert f"status={terminal}" in result.stdout
        assert f"[{result_status:>7}] {url} job_id=capture-fixture" in result.stdout


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--max-concurrency", "0"),
        ("--max-concurrency", "17"),
        ("--max-pages", "0"),
        ("--max-pages", "201"),
        ("--max-depth", "-1"),
        ("--max-depth", "3"),
        ("--crawl-delay-ms", "-1"),
        ("--crawl-delay-ms", "60001"),
        ("--poll-interval", "0"),
    ],
)
def test_crawl_cli_rejects_invalid_limits_before_http(monkeypatch, option, value):
    def no_client(*args, **kwargs):
        raise AssertionError("Invalid CLI limits reached HTTP admission")

    monkeypatch.setattr(mdwb_cli, "_client", no_client)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", "https://example.com", option, value])
    assert result.exit_code == 2, result.output


def test_crawl_cli_no_watch_returns_only_admission_json(monkeypatch):
    initial = {
        "crawl_id": "crawl-fixture",
        "seed_url": "https://example.org/start",
        "status": "running",
        "queued_urls": ["https://example.org/start"],
    }
    calls = []

    def serve(request):
        calls.append((request.method, request.url.path))
        assert request.method == "POST" and request.url.path == "/jobs/crawl"
        assert request.headers["Idempotency-Key"] == "crawl-cli-no-watch"
        return httpx.Response(202, json=initial)

    settings = mdwb_cli.APISettings(
        base_url="https://api.example",
        api_key=None,
        warning_log_path=Path("warnings"),
    )
    client = httpx.Client(transport=httpx.MockTransport(serve))
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda *args: settings)
    monkeypatch.setattr(mdwb_cli, "_client", lambda *args, **kwargs: client)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawl",
            initial["seed_url"],
            "--no-watch",
            "--json",
            "--idempotency-key",
            "crawl-cli-no-watch",
        ],
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output.pop("idempotency_key") == "crawl-cli-no-watch"
    assert output.pop("next_actions") == [
        "mdwb crawls show crawl-fixture --api-base https://api.example --json",
    ]
    assert output == initial
    assert result.stderr == "Idempotency key: crawl-cli-no-watch\n"
    assert calls == [("POST", "/jobs/crawl")]
    assert client.is_closed


def _crawl_snapshot(status="running", *, cancel_requested=False):
    terminal = status in {"completed", "failed", "cancelled"}
    return {
        "crawl_id": "saved-crawl",
        "seed_url": "https://example.org/start",
        "status": status,
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:01:00Z" if terminal else None,
        "error": "Page capture failed" if status == "failed" else None,
        "cancel_requested": cancel_requested,
        "max_pages": 5,
        "max_depth": 2,
        "max_concurrency": 2,
        "visited": 2,
        "completed": 1,
        "failed": int(status == "failed"),
        "active": 0 if terminal else 1,
        "pending": 0 if terminal else 1,
        "queued_urls": [] if terminal else ["https://example.org/next"],
        "source_crawl_id": None,
        "reused_pages": 0,
        "results": [
            {
                "url": "https://example.org/start",
                "status": "success",
                "job_id": "saved-capture",
                "depth": 0,
                "discovered_links": 1,
                "error": None,
            }
        ],
    }


@pytest.fixture
def crawl_cli_http(monkeypatch):
    """Keep the actual authenticated CLI client; substitute only its HTTP transport."""
    settings = mdwb_cli.APISettings(
        base_url="https://api.example",
        api_key="test-crawl-secret",
        warning_log_path=Path("warnings"),
    )
    monkeypatch.setattr(mdwb_cli, "_load_env_settings", lambda: settings)
    original_client = mdwb_cli._PatientClient
    opened = []
    calls = []

    def install(handler):
        def serve(request):
            calls.append(request)
            assert request.headers["Authorization"] == "Bearer test-crawl-secret"
            assert request.headers["X-API-Key"] == "test-crawl-secret"
            return handler(request)

        def make_client(*args, **kwargs):
            client = original_client(*args, transport=httpx.MockTransport(serve), **kwargs)
            opened.append(client)
            return client

        monkeypatch.setattr(mdwb_cli, "_PatientClient", make_client)
        return calls, opened

    return install


@pytest.mark.parametrize("status", [None, "pending", "running", "completed", "failed", "cancelled"])
@pytest.mark.parametrize("json_output", [False, True])
def test_crawls_list_cli_preserves_catalog_and_filters(crawl_cli_http, status, json_output):
    summary = {
        key: value
        for key, value in _crawl_snapshot(status or "running").items()
        if key not in {"queued_urls", "results"}
    }
    filters = {"status": status} if status else {}
    catalog = {"items": [summary], "total": 2 if status else 6, "filtered": 1, "filters": filters}

    def serve(request):
        assert request.method == "GET" and request.url.path == "/custom/v1/crawl"
        assert dict(request.url.params) == (
            {"status": status, "limit": "1", "offset": "1"}
            if status
            else {"limit": "50", "offset": "0"}
        )
        assert request.content == b""
        return httpx.Response(200, json=catalog)

    calls, opened = crawl_cli_http(serve)
    arguments = ["crawls", "list", "--api-base", "https://api.example/custom/v1", "--no-http2"]
    if status:
        arguments += ["--status", status, "--limit", "1", "--offset", "1"]
    if json_output:
        arguments.append("--json")
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == 0, result.output
    assert len(calls) == len(opened) == 1 and opened[0].is_closed
    assert result.stderr == ""
    if json_output:
        assert json.loads(result.stdout) == catalog and len(result.stdout.splitlines()) == 1
    else:
        assert f"Showing 1 of {catalog['total']} matching crawls; offset=" in result.stdout
        assert (
            "crawl_id=saved-crawl" in result.stdout
            and f"status={summary['status']}" in result.stdout
        )
        assert "https://example.org/start" in result.stdout


def test_crawls_list_cli_empty_catalog(crawl_cli_http):
    calls, _ = crawl_cli_http(
        lambda request: httpx.Response(
            200,
            json={"items": [], "total": 0, "filtered": 0, "filters": {}},
        )
    )
    result = CliRunner().invoke(mdwb_cli.cli, ["crawls", "list"])
    assert result.exit_code == 0 and "Showing 0 of 0 matching crawls; offset=0" in result.stdout
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("verb", "status"),
    [
        ("show", "running"),
        ("show", "failed"),
        ("cancel", "running"),
        ("cancel", "cancelled"),
        ("cancel", "completed"),
        ("cancel", "failed"),
    ],
)
@pytest.mark.parametrize("json_output", [False, True])
def test_crawls_show_and_cancel_report_observed_state(crawl_cli_http, verb, status, json_output):
    snapshot = _crawl_snapshot(
        status, cancel_requested=verb == "cancel" and status in {"running", "cancelled"}
    )

    def serve(request):
        assert request.method == ("POST" if verb == "cancel" else "GET")
        assert request.url.path == "/custom/v1/crawl/saved-crawl" + (
            "/cancel" if verb == "cancel" else ""
        )
        assert not request.url.params and request.content == b""
        return httpx.Response(200, json=snapshot)

    calls, opened = crawl_cli_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            verb,
            "saved-crawl",
            "--api-base",
            "https://api.example/custom/v1",
            "--no-http2",
            *(["--json"] if json_output else []),
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(calls) == len(opened) == 1 and opened[0].is_closed
    assert result.stderr == ""
    if json_output:
        assert json.loads(result.stdout) == snapshot and len(result.stdout.splitlines()) == 1
    else:
        assert f"status={status}" in result.stdout
        if verb == "show":
            assert "job_id=saved-capture" in result.stdout
            if status == "running":
                assert "[pending] https://example.org/next" in result.stdout
        elif status == "running":
            assert (
                "Cancellation requested" in result.stdout
                and "Cancellation completed" not in result.stdout
            )
            continuation = result.stdout.split("Inspect progress with ", 1)[1].strip()
            assert shlex.split(continuation) == [
                "mdwb",
                "crawls",
                "show",
                "saved-crawl",
                "--api-base",
                "https://api.example/custom/v1",
                "--no-http2",
            ]
        elif status == "cancelled":
            assert "Cancellation completed" in result.stdout
        else:
            assert (
                "already terminal" in result.stdout
                and "Cancellation completed" not in result.stdout
            )


@pytest.mark.parametrize("verb", ["list", "show", "cancel"])
@pytest.mark.parametrize("http_status", [401, 404, 503])
def test_crawls_cli_http_errors_are_one_json_object(crawl_cli_http, verb, http_status):
    calls, opened = crawl_cli_http(
        lambda request: httpx.Response(
            http_status,
            json={"detail": "Internal error with test-crawl-secret"},
        )
    )
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            verb,
            *([] if verb == "list" else ["saved-crawl"]),
            "--json",
        ],
    )
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == f"http_{http_status}"
    assert len(result.stdout.splitlines()) == 1 and result.stderr == ""
    assert "test-crawl-secret" not in result.output
    assert len(calls) == len(opened) == 1 and opened[0].is_closed


@pytest.mark.parametrize(
    ("verb", "failure"),
    [
        ("list", "transport"),
        ("list", "json"),
        ("list", "schema"),
        ("show", "identity"),
        ("cancel", "status"),
        ("cancel", "unacknowledged"),
        ("cancel", "false_string"),
    ],
)
@pytest.mark.parametrize("json_output", [False, True])
def test_crawls_cli_refuses_unobserved_success(crawl_cli_http, verb, failure, json_output):
    def serve(request):
        if failure == "transport":
            raise httpx.ReadTimeout("test-crawl-secret", request=request)
        if failure == "json":
            return httpx.Response(200, text="not json")
        snapshot = _crawl_snapshot()
        if failure == "schema":
            snapshot = {"items": [snapshot]}
        elif failure == "identity":
            snapshot["crawl_id"] = "someone-else"
        elif failure == "status":
            snapshot["status"] = "unknown"
        elif failure == "false_string":
            snapshot["cancel_requested"] = "false"
        return httpx.Response(200, json=snapshot)

    calls, opened = crawl_cli_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            verb,
            *([] if verb == "list" else ["saved-crawl"]),
            *(["--json"] if json_output else []),
        ],
    )
    assert result.exit_code == 1, result.output
    code = {
        "transport": "unavailable",
        "unacknowledged": "cancel_not_acknowledged",
        "false_string": "cancel_not_acknowledged",
    }.get(failure, "invalid_response")
    if json_output:
        assert json.loads(result.stdout)["error"]["code"] == code
        assert len(result.stdout.splitlines()) == 1 and result.stderr == ""
    else:
        assert result.stdout == "" and result.stderr.strip()
    assert "test-crawl-secret" not in result.output
    assert len(calls) == len(opened) == 1 and opened[0].is_closed


@pytest.mark.parametrize("json_output", [False, True])
def test_crawls_cli_malformed_api_base_is_a_clean_configuration_error(crawl_cli_http, json_output):
    calls, opened = crawl_cli_http(lambda request: pytest.fail("Invalid API URL reached HTTP"))
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            "list",
            "--api-base",
            "https://api.example:invalid-port",
            *(["--json"] if json_output else []),
        ],
    )
    assert result.exit_code == 1, result.output
    assert calls == [] and opened == []
    if json_output:
        assert json.loads(result.stdout)["error"]["code"] == "configuration_error"
        assert len(result.stdout.splitlines()) == 1 and result.stderr == ""
    else:
        assert result.stdout == "" and "API configuration" in result.stderr


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--limit", "0"),
        ("--limit", "101"),
        ("--offset", "-1"),
        ("--status", "unknown"),
    ],
)
def test_crawls_list_cli_rejects_invalid_filters_before_http(monkeypatch, option, value):
    def no_client(*args, **kwargs):
        raise AssertionError("Invalid catalog filters reached HTTP")

    monkeypatch.setattr(mdwb_cli, "_client", no_client)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawls", "list", option, value])
    assert result.exit_code == 2, result.output


# ---------------------------------------------------------------------------
# Semantic post opt-in plumbing
# ---------------------------------------------------------------------------


def test_job_create_request_accepts_semantic_post_fields() -> None:
    req = JobCreateRequest(
        url="https://example.com",
        semantic_post_enabled=True,
        semantic_post_max_chars=12345,
    )
    assert req.semantic_post_enabled is True
    assert req.semantic_post_max_chars == 12345


def test_capture_manifest_exposes_semantic_post_fields() -> None:
    """CaptureManifest must carry the new fields so /jobs/{id}/manifest.json surfaces them."""
    from app.capture import CaptureManifest

    fields = CaptureManifest.__dataclass_fields__
    assert "semantic_post_summary" in fields
    assert "semantic_post_ms" in fields


def test_semantic_post_disabled_is_noop_when_request_unset() -> None:
    req = JobCreateRequest(url="https://example.com")
    assert req.semantic_post_enabled is False
    assert req.semantic_post_max_chars is None


def _semantic_settings(
    *,
    endpoint: str = "https://semantic.example/fix",
    timeout_ms: int = 1000,
) -> semantic_post.SemanticPostSettings:
    return semantic_post.SemanticPostSettings(
        enabled=True,
        endpoint=endpoint,
        model="fixture-cleaner",
        api_key="fixture-semantic-key",
        timeout_ms=timeout_ms,
    )


async def _semantic_response(
    response: Any,
    *,
    markdown: str = "# Original\n\nKeep every captured paragraph.",
    settings: semantic_post.SemanticPostSettings | None = None,
) -> semantic_post.SemanticPostResult:
    """Exercise parsing and loss guards with controlled data, not a live model."""

    async def answer(endpoint, payload, headers, timeout):
        return response

    return await semantic_post.apply_semantic_post(
        markdown=markdown,
        manifest=None,
        job_id="semantic-fixture",
        settings=settings or _semantic_settings(),
        requester=answer,
    )


def _assert_semantic_preserved(result, original: str, reason: str) -> None:
    assert result.markdown == original
    assert result.summary is not None
    assert result.summary["status"] == "error"
    assert result.summary["applied"] is False
    assert result.summary["preserved_original"] is True
    assert result.summary["error"] == result.summary["reason"] == reason


@pytest.mark.parametrize("shape", ["direct", "chat", "text-blocks", "legacy-text"])
async def test_semantic_post_accepts_complete_direct_and_chat_responses(shape):
    """These are local protocol checks; they do not claim model quality."""
    original, cleaned = "# Or1ginal\nParagraph.", "# Original\nParagraph."
    if shape == "direct":
        response = {"markdown": cleaned}
    elif shape == "legacy-text":
        response = {"choices": [{"text": cleaned, "finish_reason": "stop"}]}
    else:
        content = (
            cleaned
            if shape == "chat"
            else [
                {"type": "text", "text": "# Original"},
                {"type": "output_text", "text": "Paragraph."},
            ]
        )
        response = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    seen = []

    async def answer(endpoint, payload, headers, timeout):
        seen.append((endpoint, payload, headers, timeout))
        return response

    settings = _semantic_settings(
        endpoint="https://semantic.example/fix"
        if shape == "direct"
        else "https://semantic.example/v1/",
    )
    result = await semantic_post.apply_semantic_post(
        markdown=original,
        manifest={"tiles_total": 2},
        job_id="semantic-fixture",
        settings=settings,
        requester=answer,
    )
    assert result.markdown == cleaned
    assert result.summary is not None
    assert result.summary["status"] == "success" and result.summary["applied"] is True
    assert result.summary["delta_chars"] == len(cleaned) - len(original)
    assert len(seen) == 1
    endpoint, payload, headers, timeout = seen[0]
    assert headers["Authorization"] == "Bearer fixture-semantic-key"
    assert timeout == 1.0
    assert payload["messages"][-1] == {"role": "user", "content": original}
    if shape == "direct":
        assert endpoint == "https://semantic.example/fix"
        assert payload["markdown"] == original and payload["manifest"]["tiles_total"] == 2
    else:
        assert endpoint == "https://semantic.example/v1/chat/completions"
        assert payload["model"] == "fixture-cleaner" and payload["temperature"] == 0.0


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (
            {"choices": [{"finish_reason": "length", "message": {"content": "Partial text"}}]},
            "incomplete_response",
        ),
        (
            {
                "choices": [
                    {"finish_reason": "content_filter", "message": {"content": "Partial text"}}
                ]
            },
            "incomplete_response",
        ),
        (
            {"choices": [{"finish_reason": "tool_calls", "message": {"content": "Partial text"}}]},
            "incomplete_response",
        ),
        (
            {"markdown": "Partial text", "error": {"message": "provider-private-detail"}},
            "provider_error",
        ),
        (
            {
                "choices": [
                    {"message": {"content": "Partial text", "refusal": "provider-private-detail"}}
                ]
            },
            "provider_refusal",
        ),
        (
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "Partial text"},
                                {"type": "refusal", "refusal": "provider-private-detail"},
                            ]
                        }
                    }
                ]
            },
            "provider_refusal",
        ),
        (
            {
                "choices": [
                    {
                        "message": {
                            "content": "Partial text",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {"name": "fetch_secret", "arguments": "{}"},
                                },
                            ],
                        }
                    }
                ]
            },
            "tool_calls",
        ),
        (
            {
                "choices": [
                    {
                        "message": {
                            "content": "Partial text",
                            "function_call": {
                                "name": "fetch_secret",
                                "arguments": "{}",
                            },
                        }
                    }
                ]
            },
            "tool_calls",
        ),
        (
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "Partial text"},
                                {
                                    "type": "image_url",
                                    "image_url": {"url": "https://private.example/"},
                                },
                            ]
                        }
                    }
                ]
            },
            "invalid_response",
        ),
        (
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "Partial text"},
                                {"type": "text", "text": 123},
                            ]
                        }
                    }
                ]
            },
            "invalid_response",
        ),
        (
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "Partial text"},
                                "invalid trailing block",
                            ]
                        }
                    }
                ]
            },
            "invalid_response",
        ),
        ({"choices": [{"message": {"content": {"text": "Partial text"}}}]}, "invalid_response"),
        ({"markdown": 123}, "invalid_response"),
        ({"unexpected": "provider-private-detail"}, "missing_markdown"),
    ],
)
async def test_semantic_post_rejects_incomplete_or_malformed_provider_output(
    response, reason, caplog
):
    original = "# Original\n\nFirst paragraph.\n\nLast paragraph must survive."
    result = await _semantic_response(response, markdown=original)
    _assert_semantic_preserved(result, original, reason)
    assert "provider-private-detail" not in json.dumps(result.summary) + caplog.text
    assert result.summary is not None and "response" not in result.summary


@pytest.mark.parametrize(
    "replacement",
    [
        "",
        " \n\t\r\n",
        "<!-- model produced metadata only -->",
        "<!-- first -->\n\n<!-- second -->\n",
    ],
)
async def test_semantic_post_rejects_blank_or_metadata_only_replacements(replacement):
    original = "A captured paragraph containing actual content."
    result = await _semantic_response({"markdown": replacement}, markdown=original)
    _assert_semantic_preserved(result, original, "empty_markdown")


_SEMANTIC_MARKERS = (
    "<!-- source: tile_0000, y=0, height=100, sha256=" + "a" * 64 + " -->",
    "<!-- seam-marker: prev=tile_0000 curr=tile_0001 overlap_hash=" + "b" * 64 + " -->",
    "<!-- source: tile_0001, y=80, height=100, sha256=" + "c" * 64 + " -->",
    "<!-- dom-assist: tile=1, line=3, reason=heading_match, replacement='Example' -->",
    "<!-- normalized-heading: #### Example -->",
    "<!-- overlap-dedup: prev=tile_0000 curr=tile_0001 lines=1 -->",
    "<!-- table-header-trimmed reason=identical -->",
    "<!-- code-continued -->",
)


async def test_semantic_post_accepts_rewrite_with_all_producer_markers_unchanged():
    original = "\n\n".join([*_SEMANTIC_MARKERS, "# Examp1e", "Keep this paragraph."])
    replacement = original.replace("# Examp1e", "# Example")
    result = await _semantic_response({"markdown": replacement}, markdown=original)
    assert result.markdown == replacement
    assert result.summary is not None and result.summary["status"] == "success"
    assert all(result.markdown.count(marker) == 1 for marker in _SEMANTIC_MARKERS)


async def test_semantic_post_works_on_the_text_with_its_links_and_code():
    """Positions of links are only right for the text they were made for, so the model gets the links instead."""
    source = _SEMANTIC_MARKERS[0]
    original = f"{source}\n<!-- inline: 10+4=https://a.example/crew 20+6=code -->\nThe boat crew runs wait() todav."
    sent = write_inline(original)
    assert (
        sent.endswith("The boat [crew](https://a.example/crew) runs `wait()` todav.")
        and "inline:" not in sent
    )
    asked = []

    async def answer(markdown):
        async def reply(endpoint, payload, headers, timeout):
            asked.append(json.dumps(payload))
            return {"markdown": markdown}

        return await semantic_post.apply_semantic_post(
            markdown=original,
            manifest=None,
            job_id="semantic-fixture",
            settings=_semantic_settings(),
            requester=reply,
        )

    corrected = sent.replace("todav", "today")
    result = await answer(corrected)
    assert result.markdown == corrected
    assert "[crew](https://a.example/crew)" in asked[0] and "inline:" not in asked[0]
    # Without a change, the text as it was read stays, with its positions.
    assert (await answer(sent)).markdown == original
    # A model can't add positions of its own.
    result = await answer(f"{corrected}\n\n<!-- inline: 0+3=https://b.example/ -->\nMore")
    _assert_semantic_preserved(result, original, "provenance_changed")


@pytest.mark.parametrize("marker", _SEMANTIC_MARKERS)
async def test_semantic_post_rejects_removing_any_producer_marker(marker):
    original = "\n\n".join([*_SEMANTIC_MARKERS, "# Example", "Keep this paragraph."])
    result = await _semantic_response({"markdown": original.replace(marker, "")}, markdown=original)
    _assert_semantic_preserved(result, original, "provenance_changed")


@pytest.mark.parametrize("mutation", ["duplicate", "reorder", "alter", "insert"])
async def test_semantic_post_preserves_marker_order_content_and_multiplicity(mutation):
    original = "\n\n".join([*_SEMANTIC_MARKERS, "# Example", "Keep this paragraph."])
    markers = list(_SEMANTIC_MARKERS)
    if mutation == "duplicate":
        markers.insert(1, markers[0])
    elif mutation == "reorder":
        markers[0], markers[2] = markers[2], markers[0]
    elif mutation == "alter":
        markers[0] = markers[0].replace("height=100", "height=101")
    else:
        markers.append("<!-- source: tile_0002, sha256=" + "d" * 64 + " -->")
    replacement = "\n\n".join([*markers, "# Example", "Keep this paragraph."])
    result = await _semantic_response({"markdown": replacement}, markdown=original)
    _assert_semantic_preserved(result, original, "provenance_changed")


@pytest.mark.parametrize("layout", ["table-cell", "open-fence"])
async def test_semantic_post_protects_real_markers_inside_table_or_open_code(layout):
    source, seam, following = _SEMANTIC_MARKERS[:3]
    if layout == "table-cell":
        original = f"{source}\n\n| Key | Value |\n| --- | --- |\n| A | 1 {seam}{following} |\n"
    else:
        original = f"{source}\n\n```python\nprint('first')\n{seam}\n{following}\nprint('second')\n"
    result = await _semantic_response(
        {"markdown": original.replace(following, "")}, markdown=original
    )
    _assert_semantic_preserved(result, original, "provenance_changed")


async def test_semantic_post_preserves_literal_examples_that_resemble_metadata():
    original = (
        "# Examp1e\n\n"
        "The literal token is `<!-- source: example -->`.\n\n"
        "```markdown\n<!-- seam-marker: example -->\n## Links Appendix\n"
        "<!-- dom-assist: example -->\n```\n\n"
        "    <!-- source: indented example -->\n\n"
        "Keep these examples exactly."
    )
    replacement = original.replace("# Examp1e", "# Example")
    result = await _semantic_response({"markdown": replacement}, markdown=original)
    assert result.markdown == replacement
    assert result.summary is not None and result.summary["status"] == "success"


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("An example.\n\n```python\nx = 1\n```", "An example.\n\n```python\nx = 2\n```"),
        ("Use `capture_id` here.", "Use `different_id` here."),
        ("An example.\n\n    x = 1\n\nEnd.", "An example.\n\n    x = 2\n\nEnd."),
        ("An example.\n\n```python\nx = 1\n```\n\nEnd.", "An example.\n\nEnd."),
    ],
)
async def test_semantic_post_rejects_literal_code_mutation_or_loss(original, replacement):
    result = await _semantic_response({"markdown": replacement}, markdown=original)
    _assert_semantic_preserved(result, original, "literal_code_changed")


async def test_semantic_post_uses_safe_summary_metadata_without_provider_echoes(caplog):
    private = "provider-private-secret-and-source-excerpt"
    result = await _semantic_response(
        {
            "markdown": "A corrected paragraph.",
            "model": private,
            "reason": private,
            "notes": {"private": private},
            "token_usage": {
                "prompt_tokens": 5,
                "completion_tokens": 2,
                "total_tokens": 7,
                "input_tokens": True,
                "output_tokens": private,
                "cached_tokens": -1,
                "private": private,
            },
        }
    )
    assert result.markdown == "A corrected paragraph."
    assert result.summary is not None and result.summary["status"] == "success"
    assert result.summary["configured_model"] == "fixture-cleaner"
    assert result.summary["token_usage"] == {
        "prompt_tokens": 5,
        "completion_tokens": 2,
        "total_tokens": 7,
    }
    assert private not in json.dumps(result.summary) + caplog.text
    assert not {"notes", "response", "model", "reason"}.intersection(result.summary)


async def test_semantic_post_request_failure_never_logs_provider_secret_or_original(caplog):
    original, secret = "Captured confidential paragraph.", "semantic-private-token"

    async def fail(endpoint, payload, headers, timeout):
        raise RuntimeError(f"{secret}: rejected {original}")

    result = await semantic_post.apply_semantic_post(
        markdown=original,
        manifest=None,
        job_id="semantic-fixture",
        settings=_semantic_settings(
            endpoint=f"https://user:{secret}@semantic.example/fix?key={secret}"
        ),
        requester=fail,
    )
    _assert_semantic_preserved(result, original, "request_failed")
    diagnostics = json.dumps(result.summary) + caplog.text
    assert secret not in diagnostics and original not in diagnostics
    assert result.summary is not None and result.summary["provider"] == "semantic.example"


async def test_semantic_post_enforces_utf8_response_limit_for_injected_requesters(monkeypatch):
    limit = 256
    monkeypatch.setattr(semantic_post, "MAX_SEMANTIC_RESPONSE_BYTES", limit)
    replacement = "é" * 140
    assert len(replacement) < limit < len(replacement.encode("utf-8"))
    original = "Keep the captured document."
    result = await _semantic_response({"markdown": replacement}, markdown=original)
    _assert_semantic_preserved(result, original, "response_too_large")


async def test_semantic_post_skips_oversized_utf8_source_before_provider(monkeypatch):
    limit = 256
    monkeypatch.setattr(semantic_post, "MAX_SEMANTIC_RESPONSE_BYTES", limit)
    original = "é" * 140
    assert len(original) < limit < len(original.encode("utf-8"))

    async def never_call(endpoint, payload, headers, timeout):
        raise AssertionError("Oversized source reached the semantic provider")

    result = await semantic_post.apply_semantic_post(
        markdown=original,
        manifest=None,
        job_id="semantic-fixture",
        settings=_semantic_settings(),
        requester=never_call,
    )
    assert result.markdown == original
    assert result.summary is not None
    assert result.summary["status"] == "skipped"
    assert result.summary["reason"] == "exceeds_validation_limit"
    assert result.summary["applied"] is False and result.summary["preserved_original"] is True


async def test_semantic_post_http_stream_accepts_complete_utf8_response(monkeypatch):
    original, replacement = "A complete paragraph.", "A corrected λ paragraph."
    body = json.dumps({"markdown": replacement}, ensure_ascii=False).encode("utf-8")
    split = body.index("λ".encode("utf-8")) + 1
    closed = asyncio.Event()
    clients = []

    class CompleteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            # A multibyte character can be split across real HTTP body chunks.
            yield body[:split]
            yield body[split:]

        async def aclose(self):
            closed.set()

    async def serve(request):
        assert request.method == "POST"
        assert json.loads(request.content)["markdown"] == original
        assert request.headers["authorization"] == "Bearer fixture-semantic-key"
        return httpx.Response(200, stream=CompleteStream())

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(serve), trust_env=False)
        client = real_client(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(semantic_post.httpx, "AsyncClient", client_factory)
    result = await semantic_post.apply_semantic_post(
        markdown=original,
        manifest=None,
        job_id="semantic-fixture",
        settings=_semantic_settings(),
    )
    assert result.markdown == replacement
    assert result.summary is not None and result.summary["status"] == "success"
    assert closed.is_set() and len(clients) == 1 and clients[0].is_closed


@pytest.mark.parametrize(
    ("advertised_length", "encoding", "reason", "expected_reads"),
    [
        (None, None, "response_too_large", 2),
        ("1", None, "response_too_large", 2),
        ("257", None, "response_too_large", 0),
        (None, "gzip", "invalid_response", 0),
    ],
)
async def test_semantic_post_http_boundary_stops_reading_and_closes_stream(
    monkeypatch,
    advertised_length,
    encoding,
    reason,
    expected_reads,
):
    """Use real HTTPX streaming over controlled transport; no provider is called."""
    limit = 256
    monkeypatch.setattr(semantic_post, "MAX_SEMANTIC_RESPONSE_BYTES", limit)
    original = "Keep the captured document."
    state = {"reads": 0, "closed": False}
    clients = []

    class OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            state["reads"] += 1
            yield b'{"markdown":"'
            state["reads"] += 1
            yield "é".encode() * 140
            raise AssertionError("Read beyond the response byte limit")

        async def aclose(self):
            state["closed"] = True

    async def serve(request):
        assert json.loads(request.content)["markdown"] == original
        assert request.headers["accept-encoding"] == "identity"
        headers = {} if advertised_length is None else {"content-length": advertised_length}
        if encoding:
            headers["content-encoding"] = encoding
        return httpx.Response(200, headers=headers, stream=OversizedStream())

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(serve), trust_env=False)
        client = real_client(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(semantic_post.httpx, "AsyncClient", client_factory)
    result = await semantic_post.apply_semantic_post(
        markdown=original,
        manifest=None,
        job_id="semantic-fixture",
        settings=_semantic_settings(),
    )
    _assert_semantic_preserved(result, original, reason)
    assert state["closed"] is True
    assert state["reads"] == expected_reads
    assert len(clients) == 1 and clients[0].is_closed


async def test_semantic_post_http_cancellation_closes_response_and_propagates(monkeypatch):
    reading, closed = asyncio.Event(), asyncio.Event()
    clients = []

    class PendingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await asyncio.Future()
            yield b"unreachable"

        async def aclose(self):
            closed.set()

    async def serve(request):
        return httpx.Response(200, stream=PendingStream())

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(serve), trust_env=False)
        client = real_client(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(semantic_post.httpx, "AsyncClient", client_factory)
    pending = asyncio.create_task(
        semantic_post.apply_semantic_post(
            markdown="Keep the original.",
            manifest=None,
            job_id="semantic-fixture",
            settings=_semantic_settings(timeout_ms=5000),
        )
    )
    try:
        await asyncio.wait_for(reading.wait(), 2)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 2)
        assert closed.is_set()
        assert len(clients) == 1 and clients[0].is_closed
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_semantic_post_retains_eof_close_through_repeated_cancellation(monkeypatch):
    """A response's is_closed flag must not substitute for its pending cleanup."""
    reached_eof, closing, release, closed = (asyncio.Event() for _ in range(4))
    interrupted = asyncio.Event()
    clients, responses = [], []
    close_calls = 0

    class GatedCloseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"markdown":"A complete corrected paragraph."}'
            reached_eof.set()

        async def aclose(self):
            nonlocal close_calls
            close_calls += 1
            closing.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise
            closed.set()

    async def serve(request):
        response = httpx.Response(200, stream=GatedCloseStream())
        responses.append(response)
        return response

    real_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(serve), trust_env=False)
        client = real_client(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(semantic_post.httpx, "AsyncClient", client_factory)
    pending = asyncio.create_task(
        semantic_post.apply_semantic_post(
            markdown="Keep the original.",
            manifest=None,
            job_id="semantic-fixture",
            settings=_semantic_settings(timeout_ms=10000),
        )
    )
    try:
        await asyncio.wait_for(closing.wait(), 2)
        assert reached_eof.is_set() and responses[0].is_closed
        assert not closed.is_set() and close_calls == 1
        for _ in range(2):
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done(), "The semantic stage abandoned its admitted close"
            assert not interrupted.is_set() and not closed.is_set()
            assert not clients[0].is_closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 2)
        assert closed.is_set() and not interrupted.is_set() and close_calls == 1
        assert responses[0].is_closed and clients[0].is_closed
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_semantic_post_deadline_cancels_requester_and_preserves_original():
    closed = asyncio.Event()
    original = "Keep the original."

    async def never_finish(endpoint, payload, headers, timeout):
        try:
            await asyncio.Future()
        finally:
            closed.set()

    result = await asyncio.wait_for(
        semantic_post.apply_semantic_post(
            markdown=original,
            manifest=None,
            job_id="semantic-fixture",
            settings=_semantic_settings(timeout_ms=20),
            requester=never_finish,
        ),
        2,
    )
    _assert_semantic_preserved(result, original, "request_timeout")
    assert closed.is_set()


# ---------------------------------------------------------------------------
# SLO rollup endpoint
# ---------------------------------------------------------------------------


def test_metrics_slo_no_data_when_no_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    summary = _compute_live_slo_summary()
    assert summary["status"] == "no-data"
    assert summary["categories"] == {}


def test_metrics_slo_returns_rollup_when_manifest_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    smoke = tmp_path / "benchmarks" / "production"
    smoke.mkdir(parents=True)
    fake_entries = [
        {
            "category": "news",
            "timings": {"capture_ms": 1000, "ocr_ms": 4000, "stitch_ms": 200, "total_ms": 5200},
        },
        {
            "category": "news",
            "timings": {"capture_ms": 1500, "ocr_ms": 5000, "stitch_ms": 250, "total_ms": 6750},
        },
        {
            "category": "dashboards",
            "timings": {"capture_ms": 2000, "ocr_ms": 6000, "stitch_ms": 300, "total_ms": 8300},
        },
    ]
    (smoke / "latest_manifest_index.json").write_text(json.dumps(fake_entries))
    monkeypatch.chdir(tmp_path)

    summary = _compute_live_slo_summary()
    assert summary["status"] == "ok"
    assert summary["entry_count"] == 3
    # The compute_slo_summary returns {"categories": {...}, "aggregate": {...}, "status": ...}
    # _compute_live_slo_summary wraps that into {"categories": <rollup>, ...}
    inner = summary["categories"]
    assert "categories" in inner  # nested by compute_slo_summary
    assert "news" in inner["categories"]
    news = inner["categories"]["news"]
    assert news["count"] == 2
    assert news["p50_total_ms"] == 5975
    assert news["p95_total_ms"] >= news["p50_total_ms"]


def test_metrics_slo_endpoint_is_reachable(client: TestClient) -> None:
    response = client.get("/metrics/slo")
    assert response.status_code == 200
    assert "status" in response.json()
    assert response.json()["status"] in {"ok", "no-data"}


# ---------------------------------------------------------------------------
# mdwb CLI discover command
# ---------------------------------------------------------------------------


def test_cli_crawl_command_registered() -> None:
    from typer.testing import CliRunner
    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["--help"])
    assert result.exit_code == 0
    output = result.output
    # Typer flattens subcommands into the top-level help for root commands
    for cmd in ("crawl", "discover", "slo"):
        assert cmd in output, f"{cmd} not in CLI help"


def test_cli_discover_no_live_runs_offline() -> None:
    """`mdwb discover --no-live` should run without hitting any HTTP endpoint."""
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["discover", "--no-live"])
    assert result.exit_code == 0
    # The static catalog should always mention the headline endpoints + CLI commands
    assert "POST /jobs" in result.output
    assert "mdwb fetch" in result.output
    assert "mdwb crawl" in result.output
    assert "mdwb discover" in result.output
    assert "mdwb agent capture" in result.output
    assert "mdwb serve" in result.output


def test_agent_catalogs_name_only_what_exists(monkeypatch) -> None:
    """Agents copy these lines, so each address, command and option has to work."""
    import asyncio
    import re
    import shlex

    from typer.testing import CliRunner

    from app import main
    from scripts import mdwb_cli

    def shape(address: str) -> str:
        return re.sub(r"\{[^}]*\}", "{}", address.partition("?")[0])

    # Wide enough that no option is cut in two by a line end.
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.setenv("TERM", "dumb")
    runner = CliRunner()
    guide = asyncio.run(main.schema_discovery())
    catalog = json.loads(runner.invoke(mdwb_cli.cli, ["discover", "--no-live", "--json"]).stdout)
    routes = {
        f"{method} {shape(getattr(route, 'path', ''))}"
        for route in main.app.routes
        for method in getattr(route, "methods", None) or ()
    }
    addresses = [
        *catalog["api"],
        *(line for group in guide["endpoints"].values() for line in group),
    ]
    assert [line for line in addresses if shape(line) not in routes] == []

    for line in guide["cli"]:
        words = shlex.split(line)[1:]
        command = words[
            : next((at for at, word in enumerate(words) if word[0] in "<[(-"), len(words))
        ]
        choices = command.pop().split("|") if "|" in command[-1] else [None]
        for choice in choices:
            shown = runner.invoke(mdwb_cli.cli, [*command, *([choice] if choice else []), "--help"])
            assert shown.exit_code == 0, line
            assert [
                flag for flag in re.findall(r"--[a-z][a-z0-9-]*", line) if flag not in shown.output
            ] == [], line


def test_cli_crawl_help_works() -> None:
    """Verify `mdwb crawl --help` runs without hitting the API."""
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["crawl", "--help"])
    assert result.exit_code == 0
    assert "--max-pages" in result.output
    assert "--no-watch" in result.output


def test_cli_discover_help_works() -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["discover", "--help"])
    assert result.exit_code == 0
    assert "--live" in result.output


def test_cli_slo_help_works() -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["slo", "--help"])
    assert result.exit_code == 0
    assert "--json" in result.output


# ---------------------------------------------------------------------------
# Real CrawlOrchestrator + submit_and_wait_for_job depth-1 expansion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crawl_orchestrator_expands_persisted_links_and_serves_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CrawlOrchestrator must read canonical list[dict] links.json and expand depth-1 pages."""
    import asyncio
    from app.crawler import CrawlConfig, CrawlOrchestrator, submit_and_wait_for_job
    from app.jobs import JobManager
    from app.store import StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))

    async def _crawl_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        res, artifacts = await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )
        if url.rstrip("/") == "https://example.com":
            store.write_links(
                job_id=job_id,
                links=[
                    {"href": "https://example.com/about", "text": "About", "source": "dom"},
                    {"href": "/docs?token=secret7319#intro", "text": "Docs", "source": "dom"},
                    {"href": "https://other.org/skip", "text": "External", "source": "dom"},
                ],
            )
        else:
            store.write_links(job_id=job_id, links=[])
        return res, artifacts

    jm = JobManager(store=store, runner=_crawl_runner)
    orchestrator = CrawlOrchestrator(store=store)
    monkeypatch.setattr("app.main._crawler", orchestrator)
    caplog.set_level("INFO", logger="app.crawler")

    async def _capture(url: str) -> str:
        return await submit_and_wait_for_job(jm, url=url, reuse_cache=False, timeout_s=5.0)

    cfg = CrawlConfig(
        seed_url="https://example.com",
        max_pages=3,
        max_depth=1,
        domain_allowlist=["example.com"],
        respect_robots_txt=False,
        crawl_delay_ms=0,
    )
    crawl_id = await orchestrator.start_crawl(cfg, capture_fn=_capture)
    task = orchestrator._tasks.get(crawl_id)
    assert task is not None
    await asyncio.wait_for(task, timeout=5.0)

    status_resp = client.get(f"/crawl/{crawl_id}")
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["status"] == "completed"
    assert body["max_pages"] == 3
    assert body["max_depth"] == 1
    assert body["max_concurrency"] == 1 and body["active"] == 0
    assert body["completed"] == 3
    assert body["failed"] == 0
    captured_urls = {r["url"] for r in body["results"] if r["status"] == "success"}
    assert captured_urls == {
        "https://example.com",
        "https://example.com/about",
        "https://example.com/docs?token=secret7319",
    }
    # Signed links hold secrets in the query, so the server log leaves it out.
    assert "Crawling https://example.com/docs (" in caplog.text
    assert "secret7319" not in caplog.text


@pytest.mark.asyncio
async def test_submit_and_wait_for_job_handles_failure_and_timeout(tmp_path: Path) -> None:
    """submit_and_wait_for_job raises RuntimeError on FAILED and TimeoutError on timeout."""
    import asyncio
    from app.crawler import submit_and_wait_for_job
    from app.jobs import JobManager, JobState
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))

    async def _failing_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        raise RuntimeError("boom during capture")

    jm_fail = JobManager(store=store, runner=_failing_runner)
    with pytest.raises(RuntimeError, match="boom during capture") as exc_info:
        await submit_and_wait_for_job(jm_fail, url="https://example.com/fail", timeout_s=2.0)
    assert getattr(exc_info.value, "job_id", None)

    async def _slow_runner(*, job_id: str, url: str, store: Store, config=None, request=None):  # noqa: ANN001
        await asyncio.sleep(10.0)
        raise AssertionError("unreachable")

    jm_slow = JobManager(store=store, runner=_slow_runner)
    with pytest.raises(TimeoutError):
        await submit_and_wait_for_job(jm_slow, url="https://example.com/slow", timeout_s=0.15)
    # Job should have been cancelled on timeout
    for snap in jm_slow._snapshots.values():
        assert snap["state"] == JobState.CANCELLED.value


def test_unknown_job_endpoints_return_404(client: TestClient) -> None:
    """Querying non-existent jobs must return 404 instead of 500 or empty 200."""
    missing_id = "nonexistent-job-999999"
    for path in (
        f"/jobs/{missing_id}",
        f"/jobs/{missing_id}/raw",
        f"/jobs/{missing_id}/events.json",
        f"/jobs/{missing_id}/sections",
        f"/jobs/{missing_id}/toc",
        f"/jobs/{missing_id}/summary",
        f"/jobs/{missing_id}/extract",
        f"/jobs/{missing_id}/links",
        f"/jobs/{missing_id}/links/docs",
        f"/jobs/{missing_id}/follow?anchor=top",
    ):
        resp = client.get(path)
        assert resp.status_code == 404, f"Expected 404 for GET {path}, got {resp.status_code}"

    assert client.post(f"/jobs/{missing_id}/tag", json={"tag": "x"}).status_code == 404
    assert client.post(f"/jobs/{missing_id}/tags", json={"tags": ["x"]}).status_code == 404
    assert client.delete(f"/jobs/{missing_id}/tag/x").status_code == 404
    assert client.post(f"/jobs/{missing_id}/share").status_code == 404


@pytest.mark.asyncio
async def test_registered_crawl_captures_owned_child_jobs(tmp_path, monkeypatch):
    from app import jobs
    from app.auth import current_owner, queued_owner
    from app.crawler import RobotsChecker
    from app.queue import process_crawl_job
    from app.store import StorageConfig, Store
    from tests.test_job_manager import _fake_runner

    seed = "https://example.com/seed"
    child = "https://example.com/article"
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    captured = []

    async def robots(self, url):
        assert current_owner() == "owner:reader"
        return True

    async def capture(*, job_id, url, store, config=None, request=None):
        captured.append((url, current_owner()))
        result = await _fake_runner(
            job_id=job_id, url=url, store=store, config=config, request=request
        )
        links = (
            [{"href": "/article#notes"}, {"href": "https://other.example/skip"}]
            if url == seed
            else []
        )
        store.write_links(job_id=job_id, links=links)
        return result

    monkeypatch.setattr(RobotsChecker, "can_fetch", robots)
    monkeypatch.setattr(jobs, "execute_capture_job", capture)
    ctx = {"job_id": "crawl-reader", "capture_store": store, "capture_timeout": 30}
    try:
        receipt = await process_crawl_job(ctx, "crawl-reader", seed, owner="owner:reader")
        assert receipt["result"]["completed"] == 2
        assert receipt["result"]["failed"] == 0
        assert captured == [(seed, "owner:reader"), (child, "owner:reader")]
        with queued_owner("owner:reader"):
            for page in receipt["result"]["results"]:
                record = store.fetch_run(page["job_id"])
                assert record and (record.status, record.owner_key) == ("DONE", "owner:reader")
                assert store.read_manifest(page["job_id"])["url"] == page["url"]
                assert store.read_artifacts(page["job_id"])
    finally:
        await store.aclose()


@pytest.mark.asyncio
async def test_cancel_crawl_drains_active_child_and_retains_its_result(tmp_path):
    import asyncio

    from app.crawler import CrawlConfig, CrawlOrchestrator, submit_and_wait_for_job
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, cleaning, release, cleaned = (asyncio.Event() for _ in range(4))

    async def runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            cleaned.set()

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(store=store)

    async def capture(url):
        return await submit_and_wait_for_job(manager, url=url, reuse_cache=False)

    try:
        crawl_id = await crawler.start_crawl(
            CrawlConfig("https://example.com/seed", respect_robots_txt=False), capture
        )
        await asyncio.wait_for(entered.wait(), 2)
        cancellation = asyncio.create_task(crawler.cancel_crawl(crawl_id))
        await asyncio.wait_for(cleaning.wait(), 2)
        assert not cancellation.done()
        assert not cleaned.is_set()
        release.set()
        assert await asyncio.wait_for(cancellation, 2)
        assert cleaned.is_set()
        status = crawler.get_crawl_status(crawl_id)
        assert status is not None and status["status"] == "cancelled"
        assert len(status["results"]) == 1
        child = status["results"][0]
        assert child["status"] == "cancelled" and child["job_id"]
        record = store.fetch_run(child["job_id"])
        assert record is not None and record.status == "CANCELLED"
        assert not crawler._tasks and not manager._tasks
    finally:
        release.set()
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.asyncio
async def test_crawl_cancellation_during_admission_cancels_acknowledged_child(
    tmp_path, monkeypatch
):
    import asyncio

    from app.crawler import CrawlConfig, CrawlOrchestrator, submit_and_wait_for_job
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    admitted, return_receipt = asyncio.Event(), asyncio.Event()
    receipts = []

    async def runner(**kwargs):
        await asyncio.Event().wait()

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(store=store)
    create = manager.create_job

    async def delayed_receipt(request, **kwargs):
        receipt = await create(request, **kwargs)
        receipts.append(receipt)
        admitted.set()
        await return_receipt.wait()
        return receipt

    monkeypatch.setattr(manager, "create_job", delayed_receipt)

    async def capture(url):
        return await submit_and_wait_for_job(manager, url=url, reuse_cache=False)

    try:
        crawl_id = await crawler.start_crawl(
            CrawlConfig("https://example.com/admission", respect_robots_txt=False), capture
        )
        await asyncio.wait_for(admitted.wait(), 2)
        cancellation = asyncio.create_task(crawler.cancel_crawl(crawl_id))
        await asyncio.sleep(0)
        assert not cancellation.done()
        return_receipt.set()
        assert await asyncio.wait_for(cancellation, 2)
        child_id = receipts[0]["id"]
        record = store.fetch_run(child_id)
        assert record is not None and record.status == "CANCELLED"
        status = crawler.get_crawl_status(crawl_id)
        assert status is not None and status["status"] == "cancelled"
        assert status["results"][0]["job_id"] == child_id
        assert not manager._tasks
    finally:
        return_receipt.set()
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_crawl_cancellation_cannot_be_undone_by_late_success(monkeypatch, cancel_waiter):
    import asyncio

    from app.crawler import CrawlConfig, CrawlOrchestrator

    crawler = CrawlOrchestrator()
    entered = asyncio.Event()
    calls = []
    extraction_calls = []

    async def links(**kwargs):
        extraction_calls.append(kwargs)
        return ["https://example.com/next"]

    monkeypatch.setattr(crawler, "_extract_links", links)

    async def capture(url):
        calls.append(url)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "already-completed-child"

    crawl_id = await crawler.start_crawl(
        CrawlConfig("https://example.com/late", respect_robots_txt=False), capture
    )
    await asyncio.wait_for(entered.wait(), 2)
    if cancel_waiter:
        waiter = asyncio.create_task(crawler.wait_for_crawl(crawl_id))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 2)
    else:
        assert await crawler.cancel_crawl(crawl_id)
    status = crawler.get_crawl_status(crawl_id)
    assert status is not None and status["status"] == "cancelled"
    assert calls == ["https://example.com/late"]
    assert not extraction_calls
    assert not crawler._tasks


@pytest.mark.asyncio
async def test_cancel_completed_or_unknown_crawl_preserves_terminal_state():
    from app.crawler import CrawlConfig, CrawlOrchestrator

    crawler = CrawlOrchestrator()

    async def capture(url):
        return "completed-child"

    crawl_id = await crawler.start_crawl(
        CrawlConfig("https://example.com/done", max_depth=0, respect_robots_txt=False),
        capture,
    )
    before = await crawler.wait_for_crawl(crawl_id)
    assert before["status"] == "completed"
    assert not await crawler.cancel_crawl(crawl_id)
    assert not await crawler.cancel_crawl("unknown")
    assert crawler.get_crawl_status(crawl_id) == before
    await crawler.shutdown()
    with pytest.raises(RuntimeError, match="shutting down"):
        await crawler.start_crawl(CrawlConfig("https://example.com/refused"), capture)
    crawler.startup()
    next_id = await crawler.start_crawl(
        CrawlConfig("https://example.com/restarted", max_depth=0, respect_robots_txt=False),
        capture,
    )
    assert (await crawler.wait_for_crawl(next_id))["status"] == "completed"


@pytest.mark.asyncio
async def test_crawl_reports_child_cleanup_failure_instead_of_cancelled(tmp_path, monkeypatch):
    import asyncio

    from app.crawler import CrawlConfig, CrawlOrchestrator, submit_and_wait_for_job
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await release.wait()

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(store=store)

    async def failed_drain(job_id, *, timeout_s):
        raise TimeoutError("controlled child cleanup stall")

    monkeypatch.setattr(manager, "wait_for_job_cleanup", failed_drain)

    async def capture(url):
        return await submit_and_wait_for_job(manager, url=url, reuse_cache=False)

    try:
        crawl_id = await crawler.start_crawl(
            CrawlConfig("https://example.com/stall", respect_robots_txt=False), capture
        )
        await asyncio.wait_for(entered.wait(), 2)
        assert await crawler.cancel_crawl(crawl_id)
        status = crawler.get_crawl_status(crawl_id)
        assert status is not None and status["status"] == "failed"
        assert "Could not finish cancelling capture job" in status["error"]
        assert status["results"][0]["job_id"]
        assert status["results"][0]["status"] == "failed"
    finally:
        release.set()
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.asyncio
async def test_crawl_cancel_api_enforces_owner_and_cancels_child(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import replace

    import httpx

    from app import main as api
    from app.auth import create_api_key
    from app.crawler import CrawlOrchestrator
    from app.jobs import JobManager
    from app.store import StorageConfig, Store

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    entered = asyncio.Event()

    async def runner(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    manager = JobManager(store=store, runner=runner)
    crawler = CrawlOrchestrator(job_manager=manager)
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "JOB_MANAGER", manager)
    monkeypatch.setattr(api, "_crawler", crawler)
    monkeypatch.setattr(api, "settings", replace(api.settings, REQUIRE_API_KEY=True))
    with store.session() as session:
        key, _ = create_api_key(session, name="crawler", owner="reader")
        foreign, _ = create_api_key(session, name="foreign", owner="other")
    headers = {api.settings.API_KEY_HEADER: key}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/jobs/crawl",
                headers=headers,
                json={"url": "https://example.com/owned", "respect_robots_txt": False},
            )
            assert response.status_code == 202, response.text
            crawl_id = response.json()["crawl_id"]
            await asyncio.wait_for(entered.wait(), 2)
            refused = await client.post(
                f"/crawl/{crawl_id}/cancel",
                headers={api.settings.API_KEY_HEADER: foreign},
            )
            assert refused.status_code == 404
            assert (
                await client.get(
                    f"/crawl/{crawl_id}", headers={api.settings.API_KEY_HEADER: foreign}
                )
            ).status_code == 404
            current = await client.get(f"/crawl/{crawl_id}", headers=headers)
            assert current.status_code == 200 and current.json()["status"] == "running"
            stopped = await client.post(f"/crawl/{crawl_id}/cancel", headers=headers)
            assert stopped.status_code == 200, stopped.text
            assert stopped.json()["cancel_requested"]
            async with asyncio.timeout(3):
                while stopped.json()["status"] != "cancelled":
                    await asyncio.sleep(0.02)
                    stopped = await client.get(f"/crawl/{crawl_id}", headers=headers)
            assert stopped.json()["results"][0]["job_id"]
            child = store.fetch_run(stopped.json()["results"][0]["job_id"])
            assert child is not None and child.status == "CANCELLED"
            assert (await client.post("/crawl/unknown/cancel", headers=headers)).status_code == 404
    finally:
        await crawler.shutdown()
        await manager.shutdown()
        await store.aclose()


@pytest.mark.asyncio
async def test_application_shutdown_drains_crawler_before_manager_and_store(monkeypatch):
    from app import main as api

    order = []

    class Crawler:
        def startup(self):
            order.append("crawler-start")

        async def recover_pending(self):
            order.append("crawler-recover")

        async def shutdown(self):
            order.append("crawler-stop")

    class Manager:
        def start_watchdog(self):
            order.append("manager-start")

        async def shutdown(self):
            order.append("manager-stop")

    class Storage:
        async def aclose(self):
            order.append("store-close")

    async def exporter():
        return None

    monkeypatch.setattr(api, "_crawler", Crawler())
    monkeypatch.setattr(api, "JOB_MANAGER", Manager())
    monkeypatch.setattr(api, "_active_store", lambda: Storage())
    monkeypatch.setattr(api, "_start_prometheus_exporter", exporter)
    with pytest.raises(RuntimeError, match="controlled lifespan error"):
        async with api._lifespan(api.app):
            raise RuntimeError("controlled lifespan error")
    assert order == [
        "crawler-start",
        "crawler-recover",
        "manager-start",
        "crawler-stop",
        "manager-stop",
        "store-close",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("timed_out", [False, True])
@pytest.mark.parametrize("interrupt_drain", [False, True])
async def test_application_shutdown_keeps_store_open_until_interrupted_cleanup_drains(
    monkeypatch,
    timed_out,
    interrupt_drain,
):
    import asyncio
    from app import main as api
    from app.jobs import JobShutdownTimeout

    drain_started = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    order = []

    class Crawler:
        def startup(self):
            pass

        async def recover_pending(self):
            pass

        async def shutdown(self):
            order.append("crawler-stop")

    class Manager:
        def start_watchdog(self):
            pass

        async def shutdown(self):
            order.append("manager-stop")
            if timed_out:
                raise JobShutdownTimeout("controlled cleanup deadline")
            raise asyncio.CancelledError

        async def wait_closed(self):
            drain_started.set()
            await release.wait()
            order.append("manager-drained")

    class Storage:
        async def aclose(self):
            order.append("store-close")
            closed.set()

    async def exporter():
        pass

    async def use_lifespan():
        async with api._lifespan(api.app):
            pass

    monkeypatch.setattr(api, "_crawler", Crawler())
    monkeypatch.setattr(api, "JOB_MANAGER", Manager())
    monkeypatch.setattr(api, "_active_store", lambda: Storage())
    monkeypatch.setattr(api, "_start_prometheus_exporter", exporter)
    task = asyncio.create_task(use_lifespan())
    try:
        await asyncio.wait_for(drain_started.wait(), 1)
        assert not closed.is_set() and not task.done()
        if interrupt_drain:
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
            assert not closed.is_set() and not task.done()
        release.set()
        error = JobShutdownTimeout if timed_out and not interrupt_drain else asyncio.CancelledError
        with pytest.raises(error):
            await task
        assert closed.is_set()
        assert order == ["crawler-stop", "manager-stop", "manager-drained", "store-close"]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("child_state", "expected_status"),
    [
        ("NAVIGATING", "cancellation_requested"),
        ("DONE", "success"),
        ("FAILED", "failed"),
        ("CANCELLED", "cancelled"),
    ],
)
async def test_crawl_cancel_reports_observed_remote_child_state(child_state, expected_status):
    import asyncio

    from app.crawler import CrawlConfig, CrawlOrchestrator, submit_and_wait_for_job

    polling = asyncio.Event()

    class RemoteManager:
        dispatch_queue = object()
        durable_state = "NAVIGATING"
        cached_state = "NAVIGATING"
        refreshes = 0
        cancellations = 0
        drains = 0

        async def create_job(self, request):
            return {"id": "remote-child"}

        async def restore_job_history(self, job_id):
            assert job_id == "remote-child"
            self.cached_state = self.durable_state
            self.refreshes += 1
            polling.set()

        def get_snapshot(self, job_id):
            assert job_id == "remote-child"
            return {
                "id": job_id,
                "state": self.cached_state,
                "error": "worker failure" if self.cached_state == "FAILED" else None,
            }

        async def cancel_job(self, job_id, *, reason):
            assert job_id == "remote-child" and reason == "crawl cancelled"
            self.cancellations += 1
            # A worker may remain active or win a completion race. Its durable
            # status becomes visible only through the subsequent history refresh.
            self.durable_state = child_state
            return child_state not in {"DONE", "FAILED", "CANCELLED"}

        async def wait_for_job_cleanup(self, job_id, *, timeout_s):
            assert job_id == "remote-child" and timeout_s > 0
            self.drains += 1

    manager = RemoteManager()
    crawler = CrawlOrchestrator()

    async def capture(url):
        return await submit_and_wait_for_job(manager, url=url)

    try:
        crawl_id = await crawler.start_crawl(
            CrawlConfig("https://example.com/remote", respect_robots_txt=False), capture
        )
        await asyncio.wait_for(polling.wait(), 2)
        assert await crawler.cancel_crawl(crawl_id)
        status = crawler.get_crawl_status(crawl_id)
        assert status is not None and status["status"] == "cancelled"
        assert status["results"][0]["job_id"] == "remote-child"
        assert status["results"][0]["status"] == expected_status
        assert status["completed"] == (child_state == "DONE")
        assert status["failed"] == (child_state == "FAILED")
        if child_state == "FAILED":
            assert status["results"][0]["error"] == "worker failure"
        assert manager.cancellations == 1 and manager.drains == 1
        assert manager.refreshes >= 2
    finally:
        await crawler.shutdown()
