"""Exercise local OCR, persisted recovery, and real page evidence through the public API."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from io import BytesIO
import shutil

import httpx
from PIL import Image, ImageDraw, ImageFont
import pytest

from app import capture, jobs, main, tesseract
from app.ocr_client import (
    OCRCheckpointError,
    OCRRequest,
    healthcheck_ocr_backend,
    probe_ocr_backend,
    resolve_ocr_backend,
    submit_tiles,
)
from app.ocr_policy import settings_for_policy
from app.settings import get_settings
from app.store import StorageConfig, Store
from tests.test_ocr_client import _MemoryOCRCheckpoints
from tests.test_pdf_capture import _done


@pytest.fixture
def local(tmp_path):
    settings = get_settings()
    base = replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(
            settings.ocr, backend="auto", remote_provider="openai", max_concurrency=4,
            tesseract_executable="tesseract", tesseract_language="eng",
        ),
    )
    return settings_for_policy(base, "Tesseract")


async def test_explicit_policy_cannot_route_pixels_to_network(local, monkeypatch):
    assert local.ocr.max_concurrency == 2 and local.ocr.model == "tesseract:eng"
    assert not local.ocr.remote_provider and not local.ocr.local_autostart
    assert resolve_ocr_backend(local).fallback_chain == ("tesseract",)
    for name in ("luna", "focr", "olmocr-2-7b-1025"):
        with pytest.raises(ValueError, match="local tesseract captures only"):
            settings_for_policy(local, name)
    with pytest.raises(ValueError, match="language"):
        replace(local.ocr, tesseract_language="../eng").for_tesseract()
    missing = replace(local, ocr=replace(local.ocr, tesseract_executable="uninstalled-mdwb-ocr"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: pytest.fail("opened an HTTP client"))
    probe = await probe_ocr_backend(settings=missing)
    assert not probe.capabilities["supports_submit"]
    health = await healthcheck_ocr_backend(settings=missing)
    assert not health.healthy and health.reason_code == "tesseract-unavailable"
    with pytest.raises(tesseract.TesseractError):
        await submit_tiles(settings=missing, requests=[OCRRequest("first", b"private")])
    empty = await submit_tiles(settings=missing, requests=[])
    assert empty.markdown_chunks == [] and empty.backend.backend_id == "tesseract"


async def test_resume_binds_pixels_and_installed_engine_without_billing(local, monkeypatch):
    checkpoint = _MemoryOCRCheckpoints()
    fingerprint = "1" * 64
    calls = []
    progress = []
    previews = []

    async def probe(**kwargs):
        return "5.5.0", fingerprint

    async def recognize(pixels, **kwargs):
        calls.append(pixels)
        if len(calls) == 2:
            raise tesseract.TesseractError("interrupted")
        text = pixels.decode()
        return tesseract.TesseractResult(text, {
            "schema": "mdwb.ocr-layout.v1", "width": 100, "height": 80,
            "lines": [{"text": text, "left": 3, "top": 12, "width": 65, "height": 20}] if text else [],
        })

    monkeypatch.setattr(tesseract, "probe_identity", probe)
    monkeypatch.setattr(tesseract, "recognize_tile", recognize)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: pytest.fail("opened an HTTP client"))
    single = replace(local, ocr=replace(local.ocr, max_concurrency=1))
    requests = [OCRRequest("a", b"First"), OCRRequest("b", b"")]

    async def run():
        return await submit_tiles(
            requests=requests, settings=single, checkpoint_store=checkpoint,
            on_progress=lambda done, total, row: progress.append((done, total, row["reused"])),
            on_preview=lambda event, row: previews.append((event, row.get("markdown"))),
        )

    with pytest.raises(tesseract.TesseractError, match="interrupted"):
        await run()
    assert len(checkpoint.rows) == 1
    result = await run()
    assert result.reused_tiles == 1 and result.markdown_chunks == ["First", ""]
    assert calls == [b"First", b"", b""]
    assert result.quota.used is None and result.failover_events == []
    assert result.served_model == "tesseract:eng" and result.prompt_template == "tesseract-tsv"
    assert result.ocr_layouts[0]["lines"][0]["top"] == 12
    assert progress == [(1, 2, False), (1, 2, True), (2, 2, False)]
    assert previews[-3:] == [("markdown-reset", None), ("markdown-chunk", "First"), ("markdown-chunk", "")]
    assert (await run()).reused_tiles == 2 and len(calls) == 3
    requests[1] = OCRRequest("b", b"Second")
    assert (await run()).reused_tiles == 1 and calls[-1] == b"Second"
    fingerprint = "2" * 64
    assert (await run()).reused_tiles == 0 and len(calls) == 6
    for row in checkpoint.rows.values():
        row["telemetry"]["status_code"] = 200
    with pytest.raises(OCRCheckpointError):
        await run()


async def test_pool_is_bounded_and_results_follow_input_order(local, monkeypatch):
    active = high_water = 0
    started = asyncio.Barrier(2)
    second_done = asyncio.Event()

    async def probe(**kwargs):
        return "5.5.0", "a" * 64

    async def recognize(pixels, **kwargs):
        nonlocal active, high_water
        active += 1
        high_water = max(active, high_water)
        if pixels in (b"0", b"1"):
            await asyncio.wait_for(started.wait(), timeout=3)
        if pixels == b"0":
            await asyncio.wait_for(second_done.wait(), timeout=3)
        else:
            second_done.set()
        active -= 1
        text = pixels.decode()
        return tesseract.TesseractResult(text, {
            "schema": "mdwb.ocr-layout.v1", "width": 100, "height": 80,
            "lines": [{"text": text, "left": 3, "top": 12, "width": 65, "height": 20}],
        })

    monkeypatch.setattr(tesseract, "probe_identity", probe)
    monkeypatch.setattr(tesseract, "recognize_tile", recognize)
    texts = [str(index) for index in range(12)]
    result = await submit_tiles(settings=local, requests=[OCRRequest(t, t.encode()) for t in texts])
    assert high_water == 2 and result.markdown_chunks == texts


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Optional local Tesseract unavailable")
async def test_real_scanned_pdf_citation_and_frozen_reprocess(local, tmp_path, monkeypatch):
    pages = []
    for label in ("INVOICE 7319", "INVOICE 4826"):
        page = Image.new("RGB", (960, 640), "white")
        ImageDraw.Draw(page).text((85, 85), label, fill="black", font=ImageFont.load_default(size=64))
        pages.append(page)
    pdf = BytesIO()
    pages[0].save(pdf, "PDF", save_all=True, append_images=pages[1:])
    downloads = []

    async def serve(reader, writer):
        try:
            downloads.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n\r\n" + pdf.getvalue())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    settings = replace(
        local, REQUIRE_API_KEY=False, NETWORK_TRUST_LOCAL_OPERATOR=True,
        NETWORK_PRIVATE_CIDRS=("127.0.0.1/32",),
    )
    health = await healthcheck_ocr_backend(settings=settings)
    assert health.healthy and health.local_service is not None
    assert health.local_service["model_inference_verified"]
    store = Store(StorageConfig(tmp_path / "cache", settings.storage.db_path))
    manager = jobs.JobManager(store=store)
    monkeypatch.setenv("REQUIRE_API_KEY", "false")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(capture, "get_settings", lambda: settings)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                body = {"url": f"http://127.0.0.1:{port}/scans.pdf", "capture_mode": "pdf", "long_side_px": 960}
                response = await client.post("/jobs", json=body)
                assert response.is_success, response.text
                first = response.json()["id"]
                await _done(client, first)
            await manager.wait_for_job_cleanup(first)
            manifest = store.read_manifest(first)
            assert manifest["backend_id"] == manifest["selected_ocr_policy"] == "tesseract"
            assert manifest["fallback_chain"] == ["tesseract"]
            assert manifest["ocr_local_service"]["recognizer_sha256"] == health.local_service["recognizer_sha256"]
            assert jobs.request_from_manifest(manifest).ocr_policy == "tesseract"
            first_text = store.read_markdown(first)
            assert first_text.index("7319") < first_text.index("4826")
            cite = await client.post(f"/jobs/{first}/cite", json={"span": "4826"})
            assert cite.is_success and cite.json()["page_number"] == 2, cite.text
            evidence = cite.json()
            assert evidence["support"] == "ocr_line"
            assert 80 <= evidence["y0_px"] < evidence["y1_px"] < 165
            assert "artifact/ocr_layout.json" in manifest["artifact_sha256"]
            layout_path = store.resolve_artifact(first, "artifact/ocr_layout.json")
            saved_layout = layout_path.read_bytes()
            layout_path.write_bytes(b"[]")
            changed = await client.post(f"/jobs/{first}/cite", json={"span": "4826"})
            assert changed.status_code == 409 and changed.json()["detail"]["code"] == "source_mismatch"
            layout_path.write_bytes(saved_layout)
            child = await client.post(f"/jobs/{first}/reprocess", json={"ocr_policy": "tesseract"})
            assert child.is_success, child.text
            second = child.json()["new_job_id"]
            await _done(client, second)
            assert "4826" in store.read_markdown(second) and len(downloads) == 1
            repeated = await client.post(f"/jobs/{second}/cite", json={"span": "4826"})
            assert repeated.is_success and repeated.json()["support"] == "ocr_line", repeated.text
            assert (repeated.json()["y0_px"], repeated.json()["y1_px"]) == (evidence["y0_px"], evidence["y1_px"])

            # The same engine files read a page the same way, so its capture is reused.
            again = (await client.post("/jobs", json=body)).json()
            assert again["cache_hit"] and again["cache_source_job_id"] == first and len(downloads) == 1
            cached = await client.post(f"/jobs/{again['id']}/cite", json={"span": "4826"})
            assert cached.is_success and cached.json()["support"] == "ocr_line", cached.text

            async def updated(**kwargs):
                version, digest = await installed(**kwargs)
                return version, digest[::-1]

            async def missing(**kwargs):
                raise tesseract.TesseractError("uninstalled")

            installed = tesseract.probe_identity
            for probe, reused in ((installed, True), (updated, False), (missing, False)):
                with monkeypatch.context() as engine:
                    engine.setattr(tesseract, "probe_identity", probe)
                    found = await manager._reusable_capture(
                        cache_key=manifest["cache_key"], owner=None, ocr=settings.ocr
                    )
                    assert (found is not None) == reused
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Optional local Tesseract unavailable")
async def test_real_web_page_gives_agents_its_tasks_table_and_section_links(local, tmp_path, monkeypatch):
    article = """<!doctype html><title>Harbour</title><style>body { font: 24px/1.5 sans-serif; margin: 40px }
      td, th { border: 1px solid; padding: 10px 20px } nav { position: sticky; top: 0; background: white }</style>
      <nav><ul><li>Departures</li></ul></nav><h1>Harbour guide</h1><p>Read the notes before you board.</p>
      <h2>Open tasks</h2><ul><li>Renew the pier lease</li><li>Order red paint</li></ul>
      <h2>Fares</h2><table><tr><th>Ticket</th><th>Weekday</th><th>Sunday</th></tr>
      <tr><td>Adult</td><td>13 dollars</td><td>13 dollars</td></tr></table>
      <p>See the <a href="/groups">group prices</a> and the <a href="#top">top</a>.</p>
      <p>Boats call <code>open_gate()</code> first and wait.</p>
      <h2>Safety</h2><div>The <a href="/crew">boat crew</a> hands out life jackets.</div>
      <pre style="font-size: 26px">if fog &gt; 3:\n    stay_ashore()</pre>
      <div style="height: 1500px"></div><p>Thank you for reading.</p>"""

    async def serve(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            body = article.encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                         b"Connection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    settings = replace(
        local, REQUIRE_API_KEY=False, NETWORK_TRUST_LOCAL_OPERATOR=True,
        NETWORK_PRIVATE_CIDRS=("127.0.0.1/32",),
    )
    store = Store(StorageConfig(tmp_path / "cache", settings.storage.db_path))
    manager = jobs.JobManager(store=store)
    monkeypatch.setenv("REQUIRE_API_KEY", "false")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(capture, "get_settings", lambda: settings)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
                site = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                response = await client.post("/jobs", json={"url": f"{site}/guide", "long_side_px": 1600})
                assert response.is_success, response.text
                job = response.json()["id"]
                await _done(client, job)
            await manager.wait_for_job_cleanup(job)
            todos = (await client.get(f"/jobs/{job}/todos")).json()
            assert todos["todos"] == ["Renew the pier lease", "Order red paint"], store.read_markdown(job)
            extracted = (await client.get(f"/jobs/{job}/extract")).json()
            assert [code["content"] for code in extracted["code_blocks"]] == ["if fog > 3:\n    stay_ashore()\n"], extracted
            [table] = extracted["tables"]
            assert (table["headers"], table["rows"]) == (
                ["Ticket", "Weekday", "Sunday"], [["Adult", "13 dollars", "13 dollars"]],
            )
            # The menu stays on screen, so the second screenshot has it where the first has the article.
            article = store.read_markdown(job).partition("## Links Appendix")[0]
            assert article.count("\n- ") == 3 and "\n\nThank you for reading." in article, article
            # Readers get links and code at their words. The page gave them, so nothing claims that they were read.
            readable = (await client.get(f"/jobs/{job}/result.md?raw=true")).text
            for sentence in (
                f"See the [group prices]({site}/groups) and the [top]({site}/guide#top).",
                "Boats call `open_gate()` first and wait.",
                f"The [boat crew]({site}/crew) hands out life jackets.",
            ):
                assert sentence in readable, readable
            assert "](http" not in article and "<!-- inline: " in article
            links = (await client.get(f"/jobs/{job}/links.json")).json()
            assert {link["href"].removeprefix(site) for link in links} >= {"/groups", "/crew"}
            assert {link["source"] for link in links} == {"DOM"}, links
            for heading, links in (("Open tasks", []), ("Fares", [f"{site}/groups"]), ("Safety", [f"{site}/crew"])):
                section = (await client.get(f"/jobs/{job}/headings/{heading}")).json()
                assert section["outbound_links"] == links, section
            # What only helped to put the text together isn't part of the saved evidence.
            assert {box["source"] for box in store.read_dom_overlay(job)} >= {"h1", "li", "td", "a"}
            assert all(box["source"] != "block" for box in store.read_dom_overlay(job))
            assert not any(box.get("lines") for box in store.read_dom_overlay(job) if box["source"] in ("a", "code"))
            assert b'"words"' not in store.resolve_artifact(job, "artifact/ocr_layout.json").read_bytes()
            for span in (
                "Renew the pier lease", "if fog > 3:", "    stay_ashore()",
                "See the group prices and the top.", "Boats call open_gate() first",
            ):
                cite = await client.post(f"/jobs/{job}/cite", json={"span": span})
                assert cite.is_success and cite.json()["support"] == "ocr_line", cite.text
            # So can a sentence from the Markdown for readers, and the answer has the captured text.
            linked = f"See the [group prices]({site}/groups) and the [top]({site}/guide#top)."
            cite = (await client.post(f"/jobs/{job}/cite", json={"span": linked})).json()
            assert cite["span"] == "See the group prices and the top."
            assert store.read_markdown(job)[cite["start_char"]:cite["end_char"]] == cite["span"]
            for span, problem in (("13 `dollars`", "ambiguous_span"), (linked.replace("top", "tip"), "span_not_found")):
                cite = await client.post(f"/jobs/{job}/cite", json={"span": span})
                assert cite.json()["detail"]["code"] == problem
    finally:
        await manager.shutdown()
        await store.aclose()
