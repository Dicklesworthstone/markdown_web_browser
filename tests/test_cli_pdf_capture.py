"""PDF capture options must survive admission, link selection and replay."""

from __future__ import annotations

import json
import shlex

import httpx
import pytest
from typer.testing import CliRunner

from app.schemas import AgentEnvelope, JobCreateRequest, uses_pdf_capture
from scripts import mdwb_cli

TARGET = "https://example.org/report.PDF?download=1"
DIGEST = "ab" * 32


def _serve(monkeypatch, handler):
    def client(*args, **kwargs):
        return httpx.Client(base_url="https://api.example", transport=httpx.MockTransport(handler))

    monkeypatch.setattr(mdwb_cli, "_client", client)


@pytest.mark.parametrize(
    "args, url, expected_mode, pdf",
    [
        ([], TARGET, None, False),
        (["--capture-mode", "screenshot"], TARGET, None, False),
        (["--capture-mode", "auto"], TARGET, "auto", True),
        (["--capture-mode", "auto"], "https://example.org/?name=x.pdf", "auto", False),
        (["--capture-mode", "pdf"], "https://example.org/download", "pdf", True),
    ],
)
def test_fetch_sends_legacy_or_explicit_capture_mode(monkeypatch, args, url, expected_mode, pdf):
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(202, json={"id": "job", "url": url, "state": "QUEUED"})

    _serve(monkeypatch, handler)
    result = CliRunner().invoke(mdwb_cli.cli, ["fetch", url, *args])
    assert result.exit_code == 0, (result.output, result.exception)
    (payload,) = payloads
    assert payload.get("capture_mode") == expected_mode
    assert ("capture_mode" in payload) == (expected_mode is not None)
    parsed = JobCreateRequest.model_validate(payload)
    assert uses_pdf_capture(parsed.url, parsed.capture_mode) is pdf


@pytest.mark.parametrize("command", [["fetch"], ["agent", "capture"]])
@pytest.mark.parametrize("mode", ["pdf", "auto"])
def test_pdf_profile_and_local_ocr_are_admitted(monkeypatch, command, mode):
    received = []

    def handler(request):
        assert request.method == "POST" and request.url.path == "/jobs"
        received.append(JobCreateRequest.model_validate_json(request.content))
        return httpx.Response(202, json={"id": "private-pdf", "url": TARGET, "state": "QUEUED"})

    _serve(monkeypatch, handler)
    waiting = ["--no-wait"] if command == ["agent", "capture"] else []
    result = CliRunner().invoke(
        mdwb_cli.cli,
        [
            *command,
            TARGET,
            "--capture-mode",
            mode,
            "--profile",
            "private",
            "--ocr-policy",
            "tesseract",
            *waiting,
        ],
    )
    if command == ["fetch"]:
        assert result.exit_code == 0, (result.output, result.exception)
    else:
        assert result.exit_code == 2, (result.output, result.exception)
        envelope = AgentEnvelope.model_validate_json(result.stdout)
        assert envelope.status == "partial" and envelope.data["job_id"] == "private-pdf"
    (request,) = received
    assert (request.profile_id, request.ocr_policy, request.capture_mode) == (
        "private",
        "tesseract",
        mode,
    )


@pytest.mark.parametrize("mode", ["pdf", "auto"])
@pytest.mark.parametrize("target", [TARGET, "https://example.org/download?id=private"])
@pytest.mark.parametrize(
    "command", [["capture", TARGET], ["follow", "source", "0", "--links-sha256", DIGEST]]
)
def test_agent_replay_preserves_pdf_mode_profile_policy_and_link_identity(
    monkeypatch, mode, target, command
):
    admissions = []
    reads = []

    def handler(request):
        if request.method == "GET":
            reads.append((request.url.path, request.url.params["links_sha256"]))
            return httpx.Response(
                200,
                json={
                    "job_id": "source",
                    "url": "https://example.org/",
                    "links_sha256": DIGEST,
                    "offset": 0,
                    "limit": 1,
                    "total": 1,
                    "links": [
                        {
                            "index": 0,
                            "text": "Report",
                            "href": target,
                            "source": "dom",
                            "target_url": target,
                        }
                    ],
                },
            )
        admissions.append((request.headers["Idempotency-Key"], request.content))
        if len(admissions) == 1:
            return httpx.Response(202, json={})  # Missing receipt after a successful POST.
        return httpx.Response(202, json={"id": "recovered", "url": target, "state": "QUEUED"})

    _serve(monkeypatch, handler)
    runner = CliRunner()
    selected = ["capture", target] if command[0] == "capture" else command
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "agent",
            *selected,
            "--capture-mode",
            mode,
            "--profile",
            "private",
            "--ocr-policy",
            "tesseract",
            "--no-wait",
        ],
    )
    assert result.exit_code == 1, (result.output, result.exception)
    lost = AgentEnvelope.model_validate_json(result.stdout)
    (retry,) = lost.next_actions
    args = shlex.split(retry)
    assert args[:3] == ["mdwb", "agent", command[0]]
    assert args[args.index("--capture-mode") + 1] == mode
    assert args[args.index("--profile") + 1] == "private"
    assert args[args.index("--ocr-policy") + 1] == "tesseract"
    recovered = runner.invoke(mdwb_cli.cli, args[1:])
    assert recovered.exit_code == 2, (recovered.output, recovered.exception)
    assert AgentEnvelope.model_validate_json(recovered.stdout).data["job_id"] == "recovered"
    assert len(admissions) == 2 and admissions[0] == admissions[1]
    key, body = admissions[0]
    assert key == lost.data["idempotency_key"]
    request = JobCreateRequest.model_validate_json(body)
    assert (
        request.url == target and request.capture_mode == mode and request.profile_id == "private"
    )
    assert request.ocr_policy == "tesseract"
    if command[0] == "follow":
        assert reads == [("/jobs/source/navigation", DIGEST)] * 2
        assert target not in retry


@pytest.mark.parametrize("mode", ["screenshot", "pdf", "auto"])
@pytest.mark.parametrize("command", ["batch", "crawl"])
def test_bulk_recovery_preserves_mode_and_urls(monkeypatch, command, mode):
    admissions = []

    def handler(request):
        assert request.method == "POST" and request.url.path == f"/jobs/{command}"
        admissions.append((request.headers["Idempotency-Key"], request.content))
        return httpx.Response(202, json={})  # Neither response acknowledges a parent ID.

    _serve(monkeypatch, handler)
    urls = [TARGET, "https://example.org/page"]
    targets = ["--url", urls[0], "--url", urls[1]] if command == "batch" else [TARGET]
    args = [command, *targets, "--capture-mode", mode, "--no-watch", "--json"]
    runner = CliRunner()
    first = runner.invoke(mdwb_cli.cli, args)
    assert first.exit_code == 1, (first.output, first.exception)
    output = json.loads(first.stdout)
    assert output["error"]["code"] == "admission_uncertain"
    (retry,) = output["next_actions"]
    replay = runner.invoke(mdwb_cli.cli, shlex.split(retry)[1:])
    assert replay.exit_code == 1
    assert json.loads(replay.stdout)["error"]["code"] == "admission_uncertain"
    assert len(admissions) == 2 and admissions[0] == admissions[1]
    key, content = admissions[0]
    assert key == output["idempotency_key"]
    payload = json.loads(content)
    if command == "batch":
        assert payload["urls"] == urls
    else:
        assert payload["url"] == TARGET
    if mode == "screenshot":
        assert "capture_mode" not in payload and "--capture-mode" not in retry
    else:
        assert payload["capture_mode"] == mode
