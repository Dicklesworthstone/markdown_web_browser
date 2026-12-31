"""Recover uncertain crawl submissions without starting another frontier."""

import hashlib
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
        "crawl_id": "crawl-operation",
        "seed_url": _SEED,
        "status": "running",
        "started_at": "2026-12-08T14:00:00+00:00",
        "max_concurrency": 1,
        "child_job_ids": [],
        "queued_urls": [_SEED],
        **changes,
    }


def _status(status="completed", **changes):
    done = status == "completed"
    return {
        "crawl_id": "crawl-operation",
        "seed_url": _SEED,
        "status": status,
        "started_at": "2026-12-08T14:00:00+00:00",
        "finished_at": "2026-12-08T14:01:00+00:00" if done else None,
        "error": None,
        "cancel_requested": False,
        "source_crawl_id": None,
        "reused_pages": 0,
        "max_pages": 10,
        "max_depth": 1,
        "max_concurrency": 1,
        "visited": 1,
        "active": 0 if done else 1,
        "completed": int(done),
        "failed": 0,
        "pending": 0,
        "queued_urls": [],
        "results": [
            {
                "url": _SEED,
                "status": "success" if done else "pending",
                "job_id": "capture-operation",
                "depth": 0,
                "discovered_links": 0,
                "error": None,
            }
        ],
        **changes,
    }


