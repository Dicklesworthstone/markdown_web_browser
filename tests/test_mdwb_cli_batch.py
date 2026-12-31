"""Batch, rerun and retry must report capture completion, not just admission."""

from collections import Counter
import json
from pathlib import Path
import shlex
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from scripts import mdwb_cli


@pytest.fixture
def install_http(monkeypatch):
    settings = mdwb_cli.APISettings(
        base_url="https://api.example",
        api_key=None,
        warning_log_path=Path("warnings"),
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
        "id": job_id,
        "state": state,
        "url": f"https://example.org/{job_id}",
        "error": f"Capture {state.lower()}" if state in {"FAILED", "CANCELLED"} else None,
    }


def _admission(items, *, state=None, batch_id="batch-1", cancel_requested=False):
    slots = []
    for index, item in enumerate(items):
        status = "failed" if item.get("error") else "admitted" if item.get("job_id") else "pending"
        slots.append(
            {
                "index": index,
                "admission_status": status,
                "job_id": None,
                "state": "QUEUED" if status == "admitted" else None,
                "cache_hit": False,
                "error": None,
                **item,
            }
        )
    counts = {
        "pending": sum(item["admission_status"] == "pending" for item in slots),
        "admitted": sum(item["admission_status"] == "admitted" for item in slots),
        "completed": sum(
            item["admission_status"] == "admitted" and item["state"] == "DONE" for item in slots
        ),
        "failed": sum(
            item["admission_status"] in {"failed", "unavailable"} or item["state"] == "FAILED"
            for item in slots
        ),
        "cancelled": sum(
            item["admission_status"] == "cancelled" or item["state"] == "CANCELLED"
            for item in slots
        ),
        "unavailable": sum(item["admission_status"] == "unavailable" for item in slots),
    }
    active = sum(
        item["admission_status"] == "admitted"
        and item["state"] not in {"DONE", "FAILED", "CANCELLED"}
        for item in slots
    )
    counts["active"] = active
    if state is None:
        state = (
            "running"
            if counts["pending"] or active
            else "cancelled"
            if cancel_requested
            else "failed"
            if counts["failed"] or counts["cancelled"] or counts["unavailable"]
            else "completed"
        )
    return {
        "batch_id": batch_id,
        "state": state,
        "submitted": len(slots),
        "cache_hits": sum(bool(item["cache_hit"]) for item in slots),
        "queued": sum(
            item["admission_status"] == "admitted" and not item["cache_hit"] for item in slots
        ),
        "cancel_requested": cancel_requested,
        "created_at": "2026-12-08T14:00:00+00:00",
        **counts,
        "items": slots,
    }


