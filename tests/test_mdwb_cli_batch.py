"""Batch, rerun and retry must report capture completion, not just admission."""

from collections import Counter
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from scripts import mdwb_cli


@pytest.fixture
def install_http(monkeypatch):
    settings = mdwb_cli.APISettings(
        base_url="https://api.example", api_key=None, warning_log_path=Path("warnings"),
    )
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda *args: settings)

    def install(handler):
        clients = []
        options = []
        sleeps = []

        def client_factory(settings, **kwargs):
            client = httpx.Client(transport=httpx.MockTransport(handler))
            clients.append(client)
            options.append(kwargs)
            return client

        def sleep(seconds):
            sleeps.append(seconds)
            # Fail a regression instead of hanging if an error is swallowed forever.
            assert len(sleeps) < 12, "The CLI never finished watching its jobs"

        monkeypatch.setattr(mdwb_cli, "_client", client_factory)
        monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(sleep=sleep))
        return clients, options, sleeps

    return install


def _snapshot(job_id, state):
    return {
        "id": job_id, "state": state, "url": f"https://example.org/{job_id}",
        "error": f"Capture {state.lower()}" if state in {"FAILED", "CANCELLED"} else None,
    }


def _admission(items):
    return {
        "submitted": len(items), "cache_hits": sum(bool(item.get("cache_hit")) for item in items),
        "queued": sum(bool(item.get("job_id")) and not item.get("cache_hit", False) for item in items),
        "failed": sum(bool(item.get("error")) for item in items), "items": items,
    }


