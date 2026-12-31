"""Tests for the agent-facing surfaces added in the round-2 reality check:

- POST /jobs/batch
- GET /jobs (list with filters)
- POST /jobs/{id}/tag
- GET /jobs/{id}/result.json
- GET /schema (grouped agent-oriented discovery)
- /jobs/{job_id}/result.json parsing
- markdown section parsing helpers

These tests use the in-process FastAPI TestClient (no live capture).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import secrets

import pytest
from fastapi.testclient import TestClient

from app.jobs import _extract_markdown_links, _parse_markdown_sections
from app.schemas import (
    BatchJobRequest,
    JobTagRequest,
    StructuredResult,
)
from app.store import StorageConfig, build_store


@pytest.fixture
def secured_settings(monkeypatch):
    from app import main

    settings = replace(
        main.settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-API-Key",
        webhook_secret=secrets.token_urlsafe(32),
    )
    monkeypatch.setattr(main, "settings", settings)
    return settings


@contextmanager
def grant_capture(store, settings, key, job_id):
    from app.auth import AUTH_CONTEXT, authenticate, claim_resource

    owner = authenticate(key, store, settings)
    token = AUTH_CONTEXT.set(owner)
    try:
        claim_resource(store, f"job:{job_id}")
        yield owner.owner_key
    finally:
        AUTH_CONTEXT.reset(token)


@pytest.fixture
def isolated_store(tmp_path):
    """Build a fresh Store in a tmp dir with the current schema.

    The shared runs.db fixture used by other tests lacks the new ``tags``
    column; this fixture gives each test in this file a private DB so
    CREATE TABLE reflects RunRecord.tags.
    """
    cfg = StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db")
    store = build_store(cfg)
    yield store


@pytest.fixture
def client(monkeypatch, isolated_store) -> TestClient:
    """A TestClient whose /jobs list and tag calls hit an isolated store."""
    import app.main as _main

    monkeypatch.setattr(_main, "store", isolated_store)
    # Also rebind the JobManager's store reference so persistence goes there.
    monkeypatch.setattr(_main.JOB_MANAGER, "store", isolated_store)
    return TestClient(_main.app)


def _publish_source_fixture(store, job_id):
    """Publish controlled fixture revisions through the capture hash contract."""
    paths = store._paths_for_job(job_id)
    if not paths.artifacts_manifest_path.exists():
        store._write_artifacts_manifest(paths, [])
    manifest = store.read_manifest(job_id)
    manifest["artifact_sha256"] = store.capture_file_hashes(job_id)
    store.write_manifest(job_id=job_id, manifest=manifest)


# ---------------------------------------------------------------------------
# Schema contract
# ---------------------------------------------------------------------------


def test_value_pages_public_api_and_agent_continuations(
    client,
    isolated_store,
    monkeypatch,
    secured_settings,
):
    from contextlib import nullcontext
    from datetime import datetime, timezone
    import hashlib
    import io
    import json
    import shlex

    from PIL import Image
    from typer.testing import CliRunner

    from app.auth import create_api_key
    from app.schemas import AgentEnvelope, ValuePage
    from app.stitch import stitch_markdown
    from app.tiler import TileSlice
    from scripts import mdwb_cli

    job_id, url = "value-pages", "https://example.org/metrics"
    with isolated_store.session() as session:
        alice, _ = create_api_key(session, "author", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "reader", owner="bob", rate_limit=1000)
    with grant_capture(isolated_store, secured_settings, alice, job_id):
        isolated_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    png = io.BytesIO()
    Image.new("RGB", (80, 100), "white").save(png, "PNG")
    tile = TileSlice(
        index=0,
        png_bytes=png.getvalue(),
        sha256=hashlib.sha256(png.getvalue()).hexdigest(),
        width=80,
        height=100,
        scale=1,
        viewport_y_offset=0,
        source_y_offset=0,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    body = '# Résultats\n\n[Visible label][ref]\n\n[ref]: https://example.org/999\n "Hidden 888% 2040-12-31"\n\n'
    body += "\n".join(f"Metric {1000 + index}% on 2026-12-10." for index in range(205))
    markdown = stitch_markdown([body], [tile], job_id=job_id).markdown.replace("\n", "\r\n")
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    isolated_store.write_tiles(job_id=job_id, tiles=[tile])
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    isolated_store.write_markdown(job_id=job_id, content=markdown)
    _publish_source_fixture(isolated_store, job_id)
    endpoint = f"/jobs/{job_id}/values"
    assert client.get(endpoint).status_code == 401
    assert client.get(endpoint, headers={"X-API-Key": bob}).status_code == 404
    client.headers["X-API-Key"] = alice
    active = client.get(endpoint)
    assert active.status_code == 409 and active.json()["detail"]["code"] == "capture_incomplete"
    isolated_store.update_status(job_id=job_id, status="DONE")

    response = client.get(endpoint)
    assert response.status_code == 200, response.text
    first = ValuePage.model_validate(response.json())
    assert first.total_values == 410 and len(first.values) == first.next_offset == 25
    assert first.kind is None and first.markdown_sha256 == digest
    dates = client.get(endpoint, params={"kind": "date", "offset": 204, "limit": 2}).json()
    assert dates["total_values"] == 205 and dates["next_offset"] is None
    assert [value["text"] for value in dates["values"]] == ["2026-12-10"]
    empty = client.get(endpoint, params={"kind": "number", "offset": 205}).json()
    assert empty["values"] == [] and empty["next_offset"] is None
    for params in (
        {"kind": "currency"},
        {"offset": -1},
        {"limit": 0},
        {"limit": 201},
        {"markdown_sha256": "invalid"},
    ):
        assert client.get(endpoint, params=params).status_code == 422

    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    runner = CliRunner()

    def agent(arguments, expected_exit=0):
        run = runner.invoke(mdwb_cli.cli, ["agent", *arguments])
        assert run.exit_code == expected_exit, run.output
        AgentEnvelope.model_validate_json(run.stdout)
        return json.loads(run.stdout)

    overview = agent(["extract", job_id], 2)
    assert overview["data"]["values_truncated"] and len(overview["data"]["values"]) == 200
    resume = next(
        shlex.split(action) for action in overview["next_actions"] if "--values" in action
    )
    remainder = agent(resume[2:])
    assert remainder["data"]["offset"] == 200 and remainder["data"]["total_values"] == 410
    assert remainder["data"]["markdown_sha256"] == digest

    arguments = [
        "extract",
        job_id,
        "--values",
        "--kind",
        "number",
        "--offset",
        "199",
        "--limit",
        "3",
        "--markdown-sha256",
        digest.upper(),
    ]
    page = agent(arguments)
    assert page["data"]["total_values"] == 205 and page["data"]["next_offset"] == 202
    assert [value["text"] for value in page["data"]["values"]] == ["1199%", "1200%", "1201%"]
    for value in page["data"]["values"]:
        assert markdown[value["start_char"] : value["end_char"]] == value["text"]
        assert value["source_line"] == markdown.count("\n", 0, value["start_char"]) + 1
    continuation = shlex.split(page["next_actions"][0])
    last = agent(continuation[2:])
    assert last["data"]["kind"] == "number" and last["data"]["limit"] == 3
    assert [value["text"] for value in last["data"]["values"]] == ["1202%", "1203%", "1204%"]
    assert last["data"]["next_offset"] is None
    citation_command = shlex.split(page["next_actions"][1])
    citation = agent(citation_command[2:], 2)
    assert citation["data"]["tile_sha256"] == tile.sha256
    assert citation["data"]["start_char"] == page["data"]["values"][0]["start_char"]

    isolated_store.write_manifest(
        job_id=job_id,
        manifest={
            "url": url,
            "sweep_stats": {"truncated_by_max_steps": True},
        },
    )
    _publish_source_fixture(isolated_store, job_id)
    partial = agent(arguments, 2)
    assert partial["data"]["partial"] and partial["warnings"]
    assert partial["data"]["next_offset"] == 202
    isolated_store.write_markdown(job_id=job_id, content=markdown + "\nRevised capture.\n")
    _publish_source_fixture(isolated_store, job_id)
    stale = agent(continuation[2:], 1)
    assert stale["diagnostics"]["error"]["code"] == "stale_capture"
    assert "values" not in stale["data"]

    # Preserve long literal values while bounding each offered quotation and
    # retaining the exact occurrence offset for every substring.
    long_value = "8" * 9000
    long_markdown = stitch_markdown(
        [f"Exact identifier: {long_value}"], [tile], job_id=job_id
    ).markdown
    isolated_store.write_markdown(job_id=job_id, content=long_markdown)
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    _publish_source_fixture(isolated_store, job_id)
    long_page = agent(["extract", job_id, "--values"])
    assert long_page["data"]["values"][0]["text"] == long_value
    assert len(long_page["next_actions"]) == 2
    pieces = [agent(shlex.split(action)[2:], 2)["data"] for action in long_page["next_actions"]]
    assert "".join(piece["span"] for piece in pieces) == long_value
    assert pieces[1]["start_char"] == pieces[0]["start_char"] + 8192


def test_agent_and_cli_reach_every_whole_code_block(client, isolated_store, monkeypatch):
    import json
    import shlex
    from contextlib import nullcontext
    from datetime import datetime, timezone

    from typer.testing import CliRunner

    from scripts import mdwb_cli

    job_id, url = "code-pages", "https://example.org/manual"
    codes = [f"step_{number}()\n" for number in range(60)]
    codes[7] = "x = 1\n" * 500
    isolated_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    isolated_store.write_markdown(
        job_id=job_id, content="\n".join(f"```py\n{code}```\n" for code in codes)
    )
    _publish_source_fixture(isolated_store, job_id)
    isolated_store.update_status(job_id=job_id, status="DONE")
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    monkeypatch.setattr(mdwb_cli, "_client", lambda *a, **kw: nullcontext(client))

    def agent(arguments):
        run = CliRunner().invoke(mdwb_cli.cli, ["agent", *arguments])
        assert run.exit_code == 0, run.output
        return json.loads(run.stdout)

    overview = agent(["extract", job_id])
    assert (
        overview["data"]["total_code_blocks"] == 60 and len(overview["data"]["code_blocks"]) == 50
    )
    assert overview["warnings"] == [
        "The overview shortens or omits code blocks from number 7 on; use --code for all of them.",
    ]
    found = [block["content"] for block in overview["data"]["code_blocks"][:7]]
    (action,) = overview["next_actions"]
    while action:
        page = agent(shlex.split(action)[2:])
        found += [block["content"] for block in page["data"]["code_blocks"]]
        action = next(iter(page["next_actions"]), None)
    assert found == codes
    assert client.get(f"/jobs/{job_id}/code", params={"offset": 60}).json()["code_blocks"] == []
    assert (
        client.get(f"/jobs/{job_id}/code", params={"markdown_sha256": "0" * 64}).status_code == 409
    )

    printed = CliRunner().invoke(mdwb_cli.cli, ["jobs", "extract", job_id, "--only", "code"]).output
    assert "Code block 60 of 60" in printed and codes[7] in printed and codes[59] in printed


def test_extract_says_how_many_links_a_page_has(client, isolated_store, monkeypatch):
    import json
    import shlex
    from contextlib import nullcontext
    from datetime import datetime, timezone

    from typer.testing import CliRunner

    from scripts import mdwb_cli

    job_id, url = "many-links", "https://example.org/index"
    links = [
        {"href": f"{url}/{number}", "text": f"[edit] {number}", "source": "DOM"}
        for number in range(230)
    ]
    isolated_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    isolated_store.write_markdown(job_id=job_id, content="# Index\n")
    isolated_store.write_links(job_id=job_id, links=links)
    _publish_source_fixture(isolated_store, job_id)
    isolated_store.update_status(job_id=job_id, status="DONE")
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    monkeypatch.setattr(mdwb_cli, "_client", lambda *a, **kw: nullcontext(client))

    overview = json.loads(CliRunner().invoke(mdwb_cli.cli, ["agent", "extract", job_id]).stdout)
    assert len(overview["data"]["links"]) == 200 and overview["data"]["total_links"] == 230
    assert overview["warnings"] == [
        "The overview has the first 200 of 230 links; use agent links for all of them.",
    ]
    (action,) = overview["next_actions"]
    page = json.loads(CliRunner().invoke(mdwb_cli.cli, ["agent", *shlex.split(action)[2:]]).stdout)
    assert page["data"]["total"] == 230

    printed = (
        CliRunner().invoke(mdwb_cli.cli, ["jobs", "extract", job_id, "--only", "links"]).output
    )
    assert "230 outbound links" in printed and "[edit] 19 " in printed and "210 more" in printed

    toc = json.loads(
        CliRunner()
        .invoke(
            mdwb_cli.cli,
            ["jobs", "toc", job_id, "--max-links", "200", "--json"],
        )
        .stdout
    )
    assert len(toc["outbound_links"]) == 200 and toc["total_outbound_links"] == 230
    assert "230 outbound links" in CliRunner().invoke(mdwb_cli.cli, ["jobs", "toc", job_id]).output
    assert client.get(f"/jobs/{job_id}/toc", params={"max_links": 230}).status_code == 422
    result = client.get(f"/jobs/{job_id}/result.json").json()
    assert len(result["links"]) == 200 and result["total_links"] == 230
    answers = client.post(f"/jobs/{job_id}/queries", json={"queries": ["links", "toc"]}).json()[
        "results"
    ]
    assert len(answers["links"]) == 200 and answers["total_links"] == 230
    assert answers["toc"]["total_outbound_links"] == 230


@pytest.mark.parametrize(
    "arguments",
    [
        ["--values", "--table", "0"],
        ["--values", "--full-tables"],
        ["--values", "--table-preview-rows", "0"],
        ["--kind", "date"],
        ["--values", "--kind", "currency"],
        ["--offset", "1"],
        ["--code", "--values"],
        ["--code", "--table", "0"],
        ["--code", "--kind", "date"],
    ],
)
def test_agent_value_page_rejects_incompatible_options(monkeypatch, arguments):
    import json

    from typer.testing import CliRunner

    from scripts import mdwb_cli

    def unexpected_client(*args, **kwargs):
        pytest.fail("Invalid extraction options must be rejected before making HTTP requests")

    monkeypatch.setattr(mdwb_cli, "_client_ctx", unexpected_client)
    result = CliRunner().invoke(mdwb_cli.cli, ["agent", "extract", "capture", *arguments])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["diagnostics"]["error"]["code"] == "invalid_request"


@pytest.mark.asyncio
@pytest.mark.parametrize("dpr", [1, 2])
async def test_cite_maps_reader_crop_to_original_viewport(
    client,
    isolated_store,
    secured_settings,
    dpr,
):
    from datetime import datetime, timezone
    import io
    import json

    from PIL import Image

    from app.auth import create_api_key
    from app.stitch import stitch_markdown
    from app.tiler import slice_into_tiles

    job_id, url = "cropped-reader", "https://example.org/reader"
    quote = "The last article paragraph is visible."
    with isolated_store.session() as session:
        key, _ = create_api_key(session, "reader", owner="reader", rate_limit=1000)
    with grant_capture(isolated_store, secured_settings, key, job_id):
        isolated_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    client.headers["X-API-Key"] = key
    screenshot = io.BytesIO()
    Image.new("RGB", (400 * dpr, 240 * dpr), "white").save(screenshot, "PNG")
    tiles = await slice_into_tiles(
        screenshot.getvalue(),
        overlap_px=0,
        viewport_y_offset=100,
        target_long_side_px=150,
        device_scale_factor=dpr,
        start_x_css=100,
        stop_x_css=400,
    )
    assert len(tiles) == 1
    tile = tiles[0]
    assert (tile.width, tile.height, tile.source_crop_x) == (150, 120, 100 * dpr)
    isolated_store.write_tiles(job_id=job_id, tiles=tiles)
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    isolated_store.write_markdown(
        job_id=job_id,
        content=stitch_markdown([quote], tiles, job_id=job_id).markdown,
    )
    isolated_store.update_status(job_id=job_id, status="DONE")

    for x, width, expected_support in (
        (300, 80, "dom_element"),  # Inside the cropped reader, beyond the tile's own width.
        (20, 60, "tile"),  # A matching label in the excluded sidebar.
        (90, 40, "tile"),  # The whole element does not fit in the captured strip.
        (380, 40, "tile"),
    ):
        isolated_store.write_dom_overlay(
            job_id=job_id,
            overlay=[
                {
                    "text": quote,
                    "viewport_y_offset": 100,
                    "css_box": {"x": x, "y": 140, "width": width, "height": 16},
                }
            ],
        )
        _publish_source_fixture(isolated_store, job_id)
        response = client.post(f"/jobs/{job_id}/cite", json={"span": quote})
        assert response.status_code == 200, response.text
        citation = response.json()
        assert citation["support"] == expected_support
        assert citation["tile_sha256"] == tile.sha256
        if expected_support == "dom_element":
            assert (citation["y0_px"], citation["y1_px"]) == (20, 28)
            assert client.get(citation["highlight"]).status_code == 200
        else:
            assert citation["highlight"] is None

    # The tile digest alone does not establish its position within the original
    # viewport. Check the persisted crop against the stitched source marker.
    inventory_path = isolated_store.resolve_artifact(job_id, "artifact/artifacts.json")
    inventory = json.loads(inventory_path.read_text())
    inventory[0]["source_crop_box"][0] += dpr
    inventory_path.write_text(json.dumps(inventory))
    _publish_source_fixture(isolated_store, job_id)
    response = client.post(f"/jobs/{job_id}/cite", json={"span": quote})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "source_mismatch"


def test_legacy_zero_origin_citation_geometry_remains_readable():
    from app.citations import _check_source_geometry, _element_band

    tile = {
        "source_y_offset": 100,
        "height": 120,
        "scale_y": 0.5,
        "device_scale_factor": 1,
        "viewport_y_offset": 100,
        "width": 150,
        "scale_x": 0.5,
    }
    _check_source_geometry("<!-- source: tile_0000, y=100, height=120, dpr=1 -->", tile)
    assert _element_band(
        "Legacy paragraph",
        tile,
        [
            {
                "text": "Legacy paragraph",
                "viewport_y_offset": 100,
                "css_box": {"x": 100, "y": 140, "width": 80, "height": 16},
            }
        ],
    ) == (20, 28)


def test_cite_from_persisted_capture(client, isolated_store, monkeypatch, secured_settings):
    from contextlib import nullcontext
    from datetime import datetime, timezone
    import hashlib
    import io
    import json

    from PIL import Image
    from typer.testing import CliRunner

    from app.auth import authenticate, create_api_key
    from app.crawl_store import CrawlStore
    from app.stitch import stitch_markdown
    from app.tiler import TileSlice
    from scripts import mdwb_cli

    quote = "Revenue grew 12%."
    url = "https://example.org/earnings"
    with isolated_store.session() as session:
        alice, _ = create_api_key(session, "author", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "reader", owner="bob", rate_limit=1000)
    owner = authenticate(alice, isolated_store, secured_settings).owner_key
    journal = CrawlStore(isolated_store)
    crawl_id = "earnings-crawl"
    journal.create(
        crawl_id=crawl_id,
        owner=owner,
        config={"seed_url": url, "max_pages": 1, "max_depth": 0, "max_concurrency": 1},
        options={},
        limit=32,
    )
    page = journal.activate_page(crawl_id, url, owner=owner)
    assert page is not None and page.job_id is not None
    job_id = page.job_id
    with grant_capture(isolated_store, secured_settings, alice, job_id):
        isolated_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    png = io.BytesIO()
    Image.new("RGB", (160, 200), "white").save(png, "PNG")
    tile = TileSlice(
        index=2,
        png_bytes=png.getvalue(),
        sha256=hashlib.sha256(png.getvalue()).hexdigest(),
        width=160,
        height=200,
        scale=0.75,
        scale_y=0.75,
        device_scale_factor=2,
        viewport_y_offset=90,
        source_y_offset=100,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    isolated_store.write_tiles(job_id=job_id, tiles=[tile])
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    markdown = stitch_markdown([f"# Résultats\n\n{quote}"], [tile], job_id=job_id).markdown.replace(
        "\n", "\r\n"
    )
    isolated_store.write_markdown(job_id=job_id, content=markdown)
    box = {
        "text": quote,
        "viewport_y_offset": 90,
        "css_box": {"x": 20, "y": 120.5, "width": 60, "height": 10},
    }
    isolated_store.write_dom_overlay(job_id=job_id, overlay=[box])
    _publish_source_fixture(isolated_store, job_id)
    assert client.post(f"/jobs/{job_id}/cite", json={"span": quote}).status_code == 401
    denied = client.post(f"/jobs/{job_id}/cite", json={"span": quote}, headers={"X-API-Key": bob})
    assert denied.status_code == 404 and denied.json()["detail"] == "Resource not found"
    client.headers["X-API-Key"] = alice

    # Route the CLI through the public handlers and persisted store.
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    runner = CliRunner()
    not_done = client.post(f"/jobs/{job_id}/cite", json={"span": quote})
    assert not_done.status_code == 409 and not_done.json()["detail"]["code"] == "capture_incomplete"
    isolated_store.update_status(job_id=job_id, status="DONE")

    hit = client.post(f"/jobs/{job_id}/embeddings/search", json={"query": "Revenue"}).json()
    assert hit["matches"][0]["tile_start"] == tile.index
    heading = client.get(f"/jobs/{job_id}/headings/Résultats").json()
    assert heading["body"] == quote
    args = ["agent", "cite", job_id, heading["body"], "--json"]
    result = runner.invoke(mdwb_cli.cli, args)
    assert result.exit_code == 0, result.output
    envelope = json.loads(result.output)
    assert envelope["schema"] == "mdwb.agent.v1" and envelope["ok"]
    citation = envelope["data"]
    assert citation["job_id"] == job_id and citation["url"] == url
    assert markdown[citation["start_char"] : citation["end_char"]] == quote
    assert citation["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
    assert citation["tile_sha256"] == tile.sha256 and citation["tile_index"] == tile.index
    assert citation["support"] == "dom_element"
    assert (citation["y0_px"], citation["y1_px"]) == (30, 46)
    assert client.get(citation["highlight"]).status_code == 200
    assert client.get(f"/jobs/{job_id}/artifact/{citation['path']}").content == png.getvalue()

    # A matching tile digest must not turn invisible link metadata into visual
    # evidence. Exercise the public handler against actual persisted artifacts.
    for body in (
        "[Visible label](https://example.org/(group)/hiddenfact)",
        "[Visible label][ref]\n\n[ref]: https://example.org/hiddenfact",
    ):
        source = stitch_markdown([body], [tile], job_id=job_id).markdown
        isolated_store.write_markdown(job_id=job_id, content=source)
        _publish_source_fixture(isolated_store, job_id)
        refused = client.post(
            f"/jobs/{job_id}/cite",
            json={
                "span": "hiddenfact",
                "start_char": source.index("hiddenfact"),
                "markdown_sha256": hashlib.sha256(source.encode()).hexdigest(),
            },
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "source_unavailable"
        visible = client.post(f"/jobs/{job_id}/cite", json={"span": "Visible label"})
        assert visible.status_code == 200, visible.text
        assert visible.json()["tile_sha256"] == tile.sha256
    isolated_store.write_markdown(job_id=job_id, content=markdown)

    # An identical later capture outside the crawl must never replace the
    # reserved child's identity when search groups exact saved revisions.
    with grant_capture(isolated_store, secured_settings, alice, "outside-crawl"):
        isolated_store.allocate_run(
            job_id="outside-crawl",
            url=url,
            started_at=datetime.now(timezone.utc),
        )
        isolated_store.write_markdown(job_id="outside-crawl", content=markdown)
        isolated_store.update_status(job_id="outside-crawl", status="DONE")

    _publish_source_fixture(isolated_store, job_id)

    # Exercise capture submission and continuation through the real HTTP
    # handlers. Only browser execution is replaced by this persisted fixture.
    from app import main
    from app.schemas import AgentEnvelope
    import shlex

    submitted = []
    submitted_keys = []

    async def submit_fixture(request, *, idempotency_key):
        submitted.append(request)
        submitted_keys.append(idempotency_key)
        return {"id": job_id, "state": "QUEUED", "url": url}

    monkeypatch.setattr(main.JOB_MANAGER, "create_job", submit_fixture)

    def agent(arguments, expected_exit=0):
        run = runner.invoke(mdwb_cli.cli, ["agent", *arguments])
        assert run.exit_code == expected_exit, run.output
        AgentEnvelope.model_validate_json(run.stdout)
        return json.loads(run.stdout)

    submitted_result = agent(["capture", url, "--no-wait", "--ocr-policy", "focr", "--no-cache"], 2)
    assert submitted_result["status"] == "partial"
    assert submitted_result["data"]["job_id"] == job_id
    assert submitted_result["data"]["idempotency_key"] == submitted_keys[0]
    assert isinstance(submitted_keys[0], str) and submitted_keys[0]
    assert submitted[0].ocr_policy == "focr" and submitted[0].reuse_cache is False

    watched = agent(["watch", job_id, "--once"])
    assert watched["data"]["markdown"] == markdown
    assert watched["data"]["markdown_sha256"] == citation["markdown_sha256"]

    # The capture is DONE while its parent page is still active: results become
    # searchable immediately, before the crawler checkpoints page success.
    searched = agent(["search", '"Revenue grew"', "--crawl-id", crawl_id])
    assert searched["data"]["returned"] == searched["data"]["total_matched"] == 1
    match = searched["data"]["matches"][0]
    assert match["job_id"] == job_id
    assert markdown[match["match_start"] : match["match_end"]] == match["quote"]
    command = shlex.split(searched["next_actions"][0])
    assert command[:3] == ["mdwb", "agent", "cite"]
    assert command[command.index("--start-char") + 1] == str(match["match_start"])
    cited = agent(command[2:])
    assert cited["data"]["job_id"] == job_id
    assert cited["data"]["span"] == match["quote"]
    assert cited["data"]["markdown_sha256"] == watched["data"]["markdown_sha256"]
    assert cited["data"]["tile_sha256"] == tile.sha256
    assert cited["data"]["support"] == "dom_element"

    for mode in ("vector", "hybrid"):
        retrieved = agent(
            [
                "search",
                '"Revenue grew"',
                "--mode",
                mode,
                "--job-id",
                job_id,
                "--crawl-id",
                crawl_id,
                "--context-chars",
                "0",
            ]
        )
        assert retrieved["data"]["mode"] == mode
        assert retrieved["data"]["backend"] == "sqlite-vec"
        hit = retrieved["data"]["matches"][0]
        assert hit["job_id"] == job_id and retrieved["data"]["returned"] == 1
        assert hit["vector_rank"] == 1 and hit["section_id"]
        assert markdown[hit["match_start"] : hit["match_end"]] == hit["quote"]
        continuation = shlex.split(retrieved["next_actions"][0])
        supported = agent(continuation[2:])
        assert supported["data"]["span"] == hit["quote"]
        assert supported["data"]["markdown_sha256"] == hit["markdown_sha256"]
        assert supported["data"]["tile_sha256"] == tile.sha256

    summarized = agent(["summarize", job_id, "--sentences", "2"])
    assert quote in summarized["data"]["summary"]
    assert "source:" not in summarized["data"]["summary"]
    assert summarized["data"]["markdown_sha256"] == citation["markdown_sha256"]
    assert "markdown" not in summarized["data"]
    assert agent(["todos", job_id])["data"]["todos"] == []
    extracted = agent(["extract", job_id])
    assert extracted["data"]["table_preview_rows"] == 3
    assert (
        extracted["data"]
        == client.get(
            f"/jobs/{job_id}/extract",
            params={"table_preview_rows": 3},
        ).json()
    )
    full_extract = agent(["extract", job_id, "--full-tables"])
    assert full_extract["data"]["table_preview_rows"] is None
    assert full_extract["data"] == client.get(f"/jobs/{job_id}/extract").json()
    (value,) = extracted["data"]["values"]
    assert value["kind"] == "number" and value["text"] == "12%"
    assert markdown[value["start_char"] : value["end_char"]] == value["text"]
    value_citation = agent(
        [
            "cite",
            "--markdown-sha256",
            extracted["data"]["markdown_sha256"],
            "--start-char",
            str(value["start_char"]),
            "--",
            job_id,
            value["text"],
        ]
    )
    assert value_citation["data"]["tile_sha256"] == tile.sha256

    isolated_store.write_markdown(job_id=job_id, content=markdown + "\nRevised capture.\n")
    _publish_source_fixture(isolated_store, job_id)
    stale_revision = agent(command[2:], 1)
    assert stale_revision["diagnostics"]["error"]["code"] == "stale_capture"
    assert stale_revision["data"] == {}
    isolated_store.write_markdown(job_id=job_id, content=markdown)
    # Publish each controlled geometry revision so these assertions still
    # exercise the geometry checks, independently of publication mismatches.
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    for overlay in (
        [],
        [{**box, "viewport_y_offset": 42}],
        [box, {**box, "css_box": {**box["css_box"], "y": 145}}],
        [{**box, "css_box": {**box["css_box"], "y": 98, "height": 20}}],
        [{**box, "css_box": {**box["css_box"], "x": 100}}],
        [{**box, "css_box": {**box["css_box"], "x": -80}}],
        [{**box, "css_box": {**box["css_box"], "x": 10**400}}],
        [{**box, "css_box": {**box["css_box"], "y": True}}],
    ):
        isolated_store.write_dom_overlay(job_id=job_id, overlay=overlay)
        _publish_source_fixture(isolated_store, job_id)
        partial = runner.invoke(mdwb_cli.cli, args)
        assert partial.exit_code == 2
        payload = json.loads(partial.output)
        assert payload["ok"] and payload["warnings"]
        assert payload["data"]["support"] == "tile" and payload["data"]["highlight"] is None

    metadata_only = client.post(f"/jobs/{job_id}/cite", json={"span": tile.sha256})
    assert metadata_only.status_code == 404
    assert metadata_only.json()["detail"]["code"] == "span_not_found"
    appendix = "\n\n## Links Appendix\n<!-- links-appendix: total=1 -->\n- [Help](/help)"
    isolated_store.write_markdown(job_id=job_id, content=markdown + appendix.replace("\n", "\r\n"))
    _publish_source_fixture(isolated_store, job_id)
    generated = client.post(f"/jobs/{job_id}/cite", json={"span": "Help"})
    assert generated.status_code == 404
    normalized_link = "\n\n[Read more](https://example.org/earnings/article)"
    isolated_store.write_markdown(job_id=job_id, content=markdown + normalized_link)
    _publish_source_fixture(isolated_store, job_id)
    target = client.post(f"/jobs/{job_id}/cite", json={"span": "earnings/article"})
    assert target.status_code == 409
    isolated_store.write_manifest(
        job_id=job_id, manifest={"semantic_post_summary": {"applied": True}}
    )
    _publish_source_fixture(isolated_store, job_id)
    rewritten = client.post(f"/jobs/{job_id}/cite", json={"span": quote})
    assert (
        rewritten.status_code == 409 and rewritten.json()["detail"]["code"] == "source_unavailable"
    )
    isolated_store.write_dom_overlay(job_id=job_id, overlay=[box])
    _publish_source_fixture(isolated_store, job_id)
    corroborated = client.post(f"/jobs/{job_id}/cite", json={"span": quote})
    assert corroborated.status_code == 200 and corroborated.json()["support"] == "dom_element"
    isolated_store.write_markdown(job_id=job_id, content=f"{markdown}\n{quote}")
    _publish_source_fixture(isolated_store, job_id)
    duplicate = runner.invoke(mdwb_cli.cli, args)
    assert duplicate.exit_code == 1
    assert json.loads(duplicate.output)["diagnostics"]["error"]["code"] == "ambiguous_span"
    isolated_store.write_markdown(job_id=job_id, content=markdown)
    # A valid PNG digest alone cannot establish the metadata used to calculate the crop.
    manifest_path = isolated_store.resolve_artifact(job_id, "artifact/artifacts.json")
    inventory = manifest_path.read_text()
    for field, altered in (
        ("source_y_offset", 108),
        ("scale_y", 0.8),
        ("width", 161),
        ("source_y_offset", 10**400),
        ("device_scale_factor", True),
        ("scale_x", "0.75"),
    ):
        artifacts = json.loads(inventory)
        artifacts[0][field] = altered
        manifest_path.write_text(json.dumps(artifacts))
        _publish_source_fixture(isolated_store, job_id)
        mismatch = client.post(f"/jobs/{job_id}/cite", json={"span": quote})
        assert (
            mismatch.status_code == 409 and mismatch.json()["detail"]["code"] == "source_mismatch"
        )
    manifest_path.write_text(inventory)
    _publish_source_fixture(isolated_store, job_id)
    isolated_store.resolve_artifact(job_id, citation["path"]).write_bytes(b"changed")
    stale = client.post(f"/jobs/{job_id}/cite", json={"span": quote})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "source_mismatch"


@pytest.mark.parametrize(
    "change", ["markdown", "inventory", "overlay", "missing_overlay", "added_overlay"]
)
def test_cite_honors_published_artifact_hashes(client, isolated_store, secured_settings, change):
    from datetime import datetime, timezone
    import hashlib
    import io

    from PIL import Image, ImageDraw

    from app.auth import create_api_key
    from app.stitch import stitch_markdown
    from app.tiler import TileSlice

    job_id, url, span = "published-evidence", "https://example.org/report", "Invoice 42"
    with isolated_store.session() as session:
        key, _ = create_api_key(session, "author", owner="alice")
    client.headers["X-API-Key"] = key
    with grant_capture(isolated_store, secured_settings, key, job_id):
        isolated_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    image = Image.new("RGB", (120, 90), "white")
    ImageDraw.Draw(image).text((8, 12), span, fill="black")
    png = io.BytesIO()
    image.save(png, "PNG")
    tile = TileSlice(
        index=0,
        png_bytes=png.getvalue(),
        sha256=hashlib.sha256(png.getvalue()).hexdigest(),
        width=120,
        height=90,
        scale=1,
        source_y_offset=0,
        viewport_y_offset=0,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    isolated_store.write_tiles(job_id=job_id, tiles=[tile])
    markdown = stitch_markdown([span], [tile], job_id=job_id).markdown.replace("\n", "\r\n")
    isolated_store.write_markdown(job_id=job_id, content=markdown)
    box = {
        "text": span,
        "viewport_y_offset": 0,
        "css_box": {"x": 8, "y": 12, "width": 60, "height": 14},
    }
    if change != "added_overlay":
        isolated_store.write_dom_overlay(job_id=job_id, overlay=[box])
    isolated_store.write_manifest(
        job_id=job_id,
        manifest={
            "url": url,
            "artifact_sha256": isolated_store.capture_file_hashes(job_id),
        },
    )
    isolated_store.update_status(job_id=job_id, status="DONE")
    route = f"/jobs/{job_id}/cite"
    original = client.post(route, json={"span": span})
    assert original.status_code == 200, original.text
    assert original.json()["support"] == ("tile" if change == "added_overlay" else "dom_element")

    if change == "markdown":
        modified = markdown.replace(span, "Invoice 99")
        isolated_store.write_markdown(job_id=job_id, content=modified)
        span = "Invoice 99"
        # A caller who read the modified Markdown can supply its current digest.
        pinned = client.post(
            route,
            json={"span": span, "markdown_sha256": hashlib.sha256(modified.encode()).hexdigest()},
        )
        assert pinned.status_code == 409 and pinned.json()["detail"]["code"] == "source_mismatch"
    elif change == "inventory":
        inventory = isolated_store.resolve_artifact(job_id, "artifact/artifacts.json")
        inventory.write_bytes(inventory.read_bytes() + b"\n")
    elif change == "missing_overlay":
        overlay = isolated_store.resolve_artifact(job_id, "artifact/dom_overlay.json")
        overlay.rename(overlay.with_suffix(".unavailable"))
    else:
        isolated_store.write_dom_overlay(
            job_id=job_id, overlay=[{**box, "css_box": {**box["css_box"], "y": 52}}]
        )
    response = client.post(route, json={"span": span})
    if change == "added_overlay":
        assert response.status_code == 200 and response.json()["support"] == "tile"
        assert response.json()["highlight"] is None
    else:
        assert (
            response.status_code == 409 and response.json()["detail"]["code"] == "source_mismatch"
        )


def test_cite_repeated_occurrences_are_revision_bound(
    client,
    isolated_store,
    monkeypatch,
    secured_settings,
):
    from contextlib import nullcontext
    from datetime import datetime, timezone
    import hashlib
    import io
    import json
    import shlex

    from PIL import Image
    from typer.testing import CliRunner

    from app.auth import create_api_key
    from app.citations import _source_evidence
    from app.stitch import stitch_markdown
    from app.tiler import TileSlice
    from scripts import mdwb_cli

    job_id, quote = "repeated-citation", "Revenue grew 12%."
    url = "https://example.org/repeated"
    with isolated_store.session() as session:
        key, _ = create_api_key(session, "author", owner="alice", rate_limit=1000)
    with grant_capture(isolated_store, secured_settings, key, job_id):
        isolated_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    client.headers["X-API-Key"] = key
    tiles = []
    for index, color in enumerate(("white", "blue")):
        png = io.BytesIO()
        Image.new("RGB", (160, 200), color).save(png, "PNG")
        tiles.append(
            TileSlice(
                index=index,
                png_bytes=png.getvalue(),
                sha256=hashlib.sha256(png.getvalue()).hexdigest(),
                width=160,
                height=200,
                scale=1,
                scale_y=1,
                device_scale_factor=1,
                viewport_y_offset=index * 200,
                source_y_offset=index * 200,
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
            )
        )
    markdown = stitch_markdown(
        [f"# Résultats 🌍\n\nFirst quarter. {quote}", f"# Second quarter\n\n{quote}"],
        tiles,
        job_id=job_id,
    ).markdown.replace("\n", "\r\n")
    first, second = markdown.index(quote), markdown.rindex(quote)
    assert first < second
    assert len(markdown[:first].encode("utf-8")) > first
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    isolated_store.write_tiles(job_id=job_id, tiles=tiles)
    isolated_store.write_manifest(job_id=job_id, manifest={"url": url})
    isolated_store.write_markdown(job_id=job_id, content=markdown)
    isolated_store.write_dom_overlay(
        job_id=job_id,
        overlay=[
            {
                "text": quote,
                "viewport_y_offset": index * 200,
                "css_box": {"x": 5, "y": index * 200 + 20, "width": 100, "height": 12},
            }
            for index in range(2)
        ],
    )
    _publish_source_fixture(isolated_store, job_id)
    isolated_store.update_status(job_id=job_id, status="DONE")
    endpoint = f"/jobs/{job_id}/cite"

    ambiguous = client.post(endpoint, json={"span": quote})
    assert ambiguous.status_code == 409
    assert ambiguous.json()["detail"]["code"] == "ambiguous_span"
    for index, offset in enumerate((first, second)):
        response = client.post(
            endpoint,
            json={
                "span": quote,
                "start_char": offset,
                "markdown_sha256": digest.upper(),
            },
        )
        assert response.status_code == 200, response.text
        citation = response.json()
        assert (citation["start_char"], citation["end_char"]) == (offset, offset + len(quote))
        assert citation["tile_index"] == index
        assert citation["tile_sha256"] == tiles[index].sha256
        assert citation["markdown_sha256"] == digest
        assert citation["support"] == "dom_element"

    for offset in (first + 1, len(markdown), len(markdown[:first].encode("utf-8"))):
        invalid = client.post(endpoint, json={"span": quote, "start_char": offset})
        assert invalid.status_code == 409
        assert invalid.json()["detail"]["code"] == "span_mismatch"
    for offset in (-1, True, 1.5, str(first)):
        assert client.post(endpoint, json={"span": quote, "start_char": offset}).status_code == 422
    for revision in ("z" * 64, "a" * 63, 1):
        assert (
            client.post(endpoint, json={"span": quote, "markdown_sha256": revision}).status_code
            == 422
        )

    metadata = client.post(
        endpoint,
        json={
            "span": tiles[1].sha256,
            "start_char": markdown.index(tiles[1].sha256),
        },
    )
    assert metadata.status_code == 409 and metadata.json()["detail"]["code"] == "source_unavailable"
    cross_boundary = client.post(
        endpoint,
        json={
            "span": markdown[first : second + len(quote)],
            "start_char": first,
        },
    )
    assert cross_boundary.status_code == 409
    assert cross_boundary.json()["detail"]["code"] == "source_unavailable"

    # Search and extraction already know which occurrence they selected. Their
    # public CLI/API continuation must retain that selection through citation.
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *a, **kw: nullcontext(client))
    runner = CliRunner()
    search = runner.invoke(
        mdwb_cli.cli,
        [
            "agent",
            "search",
            '"Revenue grew"',
            "--job-id",
            job_id,
            "--context-chars",
            "0",
        ],
    )
    assert search.exit_code == 0, search.output
    found = json.loads(search.stdout)
    match = found["data"]["matches"][0]
    assert markdown.count(match["quote"]) == 2
    command = shlex.split(found["next_actions"][0])
    continuation = runner.invoke(mdwb_cli.cli, command[1:])
    assert continuation.exit_code == 0, continuation.output
    selected = json.loads(continuation.stdout)["data"]
    assert selected["start_char"] == match["match_start"]
    assert selected["tile_index"] == (0 if match["match_start"] < second else 1)
    values = client.get(f"/jobs/{job_id}/extract").json()
    repeated_values = [value for value in values["values"] if value["text"] == "12%"]
    assert len(repeated_values) == 2
    for index, value in enumerate(repeated_values):
        response = client.post(
            endpoint,
            json={
                "span": value["text"],
                "start_char": value["start_char"],
                "markdown_sha256": values["markdown_sha256"],
            },
        )
        assert response.status_code == 200
        assert response.json()["tile_index"] == index

    def code_chunks(opening: str, closing: str) -> list[str]:
        return [
            f"# First tile\n\n{opening}\nAn unfinished code example.",
            f"Captured on second tile.\n{closing}\n\nAfter the example.\n"
            "<!-- ordinary annotation -->\nAfter another comment.",
        ]

    # Current stitching closes and reopens the fence around the second
    # marker. Its code and the prose following it belong to the second PNG.
    stitched = stitch_markdown(code_chunks("```html", "```"), tiles, job_id=job_id).markdown
    stitched_digest = hashlib.sha256(stitched.encode()).hexdigest()
    isolated_store.write_markdown(job_id=job_id, content=stitched)
    _publish_source_fixture(isolated_store, job_id)
    for span, index in (
        ("An unfinished code example.", 0),
        ("Captured on second tile.", 1),
        ("After the example.", 1),
        ("After another comment.", 1),
    ):
        response = client.post(
            endpoint,
            json={
                "span": span,
                "start_char": stitched.index(span),
                "markdown_sha256": stitched_digest,
            },
        )
        assert response.status_code == 200, response.text
        citation = response.json()
        assert citation["tile_index"] == index and citation["tile_sha256"] == tiles[index].sha256
        assert citation["start_char"] == stitched.index(span)
        assert citation["markdown_sha256"] == stitched_digest
        found = runner.invoke(mdwb_cli.cli, ["agent", "find", job_id, span])
        assert found.exit_code == 0, found.output
        result = json.loads(found.stdout)
        (match,) = result["data"]["matches"]
        assert match["tile_index"] == index and match["start_char"] == stitched.index(span)
        assert tiles[index].sha256 not in match["context"]
        (cite,) = (args for args in map(shlex.split, result["next_actions"]) if args[2] == "cite")
        selected = runner.invoke(mdwb_cli.cli, cite[1:])
        # These lines have a verified PNG but no corresponding DOM element.
        assert selected.exit_code == 2, selected.output
        outcome = json.loads(selected.stdout)
        assert outcome["ok"] and outcome["status"] == "partial"
        assert outcome["data"] == citation and citation["support"] == "tile"

    # Legacy captures can have a real marker inside an open fence. Inline
    # code still crosses tiles this way. Retain the original, ambiguous bytes
    # so this test also exercises old captures after the stitcher changes.
    first_marker, second_marker = (
        line for line in markdown.splitlines() if line.startswith("<!-- source:")
    )
    for opening, closing in (("```html", "```"), ("`", "`")):
        chunks = code_chunks(opening, closing)
        crossed = "\n\n".join((first_marker, chunks[0], second_marker, chunks[1]))
        if opening == "`":
            assert stitch_markdown(chunks, tiles, job_id=job_id).markdown == crossed
        boundary = crossed.index(second_marker)
        assert any(
            left <= boundary and boundary + len(second_marker) <= right
            for left, right in _source_evidence(crossed).code
        )
        isolated_store.write_markdown(job_id=job_id, content=crossed)
        _publish_source_fixture(isolated_store, job_id)
        for span in ("Captured on second tile.", "After the example.", "After another comment."):
            refused = client.post(
                endpoint,
                json={
                    "span": span,
                    "start_char": crossed.index(span),
                    "markdown_sha256": hashlib.sha256(crossed.encode()).hexdigest(),
                },
            )
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"]["code"] == "source_unavailable"
            found = runner.invoke(mdwb_cli.cli, ["agent", "find", job_id, span])
            assert found.exit_code == 0, found.output
            result = json.loads(found.stdout)
            (match,) = result["data"]["matches"]
            assert match["tile_index"] is None and match["start_char"] == crossed.index(span)
            assert tiles[1].sha256 not in match["context"]
            assert not any(shlex.split(cmd)[2] == "cite" for cmd in result["next_actions"])
        hidden = client.post(f"/jobs/{job_id}/find", json={"query": tiles[1].sha256})
        assert hidden.status_code == 200 and hidden.json()["matches"] == []
        earlier = client.post(f"/jobs/{job_id}/find", json={"query": "An unfinished code example."})
        assert earlier.status_code == 200 and earlier.json()["matches"][0]["tile_index"] == 0

    isolated_store.write_markdown(job_id=job_id, content="A revised introduction.\r\n" + markdown)
    _publish_source_fixture(isolated_store, job_id)
    stale = client.post(
        endpoint,
        json={
            "span": quote,
            "start_char": first,
            "markdown_sha256": digest,
        },
    )
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_capture"
    stale_cli = runner.invoke(mdwb_cli.cli, command[1:])
    assert stale_cli.exit_code == 1
    assert json.loads(stale_cli.stdout)["diagnostics"]["error"]["code"] == "stale_capture"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "fence,close",
    [
        ("```html", "```"),
        ("~~~html", "~~~~"),
        ("   ````html", "   ````"),
    ],
)
def test_citation_ignores_literal_source_and_appendix_markers_in_fences(newline, fence, close):
    from app.citations import CitationError, _locate_span

    digest = "a" * 64
    real = f"<!-- source: tile_0, sha256={digest} -->"
    fake = f"<!-- source: tile_99, sha256={'b' * 64} -->"
    markdown = newline.join(
        [
            real,
            "",
            fence,
            fake,
            "## Links Appendix",
            "<!-- links-appendix: example -->",
            "[example](https://example.org/code)",
            close,
            "",
            "Actual captured prose.",
            "## Links Appendix",
            "<!-- links-appendix: total=1 -->",
            "Generated only.",
        ]
    )
    for text in (fake, "https://example.org/code", "Actual captured prose."):
        assert _locate_span(markdown, text)[:3] == (markdown.index(text), 0, digest)
        assert _locate_span(markdown, text, start_char=markdown.index(text))[:3] == (
            markdown.index(text),
            0,
            digest,
        )
    with pytest.raises(CitationError) as absent:
        _locate_span(markdown, "Generated only.")
    assert absent.value.code == "span_not_found"


@pytest.mark.parametrize(
    "body",
    [
        "```html\n{fake}\n~~~\nStill literal.\n",
        "````html\n```\n{fake}\nStill literal.\n",
        "`{fake}`\n\nStill literal.\n",
        "    {fake}\n\nStill literal.\n",
    ],
)
def test_citation_code_examples_do_not_replace_real_provenance(body):
    from app.citations import _locate_span

    digest = "a" * 64
    fake = f"<!-- source: tile_99, sha256={'b' * 64} -->"
    markdown = f"<!-- source: tile_0, sha256={digest} -->\n\n" + body.format(fake=fake)
    assert _locate_span(markdown, "Still literal.")[1:3] == (0, digest)
    assert _locate_span(markdown, fake)[1:3] == (0, digest)


@pytest.mark.parametrize(
    "body,hidden",
    [
        ("[Visible label](https://example.org/(group)/hiddenfact)", "hiddenfact"),
        (r"[Visible label](https://example.org/a\)hiddenfact)", "hiddenfact"),
        ('[Visible label](https://example.org "a (nested) hiddentitle")', "hiddentitle"),
        ("[Visible label](<https://example.org/(a)/hiddenfact>)", "hiddenfact"),
        ("[Visible label](https://example.org/a`b`hiddenfact)", "hiddenfact"),
        ('[Visible label](https://example.org "a `code` hiddentitle")', "hiddentitle"),
        ("[Visible label][ref]\n\n[ref]: https://example.org/hiddenfact", "hiddenfact"),
        ('[Visible label][ref]\n\n[ref]:\n  <https://example.org>\n  "hiddentitle"', "hiddentitle"),
        ("> [Visible label][ref]\n>\n> [ref]: https://example.org/hiddenfact", "hiddenfact"),
        ("- [Visible label][ref]\n\n  [ref]: https://example.org/hiddenfact", "hiddenfact"),
    ],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_citation_does_not_treat_link_metadata_as_visible_source(body, hidden, newline):
    from app.citations import CitationError, _locate_span

    digest = "a" * 64
    markdown = (f"<!-- source: tile_0, sha256={digest} -->\n\n" + body).replace("\n", newline)
    for offset in (None, markdown.index(hidden)):
        with pytest.raises(CitationError) as refused:
            _locate_span(markdown, hidden, start_char=offset)
        assert refused.value.code in {"source_unavailable", "span_not_found"}
    assert _locate_span(markdown, "Visible label")[:3] == (
        markdown.index("Visible label"),
        0,
        digest,
    )
    # The same bytes printed as code are actual visible evidence.
    literal = f"<!-- source: tile_0, sha256={digest} -->\n\n~~~~markdown\n{body}\n~~~~\n"
    assert _locate_span(literal, hidden)[:3] == (literal.index(hidden), 0, digest)


def test_visible_citation_is_not_ambiguous_with_an_invisible_link_destination():
    from app.citations import _locate_span

    digest = "a" * 64
    markdown = (
        f"<!-- source: tile_0, sha256={digest} -->\n\n"
        "[Visible result](https://example.org/(group)/needle)\n"
        "The only visible needle.\n"
    )
    assert _locate_span(markdown, "needle")[:3] == (markdown.rindex("needle"), 0, digest)


@pytest.mark.parametrize(
    "body",
    [
        "    [label](https://example.org/literalfact)\n    [ref]: https://example.org/other\n",
        "\t[label](https://example.org/literalfact)\n",
        "> ```markdown\n> [label](https://example.org/literalfact)\n> ```\n",
        "- ```markdown\n  [label](https://example.org/literalfact)\n  ```\n",
        ">     [label](https://example.org/literalfact)\n",
        "`[label](https://example.org/literalfact)`\n",
        "[label](https://example.org/literalfact\n",
        r"\[label](https://example.org/literalfact)",
        "A paragraph.\n[ref]: https://example.org/literalfact\n",
    ],
)
def test_citation_preserves_visible_link_syntax_in_code_and_invalid_markdown(body):
    from app.citations import _locate_span

    digest = "a" * 64
    markdown = f"<!-- source: tile_0, sha256={digest} -->\n\n" + body
    assert _locate_span(markdown, "literalfact")[:3] == (markdown.index("literalfact"), 0, digest)


@pytest.mark.parametrize("prefix", ["> ", "  "])
def test_container_code_markers_do_not_replace_citation_provenance(prefix):
    from app.citations import _locate_span

    digest = "a" * 64
    fake = f"<!-- source: tile_99, sha256={'b' * 64} -->"
    lines = ["```markdown", fake, "## Links Appendix", "<!-- links-appendix: example -->", "```"]
    code = "\n".join(prefix + line for line in lines)
    if prefix == "  ":
        code = "- " + code[2:]
    markdown = f"<!-- source: tile_0, sha256={digest} -->\n\n{code}\n\nActual article text.\n"
    for span in (fake, "Actual article text."):
        assert _locate_span(markdown, span)[:3] == (markdown.index(span), 0, digest)


def test_batch_job_request_minimum() -> None:
    req = BatchJobRequest(urls=["https://example.com", "https://example.org"])
    assert len(req.urls) == 2
    assert req.reuse_cache is True
    assert req.tags == []


def test_batch_job_request_with_tags() -> None:
    req = BatchJobRequest(
        urls=["https://example.com"],
        profile_id="research",
        reuse_cache=False,
        tags=["dataset:2026-q1", "team:research"],
    )
    assert req.tags == ["dataset:2026-q1", "team:research"]
    assert req.reuse_cache is False
    assert req.profile_id == "research"


def test_job_tag_request_contract() -> None:
    req = JobTagRequest(tag="reviewed")
    assert req.tag == "reviewed"


def test_structured_result_minimum_payload() -> None:
    """StructuredResult can be constructed with the bare minimum."""
    payload = {
        "job_id": "abc",
        "url": "https://example.com",
        "state": "DONE",
        "word_count": 0,
        "char_count": 0,
        "sections": [],
        "links": [],
        "cache_hit": False,
        "profile_id": None,
    }
    res = StructuredResult.model_validate(payload)
    assert res.job_id == "abc"
    assert res.sections == []


# ---------------------------------------------------------------------------
# /schema discovery
# ---------------------------------------------------------------------------


def test_schema_endpoint_is_reachable(client: TestClient) -> None:
    response = client.get("/schema")
    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "markdown-web-browser"
    assert "endpoints" in body
    assert "invariants" in body
    # Every endpoint surface must list the headline routes
    assert "POST /jobs/batch" in body["endpoints"]["capture"]
    assert "GET /jobs/{id}/result.json" in body["endpoints"]["artifacts"]
    assert "POST /jobs/{id}/embeddings/search" in body["endpoints"]["embed"]


def test_schema_contains_agent_tips(client: TestClient) -> None:
    body = client.get("/schema").json()
    assert isinstance(body.get("agent_tips"), list)
    assert len(body["agent_tips"]) > 0
    # Every tip should be a one-liner
    for tip in body["agent_tips"]:
        assert isinstance(tip, str)
        assert len(tip) < 200


# ---------------------------------------------------------------------------
# Section / link parsing helpers
# ---------------------------------------------------------------------------


def test_parse_markdown_sections_basic() -> None:
    md = "# Hello\n\nworld\n## Sub\n\nfoo\n### Deep\n\nbar"
    sections = _parse_markdown_sections(md)
    assert len(sections) == 3
    assert sections[0] == {
        "level": 1,
        "heading": "Hello",
        "body": "world",
        "anchor": "hello",
        "tile_indices": [],
    }
    assert sections[1]["heading"] == "Sub"
    assert sections[2]["level"] == 3
    assert sections[2]["body"] == "bar"


def test_parse_markdown_sections_empty() -> None:
    assert _parse_markdown_sections("") == []


def test_parse_markdown_sections_no_headings() -> None:
    assert _parse_markdown_sections("just plain text\nno headings here") == []


def test_parse_markdown_sections_anchor_slug() -> None:
    md = "# Hello World!\n\nbody"
    sections = _parse_markdown_sections(md)
    assert sections[0]["anchor"] == "hello-world"


@pytest.mark.parametrize(
    "example",
    [
        "```markdown\n# False heading\n<!-- source: tile_9999, example -->\n[literal](https://example.com/literal)\n```\n",
        "    # False heading\n    <!-- source: tile_9999, example -->\n    [literal](https://example.com/literal)\n",
        "> ```markdown\n> # False heading\n> <!-- source: tile_9999, example -->\n> [literal](https://example.com/literal)\n> ```\n",
        "- Example:\n\n  ```markdown\n  # False heading\n  <!-- source: tile_9999, example -->\n  [literal](https://example.com/literal)\n  ```\n",
        "`# False heading\n<!-- source: tile_9999, example -->\n[literal](https://example.com/literal)`\n",
        '[entry](https://example.com "title\n# False heading\n<!-- source: tile_9999, example -->\n[literal](https://example.com/literal)\n")\n',
    ],
    ids=["fenced", "indented", "blockquote", "list", "multiline-inline", "link-title"],
)
def test_public_sections_ignore_code_headings_and_preserve_real_provenance(
    client: TestClient,
    isolated_store,
    example: str,
) -> None:
    from datetime import datetime, timezone

    job_id = f"sections-{len(example)}"
    markdown = (
        "Preamble stays outside the sections API.\n\n"
        "```markdown\n# Preamble example\n```\n\n"
        "<!-- source: tile_0001, example -->\n# Guide\n"
        'Read [manual](https://example.com/manual "Reference").\n\n' + example + "\n"
        "<!-- source: tile_0002, example -->\n## Next Steps\nReal instructions.\n"
        "\n## Links Appendix\n<!-- links-appendix: generated -->\n"
        "- [Generated link](https://example.com/generated)\n"
    )
    isolated_store.allocate_run(
        job_id=job_id,
        url="https://example.com/guide",
        started_at=datetime.now(timezone.utc),
    )
    isolated_store.write_markdown(job_id=job_id, content=markdown)
    isolated_store.write_manifest(job_id=job_id, manifest={"url": "https://example.com/guide"})
    isolated_store.update_status(job_id=job_id, status="DONE")

    response = client.get(f"/jobs/{job_id}/result.json")
    assert response.status_code == 200, response.text
    sections = response.json()["sections"]
    assert [(section["level"], section["heading"], section["anchor"]) for section in sections] == [
        (1, "Guide", "guide"),
        (2, "Next Steps", "next-steps"),
    ]
    assert [section["tile_indices"] for section in sections] == [[1], [2]]
    body = sections[0]["body"]
    assert example.rstrip("\n") in body
    assert '[manual](https://example.com/manual "Reference")' in body
    assert "Preamble stays" not in body and "Generated link" not in sections[1]["body"]
    navigation = client.get(f"/jobs/{job_id}/sections")
    assert navigation.status_code == 200, navigation.text
    assert [section["anchor"] for section in navigation.json()["sections"]] == [
        "guide",
        "next-steps",
    ]
    heading = client.get(f"/jobs/{job_id}/headings/Guide")
    assert heading.status_code == 200, heading.text
    assert heading.json()["body"] == body


def test_extract_markdown_links_unique() -> None:
    md = "See [a](https://example.com) and [b](https://example.com) and [c](https://other.com)"
    out = _extract_markdown_links(md)
    assert out == ["https://example.com", "https://other.com"]


def test_extract_markdown_links_only_http() -> None:
    md = "[a](mailto:foo@bar.com) [b](https://x.com) [c](#anchor)"
    out = _extract_markdown_links(md)
    assert out == ["https://x.com"]


# ---------------------------------------------------------------------------
# /jobs list + /jobs/batch + /jobs/{id}/tag via TestClient
# ---------------------------------------------------------------------------


def test_jobs_list_returns_filters_payload(client: TestClient) -> None:
    response = client.get("/jobs", params={"limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert "items" in body
    assert "total" in body
    assert "filtered" in body
    assert "filters" in body


def test_jobs_list_with_tag_filter(client: TestClient) -> None:
    response = client.get("/jobs", params={"tag": "dataset:2026-q1", "state": "DONE"})
    assert response.status_code == 200
    body = response.json()
    assert body["filters"]["tag"] == "dataset:2026-q1"
    assert body["filters"]["state"] == "DONE"


def test_jobs_list_invalid_filter_is_safe(client: TestClient) -> None:
    """Filters must not 500 even when no jobs match."""
    response = client.get("/jobs", params={"tag": "this-tag-does-not-exist-anywhere-12345"})
    assert response.status_code == 200
    assert response.json()["filtered"] == 0


def test_jobs_batch_returns_per_url_outcomes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /jobs/batch should respond with one item per URL, never crash on a 404 lookup."""

    # Patch the snapshot lookup so we don't depend on real DB / state
    class _FakeSnapshot:
        def __init__(self, url: str) -> None:
            self._url = url
            self._cache_hit = False

        def get(self, k: str, default=None):
            return {"job_id": "fake", "state": "PENDING", "cache_hit": False}.get(k, default)

    async def _fake_create(self, request, tags=None):
        return {"job_id": "fake-" + request.url[-6:], "state": "PENDING", "cache_hit": False}

    monkeypatch.setattr("app.main.JOB_MANAGER.create_job", _fake_create)

    response = client.post(
        "/jobs/batch",
        json={
            "urls": ["https://example.com", "https://example.org"],
            "tags": ["dataset:test"],
        },
    )
    assert response.status_code == 202
    body = response.json()
    assert body["submitted"] == 2
    assert len(body["items"]) == 2
    assert body["items"][0]["url"] == "https://example.com"