@pytest.mark.parametrize("terminal", ["DONE", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("json_output", [False, True])
def test_batch_waits_for_every_terminal_outcome(install_http, terminal, json_output):
    items = [
        {
            "url": "https://example.org/cached",
            "job_id": "cached",
            "state": "DONE",
            "cache_hit": True,
        },
        {
            "url": "https://example.org/fresh",
            "job_id": "fresh",
            "state": "QUEUED",
            "cache_hit": False,
        },
    ]
    admission = _admission(items)
    pending = ["OCR_WAITING", terminal]
    calls = []

    def serve(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            assert request.url.path == "/jobs/batch"
            assert request.headers["Idempotency-Key"]
            assert json.loads(request.content) == {
                "urls": [item["url"] for item in items],
                "reuse_cache": True,
                "profile_id": "research",
                "ocr_policy": "focr",
                "tags": ["dataset", "review"],
                "priority": "critical",
            }
            return httpx.Response(202, json=admission)
        assert request.url.path == "/batches/batch-1", (
            "Watch the parent, including not-yet-admitted slots"
        )
        return httpx.Response(
            200, json=_admission([items[0], {**items[1], "state": pending.pop(0)}])
        )

    clients, options, sleeps = install_http(serve)
    arguments = [
        "batch",
        "--url",
        items[0]["url"],
        "--url",
        items[1]["url"],
        "--watch",
        "--no-http2",
        "--profile",
        "research",
        "--ocr-policy",
        "focr",
        "--tag",
        "dataset",
        "--tag",
        "review",
        "--priority",
        "critical",
    ]
    if json_output:
        arguments.append("--json")
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == (0 if terminal == "DONE" else 1), result.output
    assert calls == [
        ("POST", "/jobs/batch"),
        ("GET", "/batches/batch-1"),
        ("GET", "/batches/batch-1"),
    ]
    assert sleeps == [1.0] and all(client.is_closed for client in clients)
    assert [option["http2"] for option in options] == [False]
    if json_output:
        # Parsing all stdout rejects admission JSON followed by progress or extra JSON.
        output = json.loads(result.stdout)
        assert f"Idempotency key: {output['idempotency_key']}" in result.stderr
        assert output["batch_id"] == "batch-1"
        assert output["state"] == ("completed" if terminal == "DONE" else "failed")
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
        *[
            {"url": f"https://example.org/{jid}", "job_id": jid, "state": "QUEUED"}
            for jid in ("failed", "cancelled", "slow")
        ],
    ]
    pending = ["CAPTURING", "DONE"]

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json=_admission(items))
        assert request.url.path == "/batches/batch-1"
        return httpx.Response(
            200,
            json=_admission(
                [
                    items[0],
                    {**items[1], "state": "FAILED"},
                    {**items[2], "state": "CANCELLED"},
                    {**items[3], "state": pending.pop(0)},
                ]
            ),
        )

    clients, _, _ = install_http(serve)
    args = ["batch", "--json"]
    for item in items:
        args.extend(["--url", item["url"]])
    result = CliRunner().invoke(mdwb_cli.cli, args)
    assert result.exit_code == 1, result.output
    completion = json.loads(result.stdout)["completion"]
    assert {key: value for key, value in completion.items() if key != "items"} == {
        "ok": False,
        "total": 4,
        "done": 1,
        "failed": 2,
        "cancelled": 1,
        "unavailable": 0,
        "pending": 0,
    }
    assert completion["items"][0]["error"] == "Queue capacity exhausted"
    assert [item["state"] for item in completion["items"]] == [None, "FAILED", "CANCELLED", "DONE"]
    assert not pending
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("command", [["rerun", "original"], ["jobs", "retry", "original"]])
@pytest.mark.parametrize("terminal", ["DONE", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("json_output", [False, True])
def test_rerun_and_retry_report_final_outcome(install_http, command, terminal, json_output):
    admission = {
        "original_job_id": "original",
        "new_job_id": "replacement",
        "url": "https://example.org/replacement",
        "reuse_cache": False,
    }
    states = ["QUEUED", terminal]

    def serve(request):
        if request.method == "POST":
            suffix = "rerun" if command[0] == "rerun" else "replay"
            assert request.url.path == f"/jobs/original/{suffix}"
            if suffix == "rerun":
                assert request.url.params["priority"] == "normal"
            else:
                assert json.loads(request.content)["priority"] == "normal"
            return httpx.Response(202, json=admission)
        assert request.url.path == "/jobs/replacement"
        return httpx.Response(200, json=_snapshot("replacement", states.pop(0)))

    clients, _, _ = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli, command + ["--priority", "normal"] + (["--json"] if json_output else [])
    )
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


@pytest.mark.parametrize(
    "command",
    [
        ["batch", "--url", "https://example.org/one"],
        ["rerun", "original"],
        ["jobs", "retry", "original"],
    ],
)
def test_no_watch_preserves_admission_json_without_polling(install_http, command):
    admission = (
        _admission([{"url": "https://example.org/one", "error": "Admission rejected"}])
        if command[0] == "batch"
        else {
            "original_job_id": "original",
            "new_job_id": "replacement",
            "url": "https://example.org/replacement",
            "reuse_cache": False,
        }
    )

    def serve(request):
        assert request.method == "POST", "--no-watch must not poll"
        return httpx.Response(202, json=admission)

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, command + ["--no-watch", "--json"])
    assert result.exit_code == (1 if command[0] == "batch" else 0), result.output
    output = json.loads(result.stdout)
    if command[0] == "batch":
        assert {key: output[key] for key in admission} == admission
        assert output["idempotency_key"] and output["next_actions"]
        assert "completion" not in output
        assert "Idempotency key:" in result.stderr
    else:
        assert output == admission and result.stderr == ""
    assert len(clients) == 1 and clients[0].is_closed and not sleeps


@pytest.mark.parametrize("failure", [401, 403, 404, 410, 422, 408, 429, 503, "transport"])
def test_unavailable_batch_has_bounded_polls_and_retains_last_known_receipt(install_http, failure):
    items = [
        {"url": f"https://example.org/{jid}", "job_id": jid, "state": state}
        for jid, state in (("bad", "QUEUED"), ("good", "DONE"))
    ]
    polls = Counter()

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json=_admission(items))
        assert request.url.path == "/batches/batch-1"
        polls[request.url.path] += 1
        if failure == "transport":
            raise httpx.ConnectError("test connection failed", request=request)
        return httpx.Response(failure, json={"detail": "Status unavailable"})

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "--url",
            items[0]["url"],
            "--url",
            items[1]["url"],
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    completion = output["completion"]
    assert completion["done"] == 1 and not completion["ok"]
    assert output["batch_id"] == "batch-1" and output["idempotency_key"]
    assert output["items"][0]["state"] == "QUEUED", (
        "Observation failure must not fabricate a capture failure"
    )
    assert shlex.split(output["next_actions"][0])[:4] == ["mdwb", "batches", "show", "batch-1"]
    attempts = 3 if failure in {408, 429, 503, "transport"} else 1
    assert polls == {"/batches/batch-1": attempts}
    assert len(sleeps) == attempts - 1
    if failure != "transport":
        assert output["error"]["http_status"] == failure
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("failure", [429, 503, "transport"])
def test_successful_status_resets_transient_error_budget(install_http, failure):
    responses = [failure, failure, "OCR_WAITING", failure, failure, "DONE"]

    def serve(request):
        if request.method == "POST":
            return httpx.Response(
                202, json=_admission([{"url": "https://example.org/one", "job_id": "one"}])
            )
        assert request.url.path == "/batches/batch-1"
        response = responses.pop(0)
        if response == "transport":
            raise httpx.ReadTimeout("test timeout", request=request)
        if isinstance(response, int):
            return httpx.Response(response, json={"detail": "Try again"})
        return httpx.Response(
            200,
            json=_admission(
                [
                    {
                        "url": "https://example.org/one",
                        "job_id": "one",
                        "state": response,
                    }
                ]
            ),
        )

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli, ["batch", "--url", "https://example.org/one", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["completion"]["done"] == 1
    assert not responses and len(sleeps) == 5
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize(
    "payload", [[], {}, {"state": "unknown"}, {"state": "DONE", "id": "wrong"}, "invalid-json"]
)
def test_malformed_status_is_unavailable_instead_of_hanging(install_http, payload):
    polls = []

    def serve(request):
        if request.method == "POST":
            return httpx.Response(
                202,
                json={
                    "original_job_id": "original",
                    "new_job_id": "replacement",
                    "url": "https://example.org/one",
                },
            )
        polls.append(request.url.path)
        return (
            httpx.Response(200, text="not JSON")
            if payload == "invalid-json"
            else httpx.Response(200, json=payload)
        )

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["jobs", "retry", "original", "--json"])
    assert result.exit_code == 1, result.output
    completion = json.loads(result.stdout)["completion"]
    assert completion["unavailable"] == 1 and not completion["ok"]
    assert "Invalid job status response" in completion["items"][0]["error"]
    assert polls == ["/jobs/replacement"] and not sleeps
    assert all(client.is_closed for client in clients)


