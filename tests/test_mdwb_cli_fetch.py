from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner
import zstandard as zstd

from app.schemas import JobCreateRequest
from scripts import mdwb_cli

runner = CliRunner()


class DummyResponse:
    def __init__(self, status_code: int, payload=None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):  # noqa: ANN001
        return self._payload or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(self.text or f"status {self.status_code}")


def _fake_settings():
    return mdwb_cli.APISettings(
        base_url="http://localhost",
        api_key=None,
        warning_log_path=Path("ops/warnings.jsonl"),
    )


@pytest.mark.parametrize(
    "refusals,delay,statuses,waits",
    [
        (2, "3", [429, 429, 200], [3, 3]),
        (9, "20", [429] * 4, [20] * 3),
        (1, "61", [429], []),
    ],
)
def test_client_waits_as_long_as_the_server_asks(monkeypatch, refusals, delay, statuses, waits):
    slept, answered = [], []

    class Server(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            assert (
                self.rfile.read(int(self.headers["Content-Length"]))
                == b'{"url":"https://example.com"}'
            )
            answered.append(429 if len(answered) < refusals else 200)
            self.send_response(answered[-1])
            self.send_header("Retry-After", delay)
            self.send_header("Content-Length", "0")
            self.end_headers()

    monkeypatch.setattr(mdwb_cli.time, "sleep", slept.append)
    server = HTTPServer(("127.0.0.1", 0), Server)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        settings = replace(_fake_settings(), base_url=f"http://127.0.0.1:{server.server_port}")
        with mdwb_cli._client(settings) as client:
            response = client.post("/jobs", json={"url": "https://example.com"})
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert response.status_code == statuses[-1] and answered == statuses and slept == waits


@pytest.mark.parametrize(
    "destination,within_api",
    [
        ("https://api.example/api/jobs/next", True),
        ("https://api.example/api-other", False),
        ("https://other.example/api/jobs/next", False),
        ("https://api.example:444/api/jobs/next", False),
        ("http://api.example/api/jobs/next", False),
    ],
)
def test_client_scopes_both_api_key_headers_on_redirect(monkeypatch, destination, within_api):
    settings = mdwb_cli.APISettings(
        base_url="https://api.example/api", api_key="fixture", warning_log_path=Path("warnings")
    )
    seen = []

    def serve(request):
        seen.append((request.headers.get("Authorization"), request.headers.get("X-API-Key")))
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": destination})
        return httpx.Response(200)

    client_type = mdwb_cli._PatientClient
    monkeypatch.setattr(
        mdwb_cli,
        "_PatientClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(serve), **kwargs),
    )
    with mdwb_cli._client(settings) as client:
        assert client.get("jobs/start", follow_redirects=True).status_code == 200
    credentials = ("Bearer fixture", "fixture")
    assert seen == [credentials, credentials if within_api else (None, None)]


def _write_resume_state(root: Path, group_hash: str, entries: list[str]) -> None:
    index_path = root / "work_index_list.csv.zst"
    done_dir = root / "done_flags"
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / f"done_{group_hash}.flag").write_text("", encoding="utf-8")
    csv_line = ",".join([group_hash, *entries]) + "\n"
    compressed = zstd.ZstdCompressor().compress(csv_line.encode("utf-8"))
    index_path.write_bytes(compressed)


def _write_resume_index(root: Path, rows: list[tuple[str, list[str]]]) -> None:
    index_path = root / "work_index_list.csv.zst"
    payload = "".join(",".join([group_hash, *entries]) + "\n" for group_hash, entries in rows)
    compressed = zstd.ZstdCompressor().compress(payload.encode("utf-8"))
    index_path.write_bytes(compressed)


def test_fetch_with_webhook_urls(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeClient:
        def __init__(self) -> None:
            self.calls = calls

        def post(self, url: str, json=None, headers=None):  # noqa: ANN001
            payload = json or {}
            self.calls.append((url, payload))
            if url == "/jobs":
                return DummyResponse(200, {"id": "job-123"})
            return DummyResponse(202)

        def close(self) -> None:  # pragma: no cover - simple stub
            return None

    monkeypatch.setattr(mdwb_cli, "_client", lambda settings, http2=True, **_: FakeClient())
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.com",
            "--webhook-url",
            "https://foo/hook",
            "--webhook-url",
            "https://bar/hook",
        ],
    )

    assert result.exit_code == 0
    assert len(calls) == 1 and calls[0][0] == "/jobs"
    assert calls[0][1]["webhooks"] == [{"url": "https://foo/hook"}, {"url": "https://bar/hook"}]