@pytest.mark.parametrize("terminal", ["DONE", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("json_output", [False, True])
def test_batch_waits_for_every_terminal_outcome(install_http, terminal, json_output):
    items = [
        {"url": "https://example.org/cached", "job_id": "cached", "state": "DONE", "cache_hit": True},
        {"url": "https://example.org/fresh", "job_id": "fresh", "state": "QUEUED", "cache_hit": False},
    ]
    admission = _admission(items)
    pending = {"cached": ["DONE"], "fresh": ["OCR_WAITING", terminal]}
    calls = []

    def serve(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            assert request.url.path == "/jobs/batch"
            assert json.loads(request.content) == {
                "urls": [item["url"] for item in items], "reuse_cache": True,
                "profile_id": "research", "ocr_policy": "focr", "tags": ["dataset", "review"],
            }
            return httpx.Response(202, json=admission)
        job_id = request.url.path.rsplit("/", 1)[1]
        assert pending[job_id], "A completed child was polled again"
        return httpx.Response(200, json=_snapshot(job_id, pending[job_id].pop(0)))

    clients, options, sleeps = install_http(serve)
    arguments = [
        "batch", "--url", items[0]["url"], "--url", items[1]["url"], "--watch", "--no-http2",
        "--profile", "research", "--ocr-policy", "focr", "--tag", "dataset", "--tag", "review",
    ]
    if json_output:
        arguments.append("--json")
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == (0 if terminal == "DONE" else 1), result.output
    assert calls == [
        ("POST", "/jobs/batch"), ("GET", "/jobs/cached"),
        ("GET", "/jobs/fresh"), ("GET", "/jobs/fresh"),
    ]
    assert sleeps == [1.0] and all(client.is_closed for client in clients)
    assert [option["http2"] for option in options] == [False, False]
    if json_output:
        # Parsing all stdout rejects admission JSON followed by progress or extra JSON.
        output = json.loads(result.stdout)
        assert result.stderr == ""
        assert {key: value for key, value in output.items() if key != "completion"} == admission
        completion = output["completion"]
        assert completion["ok"] is (terminal == "DONE")
        assert completion["total"] == 2
        assert completion["done"] == (2 if terminal == "DONE" else 1)
        assert completion["failed"] == int(terminal == "FAILED")
        assert completion["cancelled"] == int(terminal == "CANCELLED")
        assert completion["unavailable"] == 0
        assert [item["state"] for item in completion["items"]] == ["DONE", terminal]
        assert completion["items"][0]["cache_hit"] is True
    else:
        assert "Batch submitted" in result.stdout and "Completion:" in result.stdout
        assert terminal.lower() in result.stdout


def test_batch_keeps_admission_errors_and_finishes_siblings_after_failure(install_http):
    items = [
        {"url": "https://example.org/rejected", "error": "Queue capacity exhausted"},
        *[{"url": f"https://example.org/{jid}", "job_id": jid, "state": "QUEUED"}
          for jid in ("failed", "cancelled", "slow")],
    ]
    pending = {"failed": ["FAILED"], "cancelled": ["CANCELLED"], "slow": ["CAPTURING", "DONE"]}

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json=_admission(items))
        job_id = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json=_snapshot(job_id, pending[job_id].pop(0)))

    clients, _, _ = install_http(serve)
    args = ["batch", "--json"]
    for item in items:
        args.extend(["--url", item["url"]])
    result = CliRunner().invoke(mdwb_cli.cli, args)
    assert result.exit_code == 1, result.output
    completion = json.loads(result.stdout)["completion"]
    assert {key: value for key, value in completion.items() if key != "items"} == {
        "ok": False, "total": 4, "done": 1, "failed": 2, "cancelled": 1, "unavailable": 0,
    }
    assert completion["items"][0]["error"] == "Queue capacity exhausted"
    assert [item["state"] for item in completion["items"]] == ["FAILED", "FAILED", "CANCELLED", "DONE"]
    assert all(not states for states in pending.values())
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("command", [["rerun", "original"], ["jobs", "retry", "original"]])
@pytest.mark.parametrize("terminal", ["DONE", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("json_output", [False, True])
def test_rerun_and_retry_report_final_outcome(install_http, command, terminal, json_output):
    admission = {
        "original_job_id": "original", "new_job_id": "replacement",
        "url": "https://example.org/replacement", "reuse_cache": False,
    }
    states = ["QUEUED", terminal]

    def serve(request):
        if request.method == "POST":
            suffix = "rerun" if command[0] == "rerun" else "replay"
            assert request.url.path == f"/jobs/original/{suffix}"
            return httpx.Response(202, json=admission)
        assert request.url.path == "/jobs/replacement"
        return httpx.Response(200, json=_snapshot("replacement", states.pop(0)))

    clients, _, _ = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, command + (["--json"] if json_output else []))
    assert result.exit_code == (0 if terminal == "DONE" else 1), result.output
    assert not states and all(client.is_closed for client in clients)
    if json_output:
        output = json.loads(result.stdout)
        assert result.stderr == ""
        assert {key: value for key, value in output.items() if key != "completion"} == admission
        assert output["completion"]["ok"] is (terminal == "DONE")
        assert output["completion"]["items"][0]["job_id"] == "replacement"
        assert output["completion"]["items"][0]["state"] == terminal
    else:
        assert "submitted" in result.stdout and terminal.lower() in result.stdout


@pytest.mark.parametrize("command", [
    ["batch", "--url", "https://example.org/one"], ["rerun", "original"],
    ["jobs", "retry", "original"],
])
def test_no_watch_preserves_admission_json_without_polling(install_http, command):
    admission = (_admission([{"url": "https://example.org/one", "error": "Admission rejected"}])
                 if command[0] == "batch" else {
                     "original_job_id": "original", "new_job_id": "replacement",
                     "url": "https://example.org/replacement", "reuse_cache": False,
                 })

    def serve(request):
        assert request.method == "POST", "--no-watch must not poll"
        return httpx.Response(202, json=admission)

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, command + ["--no-watch", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == admission and result.stderr == ""
    assert len(clients) == 1 and clients[0].is_closed and not sleeps


@pytest.mark.parametrize("failure", [401, 403, 404, 410, 422, 408, 429, 503, "transport"])
def test_unavailable_job_has_bounded_polls_and_nonzero_machine_result(install_http, failure):
    items = [{"url": f"https://example.org/{jid}", "job_id": jid} for jid in ("bad", "good")]
    polls = Counter()

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json=_admission(items))
        job_id = request.url.path.rsplit("/", 1)[1]
        polls[job_id] += 1
        if job_id == "good":
            return httpx.Response(200, json=_snapshot(job_id, "DONE"))
        if failure == "transport":
            raise httpx.ConnectError("test connection failed", request=request)
        return httpx.Response(failure, json={"detail": "Status unavailable"})

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, [
        "batch", "--url", items[0]["url"], "--url", items[1]["url"], "--json",
    ])
    assert result.exit_code == 1, result.output
    completion = json.loads(result.stdout)["completion"]
    assert completion["done"] == 1 and completion["unavailable"] == 1 and not completion["ok"]
    bad = completion["items"][0]
    assert bad["state"] == "UNAVAILABLE" and bad["error"]
    attempts = 3 if failure in {408, 429, 503, "transport"} else 1
    assert polls == {"bad": attempts, "good": 1}
    assert len(sleeps) == attempts - 1
    if failure != "transport":
        assert bad["http_status"] == failure
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("failure", [429, 503, "transport"])
def test_successful_status_resets_transient_error_budget(install_http, failure):
    responses = [failure, failure, "OCR_WAITING", failure, failure, "DONE"]

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json=_admission([{"url": "https://example.org/one", "job_id": "one"}]))
        response = responses.pop(0)
        if response == "transport":
            raise httpx.ReadTimeout("test timeout", request=request)
        if isinstance(response, int):
            return httpx.Response(response, json={"detail": "Try again"})
        return httpx.Response(200, json=_snapshot("one", response))

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["batch", "--url", "https://example.org/one", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["completion"]["done"] == 1
    assert not responses and len(sleeps) == 5
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("payload", [[], {}, {"state": "unknown"}, {"state": "DONE", "id": "wrong"}, "invalid-json"])
def test_malformed_status_is_unavailable_instead_of_hanging(install_http, payload):
    polls = []

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json={
                "original_job_id": "original", "new_job_id": "replacement", "url": "https://example.org/one",
            })
        polls.append(request.url.path)
        return (httpx.Response(200, text="not JSON") if payload == "invalid-json"
                else httpx.Response(200, json=payload))

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["jobs", "retry", "original", "--json"])
    assert result.exit_code == 1, result.output
    completion = json.loads(result.stdout)["completion"]
    assert completion["unavailable"] == 1 and not completion["ok"]
    assert "Invalid job status response" in completion["items"][0]["error"]
    assert polls == ["/jobs/replacement"] and not sleeps
    assert all(client.is_closed for client in clients)