def test_duplicate_urls_keep_ordered_slots_and_poll_only_the_parent(install_http):
    url = "https://example.org/repeated"
    items = [{"url": url, "job_id": jid} for jid in ("first", "second")]
    polls = []

    def serve(request):
        if request.method == "POST":
            return httpx.Response(202, json=_admission(items))
        polls.append(request.url.path)
        return httpx.Response(200, json=_admission([{**item, "state": "DONE"} for item in items]))

    install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "--url",
            url,
            "--url",
            url,
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    completion = json.loads(result.stdout)["completion"]
    assert completion["total"] == completion["done"] == 2
    assert [item["url"] for item in completion["items"]] == [item["url"] for item in items]
    assert [item["job_id"] for item in completion["items"]] == ["first", "second"]
    assert polls == ["/batches/batch-1"]


@pytest.mark.parametrize(
    "admission",
    [
        _admission([{"url": "https://example.org/one", "error": "Admission rejected"}]),
        _admission(
            [
                {
                    "url": "https://example.org/one",
                    "job_id": None,
                    "admission_status": "admitted",
                    "state": "DONE",
                }
            ]
        ),
        _admission([]),
    ],
)
def test_watch_without_admitted_jobs_cannot_claim_success(install_http, admission):
    def serve(request):
        assert request.method == "POST"
        return httpx.Response(202, json=admission)

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli, ["batch", "--url", "https://example.org/one", "--json"]
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    if "completion" in output:
        assert not output["completion"]["ok"] and output["completion"]["done"] == 0
        assert output["completion"]["failed"] == 1
    else:
        assert output["error"]["code"] == "admission_uncertain" and output["idempotency_key"]
    assert len(clients) == 1 and clients[0].is_closed and not sleeps