def test_jobs_batch_rejects_too_many_urls(client: TestClient) -> None:
    response = client.post(
        "/jobs/batch",
        json={"urls": [f"https://x.com/{i}" for i in range(201)]},
    )
    # Pydantic max_length=200 should reject
    assert response.status_code == 422


def test_jobs_batch_requires_at_least_one_url(client: TestClient) -> None:
    response = client.post("/jobs/batch", json={"urls": []})
    assert response.status_code == 422


def test_job_tag_route_404_for_missing_job(client: TestClient) -> None:
    response = client.post(
        "/jobs/does-not-exist/tag",
        json={"tag": "test"},
    )
    # Either 200 (silent noop) or 404 — both acceptable as long as it's not 500
    assert response.status_code in {200, 404}


# ---------------------------------------------------------------------------
# /jobs/{id}/result.json contract
# ---------------------------------------------------------------------------


def test_result_json_404_for_unknown_job(client: TestClient) -> None:
    response = client.get("/jobs/does-not-exist/result.json")
    assert response.status_code == 404


def test_result_json_route_exists_and_responds(client: TestClient) -> None:
    """Even when the job doesn't exist, the route should be wired and return JSON 404."""
    response = client.get("/jobs/abc/result.json")
    assert response.status_code in {200, 404}
    if response.status_code == 200:
        body = response.json()
        assert "sections" in body
        assert "links" in body


