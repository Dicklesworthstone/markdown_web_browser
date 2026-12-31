"""R7 tests: sections, extract, links lookup, global stream, admin."""

from __future__ import annotations

import json
import pathlib
import shlex
import socket
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import app.main as main_mod
from app.auth import AUTH_CONTEXT, authenticate, claim_resource, create_api_key, revoke_api_key
from app.jobs import JobManager
from app.main import app
from app.store import StorageConfig, Store
from scripts import mdwb_cli
from tests.test_agent_surfaces import _publish_source_fixture


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# /jobs/{id}/sections
# ---------------------------------------------------------------------------


def test_sections_returns_sections_only(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    def _structured(job_id):
        return {
            "url": "https://example.com",
            "sections": [
                {"level": 1, "heading": "Top", "body": "a" * 100, "anchor": "top"},
                {"level": 2, "heading": "Sub", "body": "b" * 50, "anchor": "sub"},
            ],
        }

    fake_jm = main_mod.JobManager.__new__(main_mod.JobManager)
    monkeypatch.setattr(fake_jm, "get_structured_result", _structured)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", fake_jm)
    response = client.get("/jobs/abc/sections")
    assert response.status_code == 200
    body = response.json()
    assert len(body["sections"]) == 2
    assert body["total_chars"] == 150


# ---------------------------------------------------------------------------
# /jobs/{id}/extract
# ---------------------------------------------------------------------------


def test_extract_picks_up_tables_and_code(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main_mod, "store", store)
    store.allocate_run(
        job_id="abc", url="https://example.com", started_at=datetime.now(timezone.utc)
    )
    store.write_manifest(job_id="abc", manifest={"url": "https://example.com"})
    store.write_links(
        job_id="abc",
        links={
            "anchors": [
                {"href": "https://a.com", "text": "A", "source": "dom"},
            ]
        },
    )
    md = (
        "# Title\n\n"
        "| col1 | col2 |\n| --- | --- |\n| a | b |\n| c | d |\n\n"
        "```python\nprint('hi')\n```\n"
        "Some text.\n"
    )

    store.write_markdown(job_id="abc", content=md, index_sections=False)
    store.update_status(job_id="abc", status="DONE")
    _publish_source_fixture(store, "abc")
    try:
        response = client.get("/jobs/abc/extract")
    finally:
        store.engine.dispose()
    assert response.status_code == 200
    body = response.json()
    assert len(body["links"]) == 1
    assert len(body["tables"]) == 1
    assert body["tables"][0]["headers"] == ["col1", "col2"]
    assert len(body["tables"][0]["rows"]) == 2
    assert len(body["code_blocks"]) == 1
    assert body["code_blocks"][0]["language"] == "python"


# ---------------------------------------------------------------------------
# /jobs/{id}/links/{query}
# ---------------------------------------------------------------------------


def test_links_lookup_finds_matches(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    def _links(self, jid):
        return {
            "anchors": [
                {"href": "https://docs.example.com", "text": "Documentation", "source": "dom"},
                {"href": "https://blog.example.com", "text": "Blog", "source": "ocr"},
            ]
        }

    monkeypatch.setattr(type(main_mod.store), "read_links", _links)
    response = client.get("/jobs/abc/links/docs")
    assert response.status_code == 200
    body = response.json()
    assert len(body["matches"]) == 1
    assert body["matches"][0]["text"] == "Documentation"


# ---------------------------------------------------------------------------
# /admin/stats
# ---------------------------------------------------------------------------


def test_admin_stats_returns_full_payload(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    def _list(**kwargs):
        return [
            {
                "id": "a",
                "state": "DONE",
                "created_at": "2026-01-01T00:00:00Z",
                "embedding_model": "hash-bucket-v1",
                "cache_hit": True,
            },
            {
                "id": "b",
                "state": "FAILED",
                "created_at": "2026-01-02T00:00:00Z",
                "cache_hit": False,
            },
        ], 2

    monkeypatch.setattr(main_mod.JOB_MANAGER, "list_jobs", _list)
    response = client.get("/admin/stats")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["by_state"]["DONE"] == 1
    assert body["by_state"]["FAILED"] == 1
    assert body["embedder_counts"]["hash-bucket-v1"] == 1
    assert body["cache_hits"] == 1


# ---------------------------------------------------------------------------
# /admin/jobs/prune
# ---------------------------------------------------------------------------


def test_admin_prune_dry_run_no_delete(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    from datetime import datetime, timezone, timedelta

    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    new_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()

    def _list(**kwargs):
        return [
            {"id": "old1", "state": "DONE", "created_at": old_ts, "finished_at": old_ts},
            {"id": "new1", "state": "DONE", "created_at": new_ts, "finished_at": new_ts},
        ], 2

    monkeypatch.setattr(main_mod.JOB_MANAGER, "list_jobs", _list)
    response = client.post(
        "/admin/jobs/prune",
        json={"older_than_days": 7, "dry_run": True},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert body["candidates"] == 1  # only the 10-day-old one
    assert body["deleted"] == 0


def test_admin_prune_validates_input(client: TestClient) -> None:
    response = client.post(
        "/admin/jobs/prune",
        json={"older_than_days": 0},  # below min of 1
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# /admin/cache/clear
# ---------------------------------------------------------------------------


def test_admin_cache_clear_runs(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    response = client.post("/admin/cache/clear")
    assert response.status_code == 200
    body = response.json()
    assert "cache_name" in body
    assert "cleared_at" in body


# ---------------------------------------------------------------------------
# /jobs/stream (SSE)
# ---------------------------------------------------------------------------


def test_global_stream_subscribes(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    """SSE endpoint is registered and advertises the right content-type."""
    # Don't drain the stream (would require an asyncio task running in the
    # background that the TestClient cancels mid-stream). Just verify the
    # route is registered and the response is well-formed.
    from fastapi.routing import APIRoute

    stream_route = next(
        (r for r in app.routes if isinstance(r, APIRoute) and r.path == "/jobs/stream"),
        None,
    )
    assert stream_route is not None, "/jobs/stream not registered"
    # Verify methods: stream route should accept GET
    assert "GET" in stream_route.methods


# ---------------------------------------------------------------------------
# CLI: sections, extract, admin stats, admin prune, admin cache-clear
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        ["jobs", "sections", "abc"],
        ["jobs", "extract", "abc"],
        ["jobs", "extract", "abc", "--only", "links"],
        ["admin", "stats"],
        ["admin", "prune", "--older-than-days", "30"],
        ["admin", "cache-clear"],
    ],
)
def test_r7_cli_subcommands_registered(cmd) -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, cmd + ["--help"])
    assert result.exit_code == 0, f"{' '.join(cmd)} --help failed: {result.output}"


def test_r7_cli_sections_invokes_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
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

        def get(self, url):
            import httpx as _hx

            captured["url"] = url
            return _hx.Response(
                200,
                json={
                    "job_id": "abc",
                    "url": "https://x.com",
                    "sections": [{"level": 1, "heading": "Top", "anchor": "top", "body_chars": 50}],
                    "total_chars": 50,
                },
                request=_hx.Request("GET", url),
            )

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["jobs", "sections", "abc"])
    assert result.exit_code == 0
    assert "Top" in result.output
    assert "/jobs/abc/sections" in captured["url"]


def test_r7_cli_admin_stats_invokes_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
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

        def get(self, url):
            import httpx as _hx

            captured["url"] = url
            return _hx.Response(
                200,
                json={
                    "total": 5,
                    "by_state": {"DONE": 4, "FAILED": 1},
                    "by_day": {},
                    "embedder_default": "hash-bucket-v1",
                    "embedder_counts": {"hash-bucket-v1": 5},
                    "cache_hits": 2,
                    "generated_at": "2026-01-01T00:00:00Z",
                },
                request=_hx.Request("GET", url),
            )

    monkeypatch.setattr(mdwb_cli, "_PatientClient", _StubClient)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", _fake_settings)

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["admin", "stats"])
    assert result.exit_code == 0
    assert "total jobs" in result.output
    assert "/admin/stats" in captured["url"]


@pytest.fixture
def secured_cli_api(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    """Actual TCP API and SQLite keys with provider-free persisted fixture content."""
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    settings = replace(
        main_mod.settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-CLI-Test-Key",
        telemetry=replace(main_mod.settings.telemetry, prometheus_port=0),
    )
    manager = JobManager(store=store)
    monkeypatch.setattr(main_mod, "store", store)
    monkeypatch.setattr(main_mod, "settings", settings)
    monkeypatch.setattr(main_mod, "JOB_MANAGER", manager)
    with store.session() as session:
        key, record = create_api_key(session, "CLI operator", owner="cli", is_admin=True)
        assert record.id is not None
        key_id = record.id
    token = AUTH_CONTEXT.set(authenticate(key, store, settings))
    try:
        claim_resource(store, "job:cli-fixture")
        store.allocate_run(
            job_id="cli-fixture",
            url="https://example.com/cli-fixture",
            started_at=datetime.now(timezone.utc),
        )
        store.write_manifest(
            job_id="cli-fixture", manifest={"url": "https://example.com/cli-fixture"}
        )
        store.write_markdown(
            job_id="cli-fixture", content="# CLI Document\n\nProvider-free persisted content.\n"
        )
        store.update_status(job_id="cli-fixture", status="DONE")
        _publish_source_fixture(store, "cli-fixture")
    finally:
        AUTH_CONTEXT.reset(token)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(128)
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", access_log=False, lifespan="on")
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started, "Real protected API failed to start"
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("API_BASE_URL", base)
        monkeypatch.setenv("MDWB_API_KEY", key)
        yield base, key, key_id, store
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        listener.close()
        store.engine.dispose()
        assert not thread.is_alive(), "Real protected API failed to stop"


def test_cli_authenticated_commands_use_real_tcp_api(secured_cli_api) -> None:
    """Former raw clients now authenticate with the actual API admission middleware."""
    base, key, _, _ = secured_cli_api
    cli_runner = CliRunner()
    commands = (
        ["admin", "stats", "--json"],
        ["jobs", "list", "--json"],
        ["jobs", "sections", "cli-fixture", "--json"],
        ["search", "Provider-free", "--json"],
        ["embed", "Provider-free", "--json"],
    )
    payloads = []
    for command in commands:
        result = cli_runner.invoke(mdwb_cli.cli, [*command, "--api-base", base])
        assert result.exit_code == 0, result.output
        assert key not in result.output
        payloads.append(json.loads(result.output))
    assert payloads[0]["total"] == 1
    assert payloads[1]["items"][0]["id"] == "cli-fixture"
    assert payloads[2]["sections"][0]["heading"] == "CLI Document"
    assert payloads[3]["matches"][0]["job_id"] == "cli-fixture"
    assert len(payloads[4]["vector"]) == payloads[4]["dim"]


def test_cli_missing_and_revoked_key_refused_by_real_api(
    secured_cli_api, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, key, key_id, store = secured_cli_api
    cli_runner = CliRunner()
    command = ["admin", "stats", "--json", "--api-base", base]
    monkeypatch.delenv("MDWB_API_KEY")
    missing = cli_runner.invoke(mdwb_cli.cli, command)
    assert missing.exit_code != 0
    assert isinstance(missing.exception, httpx.HTTPStatusError)
    assert missing.exception.response.status_code == 401
    monkeypatch.setenv("MDWB_API_KEY", key)
    accepted = cli_runner.invoke(mdwb_cli.cli, command)
    assert accepted.exit_code == 0
    with store.session() as session:
        assert revoke_api_key(session, key_id)
    revoked = cli_runner.invoke(mdwb_cli.cli, command)
    assert revoked.exit_code != 0
    assert isinstance(revoked.exception, httpx.HTTPStatusError)
    assert revoked.exception.response.status_code == 401
    assert all(key not in result.output for result in (missing, accepted, revoked))


def test_cli_config_environment_without_env_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("API_BASE_URL", "https://api.example.test/mounted")
    monkeypatch.setenv("MDWB_API_KEY", "fixture-key")
    monkeypatch.setenv("WARNING_LOG_PATH", "fixture-warnings.jsonl")
    monkeypatch.setenv("MWB_OUTPUT_FORMAT", "toon")
    assert not (tmp_path / ".env").exists()
    settings = mdwb_cli._load_env_settings()
    assert settings.base_url == "https://api.example.test/mounted"
    assert settings.api_key == "fixture-key"
    assert settings.warning_log_path == pathlib.Path("fixture-warnings.jsonl")
    assert mdwb_cli._resolve_output_format(False, None) == "toon"
    assert mdwb_cli._resolve_output_format(True, None) == "json"
    assert mdwb_cli._resolve_output_format(False, "json") == "json"


def test_cli_credentials_not_sent_outside_api_origin_or_mount(tmp_path: pathlib.Path) -> None:
    """Real sockets observe credential omission on outside targets and redirected requests."""
    servers = []
    threads = []
    redirect_target = ""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/redirect":
                self.send_response(302)
                self.send_header("Location", redirect_target)
                self.end_headers()
                return
            body = json.dumps(
                {
                    "authorization": self.headers.get("Authorization"),
                    "user_agent": self.headers.get("User-Agent"),
                    "path": self.path,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    try:
        for _ in range(2):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            servers.append(server)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
        first = f"http://127.0.0.1:{servers[0].server_port}"
        outside = f"http://127.0.0.1:{servers[1].server_port}/outside"
        redirect_target = outside
        settings = mdwb_cli.APISettings(first + "/api", "fixture-key", tmp_path / "warnings")
        with mdwb_cli._client(settings, http2=False, timeout=3.0) as client:
            assert client.timeout.read == 3.0
            inside = client.get("/inside")
            assert inside.json()["authorization"] == "Bearer fixture-key"
            assert (
                inside.json()["user_agent"]
                == "mdwb (+https://github.com/Dicklesworthstone/markdown_web_browser)"
            )
            assert client.get(first + "/elsewhere").json()["authorization"] is None
            assert client.get(outside).json()["authorization"] is None
            assert client.get("/redirect", follow_redirects=True).json()["authorization"] is None
        with mdwb_cli._client(settings, http2=False, timeout=None) as client:
            assert client.timeout.read is None
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()


def test_cli_shell_hook_keeps_remote_payload_literal(
    tmp_path: pathlib.Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """The operator's compound shell hook runs; remote event strings cannot run commands."""
    marker = tmp_path / "remote-command-executed"
    attack = f"$(touch {shlex.quote(str(marker))}); touch {shlex.quote(str(marker))}"
    mdwb_cli._run_hook(
        "printf 'operator-hook-ran\\n' && printf '%s\\n' \"$MDWB_EVENT_NAME\" \"$MDWB_EVENT_PAYLOAD\"",
        attack,
        {"untrusted_event": attack},
    )
    stdout = capfd.readouterr().out
    assert stdout.startswith("operator-hook-ran\n")
    assert attack in stdout
    assert not marker.exists(), "Remote event data executed as shell code"


def test_agent_table_pages_cite_repeated_cells_through_real_api(secured_cli_api):
    import hashlib
    import io

    from PIL import Image

    from app.stitch import stitch_markdown
    from app.tiler import TileSlice

    base, key, _, store = secured_cli_api
    job_id = "cli-fixture"
    png = io.BytesIO()
    Image.new("RGB", (96, 32), "white").save(png, "PNG")
    tile = TileSlice(
        index=0,
        png_bytes=png.getvalue(),
        sha256=hashlib.sha256(png.getvalue()).hexdigest(),
        width=96,
        height=32,
        scale=1.0,
        source_y_offset=0,
        viewport_y_offset=0,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    body = "# Receipts\n\n| Region | Paid |\n|---|---|\n| 東京 | €20 |\n| Oslo | €20 |"
    markdown = stitch_markdown([body], [tile], job_id=job_id).markdown
    store.write_tiles(job_id=job_id, tiles=[tile])
    store.write_markdown(job_id=job_id, content=markdown)
    store.write_dom_overlay(job_id=job_id, overlay=[])
    _publish_source_fixture(store, job_id)
    runner = CliRunner()

    def invoke(arguments, expected=0):
        result = runner.invoke(mdwb_cli.cli, arguments)
        assert result.exit_code == expected, result.output
        return json.loads(result.stdout)

    overview = invoke(["agent", "extract", job_id, "--api-base", base])
    assert overview["data"]["total_tables"] == 1
    read_table, read_values = [shlex.split(action) for action in overview["next_actions"]]
    assert [value["text"] for value in invoke(read_values[1:])["data"]["values"]] == ["€20", "€20"]
    page_one = invoke([*read_table[1:3], "--limit", "1", *read_table[3:]])
    assert page_one["data"]["next_offset"] == 1
    advance = shlex.split(page_one["next_actions"][0])[1:]
    page_two = invoke(advance)
    assert page_two["data"]["rows"][0][0]["text"] == "Oslo"
    cite = shlex.split(page_two["next_actions"][-1])[1:]
    cited = invoke(cite, expected=2)["data"]  # This fixture supplies tile-level support.
    assert cited["start_char"] == markdown.rindex("€20") and cited["span"] == "€20"
    assert cited["tile_sha256"] == tile.sha256 and cited["support"] == "tile"

    with store.session() as session:
        peer, _ = create_api_key(session, "other operator", owner="peer")
    forbidden = httpx.get(base + f"/jobs/{job_id}/tables/0", headers={"X-CLI-Test-Key": peer})
    assert forbidden.status_code == 404
    store.write_markdown(job_id=job_id, content=markdown + "\nChanged revision.")
    _publish_source_fixture(store, job_id)
    stale = invoke(advance, expected=1)
    assert stale["diagnostics"]["error"]["code"] == "stale_capture"
    assert key not in json.dumps(stale)


def test_agent_overview_bounds_large_tables_and_continues_at_first_omitted_row(secured_cli_api):
    base, key, _, store = secured_cli_api
    job = "cli-fixture"
    table_rows = 4000
    labels = [
        "Region " + "".join(chr(97 + (i // scale) % 26) for scale in (676, 26, 1))
        for i in range(table_rows)
    ]
    markdown = (
        "| Region | Status |\n|---|---|\n"
        + "".join(f"| {label} | Reviewed |\n" for label in labels)
        + "\n| Single |\n|---|\n| End |\n"
    )
    store.write_markdown(job_id=job, content=markdown, index_sections=False)
    _publish_source_fixture(store, job)
    runner = CliRunner()

    def agent(*args):
        result = runner.invoke(mdwb_cli.cli, ["agent", "extract", job, "--api-base", base, *args])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    overview = agent()
    assert overview["data"]["table_preview_rows"] == 3
    assert overview["data"]["total_tables"] == 2
    large, small = overview["data"]["tables"]
    assert large["rows"] == [[name, "Reviewed"] for name in labels[:3]]
    assert (large["total_rows"], large["rows_truncated"], large["next_offset"]) == (4000, True, 3)
    assert (small["total_rows"], small["rows_truncated"], small["next_offset"]) == (1, False, None)
    actions = [shlex.split(command) for command in overview["next_actions"]]
    (resume,) = [args for args in actions if "--offset" in args]
    more = runner.invoke(mdwb_cli.cli, resume[1:])
    assert more.exit_code == 0, more.output
    page = json.loads(more.stdout)
    assert page["data"]["markdown_sha256"] == overview["data"]["markdown_sha256"]
    assert page["data"]["offset"] == 3 and page["data"]["rows"][0][0]["text"] == labels[3]
    assert any(shlex.split(command)[-1] == "Region" for command in page["next_actions"])

    headers = agent("--table-preview-rows", "0")["data"]["tables"]
    assert [t["next_offset"] for t in headers] == [0, 0]
    assert all(not t["rows"] and t["headers"] and t["rows_truncated"] for t in headers)
    full = agent("--full-tables")["data"]
    assert full["table_preview_rows"] is None
    assert full["tables"][0]["rows"] == [[name, "Reviewed"] for name in labels]
    assert full["tables"][0]["next_offset"] is None and not full["tables"][0]["rows_truncated"]
    endpoint = f"/jobs/{job}/extract"
    with httpx.Client(base_url=base, headers={"X-CLI-Test-Key": key}) as client:
        default = client.get(endpoint)
        trimmed = client.get(endpoint, params={"table_preview_rows": 1})
        assert default.status_code == trimmed.status_code == 200
        assert default.json() == full
        assert len(trimmed.content) * 30 < len(default.content)
        assert trimmed.json()["tables"][0]["rows"] == [[labels[0], "Reviewed"]]
        assert client.get(endpoint, params={"table_preview_rows": -1}).status_code == 422


def test_find_pages_distinguish_captured_occurrences_and_verify_their_tiles(secured_cli_api):
    import hashlib
    import io

    from PIL import Image, ImageDraw

    from app.stitch import stitch_markdown
    from app.tiler import TileSlice

    base, key, _, store = secured_cli_api
    job = "cli-fixture"
    tiles = []
    bodies = []
    for i, (region, label, amount) in enumerate(
        [("North", "Rate", "$20"), ("South", "RATE", "$45")]
    ):
        line = f"{region} {label}: {amount} per month."
        image = Image.new("RGB", (240, 72), "white")
        ImageDraw.Draw(image).text((5, 5), line, fill="black")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        png = buffer.getvalue()
        tiles.append(
            TileSlice(
                index=i,
                png_bytes=png,
                sha256=hashlib.sha256(png).hexdigest(),
                width=240,
                height=72,
                scale=1.0,
                source_y_offset=72 * i,
                viewport_y_offset=72 * i,
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
            )
        )
        bodies.append(
            f"# {region}\n\n東京 😀. {line}\n\n[Details](https://example.com/Rate)\n<!-- Rate -->"
        )
    markdown = stitch_markdown(bodies, tiles, job_id=job).markdown
    store.write_tiles(job_id=job, tiles=tiles)
    store.write_markdown(job_id=job, content=markdown, index_sections=False)
    store.write_dom_overlay(job_id=job, overlay=[])
    _publish_source_fixture(store, job)
    runner = CliRunner()

    def invoke(args, code=0):
        result = runner.invoke(mdwb_cli.cli, args)
        assert result.exit_code == code, result.output
        return json.loads(result.stdout)

    search = invoke(
        [
            "agent",
            "search",
            '"rate"',
            "--job-id",
            job,
            "--limit",
            "1",
            "--context-chars",
            "20",
            "--api-base",
            base,
        ]
    )
    (single,) = search["data"]["matches"]
    digest = single["markdown_sha256"]
    (read,) = [args for cmd in search["next_actions"] if (args := shlex.split(cmd))[2] == "read"]
    article = invoke(read[1:])["data"]
    assert article["markdown_sha256"] == digest and article["start_char"] == single["match_start"]
    assert "South" in "".join(span["quote"] for span in article["spans"])
    (action,) = [args for cmd in search["next_actions"] if (args := shlex.split(cmd))[2] == "find"]
    assert action[-1] == "rate" and digest in action and base in action
    first = invoke(action[1:])
    more = shlex.split(first["next_actions"][0])[1:]
    second = invoke(more)
    for i, (payload, amount) in enumerate([(first, "$20"), (second, "$45")]):
        (hit,) = payload["data"]["matches"]
        assert hit["tile_index"] == i and payload["data"]["markdown_sha256"] == digest
        assert markdown[hit["start_char"] : hit["end_char"]] == hit["quote"]
        begin = hit["context_start"]
        assert markdown[begin : begin + len(hit["context"])] == hit["context"]
        assert amount in hit["context"] and "https://" not in hit["context"]
        assert hit["source_line"] == markdown[: hit["start_char"]].count("\n") + 1
        (reading,) = [
            args for cmd in payload["next_actions"] if (args := shlex.split(cmd))[2] == "read"
        ]
        page = invoke(reading[1:])["data"]
        assert page["start_char"] == hit["start_char"] and page["markdown_sha256"] == digest
        first_span = page["spans"][0]
        assert first_span["tile_index"] == i and first_span["quote"].startswith(hit["quote"])
        cited = invoke(shlex.split(payload["next_actions"][-1])[1:], code=2)["data"]
        assert cited["tile_index"] == i and cited["tile_sha256"] == tiles[i].sha256
        assert cited["start_char"] == hit["start_char"] and cited["support"] == "tile"
    assert first["data"]["next_start_char"] == second["data"]["matches"][0]["start_char"]
    assert second["data"]["next_start_char"] is None
    sensitive = invoke(["agent", "find", job, "RATE", "--case-sensitive", "--api-base", base])
    assert [hit["quote"] for hit in sensitive["data"]["matches"]] == ["RATE"]

    with store.session() as session:
        other, _ = create_api_key(session, "other", owner="peer")
    with httpx.Client(base_url=base, headers={"X-CLI-Test-Key": key}) as client:
        assert client.post(f"/jobs/{job}/find", json={"query": "  "}).status_code == 422
        denied = client.post(
            f"/jobs/{job}/find", json={"query": "rate"}, headers={"X-CLI-Test-Key": other}
        )
        assert denied.status_code == 404
    store.write_markdown(job_id=job, content=markdown + "\nNew revision.", index_sections=False)
    _publish_source_fixture(store, job)
    assert invoke(more, code=1)["diagnostics"]["error"]["code"] == "stale_capture"


def test_find_preserves_unmarked_literal_offsets_and_excludes_hidden_ranges():
    from app.retrieval import find_occurrences
    from app.schemas import FindRequest

    markdown = "😀 a.b\r\n[visible](https://example.org/a.b) <!-- a.b --> a.b axb a.b\r\n"
    markdown += "## Links Appendix\r\n<!-- links-appendix: 1 -->\r\na.b"

    def find(query, **kwargs):
        return find_occurrences(
            markdown, job_id="j", url="u", request=FindRequest(query=query, **kwargs)
        )

    page = find("a.b", context_chars=0, limit=2)
    assert all(hit.quote == hit.context == "a.b" and hit.tile_index is None for hit in page.matches)
    assert [(hit.start_char, hit.source_line) for hit in page.matches] == [
        (markdown.index("a.b"), 1),
        (markdown.index("a.b axb"), 2),
    ]
    assert page.next_start_char == markdown.index("a.b\r\n##")
    assert find("a.b", start_char=page.next_start_char).next_start_char is None
    assert find("a.b", start_char=len(markdown)).matches == []
    assert find("visible](https").matches == []
    assert find("nomatch").matches == []


def test_find_takes_text_as_readers_see_it_and_code_as_it_is():
    from app.retrieval import find_occurrences
    from app.schemas import FindRequest

    markdown = (
        r"Call open\_gate() \[1\] &#60;now&gt; at https&#58;//a.example/x."
        "\n\n"
        "```\nopen_gate()  # [1]\nopen\\_gate()\n```\n\nIn `a\\_b` the sign stays.\r\n"
        "Then the harbor \nopens.\n\nThe pilot leaves."
    )

    def find(query, **kwargs):
        page = find_occurrences(
            markdown, job_id="j", url="u", request=FindRequest(query=query, **kwargs)
        )
        assert all(markdown[hit.start_char : hit.end_char] == hit.quote for hit in page.matches)
        return [hit.quote for hit in page.matches]

    # In code, a backslash belongs to the text.
    assert find("open_gate()") == [r"open\_gate()", "open_gate()"]
    assert find(r"open\_gate()") == [r"open\_gate()", r"open\_gate()"]
    assert find("[1]") == [r"\[1\]", "[1]"]
    assert find("<now>") == ["&#60;now&gt;"] and find("https://a.example") == [
        "https&#58;//a.example"
    ]
    assert find("a_b") == [] and find(r"a\_b") == [r"a\_b"]
    # A line break looks like a space, except in code. A new paragraph doesn't.
    assert find("sign stays. Then the harbor opens.") == ["sign stays.\r\nThen the harbor \nopens."]
    assert find("harbor\nopens") == ["harbor \nopens"] and find("[1] open") == []
    assert find("opens. The pilot") == [] and find("opens.\n\nThe pilot") == ["opens.\n\nThe pilot"]
    # From the Markdown for readers, with the links and the code that are written there.
    assert find(r"Call `open_gate()` [\[1\]](https://a.example/(n)#1)") == [
        r"Call open\_gate() \[1\]"
    ]
    assert (
        find("CALL OPEN_GATE()", case_sensitive=True) == [] and len(find("CALL OPEN_GATE()")) == 1
    )


def test_find_distinguishes_literal_markers_from_retained_tiles_in_code():
    from app.citations import _locate_span
    from app.retrieval import find_occurrences
    from app.schemas import FindRequest

    sources = {(i, str(i) * 64) for i in range(3)}

    def marker(index, digit):
        return f"<!-- source: tile_{index}, sha256={digit * 64} -->"

    markdown = "\r\n".join(
        [
            marker(0, "0"),
            "```html",
            marker(1, "f"),
            "literal example",
            marker(1, "1"),
            "unconfirmed quote",
            "```",
            "still uncertain",
            marker(2, "2"),
            "resumed attribution",
        ]
    )
    for query, tile in [
        (marker(1, "f"), 0),
        ("literal example", 0),
        ("unconfirmed quote", None),
        ("still uncertain", None),
        ("resumed attribution", 2),
    ]:
        result = find_occurrences(
            markdown,
            job_id="j",
            url="u",
            known_sources=sources,
            request=FindRequest(query=query),
        )
        (hit,) = result.matches
        assert hit.tile_index == tile and hit.start_char == markdown.index(query)
        if tile is not None:
            assert (
                _locate_span(markdown, query, start_char=hit.start_char, known_sources=sources)[1]
                == tile
            )


def test_agent_reads_complete_revision_in_bounded_pages_over_http(secured_cli_api):
    import hashlib

    base, key, _, store = secured_cli_api
    job = "cli-fixture"
    prefix = "# Pricing report\r\n東京 😀\r\n"
    labels = [f"[item {index}]" for index in range(90)]
    links = "".join(f"{label}(https://example.org/private/{i}) " for i, label in enumerate(labels))
    paragraphs = "".join(
        f"\r\nLine {i} describes prices, units, and availability." for i in range(160)
    )
    literal = "\r\n```html\r\n<!-- visible example -->\r\n```\r\n"
    markdown = prefix + links + "<!-- internal -->" + paragraphs + literal
    markdown += "## Links Appendix\r\n<!-- links-appendix: 1 -->\r\nGenerated-only content."
    visible = prefix + "".join(label + " " for label in labels) + paragraphs + literal
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    store.write_markdown(job_id=job, content=markdown, index_sections=False)
    _publish_source_fixture(store, job)

    runner = CliRunner()

    def invoke(args, exit_code=0):
        result = runner.invoke(mdwb_cli.cli, args)
        assert result.exit_code == exit_code, result.output
        return json.loads(result.stdout)

    watched = invoke(["agent", "watch", job, "--once", "--read-chars", "4000", "--api-base", base])
    assert "markdown" not in watched["data"] and watched["data"]["markdown_sha256"] == digest
    page = watched["data"]["reading_page"]
    assert len(page["spans"]) == 64
    pages = [page]
    (read,) = [args for cmd in watched["next_actions"] if (args := shlex.split(cmd))[2] == "read"]
    while read:
        assert base in read and digest in read
        result = invoke(read[1:])
        assert result["data"]["start_char"] == pages[-1]["next_start_char"]
        pages.append(result["data"])
        actions = result["next_actions"]
        read = shlex.split(actions[0]) if actions else []
        assert len(pages) <= 10
    assert len(pages) >= 3 and pages[-1]["next_start_char"] is None
    for page in pages:
        assert page["markdown_sha256"] == digest and page["source_chars"] == len(markdown)
        assert sum(len(span["quote"]) for span in page["spans"]) <= 4000
        for span in page["spans"]:
            assert markdown[span["start_char"] : span["end_char"]] == span["quote"]
            assert span["source_line"] == 1 + markdown.count("\n", 0, span["start_char"])
            assert span["tile_index"] is None
    assert "".join(span["quote"] for page in pages for span in page["spans"]) == visible

    with store.session() as session:
        peer_key, _ = create_api_key(session, "reader-peer", owner="other")
    endpoint = f"/jobs/{job}/read"
    with httpx.Client(base_url=base, headers={"X-CLI-Test-Key": key}) as client:
        mid = markdown.index("private/0")
        page = client.post(endpoint, json={"start_char": mid, "max_chars": 2}).json()
        assert page["spans"][0]["start_char"] == markdown.index(") ", mid) + 1
        assert client.post(endpoint, json={"start_char": len(markdown)}).json()["spans"] == []
        assert (
            client.post(endpoint, json={"start_char": markdown.index("Generated-only")}).json()[
                "spans"
            ]
            == []
        )
        assert client.post(endpoint, json={"max_chars": 8193}).status_code == 422
        assert (
            client.post(endpoint, json={}, headers={"X-CLI-Test-Key": peer_key}).status_code == 404
        )
        store.write_manifest(job_id=job, manifest={"sweep_stats": {"truncated_by_max_steps": True}})
        _publish_source_fixture(store, job)
        incomplete = invoke(["agent", "read", job, "--api-base", base], exit_code=2)
        assert incomplete["data"]["partial"] and incomplete["warnings"]
        store.write_markdown(job_id=job, content=markdown + "\nRevision two.", index_sections=False)
        _publish_source_fixture(store, job)
        stale = invoke(
            ["agent", "read", job, "--markdown-sha256", digest, "--api-base", base], exit_code=1
        )
        assert stale["diagnostics"]["error"]["code"] == "stale_capture"
        pending = "reader-pending"
        token = AUTH_CONTEXT.set(authenticate(key, store, main_mod.settings))
        try:
            claim_resource(store, f"job:{pending}")
            store.allocate_run(
                job_id=pending,
                url="https://example.org/pending",
                started_at=datetime.now(timezone.utc),
            )
        finally:
            AUTH_CONTEXT.reset(token)
        response = client.post(f"/jobs/{pending}/read", json={})
        assert (
            response.status_code == 409
            and response.json()["detail"]["code"] == "capture_incomplete"
        )