def test_wait_includes_slots_that_are_not_admitted_until_later(install_http):
    first = {"url": "https://example.org/first", "job_id": "first", "state": "DONE"}
    second = {
        "url": "https://example.org/second",
        "job_id": "reserved-second",
        "admission_status": "pending",
        "state": None,
    }
    responses = [
        _admission([first, second]),
        _admission([first, {**second, "admission_status": "admitted", "state": "OCR_WAITING"}]),
        _admission([first, {**second, "admission_status": "admitted", "state": "DONE"}]),
    ]
    calls = []

    def serve(request):
        calls.append((request.method, request.url.path))
        assert request.url.path in {"/jobs/batch", "/batches/batch-1"}
        return httpx.Response(202 if request.method == "POST" else 200, json=responses.pop(0))

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "--url",
            first["url"],
            "--url",
            second["url"],
            "--wait",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["state"] == "completed" and output["completion"]["done"] == 2
    assert calls == [
        ("POST", "/jobs/batch"),
        ("GET", "/batches/batch-1"),
        ("GET", "/batches/batch-1"),
    ]
    assert sleeps == [1.0] and all(client.is_closed for client in clients)


@pytest.mark.parametrize("explicit", [False, True])
def test_batch_transport_retry_preserves_key_body_and_emits_key_before_network(
    install_http, monkeypatch, explicit
):
    calls = []
    emitted = []
    original_echo = mdwb_cli.typer.echo

    def echo(message=None, **kwargs):
        emitted.append((message, kwargs.get("err", False)))
        return original_echo(message, **kwargs)

    monkeypatch.setattr(mdwb_cli.typer, "echo", echo)

    def serve(request):
        assert emitted and emitted[0] == (
            f"Idempotency key: {request.headers['Idempotency-Key']}",
            True,
        )
        calls.append(request)
        if len(calls) < 3:
            raise httpx.ReadTimeout("Response lost after durable admission", request=request)
        return httpx.Response(
            202,
            json=_admission([{"url": "https://example.org/one", "job_id": "one", "state": "DONE"}]),
        )

    clients, _, sleeps = install_http(serve)
    arguments = ["batch", "--url", "https://example.org/one", "--json", "--no-wait"]
    if explicit:
        arguments += ["--idempotency-key", "same-operation"]
    result = CliRunner().invoke(mdwb_cli.cli, arguments)
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    keys = {request.headers["Idempotency-Key"] for request in calls}
    assert keys == {output["idempotency_key"]}
    if explicit:
        assert keys == {"same-operation"}
    assert len({request.content for request in calls}) == 1
    assert sleeps == [0.25, 0.5] and all(client.is_closed for client in clients)


