"""Replay the exact CLI continuations produced from two stored revisions."""

from contextlib import nullcontext
import shlex

import httpx
import pytest
from typer.testing import CliRunner

from app.schemas import AgentEnvelope
from scripts import mdwb_cli
from tests import test_grounded_diff


saved_captures = test_grounded_diff.captures


def run(*args, exit_code=0):
    result = CliRunner().invoke(mdwb_cli.cli, ["agent", *args])
    assert result.exit_code == exit_code, (result.output, result.exception)
    assert len(result.stdout.splitlines()) == 1
    envelope = AgentEnvelope.model_validate_json(result.stdout)
    assert envelope.verb == args[0]
    return envelope


def test_cli_compare_and_follow_pinned_actions(saved_captures, monkeypatch):
    store, client, save, _ = saved_captures
    stable = "# Plan\nBasic\n# Plan\n"
    save("a", stable + "Fee was €5\n# Closed\nOld")
    save("b", stable + "Fee is €8 'today' $(literal)\n# Open\nNew")
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    discovery = client.get("/schema").json()
    assert "POST /jobs/{id}/diff" in discovery["endpoints"]["artifacts"]
    assert any(name.startswith("mdwb agent diff ") for name in discovery["cli"])
    page = run(
        "diff",
        "a",
        "b",
        "--limit",
        "1",
        "--api-base",
        "https://user:secret@api.example/path?token=secret",
    )
    assert page.status == "complete" and page.data["total"] == 3
    assert page.data["sections"][0]["occurrence"] == 1
    assert not page.data["links_a_only"] and not page.data["links_b_only"]
    assert all(
        "secret" not in action and "https://api.example/path" in action
        for action in page.next_actions
    )
    resume, read_a, cite_a, read_b, cite_b = [
        shlex.split(action)[2:] for action in page.next_actions
    ]
    assert resume[0] == "diff" and "--offset" in resume
    for job, read, cite in (("a", read_a, cite_a), ("b", read_b, cite_b)):
        source = page.data["sections"][0][f"{job}_source"]
        digest = page.data[f"{job}_markdown_sha256"]
        assert digest in resume and digest in read and digest in cite
        assert read[-1] == job and cite[-2:] == [job, source["quote"]]
        article = run(*read)
        assert article.data["spans"][0]["quote"].startswith(source["quote"])
        verified = run(*cite, exit_code=2)
        assert verified.data["span"] == source["quote"]
        assert verified.data["start_char"] == source["start_char"]
        assert verified.data["tile_index"] == 0
    second = run(*resume)
    assert second.data["offset"] == 1 and second.data["sections"][0]["state"] == "added"
    assert len(second.next_actions) == 3
    removed = run(*shlex.split(second.next_actions[0])[2:])
    assert removed.data["sections"][0]["state"] == "removed"
    assert removed.data["next_offset"] is None and len(removed.next_actions) == 2
    store.write_markdown(job_id="b", content="Changed again", index_sections=False)
    stale = run(*resume, exit_code=1)
    assert stale.diagnostics.error and stale.diagnostics.error.code == "stale_capture"
    assert stale.diagnostics.error.http_status == 409 and stale.next_actions == []


def test_partial_comparison_and_unverified_sources(saved_captures, monkeypatch):
    _, client, save, _ = saved_captures
    save("a", "# Stable\nOriginal\n# Change\nFirst", tiled=False)
    save(
        "b",
        "# Stable\nOriginal\n# Change\nSecond",
        tiled=False,
        validation_failures=["OCR incomplete"],
    )
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    page = run("diff", "a", "b", "--all-sections", "--limit", "1", exit_code=2)
    assert page.status == "partial" and page.warnings
    assert page.data["sections"][0]["state"] == "unchanged"
    (next_page,) = page.next_actions
    assert "--all-sections" in next_page
    final = run(*shlex.split(next_page)[2:], exit_code=2)
    assert [shlex.split(action)[2] for action in final.next_actions] == ["read", "read"]
    same = run("diff", "a", "a")
    assert same.data["total"] == 0 and not same.next_actions


@pytest.mark.parametrize(
    "args",
    [
        ("--offset", "1"),
        ("--limit", "101"),
        ("--offset", "-1"),
        ("--a-markdown-sha256", "bad"),
    ],
)
def test_bad_page_options_return_an_agent_error(args):
    error = run("diff", "a", "b", *args, exit_code=1)
    assert error.diagnostics.error and error.diagnostics.error.code == "invalid_request"


def test_mismatched_revision_never_generates_actions(saved_captures, monkeypatch):
    _, client, save, _ = saved_captures
    save("a", "Old")
    save("b", "New")
    page = client.post(
        "/jobs/a/diff",
        json={
            "other_job_id": "b",
            "limit": 10,
            "changes_only": True,
            "include_links": False,
        },
    ).json()
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=page))
    with httpx.Client(base_url="https://api.example", transport=transport) as fake:
        monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(fake))
        result = run("diff", "a", "b", "--b-markdown-sha256", "0" * 64, exit_code=1)
    assert result.diagnostics.error and result.diagnostics.error.code == "invalid_response"
    assert not result.next_actions and not result.data
