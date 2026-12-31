"""Run a real local PDF capture and frozen OCR replay through the authenticated UI."""

import asyncio
from dataclasses import replace
from io import BytesIO
import os
import shutil
from urllib.parse import urljoin

from PIL import Image, ImageDraw, ImageFont
from playwright.async_api import expect
import pytest

from app import capture, jobs, main
from tests.test_browser_ui import search_browser as search_browser


@pytest.mark.skipif(
    not shutil.which("tesseract") or not os.environ.get("CFT_EXECUTABLE"),
    reason="Needs Tesseract with English data and a configured Chrome executable",
)
async def test_browser_recognizes_two_pdf_pages_then_reruns_offline(
    search_browser,
    operator_network_settings,
    monkeypatch,
    tmp_path,
):
    page, store = search_browser.page, search_browser.store
    settings = replace(
        main.settings,
        NETWORK_PRIVATE_CIDRS=operator_network_settings.NETWORK_PRIVATE_CIDRS,
        NETWORK_TRUSTED_OWNERS=("owner:alice",),
        storage=replace(
            main.settings.storage, db_path=store.db_path, cache_root=tmp_path / "cache"
        ),
        browser=replace(main.settings.browser, long_side_px=960),
        ocr=replace(
            main.settings.ocr,
            backend="auto",
            tesseract_executable="tesseract",
            tesseract_language="eng",
        ),
    )
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(capture, "get_settings", lambda: settings)

    scans = []
    for label in ("INVOICE 7319", "INVOICE 4826"):
        scan = Image.new("RGB", (960, 640), "white")
        ImageDraw.Draw(scan).text(
            (85, 85), label, font=ImageFont.load_default(size=64), fill="black"
        )
        scans.append(scan)
    pdf = BytesIO()
    scans[0].save(pdf, "PDF", save_all=True, append_images=scans[1:])
    downloads = []

    async def serve(reader, writer):
        try:
            downloads.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n\r\n" + pdf.getvalue()
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    await page.goto(urljoin(page.url, "/browser"))
    await page.locator("#capture-mode").select_option("pdf")
    await page.locator("#ocr-policy").select_option("tesseract")
    status = page.locator("#status-text")
    content = page.locator("#rendered-content")
    async with await asyncio.start_server(serve, "127.0.0.1", 0) as origin:
        port = origin.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}/scans.pdf"
        await page.locator("#url-input").fill(url)
        async with page.expect_response("**/jobs") as admitted:
            await page.locator("#go-btn").click()
        response = await admitted.value
        assert response.ok, await response.text()
        parent = (await response.json())["id"]
        await expect(status).to_contain_text("Successfully loaded", timeout=30_000)
        text = await content.inner_text()
        assert text.index("7319") < text.index("4826")

    # Leave the origin offline from this point, including the history traversal.
    assert len(downloads) == 1 and downloads[0].startswith(b"GET /scans.pdf ")
    await (
        content.locator("p")
        .filter(has_text="4826")
        .evaluate("""node => {
        const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
        let line;
        while ((line = walker.nextNode())) {
            const offset = line.data.indexOf("4826");
            if (offset < 0) continue;
            window.getSelection().setBaseAndExtent(line, offset, line, offset + 4);
            return;
        }
    }""")
    )
    await page.get_by_role("button", name="Verify selection").click()
    await expect(page.locator("#source-status")).to_contain_text("Page 2")
    await expect(page.locator("#source-content img")).to_be_visible()
    await page.locator("#source-close").click()
    await page.get_by_role("button", name="Source images").click()
    await expect(page.locator("#source-count")).to_have_text("2")
    await page.locator("#source-next").click()
    await expect(page.locator("#source-status")).to_contain_text("PDF page 2 · Verified")
    await expect(page.locator("#source-content img")).to_be_visible()
    await page.locator("#source-close").click()

    await page.get_by_role("button", name="Rerun OCR", exact=True).click()
    await page.locator("#reprocess-policy").select_option("tesseract")
    async with page.expect_response(f"**/jobs/{parent}/reprocess") as replay:
        await page.get_by_role("button", name="Read saved images").click()
    response = await replay.value
    assert response.ok, await response.text()
    child = (await response.json())["new_job_id"]
    assert child != parent
    await expect(status).to_contain_text(f"Reran OCR · {child} · from {parent}", timeout=30_000)
    await expect(content).to_contain_text("4826")
    manifest = store.read_manifest(child)
    assert manifest["backend_id"] == "tesseract" and manifest["capture_reused"]
    assert manifest["ocr_local_service"]["model_inference_verified"]
    # Check actual page bytes. Rehydration can serialize the same geometry
    # with floating-point coordinates in the child index.
    tiles = store.read_artifacts(parent)
    assert len(tiles) == 2 and store.read_artifacts(child) == tiles
    for tile in tiles:
        assert store.resolve_artifact(parent, tile["path"]).read_bytes() == (
            store.resolve_artifact(child, tile["path"]).read_bytes()
        )
    for button, job_id in (("back", parent), ("forward", child)):
        await page.locator(f"#{button}-btn").click()
        await expect(status).to_contain_text(f"Saved capture {job_id}")
        await expect(content).to_contain_text("7319")
        await expect(content).to_contain_text("4826")
    await page.locator("#saved-btn").click()
    async with page.expect_response(f"**/jobs/{parent}/diff") as comparison:
        await page.get_by_role("button", name=f"Compare {parent} with the open capture").click()
    response = await comparison.value
    assert response.ok, await response.text()
    changes = await response.json()
    assert changes["b_job_id"] == child and changes["total"] == 0
    assert changes["counts"]["unchanged"] == 1
    posts = [path for method, path, _ in search_browser.requests if method == "POST"]
    assert posts.count("/jobs") == posts.count(f"/jobs/{parent}/reprocess") == 1
    assert search_browser.errors == []