def test_fetch_handles_webhook_failure(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeClient:
        def post(self, url: str, json=None, headers=None):  # noqa: ANN001
            payload = json or {}
            calls.append((url, payload))
            return httpx.Response(
                400,
                json={"detail": "Rejected callback https://foo/hook?token=secret"},
                request=httpx.Request("POST", "https://api.example/jobs"),
            )

        def close(self) -> None:  # pragma: no cover - simple stub
            return None

    monkeypatch.setattr(mdwb_cli, "_client", lambda settings, http2=True, **_: FakeClient())
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.com",
            "--webhook-url",
            "https://foo/hook?token=secret",
            "--webhook-event",
            "DONE",
            "--webhook-event",
            "FAILED",
        ],
    )

    assert result.exit_code == 1 and "Capture admission failed (HTTP 400)" in result.output
    assert "secret" not in result.output and "Created job" not in result.output
    assert len(calls) == 1 and calls[0][0] == "/jobs"
    assert calls[0][1]["webhooks"] == [
        {"url": "https://foo/hook?token=secret", "events": ["DONE", "FAILED"]},
    ]


def test_fetch_cache_flag(monkeypatch):
    calls: list[dict] = []

    class FakeClient:
        def post(self, url: str, json=None, headers=None):  # noqa: ANN001
            if url == "/jobs":
                calls.append(json or {})
                return DummyResponse(200, {"id": "job-555"})
            return DummyResponse(202)

        def close(self) -> None:  # pragma: no cover - stub
            return None

    monkeypatch.setattr(mdwb_cli, "_client", lambda settings, http2=True, **_: FakeClient())
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://cache.example",
            "--no-cache",
            "--priority",
            "high",
        ],
    )

    assert result.exit_code == 0
    assert calls and calls[0]["reuse_cache"] is False
    assert calls[0]["priority"] == "high"


@pytest.mark.parametrize(
    "command",
    [
        ["fetch", "https://example.com/"],
        ["crawl", "https://example.com/"],
        ["batch", "--url", "https://example.com/"],
        ["agent", "capture", "https://example.com/"],
        ["rerun", "source"],
        ["jobs", "retry", "source"],
        ["jobs", "reprocess", "source"],
    ],
)
def test_priority_rejects_unknown_values_before_http(monkeypatch, command):
    monkeypatch.setattr(
        mdwb_cli, "_client", lambda *args, **kwargs: pytest.fail("Invalid priority reached HTTP")
    )
    result = runner.invoke(mdwb_cli.cli, [*command, "--priority", "urgent"])
    assert result.exit_code == 2
    assert "urgent" in result.output


@pytest.mark.parametrize("policy", [None, "luna", "haiku", "hydrogen"])
def test_fetch_native_policy_payload_matches_public_job_schema(monkeypatch, policy):
    observed = []

    def handle(request):
        assert request.method == "POST" and request.url.path == "/jobs"
        payload = json.loads(request.content)
        validated = JobCreateRequest.model_validate(payload)
        observed.append((payload, validated))
        return httpx.Response(202, json={"id": "native-policy-job"})

    client = httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(handle))
    monkeypatch.setattr(mdwb_cli, "_client", lambda *_, **__: client)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda _: _fake_settings())
    args = [
        "fetch",
        "https://example.com/article",
        "--profile",
        "research",
        "--no-cache",
        "--semantic-post",
        "--semantic-post-max-chars",
        "12345",
        "--tag",
        "q:pricing",
        "--tag",
        "research",
    ]
    if policy is not None:
        args.extend(["--ocr-policy", policy])
    result = runner.invoke(mdwb_cli.cli, args)

    assert result.exit_code == 0, (result.output, result.exception)
    assert len(observed) == 1
    payload, validated = observed[0]
    assert "ocr" not in payload and ("ocr_policy" in payload) is (policy is not None)
    assert validated.ocr_policy == policy
    assert validated.url == "https://example.com/article" and validated.profile_id == "research"
    assert validated.reuse_cache is False and validated.semantic_post_enabled is True
    assert validated.semantic_post_max_chars == 12345 and validated.tags == [
        "q:pricing",
        "research",
    ]
    assert client.is_closed


