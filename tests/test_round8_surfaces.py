"""R8 tests: headings, follow, export, batch queries, metrics, admin cache-invalidate."""

from __future__ import annotations

import pathlib
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.main import app
from app.store import StorageConfig, Store
from tests.test_agent_surfaces import _publish_source_fixture


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_headings_returns_body_for_exact_match(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    def _structured(job_id):
        return {
            "url": "https://x.com",
            "sections": [
                {"level": 1, "heading": "Top", "body": "intro", "anchor": "top"},
                {"level": 2, "heading": "Pricing", "body": "It costs $5.", "anchor": "pricing"},
                {"level": 2, "heading": "Features", "body": "Many things.", "anchor": "features"},
            ],
        }

    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    monkeypatch.setattr(fake_jm, "get_structured_result", _structured)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)

    response = client.get("/jobs/abc/headings/Pricing")
    assert response.status_code == 200
    body = response.json()
    assert body["heading"] == "Pricing"
    assert body["body"] == "It costs $5."
    assert len(body["subsections"]) == 0


def test_headings_404_for_missing(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    calls: list[str] = []

    def _structured(job_id):
        calls.append(job_id)
        return {"url": "", "sections": []}

    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    monkeypatch.setattr(fake_jm, "get_structured_result", _structured)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)
    response = client.get("/jobs/abc/headings/Missing")
    assert response.status_code == 404
    assert calls == ["abc"]