@pytest.fixture
def install_http(monkeypatch):
    def install(handler, *, api_base="https://api.example"):
        settings = mdwb_cli.APISettings(
            base_url=api_base,
            api_key="private-key",
            warning_log_path=Path("warnings"),
        )
        clients, options, sleeps = [], [], []

        def client_factory(settings, **kwargs):
            client = httpx.Client(
                base_url=settings.base_url, transport=httpx.MockTransport(handler)
            )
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
    install_http,
    monkeypatch,
    explicit_key,
    json_output,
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
        assert {
            key: value
            for key, value in output.items()
            if key not in {"idempotency_key", "next_actions"}
        } == _status()
        assert keys == {output["idempotency_key"]}
        assert shlex.split(output["next_actions"][0])[:4] == [
            "mdwb",
            "crawls",
            "show",
            "crawl-operation",
        ]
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
        return httpx.Response(
            202,
            json=_receipt(
                seed_url=payload["url"],
                queued_urls=[payload["url"]],
                max_concurrency=3,
            ),
        )

    clients, options, sleeps = install_http(
        serve,
        api_base="https://name:secret@api.example/prefix?token=hidden#fragment",
    )
    first = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawl",
            "https://BÜCHER.example/start?x=1&y=2",
            "--max-pages",
            "7",
            "--max-depth",
            "2",
            "--max-concurrency",
            "3",
            "--crawl-delay-ms",
            "1200",
            "--domain-allowlist",
            "BÜCHER.example.:443,docs.example",
            "--no-respect-robots",
            "--no-cache",
            "--profile",
            "research",
            "--ocr-policy",
            "focr",
            "--priority",
            "high",
            "--no-watch",
            "--poll-interval",
            "0.4",
            "--no-http2",
            "--json",
            "--idempotency-key=--opaque-crawl",
        ],
    )
    assert first.exit_code == 1, first.output
    uncertain = json.loads(first.stdout)
    assert uncertain["error"]["code"] == "admission_uncertain"
    assert uncertain["idempotency_key"] == "--opaque-crawl"
    recovery = shlex.split(uncertain["next_actions"][0])
    assert recovery[:2] == ["mdwb", "crawl"]
    assert recovery[recovery.index("--api-base") + 1] == "https://api.example/prefix"
    assert "--idempotency-key=--opaque-crawl" in recovery
    assert all(
        secret not in first.output for secret in ("secret", "private-key", "hidden", "fragment")
    )
    second = CliRunner().invoke(mdwb_cli.cli, recovery[1:])
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["crawl_id"] == "crawl-operation"
    assert len({request.content for request in requests}) == 1
    assert {request.headers["Idempotency-Key"] for request in requests} == {"--opaque-crawl"}
    payload = json.loads(requests[0].content)
    assert payload == {
        "url": "https://xn--bcher-kva.example/start?x=1&y=2",
        "max_pages": 7,
        "max_depth": 2,
        "max_concurrency": 3,
        "domain_allowlist": ["xn--bcher-kva.example", "docs.example"],
        "respect_robots_txt": False,
        "crawl_delay_ms": 1200,
        "reuse_cache": False,
        "profile_id": "research",
        "ocr_policy": "focr",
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
        return httpx.Response(
            status_code,
            json={"detail": {"code": "crawl-refused", "message": "Inspect the prior crawl"}},
        )

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli, ["crawl", _SEED, "--idempotency-key", "known-crawl", "--json"]
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert (
        output["error"]["code"] == "crawl-refused" and output["error"]["http_status"] == status_code
    )
    assert output["idempotency_key"] == "known-crawl" and output["next_actions"]
    assert len(requests) == 1 and not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize(
    "receipt",
    [
        [],
        {},
        _receipt(crawl_id=""),
        _receipt(crawl_id=12),
        _receipt(seed_url="https://other.example/"),
        _receipt(status="unknown"),
        _receipt(max_concurrency=2),
        _receipt(started_at="not-a-time"),
    ],
)
def test_invalid_initial_receipt_keeps_the_operation_key_without_following_it(
    install_http, receipt
):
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


@pytest.mark.parametrize(
    "changes",
    [
        {"crawl_id": "other-crawl"},
        {"seed_url": "https://other.example/"},
        {"max_concurrency": 2},
        {"status": "unknown"},
        {"completed": "1"},
        {"failed": -1},
        {"active": 1},
        {"finished_at": None},
        {"finished_at": "not-a-time"},
        {"finished_at": "2026-12-08T14:01:00"},
        {"started_at": "2026-12-08T15:00:00+00:00"},
    ],
)
def test_invalid_parent_status_retains_the_last_acknowledged_crawl(install_http, changes):
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(
            202 if request.method == "POST" else 200,
            json=_receipt() if request.method == "POST" else _status(**changes),
        )

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawl", _SEED, "--json"])
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["crawl_id"] == "crawl-operation" and output["seed_url"] == _SEED
    assert output["status"] == "running" and output["error"]["code"] == "invalid_response"
    assert shlex.split(output["next_actions"][0])[:4] == [
        "mdwb",
        "crawls",
        "show",
        "crawl-operation",
    ]
    assert [request.method for request in requests] == ["POST", "GET"]
    assert not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize("acknowledged", [False, True])
def test_crawl_interrupt_keeps_recovery_identity_without_cancellation(
    install_http, monkeypatch, acknowledged
):
    requests = []

    def interrupt(seconds):
        raise KeyboardInterrupt

    def serve(request):
        requests.append(request)
        if not acknowledged:
            raise KeyboardInterrupt
        return httpx.Response(
            202 if request.method == "POST" else 200,
            json=_receipt() if request.method == "POST" else _status("running"),
        )

    clients, _, _ = install_http(serve)
    monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(sleep=interrupt))
    result = CliRunner().invoke(
        mdwb_cli.cli, ["crawl", _SEED, "--idempotency-key", "interrupted-crawl", "--json"]
    )
    assert result.exit_code == 130, result.output
    output = json.loads(result.stdout)
    assert output["idempotency_key"] == "interrupted-crawl" and output["interrupted"]
    if acknowledged:
        assert output["crawl_id"] == "crawl-operation" and output["active"] == 1
        assert output["error"]["code"] == "interrupted"
        assert shlex.split(output["next_actions"][0])[:4] == [
            "mdwb",
            "crawls",
            "show",
            "crawl-operation",
        ]
    else:
        assert output["error"]["code"] == "admission_uncertain"
    assert all("cancel" not in request.url.path for request in requests)
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.parametrize("failures", [0, 1])
def test_completed_receipt_reads_member_outcomes_before_claiming_success(
    install_http, watch, failures
):
    requests = []
    final = _status(
        completed=1 - failures,
        failed=failures,
        results=[
            {
                "url": _SEED,
                "status": "failed" if failures else "success",
                "job_id": "capture-operation",
                "depth": 0,
                "discovered_links": 0,
                "error": "Capture failed" if failures else None,
            }
        ],
    )

    def serve(request):
        requests.append(request)
        return httpx.Response(
            202 if request.method == "POST" else 200,
            json=_receipt(status="completed") if request.method == "POST" else final,
        )

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli, ["crawl", _SEED, "--watch" if watch else "--no-watch", "--json"]
    )
    assert result.exit_code == failures, result.output
    output = json.loads(result.stdout)
    assert output["status"] == "completed" and output["failed"] == failures
    assert [request.method for request in requests] == ["POST", "GET"]
    assert not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize(
    "status,exit_code", [("pending", 0), ("running", 0), ("failed", 1), ("cancelled", 1)]
)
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
    assert {
        key: value
        for key, value in output.items()
        if key not in {"idempotency_key", "next_actions"}
    } == initial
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