def test_fetch_resume_skips_completed_url(monkeypatch, tmp_path):
    _write_resume_state(
        tmp_path, mdwb_cli._resume_hash("https://example.com"), ["https://example.com"]
    )
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    @contextmanager
    def _fail_client(*_args, **_kwargs):
        raise AssertionError("client should not run when resume skips")
        yield

    monkeypatch.setattr(mdwb_cli, "_client_ctx", _fail_client)

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.com",
            "--resume",
            "--resume-root",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0
    assert "already marked complete" in result.output


def test_fetch_resume_submits_new_url(monkeypatch, tmp_path):
    _write_resume_state(
        tmp_path, mdwb_cli._resume_hash("https://done.example"), ["https://done.example"]
    )
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    calls: list[tuple[str, dict]] = []

    class FakeClient:
        def post(self, url: str, json=None, headers=None):  # noqa: ANN001
            payload = json or {}
            calls.append((url, payload))
            if url == "/jobs":
                return DummyResponse(200, {"id": "job-789"})
            return DummyResponse(202)

        def close(self) -> None:  # pragma: no cover - simple stub
            return None

    @contextmanager
    def _client_ctx(*_args, **_kwargs):
        yield FakeClient()

    monkeypatch.setattr(mdwb_cli, "_client_ctx", _client_ctx)

    def _fake_watch(*_args, **kwargs):
        cb = kwargs.get("on_terminal")
        if cb:
            cb("DONE", {"state": "DONE"})

    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", _fake_watch)

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://new.example",
            "--resume",
            "--resume-root",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0
    assert calls and calls[0][0] == "/jobs"


def test_fetch_resume_marks_completion(monkeypatch, tmp_path):
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    class FakeClient:
        def post(self, url: str, json=None, headers=None):  # noqa: ANN001
            if url == "/jobs":
                return DummyResponse(200, {"id": "job-999"})
            return DummyResponse(202)

        def close(self) -> None:  # pragma: no cover - simple stub
            return None

    @contextmanager
    def _client_ctx(*_args, **_kwargs):
        yield FakeClient()

    def _fake_watch(*_args, **kwargs):
        cb = kwargs.get("on_terminal")
        if cb:
            cb("DONE", {"state": "DONE"})

    monkeypatch.setattr(mdwb_cli, "_client_ctx", _client_ctx)
    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", _fake_watch)

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://resume.example",
            "--resume",
            "--resume-root",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0
    group_hash = mdwb_cli._resume_hash("https://resume.example")
    flag = tmp_path / "done_flags" / f"done_{group_hash}.flag"
    assert flag.exists()


def test_fetch_requires_watch_when_on_event(monkeypatch):
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.com",
            "--on",
            "state:DONE=echo hi",
        ],
    )

    assert result.exit_code != 0
    assert "--on requires --watch" in result.output


def test_fetch_watch_passes_event_hooks(monkeypatch):
    settings = _fake_settings()
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: settings)

    class FakeClient:
        def __init__(self) -> None:
            self.closed = False
            self.calls: list[str] = []

        def post(self, url: str, json=None, headers=None):  # noqa: ANN001
            self.calls.append(url)
            return DummyResponse(200, {"id": "job-abc"})

        def close(self) -> None:
            self.closed = True

    shared_client = FakeClient()
    monkeypatch.setattr(mdwb_cli, "_client", lambda *_, **__: shared_client)

    captured: dict[str, Any] = {}

    def fake_watch(
        job_id,
        settings,
        cursor,
        follow,
        interval,
        raw,
        hooks,
        on_terminal=None,
        progress_meter=None,
        client=None,
    ):  # noqa: ANN001,E501
        captured.update(
            {
                "job_id": job_id,
                "hooks": hooks,
                "client": client,
            }
        )

    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", fake_watch)

    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.com",
            "--watch",
            "--reuse-session",
            "--on",
            "state:DONE=echo finish",
        ],
    )

    assert result.exit_code == 0
    assert captured["job_id"] == "job-abc"
    assert captured["hooks"] == {"state:DONE": ["echo finish"]}
    assert captured["client"] is shared_client
    assert shared_client.closed


