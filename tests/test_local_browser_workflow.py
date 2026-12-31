"""Full local screenshot, inference, navigation and grounded retrieval on a real browser."""

from dataclasses import replace
import os
import shutil

import httpx
import pytest

from app import capture, jobs, main
from app.store import StorageConfig, Store
from tests.test_pdf_capture import _done


@pytest.mark.skipif(
    not shutil.which("tesseract") or not os.environ.get("CFT_EXECUTABLE"),
    reason="Needs Tesseract with English data and a configured Chrome executable",
)
async def test_html_to_retrievable_cited_markdown(
    tmp_path,
    monkeypatch,
    capture_fixture_url,
    operator_network_settings,
):
    source = capture_fixture_url(b"""<!doctype html><html lang="en"><title>Inventory</title>
    <style>body{font:36px sans-serif;margin:40px}h1{font:48px sans-serif}h2{font:44px sans-serif}
    #upper{height:820px}a{color:black}p{margin:30px 0}</style>
    <main><section id="upper"><h1>Inventory report</h1>
    <p>Warehouse 7319</p><a href="/supplier">Supplier records</a></section>
    <section><h2>Parts received</h2><p>Shipment 4826</p></section></main></html>""")
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=store)
    base = operator_network_settings
    settings = replace(
        base,
        storage=replace(base.storage, db_path=store.db_path, cache_root=tmp_path / "cache"),
        browser=replace(base.browser, viewport_overlap_px=120, tile_overlap_px=80),
        ocr=replace(
            base.ocr,
            backend="auto",
            tesseract_executable="tesseract",
            tesseract_language="eng",
        ),
    )
    monkeypatch.setenv("REQUIRE_API_KEY", "false")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(capture, "get_settings", lambda: settings)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            job = await client.post(
                "/jobs",
                json={
                    "url": source,
                    "ocr_policy": "tesseract",
                    "viewport_width": 960,
                    "viewport_height": 680,
                    "device_scale_factor": 1,
                    "long_side_px": 960,
                },
            )
            assert job.is_success, job.text
            job_id = job.json()["id"]
            await _done(client, job_id)
            prefix = f"/jobs/{job_id}"
            manifest = store.read_manifest(job_id)
            assert manifest["backend_id"] == "tesseract" and manifest["tiles_total"] >= 2
            text = store.read_markdown(job_id)
            assert "7319" in text and "4826" in text, text
            assert "# Inventory report" in text and "## Parts received" in text, text
            sections = await client.get(prefix + "/sections")
            assert sections.is_success and "Parts received" in sections.text
            links = (await client.get(prefix + "/navigation")).json()["links"]
            assert any(
                link["target_url"] == source.replace("/fixture", "/supplier") for link in links
            )
            result = await client.post("/jobs/search", json={"query": "4826", "state": "DONE"})
            assert result.is_success, result.text
            match = result.json()["matches"][0]
            assert match["job_id"] == job_id and "4826" in match["quote"]
            assert text[match["match_start"] : match["match_end"]] == match["quote"]
            citation = await client.post(
                prefix + "/cite",
                json={
                    "span": match["quote"],
                    "start_char": match["match_start"],
                    "markdown_sha256": match["markdown_sha256"],
                },
            )
            assert citation.is_success, citation.text
            assert citation.json()["tile_index"] > 0
    finally:
        await manager.shutdown()
        await store.aclose()