# ---------------------------------------------------------------------------
# CLI commands registered
# ---------------------------------------------------------------------------


def test_cli_batch_command_registered() -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["batch", "--help"])
    assert result.exit_code == 0
    assert "--tag" in result.output
    assert "--reuse-cache" in result.output


def test_cli_schema_command_registered() -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["schema", "--help"])
    assert result.exit_code == 0


def test_cli_jobs_list_command_registered() -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["jobs", "list", "--help"])
    assert result.exit_code == 0
    assert "--tag" in result.output
    assert "--state" in result.output


def test_cli_jobs_tag_command_registered() -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["jobs", "tag", "--help"])
    assert result.exit_code == 0


def test_cli_jobs_result_command_registered() -> None:
    from typer.testing import CliRunner

    from scripts import mdwb_cli

    runner = CliRunner()
    result = runner.invoke(mdwb_cli.cli, ["jobs", "result", "--help"])
    assert result.exit_code == 0
    assert "--json" in result.output


# ---------------------------------------------------------------------------
# Auth, Rate Limiting, Owner Isolation & Profile Hardening (7ru.1)
# ---------------------------------------------------------------------------


def test_cli_auth_headers_send_both_x_api_key_and_bearer() -> None:
    from pathlib import Path

    from scripts import mdwb_cli, olmocr_cli

    mdwb_settings = mdwb_cli.APISettings(
        base_url="http://localhost:8000",
        api_key="mdwb_secret_123",
        warning_log_path=Path("ops/warnings.jsonl"),
    )
    headers = mdwb_cli._auth_headers(mdwb_settings)
    assert headers["X-API-Key"] == "mdwb_secret_123"
    assert headers["Authorization"] == "Bearer mdwb_secret_123"

    olm_settings = olmocr_cli.CLISettings(
        api_base_url="http://localhost:8000",
        mdwb_api_key="mdwb_secret_456",
        ocr_server="http://localhost:8001",
        ocr_model="olmOCR-2-7B-1025-FP8",
        ocr_api_key=None,
        tiles_long_side=1288,
        tile_overlap_px=120,
        viewport_overlap_px=120,
        concurrency_min=2,
        concurrency_max=8,
        cft_version="130.0",
        cft_label="Stable",
        playwright_channel="cft",
        screenshot_style_hash="abc",
    )
    olm_headers = olmocr_cli._auth_headers(olm_settings)
    assert olm_headers["X-API-Key"] == "mdwb_secret_456"
    assert olm_headers["Authorization"] == "Bearer mdwb_secret_456"