def test_fetch_reuse_session_reuses_http_client(monkeypatch):
    settings = _fake_settings()
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: settings)

    class FakeClient:
        def __init__(self) -> None:
            self.closed = False
            self.calls: list[str] = []

        def post(self, url: str, json=None, headers=None):  # noqa: ANN001
            self.calls.append(url)
            return DummyResponse(200, {"id": "job-123"})

        def close(self) -> None:
            self.closed = True

    shared_client = FakeClient()
    monkeypatch.setattr(mdwb_cli, "_client", lambda *_, **__: shared_client)

    watch_calls: dict[str, object] = {}

    def fake_watch(*, client=None, **_):  # noqa: ANN001
        watch_calls["client"] = client

    monkeypatch.setattr(
        mdwb_cli, "_watch_events_with_fallback", lambda *args, **kwargs: fake_watch(**kwargs)
    )

    result = runner.invoke(
        mdwb_cli.cli,
        ["fetch", "https://reuse.example", "--watch", "--reuse-session"],
    )

    assert result.exit_code == 0
    assert shared_client.closed
    assert watch_calls["client"] is shared_client


def test_resume_manager_list_entries_filters_completed(tmp_path):
    done_url = "https://done.example/a"
    pending_url = "https://pending.example/b"
    done_hash = mdwb_cli._resume_hash(done_url)
    pending_hash = mdwb_cli._resume_hash(pending_url)
    _write_resume_index(
        tmp_path,
        [
            (done_hash, [done_url]),
            (pending_hash, [pending_url]),
        ],
    )
    done_dir = tmp_path / "done_flags"
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / f"done_{done_hash}.flag").write_text("", encoding="utf-8")

    manager = mdwb_cli.ResumeManager(tmp_path)
    entries = manager.list_entries()

    assert entries == [done_url]


@pytest.fixture
def admission_http(monkeypatch):
    """Exercise the actual client boundary without a capture server or provider."""
    clients = []
    sleeps = []

    def install(handler):
        def client_factory(settings, **kwargs):
            client = httpx.Client(
                base_url=settings.base_url, transport=httpx.MockTransport(handler)
            )
            clients.append(client)
            return client

        monkeypatch.setattr(mdwb_cli, "_client", client_factory)
        monkeypatch.setattr(
            mdwb_cli,
            "_resolve_settings",
            lambda base: mdwb_cli.APISettings(
                base or "https://api.example",
                "configured-api-secret",
                Path("warnings"),
            ),
        )
        monkeypatch.setattr(
            mdwb_cli,
            "time",
            SimpleNamespace(
                monotonic=lambda: sum(sleeps),
                sleep=sleeps.append,
            ),
        )
        return clients, sleeps

    return install


@pytest.mark.parametrize("explicit_key", [None, "!", "x" * 200, "retry;$(literal)"])
def test_fetch_recovers_lost_acknowledgement_with_same_key_and_body(admission_http, explicit_key):
    calls = []

    def serve(request):
        calls.append(request)
        assert request.method == "POST" and request.url.path == "/jobs"
        if len(calls) == 1:
            raise httpx.ReadError("Lost the committed admission response", request=request)
        return httpx.Response(202, json={"id": "already-admitted", "state": "QUEUED"})

    clients, sleeps = admission_http(serve)
    arguments = ["fetch", "https://example.org/article", "--no-cache", "--ocr-policy", "luna"]
    if explicit_key is not None:
        arguments.extend(["--idempotency-key", explicit_key])
    result = runner.invoke(mdwb_cli.cli, arguments)

    assert result.exit_code == 0, (result.output, result.exception)
    assert len(calls) == 2 and sleeps == [0.25]
    key = calls[0].headers["Idempotency-Key"]
    assert key == calls[1].headers["Idempotency-Key"]
    assert key == explicit_key if explicit_key is not None else key.startswith("mdwb-")
    assert calls[0].content == calls[1].content
    assert json.loads(calls[0].content) == {
        "url": "https://example.org/article",
        "reuse_cache": False,
        "ocr_policy": "luna",
    }
    assert f"Idempotency key: {key}" in result.output and "already-admitted" in result.output
    assert all(client.is_closed for client in clients)


