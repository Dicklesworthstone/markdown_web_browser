"""Exercise heading selection, duplicate navigation and reading against stored Markdown."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import shlex

from fastapi.testclient import TestClient
import httpx
import pytest
from typer.testing import CliRunner

from app import main
from app.jobs import JobManager
from app.schemas import AgentEnvelope
from app.store import StorageConfig, Store
from scripts import mdwb_cli
from tests.test_agent_surfaces import _publish_source_fixture


TITLE = "--Straße / Café? #1 '$(literal)'"
ARTICLE = (
    f"📚 Prologue\r\n\r\n# {TITLE}\r\nFirst [details](/one)\r\n"
    f"## Related\r\nChild\r\n# {TITLE.upper()}\r\nSecond [details](/two)\r\n"
)
DIGEST = hashlib.sha256(ARTICLE.encode()).hexdigest()


def _invoke(args, code=0):
    result = CliRunner().invoke(mdwb_cli.cli, args)
    assert result.exit_code == code, (result.output, result.exception)
    if args[0] == "agent":
        assert len(result.stdout.splitlines()) == 1
        AgentEnvelope.model_validate_json(result.stdout)
    return json.loads(result.stdout)


def test_jobs_and_agent_navigate_a_real_duplicate_heading(tmp_path, monkeypatch):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "db.sqlite"))
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", JobManager(store=store))
    url = "https://docs.example.org/start"
    store.allocate_run(job_id="guide", url=url, started_at=datetime.now(timezone.utc))
    store.write_manifest(job_id="guide", manifest={"url": url})
    store.write_markdown(job_id="guide", content=ARTICLE)
    store.update_status(job_id="guide", status="DONE")
    _publish_source_fixture(store, "guide")
    client = TestClient(main.app)
    monkeypatch.setattr(mdwb_cli, "_client", lambda *a, **kw: nullcontext(client))
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    try:
        first = _invoke(
            [
                "agent",
                "heading",
                "--api-base",
                "https://user:secret@api.example/v1?token=hidden",
                "--",
                "guide",
                TITLE,
            ]
        )
        assert first["verb"] == "heading" and first["data"]["match_count"] == 2
        assert first["data"]["subsections"][0]["heading"] == "Related"
        assert first["data"]["outbound_links"] == ["https://docs.example.org/one"]
        read, more = [shlex.split(action) for action in first["next_actions"]]
        assert more[-3:] == ["--", "guide", TITLE]
        for action in (read, more):
            assert action[3:5] == ["--api-base", "https://api.example/v1"]
            assert action[action.index("--markdown-sha256") + 1] == DIGEST
        page = _invoke(read[1:])["data"]
        assert page["start_char"] == ARTICLE.index("# ") and page["markdown_sha256"] == DIGEST
        second = _invoke(more[1:])
        selected = _invoke(
            [
                "jobs",
                "headings",
                "--json",
                "--occurrence",
                "1",
                "--markdown-sha256",
                DIGEST.upper(),
                "--",
                "guide",
                TITLE,
            ]
        )
        assert selected == second["data"]
        assert selected["occurrence"] == 1 and selected["body"].startswith("Second")
        assert selected["outbound_links"] == ["https://docs.example.org/two"]
        (last_read,) = second["next_actions"]
        assert _invoke(shlex.split(last_read)[1:])["data"]["start_char"] == ARTICLE.index(
            "# " + TITLE.upper()
        )
        store.write_markdown(job_id="guide", content="# 1 Aim\nOne\n# 2 Aim\nTwo\n")
        _publish_source_fixture(store, "guide")
        one = _invoke(["agent", "heading", "guide", "aim"])
        assert (one["data"]["heading"], one["data"]["match_count"]) == ("1 Aim", 2)
        two = _invoke(shlex.split(one["next_actions"][1])[1:])
        assert (two["data"]["heading"], two["data"]["body"]) == ("2 Aim", "Two")
        store.write_markdown(job_id="guide", content="# Changed")
        _publish_source_fixture(store, "guide")
        for action in (read, more):
            stale = _invoke(action[1:], 1)
            assert stale["diagnostics"]["error"]["code"] == "stale_capture"
            assert stale["data"] == {} and stale["next_actions"] == []
    finally:
        client.close()
        asyncio.run(store.aclose())


@pytest.mark.parametrize(
    "changed",
    [
        {"job_id": "other"},
        {"heading": "Other"},
        {"occurrence": 0},
        {"match_count": 1},
        {"markdown_sha256": "0" * 64},
        {"start_char": 15},
        {"end_char": 8},
        {"body_start_char": None},
    ],
)
def test_heading_never_emits_actions_for_unrelated_or_unlocated_results(monkeypatch, changed):
    def handler(request):
        assert request.url.path == "/jobs/guide/headings/FAQ"
        assert dict(request.url.params) == {"occurrence": "1", "markdown_sha256": DIGEST}
        return httpx.Response(
            200,
            json={
                "job_id": "guide",
                "url": "https://example.org",
                "heading": "FAQ",
                "level": 1,
                "occurrence": 1,
                "match_count": 2,
                "markdown_sha256": DIGEST,
                "body": "untrusted",
                "start_char": 3,
                "body_start_char": 9,
                "end_char": 18,
                **changed,
            },
        )

    with httpx.Client(
        base_url="https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
        error = _invoke(
            [
                "agent",
                "heading",
                "guide",
                "FAQ",
                "--occurrence",
                "1",
                "--markdown-sha256",
                DIGEST,
            ],
            1,
        )
    assert error["diagnostics"]["error"]["code"] == "invalid_response"
    assert error["data"] == {} and error["next_actions"] == []


@pytest.mark.parametrize("option", [["--occurrence", "-1"], ["--markdown-sha256", "bad"]])
def test_agent_rejects_invalid_heading_request_without_contacting_server(monkeypatch, option):
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(None))
    error = _invoke(["agent", "heading", "guide", "FAQ", *option], 1)
    assert error["diagnostics"]["error"]["code"] == "invalid_request"