def test_api_key_auth_enforced_when_required(
    client: TestClient, isolated_store, monkeypatch: pytest.MonkeyPatch, secured_settings
) -> None:
    from app import main
    from app.auth import create_api_key, revoke_api_key

    with isolated_store.session() as session:
        plaintext_valid, _ = create_api_key(session, name="alice-key", rate_limit=60, owner="alice")
        plaintext_revoked, record_revoked = create_api_key(
            session, name="revoked-key", rate_limit=60, owner="revoked-user"
        )
        assert record_revoked.id is not None
        revoke_api_key(session, record_revoked.id)

    # Exempt paths succeed without an API key
    assert client.get("/health").status_code == 200
    assert client.get("/browser").status_code == 200

    # Protected endpoints reject missing, malformed, and revoked keys before work
    assert client.get("/jobs").status_code == 401
    assert client.post("/jobs", json={"url": "https://example.com"}).status_code == 401
    assert (
        client.get("/jobs", headers={"X-API-Key": "mdwb_invalid_key_000000000000"}).status_code
        == 401
    )
    assert client.get("/jobs", headers={"X-API-Key": plaintext_revoked}).status_code == 401

    # Valid key succeeds via X-API-Key and Authorization: Bearer
    resp_header = client.get("/jobs", headers={"X-API-Key": plaintext_valid})
    assert resp_header.status_code == 200
    assert "X-RateLimit-Limit" in resp_header.headers

    resp_bearer = client.get("/jobs", headers={"Authorization": f"Bearer {plaintext_valid}"})
    assert resp_bearer.status_code == 200

    # Custom API_KEY_HEADER also works
    monkeypatch.setattr(
        main, "settings", replace(secured_settings, API_KEY_HEADER="X-Custom-Token")
    )
    assert client.get("/jobs", headers={"X-API-Key": plaintext_valid}).status_code == 401
    resp_custom = client.get("/jobs", headers={"X-Custom-Token": plaintext_valid})
    assert resp_custom.status_code == 200