def test_fetch_uncertain_admission_reports_key_after_bounded_retries(admission_http):
    calls = []

    def serve(request):
        calls.append(request)
        raise httpx.ReadTimeout("https://user:private-token@api.example", request=request)

    clients, sleeps = admission_http(serve)
    result = runner.invoke(mdwb_cli.cli, ["fetch", "https://example.org"])
    assert result.exit_code == 1
    assert len(calls) == 3 and sleeps == [0.25, 0.5]
    key = calls[0].headers["Idempotency-Key"]
    assert {request.headers["Idempotency-Key"] for request in calls} == {key}
    assert f"--idempotency-key {key}" in result.stderr
    assert "private-token" not in result.output and "configured-api-secret" not in result.output
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("status", [409, 410, 503])
def test_fetch_never_automatically_retries_http_admission_refusals(admission_http, status):
    calls = []

    def serve(request):
        calls.append(request)
        return httpx.Response(status, json={"detail": "Admission refused"})

    clients, sleeps = admission_http(serve)
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.org",
            "--idempotency-key",
            "existing-admission",
        ],
    )
    assert result.exit_code == 1 and len(calls) == 1 and not sleeps
    assert str(status) in result.stderr and "existing-admission" in result.stderr
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize(
    "command",
    [
        ["fetch", "https://example.org"],
        ["agent", "capture", "https://example.org"],
        ["jobs", "reprocess", "source-job"],
    ],
)
@pytest.mark.parametrize("invalid_key", ["", "contains space", "line\nbreak", "clé", "x" * 201])
def test_idempotency_key_is_rejected_before_client_creation(admission_http, command, invalid_key):
    def serve(request):
        pytest.fail("An invalid idempotency key must never reach the network")

    clients, sleeps = admission_http(serve)
    result = runner.invoke(mdwb_cli.cli, [*command, "--idempotency-key", invalid_key])
    assert result.exit_code in {1, 2}
    assert "idempotency" in result.output.lower()
    assert not clients and not sleeps


def test_fetch_retries_lost_combined_admission_with_one_key(admission_http):
    calls = []

    def serve(request):
        calls.append(request)
        assert request.url.path == "/jobs"
        if len(calls) == 1:
            raise httpx.ReadError("Combined admission acknowledgement lost", request=request)
        return httpx.Response(202, json={"id": "job", "state": "QUEUED"})

    clients, sleeps = admission_http(serve)
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.org",
            "--webhook-url",
            "https://hooks.example/notify?token=secret",
        ],
    )
    assert result.exit_code == 0 and "secret" not in result.output
    assert len(calls) == 2 and sleeps == [0.25]
    assert calls[0].headers["Idempotency-Key"] == calls[1].headers["Idempotency-Key"]
    assert calls[0].content == calls[1].content
    assert json.loads(calls[0].content)["webhooks"] == [
        {"url": "https://hooks.example/notify?token=secret"}
    ]
    assert calls[0].headers["Idempotency-Key"] in result.stdout
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize(
    "command", [["fetch", "https://example.org", "--watch"], ["watch", "job-7"]]
)
@pytest.mark.parametrize(("state", "exit_code"), [("DONE", 0), ("FAILED", 1), ("CANCELLED", 1)])
def test_waiting_for_a_capture_ends_like_the_capture(
    admission_http, state, exit_code, command, raw
):
    error = "OCR could not read the page" if state == "FAILED" else None
    events = [
        {"event": "snapshot", "sequence": 0, "snapshot": {"state": "OCR_WAITING"}},
        {"event": "heartbeat", "data": {"count": 1}},
        {"event": "markdown-chunk", "sequence": 1, "data": {"markdown": "provisional text"}},
        {"event": "snapshot", "sequence": 2, "snapshot": {"state": state, "error": error}},
    ]

    def serve(request):
        if request.url.path == "/jobs":
            return httpx.Response(202, json={"id": "job-7", "state": "QUEUED"})
        assert request.url.path == "/jobs/job-7/events"
        return httpx.Response(200, text="".join(json.dumps(event) + "\n" for event in events))

    admission_http(serve)
    result = runner.invoke(mdwb_cli.cli, [*command, *(["--raw"] if raw else [])])
    assert result.exit_code == exit_code, (result.output, result.exception)
    for noise in ("heartbeat", "provisional text"):
        assert (noise in result.stdout) is raw
    told_how_to_read = command[0] == "fetch" and state == "DONE" and not raw
    assert ("mdwb jobs result job-7" in result.stdout) is told_how_to_read
    assert (f"Capture {state.lower()}" in result.stderr) is (state != "DONE")
    if error:
        assert f"Capture failed: {error}" in result.stderr
        assert (error in result.stdout) is raw