@pytest.mark.parametrize(
    "api_base", ["not-a-url", "ftp://api.example", "https://[invalid", "https://api.example:bad"]
)
@pytest.mark.parametrize("json_output", [False, True])
def test_crawl_invalid_api_configuration_has_a_controlled_error_without_http(
    install_http, api_base, json_output
):
    clients, _, _ = install_http(
        lambda request: pytest.fail("Invalid configuration reached HTTP"), api_base=api_base
    )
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


def _export_rows(*, partial=False):
    markdown = "# Captured report\r\n\r\nRevenue: $42. Résumé.\r\n"
    source = markdown.encode("utf-8")
    digest = hashlib.sha256(source).hexdigest()
    rows = [
        {
            "schema": "mdwb.crawl-export.v1",
            "type": "crawl",
            "crawl_id": "crawl-operation",
            "status": "completed",
            "binary_artifacts_included": False,
            "page_count": 2 if partial else 1,
            "capture_count": 1,
        },
        {
            "type": "page",
            "crawl_id": "crawl-operation",
            "url": _SEED,
            "status": "success",
            "depth": 0,
            "job_id": "capture-operation",
            "markdown": markdown,
            "markdown_bytes": len(source),
            "markdown_sha256": digest,
            "artifact_sha256": {"out.md": digest},
            "warnings": [],
        },
    ]
    if partial:
        rows.append(
            {
                "type": "page",
                "crawl_id": "crawl-operation",
                "url": _SEED + "/unvisited",
                "status": "pending",
                "depth": 1,
                "job_id": None,
            }
        )
    rows.append(
        {
            "type": "summary",
            "crawl_id": "crawl-operation",
            "page_count": len(rows) - 1,
            "capture_count": 1,
            "markdown_bytes": len(source),
            "partial": partial,
            "counts": {
                "success": 1,
                "failed": 0,
                "cancelled": 0,
                "skipped": 0,
                "pending": int(partial),
            },
        }
    )
    return rows