def test_lost_batch_receipt_emits_an_exact_recovery_command_without_credentials(
    install_http, monkeypatch
):
    settings = mdwb_cli.APISettings(
        base_url="https://name:secret@api.example/prefix?token=hidden#fragment",
        api_key="private-key",
        warning_log_path=Path("warnings"),
    )
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda *args: settings)
    calls = []

    def serve(request):
        calls.append(request)
        assert request.url.path == "/prefix/jobs/batch"
        raise httpx.ReadError("Do not expose private-key or secret", request=request)

    clients, _, sleeps = install_http(serve)
    urls = ["https://example.org/one?x=1&y=2", "https://example.org/two"]
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "-",
            "--profile",
            "research",
            "--ocr-policy",
            "focr",
            "--tag",
            "two words",
            "--priority",
            "low",
            "--no-cache",
            "--no-watch",
            "--poll-interval",
            "2",
            "--no-http2",
            "--json",
        ],
        input="\n".join(urls),
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["error"]["code"] == "admission_uncertain"
    assert {request.headers["Idempotency-Key"] for request in calls} == {output["idempotency_key"]}
    recovery = shlex.split(output["next_actions"][0])
    assert recovery[:2] == ["mdwb", "batch"]
    assert f"--idempotency-key={output['idempotency_key']}" in recovery
    assert [
        argument.removeprefix("--url=") for argument in recovery if argument.startswith("--url=")
    ] == urls
    assert recovery[recovery.index("--api-base") + 1] == "https://api.example/prefix"
    assert "--profile=research" in recovery
    assert "--ocr-policy=focr" in recovery
    assert "--priority=low" in recovery
    assert json.loads(calls[0].content)["priority"] == "low"
    assert "--tag=two words" in recovery
    assert {"--no-cache", "--no-watch", "--no-http2", "--json"}.issubset(recovery)
    assert all(
        secret not in result.output for secret in ("private-key", "secret", "hidden", "fragment")
    )
    assert sleeps == [0.25, 0.5] and all(client.is_closed for client in clients)


@pytest.mark.parametrize("key", ["", "has space", "x" * 201, "nonascii-é"])
def test_invalid_batch_key_is_rejected_without_creating_a_client(install_http, key):
    def serve(request):
        raise AssertionError("Invalid operation key reached the API")

    clients, _, _ = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "--url",
            "https://example.org/one",
            "--idempotency-key",
            key,
        ],
    )
    assert result.exit_code == 2 and not clients