@pytest.mark.parametrize(("extra", "exit_code"), [(["--after", "2"], 1), (["--once"], 0)])
def test_watching_a_failed_capture_later(admission_http, extra, exit_code):
    """A cursor past the end still reports the failure; `--once` only prints the history."""
    failed = {"id": "job-7", "state": "FAILED", "error": "OCR could not read the page"}

    def serve(request):
        if request.url.path == "/jobs/job-7":
            return httpx.Response(200, json=failed)
        assert request.url.path == "/jobs/job-7/events.json"
        events = (
            []
            if "after" in request.url.params
            else [{"event": "snapshot", "sequence": 2, "snapshot": failed}]
        )
        return httpx.Response(200, json={"events": events})

    admission_http(serve)
    result = runner.invoke(mdwb_cli.cli, ["watch", "job-7", *extra])
    assert result.exit_code == exit_code, (result.output, result.exception)
    assert ("Capture failed: OCR could not read the page" in result.stderr) is bool(exit_code)
    assert "OCR could not read the page" in result.output


def test_fetch_without_a_server_says_how_to_start_one(admission_http):
    def serve(request):
        raise httpx.ConnectError("Connection refused", request=request)

    admission_http(serve)
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "fetch",
            "https://example.org",
            "--api-base",
            "http://alice:secret@localhost:8000/?token=secret",
        ],
    )
    assert result.exit_code == 1
    assert "No server answers at http://localhost:8000/. " in result.stderr
    assert "mdwb serve" in result.stderr and "--idempotency-key" in result.stderr
    assert "secret" not in result.output


def test_fetch_resume_recovers_lost_receipt_across_invocations_and_preserves_done_skip(
    admission_http,
    monkeypatch,
    tmp_path,
):
    calls = []

    def serve(request):
        calls.append(request)
        if len(calls) <= 3:
            raise httpx.ReadError("Committed admission response lost", request=request)
        return httpx.Response(202, json={"id": "retained-job", "state": "QUEUED"})

    clients, sleeps = admission_http(serve)
    watched = []

    def watch(job_id, *args, on_terminal=None, **kwargs):
        watched.append(job_id)
        assert on_terminal is not None
        on_terminal("DONE", {"id": job_id, "state": "DONE", "cache_hit": True})

    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", watch)
    arguments = [
        "fetch",
        "https://example.org/article",
        "--resume",
        "--resume-root",
        str(tmp_path),
        "--profile",
        "research",
        "--ocr-policy",
        "luna",
        "--no-cache",
    ]
    first = runner.invoke(mdwb_cli.cli, arguments)
    assert first.exit_code == 1 and len(calls) == 3 and not watched
    second = runner.invoke(mdwb_cli.cli, arguments)
    assert second.exit_code == 0, (second.output, second.exception)
    assert mdwb_cli.SAVED_COPY_NOTICE in second.stderr
    assert len(calls) == 4 and sleeps == [0.25, 0.5]
    assert len({request.headers["Idempotency-Key"] for request in calls}) == 1
    assert len({request.content for request in calls}) == 1
    assert calls[0].headers["Idempotency-Key"].startswith("mdwb-resume-v1-")
    assert watched == ["retained-job"]
    third = runner.invoke(mdwb_cli.cli, arguments)
    assert third.exit_code == 0 and "already marked complete" in third.output
    assert len(calls) == 4 and watched == ["retained-job"]
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("terminal", ["FAILED", "CANCELLED"])
def test_fetch_resume_recovers_terminal_failure_until_explicit_new_key(
    admission_http,
    monkeypatch,
    tmp_path,
    terminal,
):
    calls = []
    admissions = {}

    def serve(request):
        calls.append(request)
        key = request.headers["Idempotency-Key"]
        job_id = admissions.setdefault(key, f"job-{len(admissions) + 1}")
        return httpx.Response(202, json={"id": job_id, "state": terminal})

    admission_http(serve)
    watched = []

    def watch(job_id, *args, on_terminal=None, **kwargs):
        watched.append(job_id)
        assert on_terminal is not None
        on_terminal(terminal, {"id": job_id, "state": terminal})

    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", watch)
    arguments = ["fetch", "https://example.org", "--resume", "--resume-root", str(tmp_path)]
    for extra in ([], [], ["--idempotency-key", "intentional-new-capture"]):
        result = runner.invoke(mdwb_cli.cli, [*arguments, *extra])
        assert result.exit_code == 1, (result.output, result.exception)
        assert f"Capture {terminal.lower()}" in result.stderr
    assert len(calls) == 3 and len(admissions) == 2
    assert watched == ["job-1", "job-1", "job-2"]
    assert not (
        tmp_path / "done_flags" / f"done_{mdwb_cli._resume_hash('https://example.org')}.flag"
    ).exists()


