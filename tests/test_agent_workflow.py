"""Canonical CLI contract checks with controlled HTTP, not live OCR/provider evidence."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
import shlex
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from app.schemas import (
    AgentEnvelope,
    EmbeddingRebuildRequest,
    JobCreateRequest,
    JobSearchRequest,
    SourceIndexRebuildRequest,
)
from scripts import mdwb_cli


def invoke_agent(monkeypatch, handler, arguments):
    with httpx.Client(
        base_url="https://api.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
        result = CliRunner().invoke(mdwb_cli.cli, ["agent", *arguments])
    # Parsing all stdout rejects progress text before/after the result, and
    # Pydantic validates the same envelope users can generate JSON Schema for.
    AgentEnvelope.model_validate_json(result.stdout)
    assert len(result.stdout.splitlines()) == 1
    return result, json.loads(result.stdout)


def deterministic_clock(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        assert seconds >= 0
        now[0] += seconds

    monkeypatch.setattr(mdwb_cli, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    return now


@pytest.mark.parametrize(
    "outcome",
    [
        {"ok": False, "status": "complete"},
        {"ok": True, "status": "error"},
        {"ok": False, "status": "error"},
        {"ok": True, "status": "partial", "diagnostics": {"error": {"code": "x", "message": "x"}}},
        {"ok": False, "status": "partial", "diagnostics": {"error": {"code": "x", "message": "x"}}},
    ],
)
def test_agent_envelope_rejects_contradictory_outcomes(outcome):
    now = datetime.now(timezone.utc)
    with pytest.raises(ValidationError):
        AgentEnvelope(verb="watch", started_at=now, finished_at=now, elapsed_ms=0, **outcome)


@pytest.mark.parametrize("saved", [False, True])
def test_capture_polls_for_public_markdown_and_reports_observed_provenance(monkeypatch, saved):
    deterministic_clock(monkeypatch)
    markdown = "# Résultats\n\nRevenue grew 12%.\n"
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            submitted = JobCreateRequest.model_validate_json(request.content)
            assert submitted.ocr_policy == "focr"
            assert submitted.profile_id == "research"
            assert submitted.reuse_cache is False
            return httpx.Response(202, json={"id": "job", "state": "QUEUED", "url": submitted.url})
        if request.url.path == "/jobs/job":
            return httpx.Response(
                200,
                json={
                    "id": "job",
                    "state": "DONE",
                    "url": "https://example.org",
                    "cache_hit": saved,
                    "manifest": {
                        "backend_id": "recorded-backend",
                        "environment": {
                            "browser_transport": "cdp",
                            "cft_version": "recorded-build",
                        },
                    },
                },
            )
        assert request.url.path == "/jobs/job/result.md"
        assert request.extensions["timeout"]["read"] > 0
        return httpx.Response(200, text=markdown)

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "capture",
            "https://example.org",
            "--ocr-policy",
            "focr",
            "--profile",
            "research",
            "--no-cache",
            "--poll-interval",
            "0.01",
        ],
    )
    assert result.exit_code == 0, result.output
    assert payload["status"] == "complete" and payload["ok"]
    assert payload["warnings"] == ([mdwb_cli.SAVED_COPY_NOTICE] if saved else [])
    assert payload["data"]["markdown"] == markdown
    assert payload["data"]["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
    assert payload["diagnostics"] == {
        "backend_id": "recorded-backend",
        "browser_transport": "cdp",
        "cft_version": "recorded-build",
    }
    assert requests == [("POST", "/jobs"), ("GET", "/jobs/job"), ("GET", "/jobs/job/result.md")]


@pytest.mark.parametrize(
    ("state", "expected_exit", "code"),
    [("QUEUED", 2, None), ("FAILED", 1, "capture_failed"), ("CANCELLED", 1, "capture_cancelled")],
)
def test_watch_once_distinguishes_pending_failed_and_cancelled(
    monkeypatch, state, expected_exit, code
):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"id": "job", "state": state, "url": "https://example.org"})

    result, payload = invoke_agent(monkeypatch, handler, ["watch", "job", "--once"])
    assert result.exit_code == expected_exit
    assert payload["data"]["job_id"] == "job"
    assert calls == ["/jobs/job"]
    assert payload["next_actions"] == ["mdwb agent watch job"]
    if code:
        assert not payload["ok"] and payload["diagnostics"]["error"]["code"] == code
    else:
        assert payload["status"] == "partial" and payload["ok"] and payload["warnings"]


def test_capture_carries_read_budget_through_watch_and_page_continuations(monkeypatch):
    requested = []
    digest = "a" * 64

    def handler(request):
        requested.append((request.method, request.url.path))
        if request.url.path == "/jobs":
            return httpx.Response(
                202, json={"id": "job", "state": "QUEUED", "url": "https://example.org"}
            )
        if request.url.path == "/jobs/job":
            return httpx.Response(
                200, json={"id": "job", "state": "DONE", "url": "https://example.org"}
            )
        assert request.url.path == "/jobs/job/read" and request.method == "POST"
        assert json.loads(request.content) == {"start_char": 0, "max_chars": 4}
        assert request.extensions["timeout"]["read"] > 0
        return httpx.Response(
            200,
            json={
                "job_id": "job",
                "url": "https://example.org",
                "markdown_sha256": digest,
                "source_chars": 20,
                "start_char": 0,
                "max_chars": 4,
                "spans": [
                    {
                        "quote": "Read",
                        "start_char": 0,
                        "end_char": 4,
                        "source_line": 1,
                        "tile_index": None,
                    }
                ],
                "next_start_char": 4,
                "partial": False,
                "warnings": [],
            },
        )

    result, pending = invoke_agent(
        monkeypatch,
        handler,
        [
            "capture",
            "https://example.org",
            "--no-wait",
            "--read-chars",
            "4",
        ],
    )
    assert result.exit_code == 2
    (watch,) = pending["next_actions"]
    result, complete = invoke_agent(monkeypatch, handler, shlex.split(watch)[2:])
    assert result.exit_code == 0, result.output
    assert complete["data"]["reading_page"]["spans"][0]["quote"] == "Read"
    (read,) = [cmd for cmd in complete["next_actions"] if shlex.split(cmd)[2] == "read"]
    assert shlex.split(read)[3:] == [
        "--markdown-sha256",
        digest,
        "--start-char",
        "4",
        "--max-chars",
        "4",
        "--",
        "job",
    ]
    assert requested == [("POST", "/jobs"), ("GET", "/jobs/job"), ("POST", "/jobs/job/read")]


def test_a_saved_copy_is_fetched_at_once_and_a_running_capture_at_the_interval(monkeypatch):
    """Every answer from the cache took a second longer than the server needed."""
    clock, asked = deterministic_clock(monkeypatch), []

    def handler(request):
        asked.append(clock[0])
        return httpx.Response(
            200, json={"id": "job", "state": "CAPTURING", "url": "https://example.org"}
        )

    invoke_agent(monkeypatch, handler, ["watch", "job", "--timeout", "6"])
    waits = [later - earlier for earlier, later in zip(asked, asked[1:])]
    assert waits == pytest.approx([0.1, 0.2, 0.4, 0.8, 1, 1, 1, 1])


def test_watch_budget_returns_resumable_partial_without_cancelling(monkeypatch):
    clock = deterministic_clock(monkeypatch)
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(
            200,
            json={
                "id": "job",
                "state": "CAPTURING",
                "url": "https://example.org",
            },
        )

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "watch",
            "job",
            "--timeout",
            "0.02",
            "--poll-interval",
            "0.01",
        ],
    )
    assert result.exit_code == 2 and payload["status"] == "partial"
    assert payload["next_actions"] == ["mdwb agent watch job"]
    assert clock[0] == pytest.approx(0.02)
    assert calls == [("GET", "/jobs/job"), ("GET", "/jobs/job")]


def test_watch_read_timeout_preserves_job_and_clean_stdout(monkeypatch):
    deterministic_clock(monkeypatch)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "job",
                    "state": "CAPTURING",
                    "url": "https://example.org",
                },
            )
        raise httpx.ReadTimeout("https://user:private-token@api.example", request=request)

    result, payload = invoke_agent(
        monkeypatch, handler, ["watch", "job", "--poll-interval", "0.01"]
    )
    assert result.exit_code == 2 and payload["ok"]
    assert payload["data"]["job_id"] == "job" and payload["warnings"]
    assert "private-token" not in result.output


@pytest.mark.parametrize(
    "body",
    [
        "[]",
        '{"id": "job", "state": "DONE"}',
        '{"id": "different-job", "state": "DONE", "url": "https://example.org"}',
        '{"id": "job", "state": "DONE", "url": "https://example.org", "manifest": {"score": NaN}}',
        '{"id": "job", "state": "DONE", "url": "https://example.org", "manifest": {"score": 1e400}}',
    ],
)
def test_agent_rejects_malformed_success_and_capture_identity_changes(monkeypatch, body):
    result, payload = invoke_agent(
        monkeypatch, lambda request: httpx.Response(200, content=body), ["watch", "job", "--once"]
    )
    assert result.exit_code == 1 and not payload["ok"]
    assert payload["diagnostics"]["error"]["code"] == "invalid_response"
    assert "markdown" not in payload["data"]


def test_agent_reports_missing_capture_as_structured_error(monkeypatch):
    result, payload = invoke_agent(
        monkeypatch,
        lambda request: httpx.Response(404, json={"detail": "Resource not found"}),
        ["watch", "missing", "--once"],
    )
    assert result.exit_code == 1
    assert payload["diagnostics"]["error"] == {
        "code": "not_found",
        "message": "Resource not found",
        "http_status": 404,
    }


def test_agent_transport_error_does_not_echo_request_credentials(monkeypatch):
    clock = deterministic_clock(monkeypatch)
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("https://user:private-token@api.example", request=request)

    result, payload = invoke_agent(monkeypatch, handler, ["capture", "https://example.org"])
    assert result.exit_code == 1
    assert payload["diagnostics"]["error"]["code"] == "admission_uncertain"
    assert len(calls) == 3 and clock[0] == pytest.approx(0.75)
    assert {request.headers["Idempotency-Key"] for request in calls} == {
        payload["data"]["idempotency_key"]
    }
    assert payload["next_actions"]
    assert "private-token" not in result.output


def test_agent_capture_retry_action_recovers_exact_admission_without_credentials(monkeypatch):
    clock = deterministic_clock(monkeypatch)
    calls = []
    key = "retry;$(literal)"

    def handler(request):
        calls.append(request)
        assert request.method == "POST" and request.url.path == "/jobs"
        if len(calls) <= 3:
            raise httpx.ReadError("https://user:private-token@api.example", request=request)
        return httpx.Response(
            202,
            json={
                "id": "retained-job",
                "state": "QUEUED",
                "url": "https://example.org/article",
            },
        )

    result, uncertain = invoke_agent(
        monkeypatch,
        handler,
        [
            "capture",
            "https://example.org/article",
            "--idempotency-key",
            key,
            "--profile",
            "research",
            "--ocr-policy",
            "luna",
            "--no-cache",
            "--no-wait",
            "--priority",
            "high",
            "--read-chars",
            "31",
            "--timeout",
            "7.5",
            "--poll-interval",
            "0.25",
            "--api-base",
            "https://user:private-token@api.example/v1?token=hidden-token#fragment",
        ],
    )
    assert result.exit_code == 1 and len(calls) == 3 and clock[0] == pytest.approx(0.75)
    assert uncertain["data"]["idempotency_key"] == key
    (retry,) = uncertain["next_actions"]
    assert "private-token" not in result.output and "hidden-token" not in result.output
    command = shlex.split(retry)
    assert command[:5] == ["mdwb", "agent", "capture", "--api-base", "https://api.example/v1"]
    assert command[command.index("--idempotency-key") + 1] == key
    assert command[command.index("--timeout") + 1] == "7.5"
    assert command[command.index("--poll-interval") + 1] == "0.25"
    assert command[command.index("--priority") + 1] == "high"
    assert "--no-wait" in command

    retried, acknowledged = invoke_agent(monkeypatch, handler, command[2:])
    assert retried.exit_code == 2 and acknowledged["status"] == "partial"
    assert acknowledged["data"]["job_id"] == "retained-job"
    assert acknowledged["data"]["idempotency_key"] == key
    assert len(calls) == 4 and {request.headers["Idempotency-Key"] for request in calls} == {key}
    assert len({request.content for request in calls}) == 1
    request = JobCreateRequest.model_validate_json(calls[0].content)
    assert request.profile_id == "research" and request.ocr_policy == "luna"
    assert request.priority == "high"
    assert request.reuse_cache is False
    (watch,) = acknowledged["next_actions"]
    watch_arguments = shlex.split(watch)
    assert watch_arguments[2] == "watch" and watch_arguments[-1] == "retained-job"
    assert watch_arguments[watch_arguments.index("--read-chars") + 1] == "31"


@pytest.mark.parametrize("status", [404, 409, 410, 422])
def test_agent_capture_permanent_refusal_is_not_retried_or_offered_as_continuation(
    monkeypatch, status
):
    clock = deterministic_clock(monkeypatch)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"detail": "Admission refused"})

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "capture",
            "https://example.org",
            "--idempotency-key",
            "existing-operation",
        ],
    )
    assert result.exit_code == 1 and len(calls) == 1 and clock[0] == 0
    assert payload["diagnostics"]["error"]["http_status"] == status
    assert payload["data"]["idempotency_key"] == "existing-operation"
    assert payload["next_actions"] == []


@pytest.mark.parametrize("body", ["not JSON", "{}", '{"id":"job","state":"QUEUED"}'])
def test_agent_capture_invalid_receipt_keeps_recovery_action_and_key(monkeypatch, body):
    clock = deterministic_clock(monkeypatch)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(202, content=body)

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "capture",
            "https://example.org",
            "--idempotency-key",
            "retained-key",
        ],
    )
    assert result.exit_code == 1 and len(calls) == 1 and clock[0] == 0
    assert payload["diagnostics"]["error"]["code"] == "admission_uncertain"
    assert payload["data"]["idempotency_key"] == "retained-key"
    (action,) = payload["next_actions"]
    arguments = shlex.split(action)
    assert (
        arguments[2] == "capture"
        and arguments[arguments.index("--idempotency-key") + 1] == "retained-key"
    )


def test_agent_rejects_nonfinite_wait_options_before_submitting(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    command = ["capture", "https://example.org"]
    result, payload = invoke_agent(monkeypatch, handler, [*command, "--timeout", "inf"])
    assert result.exit_code == 1
    assert payload["diagnostics"]["error"]["code"] == "invalid_request"
    # Typer refuses NaN itself, as it does any other number outside the range.
    for option in ("--timeout", "--poll-interval"):
        refused = CliRunner().invoke(mdwb_cli.cli, ["agent", *command, option, "nan"])
        assert refused.exit_code == 2 and not refused.stdout
    assert calls == []


@pytest.mark.parametrize("all_captures", [False, True])
def test_agent_search_preserves_complete_response_and_builds_safe_revision_bound_cite(
    monkeypatch, all_captures
):
    span = '--revenue "12%" costs $5; $(echo unsafe) — déjà vu'
    digest = "a" * 64
    response = {
        "query": "revenue",
        "total_scanned": 301,
        "total_matched": 1,
        "returned": 1,
        "unreadable": 2,
        "cursor_extension": {"value": "preserve-me"},
        "matches": [
            {
                "job_id": "job",
                "url": "https://example.org",
                "state": "DONE",
                "matched_line": span,
                "line_number": 7,
                "score": 0.25,
                "quote": span,
                "markdown_sha256": digest,
                "match_start": 100,
                "match_end": 100 + len(span),
                "evidence_extension": {"value": 12},
            }
        ],
    }

    def handler(request):
        assert request.method == "POST" and request.url.path == "/jobs/search"
        query = JobSearchRequest.model_validate_json(request.content)
        assert query.query == "revenue" and query.job_id == "job" and query.context_chars == 40
        assert query.crawl_id == "research-crawl"
        assert query.distinct_revisions is (not all_captures)
        return httpx.Response(200, json=response)

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "search",
            "revenue",
            "--job-id",
            "job",
            "--crawl-id",
            "research-crawl",
            "--context-chars",
            "40",
            *(["--all-captures"] if all_captures else []),
        ],
    )
    assert result.exit_code == 2 and payload["ok"] and payload["warnings"]
    assert payload["data"] == response
    assert shlex.split(payload["next_actions"][0]) == [
        "mdwb",
        "agent",
        "cite",
        "--markdown-sha256",
        digest,
        "--start-char",
        "100",
        "--",
        "job",
        span,
    ]


@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
@pytest.mark.parametrize("agent", [False, True])
def test_search_cli_forwards_crawl_and_intersecting_filters(monkeypatch, mode, agent):
    submitted = []
    response = {
        "query": "revenue",
        "matches": [],
        "returned": 0,
        "total_scanned": 0,
        "total_matched": 0,
    }
    if mode != "lexical":
        response.update(mode=mode, candidate_limit=1500)

    def handler(request):
        assert request.method == "POST" and request.url.path == "/jobs/search"
        submitted.append(JobSearchRequest.model_validate_json(request.content))
        return httpx.Response(200, json=response)

    with httpx.Client(
        base_url="https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        monkeypatch.setattr(mdwb_cli, "_client", lambda *a, **kw: nullcontext(client))
        monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
        result = CliRunner().invoke(
            mdwb_cli.cli,
            [
                *(["agent"] if agent else []),
                "search",
                "revenue",
                "--mode",
                mode,
                "--crawl-id",
                "research-crawl",
                "--job-id",
                "capture",
                "--tag",
                "research",
                "--state",
                "DONE",
                "--url-contains",
                "/earnings?quarter=2",
                "--limit",
                "7",
                "--model",
                "hash-bucket-v1",
                "--all-captures",
                "--json",
            ],
        )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    if agent:
        AgentEnvelope.model_validate(payload)
        assert len(result.stdout.splitlines()) == 1
        assert payload["data"] == response
    else:
        assert payload == response
    assert submitted == [
        JobSearchRequest(
            query="revenue",
            mode=mode,
            crawl_id="research-crawl",
            job_id="capture",
            tag="research",
            state="DONE",
            url_contains="/earnings?quarter=2",
            limit=7,
            model="hash-bucket-v1",
            distinct_revisions=False,
        )
    ]


@pytest.mark.parametrize("crawl_id", ["", "x" * 129])
@pytest.mark.parametrize("agent", [False, True])
def test_search_cli_rejects_invalid_crawl_id_before_http(monkeypatch, crawl_id, agent):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    with httpx.Client(
        base_url="https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        monkeypatch.setattr(mdwb_cli, "_client", lambda *a, **kw: nullcontext(client))
        monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
        result = CliRunner().invoke(
            mdwb_cli.cli,
            [
                *(["agent"] if agent else []),
                "search",
                "revenue",
                "--crawl-id",
                crawl_id,
            ],
        )
    assert calls == []
    assert result.exit_code == (1 if agent else 2), result.output
    if agent:
        envelope = AgentEnvelope.model_validate_json(result.stdout)
        assert len(result.stdout.splitlines()) == 1
        assert json.loads(result.stdout)["diagnostics"]["error"]["code"] == "invalid_request"
        assert envelope.next_actions == []
    else:
        assert "Invalid search" in result.output


@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
def test_agent_crawl_search_404_never_suggests_a_broader_query(monkeypatch, mode):
    calls = []

    def handler(request):
        calls.append(JobSearchRequest.model_validate_json(request.content))
        return httpx.Response(404, json={"detail": "Crawl not found"})

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "search",
            "revenue",
            "--mode",
            mode,
            "--crawl-id",
            "unknown-or-foreign",
            "--job-id",
            "capture",
            "--tag",
            "research",
        ],
    )
    assert result.exit_code == 1 and payload["ok"] is False
    assert payload["status"] == "error" and payload["data"] == {}
    assert payload["diagnostics"]["error"] == {
        "code": "not_found",
        "message": "Crawl not found",
        "http_status": 404,
    }
    assert payload["next_actions"] == []
    assert len(calls) == 1 and calls[0].crawl_id == "unknown-or-foreign"


@pytest.mark.parametrize("failure", ["connection", "timeout", 408, 429, 503])
def test_agent_search_transient_failure_offers_exact_scoped_retry(monkeypatch, failure):
    query = '--revenue "12%" $5; $(echo unsafe) — déjà vu'
    submitted = []
    endpoint = "https://api.example/custom/v1"
    used_endpoints = []

    def handler(request):
        assert request.url.path == "/custom/v1/jobs/search"
        body = json.loads(request.content)
        submitted.append(body)
        if len(submitted) == 1:
            if failure == "connection":
                raise httpx.ConnectError("unavailable", request=request)
            if failure == "timeout":
                raise httpx.ReadTimeout("unavailable", request=request)
            return httpx.Response(failure, json={"detail": "temporarily unavailable"})
        return httpx.Response(
            200,
            json={
                "query": query,
                "mode": "hybrid",
                "matches": [],
                "candidate_limit": 1500,
            },
        )

    def client_context(settings, **kwargs):
        used_endpoints.append(settings.base_url)
        return httpx.Client(base_url=settings.base_url, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(mdwb_cli, "_client_ctx", client_context)
    runner = CliRunner()
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "agent",
            "search",
            "--mode",
            "hybrid",
            "--model",
            "hash-bucket-v1",
            "--crawl-id",
            "research-crawl",
            "--job-id",
            "capture",
            "--tag",
            "financial research",
            "--state",
            "DONE",
            "--url-contains",
            "/earnings?quarter=2",
            "--limit",
            "9",
            "--context-chars",
            "0",
            "--cursor",
            "page-two",
            "--rank-window",
            "300",
            "--all-captures",
            "--api-base",
            endpoint,
            "--",
            query,
        ],
    )
    payload = AgentEnvelope.model_validate_json(result.stdout)
    assert result.exit_code == 1 and payload.status == "error", result.output
    assert len(result.stdout.splitlines()) == 1 and len(submitted) == 1
    (retry,) = payload.next_actions
    command = shlex.split(retry)
    assert command[:5] == ["mdwb", "agent", "search", "--api-base", endpoint]
    assert command[-2:] == ["--", query]
    assert submitted[0]["cursor"] == "page-two" and submitted[0]["rank_window"] == 300
    resumed = runner.invoke(mdwb_cli.cli, command[1:])
    assert resumed.exit_code == 0, resumed.output
    assert len(submitted) == 2 and submitted[0] == submitted[1]
    assert used_endpoints == [endpoint, endpoint]


def test_agent_search_reports_exhaustion_and_offers_a_scoped_larger_ranking_window(monkeypatch):
    submitted = []

    def handler(request):
        body = json.loads(request.content)
        submitted.append(body)
        return httpx.Response(
            200,
            json={
                "query": "needle",
                "mode": "hybrid",
                "matches": [],
                "candidate_limit": 100,
                "rank_window_exhausted": True,
                "next_cursor": None,
            },
        )

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "search",
            "needle",
            "--mode",
            "hybrid",
            "--cursor",
            "last-page",
            "--crawl-id",
            "research",
            "--tag",
            "docs",
            "--limit",
            "25",
        ],
    )
    assert result.exit_code == 2 and payload["status"] == "partial"
    assert "ranking window" in payload["warnings"][0]
    (restart,) = payload["next_actions"]
    assert "--cursor" not in shlex.split(restart)
    invoke_agent(monkeypatch, handler, shlex.split(restart)[2:])
    expected = {key: value for key, value in submitted[0].items() if key != "cursor"}
    assert submitted[1] == {**expected, "rank_window": 200}


@pytest.mark.parametrize("mode", ["vector", "hybrid"])
@pytest.mark.parametrize("state", [None, "DONE"])
@pytest.mark.parametrize("all_captures", [False, True])
def test_partial_search_continuations_keep_crawl_scope_and_effective_state(
    monkeypatch,
    mode,
    state,
    all_captures,
):
    submitted = []
    query = '--revenue "12%"'

    def handler(request):
        body = json.loads(request.content)
        submitted.append(body)
        if body["mode"] == "lexical":
            return httpx.Response(
                200,
                json={
                    "query": query,
                    "matches": [],
                    "returned": 0,
                    "total_scanned": 0,
                },
            )
        return httpx.Response(
            200,
            json={
                "query": query,
                "mode": mode,
                "matches": [],
                "candidate_limit": 1500,
                "partial": True,
                "unindexed": 1,
                "warnings": ["One capture is not indexed."],
            },
        )

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "search",
            "--mode",
            mode,
            "--model",
            "hash-bucket-v1",
            "--crawl-id",
            "research-crawl",
            "--job-id",
            "capture",
            "--tag",
            "financial research",
            "--url-contains",
            "/earnings?x=1",
            "--limit",
            "7",
            "--context-chars",
            "0",
            "--cursor",
            "page-two",
            *(["--state", state] if state else []),
            *(["--all-captures"] if all_captures else []),
            "--",
            query,
        ],
    )
    assert result.exit_code == 2 and payload["status"] == "partial"
    assert len(submitted) == 1  # Fallback and retry are suggestions, never automatic requests.
    retry, fallback = payload["next_actions"]
    retried, _ = invoke_agent(monkeypatch, handler, shlex.split(retry)[2:])
    assert retried.exit_code == 2 and submitted[1] == submitted[0]
    continued, lexical = invoke_agent(monkeypatch, handler, shlex.split(fallback)[2:])
    assert continued.exit_code == 0 and lexical["status"] == "complete"
    expected = {key: value for key, value in submitted[0].items() if key != "cursor"}
    assert submitted[2] == {**expected, "mode": "lexical", "state": "DONE"}


@pytest.fixture
def source_index_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.embedders as embedders
    import app.main as main
    from app.auth import create_api_key
    from app.store import StorageConfig, Store

    instance = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main, "store", instance)
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            REQUIRE_API_KEY=True,
            embedders=replace(main.settings.embedders, default_model="unavailable-on-purpose"),
        ),
    )
    provider_calls = []

    def forbidden_provider(*args, **kwargs):
        provider_calls.append((args, kwargs))
        raise AssertionError("Local source rebuild must not load or call an embedding provider")

    monkeypatch.setattr(main, "_embed_texts", forbidden_provider)
    monkeypatch.setattr(embedders, "list_embedders", forbidden_provider)
    monkeypatch.setattr(embedders, "get_embedder", forbidden_provider)
    with instance.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    client = TestClient(main.app)
    try:
        yield SimpleNamespace(
            store=instance,
            client=client,
            main=main,
            alice={main.settings.API_KEY_HEADER: alice},
            bob={main.settings.API_KEY_HEADER: bob},
        )
        assert provider_calls == []
    finally:
        client.close()
        instance.engine.dispose()


def source_capture(
    store,
    job_id,
    markdown="# Topic\nCanonical needle source.\n",
    *,
    owner="owner:alice",
    state="DONE",
    started_at=None,
    finished_at=None,
    url=None,
):
    from app.auth import ResourceOwner
    from app.store import RunRecord

    paths = store.allocate_run(
        job_id=job_id,
        url=url or f"https://example.org/{job_id}",
        started_at=started_at or datetime.now(timezone.utc),
        owner=owner,
    )
    paths.markdown_path.write_text(markdown, encoding="utf-8", newline="")
    with store.session() as session:
        run = session.get(RunRecord, job_id)
        assert run is not None
        run.status = state
        run.finished_at = (finished_at or datetime.now(timezone.utc)) if state == "DONE" else None
        session.add(run)
        if owner is not None and session.get(ResourceOwner, f"job:{job_id}") is None:
            session.add(ResourceOwner(resource=f"job:{job_id}", owner_key=owner))
        session.commit()
    return paths


def test_source_index_rebuild_api_repairs_saved_capture_without_provider(source_index_api):
    api = source_index_api
    markdown = "# Evidence\nA searchable needle with an exact source span.\n"
    paths = source_capture(api.store, "capture", markdown)
    response = api.client.post(
        "/source-index/rebuild", json={"job_id": "capture"}, headers=api.alice
    )
    assert response.status_code == 200, response.text
    data = response.json()
    (item,) = data["items"]
    assert data["version"] == item["version"] == 1 and data["next_cursor"] is None
    assert item["job_id"] == "capture" and item["status"] == "rebuilt" and item["stored"] > 0
    assert item["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
    assert paths.markdown_path.read_text(encoding="utf-8") == markdown
    search = api.client.post(
        "/jobs/search",
        json={"query": "needle", "mode": "lexical", "job_id": "capture"},
        headers=api.alice,
    )
    assert search.status_code == 200, search.text
    (hit,) = search.json()["matches"]
    assert hit["job_id"] == "capture" and hit["markdown_sha256"] == item["markdown_sha256"]
    assert markdown[hit["match_start"] : hit["match_end"]] == hit["quote"]


def test_source_index_rebuild_api_validates_scope_and_current_access(source_index_api, monkeypatch):
    import app.source_index as source_index
    from app.auth import ResourceOwner
    from app.crawl_store import CrawlStore

    api = source_index_api
    source_capture(api.store, "owned")
    source_capture(api.store, "foreign", owner="owner:bob")
    source_capture(api.store, "revoked")
    source_capture(api.store, "active", state="CAPTURING")
    with api.store.session() as session:
        grant = session.get(ResourceOwner, "job:revoked")
        assert grant is not None
        session.delete(grant)
        session.commit()
    journal = CrawlStore(api.store)
    journal.create(
        crawl_id="owned-crawl",
        owner="owner:alice",
        options={},
        limit=32,
        config={"seed_url": "https://example.org/docs", "max_pages": 1, "max_depth": 0},
    )
    seed = journal.activate_page("owned-crawl", "https://example.org/docs", owner="owner:alice")
    assert seed is not None and seed.job_id is not None
    source_capture(api.store, seed.job_id, url=seed.url)
    journal.complete_page("owned-crawl", seed, owner="owner:alice", status="success")

    calls = []
    rebuild = source_index.rebuild_source_index

    def observed_rebuild(*args, **kwargs):
        calls.append(kwargs)
        return rebuild(*args, **kwargs)

    monkeypatch.setattr(source_index, "rebuild_source_index", observed_rebuild)
    assert api.client.post("/source-index/rebuild", json={"all": True}).status_code == 401
    for invalid in (
        {},
        {"all": False},
        {"all": 1},
        {"job_id": " "},
        {"job_id": "owned", "all": True},
        {"all": True, "limit": 0},
        {"all": True, "limit": 6},
        {"all": True, "limit": True},
        {"all": True, "cursor": " "},
        {"all": True, "model": "hash-bucket-v1"},
    ):
        response = api.client.post("/source-index/rebuild", json=invalid, headers=api.alice)
        assert response.status_code == 422, response.text
    for scope, headers, status in (
        ({"job_id": "foreign"}, api.alice, 404),
        ({"job_id": "missing"}, api.alice, 404),
        ({"job_id": "revoked"}, api.alice, 404),
        ({"job_id": "active"}, api.alice, 409),
        ({"crawl_id": "owned-crawl"}, api.bob, 404),
        ({"crawl_id": "missing"}, api.alice, 404),
    ):
        response = api.client.post("/source-index/rebuild", json=scope, headers=headers)
        assert response.status_code == status, response.text
    assert calls == []
    response = api.client.post(
        "/source-index/rebuild",
        json={"crawl_id": "owned-crawl", "limit": 5},
        headers=api.alice,
    )
    assert response.status_code == 200, response.text
    assert [(item["job_id"], item["status"]) for item in response.json()["items"]] == [
        (seed.job_id, "rebuilt")
    ]
    assert calls == [{"job_id": seed.job_id, "owner": "owner:alice", "crawl_id": "owned-crawl"}]
    corpus = api.client.post(
        "/source-index/rebuild", json={"all": True, "limit": 5}, headers=api.alice
    )
    assert corpus.status_code == 200, corpus.text
    assert {item["job_id"] for item in corpus.json()["items"]} == {"owned", seed.job_id}


def test_source_index_rebuild_api_cursor_keeps_cutoff_owner_scope_and_index_mode(source_index_api):
    from app.store import RunRecord

    api = source_index_api
    base = datetime.now(timezone.utc) - timedelta(minutes=1)
    for job_id in ("first", "second", "third"):
        source_capture(api.store, job_id, started_at=base, finished_at=base + timedelta(seconds=1))
    source_capture(api.store, "late", state="CAPTURING", started_at=base)
    first = api.client.post("/source-index/rebuild", json={"all": True}, headers=api.alice)
    assert first.status_code == 200, first.text
    assert [item["job_id"] for item in first.json()["items"]] == ["first"]
    cursor = first.json()["next_cursor"]
    assert cursor
    saved = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    embedding_cursor = {key: value for key, value in saved.items() if key != "source_index"}
    embedding_cursor["model"] = "hash-bucket-v1"

    def encode(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    for path, body, headers in (
        ("/embeddings/rebuild", {"all": True, "cursor": cursor}, api.alice),
        ("/source-index/rebuild", {"all": True, "cursor": encode(embedding_cursor)}, api.alice),
        (
            "/source-index/rebuild",
            {"all": True, "cursor": encode({**saved, "source_index": "source-index-v2"})},
            api.alice,
        ),
        ("/source-index/rebuild", {"all": True, "cursor": cursor}, api.bob),
        ("/source-index/rebuild", {"job_id": "first", "cursor": cursor}, api.alice),
    ):
        refused = api.client.post(path, json=body, headers=headers)
        assert (
            refused.status_code == 400 and refused.json()["detail"]["code"] == "invalid_cursor"
        ), refused.text
    with api.store.session() as session:
        late = session.get(RunRecord, "late")
        assert late is not None
        late.status, late.finished_at = "DONE", datetime.now(timezone.utc)
        session.add(late)
        session.commit()
    source_capture(api.store, "new")
    resumed = api.client.post(
        "/source-index/rebuild",
        json={"all": True, "limit": 2, "cursor": cursor},
        headers=api.alice,
    )
    assert resumed.status_code == 200, resumed.text
    assert [item["job_id"] for item in resumed.json()["items"]] == ["second", "third"]
    assert resumed.json()["next_cursor"] is None


def test_source_index_rebuild_api_retains_successes_and_sanitizes_individual_failures(
    source_index_api, monkeypatch
):
    import app.source_index as source_index
    from app.retrieval import IndexRebuildError

    api = source_index_api
    for job_id in ("bad", "broken", "good"):
        source_capture(api.store, job_id)
    rebuild = source_index.rebuild_source_index

    def fail_selected(store, **kwargs):
        if kwargs["job_id"] == "bad":
            raise IndexRebuildError("source_unavailable", "Canonical Markdown is unavailable", 422)
        if kwargs["job_id"] == "broken":
            raise RuntimeError("private-database-path-and-secret-token")
        return rebuild(store, **kwargs)

    monkeypatch.setattr(source_index, "rebuild_source_index", fail_selected)
    response = api.client.post(
        "/source-index/rebuild", json={"all": True, "limit": 3}, headers=api.alice
    )
    assert response.status_code == 200, response.text
    assert "private-database-path-and-secret-token" not in response.text
    bad, broken, good = response.json()["items"]
    assert bad["status"] == broken["status"] == "failed"
    assert (
        bad["error_code"] == "source_unavailable" and broken["error_code"] == "persistence_failed"
    )
    assert good["status"] == "rebuilt" and good["job_id"] == "good"
    assert response.json()["next_cursor"] is None


def rebuild_item(job_id="capture", model="sentence-transformers"):
    return {
        "job_id": job_id,
        "url": "https://example.org/article",
        "model": model,
        "status": "rebuilt",
        "markdown_sha256": "b" * 64,
        "stored": 3,
        "replaced": 1,
    }


def source_rebuild_item(job_id="capture"):
    return {
        "job_id": job_id,
        "url": "https://example.org/article",
        "version": 1,
        "status": "rebuilt",
        "markdown_sha256": "b" * 64,
        "stored": 3,
    }


@pytest.mark.parametrize(
    "scope", [["--job-id", "capture"], ["--crawl-id", "research-crawl"], ["--all"]]
)
def test_agent_lexical_reindex_selects_local_endpoint_without_model(monkeypatch, scope):
    submitted = []
    response = {"version": 1, "items": [source_rebuild_item()], "next_cursor": None}

    def handler(request):
        assert request.method == "POST" and request.url.path == "/source-index/rebuild"
        SourceIndexRebuildRequest.model_validate_json(request.content)
        submitted.append(json.loads(request.content))
        return httpx.Response(200, json=response)

    result, payload = invoke_agent(monkeypatch, handler, ["reindex", "--lexical", *scope])
    assert result.exit_code == 0 and payload["status"] == "complete", result.output
    assert payload["data"] == response and payload["next_actions"] == []
    assert len(submitted) == 1 and submitted[0]["limit"] == 1
    assert "model" not in submitted[0]
    assert sum(bool(submitted[0].get(name)) for name in ("job_id", "crawl_id", "all")) == 1


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["--all", "--job-id", "capture"],
        ["--all", "--model", "hash-bucket-v1"],
        ["--all", "--model", ""],
        ["--all", "--limit", "6"],
        ["--all", "--cursor", " "],
    ],
)
def test_agent_lexical_reindex_rejects_model_and_invalid_scope_before_http(monkeypatch, options):
    submitted = []

    def handler(request):
        submitted.append(request)
        return httpx.Response(500)

    result, payload = invoke_agent(monkeypatch, handler, ["reindex", "--lexical", *options])
    assert result.exit_code == 1 and payload["diagnostics"]["error"]["code"] == "invalid_request"
    assert submitted == [] and payload["next_actions"] == []


def test_agent_lexical_reindex_resume_and_failure_retry_keep_mode_scope_endpoint_and_timeout(
    monkeypatch,
):
    submitted = []
    endpoint = "https://api.example/custom/v1"
    cursor = 'opaque $5; $(echo unsafe) "two"'
    failed = {
        **source_rebuild_item("failed-capture"),
        "status": "failed",
        "stored": 0,
        "error_code": "source_unavailable",
        "error": "Canonical Markdown is unavailable.",
    }

    def handler(request):
        assert request.url.path == "/custom/v1/source-index/rebuild"
        assert request.extensions["timeout"]["read"] == 17.5
        body = json.loads(request.content)
        assert "model" not in body
        submitted.append(body)
        if len(submitted) == 1:
            return httpx.Response(
                200,
                json={
                    "version": 1,
                    "items": [source_rebuild_item(), failed],
                    "next_cursor": cursor,
                },
            )
        return httpx.Response(
            200,
            json={
                "version": 1,
                "items": [source_rebuild_item("failed-capture")] if body.get("job_id") else [],
                "next_cursor": None,
            },
        )

    monkeypatch.setattr(
        mdwb_cli,
        "_client_ctx",
        lambda settings, **kwargs: httpx.Client(
            base_url=settings.base_url,
            timeout=kwargs["timeout"],
            transport=httpx.MockTransport(handler),
        ),
    )
    runner = CliRunner()
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "agent",
            "reindex",
            "--lexical",
            "--crawl-id",
            "research-crawl",
            "--limit",
            "2",
            "--timeout",
            "17.5",
            "--api-base",
            endpoint,
        ],
    )
    envelope = AgentEnvelope.model_validate_json(result.stdout)
    assert result.exit_code == 2 and envelope.status == "partial", result.output
    assert len(submitted) == 1 and len(envelope.data["items"]) == 2
    continuation, retry = envelope.next_actions
    for command in (continuation, retry):
        arguments = shlex.split(command)
        assert arguments[:5] == ["mdwb", "agent", "reindex", "--api-base", endpoint]
        assert "--lexical" in arguments and "--model" not in arguments
        resumed = runner.invoke(mdwb_cli.cli, arguments[1:])
        assert resumed.exit_code == 0, resumed.output
        assert AgentEnvelope.model_validate_json(resumed.stdout).next_actions == []
    assert submitted[1] == {**submitted[0], "cursor": cursor}
    assert submitted[2] == {"job_id": "failed-capture", "all": False, "limit": 1}


@pytest.mark.parametrize("failure", ["timeout", 503])
def test_agent_lexical_reindex_transient_failure_preserves_same_page(monkeypatch, failure):
    submitted = []

    def handler(request):
        assert request.url.path == "/source-index/rebuild"
        submitted.append(json.loads(request.content))
        if len(submitted) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("https://user:private-token@api.example", request=request)
            return httpx.Response(failure, json={"detail": "temporarily unavailable"})
        return httpx.Response(200, json={"version": 1, "items": [], "next_cursor": None})

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "reindex",
            "--lexical",
            "--all",
            "--cursor",
            "original-token",
            "--limit",
            "5",
            "--timeout",
            "7.25",
        ],
    )
    assert result.exit_code == 1 and payload["status"] == "error"
    assert len(submitted) == 1 and "private-token" not in result.output
    (retry,) = payload["next_actions"]
    arguments = shlex.split(retry)[2:]
    assert "--lexical" in arguments and "--model" not in arguments
    assert arguments[-2:] == ["--timeout", "7.25"]
    resumed, completed = invoke_agent(monkeypatch, handler, arguments)
    assert resumed.exit_code == 0 and completed["status"] == "complete"
    assert submitted[0] == submitted[1]


@pytest.mark.parametrize(
    "invalid", ["job", "version", "boolean_version", "duplicate", "limit", "digest", "negative"]
)
def test_agent_lexical_reindex_rejects_invalid_response_before_publishing_actions(
    monkeypatch, invalid
):
    response: dict[str, Any] = {
        "version": 1,
        "items": [source_rebuild_item()],
        "next_cursor": "unsafe-resume",
    }
    options = ["--job-id", "capture", "--limit", "2"]
    if invalid == "job":
        response["items"][0]["job_id"] = "different-capture"
    elif invalid == "version":
        response["items"][0]["version"] = 2
    elif invalid == "boolean_version":
        response["version"] = True
    elif invalid == "duplicate":
        response["items"].append(source_rebuild_item())
    elif invalid == "limit":
        options = ["--all", "--limit", "1"]
        response["items"].append(source_rebuild_item("second-capture"))
    elif invalid == "digest":
        response["items"][0]["markdown_sha256"] = None
    else:
        response["items"][0]["stored"] = -1
    result, payload = invoke_agent(
        monkeypatch,
        lambda request: httpx.Response(200, json=response),
        ["reindex", "--lexical", *options],
    )
    assert result.exit_code == 1 and payload["diagnostics"]["error"]["code"] == "invalid_response"
    assert payload["data"] == {} and payload["next_actions"] == []


@pytest.mark.parametrize(
    "scope", [["--job-id", "capture"], ["--crawl-id", "research-crawl"], ["--all"]]
)
@pytest.mark.parametrize("model", [None, "hash-bucket-v1", "sentence-transformers"])
def test_agent_reindex_one_page_uses_configured_or_explicit_model(monkeypatch, scope, model):
    submitted = []
    selected_model = model or "sentence-transformers"
    response = {
        "model": selected_model,
        "items": [rebuild_item(model=selected_model)],
        "next_cursor": None,
    }

    def handler(request):
        assert request.method == "POST" and request.url.path == "/embeddings/rebuild"
        EmbeddingRebuildRequest.model_validate_json(request.content)
        submitted.append(json.loads(request.content))
        return httpx.Response(200, json=response)

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "reindex",
            *scope,
            *(["--model", model] if model is not None else []),
        ],
    )
    assert result.exit_code == 0 and payload["status"] == "complete", result.output
    assert payload["data"] == response and payload["next_actions"] == []
    assert len(submitted) == 1 and submitted[0]["limit"] == 1
    assert submitted[0].get("model") == model
    assert ("model" in submitted[0]) is (model is not None)
    assert sum(bool(submitted[0].get(name)) for name in ("job_id", "crawl_id", "all")) == 1


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["--job-id", "capture", "--all"],
        ["--crawl-id", "crawl", "--all"],
        ["--job-id", "capture", "--crawl-id", "crawl"],
        ["--job-id", ""],
        ["--all", "--limit", "0"],
        ["--all", "--limit", "6"],
        ["--all", "--cursor", ""],
        ["--all", "--model", " "],
        ["--all", "--timeout", "0"],
        ["--all", "--timeout", "-1"],
        ["--all", "--timeout", "nan"],
        ["--all", "--timeout", "inf"],
    ],
)
def test_agent_reindex_rejects_invalid_scope_or_page_before_http(monkeypatch, options):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    result, payload = invoke_agent(monkeypatch, handler, ["reindex", *options])
    assert result.exit_code == 1 and payload["status"] == "error"
    assert payload["diagnostics"]["error"]["code"] == "invalid_request"
    assert calls == [] and payload["next_actions"] == []


@pytest.mark.parametrize("scope", [["--all"], ["--crawl-id", "research-crawl"]])
def test_agent_reindex_continuation_pins_model_and_preserves_page_endpoint_and_timeout(
    monkeypatch, scope
):
    submitted = []
    read_timeouts = []
    endpoint = "https://api.example/custom/v1"
    cursor = 'opaque $5; $(echo unsafe) "two"'

    def handler(request):
        assert request.url.path == "/custom/v1/embeddings/rebuild"
        submitted.append(json.loads(request.content))
        read_timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(
            200,
            json={
                "model": "sentence-transformers",
                "items": [rebuild_item()] if len(submitted) == 1 else [],
                "next_cursor": cursor if len(submitted) == 1 else None,
            },
        )

    def client_context(settings, **kwargs):
        return httpx.Client(
            base_url=settings.base_url,
            timeout=kwargs["timeout"],
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(mdwb_cli, "_client_ctx", client_context)
    runner = CliRunner()
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "agent",
            "reindex",
            *scope,
            "--limit",
            "5",
            "--timeout",
            "17.5",
            "--api-base",
            endpoint,
        ],
    )
    payload = AgentEnvelope.model_validate_json(result.stdout)
    assert result.exit_code == 0 and payload.status == "complete", result.output
    assert len(submitted) == 1  # --all selects a corpus; it never drains all pages automatically.
    (continuation,) = payload.next_actions
    command = shlex.split(continuation)
    assert command[:5] == ["mdwb", "agent", "reindex", "--api-base", endpoint]
    resumed = runner.invoke(mdwb_cli.cli, command[1:])
    assert resumed.exit_code == 0, resumed.output
    completed = AgentEnvelope.model_validate_json(resumed.stdout)
    assert completed.data["items"] == [] and completed.next_actions == []
    assert submitted[1] == {**submitted[0], "model": "sentence-transformers", "cursor": cursor}
    assert read_timeouts == [17.5, 17.5]


def test_agent_reindex_partial_page_keeps_results_and_offers_individual_failure_retry(monkeypatch):
    submitted = []
    failed = {
        **rebuild_item("failed-capture"),
        "status": "failed",
        "stored": 0,
        "replaced": 0,
        "error_code": "embedding-unavailable",
        "error": "Embedding provider unavailable.",
    }
    response = {
        "model": "sentence-transformers",
        "items": [rebuild_item(), failed],
        "next_cursor": "next-page",
    }

    def handler(request):
        submitted.append(json.loads(request.content))
        return httpx.Response(
            200,
            json=response
            if len(submitted) == 1
            else {
                "model": "sentence-transformers",
                "items": [rebuild_item("failed-capture")],
                "next_cursor": None,
            },
        )

    result, payload = invoke_agent(
        monkeypatch, handler, ["reindex", "--crawl-id", "research-crawl", "--limit", "2"]
    )
    assert result.exit_code == 2 and payload["ok"] and payload["status"] == "partial"
    assert payload["data"] == response and payload["warnings"]
    assert len(submitted) == 1
    continuation, retry = payload["next_actions"]
    assert shlex.split(continuation) == [
        "mdwb",
        "agent",
        "reindex",
        "--crawl-id",
        "research-crawl",
        "--model",
        "sentence-transformers",
        "--limit",
        "2",
        "--cursor",
        "next-page",
    ]
    retried, completed = invoke_agent(monkeypatch, handler, shlex.split(retry)[2:])
    assert retried.exit_code == 0 and completed["status"] == "complete"
    assert submitted[1] == {
        "job_id": "failed-capture",
        "all": False,
        "model": "sentence-transformers",
        "limit": 1,
    }


@pytest.mark.parametrize("failure", ["connection", "timeout", "interrupted", 408, 429, 503])
def test_agent_reindex_transient_failure_preserves_same_page_retry(monkeypatch, failure):
    submitted = []

    def handler(request):
        submitted.append(json.loads(request.content))
        if len(submitted) == 1:
            if failure == "connection":
                raise httpx.ConnectError("https://user:private-token@api.example", request=request)
            if failure == "timeout":
                raise httpx.ReadTimeout("https://user:private-token@api.example", request=request)
            if failure == "interrupted":
                raise KeyboardInterrupt
            return httpx.Response(failure, json={"detail": "temporarily unavailable"})
        return httpx.Response(
            200, json={"model": "hash-bucket-v1", "items": [], "next_cursor": None}
        )

    result, payload = invoke_agent(
        monkeypatch,
        handler,
        [
            "reindex",
            "--job-id",
            "capture",
            "--model",
            "hash-bucket-v1",
            "--limit",
            "5",
            "--cursor",
            "original-token",
            "--timeout",
            "7.25",
        ],
    )
    assert result.exit_code == 1 and payload["status"] == "error"
    assert len(submitted) == 1 and payload["data"] == {}
    assert "private-token" not in result.output and "agent watch" not in result.output
    (retry,) = payload["next_actions"]
    arguments = shlex.split(retry)[2:]
    assert arguments[-2:] == ["--timeout", "7.25"]
    resumed, completed = invoke_agent(monkeypatch, handler, arguments)
    assert resumed.exit_code == 0 and completed["status"] == "complete"
    assert submitted[0] == submitted[1]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_agent_reindex_permanent_http_errors_do_not_broaden_or_retry(monkeypatch, status):
    result, payload = invoke_agent(
        monkeypatch,
        lambda request: httpx.Response(status, json={"detail": "Cannot rebuild this scope"}),
        ["reindex", "--crawl-id", "unknown-or-foreign"],
    )
    assert result.exit_code == 1 and payload["status"] == "error"
    assert payload["diagnostics"]["error"]["http_status"] == status
    assert payload["data"] == {} and payload["next_actions"] == []


@pytest.mark.parametrize(
    "invalid", ["job", "item_model", "requested_model", "duplicate", "limit", "negative", "status"]
)
def test_agent_reindex_rejects_invalid_response_before_publishing_actions(monkeypatch, invalid):
    response = {
        "model": "sentence-transformers",
        "items": [rebuild_item()],
        "next_cursor": "unsafe-resume",
    }
    options = ["--job-id", "capture", "--limit", "2"]
    if invalid == "job":
        response["items"][0]["job_id"] = "different-capture"
    elif invalid == "item_model":
        response["items"][0]["model"] = "hash-bucket-v1"
    elif invalid == "requested_model":
        options.extend(["--model", "hash-bucket-v1"])
    elif invalid == "duplicate":
        response["items"].append(rebuild_item())
    elif invalid == "limit":
        options = ["--all", "--limit", "1"]
        response["items"].append(rebuild_item("second-capture"))
    elif invalid == "negative":
        response["items"][0]["stored"] = -1
    else:
        response["items"][0]["status"] = "unexpected"
    result, payload = invoke_agent(
        monkeypatch, lambda request: httpx.Response(200, json=response), ["reindex", *options]
    )
    assert result.exit_code == 1 and payload["diagnostics"]["error"]["code"] == "invalid_response"
    assert payload["data"] == {} and payload["next_actions"] == []


@pytest.mark.parametrize("model", [None, "hash-bucket-v1", "sentence-transformers"])
def test_store_embeddings_cli_omits_unspecified_model_and_preserves_explicit_override(
    monkeypatch, model
):
    submitted = []

    def handler(request):
        assert request.url.path == "/jobs/capture/embeddings/store"
        submitted.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": model or "sentence-transformers",
                "stored": 3,
                "replaced": 1,
                "dim": 384,
            },
        )

    with httpx.Client(
        base_url="https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        monkeypatch.setattr(mdwb_cli, "_client", lambda *a, **kw: nullcontext(client))
        result = CliRunner().invoke(
            mdwb_cli.cli,
            [
                "store-embeddings",
                "capture",
                "--replace",
                "--json",
                "--api-base",
                "https://api.example",
                *(["--model", model] if model is not None else []),
            ],
        )
    assert result.exit_code == 0, result.output
    assert submitted == [{"replace": True, **({"model": model} if model is not None else {})}]
    assert json.loads(result.stdout)["model"] == (model or "sentence-transformers")


def article_response(verb, *, partial=False):
    text = 'Verify "12%" costs $5; $(echo unsafe) — déjà vu'
    result = {
        "job_id": "job",
        "url": "https://example.org",
        "markdown_sha256": "b" * 64,
        "sources": [
            {
                "text": text,
                "spans": [
                    {
                        "quote": text,
                        "start_char": 70,
                        "end_char": 70 + len(text),
                        "source_line": 4,
                    }
                ],
            }
        ],
        "partial": partial,
        "warnings": ["Additional source tasks were omitted."] if partial else [],
        "generated_at": "2026-01-01T00:00:00+00:00",
        "future_extension": "preserved",
    }
    if verb == "summarize":
        result.update(
            summary=text,
            method="extractive-first-sentences",
            section_count=2,
            char_count=200,
            outbound_link_count=0,
        )
    else:
        result.update(todos=[text], method="source-task-extraction")
    return result


@pytest.mark.parametrize(
    "verb,endpoint,option", [("summarize", "summary", "sentences"), ("todos", "todos", "limit")]
)
@pytest.mark.parametrize("partial", [False, True])
def test_article_agents_use_shared_api_and_offer_revision_bound_citations(
    monkeypatch, verb, endpoint, option, partial
):
    response = article_response(verb, partial=partial)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/jobs/job":
            return httpx.Response(
                200, json={"id": "job", "state": "DONE", "url": "https://example.org"}
            )
        assert request.url.path == f"/jobs/job/{endpoint}"
        assert request.url.params[option] == "2"
        return httpx.Response(200, json=response)

    result, payload = invoke_agent(monkeypatch, handler, [verb, "job", f"--{option}", "2"])
    assert result.exit_code == (2 if partial else 0), result.output
    assert payload["status"] == ("partial" if partial else "complete")
    assert payload["data"] == response and payload["warnings"] == response["warnings"]
    assert calls == ["/jobs/job", f"/jobs/job/{endpoint}"]
    assert shlex.split(payload["next_actions"][0]) == [
        "mdwb",
        "agent",
        "cite",
        "--markdown-sha256",
        "b" * 64,
        "--start-char",
        "70",
        "--",
        "job",
        response["sources"][0]["spans"][0]["quote"],
    ]


@pytest.mark.parametrize("verb", ["summarize", "todos"])
@pytest.mark.parametrize("state,exit_code", [("OCR", 2), ("FAILED", 1), ("CANCELLED", 1)])
def test_article_agents_refuse_unfinished_or_failed_capture(monkeypatch, verb, state, exit_code):
    def handler(request):
        assert request.url.path == "/jobs/job"
        return httpx.Response(200, json={"id": "job", "state": state, "url": "https://example.org"})

    result, payload = invoke_agent(monkeypatch, handler, [verb, "job"])
    assert result.exit_code == exit_code, result.output
    assert payload["next_actions"] == ["mdwb agent watch job"]
    assert "sources" not in payload["data"]


@pytest.mark.parametrize("verb", ["summarize", "todos"])
@pytest.mark.parametrize("corruption", ["revision", "offset", "unbound_text", "identity"])
def test_article_agents_refuse_invalid_source_bindings(monkeypatch, verb, corruption):
    response = article_response(verb)
    if corruption == "revision":
        response.pop("markdown_sha256")
    elif corruption == "offset":
        response["sources"][0]["spans"][0]["end_char"] += 1
    elif corruption == "unbound_text":
        response["sources"][0]["text"] = "Different unsupported claim"
    else:
        response["job_id"] = "other"

    def handler(request):
        if request.url.path == "/jobs/job":
            return httpx.Response(
                200, json={"id": "job", "state": "DONE", "url": "https://example.org"}
            )
        return httpx.Response(200, json=response)

    result, payload = invoke_agent(monkeypatch, handler, [verb, "job"])
    assert result.exit_code == 1
    assert payload["diagnostics"]["error"]["code"] == "invalid_response"
    assert "sources" not in payload["data"]


@pytest.mark.parametrize("truncated", [True, False])
@pytest.mark.parametrize("verb", ["watch", "extract"])
def test_watch_and_extract_flag_incomplete_capture_evidence(monkeypatch, truncated, verb):
    def handler(request):
        if request.url.path.endswith("/result.md"):
            return httpx.Response(200, text="Captured portion.")
        if request.url.path.endswith("/extract"):
            return httpx.Response(
                200,
                json={
                    "job_id": "job",
                    "url": "https://example.org",
                    "links": [],
                    "total_links": 0,
                    "tables": [],
                    "code_blocks": [],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "job",
                "state": "DONE",
                "url": "https://example.org",
                "manifest": {
                    "sweep_stats": {"truncated_by_max_steps": truncated},
                    "validation_failures": [] if truncated else ["missing required tile"],
                },
            },
        )

    arguments = [verb, "job", *(["--once"] if verb == "watch" else [])]
    result, payload = invoke_agent(monkeypatch, handler, arguments)
    assert result.exit_code == 2 and payload["status"] == "partial" and payload["warnings"]
    assert payload["data"]["job_id"] == "job"
    if verb == "watch":
        assert payload["data"]["markdown"] == "Captured portion."
    else:
        assert payload["data"]["links"] == []


def test_continuation_retains_custom_api_endpoint_and_its_path(monkeypatch):
    endpoint = "https://api.example/custom/v1"
    span = "--Growth was 12%."
    digest = "a" * 64
    used_endpoints = []

    def handler(request):
        assert request.url.path.startswith("/custom/v1/jobs/")
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={
                    "query": "Growth",
                    "total_scanned": 1,
                    "total_matched": 1,
                    "returned": 1,
                    "matches": [
                        {
                            "job_id": "job",
                            "url": "https://example.org",
                            "state": "DONE",
                            "matched_line": span,
                            "line_number": 1,
                            "score": 1.0,
                            "quote": span,
                            "markdown_sha256": digest,
                            "match_start": 0,
                            "match_end": len(span),
                        }
                    ],
                },
            )
        assert request.url.path.endswith("/job/cite")
        assert json.loads(request.content) == {
            "span": span,
            "start_char": 0,
            "markdown_sha256": digest,
        }
        return httpx.Response(
            200,
            json={
                "job_id": "job",
                "url": "https://example.org",
                "span": span,
                "markdown_sha256": digest,
                "start_char": 0,
                "end_char": len(span),
                "tile_index": 0,
                "tile_sha256": "b" * 64,
                "source_y_offset": 0.0,
                "path": "artifact/tiles/tile_0000.png",
                "support": "tile",
            },
        )

    def client_context(settings, **kwargs):
        used_endpoints.append(settings.base_url)
        return httpx.Client(base_url=settings.base_url, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(mdwb_cli, "_client_ctx", client_context)
    runner = CliRunner()
    search = runner.invoke(mdwb_cli.cli, ["agent", "search", "Growth", "--api-base", endpoint])
    assert search.exit_code == 0, search.output
    payload = json.loads(search.stdout)
    command = shlex.split(payload["next_actions"][0])
    assert command[:5] == ["mdwb", "agent", "cite", "--api-base", endpoint]
    assert command[-2:] == ["job", span]
    cited = runner.invoke(mdwb_cli.cli, command[1:])
    assert cited.exit_code == 2, cited.output
    assert json.loads(cited.stdout)["data"]["markdown_sha256"] == digest
    assert used_endpoints == [endpoint, endpoint]


def test_continuation_omits_api_url_credentials_and_query_tokens(monkeypatch):
    result, payload = invoke_agent(
        monkeypatch,
        lambda request: httpx.Response(
            202,
            json={
                "id": "job",
                "state": "QUEUED",
                "url": "https://example.org",
            },
        ),
        [
            "capture",
            "https://example.org",
            "--no-wait",
            "--api-base",
            "https://alice:private-password@api.example/v1?key=private-key#private-fragment",
        ],
    )
    assert result.exit_code == 2
    assert shlex.split(payload["next_actions"][0]) == [
        "mdwb",
        "agent",
        "watch",
        "--api-base",
        "https://api.example/v1",
        "job",
    ]
    assert "private-" not in result.output and "alice" not in result.output