def _encoded_corpus(rows):
    return b"".join(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n" for row in rows)


def _export_headers(content):
    return {
        "Content-Length": str(len(content)),
        "Content-Type": "application/x-ndjson",
        "X-Content-SHA256": hashlib.sha256(content).hexdigest(),
    }


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("json_output", [False, True])
def test_crawl_export_saves_verified_exact_bytes_and_reports_incomplete_pages(
    install_http,
    tmp_path,
    partial,
    json_output,
):
    content = _encoded_corpus(_export_rows(partial=partial))
    requests = []

    def serve(request):
        requests.append(request)
        assert (
            request.method == "GET"
            and request.url.path == "/prefix/crawl/crawl-operation/export.jsonl"
        )
        return httpx.Response(200, content=content, headers=_export_headers(content))

    clients, options, _ = install_http(serve, api_base="https://api.example/prefix")
    target = tmp_path / "exports" / "corpus.jsonl"
    args = [
        "crawls",
        "export",
        "crawl-operation",
        "--out",
        str(target),
        "--no-http2",
        "--timeout",
        "42",
    ]
    if json_output:
        args.append("--json")
    result = CliRunner().invoke(mdwb_cli.cli, args)
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == content and len(requests) == 1
    assert list(target.parent.iterdir()) == [target]
    assert options[0]["timeout"] == 42 and options[0]["http2"] is False
    assert all(client.is_closed for client in clients)
    if json_output:
        receipt = json.loads(result.stdout)
        assert receipt["partial"] is partial and receipt["capture_count"] == 1
        assert receipt["sha256"] == hashlib.sha256(content).hexdigest()
        assert receipt["size_bytes"] == len(content) and receipt["saved_to"] == str(target)
    else:
        assert "Saved verified crawl corpus" in result.stdout
        assert ("incomplete or unsuccessful" in result.stderr) is partial


@pytest.mark.parametrize(
    "damage",
    [
        "transport_digest",
        "missing_footer",
        "changed_markdown",
        "wrong_crawl",
        "false_complete",
        "short_transfer",
        "oversized_receipt",
        "wrong_type",
        "undeclared_growth",
    ],
)
def test_crawl_export_refuses_corruption_without_replacing_an_existing_corpus(
    install_http,
    tmp_path,
    damage,
):
    rows = _export_rows(partial=True)
    if damage == "missing_footer":
        rows.pop()
    elif damage == "changed_markdown":
        rows[1]["markdown"] = "The server returned a different revision"
    elif damage == "wrong_crawl":
        rows[0]["crawl_id"] = "unrelated-crawl"
    elif damage == "false_complete":
        rows[-1]["partial"] = False
    content = _encoded_corpus(rows)
    headers = _export_headers(content)
    if damage == "transport_digest":
        headers["X-Content-SHA256"] = "a" * 64
    elif damage == "short_transfer":
        headers["Content-Length"] = str(len(content) + 1)
    elif damage == "oversized_receipt":
        headers["Content-Length"] = str(32 * 1024 * 1024 + 1)
    elif damage == "wrong_type":
        headers["Content-Type"] = "text/html"
    elif damage == "undeclared_growth":
        headers["Content-Length"] = str(len(content) - 1)
    clients, _, _ = install_http(
        lambda request: httpx.Response(200, content=content, headers=headers)
    )
    target = tmp_path / "corpus.jsonl"
    target.write_bytes(b"Prior verified corpus")
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            "export",
            "crawl-operation",
            "--out",
            str(target),
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "invalid_export"
    assert target.read_bytes() == b"Prior verified corpus"
    assert list(tmp_path.iterdir()) == [target] and all(client.is_closed for client in clients)


def test_crawl_export_transport_failure_keeps_prior_file_and_closes_stream(install_http, tmp_path):
    content = _encoded_corpus(_export_rows())

    class InterruptedStream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            yield content[:100]
            raise httpx.ReadError("private-key and server internals must not leak")

        def close(self):
            self.closed = True

    stream = InterruptedStream()
    clients, _, _ = install_http(
        lambda request: httpx.Response(200, stream=stream, headers=_export_headers(content))
    )
    target = tmp_path / "corpus.jsonl"
    target.write_bytes(b"Prior verified corpus")
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            "export",
            "crawl-operation",
            "--out",
            str(target),
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "unavailable"
    assert "private-key" not in result.output and "server internals" not in result.output
    assert target.read_bytes() == b"Prior verified corpus" and stream.closed
    assert list(tmp_path.iterdir()) == [target] and all(client.is_closed for client in clients)


@pytest.mark.parametrize("status_code", [307, 404, 409, 413, 429])
def test_crawl_export_http_refusal_never_follows_redirects_or_saves_error_bodies(
    install_http,
    tmp_path,
    status_code,
):
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(
            status_code,
            headers={"Location": "https://elsewhere.example/private"},
            text="private-key and server internals must not leak",
        )

    clients, _, _ = install_http(serve)
    target = tmp_path / "corpus.jsonl"
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            "export",
            "crawl-operation",
            "--out",
            str(target),
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == f"http_{status_code}"
    assert "private-key" not in result.output and "server internals" not in result.output
    assert (
        not target.exists() and len(requests) == 1 and all(client.is_closed for client in clients)
    )


def _resumed_status(**changes):
    return _status(
        status="running",
        crawl_id="continued-crawl",
        source_crawl_id="crawl-operation",
        reused_pages=1,
        completed=1,
        visited=1,
        active=0,
        pending=1,
        results=[
            {
                "url": _SEED,
                "status": "success",
                "job_id": "kept-capture",
                "depth": 0,
                "discovered_links": 1,
            }
        ],
        queued_urls=["https://example.org/retry"],
        **changes,
    )


@pytest.mark.parametrize("max_pages", [None, 20])
def test_crawl_resume_recovers_lost_receipts_with_identical_options_and_key(
    install_http, max_pages
):
    requests = []

    def serve(request):
        requests.append(request)
        assert request.method == "POST" and request.url.path == "/crawl/crawl-operation/resume"
        if len(requests) < 3:
            raise httpx.ReadTimeout("lost continuation receipt", request=request)
        return httpx.Response(202, json=_resumed_status(max_pages=max_pages or 10))

    clients, options, sleeps = install_http(serve)
    arguments = ["crawls", "resume", "crawl-operation", "--no-http2", "--json"]
    if max_pages is not None:
        arguments += ["--max-pages", str(max_pages)]
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert (
        output["crawl_id"] == "continued-crawl" and output["source_crawl_id"] == "crawl-operation"
    )
    assert output["reused_pages"] == 1 and "Idempotency key:" in result.stderr
    assert len({request.content for request in requests}) == 1
    assert json.loads(requests[0].content) == (
        {} if max_pages is None else {"max_pages": max_pages}
    )
    assert {request.headers["Idempotency-Key"] for request in requests} == {
        output["idempotency_key"]
    }
    action = shlex.split(output["next_actions"][0])
    assert action[:3] == ["mdwb", "crawls", "show"] and action[-2:] == ["--", "continued-crawl"]
    assert "--no-http2" in action and sleeps == [0.25, 0.5]
    assert all(client.is_closed for client in clients) and all(
        option["http2"] is False for option in options
    )


def test_crawl_resume_uncertain_command_preserves_source_budget_and_safe_api_path(install_http):
    requests = []

    def serve(request):
        requests.append(request)
        if len(requests) <= 3:
            raise httpx.ReadError("private-key secret must not leak", request=request)
        return httpx.Response(202, json=_resumed_status(max_pages=20))

    install_http(serve, api_base="https://name:secret@api.example/prefix?token=hidden#fragment")
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            "resume",
            "crawl-operation",
            "--max-pages",
            "20",
            "--idempotency-key=--continue",
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["error"]["code"] == "admission_uncertain"
    recovery = shlex.split(output["next_actions"][0])
    assert recovery[:3] == ["mdwb", "crawls", "resume"]
    assert recovery[-2:] == ["--", "crawl-operation"]
    assert recovery[recovery.index("--api-base") + 1] == "https://api.example/prefix"
    assert "--idempotency-key=--continue" in recovery
    assert all(
        secret not in result.output for secret in ("private-key", "secret", "hidden", "fragment")
    )
    retried = CliRunner().invoke(mdwb_cli.cli, recovery[1:])
    assert retried.exit_code == 0, retried.output
    assert {request.url.path for request in requests} == {"/prefix/crawl/crawl-operation/resume"}
    assert {request.headers["Idempotency-Key"] for request in requests} == {"--continue"}
    assert len({request.content for request in requests}) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"source_crawl_id": "another-source"},
        {"crawl_id": "crawl-operation"},
        {"reused_pages": -1},
        {"reused_pages": 2},
        {"max_pages": 11},
        {"status": "unknown"},
    ],
)
def test_crawl_resume_invalid_receipt_preserves_recovery_key(install_http, changes):
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(202, json={**_resumed_status(), **changes})

    install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "crawls",
            "resume",
            "crawl-operation",
            "--max-pages",
            "10",
            "--idempotency-key",
            "retained",
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert (
        output["error"]["code"] == "admission_uncertain" and output["idempotency_key"] == "retained"
    )
    assert len(requests) == 1 and output["next_actions"]


@pytest.mark.parametrize("status_code", [404, 409, 413, 429, 503])
def test_crawl_resume_reports_refusal_without_admitting_again(install_http, status_code):
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(
            status_code,
            json={"detail": {"code": "resume_refused", "message": "Review the source crawl"}},
        )

    _, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["crawls", "resume", "crawl-operation", "--json"])
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert (
        output["error"]["code"] == "resume_refused"
        and output["error"]["http_status"] == status_code
    )
    assert len(requests) == 1 and not sleeps