@pytest.mark.parametrize(
    "change", ["url", "profile", "ocr", "cache", "semantic", "limit", "root", "api"]
)
def test_fetch_resume_partitions_changed_effective_request_or_workspace(
    admission_http,
    monkeypatch,
    tmp_path,
    change,
):
    keys = []

    def serve(request):
        keys.append(request.headers["Idempotency-Key"])
        return httpx.Response(202, json={"id": "job", "state": "QUEUED"})

    admission_http(serve)
    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", lambda *args, **kwargs: None)
    first = ["fetch", "https://example.org", "--resume", "--resume-root", str(tmp_path / "one")]
    second = list(first)
    if change == "url":
        second[1] = "https://example.org/other"
    elif change == "root":
        second[-1] = str(tmp_path / "two")
    else:
        second.extend(
            {
                "profile": ["--profile", "research"],
                "ocr": ["--ocr-policy", "luna"],
                "cache": ["--no-cache"],
                "semantic": ["--semantic-post"],
                "limit": ["--semantic-post-max-chars", "12345"],
                "api": ["--api-base", "https://api.example/another-service"],
            }[change]
        )
    for arguments in (first, second):
        result = runner.invoke(mdwb_cli.cli, arguments)
        assert result.exit_code == 0, (result.output, result.exception)
    assert len(keys) == 2 and keys[0] != keys[1]


def test_resume_binds_the_effective_subscription_set(admission_http, monkeypatch, tmp_path):
    keys = []

    def serve(request):
        keys.append(request.headers["Idempotency-Key"])
        return httpx.Response(202, json={"id": "job", "state": "QUEUED"})

    admission_http(serve)
    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", lambda *args, **kwargs: None)
    base = ["fetch", "https://example.org", "--resume", "--resume-root", str(tmp_path)]
    first = ["--webhook-url", "https://hooks.example/notify?token=private"]
    second = ["--webhook-url", "https://hooks.example/notify2"]
    for options in (
        first + second,
        second + first + first + ["--webhook-event", "FAILED", "--webhook-event", "DONE"],
        first,
        first + ["--webhook-event", "QUEUED"],
        [],
    ):
        result = runner.invoke(mdwb_cli.cli, [*base, *options])
        assert result.exit_code == 0 and "private" not in result.output
    assert keys[0] == keys[1] and len(set(keys)) == 4


def test_fetch_resume_normalizes_api_identity_without_credentials(
    admission_http, monkeypatch, tmp_path
):
    keys = []

    def serve(request):
        keys.append(request.headers["Idempotency-Key"])
        return httpx.Response(202, json={"id": "job", "state": "QUEUED"})

    admission_http(serve)
    monkeypatch.setattr(mdwb_cli, "_watch_events_with_fallback", lambda *args, **kwargs: None)
    for endpoint in (
        "https://alice:old-secret@API.example:443/v1/?token=old-secret#first",
        "https://bob:new-secret@api.example/v1?token=new-secret#second",
    ):
        result = runner.invoke(
            mdwb_cli.cli,
            [
                "fetch",
                "https://example.org",
                "--resume",
                "--resume-root",
                str(tmp_path),
                "--api-base",
                endpoint,
            ],
        )
        assert result.exit_code == 0, (result.output, result.exception)
        assert "old-secret" not in result.output and "new-secret" not in result.output
    assert len(keys) == 2 and keys[0] == keys[1]