@pytest.mark.parametrize("status_code", [409, 410, 503])
def test_batch_http_refusals_are_not_retried_and_keep_the_key(install_http, status_code):
    calls = []

    def serve(request):
        calls.append(request)
        return httpx.Response(
            status_code,
            json={"detail": {"code": "batch-refused", "message": "Inspect the prior operation"}},
        )

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "--url",
            "https://example.org/one",
            "--idempotency-key",
            "operation",
            "--json",
        ],
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert (
        output["idempotency_key"] == "operation" and output["error"]["http_status"] == status_code
    )
    assert output["error"]["code"] == "batch-refused"
    assert len(calls) == 1 and not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize(
    "mutation",
    [
        "wrong_parent",
        "missing_parent",
        "wrong_url",
        "wrong_index",
        "false_completion",
        "string_count",
        "changed_job_id",
    ],
)
def test_malformed_durable_receipts_never_turn_into_child_watches(install_http, mutation):
    first = _admission([{"url": "https://example.org/one", "job_id": "one"}])
    invalid = _admission([{"url": "https://example.org/one", "job_id": "one", "state": "DONE"}])
    if mutation == "wrong_parent":
        invalid["batch_id"] = "different-parent"
    elif mutation == "missing_parent":
        invalid["batch_id"] = None
    elif mutation == "wrong_url":
        invalid["items"][0]["url"] = "https://example.org/other"
    elif mutation == "wrong_index":
        invalid["items"][0]["index"] = 1
    elif mutation == "false_completion":
        invalid["items"][0]["state"] = "CAPTURING"
    elif mutation == "changed_job_id":
        invalid["items"][0]["job_id"] = "different-reserved-capture"
    else:
        invalid["completed"] = "1"
    calls = []

    def serve(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(
            202 if request.method == "POST" else 200,
            json=first if request.method == "POST" else invalid,
        )

    clients, _, sleeps = install_http(serve)
    result = CliRunner().invoke(
        mdwb_cli.cli, ["batch", "--url", "https://example.org/one", "--json"]
    )
    assert result.exit_code == 1, result.output
    output = json.loads(result.stdout)
    assert output["batch_id"] == "batch-1" and output["state"] == "running"
    assert output["error"]["code"] == "invalid_response" and not output["completion"]["ok"]
    assert calls == [("POST", "/jobs/batch"), ("GET", "/batches/batch-1")]
    assert not sleeps and all(client.is_closed for client in clients)


@pytest.mark.parametrize("acknowledged", [False, True])
def test_batch_interruption_keeps_recovery_identity_and_does_not_cancel(
    install_http, monkeypatch, acknowledged
):
    calls = []

    def interrupt(seconds):
        raise KeyboardInterrupt

    def serve(request):
        calls.append((request.method, request.url.path))
        if not acknowledged:
            raise KeyboardInterrupt
        assert request.url.path in {"/jobs/batch", "/batches/batch-1"}
        state = "QUEUED" if request.method == "POST" else "CAPTURING"
        return httpx.Response(
            202 if request.method == "POST" else 200,
            json=_admission(
                [
                    {
                        "url": "https://example.org/one",
                        "job_id": "one",
                        "state": state,
                    }
                ]
            ),
        )

    clients, _, _ = install_http(serve)
    monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(sleep=interrupt))
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "--url",
            "https://example.org/one",
            "--idempotency-key",
            "interrupted-batch",
            "--json",
        ],
    )
    assert result.exit_code == 130, result.output
    output = json.loads(result.stdout)
    assert output["idempotency_key"] == "interrupted-batch"
    if acknowledged:
        assert output["batch_id"] == "batch-1" and output["items"][0]["state"] == "CAPTURING"
        assert output["completion"]["interrupted"] and not output["completion"]["ok"]
        assert shlex.split(output["next_actions"][0])[:4] == ["mdwb", "batches", "show", "batch-1"]
    else:
        assert output["error"]["code"] == "admission_uncertain"
        assert shlex.split(output["next_actions"][0])[:2] == ["mdwb", "batch"]
    assert all("cancel" not in path for _, path in calls)
    assert all(client.is_closed for client in clients)


