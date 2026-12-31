"""Public article APIs expose only the completed, published source revision."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json
import secrets
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from app.auth import authenticate, create_api_key, queued_owner
from app.jobs import JobManager
from app.stitch import stitch_markdown
from app.store import StorageConfig, Store
from app.tiler import TileSlice
from tests.test_agent_surfaces import _publish_source_fixture
from tests.test_crawl_export import _capture
from tests.test_job_manager import _FIXTURE_TILE_PNG


_REQUESTS = [
    ("POST", "read", {"max_chars": 8192}),
    ("POST", "find", {"query": "42"}),
    ("GET", "extract", None),
    ("GET", "tables/0", None),
    ("GET", "values", None),
    ("GET", "summary", None),
    ("GET", "todos", None),
    ("POST", "queries", {"queries": ["summary"]}),
    ("POST", "cite", {"span": "Invoice 42 is ready."}),
]


@pytest.fixture
def api(tmp_path, monkeypatch):
    from app import main

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", JobManager(store=store))
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            REQUIRE_API_KEY=True,
            API_KEY_HEADER="X-API-Key",
            webhook_secret=secrets.token_urlsafe(32),
        ),
    )
    with store.session() as session:
        alice, _ = create_api_key(session, "author", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "reader", owner="bob", rate_limit=1000)
    job_id = "published-article"
    owner = authenticate(alice, store, main.settings).owner_key
    assert owner is not None
    with queued_owner(owner):
        paths = _capture(store, job_id, "https://example.com/report", owner=owner)
        tile = TileSlice(
            index=0,
            png_bytes=_FIXTURE_TILE_PNG,
            sha256=hashlib.sha256(_FIXTURE_TILE_PNG).hexdigest(),
            width=100,
            height=100,
            scale=1,
            viewport_y_offset=0,
            source_y_offset=0,
            overlap_px=0,
            top_overlap_sha256=None,
            bottom_overlap_sha256=None,
        )
        store.write_tiles(job_id=job_id, tiles=[tile])
        body = (
            "# Résumé 🌍\n\nInvoice 42 is ready.\n\n"
            "| Region | Revenue |\n|---|---|\n| North | $42 |\n\n"
            "- [ ] Check the invoice.\n"
        )
        markdown = stitch_markdown([body], [tile], job_id=job_id).markdown.replace("\n", "\r\n")
        paths.markdown_path.write_bytes(markdown.encode("utf-8"))
        _publish_source_fixture(store, job_id)
    client = TestClient(main.app)
    client.headers["X-API-Key"] = alice
    yield SimpleNamespace(
        store=store,
        client=client,
        paths=paths,
        job_id=job_id,
        alice=alice,
        bob=bob,
        owner=owner,
        markdown=markdown,
        digest=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
    )
    client.close()
    store.engine.dispose()


def _request(api, method, endpoint, body=None, **options):
    return api.client.request(method, f"/jobs/{api.job_id}/{endpoint}", json=body, **options)


@pytest.mark.parametrize("method,endpoint,body", _REQUESTS)
def test_public_article_surfaces_bind_exact_published_unicode_and_crlf_bytes(
    api, method, endpoint, body
):
    response = _request(api, method, endpoint, body)
    assert response.status_code == 200, response.text
    payload = response.json()
    if endpoint == "queries":
        payload = payload["results"]["summary"]
    assert payload["markdown_sha256"] == api.digest
    if endpoint == "read":
        assert payload["source_chars"] == len(api.markdown)
        assert payload["spans"] and all(span["tile_index"] == 0 for span in payload["spans"])
        for span in payload["spans"]:
            assert api.markdown[span["start_char"] : span["end_char"]] == span["quote"]
    elif endpoint == "find":
        assert len(payload["matches"]) == 2
        for match in payload["matches"]:
            assert match["tile_index"] == 0
            assert api.markdown[match["start_char"] : match["end_char"]] == match["quote"]
    elif endpoint == "tables/0":
        assert [[cell["text"] for cell in row] for row in payload["rows"]] == [["North", "$42"]]
    elif endpoint == "extract":
        assert payload["links"][0]["href"] == "https://example.com/next"
        assert [value["text"] for value in payload["values"]] == ["42", "$42"]
    elif endpoint == "summary":
        assert payload["outbound_link_count"] == 1
        assert "Invoice 42 is ready." in payload["summary"]
    elif endpoint == "todos":
        assert payload["todos"] == ["Check the invoice"]
    elif endpoint == "cite":
        assert api.markdown[payload["start_char"] : payload["end_char"]] == "Invoice 42 is ready."
        assert payload["tile_sha256"] == hashlib.sha256(_FIXTURE_TILE_PNG).hexdigest()


@pytest.mark.parametrize("method,endpoint,body", _REQUESTS)
def test_tampered_markdown_cannot_be_adopted_as_a_new_revision_by_any_article_route(
    api, method, endpoint, body
):
    api.paths.markdown_path.write_bytes(api.markdown.replace("42", "99").encode("utf-8"))
    response = _request(api, method, endpoint, body)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "source_mismatch"
    assert "Invoice 99" not in response.text and str(api.paths.root) not in response.text


@pytest.mark.parametrize("method,endpoint,body", _REQUESTS)
def test_unpublished_legacy_artifacts_are_not_labeled_as_grounded_article_results(
    api, method, endpoint, body
):
    manifest = json.loads(api.paths.manifest_path.read_bytes())
    manifest.pop("artifact_sha256")
    api.paths.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with api.store.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE runs SET manifest_sha256=NULL WHERE id=?", (api.job_id,))
    response = _request(api, method, endpoint, body)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "source_unverified"
    # Existing raw artifact access remains available for inspection/recovery.
    downloaded = api.client.get(f"/jobs/{api.job_id}/result.md")
    assert downloaded.status_code == 200 and downloaded.content == api.markdown.encode("utf-8")


@pytest.mark.parametrize(
    "method,endpoint,body",
    [
        ("POST", "read", {}),
        ("POST", "find", {"query": "42"}),
        ("GET", "extract", None),
        ("GET", "summary", None),
    ],
)
@pytest.mark.parametrize("artifact", ["artifact/artifacts.json", "links.json"])
def test_article_source_hints_and_link_counts_cannot_use_changed_evidence(
    api, method, endpoint, body, artifact
):
    path = api.paths.root / artifact
    path.write_bytes(path.read_bytes() + b"\n")
    response = _request(api, method, endpoint, body)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "source_mismatch"


def test_extract_enforces_completion_and_cannot_disclose_another_owners_artifacts(api):
    # The production status writer correctly refuses to downgrade DONE.
    # Seed an active persisted fixture directly for this admission check.
    with api.store.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE runs SET status='CAPTURING',finished_at=NULL WHERE id=?", (api.job_id,)
        )
    pending = _request(api, "GET", "extract")
    assert pending.status_code == 409 and pending.json()["detail"]["code"] == "capture_incomplete"
    foreign = _request(api, "GET", "extract", headers={"X-API-Key": api.bob})
    assert foreign.status_code == 404
    with api.store.engine.begin() as connection:
        connection.exec_driver_sql(
            "DELETE FROM resourceowner WHERE resource=?", (f"job:{api.job_id}",)
        )
    revoked = _request(api, "POST", "read", {})
    assert revoked.status_code == 404


@pytest.mark.parametrize(
    "artifact", ["out.md", "manifest.json", "links.json", "artifact/artifacts.json"]
)
def test_article_source_files_are_bounded_before_parsing(api, artifact):
    path = api.paths.manifest_path if artifact == "manifest.json" else api.paths.root / artifact
    with path.open("wb") as stream:
        stream.truncate(4 * 1024 * 1024 + 1)
    response = _request(api, "POST", "read", {})
    assert response.status_code == 413, response.text
    assert response.json()["detail"]["code"] == "source_too_large"


@pytest.mark.parametrize(
    "arguments",
    [
        ["read"],
        ["find", "42"],
        ["extract"],
        ["extract", "--values"],
        ["extract", "--code"],
        ["summarize"],
        ["todos"],
        ["cite", "Invoice 42 is ready."],
    ],
)
def test_agent_cli_propagates_publication_refusal_without_inventing_source_continuations(
    api, monkeypatch, arguments
):
    from scripts import mdwb_cli

    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(api.client))
    api.paths.markdown_path.write_bytes(api.markdown.replace("42", "99").encode("utf-8"))
    result = CliRunner().invoke(mdwb_cli.cli, ["agent", arguments[0], api.job_id, *arguments[1:]])
    assert result.exit_code == 1, result.output
    envelope = json.loads(result.stdout)
    assert not envelope["ok"] and envelope["diagnostics"]["error"]["code"] == "source_mismatch"
    assert "Invoice 99" not in result.stdout
    assert not any("mdwb agent cite" in action for action in envelope["next_actions"])