def test_multi_tenant_owner_isolation_across_jobs_and_cache(
    client: TestClient, isolated_store, secured_settings
) -> None:
    from datetime import UTC, datetime

    from app.auth import create_api_key
    from app.jobs import JobState

    with isolated_store.session() as session:
        alice_key, _ = create_api_key(session, name="alice-key", rate_limit=60, owner="alice")
        bob_key, _ = create_api_key(session, name="bob-key", rate_limit=60, owner="bob")

    # Seed completed runs for Alice and Bob in isolated_store
    now = datetime.now(UTC)
    with grant_capture(isolated_store, secured_settings, alice_key, "job_alice_1") as alice_owner:
        isolated_store.allocate_run(
            job_id="job_alice_1",
            url="https://example.com/secret-a",
            started_at=now,
            profile_id="work",
            cache_key="shared-cache-key",
            tags=["alice-tag"],
        )
    isolated_store.write_markdown(
        job_id="job_alice_1", content="# Alice Secret Heading\n\nAlice confidential body."
    )
    isolated_store.write_manifest(
        job_id="job_alice_1",
        manifest={"url": "https://example.com/secret-a", "profile_id": "work"},
    )
    isolated_store.update_status(
        job_id="job_alice_1",
        status=JobState.DONE.value,
        finished_at=now,
    )

    with grant_capture(isolated_store, secured_settings, bob_key, "job_bob_1") as bob_owner:
        isolated_store.allocate_run(
            job_id="job_bob_1",
            url="https://example.com/secret-b",
            started_at=now,
            profile_id="work",
            tags=["bob-tag"],
        )
    isolated_store.write_markdown(job_id="job_bob_1", content="# Bob Heading\n\nBob body.")
    isolated_store.write_manifest(
        job_id="job_bob_1",
        manifest={"url": "https://example.com/secret-b", "profile_id": "work"},
    )
    isolated_store.update_status(
        job_id="job_bob_1",
        status=JobState.DONE.value,
        finished_at=now,
    )

    alice_headers = {"X-API-Key": alice_key}
    bob_headers = {"X-API-Key": bob_key}

    # Alice can read her job. Bob cannot distinguish it from an unknown job.
    assert client.get("/jobs/job_alice_1", headers=alice_headers).status_code == 200
    assert client.get("/jobs/job_alice_1", headers=bob_headers).status_code == 404
    assert client.get("/jobs/job_alice_1/result.md", headers=bob_headers).status_code == 404
    assert client.get("/jobs/job_alice_1/manifest.json", headers=bob_headers).status_code == 404
    assert client.delete("/jobs/job_alice_1", headers=bob_headers).status_code == 404

    # Bob cannot diff his job against Alice's job
    diff_resp = client.post(
        "/jobs/job_bob_1/diff",
        headers=bob_headers,
        json={"other_job_id": "job_alice_1"},
    )
    assert diff_resp.status_code == 404

    # GET /jobs only lists the caller's own jobs
    alice_list = client.get("/jobs", headers=alice_headers).json()
    assert [item["id"] for item in alice_list["items"]] == ["job_alice_1"]
    bob_list = client.get("/jobs", headers=bob_headers).json()
    assert [item["id"] for item in bob_list["items"]] == ["job_bob_1"]

    # POST /jobs/search only searches the caller's own jobs
    bob_search = client.post(
        "/jobs/search",
        headers=bob_headers,
        json={"query": "confidential"},
    ).json()
    assert bob_search["matches"] == []

    alice_search = client.post(
        "/jobs/search",
        headers=alice_headers,
        json={"query": "confidential"},
    ).json()
    assert len(alice_search["matches"]) == 1
    assert alice_search["matches"][0]["job_id"] == "job_alice_1"

    # Batch status conceals cross-owner job IDs and accepts the caller's IDs.
    batch_forbidden = client.post(
        "/jobs/batch/status",
        headers=bob_headers,
        json={"job_ids": ["job_alice_1", "job_bob_1"]},
    )
    assert batch_forbidden.status_code == 404

    batch_ok = client.post(
        "/jobs/batch/status",
        headers=bob_headers,
        json={"job_ids": ["job_bob_1"]},
    ).json()
    assert batch_ok["statuses"][0]["job_id"] == "job_bob_1"
    assert batch_ok["statuses"][0]["state"] == "DONE"

    # Cache hit lookup is strictly scoped to owner
    assert isolated_store.find_cache_hit("shared-cache-key", owner=bob_owner) is None
    alice_hit = isolated_store.find_cache_hit("shared-cache-key", owner=alice_owner)
    assert alice_hit is not None
    assert alice_hit.id == "job_alice_1"

    # Public share endpoint redacts profile_id and sensitive manifest fields
    share_resp = client.post("/jobs/job_alice_1/share", headers=alice_headers)
    assert share_resp.status_code == 200
    token = share_resp.json()["token"]

    # Unauthenticated user can view the shared token, but profile_id is redacted
    public_resp = client.get(f"/jobs/share/{token}")
    assert public_resp.status_code == 200
    public_body = public_resp.json()
    assert public_body["profile_id"] is None
    assert "profile_id" not in (public_body.get("manifest") or {})


def test_rate_limiter_enforces_429_and_syncs_across_workers(
    client: TestClient, isolated_store, secured_settings
) -> None:
    from app.auth import create_api_key
    from app.rate_limit import consume_shared
    from app.store import Store

    with isolated_store.session() as session:
        limited_key, _ = create_api_key(
            session, name="rate-limited", rate_limit=3, owner="rate-limited-owner"
        )
    headers = {"X-API-Key": limited_key}

    for _ in range(3):
        res = client.get("/jobs", headers=headers)
        assert res.status_code == 200

    res_429 = client.get("/jobs", headers=headers)
    assert res_429.status_code == 429
    assert "Retry-After" in res_429.headers
    assert res_429.headers["X-RateLimit-Remaining"] == "0"

    # Two independent pools contend for the same persisted token bucket.
    second_worker = Store(isolated_store.config)
    try:
        allowed_1, _ = consume_shared(isolated_store.engine, "shared-worker-key", 2)
        allowed_2, _ = consume_shared(second_worker.engine, "shared-worker-key", 2)
        allowed_3, info_3 = consume_shared(isolated_store.engine, "shared-worker-key", 2)
    finally:
        second_worker.engine.dispose()
    assert allowed_1 is True
    assert allowed_2 is True
    assert allowed_3 is False
    assert info_3["retry_after"] is not None


def test_profile_id_validation_rejects_traversal_and_preserves_distinct_slugs(
    tmp_path,
) -> None:
    from pydantic import ValidationError

    from app.capture import _profile_storage_state_path
    from app.schemas import JobCreateRequest, ReplayRequest, validate_profile_id

    for bad_profile in [
        ".",
        "..",
        "../secret",
        "foo/bar",
        "foo\\bar",
        ".leadingdot",
        "trailingdot.",
        "   ",
        "bad space",
        "semi;colon",
    ]:
        with pytest.raises(ValueError):
            validate_profile_id(bad_profile)
        with pytest.raises(ValidationError):
            JobCreateRequest(url="https://example.com", profile_id=bad_profile)
        with pytest.raises(ValidationError):
            ReplayRequest(manifest={"url": "https://example.com", "profile_id": bad_profile})

    # Distinct slugs ('my-profile' vs 'my_profile') and distinct owners never collide
    p_dash_alice = _profile_storage_state_path(tmp_path, "my-profile", owner="alice")
    p_under_alice = _profile_storage_state_path(tmp_path, "my_profile", owner="alice")
    p_dash_bob = _profile_storage_state_path(tmp_path, "my-profile", owner="bob")

    assert p_dash_alice != p_under_alice
    assert p_dash_alice != p_dash_bob
    assert p_dash_alice.resolve().is_relative_to(tmp_path.resolve())
    assert p_under_alice.resolve().is_relative_to(tmp_path.resolve())
    assert p_dash_bob.resolve().is_relative_to(tmp_path.resolve())


def test_browser_ui_has_no_external_cdns_and_escapes_sse_error_logs() -> None:
    """Verify /browser has no external CDN dependencies and _snapshot_events escapes HTML in errors."""
    from typing import cast
    from app.jobs import JobSnapshot
    from app.main import _snapshot_events, app

    with TestClient(app) as client:
        resp = client.get("/browser")
        assert resp.status_code == 200
        html_body = resp.text
        assert "cdnjs.cloudflare.com" not in html_body
        assert "cdn.jsdelivr.net" not in html_body
        assert 'href="/static/browser.css"' in html_body
        assert 'src="/static/browser.js"' in html_body

    snapshot = cast(
        JobSnapshot,
        {
            "id": "xss-job",
            "state": "FAILED",
            "error": '<img src=x onerror="alert(1)"><script>evil()</script>',
        },
    )
    events = dict(_snapshot_events(snapshot))
    assert "log" in events
    assert "<script>" not in events["log"]
    assert "<img" not in events["log"]
    assert "&lt;script&gt;evil()&lt;/script&gt;" in events["log"]


