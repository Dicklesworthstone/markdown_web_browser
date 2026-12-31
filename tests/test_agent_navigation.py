"""Agent navigation contracts with recorded HTTP requests and controlled responses."""

from __future__ import annotations

from contextlib import nullcontext
import json
import shlex
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from app.schemas import AgentEnvelope, JobCreateRequest
from scripts import mdwb_cli


DIGEST = "ab" * 32
TARGET = "https://docs.example/guide?edition=2#reading"


def _invoke(monkeypatch, handler, *args):
    with httpx.Client(
        base_url="https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
        result = CliRunner().invoke(mdwb_cli.cli, ["agent", *args])
    assert len(result.stdout.splitlines()) == 1, (result.output, result.exception)
    return result, AgentEnvelope.model_validate_json(result.stdout)


def _link(index, target=TARGET):
    return {
        "index": index,
        "href": "../guide" if target else "#toc",
        "text": "Read 'guide'; $(literal)",
        "source": "both",
        "target_url": target,
    }


def _page(**overrides):
    return {
        "job_id": "source",
        "url": "https://example.org/article",
        "links_sha256": DIGEST,
        "offset": 7,
        "limit": 1,
        "total": 8,
        "next_offset": None,
        "links": [_link(7)],
        "partial": False,
        "warnings": [],
        **overrides,
    }


@pytest.mark.parametrize("arguments", [["capture", TARGET], ["watch", "source"]])
def test_completed_capture_offers_a_runnable_link_listing(monkeypatch, arguments):
    def handler(request):
        if request.url.path == "/jobs/source/navigation":
            assert dict(request.url.params) == {"offset": "0", "limit": "25"}
            return httpx.Response(200, json=_page(offset=0, limit=25, total=1, links=[_link(0)]))
        if request.url.path == "/jobs/source/result.md":
            return httpx.Response(200, text="A captured page")
        assert request.url.path in {"/jobs", "/jobs/source"}
        return httpx.Response(200, json={"id": "source", "url": TARGET, "state": "DONE"})

    result, capture = _invoke(monkeypatch, handler, *arguments)
    assert result.exit_code == 0 and capture.data["markdown"] == "A captured page"
    commands = {shlex.split(command)[2]: shlex.split(command) for command in capture.next_actions}
    assert commands.keys() == {"read", "extract", "summarize", "todos", "links"}
    result, listing = _invoke(monkeypatch, handler, *commands["links"][2:])
    assert result.exit_code == 0 and listing.data["job_id"] == "source"
    (action,) = listing.next_actions
    assert shlex.split(action) == [
        "mdwb",
        "agent",
        "follow",
        "--links-sha256",
        DIGEST,
        "--",
        "source",
        "0",
    ]


def test_local_ocr_policy_survives_capture_watch_links_and_next_capture(monkeypatch):
    admissions = []

    def handler(request):
        if request.url.path == "/jobs":
            payload = JobCreateRequest.model_validate_json(request.content)
            admissions.append(payload)
            assert payload.ocr_policy == "tesseract"
            if len(admissions) == 1:
                assert payload.profile_id == "initial-login"
                return httpx.Response(202, json={"id": "source", "url": TARGET, "state": "QUEUED"})
            assert payload.profile_id is None
            return httpx.Response(202, json={"id": "child", "url": TARGET, "state": "DONE"})
        if request.url.path == "/jobs/source":
            return httpx.Response(200, json={"id": "source", "url": TARGET, "state": "DONE"})
        if request.url.path.endswith("/result.md"):
            return httpx.Response(200, text="Captured with the selected local recognizer")
        assert request.url.path == "/jobs/source/navigation" and request.method == "GET"
        assert "ocr_policy" not in request.url.params
        return httpx.Response(
            200,
            json=_page(
                offset=0,
                limit=int(request.url.params["limit"]),
                total=1,
                links=[_link(0)],
                profile_id="untrusted-source-login",
                ocr_policy="luna",
            ),
        )

    result, pending = _invoke(
        monkeypatch,
        handler,
        "capture",
        TARGET,
        "--ocr-policy",
        "tesseract",
        "--profile",
        "initial-login",
        "--no-wait",
    )
    assert result.exit_code == 2
    (watch,) = pending.next_actions
    assert "--profile" not in shlex.split(watch)
    result, complete = _invoke(monkeypatch, handler, *shlex.split(watch)[2:])
    assert result.exit_code == 0, result.output
    (links,) = [action for action in complete.next_actions if shlex.split(action)[2] == "links"]
    result, page = _invoke(monkeypatch, handler, *shlex.split(links)[2:])
    assert result.exit_code == 0
    (follow,) = page.next_actions
    assert "--profile" not in shlex.split(follow)
    result, child = _invoke(monkeypatch, handler, *shlex.split(follow)[2:])
    assert result.exit_code == 0, result.output
    assert len(admissions) == 2 and child.data["job_id"] == "child"
    (next_links,) = [action for action in child.next_actions if shlex.split(action)[2] == "links"]
    assert shlex.split(next_links) == [
        "mdwb",
        "agent",
        "links",
        "--ocr-policy",
        "tesseract",
        "--",
        "child",
    ]
    assert "untrusted-source-login" not in result.stdout


def test_link_pagination_and_stale_recovery_retain_explicit_navigation_policy(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "GET" and request.url.path == "/jobs/source/navigation"
        assert "ocr_policy" not in request.url.params
        if request.url.params["offset"] == "0":
            return httpx.Response(
                200,
                json=_page(
                    offset=0,
                    limit=1,
                    next_offset=1,
                    links=[_link(0)],
                ),
            )
        return httpx.Response(409, json={"detail": {"code": "stale_links", "message": "Changed"}})

    result, page = _invoke(
        monkeypatch,
        handler,
        "links",
        "source",
        "--limit",
        "1",
        "--ocr-policy",
        "tesseract",
    )
    assert result.exit_code == 0
    continuation, follow = page.next_actions
    for action in (continuation, follow):
        arguments = shlex.split(action)
        assert arguments[arguments.index("--ocr-policy") + 1] == "tesseract"
    result, stale = _invoke(monkeypatch, handler, *shlex.split(continuation)[2:])
    assert result.exit_code == 1 and stale.diagnostics.error.code == "stale_links"
    (restart,) = stale.next_actions
    assert shlex.split(restart) == [
        "mdwb",
        "agent",
        "links",
        "--limit",
        "1",
        "--ocr-policy",
        "tesseract",
        "--",
        "source",
    ]
    assert len(calls) == 2


def test_follow_pdf_annotation_with_page_evidence_and_revision(monkeypatch):
    target = "https://example.org/report%2EPDF?download=1"
    row = {**_link(7, target), "source": "pdf", "pdf_pages": [1, 3]}

    def handler(request):
        if request.method == "POST":
            assert request.url.path == "/jobs"
            assert json.loads(request.content)["capture_mode"] == "auto"
            return httpx.Response(202, json={"id": "child", "url": target, "state": "DONE"})
        if request.url.path == "/jobs/child/result.md":
            return httpx.Response(200, text="Report")
        assert request.url.path == "/jobs/source/navigation"
        if request.url.params.get("source") == "pdf":
            return httpx.Response(200, json=_page(offset=0, limit=25, total=1, links=[row]))
        assert request.url.params["links_sha256"] == DIGEST
        assert request.url.params["offset"] == "7"
        return httpx.Response(200, json=_page(links=[row]))

    result, page = _invoke(monkeypatch, handler, "links", "source", "--source", "pdf")
    assert result.exit_code == 0
    assert page.data["links"][0]["pdf_pages"] == [1, 3]
    (command,) = page.next_actions
    result, followed = _invoke(monkeypatch, handler, *shlex.split(command)[2:])
    assert result.exit_code == 0, result.output
    assert followed.data["markdown"] == "Report"


def test_filtered_pages_keep_scope_and_absolute_follow_indices(monkeypatch):
    query = "'guide'; $(literal)"
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET" and request.url.path == "/jobs/source/navigation"
        assert request.url.params["q"] == query and request.url.params["source"] == "both"
        assert request.url.params["limit"] == "7"
        if len(requests) == 1:
            assert "links_sha256" not in request.url.params and request.url.params["offset"] == "0"
            return httpx.Response(
                200,
                json=_page(
                    offset=0,
                    limit=7,
                    next_offset=7,
                    partial=True,
                    warnings=["Sweep incomplete"],
                    links=[_link(2, None), *(_link(i) for i in [7, 11, 17, 21, 26, 30])],
                ),
            )
        assert request.url.params["links_sha256"] == DIGEST and request.url.params["offset"] == "7"
        return httpx.Response(200, json=_page(limit=7, links=[_link(41, None)]))

    result, page = _invoke(
        monkeypatch,
        handler,
        "links",
        "source",
        "--query",
        query,
        "--source",
        "both",
        "--limit",
        "7",
        "--api-base",
        "https://user:secret@api.example/v1?token=hidden",
    )
    assert result.exit_code == 2 and page.status == "partial" and page.verb == "links"
    assert page.warnings == ["Sweep incomplete"] and page.data["links_sha256"] == DIGEST
    assert "secret" not in result.stdout and "hidden" not in result.stdout
    continuation, *follows = [shlex.split(action) for action in page.next_actions]
    assert continuation[:5] == ["mdwb", "agent", "links", "--api-base", "https://api.example/v1"]
    assert [int(command[-1]) for command in follows] == [7, 11, 17, 21, 26]
    for command in follows:
        assert command[2] == "follow" and command[-2] == "source"
        assert command[command.index("--links-sha256") + 1] == DIGEST
        assert TARGET not in command and query not in command
    result, last = _invoke(monkeypatch, handler, *continuation[2:])
    assert result.exit_code == 0 and last.data["links"][0]["index"] == 41
    assert last.next_actions == [] and len(requests) == 2


def test_follow_waits_for_new_capture_without_inheriting_source_settings(monkeypatch):
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/jobs/source/navigation":
            assert dict(request.url.params) == {"offset": "7", "limit": "1", "links_sha256": DIGEST}
            return httpx.Response(
                200,
                json=_page(
                    url="https://user:source-secret@example.org/article",
                    profile_id="personal-profile",
                ),
            )
        if request.url.path == "/jobs":
            assert JobCreateRequest.model_validate_json(request.content) == JobCreateRequest(
                url=TARGET
            )
            assert request.headers["Idempotency-Key"]
            return httpx.Response(202, json={"id": "child", "url": TARGET, "state": "QUEUED"})
        if request.url.path == "/jobs/child":
            return httpx.Response(200, json={"id": "child", "url": TARGET, "state": "DONE"})
        assert request.url.path == "/jobs/child/read"
        assert json.loads(request.content) == {"start_char": 0, "max_chars": 4}
        return httpx.Response(
            200,
            json={
                "job_id": "child",
                "url": TARGET,
                "markdown_sha256": "c" * 64,
                "source_chars": 9,
                "start_char": 0,
                "max_chars": 4,
                "next_start_char": 4,
                "partial": False,
                "warnings": [],
                "spans": [{"quote": "Read", "start_char": 0, "end_char": 4, "source_line": 1}],
            },
        )

    result, page = _invoke(
        monkeypatch,
        handler,
        "follow",
        "source",
        "7",
        "--links-sha256",
        DIGEST.upper(),
        "--read-chars",
        "4",
        "--poll-interval",
        "0.01",
        "--timeout",
        "5",
    )
    assert result.exit_code == 0, result.output
    assert page.verb == "follow" and page.status == "complete"
    assert "source-secret" not in result.stdout and "personal-profile" not in result.stdout
    assert page.data["source_job_id"] == "source" and page.data["selected_link"] == _link(7)
    assert page.data["job_id"] == "child" and page.data["links_sha256"] == DIGEST
    assert page.data["reading_page"]["spans"][0]["quote"] == "Read"
    assert {shlex.split(cmd)[2] for cmd in page.next_actions} == {
        "read",
        "extract",
        "summarize",
        "todos",
        "links",
    }
    assert all(shlex.split(cmd)[-1] == "child" for cmd in page.next_actions)
    assert calls == [
        ("GET", "/jobs/source/navigation"),
        ("POST", "/jobs"),
        ("GET", "/jobs/child"),
        ("POST", "/jobs/child/read"),
    ]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"job_id": "different"}, "invalid_response"),
        ({"links_sha256": "d" * 64}, "invalid_response"),
        ({"links": [_link(9)]}, "invalid_response"),
        ({"offset": 8, "links": []}, "invalid_response"),
        ({"links": [_link(7, "https://user:secret@docs.example/")]}, "invalid_response"),
        ({"links": [_link(7, "javascript:alert(1)")]}, "invalid_response"),
        ({"links": [_link(7, None)]}, "link_not_navigable"),
        ({"total": 7, "links": []}, "link_not_found"),
    ],
)
def test_follow_refuses_unverified_or_non_navigable_targets_without_admission(
    monkeypatch, changes, code
):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json=_page(**changes))

    result, output = _invoke(
        monkeypatch, handler, "follow", "source", "7", "--links-sha256", DIGEST
    )
    assert result.exit_code == 1 and output.diagnostics.error.code == code
    assert calls == ["GET"] and "secret" not in result.stdout
    assert not any(shlex.split(cmd)[2] == "follow" for cmd in output.next_actions)