def test_duplicate_job_ids_poll_once_and_keep_each_submitted_url(install_http):
    url = "https://example.org/repeated"
    items = [{"url": url, "job_id": "same", "cache_hit": True}] * 2
    polls = []

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json=_admission(items))
        polls.append(request.url.path)
        return httpx.Response(200, json={"id": "same", "state": "DONE"})

    install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, [
        "batch", "--url", url, "--url", url, "--json",
    ])
    assert result.exit_code == 0, result.output
    completion = json.loads(result.stdout)["completion"]
    assert completion["total"] == completion["done"] == 2
    assert [item["url"] for item in completion["items"]] == [item["url"] for item in items]
    assert polls == ["/jobs/same"]


@pytest.mark.parametrize("admission", [
    _admission([{"url": "https://example.org/one", "error": "Admission rejected"}]),
    _admission([{"url": "https://example.org/one", "job_id": None}]),
    _admission([]),
])
def test_watch_without_admitted_jobs_cannot_claim_success(install_http, admission):
    def serve(request):
        assert request.method == "POST"
        return httpx.Response(202, json=admission)

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["batch", "--url", "https://example.org/one", "--json"])
    assert result.exit_code == 1, result.output
    completion = json.loads(result.stdout)["completion"]
    assert not completion["ok"] and completion["done"] == 0
    assert completion["failed"] + completion["unavailable"] == 1
    assert len(clients) == 1 and clients[0].is_closed and not sleeps