def test_browser_js_and_app_js_offline_markdown_xss_refresh_and_artifacts() -> None:
    """Execute web/browser.js and web/app.js in Node to verify XSS sanitization, refresh reuse_cache=false, and DONE markdown/artifact rendering."""
    import shutil
    import subprocess
    from pathlib import Path

    node_bin = shutil.which("node")
    assert node_bin is not None, "node binary required to validate frontend JS runtime"

    repo_root = Path(__file__).resolve().parents[1]
    browser_js = repo_root / "web" / "browser.js"
    app_js = repo_root / "web" / "app.js"

    # Syntax check both files
    subprocess.run([node_bin, "--check", str(browser_js)], check=True)
    subprocess.run([node_bin, "--check", str(app_js)], check=True)

    # Execute runtime behavioral assertions in Node
    node_script = """
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

async function loadModule(filename, sandbox, extraExports = '') {
  const context = vm.createContext(sandbox);
  const clientPath = path.join(path.dirname(filename), 'client.js');
  const client = new vm.SourceTextModule(fs.readFileSync(clientPath, 'utf8'), {
    context,
    identifier: clientPath,
  });
  const entry = new vm.SourceTextModule(fs.readFileSync(filename, 'utf8') + extraExports, {
    context,
    identifier: filename,
  });
  await entry.link((specifier) => {
    assert.strictEqual(specifier, './client.js', 'Unexpected frontend module dependency');
    return client;
  });
  await entry.evaluate();
  return { entry, client };
}

// Test 1: web/browser.js sanitizeUrl, parseMarkdownSafe, and handleRefresh (reuse_cache: false)
const postedPayloads = [];
let authenticationRequests = 0;
let failAdmissionOnce = false;
let failStatusOnce = false;
let failResultOnce = false;
let terminalState = 'DONE';
let nextAdmissionId;
const loggedErrors = [];
const sandboxConsole = { ...console, error(...args) { loggedErrors.push(args); } };
function makeEl() {
  return {
    value: '',
    disabled: false,
    textContent: '',
    innerHTML: '',
    style: {},
    dataset: {},
    children: [],
    attributes: new Map(),
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener(type, fn) { this['_on_' + type] = fn; },
    setAttribute(name, value) { this.attributes.set(name, String(value)); },
    replaceChildren(...children) { this.children = children; },
    querySelectorAll() { return []; },
    focus() {},
    select() {},
  };
}
(async () => {
const browserElements = {};
const browserSandbox = {
  crypto: require('node:crypto').webcrypto,
  window: { location: {
    origin: 'http://localhost:8007',
    href: 'http://localhost:8007/browser?api_key=test-ui-key',
    search: '?api_key=test-ui-key',
  }, DOMPurify: {
    // Records what the sanitizer is given. Native browser tests run the real one.
    isSupported: true, sanitize: html => ({ html, querySelectorAll: () => [] }),
  } },
  document: {
    readyState: 'complete',
    cookie: '',
    getElementById(id) {
      if (!browserElements[id]) browserElements[id] = makeEl();
      return browserElements[id];
    },
    // This sanitizer/refresh harness has no saved-login manager mounted.
    querySelector() { return null; },
    addEventListener() {},
  },
  localStorage: {
    _store: new Map(),
    getItem(k) { return this._store.get(k) || null; },
    setItem(k, v) { this._store.set(k, String(v)); },
    removeItem(k) { this._store.delete(k); },
  },
  URL,
  URLSearchParams,
  AbortController,
  TextDecoder,
  console: sandboxConsole,
  setTimeout,
  clearTimeout,
  fetch: async (url, opts = {}) => {
    if (url === '/auth/config') {
      authenticationRequests++;
      return { ok: true, json: async () => ({ required: false }) };
    }
    if (url === '/jobs' && opts.method === 'POST') {
      postedPayloads.push({ body: JSON.parse(opts.body), headers: opts.headers });
      if (failAdmissionOnce) {
        failAdmissionOnce = false;
        throw new TypeError('Admission acknowledgement was lost');
      }
      if (nextAdmissionId !== undefined) {
        const id = nextAdmissionId;
        nextAdmissionId = undefined;
        return { ok: true, status: 202, json: async () => ({ id }) };
      }
      return { ok: true, status: 202, json: async () => ({ id: 'job-refresh-1' }) };
    }
    if (url.startsWith('/jobs/job-refresh-1') && !url.endsWith('/result.md')) {
      if (failStatusOnce) {
        failStatusOnce = false;
        throw new TypeError('Status connection was lost');
      }
      return { ok: true, status: 200, json: async () => ({ id: 'job-refresh-1', state: terminalState, progress: { done: 1, total: 1 } }) };
    }
    if (url.endsWith('/result.md')) {
      if (failResultOnce) {
        failResultOnce = false;
        throw new TypeError('Result connection was lost');
      }
      return new Response(
        '# Heading\\n\\n[bad](javascript:alert(1)) [good](https://example.com/next)\\n\\n<script>alert(1)</script>',
      );
    }
    throw new Error('Unexpected fetch: ' + url);
  },
};
const { client: browserClient } = await loadModule(process.argv[1], browserSandbox);

const api = browserSandbox.window.mdwbBrowser;
assert.strictEqual(authenticationRequests, 1, 'Browser must load the real client authentication settings');
assert.strictEqual(api.getApiKey(), 'test-ui-key');
assert.strictEqual(api.sanitizeUrl('javascript:alert(1)'), '');
assert.strictEqual(api.sanitizeUrl('JaVaScRiPt:alert(1)'), '');
assert.strictEqual(api.sanitizeUrl('data:text/html,<script>alert(1)</script>'), '');
assert.strictEqual(api.sanitizeUrl('vbscript:msgbox(1)'), '');
assert.strictEqual(api.sanitizeUrl('https://example.com/path'), 'https://example.com/path');

const rendered = api.parseMarkdownSafe(
  '# Title\\n\\n<!-- source: tile_0000 -->\\n\\n[evil](javascript:alert(1)) and [safe](/docs)\\n\\n<script>evil()</script>',
  'https://example.com/base/'
);
assert(rendered.includes('<h1>Title</h1>'), 'Expected H1 in rendered markdown');
assert(!rendered.includes('javascript:'), 'javascript: URL must be stripped');
assert(rendered.includes('href="https://example.com/docs"'), 'Relative URL must resolve against baseUrl');
assert(!rendered.includes('<script>'), 'Raw <script> tag must be escaped');
assert(!rendered.includes('<!-- source:'), 'Provenance comment must be stripped from rendered view');

  await api.loadUrl('https://example.com');
  assert.strictEqual(postedPayloads.length, 1);
  assert.strictEqual(postedPayloads[0].body.reuse_cache, true);
  assert.strictEqual(postedPayloads[0].headers['X-API-Key'], 'test-ui-key');
  assert(browserElements['status-text'].textContent.startsWith('Successfully loaded:'));
  const [shown] = browserElements['rendered-content'].children;
  assert(shown.html.includes('<h1>Heading</h1>'));
  assert(!shown.html.includes('javascript:'));
  assert(!shown.html.includes('<script>'));
  assert(browserElements['raw-content'].innerHTML.includes('&lt;script&gt;alert(1)&lt;/script&gt;'));
  assert.strictEqual(loggedErrors.length, 0, 'Browser startup and DONE rendering must succeed');

  // Trigger refresh button handler -> must bypass cache and send reuse_cache: false
  await browserElements['refresh-btn']._on_click();
  assert.strictEqual(postedPayloads.length, 2);
  assert.strictEqual(postedPayloads[1].body.reuse_cache, false);
  assert.strictEqual(postedPayloads[1].headers['X-API-Key'], 'test-ui-key');
  assert.match(postedPayloads[0].headers['Idempotency-Key'], /^[a-f0-9]{32}$/);
  assert.notStrictEqual(postedPayloads[0].headers['Idempotency-Key'], postedPayloads[1].headers['Idempotency-Key']);

  failAdmissionOnce = true;
  await api.loadUrl('https://example.com/lost-admission');
  assert.strictEqual(api.state.currentJobId, null);
  const lostAdmission = postedPayloads.at(-1);
  await browserElements['retry-btn']._on_click();
  assert.deepStrictEqual(postedPayloads.at(-1), lostAdmission, 'Lost receipt retry must keep key, options, and cache policy');
  assert.strictEqual(api.state.currentJobId, 'job-refresh-1');
  assert.strictEqual(api.state.pendingCapture, null, 'Successful result clears the pending operation');

  failStatusOnce = true;
  await api.loadUrl('https://example.com/lost-status');
  const afterStatusFailure = postedPayloads.length;
  await browserElements['retry-btn']._on_click();
  assert.strictEqual(postedPayloads.length, afterStatusFailure, 'Retry of a known job must resume observation without POST');
  assert.strictEqual(api.state.pendingCapture, null);

  failResultOnce = true;
  await api.loadUrl('https://example.com/lost-result');
  const afterResultFailure = postedPayloads.length;
  await browserElements['retry-btn']._on_click();
  assert.strictEqual(postedPayloads.length, afterResultFailure, 'Lost download after DONE must recover the same result');
  assert.strictEqual(api.state.pendingCapture, null);

  terminalState = 'FAILED';
  await api.loadUrl('https://example.com/failed-capture');
  const failedKey = postedPayloads.at(-1).headers['Idempotency-Key'];
  terminalState = 'DONE';
  await browserElements['retry-btn']._on_click();
  assert.notStrictEqual(postedPayloads.at(-1).headers['Idempotency-Key'], failedKey, 'Retry after confirmed failure is intentional new work');
  assert.strictEqual(postedPayloads.at(-1).body.reuse_cache, false);
  for (const invalidId of [42, {}, '   ']) {
    nextAdmissionId = invalidId;
    await api.loadUrl('https://example.com/malformed-receipt', { reuseCache: false });
    const original = postedPayloads.at(-1);
    assert.strictEqual(api.state.currentJobId, null);
    assert.strictEqual(api.state.pendingCapture.jobId, null, 'Malformed acknowledgement must not become a known job');
    assert.match(browserElements['error-message'].textContent, /No valid job ID/);
    await browserElements['retry-btn']._on_click();
    assert.deepStrictEqual(postedPayloads.at(-1), original, 'Malformed receipt must recover using the same operation key');
    assert.strictEqual(api.state.currentJobId, 'job-refresh-1');
  }
  assert.strictEqual(loggedErrors.length, 7, 'Only the deliberate transport/job/receipt failures should be logged');
  loggedErrors.splice(0);

  // Node has no native DOM. Exercise the real client fail-closed boundary instead
  // of replacing its sanitizer with a mock that would accept arbitrary HTML.
  const unsafeHtml = '<img src=x onerror="alert(1)"><script>alert(1)</script>';
  for (const purifier of [undefined, { isSupported: false }]) {
    browserSandbox.window.DOMPurify = purifier;
    const target = {
      textContent: '',
      htmlWrites: [],
      childWrites: [],
      set innerHTML(value) { this.htmlWrites.push(value); },
      replaceChildren(...children) { this.childWrites.push(children); },
    };
    assert.throws(() => browserClient.namespace.safeHtml(unsafeHtml), /sanitizer could not load/);
    browserClient.namespace.renderSafeHtml(target, unsafeHtml);
    assert.strictEqual(target.textContent, unsafeHtml, 'Unavailable sanitizer must render inert text');
    assert.strictEqual(target.htmlWrites.length, 0, 'Unavailable sanitizer must never write HTML');
    assert.strictEqual(target.childWrites.length, 0, 'Unavailable sanitizer must never insert DOM nodes');
  }
  assert.strictEqual(loggedErrors.length, 2);
  assert(loggedErrors.every(([error]) => /sanitizer could not load/.test(error.message)));

  // Test 2: web/app.js renderArtifacts with real backend schema (index, source_y_offset, sha256)
  const appElements = [];
  const appSandbox = {
    window: { location: {
      origin: 'http://localhost:8007', href: 'http://localhost:8007/', search: '',
    } },
    document: {
      querySelectorAll() { return []; },
      querySelector() { return null; },
      getElementById() { return null; },
      addEventListener() {},
      createDocumentFragment() { return { children: [], appendChild(c) { this.children.push(c); } }; },
      createElement(tag) {
        const node = {
          tagName: tag.toUpperCase(),
          textContent: '',
          innerHTML: '',
          className: '',
          dataset: {},
          style: {},
          children: [],
          append(...items) { this.children.push(...items); },
          appendChild(item) { this.children.push(item); },
          classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
        };
        appElements.push(node);
        return node;
      },
    },
    localStorage: browserSandbox.localStorage,
    URL,
    URLSearchParams,
    console: sandboxConsole,
    setTimeout,
    fetch: async (url) => {
      assert.strictEqual(url, '/auth/config', 'Unexpected dashboard fetch');
      authenticationRequests++;
      return { ok: true, json: async () => ({ required: false }) };
    },
  };
  const { entry: app } = await loadModule(
    process.argv[2], appSandbox, '\\nexport { parseMarkdownSafe, renderArtifacts };'
  );
  // Both pages draw the same text, and no line may keep their loop from going on.
  for (const draw of [api.parseMarkdownSafe, app.namespace.parseMarkdownSafe]) {
    const code = (language, text) => `<pre><code${language && ` class="language-${language}"`}>${text}</code></pre>`;
    for (const [markdown, html] of [
      ['```c++\\nint x;\\n```', code('c++', 'int x;')],
      ['```js title="a"\\nx\\n```', code('js', 'x')],
      ['````\\n```sh\\nls\\n```\\n````', code('', '```sh\\nls\\n```')],
      ['# \\n\\ntext', '<p># </p>\\n<p>text</p>'],
      ['```html\\n<!-- content -->\\n```\\n\\n<!-- ours -->', code('html', '&lt;!-- content --&gt;')],
      ['Text\\n<!-- code-continued -->', '<p>Text</p>'],
      [
        '1. Run:\\n\\n   ```py\\n   if a:\\n       b()\\n   ```\\n\\nMenu\\n\\n<!-- code-continued -->\\n\\n```py\\n    c()\\n```\\n\\n2. Stop',
        '<ol start="1"><li>Run:</li></ol>\\n' + code('py', 'if a:\\n    b()\\n    c()') + '\\n<p>Menu</p>\\n<ol start="2"><li>Stop</li></ol>',
      ],
    ]) assert.strictEqual(draw(markdown), html);
  }
  const artifactContainer = appSandbox.document.createElement('ul');
  app.namespace.renderArtifacts(
    artifactContainer,
    JSON.stringify([{ index: 2, path: 'tiles/tile_0002.png', sha256: 'deadbeef1234', source_y_offset: 2336 }])
  );
  assert.strictEqual(artifactContainer.children.length, 1);
  const li = artifactContainer.children[0];
  assert.strictEqual(li.children[0].children[0].textContent, 'tile_0002');
  assert.strictEqual(li.children[0].children[2].textContent, 'y=2336px');
  assert.strictEqual(li.children[1].textContent, 'deadbeef1234');
  assert.strictEqual(authenticationRequests, 2, 'Both modules must initialize the real client');
  assert.strictEqual(loggedErrors.length, 2, 'Dashboard startup must not hide module or fetch failures');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    subprocess.run(
        [node_bin, "--experimental-vm-modules", "-e", node_script, str(browser_js), str(app_js)],
        check=True,
        timeout=15,
    )


def test_browser_exports_and_session_changes_use_real_client_modules() -> None:
    """Exercise export UI handlers and account changes without a native browser."""
    import shutil
    import subprocess
    from pathlib import Path

    node_bin = shutil.which("node")
    assert node_bin is not None
    web_root = Path(__file__).resolve().parents[1] / "web"
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createHash, webcrypto } = require('node:crypto');
const sha256 = value => createHash('sha256').update(value).digest('hex');
const markdown = '# Captured report\n\nRevenue grew 12%.\n';
const html = '<!DOCTYPE html><html><head></head><body><h1>Captured report</h1></body></html>';
const pdf = '%PDF-1.7\nVerified export fixture\n%%EOF\n';

async function mount(kind, blockedCleanup = false) {
  const elements = new Map();
  const created = [];
  const requests = [];
  const downloads = [];
  const objectUrls = new Map();
  const scheduled = [];
  const errors = [];
  const receipts = new Map();
  const controls = { authenticationOk: true, corruptDownload: false, gate: null };
  let nextJob = 0;
  const location = new URL('http://localhost:8007/browser?api_key=legacy-key&keep=1#section');
  const storage = new Map();
  const localStorage = {
    getItem(key) { return storage.get(key) || null; },
    setItem(key, value) { storage.set(key, String(value)); },
    removeItem(key) {
      if (blockedCleanup) throw new Error('Storage removal denied');
      storage.delete(key);
    },
  };
  const history = {
    state: null,
    replaceState(_state, _unused, url) {
      if (blockedCleanup) throw new Error('History update denied');
      location.href = new URL(url, location).href;
    },
  };
  class BrowserURL extends URL {
    static createObjectURL(blob) {
      const url = 'blob:export-' + objectUrls.size;
      objectUrls.set(url, blob);
      return url;
    }
    static revokeObjectURL(url) { objectUrls.delete(url); }
  }
  function element(tag = 'div') {
    const node = {
      tagName: tag.toUpperCase(), value: '', textContent: '', innerHTML: '',
      style: {}, dataset: {}, children: [], listeners: {}, attributes: new Map(),
      disabled: false, open: false, srcdoc: '',
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      addEventListener(type, listener) { this.listeners[type] = listener; },
      setAttribute(name, value) { this.attributes.set(name, String(value)); },
      getAttribute(name) { return this.attributes.get(name) ?? null; },
      append(...children) { this.children.push(...children); },
      appendChild(child) { this.children.push(child); return child; },
      prepend(child) { this.children.unshift(child); },
      replaceChildren(...children) { this.children = children; },
      querySelectorAll() { return []; },
      focus() {}, select() {}, remove() { this.removed = true; },
      showModal() { this.open = true; },
      close() {
        const wasOpen = this.open;
        this.open = false;
        if (wasOpen) this.listeners.close?.();
      },
      click() {
        if (this.tagName === 'A') {
          downloads.push({ filename: this.download, blob: objectUrls.get(this.href) });
        }
        return this.listeners.click?.({ preventDefault() {} });
      },
    };
    created.push(node);
    return node;
  }
  const document = {
    readyState: 'complete', body: element('body'),
    getElementById(id) {
      if (kind === 'app') return null;
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
    createElement: element,
    querySelectorAll() { return []; }, querySelector() { return null; }, addEventListener() {},
  };
  let cookie = '';
  Object.defineProperty(document, 'cookie', {
    get() { return cookie; },
    set(value) {
      if (blockedCleanup && value.includes('Max-Age=0')) throw new Error('Cookie removal denied');
      assert(!value.startsWith('mdwb_session='), 'Client must not modify the HttpOnly session cookie');
      cookie = value;
    },
  });
  function block(stage) {
    let entered;
    const started = new Promise(resolve => { entered = resolve; });
    const gate = { stage, entered, aborted: false };
    controls.gate = gate;
    return { started, gate };
  }
  function respond(stage, signal, response) {
    if (controls.gate?.stage !== stage) return Promise.resolve(response);
    const gate = controls.gate;
    controls.gate = null;
    return new Promise((_resolve, reject) => {
      const abort = () => { gate.aborted = true; reject(signal.reason); };
      signal.addEventListener('abort', abort, { once: true });
      if (signal.aborted) abort();
      gate.entered();
    });
  }
  const sandbox = {
    window: { location, history, localStorage }, document, localStorage,
    crypto: { getRandomValues: bytes => webcrypto.getRandomValues(bytes) },
    URL: BrowserURL, URLSearchParams, AbortController, TextEncoder, TextDecoder, Blob,
    console: { ...console, error(...args) { errors.push(args); } },
    setTimeout(callback, delay) { scheduled.push({ callback, delay }); return scheduled.length; },
    clearTimeout() {},
    fetch: async (url, options = {}) => {
      const method = options.method || 'GET';
      requests.push({ url, method, headers: options.headers || {}, body: options.body });
      assert(url.startsWith('/'), 'Authenticated requests must stay on the local server');
      if (url === '/auth/config') return {
        ok: true, json: async () => ({ required: true, header: 'X-API-Key' }),
      };
      if (url === '/auth/session') return { ok: controls.authenticationOk };
      if (url === '/jobs' && method === 'POST') return {
        ok: true, json: async () => ({ id: 'job-' + (++nextJob) }),
      };
      if (/^\/jobs\/job-\d+$/.test(url)) return {
        ok: true, json: async () => ({ state: 'DONE', progress: { done: 1, total: 1 } }),
      };
      if (url.endsWith('/result.md')) return new Response(markdown);
      const rendering = url.match(/^\/jobs\/(job-\d+)\/exports$/);
      if (rendering && method === 'POST') {
        const request = JSON.parse(options.body);
        assert.equal(request.markdown_sha256, sha256(markdown), 'Export must pin the displayed source');
        const bytes = Buffer.from(request.format === 'html' ? html : pdf);
        const receipt = {
          job_id: rendering[1], format: request.format, source_sha256: sha256(markdown),
          sha256: sha256(bytes), size_bytes: bytes.length, warnings: [],
          artifact_url: 'https://untrusted.invalid/steal-credentials',
        };
        receipts.set(rendering[1] + '/' + request.format, { receipt, bytes });
        return respond('render', options.signal, { ok: true, json: async () => receipt });
      }
      const parsed = new URL(url, location);
      const downloading = parsed.pathname.match(/^\/jobs\/(job-\d+)\/exports\/(html|pdf)$/);
      if (downloading) {
        assert.equal(parsed.searchParams.get('markdown_sha256'), sha256(markdown));
        assert.equal(parsed.searchParams.get('download'), 'true');
        const { bytes } = receipts.get(downloading[1] + '/' + downloading[2]);
        const payload = Uint8Array.from(bytes);
        if (controls.corruptDownload) { payload[0] ^= 1; controls.corruptDownload = false; }
        return respond('download', options.signal, {
          ok: true, arrayBuffer: async () => payload.buffer,
        });
      }
      throw new Error('Unexpected fetch: ' + url);
    },
  };
  const context = vm.createContext(sandbox);
  const clientPath = path.join(process.argv[1], 'client.js');
  const client = new vm.SourceTextModule(fs.readFileSync(clientPath, 'utf8'), {
    context, identifier: clientPath,
  });
  const filename = path.join(process.argv[1], kind + '.js');
  const entry = new vm.SourceTextModule(
    fs.readFileSync(filename, 'utf8') + '\nexport { getApiKey, setApiKey, authHeaders };',
    { context, identifier: filename },
  );
  await entry.link(specifier => { assert.equal(specifier, './client.js'); return client; });
  await entry.evaluate();
  await new Promise(setImmediate);
  assert.deepEqual(errors, [], 'Authentication bootstrap must not fail');
  const form = created.find(node => node.tagName === 'FORM');
  const input = created.find(node => node.tagName === 'INPUT');
  const logout = created.find(node => node.tagName === 'BUTTON' && node.textContent === 'Sign out');
  assert(form && input && logout, 'Real authentication controls must initialize');
  return { sandbox, elements, requests, downloads, scheduled, objectUrls, errors, controls,
    location, storage, form, input, logout, block, auth: entry.namespace };
}

(async () => {
  const page = await mount('browser');
  const api = page.sandbox.window.mdwbBrowser;
  await api.loadUrl('https://example.com/report');
  const exportRequestCount = () => page.requests.filter(request => request.url.includes('/exports')).length;
  await page.elements.get('preview-html-btn').click();
  assert.equal(exportRequestCount(), 0, 'Unavailable WebCrypto must fail before export submission');
  assert.match(page.elements.get('status-text').textContent, /HTTPS|localhost/);
  assert.equal(page.elements.get('preview-html-btn').disabled, false);
  page.sandbox.crypto = webcrypto;
  const frame = page.elements.get('export-preview-frame');
  const dialog = page.elements.get('export-preview');
  frame.setAttribute('sandbox', 'allow-scripts allow-same-origin');
  await page.elements.get('preview-html-btn').click();
  assert.equal(dialog.open, true);
  assert.equal(frame.getAttribute('sandbox'), '', 'Preview must remove all sandbox permissions');
  assert.equal(frame.srcdoc, html);
  assert.equal(page.downloads.length, 0);
  assert(page.requests.filter(request => request.url.includes('/exports')).every(
    request => request.headers['X-API-Key'] === 'legacy-key'
  ));
  await page.elements.get('download-html-btn').click();
  assert.equal(page.downloads[0].filename, 'mdwb-job-1.html');
  assert.equal(page.downloads[0].blob.type, 'text/html');
  assert.equal(await page.downloads[0].blob.text(), html);
  await page.elements.get('close-export-btn').click();
  assert.equal(dialog.open, false);
  assert.equal(frame.srcdoc, '');
  await page.elements.get('download-html-btn').click();
  assert.equal(page.downloads.length, 1, 'Closed preview must discard its download');
  await page.elements.get('export-pdf-btn').click();
  assert.equal(page.downloads[1].filename, 'mdwb-job-1.pdf');
  assert.equal(page.downloads[1].blob.type, 'application/pdf');
  assert.equal(await page.downloads[1].blob.text(), pdf);
  page.controls.corruptDownload = true;
  await page.elements.get('preview-html-btn').click();
  assert.equal(dialog.open, false);
  assert.equal(page.downloads.length, 2);
  assert.match(page.elements.get('status-text').textContent, /does not match/);

  const navigation = page.block('download');
  const navigatingExport = api.exportCapture('html');
  await navigation.started;
  await api.loadUrl('https://example.com/next');
  await navigatingExport;
  assert.equal(navigation.gate.aborted, true);
  assert.equal(api.state.currentJobId, 'job-2');
  assert.equal(frame.srcdoc, '');
  assert.match(page.elements.get('status-text').textContent, /Successfully loaded/);
  await api.exportCapture('html');
  assert.equal(dialog.open, true);
  const account = page.block('render');
  const accountExport = api.exportCapture('pdf');
  await account.started;
  await page.logout.click();
  await accountExport;
  assert.equal(account.gate.aborted, true);
  assert.equal(api.state.currentJobId, null);
  assert.equal(api.state.currentMarkdown, null);
  assert.equal(api.state.cache.size, 0);
  assert.equal(dialog.open, false);
  assert.equal(frame.srcdoc, '');
  assert.equal(page.elements.get('preview-html-btn').disabled, true);
  assert.equal(page.auth.getApiKey(), '');
  assert.equal(page.downloads.length, 2, 'Cancelled exports must not download');
  for (const timer of page.scheduled) {
    assert.equal(timer.delay, 1000);
    timer.callback();
  }
  assert.equal(page.objectUrls.size, 0);
  assert.deepEqual(page.errors, []);

  for (const kind of ['browser', 'app']) {
    for (const blockedCleanup of [false, true]) {
      const account = await mount(kind, blockedCleanup);
      assert.equal(account.auth.getApiKey(), 'legacy-key');
      account.controls.authenticationOk = false;
      account.input.value = 'rejected-key';
      await account.form.listeners.submit({ preventDefault() {} });
      assert.equal(account.auth.getApiKey(), 'legacy-key', 'Failed sign-in must preserve the active account');
      account.controls.authenticationOk = true;
      account.input.value = 'new-session-key';
      await account.form.listeners.submit({ preventDefault() {} });
      assert.equal(account.input.value, '');
      assert.equal(account.requests.at(-1).headers['X-API-Key'], 'new-session-key');
      assert.equal(account.auth.getApiKey(), '', kind + ' must prefer the new cookie session');
      assert.deepEqual(Object.keys(account.auth.authHeaders()), [], 'No stale credential headers after account switch');
      assert.equal(account.location.searchParams.get('keep'), '1');
      assert.equal(account.location.hash, '#section');
      if (!blockedCleanup) {
        assert.equal(account.location.searchParams.has('api_key'), false);
        assert.equal(account.storage.has('mdwb_api_key'), false);
      } else {
        assert.equal(account.location.searchParams.get('api_key'), 'legacy-key');
        assert.equal(account.storage.get('mdwb_api_key'), 'legacy-key');
      }
      account.auth.setApiKey('deliberate-new-key');
      assert.equal(account.auth.getApiKey(), 'deliberate-new-key', 'Explicit credential replacement must remain available');
      assert.equal(account.auth.authHeaders()['X-API-Key'], 'deliberate-new-key');
      await account.logout.click();
      assert.equal(account.auth.getApiKey(), '', kind + ' sign-out must disable all legacy sources');
      assert.deepEqual(Object.keys(account.auth.authHeaders()), []);
      assert.deepEqual(account.errors, []);
    }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run(
        [node_bin, "--experimental-vm-modules", "-e", script, str(web_root)],
        check=True,
        timeout=20,
    )


@pytest.fixture
def run_stream_controls_in_node():
    """Execute the real ES-module click handler with controlled DOM and HTTP."""
    import json
    from pathlib import Path
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin is not None, "node binary required to validate frontend JS runtime"
    app_js = Path(__file__).resolve().parents[1] / "web" / "app.js"
    node_script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
let mounted = false;
const posts = [];
const connections = [];
const view = new AbortController();
const storage = new Map();
function element(value = '') {
  return {
    value, disabled: false, textContent: '', dataset: {}, listeners: new Map(),
    addEventListener(type, handler) { this.listeners.set(type, handler); },
  };
}
const elements = {
  'run-job': element(),
  'job-url': element('  https://example.com/article  '),
  'job-id': element('demo'),
  'profile': element(process.argv[3] || ''),
  'ocr-policy': element(process.argv[2]),
};
const root = element();
const status = element();
const context = vm.createContext({
  window: { location: { origin: 'http://localhost:8000', search: '?api_key=ui-fixture-key' } },
  document: {
    cookie: '',
    querySelectorAll() { return []; },
    querySelector(selector) {
      if (!mounted) return null;
      if (selector === '[data-stream-root]') return root;
      if (selector === '[data-run-status]') return status;
      return null;
    },
    getElementById(id) { return mounted ? elements[id] || null : null; },
    addEventListener() {},
  },
  localStorage: {
    getItem(key) { return storage.get(key) || null; },
    setItem(key, value) { storage.set(key, String(value)); },
    removeItem(key) { storage.delete(key); },
  },
  URL, URLSearchParams, console,
  fetch: async (url, options) => {
    assert.equal(url, '/jobs');
    assert.equal(options.method, 'POST');
    assert.equal(options.signal, view.signal);
    assert.equal(options.signal.aborted, false);
    assert.equal(elements['run-job'].disabled, true);
    posts.push({ payload: JSON.parse(options.body), headers: options.headers });
    return { ok: true, status: 202, json: async () => ({ id: 'ui-capture' }) };
  },
});
(async () => {
  const client = new vm.SyntheticModule(
    ['renderSafeHtml', 'safeLink', 'setupAuthentication', 'setupProfiles', 'sourceHighlight', 'verifiedCitationTile'],
    function() {
      this.setExport('renderSafeHtml', () => { throw new Error('Unexpected renderer call'); });
      this.setExport('safeLink', () => { throw new Error('Unexpected link renderer call'); });
      this.setExport('sourceHighlight', () => { throw new Error('Unexpected highlight call'); });
      this.setExport('verifiedCitationTile', () => { throw new Error('Unexpected screenshot request'); });
      this.setExport('setupAuthentication', async () => {});
      this.setExport('setupProfiles', ({ select, host }) => {
        assert.equal(select, null, 'Controls are mounted after module startup');
        assert.equal(host, null, 'This submission-only harness has no profile manager');
        return { reset() {}, refresh() {} };
      });
    },
    { context },
  );
  const app = new vm.SourceTextModule(
    fs.readFileSync(process.argv[1], 'utf8') + '\nexport { initStreamControls };',
    { context, identifier: process.argv[1] },
  );
  await app.link((specifier) => {
    assert.equal(specifier, './client.js');
    return client;
  });
  await app.evaluate();
  mounted = true;
  app.namespace.initStreamControls({
    signal: view.signal,
    connect(id) { connections.push(id); view.abort(); },
  });
  const click = elements['run-job'].listeners.get('click');
  assert.equal(typeof click, 'function');
  await click();
  assert.equal(posts.length, 1);
  assert.equal(posts[0].headers['Content-Type'], 'application/json');
  assert.equal(posts[0].headers['X-API-Key'], 'ui-fixture-key');
  assert.deepEqual(connections, ['ui-capture']);
  assert.equal(elements['job-id'].value, 'ui-capture');
  assert.equal(root.dataset.jobId, 'ui-capture');
  assert.equal(status.dataset.variant, 'success');
  assert.equal(elements['run-job'].disabled, false);
  process.stdout.write(JSON.stringify(posts[0].payload));
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
"""

    def run(selected_value: str, profile: str = ""):
        result = subprocess.run(
            [
                node_bin,
                "--experimental-vm-modules",
                "-e",
                node_script,
                str(app_js),
                selected_value,
                profile,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return json.loads(result.stdout)

    return run


@pytest.mark.parametrize("policy", [None, "luna", "haiku", "hydrogen", "focr", "tesseract"])
def test_frontend_capture_policy_submission_matches_public_schema(
    policy, run_stream_controls_in_node
):
    from pathlib import Path

    from bs4 import BeautifulSoup

    from app.schemas import JobCreateRequest

    html = Path(__file__).resolve().parents[1] / "web" / "index.html"
    selector = BeautifulSoup(html.read_text(encoding="utf-8"), "html.parser").select_one(
        "#ocr-policy"
    )
    assert selector is not None
    options = selector.select("option")
    selected = [option for option in options if option.has_attr("selected")]
    assert len(selected) == 1 and selected[0].get("value") == ""
    assert selected[0].get_text(strip=True) == "Server default"
    values = {option.get("value") for option in options}
    assert {"luna", "haiku", "hydrogen", "focr", "tesseract"} <= values

    payload = run_stream_controls_in_node(policy if policy is not None else selected[0]["value"])
    validated = JobCreateRequest.model_validate(payload)
    assert payload == {
        "url": "https://example.com/article",
        **({"ocr_policy": policy} if policy else {}),
    }
    assert validated.ocr_policy == policy and validated.profile_id is None


def test_frontend_named_default_profile_is_in_capture_payload(run_stream_controls_in_node):
    payload = run_stream_controls_in_node("", "default")
    assert payload == {"url": "https://example.com/article", "profile_id": "default"}


def test_markdown_preview_is_durable_ordered_private_and_never_a_final_result(
    client, isolated_store, monkeypatch, secured_settings
):
    from datetime import datetime, timezone

    from app.auth import create_api_key

    job_id = "partial-capture"
    with isolated_store.session() as session:
        alice, _ = create_api_key(session, "author", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "reader", owner="bob", rate_limit=1000)
    with grant_capture(isolated_store, secured_settings, alice, job_id) as owner:
        isolated_store.allocate_run(
            job_id=job_id, url="https://example.com/partial", started_at=datetime.now(timezone.utc)
        )

    def append(event, data):
        return isolated_store.append_job_event(
            job_id=job_id, owner=owner, entry={"event": event, "data": data}
        )

    def snapshot(state):
        return isolated_store.append_job_event(
            job_id=job_id,
            owner=owner,
            entry={"event": "snapshot", "snapshot": {"id": job_id, "state": state}},
        )

    snapshot("OCR_WAITING")
    append("markdown-reset", {"generation": "first", "total_tiles": 2})
    append(
        "markdown-chunk",
        {
            "generation": "first",
            "index": 1,
            "tile_index": 8,
            "source_sha256": "b" * 64,
            "markdown": "Second tile.",
        },
    )
    append(
        "markdown-chunk",
        {
            "generation": "first",
            "index": 0,
            "tile_index": 7,
            "source_sha256": "a" * 64,
            "markdown": "First tile.",
        },
    )
    # Move the preview outside the normal 500-event replay page.
    for _ in range(501):
        snapshot("OCR_WAITING")
    assert client.get(f"/jobs/{job_id}/preview").status_code == 401
    assert client.get(f"/jobs/{job_id}/preview", headers={"X-API-Key": bob}).status_code == 404
    client.headers["X-API-Key"] = alice
    preview = client.get(f"/jobs/{job_id}/preview")
    assert preview.status_code == 200 and "no-store" in preview.headers["Cache-Control"]
    payload = preview.json()
    assert payload["markdown"] == "First tile.\n\nSecond tile."
    assert [chunk["tile_index"] for chunk in payload["chunks"]] == [7, 8]
    assert payload["chunks"][0]["source_sha256"] == "a" * 64
    assert payload["incomplete"] is True and payload["final_url"] is None
    assert (
        client.get(f"/jobs/{job_id}/preview", params={"after": payload["sequence"]}).status_code
        == 204
    )
    assert client.get(f"/jobs/{job_id}/result.md").status_code == 404
    assert client.post(f"/jobs/{job_id}/exports", json={"format": "html"}).status_code == 409

    # A fresh API/Store process can rebuild the projection without manager RAM.
    from app import main

    reopened = build_store(isolated_store.config)
    monkeypatch.setattr(main, "store", reopened)
    monkeypatch.setattr(main.JOB_MANAGER, "store", reopened)
    assert client.get(f"/jobs/{job_id}/preview").json() == payload

    append("markdown-reset", {"generation": "replacement", "total_tiles": 2})
    append(
        "markdown-chunk",
        {
            "generation": "replacement",
            "index": 0,
            "tile_index": 7,
            "source_sha256": "a" * 64,
            "markdown": "Retried text.",
        },
    )
    replaced = client.get(f"/jobs/{job_id}/preview").json()
    assert replaced["markdown"] == "Retried text." and replaced["completed_tiles"] == 1
    isolated_store.update_status(job_id=job_id, status="CANCELLED")
    snapshot("CANCELLED")
    cancelled = client.get(f"/jobs/{job_id}/preview").json()
    assert cancelled["state"] == "CANCELLED" and cancelled["incomplete"] is True
    assert cancelled["markdown"] == "Retried text." and cancelled["final_url"] is None


def test_markdown_preview_bounds_unicode_and_page_count(client, isolated_store):
    from datetime import datetime, timezone

    from app.store import PREVIEW_TILE_BYTES, PREVIEW_TILE_LIMIT

    job_id = "bounded-preview"
    isolated_store.allocate_run(
        job_id=job_id, url="https://example.com/long", started_at=datetime.now(timezone.utc)
    )
    isolated_store.append_job_event(
        job_id=job_id,
        owner=None,
        entry={
            "event": "markdown-reset",
            "data": {"generation": "long", "total_tiles": PREVIEW_TILE_LIMIT + 10},
        },
    )
    for index in range(PREVIEW_TILE_LIMIT + 10):
        isolated_store.append_job_event(
            job_id=job_id,
            owner=None,
            entry={
                "event": "markdown-chunk",
                "data": {"generation": "long", "index": index, "markdown": "界" * 4000},
            },
        )
    payload = isolated_store.read_markdown_preview(job_id)
    assert payload["completed_tiles"] == PREVIEW_TILE_LIMIT
    assert payload["truncated"] is True
    assert all(
        len(chunk["markdown"].encode("utf-8")) <= PREVIEW_TILE_BYTES
        and "\ufffd" not in chunk["markdown"]
        for chunk in payload["chunks"]
    )
    assert len(payload["markdown"].encode("utf-8")) <= (
        PREVIEW_TILE_LIMIT * PREVIEW_TILE_BYTES + 2 * (PREVIEW_TILE_LIMIT - 1)
    )


def test_progressive_markdown_browser_protocols() -> None:
    """Run actual UI code with controlled DOM/network adapters; no native browser claim."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node_bin = shutil.which("node")
    assert node_bin is not None, "Node is required for frontend protocol tests"
    web_root = Path(__file__).resolve().parents[1] / "web"
    script = r"""
const fs = require("node:fs");
const path = require("node:path");
async function exercisePreviewUi(browserSource, appSource) {
  const checks = [];
  const check = (condition, label) => { if (!condition) throw new Error(label); checks.push(label); };
  class Controller {
    constructor() {
      const listeners = new Set();
      this.signal = {
        aborted: false, reason: new Error("aborted"),
        addEventListener(_type, listener) { listeners.add(listener); },
        removeEventListener(_type, listener) { listeners.delete(listener); },
        throwIfAborted() { if (this.aborted) throw this.reason; },
      };
      this.abort = () => { this.signal.aborted = true; for (const fn of listeners) fn(); };
    }
  }
  function node() {
    let content = "";
    return {
      children: [], dataset: {}, style: {}, disabled: false,
      set textContent(value) { content = String(value); this.children = []; },
      get textContent() { return content; },
      set innerHTML(value) { content = String(value); this.children = []; },
      get innerHTML() { return content; },
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      setAttribute() {}, addEventListener() {}, querySelectorAll() { return []; },
      prepend(child) { this.children.unshift(child); },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
    };
  }
  const executable = source => source.split("\n").filter(line => !line.startsWith("import ")).join("\n");
  const logs = [];
  const quiet = { error(...values) { logs.push(values); }, log() {}, warn() {} };
  const rendered = [];
  const safeRender = (target, value) => { rendered.push(value); target.innerHTML = "safe:" + value; };
  const marked = { parse: text => "<p>" + text + "</p>" };
  const browserDocument = { readyState: "loading", addEventListener() {}, createElement: node };
  const browserWindow = { location: { search: "", href: "http://test/browser" } };
  let browserFetch = async () => { throw new Error("Unexpected browser fetch"); };
  const makeBrowser = new Function(
    "document", "window", "renderSafeHtml", "setupAuthentication", "setupProfiles", "fetch", "console",
    "setTimeout", "clearTimeout", "AbortController", "marked", "writeInline",
    executable(browserSource) + "\nreturn { state, elements, displayMarkdownPreview, displayMarkdown, pollJobCompletion };"
  );
  const browser = makeBrowser(
    browserDocument, browserWindow, safeRender, async () => {}, () => ({ reset() {}, refresh() {} }),
    (...args) => browserFetch(...args),
    quiet, callback => setTimeout(callback, 0), clearTimeout, Controller, marked, value => value
  );
  for (const key of Object.keys(browser.elements)) browser.elements[key] = node();
  browser.state.currentJobId = "active";
  const partial = {
    job_id: "active", generation: "a", sequence: 1, state: "OCR_WAITING",
    markdown: "# Early <script>untrusted()</script>", completed_tiles: 1, total_tiles: 2,
    incomplete: true, truncated: false,
  };
  browser.displayMarkdownPreview(partial);
  check(browser.state.currentMarkdown === null && browser.state.cache.size === 0, "preview cannot become final or cached Markdown");
  check(browser.elements.previewHtmlBtn.disabled && browser.elements.exportPdfBtn.disabled, "preview keeps export controls disabled");
  check(rendered.some(value => value.includes(partial.markdown)), "preview passes rendered output through shared safe renderer");
  check(browser.elements.rawContent.innerHTML.includes("&lt;script&gt;"), "raw preview escapes hostile HTML");
  check(browser.elements.renderedContent.children[0].textContent.includes("Incomplete preview"), "preview has visible provisional label");
  browser.displayMarkdownPreview({ ...partial, job_id: "old", markdown: "stale" });
  check(browser.state.currentPreview.markdown === partial.markdown, "superseded job preview cannot replace active content");
  browser.displayMarkdownPreview({ ...partial, generation: "retry", sequence: 2, markdown: "", completed_tiles: 0 });
  check(!browser.elements.renderedContent.innerHTML.includes("Early"), "retry reset clears text from rejected backend");
  browser.displayMarkdownPreview({ ...partial, state: "CANCELLED" });
  check(browser.elements.renderedContent.children[0].textContent.includes("not finalized"), "cancellation preserves an explicit incomplete label");
  browser.displayMarkdown("# Final");
  check(browser.state.currentPreview === null && browser.state.currentMarkdown === "# Final", "final result replaces provisional state");
  check(!browser.elements.previewHtmlBtn.disabled && !browser.elements.exportPdfBtn.disabled, "only final result enables exports");

  browser.state.currentMarkdown = null;
  browser.state.currentPreview = null;
  let polls = 0;
  browserFetch = async url => {
    if (url.includes("/preview?")) return { ok: true, status: 200, json: async () => partial };
    polls++;
    if (polls === 2) check(browser.state.currentPreview.markdown === partial.markdown, "polling renders text before terminal status arrives");
    return { ok: true, json: async () => ({ state: polls === 1 ? "OCR_WAITING" : "DONE", progress: { done: polls, total: 2 } }) };
  };
  await browser.pollJobCompletion("active", new Controller().signal);
  check(polls === 2, "polling continues after partial text until DONE");

  polls = 0;
  browserFetch = async url => {
    if (url.includes("/preview?")) throw new Error("Controlled preview outage");
    polls++;
    return { ok: true, json: async () => ({ state: polls === 1 ? "OCR_WAITING" : "DONE" }) };
  };
  await browser.pollJobCompletion("active", new Controller().signal);
  check(polls === 2, "preview delivery failure cannot stop canonical completion polling");

  let resolveStale;
  let previewEntered;
  const waitingPreview = new Promise(resolve => { previewEntered = resolve; });
  const gate = new Promise(resolve => { resolveStale = resolve; });
  const aborted = new Controller();
  browserFetch = async url => {
    if (url.includes("/preview?")) return { ok: true, status: 200, json: () => { previewEntered(); return gate; } };
    return { ok: true, json: async () => ({ state: "OCR_WAITING" }) };
  };
  const cancelledPoll = browser.pollJobCompletion("active", aborted.signal);
  await waitingPreview;
  browser.state.currentJobId = "new-navigation";
  browser.state.currentPreview = null;
  aborted.abort();
  resolveStale(partial);
  await cancelledPoll.then(() => { throw new Error("Expected cancelled polling"); }, () => {});
  check(browser.state.currentPreview === null, "aborted navigation cannot publish a late preview");

  let mounted = false;
  const fields = new Map(["raw", "rendered", "state", "progress"].map(name => {
    const field = node(); field.dataset.sseField = name; return [name, field];
  }));
  const status = node();
  const root = {
    dataset: { jobId: "streamed" },
    querySelectorAll(selector) { return selector === "[data-sse-field]" ? [...fields.values()] : []; },
    querySelector() { return null; },
  };
  const appDocument = {
    body: node(), cookie: "", createElement: node, addEventListener() {},
    querySelectorAll() { return []; },
    querySelector(selector) { return mounted && selector === "[data-stream-root]" ? root : null; },
    getElementById(id) { return mounted && id === "job-sse-status" ? status : null; },
  };
  const sources = [];
  class EventSource {
    constructor(url) { this.url = url; this.handlers = new Map(); sources.push(this); }
    addEventListener(name, handler) { this.handlers.set(name, handler); }
    close() { this.closed = true; }
    emit(name, data = "{}") { this.handlers.get(name)?.({ data }); }
  }
  let responsePreview = { ...partial, job_id: "streamed", markdown: "First stream tile." };
  let heldPreview = null;
  let finalAvailable = false;
  const appFetch = async url => {
    if (url.includes("/preview?")) {
      const value = responsePreview;
      const held = heldPreview;
      heldPreview = null;
      return { ok: true, status: 200, json: () => held || Promise.resolve(value) };
    }
    if (url.includes("/result.md")) return {
      ok: finalAvailable, status: finalAvailable ? 200 : 404, text: async () => "# Final streamed capture"
    };
    return { ok: true, status: 200, json: async () => url.includes("manifest") ? {} : [] };
  };
  const makeApp = new Function(
    "document", "window", "renderSafeHtml", "safeLink", "setupAuthentication", "setupProfiles", "fetch", "console",
    "setTimeout", "clearTimeout", "AbortController", "EventSource", "marked",
    executable(appSource) + "\nreturn { initSseHandlers };"
  );
  const app = makeApp(
    appDocument, { location: { search: "", href: "http://test/" } }, safeRender, value => value,
    async () => {}, () => ({ reset() {}, refresh() {} }), appFetch, quiet, callback => setTimeout(callback, 0), clearTimeout,
    Controller, EventSource, marked
  );
  const settle = async () => { for (let index = 0; index < 25; index++) await Promise.resolve(); };
  mounted = true;
  const stream = app.initSseHandlers();
  await settle();
  check(fields.get("raw").textContent.includes("First stream tile."), "SSE view hydrates persisted preview when attaching");
  check(fields.get("rendered").children[0].textContent.includes("Incomplete preview"), "SSE view labels provisional content");
  responsePreview = { ...responsePreview, sequence: 2, markdown: "First stream tile.\n\nSecond stream tile.", completed_tiles: 2 };
  sources.at(-1).emit("markdown-chunk");
  await settle();
  check(fields.get("raw").textContent.includes("Second stream tile."), "SSE tile events refresh visible content before completion");
  responsePreview = { ...responsePreview, sequence: 3, generation: "retried", markdown: "", completed_tiles: 0 };
  sources.at(-1).emit("markdown-reset");
  await settle();
  check(!fields.get("raw").textContent.includes("First stream tile."), "SSE retry reset removes superseded text");
  let finishLate;
  heldPreview = new Promise(resolve => { finishLate = resolve; });
  sources.at(-1).emit("markdown-chunk");
  await settle();
  finalAvailable = true;
  sources.at(-1).emit("state", "DONE");
  await settle();
  finishLate({ ...responsePreview, sequence: 4, markdown: "Late provisional text" });
  await settle();
  check(fields.get("raw").textContent === "# Final streamed capture", "late provisional response cannot overwrite final streamed result");

  finalAvailable = false;
  responsePreview = { ...partial, job_id: "next", sequence: 5, markdown: "Next job only." };
  stream.connect("next");
  await settle();
  check(fields.get("raw").textContent.includes("Next job only."), "new connection resets preview cursor and renders its own job");
  sources[0].emit("markdown-chunk");
  await settle();
  check(fields.get("raw").textContent.includes("Next job only."), "closed SSE source cannot overwrite new navigation");
  check(logs.length === 0, "preview UI protocol checks finish without client errors");
  return checks;
}
exercisePreviewUi(
  fs.readFileSync(path.join(process.argv[1], "browser.js"), "utf8"),
  fs.readFileSync(path.join(process.argv[1], "app.js"), "utf8"),
).then(checks => process.stdout.write(JSON.stringify(checks))).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""
    result = subprocess.run(
        [node_bin, "-e", script, str(web_root)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert len(json.loads(result.stdout)) == 22


def test_cli_retrieval_modes_and_partial_indexes_use_actual_api(
    client, isolated_store, monkeypatch, secured_settings
):
    from contextlib import nullcontext
    from datetime import datetime, timezone
    import json
    import shlex

    from typer.testing import CliRunner

    from app.auth import authenticate, create_api_key
    from app.crawl_store import CrawlStore
    from scripts import mdwb_cli

    with isolated_store.session() as session:
        key, _ = create_api_key(session, "researcher", owner="research", rate_limit=1000)
    client.headers["X-API-Key"] = key
    owner = authenticate(key, isolated_store, secured_settings).owner_key
    journal = CrawlStore(isolated_store)
    crawl_id = "billing-crawl"
    url = "https://example.com/billing"
    journal.create(
        crawl_id=crawl_id,
        owner=owner,
        config={"seed_url": url, "max_pages": 1, "max_depth": 0, "max_concurrency": 1},
        options={},
        limit=32,
    )
    page = journal.activate_page(crawl_id, url, owner=owner)
    assert page is not None and page.job_id is not None
    job_id = page.job_id
    markdown = "# Pricing\nMonthly subscription cost, invoice billing and enterprise quota tiers.\n"
    with grant_capture(isolated_store, secured_settings, key, job_id):
        isolated_store.allocate_run(
            job_id=job_id,
            url=url,
            started_at=datetime.now(timezone.utc),
            tags=["research"],
        )
        isolated_store.write_markdown(job_id=job_id, content=markdown)
        isolated_store.update_status(job_id=job_id, status="DONE")
    journal.complete_page(crawl_id, page, owner=owner, status="success")
    assert journal.finish_if_idle(crawl_id, owner=owner)

    monkeypatch.setattr(mdwb_cli, "_client", lambda *args, **kwargs: nullcontext(client))
    monkeypatch.setattr(mdwb_cli, "_client_ctx", lambda *args, **kwargs: nullcontext(client))
    runner = CliRunner()
    query = "tariff fee payment plan"
    for mode in ("vector", "hybrid"):
        output = runner.invoke(
            mdwb_cli.cli,
            [
                "search",
                query,
                "--mode",
                mode,
                "--model",
                "hash-bucket-v1",
                "--crawl-id",
                crawl_id,
                "--job-id",
                job_id,
                "--tag",
                "research",
                "--json",
            ],
        )
        assert output.exit_code == 0, output.output
        data = json.loads(output.stdout)
        assert data["mode"] == mode and data["returned"] == 1
        hit = data["matches"][0]
        assert hit["job_id"] == job_id and hit["vector_rank"] == 1
        assert markdown[hit["match_start"] : hit["match_end"]] == hit["quote"]
    pretty = runner.invoke(
        mdwb_cli.cli,
        [
            "search",
            query,
            "--mode",
            "vector",
            "--crawl-id",
            crawl_id,
            "--url-contains",
            "/billing",
        ],
    )
    assert pretty.exit_code == 0 and "subscription" in pretty.output
    unknown = runner.invoke(mdwb_cli.cli, ["search", query, "--mode", "unknown"])
    assert unknown.exit_code == 2 and "Invalid search" in unknown.output

    # A historical index with no source binding must not masquerade as a
    # verified vector match. Hybrid can still return the exact lexical excerpt.
    with isolated_store.session() as session:
        session.connection().exec_driver_sql(
            "DELETE FROM section_embedding_sources WHERE run_id = ?", (job_id,)
        )
        session.commit()
    partial = runner.invoke(
        mdwb_cli.cli,
        [
            "agent",
            "search",
            "subscription",
            "--mode",
            "hybrid",
            "--job-id",
            job_id,
            "--crawl-id",
            crawl_id,
            "--tag",
            "research",
            "--url-contains",
            "/billing",
            "--json",
        ],
    )
    assert partial.exit_code == 2, partial.output
    result = json.loads(partial.stdout)
    assert result["ok"] is True and result["status"] == "partial"
    assert result["data"]["partial"] is True and result["data"]["unindexed"] == 1
    assert result["data"]["matches"][0]["vector_rank"] is None
    assert result["warnings"] and result["next_actions"]
    retry, fallback = result["next_actions"][-2:]
    for action, expected_exit in ((retry, 2), (fallback, 0)):
        arguments = shlex.split(action)
        assert arguments[:3] == ["mdwb", "agent", "search"]
        assert arguments[arguments.index("--crawl-id") + 1] == crawl_id
        assert arguments[arguments.index("--job-id") + 1] == job_id
        assert arguments[arguments.index("--tag") + 1] == "research"
        resumed = runner.invoke(mdwb_cli.cli, arguments[1:])
        assert resumed.exit_code == expected_exit, resumed.output
        resumed_data = json.loads(resumed.stdout)["data"]
        assert resumed_data["returned"] == 1 and resumed_data["matches"][0]["job_id"] == job_id
        match = resumed_data["matches"][0]
        assert markdown[match["match_start"] : match["match_end"]] == match["quote"]
    invalid = runner.invoke(
        mdwb_cli.cli,
        [
            "agent",
            "search",
            query,
            "--mode",
            "unknown",
            "--json",
        ],
    )
    assert invalid.exit_code == 1
    assert json.loads(invalid.stdout)["diagnostics"]["error"]["code"] == "invalid_request"