@pytest.mark.parametrize(
    "arguments",
    [
        ["links", "source", "--offset", "4"],
        ["links", "source", "--limit", "101"],
        ["links", "source", "--query", "   "],
        ["links", "source", "--source", "unknown"],
        ["follow", "source", "0", "--links-sha256", "not-a-digest"],
        ["follow", "source", "7", "--links-sha256", DIGEST, "--idempotency-key", "bad key"],
        ["follow", "source", "7", "--links-sha256", DIGEST, "--profile", "../private"],
        ["follow", "source", "7", "--links-sha256", DIGEST, "--ocr-policy", "unknown-engine"],
        ["links", "source", "--ocr-policy", "unknown-engine"],
        ["watch", "source", "--ocr-policy", "unknown-engine"],
    ],
)
def test_navigation_validates_before_network(monkeypatch, arguments):
    def forbidden(request):
        pytest.fail("Invalid input must not reach the API")

    result, output = _invoke(monkeypatch, forbidden, *arguments)
    assert result.exit_code == 1 and output.diagnostics.error.code == "invalid_request"


@pytest.mark.parametrize("verb", ["links", "follow"])
def test_stale_link_snapshot_restarts_listing_without_reusing_stale_identity(monkeypatch, verb):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(
            409, json={"detail": {"code": "stale_links", "message": "Link list changed"}}
        )

    args = (
        ["--offset", "7", "--source", "ocr", "--query", "Guide", "--limit", "3"]
        if verb == "links"
        else ["7"]
    )
    result, output = _invoke(monkeypatch, handler, verb, "source", *args, "--links-sha256", DIGEST)
    assert result.exit_code == 1 and output.diagnostics.error.code == "stale_links"
    (action,) = output.next_actions
    restart = shlex.split(action)
    assert restart[:3] == ["mdwb", "agent", "links"] and restart[-1] == "source"
    assert "--offset" not in restart and "--links-sha256" not in restart and calls == ["GET"]
    if verb == "links":
        assert restart[restart.index("--source") + 1] == "ocr"
        assert restart[restart.index("--query") + 1] == "Guide"
        assert restart[restart.index("--limit") + 1] == "3"


