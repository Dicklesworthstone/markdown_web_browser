"""Exercise public PDF admission, network policy, persisted pages and frozen OCR replay."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace

import httpx
import pytest

from app import capture, jobs, main, pdf_capture, pdf_raster
from app.egress import EgressDenied, NetworkPolicy
from app.ocr_client import OCRQuotaStatus, SubmitTilesResult
from app.pdf_capture import fetch_pdf
from app.schemas import JobCreateRequest, uses_pdf_capture
from app.store import StorageConfig, Store
from tests.test_pdf_raster import _document

LOCAL = NetworkPolicy(("127.0.0.1/32",))


@pytest.fixture
async def origin():
    pdf = _document(links=[
        (1, "https://example.org/guide"), (1, "https://example.org/guide"),
        (1, "javascript:alert(1)"), (1, "https://alice:secret@example.org/"),
        (2, "https://example.org/guide"), (2, "more.pdf"), (2, "#page=1"),
    ])
    requests = []

    async def handle(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            path = headers.split(b" ")[1].decode()
            requests.append((path, headers.lower()))
            responses = {
                "/report.PDF?token=x": b"302 Found\r\nLocation: /download#page=1\r\nSet-Cookie: a=b\r\n\r\n",
                "/download": b"200 OK\r\nContent-Type: application/octet-stream\r\n\r\n" + pdf,
                "/typed": b"200 OK\r\nContent-Type: application/pdf; charset=binary\r\n\r\n" + pdf,
                "/wrong-type": b"200 OK\r\nContent-Type: text/html\r\n\r\n" + pdf,
                "/opaque-redirect": b"302 Found\r\nLocation: /download\r\n\r\n",
                "/html": b"200 OK\r\nContent-Type: text/html\r\n\r\n<html>Article</html>",
                "/fake-opaque": b"200 OK\r\nContent-Type: application/octet-stream\r\n\r\n<html>Article</html>",
                "/not-found": b"404 Not Found\r\nContent-Type: text/html\r\n\r\n<html>Missing</html>",
                "/encoded-html": b"200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\n\r\n",
                "/empty": b"200 OK\r\nContent-Length: 0\r\n\r\n",
                "/loop": b"301 Moved\r\nLocation: /loop\r\n\r\n",
                "/bad": b"307 Temporary\r\nLocation: file:///unsafe\r\n\r\n",
                "/auth": b"308 Permanent\r\nLocation: http://u:p@example.org/file\r\n\r\n",
                "/deny": b"303 See Other\r\nLocation: http://127.0.0.2/blocked\r\n\r\n",
                "/two": b"302 Found\r\nLocation: /download\r\nLocation: /deny\r\n\r\n",
                "/fake": b"200 OK\r\nContent-Type: application/pdf\r\n\r\n<html>oops</html>",
                "/large": b"200 OK\r\nContent-Length: 999999999\r\n\r\n",
                "/encoded": b"200 OK\r\nContent-Encoding: gzip\r\n\r\n" + pdf,
                "/partial": b"206 Partial\r\n\r\n" + pdf,
                "/partial-pdf": b"206 Partial\r\nContent-Type: application/pdf\r\n\r\n" + pdf,
                "/short": b"200 OK\r\nContent-Length: 2000\r\n\r\n%PDF-",
            }
            writer.write(b"HTTP/1.1 " + responses[path])
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}", pdf, requests


@pytest.mark.parametrize("auto_detect", [False, True])
async def test_policy_applies_before_requests_and_after_redirects(origin, monkeypatch, auto_detect):
    url, _, requests = origin
    with pytest.raises(EgressDenied, match="non-public"):
        await fetch_pdf(url + "/download", NetworkPolicy(), auto_detect=auto_detect)
    assert requests == []
    for path in ("/deny", "/auth", "/bad"):
        with pytest.raises(EgressDenied):
            await fetch_pdf(url + path, LOCAL, auto_detect=auto_detect)
    assert [p for p, _ in requests] == ["/deny", "/auth", "/bad"]
    monkeypatch.setattr(pdf_raster, "MAX_PDF_BYTES", 100)
    with pytest.raises(ValueError, match="download limit"):
        await fetch_pdf(url + "/download", LOCAL, auto_detect=auto_detect)


@pytest.mark.parametrize(("path", "message"), [
    ("/loop", "redirect loop"), ("/two", "single PDF redirect"), ("/partial", "HTTP 206"),
    ("/large", "content length"), ("/fake", "not a PDF"), ("/encoded", "encoding"),
    ("/short", "download failed"),
])
async def test_reject_incomplete_or_misleading_responses(origin, path, message):
    with pytest.raises(ValueError, match=message):
        await fetch_pdf(origin[0] + path, LOCAL)


@pytest.mark.parametrize("path", ["/download", "/typed", "/wrong-type", "/opaque-redirect"])
async def test_auto_detects_opaque_pdf_from_actual_bytes(origin, path):
    url, pdf, requests = origin
    result = await fetch_pdf(url + path, LOCAL, auto_detect=True)
    assert result is not None
    data, document_url, policy, redirects = result
    assert data == pdf
    assert document_url == url + ("/download" if path == "/opaque-redirect" else path)
    assert policy["mode"] == "public-plus-server-grants"
    assert redirects == int(path == "/opaque-redirect")
    # A detected PDF continues the same stream instead of downloading it again.
    assert [p for p, _ in requests] == (
        ["/opaque-redirect", "/download"] if redirects else [path]
    )


@pytest.mark.parametrize("path", ["/html", "/fake-opaque", "/not-found", "/encoded-html", "/empty"])
async def test_auto_returns_non_pdf_responses_to_browser(origin, path):
    assert await fetch_pdf(origin[0] + path, LOCAL, auto_detect=True) is None


@pytest.mark.parametrize(("path", "message"), [
    ("/fake", "not a PDF"), ("/partial-pdf", "HTTP 206"),
    ("/short", "download failed"),
])
async def test_auto_does_not_hide_detected_pdf_failures(origin, path, message):
    with pytest.raises(ValueError, match=message):
        await fetch_pdf(origin[0] + path, LOCAL, auto_detect=True)


async def test_auto_closes_html_stream_without_reading_full_body():
    closed = asyncio.Event()

    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                b"Content-Length: 999999999\r\n\r\n<html>"
            )
            await writer.drain()
            assert await reader.read() == b""
            closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/article"
        async with asyncio.timeout(2):
            assert await fetch_pdf(url, LOCAL, auto_detect=True) is None
            await closed.wait()


async def test_auto_cancellation_closes_partial_pdf_stream():
    receiving = asyncio.Event()
    closed = asyncio.Event()

    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n\r\n%PDF-")
            await writer.drain()
            receiving.set()
            assert await reader.read() == b""
            closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/document"
        async with asyncio.timeout(2):
            task = asyncio.create_task(fetch_pdf(url, LOCAL, auto_detect=True))
            await receiving.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await closed.wait()


@pytest.mark.parametrize(("mode", "profile_id", "expected_requests"), [
    ("auto", None, ["/html"]), ("auto", "personal", []), ("screenshot", None, []),
])
async def test_html_auto_fallback_and_profile_bypass(
    origin, operator_network_settings, monkeypatch, mode, profile_id, expected_requests,
):
    class BrowserSelected(Exception):
        pass

    def browser_selected():
        raise BrowserSelected

    monkeypatch.setattr(capture, "async_playwright", browser_selected)
    config = capture.CaptureConfig(
        url=origin[0] + "/html", capture_mode=mode, profile_id=profile_id,
    )
    with pytest.raises(BrowserSelected):
        await capture._capture_tiles(config, operator_network_settings)
    assert [path for path, _ in origin[2]] == expected_requests


def test_auto_cache_identity_tracks_both_renderers(monkeypatch):
    request = JobCreateRequest(url="https://example.org/document", capture_mode="auto")
    config = jobs._build_capture_config(request, main.settings)
    baseline = jobs._build_cache_seed(config=config, settings=main.settings)
    screenshot = replace(config, capture_mode="screenshot")
    screenshot_seed = jobs._build_cache_seed(config=screenshot, settings=main.settings)
    monkeypatch.setattr(pdf_capture, "renderer_version", lambda: "different-pdfium")
    assert jobs._build_cache_seed(config=config, settings=main.settings) != baseline
    assert jobs._build_cache_seed(config=screenshot, settings=main.settings) == screenshot_seed
    monkeypatch.setattr(pdf_capture, "renderer_version", lambda: pdf_capture.version("pypdfium2"))
    browser = replace(main.settings.browser, cft_version="chrome-131.0.0.0")
    assert jobs._build_cache_seed(config=config, settings=replace(main.settings, browser=browser)) != baseline


def test_mode_and_request_identity():
    url = "https://example.org/paper%2EPdF?q=x#p=1"
    assert uses_pdf_capture(url, "auto")
    assert not uses_pdf_capture("https://example.org/?path=x.pdf", "auto")
    assert not uses_pdf_capture(url, "screenshot")
    assert uses_pdf_capture("https://example.org/download", "pdf")
    assert "capture_mode" not in JobCreateRequest(url=url).model_dump()
    keys = set()
    for mode in ("auto", "screenshot", "pdf"):
        request = JobCreateRequest.model_validate({"url": url, "capture_mode": mode})
        config = jobs._build_capture_config(request, main.settings)
        keys.add(jobs._build_cache_seed(config=config, settings=main.settings))
    assert len(keys) == 3
    with pytest.raises(ValueError, match="profiles"):
        JobCreateRequest(url=url, capture_mode="auto", profile_id="personal")


async def _done(client, job_id):
    async with asyncio.timeout(15):
        while True:
            response = await client.get(f"/jobs/{job_id}")
            assert response.status_code == 200, response.text
            result = response.json()
            if result["state"] == "DONE":
                return result
            assert result["state"] not in {"FAILED", "CANCELLED"}, result.get("error")
            await asyncio.sleep(0.02)


@pytest.mark.parametrize(("path", "expected_requests"), [
    ("/report.PDF?token=x", ["/report.PDF?token=x", "/download"]),
    ("/download", ["/download"]),
    ("/opaque-redirect", ["/opaque-redirect", "/download"]),
])
async def test_capture_page_citation_and_reprocess_without_refetch(
    origin, tmp_path, monkeypatch, path, expected_requests,
):
    url, pdf, requests = origin
    settings = replace(
        main.settings, REQUIRE_API_KEY=False, NETWORK_TRUST_LOCAL_OPERATOR=True,
        NETWORK_PRIVATE_CIDRS=LOCAL.private_cidrs,
        ocr=replace(
            main.settings.ocr, backend="auto", model="olmOCR-2-7B-1025-FP8",
            local_url=None, local_autostart=False, remote_provider=None,
        ),
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=store)
    submissions = []

    async def submit(*, requests, on_progress, **kwargs):
        submissions.append([hashlib.sha256(r.tile_bytes).hexdigest() for r in requests])
        on_progress(2, 2)
        return SubmitTilesResult(
            markdown_chunks=["# First\n\nFirst page text\n\n[Guide](https://example.org/guide)\n\nRepeated footer",
                             "Repeated footer\n\n# Second\n\nSecond page text"],
            batches=[], quota=OCRQuotaStatus(
                limit=None, used=2, threshold_ratio=0.7, warning_triggered=False,
            ),
        )

    monkeypatch.setenv("REQUIRE_API_KEY", "false")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(capture, "get_settings", lambda: settings)
    monkeypatch.setattr(capture, "async_playwright", lambda: pytest.fail("PDF started a browser"))
    monkeypatch.setattr(jobs, "submit_tiles", submit)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            body = {"url": url + path, "capture_mode": "auto", "long_side_px": 320}
            headers = {"Idempotency-Key": "pdf-retry"}
            response = await client.post("/jobs", json=body, headers=headers)
            assert response.is_success, response.text
            job_id = response.json()["id"]
            await _done(client, job_id)
            assert [p for p, _ in requests] == expected_requests
            assert all(b"cookie:" not in headers for _, headers in requests)
            assert all(b"accept-encoding: identity" in headers for _, headers in requests)
            prefix = f"/jobs/{job_id}"
            result = (await client.get(prefix + "/result.json")).json()
            source = result["source_metadata"]
            assert source["pdf_pages"] == 2
            assert source["pdf_sha256"] == hashlib.sha256(pdf).hexdigest()
            assert source["document_url"] == url + "/download"
            links = (await client.get(prefix + "/navigation?source=pdf")).json()
            assert [(item["target_url"], item["pdf_pages"]) for item in links["links"]] == [
                ("https://example.org/guide", [1, 2]), (url + "/more.pdf", [2]),
            ]
            assert [item["source"] for item in result["links"]] == ["PDF+OCR", "PDF"]
            assert result["links"][0]["pdf_pages"] == [1, 2]
            assert (await client.get(prefix + "/links")).json()["counts"]["pdf"] == 2
            md = (await client.get(prefix + "/result.md")).text
            assert "javascript:" not in md and "secret" not in md
            assert url + "/more.pdf" in md
            assert md.count("Repeated footer") == 2
            assert md.count("coordinates=pdf_raster") == 2
            assert "page_number=2" in md
            assert md.index("First page text") < md.index("Second page text")
            tiles = await client.get(prefix + "/artifact/tiles.manifest.jsonl")
            assert tiles.headers["content-type"].startswith("application/x-ndjson")
            rows = [json.loads(line) for line in tiles.text.splitlines()]
            assert [row["sha256"] for row in rows] == submissions[0]
            citation = await client.post(prefix + "/cite", json={"span": "Second page text"})
            assert citation.is_success, citation.text
            assert citation.json()["page_number"] == 2
            assert citation.json()["tile_index"] == 1
            assert citation.json()["tile_sha256"] == rows[1]["sha256"]
            await manager.wait_for_job_cleanup(job_id)
            cached = await client.post("/jobs", json=body)
            assert cached.is_success, cached.text
            alias = cached.json()["id"]
            saved = await _done(client, alias)
            assert saved["cache_hit"] and saved["cache_source_job_id"] == job_id
            alias_cite = await client.post(f"/jobs/{alias}/cite", json={"span": "Second page text"})
            assert alias_cite.json()["page_number"] == 2
            assert len(requests) == len(expected_requests) and len(submissions) == 1
            conflict = await client.post("/jobs", json={**body, "capture_mode": "screenshot"}, headers=headers)
            assert conflict.status_code == 409
            reprocess = await client.post(prefix + "/reprocess", json={})
            assert reprocess.is_success, reprocess.text
            child = reprocess.json()["new_job_id"]
            assert child != job_id
            await _done(client, child)
            replay = (await client.get(f"/jobs/{child}/result.json")).json()
            assert replay["source_metadata"] == source
            assert replay["links"] == result["links"]
            assert len(submissions) == 2 and submissions[0] == submissions[1]
            assert len(requests) == len(expected_requests)
    finally:
        await manager.shutdown()
        await store.aclose()