def test_follow_resolves_anchor(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    def _read_md(self, jid):
        return "See [our pricing](https://example.com/pricing#pricing-table)."

    monkeypatch.setattr(type(main_mod.store), "read_markdown", _read_md)
    response = client.get("/jobs/abc/follow", params={"anchor": "pricing-table"})
    assert response.status_code == 200
    body = response.json()
    assert body["resolved_href"] == "https://example.com/pricing#pricing-table"
    assert body["resolved_text"] == "our pricing"


def test_follow_uses_visible_references_and_complete_markdown_destinations(monkeypatch, client):
    import hashlib

    markdown = (
        "`[fake](https://example.org/code#rate)`\n\n"
        "![image](https://example.org/image#rate)\n\n"
        '[**Real** rate][fees] and [Alternative](../a_(b)#rate "Rates").\n\n'
        '[fees]: https://example.org/price_(net)#rate "Annual rate"\n\n'
        "~~~md\n[other](https://example.org/other#rate)\n~~~\n\n"
        "[Local](#r%C3%A9sum%C3%A9)\n\n"
        "## Links Appendix\n<!-- links-appendix: 1 -->\n[duplicate](https://example.org/dup#rate)\n"
    )
    monkeypatch.setattr(type(main_mod.store), "read_markdown", lambda self, jid: markdown)
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    found = client.get("/jobs/abc/follow", params={"anchor": "#rate", "markdown_sha256": digest})
    assert found.status_code == 200
    data = found.json()
    assert data["resolved_href"] == "https://example.org/price_(net)#rate"
    assert data["resolved_text"] == "Real rate"
    assert data["markdown_sha256"] == digest
    assert data["candidates"] == ["../a_(b)#rate"]
    local = client.get("/jobs/abc/follow", params={"anchor": "résumé"})
    assert local.json()["resolved_href"] == "#r%C3%A9sum%C3%A9"
    stale = client.get("/jobs/abc/follow", params={"anchor": "rate", "markdown_sha256": "0" * 64})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_capture"


def test_export_strips_provenance(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    md = "# Title\n\nBody text.\n<!-- source: tile_0000, y=0, sha256=abc -->\nMore body.\n"

    def _read_md(self, jid):
        return md

    monkeypatch.setattr(type(main_mod.store), "read_markdown", _read_md)
    response = client.get("/jobs/abc/export.md")
    assert response.status_code == 200
    body = response.json()
    assert "source: tile_0000" not in body["markdown"]
    assert "More body." in body["markdown"]
    assert body["truncated"] is False


@pytest.mark.parametrize("route", ["export.md", "result.md?raw=true", "result.md/raw"])
def test_clean_markdown_preserves_literal_examples_and_line_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    route: str,
) -> None:
    literal = (
        "    <!-- indented example -->\r\n\r\n"
        "~~~~html\r\n<!-- source: tile_0009, example -->\r\n~~~~\r\n"
        "Inline `<!-- unclosed example` and \\<!-- escaped -->.\r\n"
        '[manual](https://example.org "use <!-- literal -->")\r\n'
    )
    md = literal + "<!-- source: tile_0001, metadata -->  \r\nBody<!-- inline -->\r\n# Next\r\n"
    expected = literal + "Body\r\n# Next\r\n"
    monkeypatch.setattr(type(main_mod.store), "read_markdown", lambda self, jid: md)
    response = client.get(f"/jobs/abc/{route}")
    assert response.status_code == 200
    if route == "export.md":
        assert response.json()["markdown"] == expected
        assert response.json()["char_count"] == len(expected)
        assert client.get("/jobs/abc/export.md?strip_provenance=false").json()["markdown"] == md
    else:
        assert response.text == expected


def test_queries_returns_sections_and_links(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main_mod, "store", store)
    link = {"href": "https://a.com", "text": "A", "source": "dom"}
    store.allocate_run(job_id="abc", url="https://x.com", started_at=datetime.now(timezone.utc))
    store.write_manifest(job_id="abc", manifest={"url": "https://x.com"})
    store.write_markdown(job_id="abc", content="# Top\n\nIntro.\n")
    store.write_links(job_id="abc", links={"anchors": [link]})
    store.update_status(job_id="abc", status="DONE")
    _publish_source_fixture(store, "abc")

    try:
        response = client.post("/jobs/abc/queries", json={"queries": ["sections", "links"]})
    finally:
        store.engine.dispose()
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert [section["heading"] for section in results["sections"]] == ["Top"]
    assert results["links"] == [link]


def test_metrics_cache_returns_shape(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    if hasattr(main_mod.store, "cache_stats"):
        monkeypatch.delattr(type(main_mod.store), "cache_stats", raising=False)
    response = client.get("/metrics/cache")
    assert response.status_code == 200
    body = response.json()
    assert "enabled" in body
    assert body["cache_name"] == "capture"


def test_metrics_queue_returns_shape(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    calls: list[dict[str, int]] = []

    def _list(**kwargs):
        calls.append(kwargs)
        return [
            {"id": "a", "state": "DONE", "created_at": "2026-01-01T00:00:00Z"},
        ], 1

    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    monkeypatch.setattr(fake_jm, "list_jobs", _list)
    fake_jm._watchdog_task = None
    monkeypatch.setattr(fake_jm, "_started_at", None, raising=False)
    fake_jm._tasks = {}
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)
    response = client.get("/metrics/queue")
    assert response.status_code == 200
    body = response.json()
    assert "by_state" in body
    assert isinstance(body["total_completed"], int)
    assert body["total_completed"] == 1
    assert body["last_run_at"] == "2026-01-01T00:00:00Z"
    assert calls == [{"limit": 1}, {"limit": 100_000}]


def test_admin_cache_invalidate_returns_shape(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    response = client.post("/admin/cache/invalidate", params={"url": "https://example.com"})
    assert response.status_code == 200
    body = response.json()
    assert body["url"] == "https://example.com"
    assert "invalidated_at" in body


@pytest.mark.parametrize(
    "cmd",
    [
        ["jobs", "headings", "abc", "Pricing"],
        ["jobs", "follow", "abc", "section-1"],
        ["jobs", "export", "abc"],
        ["admin", "cache-invalidate", "https://example.com"],
    ],
)
def test_r8_cli_subcommands_registered(cmd) -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, cmd + ["--help"])
    assert result.exit_code == 0, f"{' '.join(cmd)} --help failed: {result.output}"


def test_r8_cli_jobs_headings_invokes_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    captured: dict = {}

    def _fake_settings(base=None):
        return type(
            "S",
            (),
            {"base_url": "http://x", "api_key": None, "warning_log_path": pathlib.Path(".")},
        )()

    class _StubClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def get(self, url, params=None):
            import httpx as _hx

            captured["url"] = url
            return _hx.Response(
                200,
                json={
                    "job_id": "abc",
                    "url": "https://x.com",
                    "heading": "Pricing",
                    "anchor": "pricing",
                    "body": "It costs $5.",
                    "body_chars": 10,
                    "subsections": [],
                    "outbound_links": [],
                },
                request=_hx.Request("GET", url),
            )

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["jobs", "headings", "abc", "Pricing"])
    assert result.exit_code == 0
    assert "Pricing" in result.output
    assert "/jobs/abc/headings/Pricing" in captured["url"]


def test_r8_cli_admin_cache_invalidate_invokes_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    captured: dict = {}

    def _fake_settings(base=None):
        return type(
            "S",
            (),
            {"base_url": "http://x", "api_key": None, "warning_log_path": pathlib.Path(".")},
        )()

    class _StubClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def post(self, url, params=None, json=None):
            import httpx as _hx

            assert params is not None
            captured["url"] = url
            captured["params"] = params
            return _hx.Response(
                200,
                json={
                    "url": params.get("url", ""),
                    "removed": False,
                    "invalidated_at": "2026-01-01T00:00:00Z",
                },
                request=_hx.Request("POST", url),
            )

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["admin", "cache-invalidate", "https://example.com"])
    assert result.exit_code == 0
    assert captured["params"]["url"] == "https://example.com"
    assert "/admin/cache/invalidate" in captured["url"]