def test_follow_permanent_refusal_keeps_selection_without_retrying(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=_page())
        assert request.headers["Idempotency-Key"] == "prior-admission"
        return httpx.Response(
            409, json={"detail": {"code": "idempotency_conflict", "message": "Key in use"}}
        )

    result, refusal = _invoke(
        monkeypatch,
        handler,
        "follow",
        "source",
        "7",
        "--links-sha256",
        DIGEST,
        "--idempotency-key",
        "prior-admission",
    )
    assert result.exit_code == 1 and refusal.diagnostics.error.code == "idempotency_conflict"
    assert requests == ["GET", "POST"] and refusal.next_actions == []
    assert (
        refusal.data["selected_link"] == _link(7)
        and refusal.data["idempotency_key"] == "prior-admission"
    )


@pytest.mark.parametrize(
    "options",
    [
        [],
        [
            "--profile",
            "chosen-login",
            "--ocr-policy",
            "tesseract",
            "--priority",
            "high",
            "--no-cache",
            "--capture-mode",
            "auto",
        ],
    ],
)
def test_follow_recovery_revalidates_link_and_reuses_exact_admission(monkeypatch, options):
    admissions = []
    reads = []
    monkeypatch.setattr(
        mdwb_cli, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda seconds: None)
    )

    def handler(request):
        if request.method == "GET":
            reads.append(dict(request.url.params))
            return httpx.Response(200, json=_page())
        admissions.append((request.headers["Idempotency-Key"], request.content))
        if len(admissions) <= 3:
            raise httpx.ReadError("acknowledgement lost: private-token", request=request)
        return httpx.Response(202, json={"id": "retained", "url": TARGET, "state": "QUEUED"})

    result, lost = _invoke(
        monkeypatch,
        handler,
        "follow",
        "source",
        "7",
        "--links-sha256",
        DIGEST,
        "--no-wait",
        "--read-chars",
        "30",
        "--timeout",
        "8.5",
        "--poll-interval",
        "0.25",
        *options,
    )
    assert result.exit_code == 1 and lost.diagnostics.error.code == "admission_uncertain"
    assert len(admissions) == 3 and "private-token" not in result.stdout
    (recovery,) = lost.next_actions
    args = shlex.split(recovery)
    assert args[2] == "follow" and TARGET not in recovery
    assert "--no-wait" in args and args[args.index("--timeout") + 1] == "8.5"
    assert args[args.index("--poll-interval") + 1] == "0.25"
    assert args[args.index("--idempotency-key") + 1] == lost.data["idempotency_key"]
    submitted = JobCreateRequest.model_validate_json(admissions[0][1])
    if options:
        assert submitted.profile_id == "chosen-login" and submitted.ocr_policy == "tesseract"
        assert submitted.priority == "high" and submitted.reuse_cache is False
        assert submitted.capture_mode == "auto"
    else:
        assert submitted == JobCreateRequest(url=TARGET)
    result, recovered = _invoke(monkeypatch, handler, *args[2:])
    assert result.exit_code == 2 and recovered.data["job_id"] == "retained"
    assert (
        recovered.data["selected_link"] == _link(7) and recovered.data["source_job_id"] == "source"
    )
    assert len(admissions) == 4 and len(set(admissions)) == 1
    assert reads == [{"offset": "7", "limit": "1", "links_sha256": DIGEST}] * 2
    (watch,) = recovered.next_actions
    policy_args = ["--ocr-policy", "tesseract"] if options else []
    assert shlex.split(watch) == [
        "mdwb",
        "agent",
        "watch",
        "--read-chars",
        "30",
        *policy_args,
        "retained",
    ]
    assert "--profile" not in shlex.split(watch)