def test_batches_list_and_show_recover_ordered_members_without_resubmission(install_http):
    parent = _admission(
        [
            {"url": "https://example.org/one", "job_id": "one", "state": "DONE"},
            {
                "url": "https://example.org/two",
                "job_id": "two",
                "admission_status": "pending",
                "state": None,
            },
        ]
    )
    calls = []

    def serve(request):
        calls.append((request.method, request.url.path))
        assert request.method == "GET"
        if request.url.path == "/batches":
            assert dict(request.url.params) == {"limit": "2", "offset": "1"}
            return httpx.Response(
                200, json={"items": [parent], "total": 2, "filtered": 1, "limit": 2, "offset": 1}
            )
        assert request.url.path == "/batches/batch-1"
        return httpx.Response(200, json=parent)

    clients, _, sleeps = install_http(serve)
    listing = CliRunner().invoke(
        mdwb_cli.cli, ["batches", "list", "--limit", "2", "--offset", "1", "--json"]
    )
    assert listing.exit_code == 0, listing.output
    assert json.loads(listing.stdout)["items"] == [parent]
    showing = CliRunner().invoke(mdwb_cli.cli, ["batches", "show", "batch-1", "--json"])
    assert showing.exit_code == 0, showing.output
    assert json.loads(showing.stdout) == parent
    assert calls == [("GET", "/batches"), ("GET", "/batches/batch-1")]
    assert not sleeps and all(client.is_closed for client in clients)


def test_cancel_reports_acknowledgement_and_wait_observes_children_stopping(install_http):
    items = [{"url": "https://example.org/one", "job_id": "one", "state": "CAPTURING"}]
    stopping = _admission(items, cancel_requested=True)
    stopped = _admission([{**items[0], "state": "CANCELLED"}], cancel_requested=True)
    responses = [stopping, stopping, stopped]
    calls = []

    def serve(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=responses.pop(0))

    clients, _, _ = install_http(serve)
    cancel = CliRunner().invoke(mdwb_cli.cli, ["batches", "cancel", "batch-1", "--json"])
    assert cancel.exit_code == 0, cancel.output
    acknowledgement = json.loads(cancel.stdout)
    assert acknowledgement["state"] == "running" and acknowledgement["cancel_requested"]
    assert "--wait" in shlex.split(acknowledgement["next_actions"][0])
    wait = CliRunner().invoke(mdwb_cli.cli, ["batches", "show", "batch-1", "--wait", "--json"])
    assert wait.exit_code == 1, wait.output
    assert json.loads(wait.stdout)["state"] == "cancelled"
    assert calls == [
        ("POST", "/batches/batch-1/cancel"),
        ("GET", "/batches/batch-1"),
        ("GET", "/batches/batch-1"),
    ]
    assert not responses and all(client.is_closed for client in clients)


def test_cancel_refuses_unacknowledged_running_parent(install_http):
    def serve(request):
        return httpx.Response(
            200, json=_admission([{"url": "https://example.org/one", "job_id": "one"}])
        )

    install_http(serve)
    result = CliRunner().invoke(mdwb_cli.cli, ["batches", "cancel", "batch-1", "--json"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"]["code"] == "invalid_response"


def test_recovery_command_replays_dash_prefixed_key_and_tags(install_http):
    calls = []

    def serve(request):
        calls.append(request)
        if len(calls) <= 3:
            raise httpx.ReadTimeout("Lost receipt", request=request)
        return httpx.Response(
            202,
            json=_admission(
                [
                    {
                        "url": "https://example.org/one",
                        "job_id": "one",
                        "state": "DONE",
                    }
                ]
            ),
        )

    clients, _, _ = install_http(serve)
    first = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "batch",
            "--url",
            "https://example.org/one",
            "--idempotency-key=--opaque-key",
            "--tag=--important",
            "--json",
            "--no-wait",
        ],
    )
    assert first.exit_code == 1, first.output
    recovery = shlex.split(json.loads(first.stdout)["next_actions"][0])
    second = CliRunner().invoke(mdwb_cli.cli, recovery[1:])
    assert second.exit_code == 0, second.output
    assert {request.headers["Idempotency-Key"] for request in calls} == {"--opaque-key"}
    assert len({request.content for request in calls}) == 1
    assert all(client.is_closed for client in clients)
