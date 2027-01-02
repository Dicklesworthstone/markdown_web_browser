"""Exercise local OCR, persisted recovery, and real page evidence through the public API."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from io import BytesIO
import shutil

import httpx
from PIL import Image, ImageDraw, ImageFont
import pytest

from app import bundle_replay, capture, jobs, main, tesseract
from app.ocr_client import (
    EarlyReader,
    OCRCheckpointError,
    OCRRequest,
    healthcheck_ocr_backend,
    probe_ocr_backend,
    resolve_ocr_backend,
    submit_tiles,
)
from app.ocr_policy import settings_for_policy, settings_for_unsure_lines
from app.schemas import JobCreateRequest
from app.settings import get_settings
from app.store import StorageConfig, Store
from tests.test_ocr_client import _MemoryOCRCheckpoints
from tests.test_pdf_capture import _done
from tests.test_pdf_raster import (
    TOWER_LINES,
    TOWER_ROWS,
    TOWERS,
    _document,
    drawn,
    written,
)
from tests.test_tesseract import program


@pytest.fixture
def local(tmp_path):
    settings = get_settings()
    base = replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "runs.db"),
        ocr=replace(
            settings.ocr,
            backend="auto",
            remote_provider="openai",
            max_concurrency=4,
            tesseract_executable="tesseract",
            tesseract_language="eng",
        ),
    )
    return settings_for_policy(base, "Tesseract")


def _serving(page):
    """A server with this web page, or this PDF if it is bytes."""
    kind, body = b"text/html; charset=utf-8", page
    if isinstance(page, bytes):
        kind = b"application/pdf"
    else:
        body = page.encode()

    async def serve(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n" % (kind, len(body)) + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    return serve


def _application(local, tmp_path, monkeypatch):
    """Connect the application to a new database and let it capture pages of this computer."""
    settings = replace(
        local,
        REQUIRE_API_KEY=False,
        NETWORK_TRUST_LOCAL_OPERATOR=True,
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
    return store, manager


async def test_explicit_policy_cannot_route_pixels_to_network(local, monkeypatch):
    assert local.ocr.max_concurrency == 4 and local.ocr.model == "tesseract:eng"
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
        return tesseract.TesseractResult(
            text,
            {
                "schema": "mdwb.ocr-layout.v1",
                "width": 100,
                "height": 80,
                "lines": [{"text": text, "left": 3, "top": 12, "width": 65, "height": 20}]
                if text
                else [],
            },
        )

    monkeypatch.setattr(tesseract, "probe_identity", probe)
    monkeypatch.setattr(tesseract, "recognize_tile", recognize)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: pytest.fail("opened an HTTP client"))
    single = replace(local, ocr=replace(local.ocr, max_concurrency=1))
    requests = [OCRRequest("a", b"First"), OCRRequest("b", b"")]

    async def run():
        return await submit_tiles(
            requests=requests,
            settings=single,
            checkpoint_store=checkpoint,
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
    assert previews[-3:] == [
        ("markdown-reset", None),
        ("markdown-chunk", "First"),
        ("markdown-chunk", ""),
    ]
    assert (await run()).reused_tiles == 2 and len(calls) == 3
    requests[1] = OCRRequest("b", b"Second")
    assert (await run()).reused_tiles == 1 and calls[-1] == b"Second"
    fingerprint = "2" * 64
    assert (await run()).reused_tiles == 0 and len(calls) == 6
    for row in checkpoint.rows.values():
        row["telemetry"]["status_code"] = 200
    with pytest.raises(OCRCheckpointError):
        await run()


@pytest.mark.parametrize(("cores", "at_once"), [(2, 2), (64, 4)])
async def test_pool_is_bounded_and_results_follow_input_order(local, monkeypatch, cores, at_once):
    """One process per core, up to OCR_MAX_CONCURRENCY, which is 4 here."""
    active = high_water = 0
    started = asyncio.Barrier(at_once)
    second_done = asyncio.Event()

    async def probe(**kwargs):
        return "5.5.0", "a" * 64

    async def recognize(pixels, **kwargs):
        nonlocal active, high_water
        active += 1
        high_water = max(active, high_water)
        if int(pixels) < at_once:
            await asyncio.wait_for(started.wait(), timeout=3)
        if pixels == b"0":
            await asyncio.wait_for(second_done.wait(), timeout=3)
        else:
            second_done.set()
        active -= 1
        text = pixels.decode()
        return tesseract.TesseractResult(
            text,
            {
                "schema": "mdwb.ocr-layout.v1",
                "width": 100,
                "height": 80,
                "lines": [{"text": text, "left": 3, "top": 12, "width": 65, "height": 20}],
            },
        )

    monkeypatch.setattr(tesseract, "probe_identity", probe)
    monkeypatch.setattr(tesseract, "recognize_tile", recognize)
    monkeypatch.setattr("app.ocr_client.available_cores", lambda: cores)
    texts = [str(index) for index in range(12)]
    result = await submit_tiles(settings=local, requests=[OCRRequest(t, t.encode()) for t in texts])
    assert high_water == at_once and result.markdown_chunks == texts


async def test_what_was_read_during_the_capture_is_not_read_again(local, monkeypatch):
    """Only a submitted picture counts, only without an error, and only from the same engine."""
    calls, stopped = [], []
    fingerprint = "1" * 64
    go_on = asyncio.Event()

    async def until(condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.01)

    async def probe(**kwargs):
        return "5.5.0", fingerprint

    async def recognize(pixels, **kwargs):
        calls.append(pixels)
        if pixels == b"broken" and calls.count(pixels) == 1:
            raise tesseract.TesseractError("interrupted")
        if pixels.startswith(b"slow"):
            try:
                await go_on.wait()
            except asyncio.CancelledError:
                stopped.append(pixels)
                raise
        return tesseract.TesseractResult(pixels.decode(), {"lines": []})

    monkeypatch.setattr(tesseract, "probe_identity", probe)
    monkeypatch.setattr(tesseract, "recognize_tile", recognize)
    monkeypatch.setattr("app.ocr_client.available_cores", lambda: 6)
    assert EarlyReader.helps(local) and not EarlyReader.helps(
        replace(local, ocr=replace(local.ocr, backend="auto"))
    )
    early, other_capture = EarlyReader(local), EarlyReader(local)
    texts = ["first", "slow 1", "slow 2", "broken", "in line"]

    async def submit():
        requests = [OCRRequest(text, text.encode()) for text in texts]
        return await submit_tiles(settings=local, requests=requests, early=early)

    try:
        early.offer([b"first", b"broken", b"first"])
        await until(lambda: len(calls) == 2)
        early.offer([b"slow 1", b"slow 2", b"slow, of a page that shrank"])
        await until(lambda: len(calls) == 5)
        early.offer([b"in line"])
        other_capture.offer([b"another page"])
        await asyncio.sleep(0.1)
        assert len(calls) == 5  # Half of the six cores are left to the browsers.
        await other_capture.aclose()
        submission = asyncio.create_task(submit())
        await until(lambda: b"in line" in calls and calls.count(b"broken") == 2)
        assert stopped == [b"slow, of a page that shrank"] and not submission.done()
        go_on.set()
        assert (await submission).markdown_chunks == texts
        assert sorted(calls) == sorted([*(text.encode() for text in texts), b"broken", *stopped])
        fingerprint, before = "2" * 64, len(calls)
        assert (await submit()).markdown_chunks == texts and len(calls) == before + len(texts)
    finally:
        await early.aclose()


async def test_a_failed_capture_leaves_no_reading_behind(local, tmp_path, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def probe(**kwargs):
        return "5.5.0", "1" * 64

    async def recognize(pixels, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def broken_capture(config):
        config.tiles_callback([b"first screenshot"])
        await asyncio.wait_for(started.wait(), timeout=3)
        raise RuntimeError("the browser is gone")

    monkeypatch.setattr(tesseract, "probe_identity", probe)
    monkeypatch.setattr(tesseract, "recognize_tile", recognize)
    monkeypatch.setattr("app.ocr_client.available_cores", lambda: 4)
    monkeypatch.setattr(jobs, "capture_tiles", broken_capture)
    monkeypatch.setattr(jobs, "global_settings", local)
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=store)
    try:
        job = (await manager.create_job(JobCreateRequest(url="https://example.com/gone")))["id"]
        with pytest.raises(RuntimeError, match="the browser is gone"):
            await manager._tasks[job]
        assert stopped.is_set()
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Optional local Tesseract unavailable")
async def test_real_scanned_pdf_citation_and_frozen_reprocess(local, tmp_path, monkeypatch):
    pages = []
    for label in ("INVOICE 7319", "INVOICE 4826"):
        page = Image.new("RGB", (960, 640), "white")
        ImageDraw.Draw(page).text(
            (85, 85), label, fill="black", font=ImageFont.load_default(size=64)
        )
        pages.append(page)
    pdf = BytesIO()
    pages[0].save(pdf, "PDF", save_all=True, append_images=pages[1:])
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

    settings = replace(
        local,
        REQUIRE_API_KEY=False,
        NETWORK_TRUST_LOCAL_OPERATOR=True,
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
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                body = {
                    "url": f"http://127.0.0.1:{port}/scans.pdf",
                    "capture_mode": "pdf",
                    "long_side_px": 960,
                }
                response = await client.post("/jobs", json=body)
                assert response.is_success, response.text
                first = response.json()["id"]
                await _done(client, first)
            await manager.wait_for_job_cleanup(first)
            manifest = store.read_manifest(first)
            assert manifest["backend_id"] == manifest["selected_ocr_policy"] == "tesseract"
            assert manifest["fallback_chain"] == ["tesseract"]
            assert (
                manifest["ocr_local_service"]["recognizer_sha256"]
                == health.local_service["recognizer_sha256"]
            )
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
            assert (
                changed.status_code == 409 and changed.json()["detail"]["code"] == "source_mismatch"
            )
            layout_path.write_bytes(saved_layout)
            child = await client.post(f"/jobs/{first}/reprocess", json={"ocr_policy": "tesseract"})
            assert child.is_success, child.text
            second = child.json()["new_job_id"]
            await _done(client, second)
            assert "4826" in store.read_markdown(second) and len(downloads) == 1
            repeated = await client.post(f"/jobs/{second}/cite", json={"span": "4826"})
            assert repeated.is_success and repeated.json()["support"] == "ocr_line", repeated.text
            assert (repeated.json()["y0_px"], repeated.json()["y1_px"]) == (
                evidence["y0_px"],
                evidence["y1_px"],
            )

            # The same engine files read a page the same way, so its capture is reused.
            again = (await client.post("/jobs", json=body)).json()
            assert (
                again["cache_hit"] and again["cache_source_job_id"] == first and len(downloads) == 1
            )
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
async def test_real_web_page_gives_agents_its_tasks_table_and_section_links(
    local, tmp_path, monkeypatch
):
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
    store, manager = _application(local, tmp_path, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            async with await asyncio.start_server(_serving(article), "127.0.0.1", 0) as server:
                site = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                order = []

                def noted(function, name):
                    async def call(*args, **kwargs):
                        order.append(name)
                        return await function(*args, **kwargs)

                    return call

                monkeypatch.setattr("app.ocr_client.available_cores", lambda: 4)
                monkeypatch.setattr(
                    tesseract, "recognize_tile", noted(tesseract.recognize_tile, "read")
                )
                monkeypatch.setattr(
                    jobs, "_run_ocr_pipeline", noted(jobs._run_ocr_pipeline, "capture over")
                )
                response = await client.post(
                    "/jobs", json={"url": f"{site}/guide", "long_side_px": 1600}
                )
                assert response.is_success, response.text
                job = response.json()["id"]
                await _done(client, job)
            await manager.wait_for_job_cleanup(job)
            # The first screenshot was read before the last one was taken, and none was read twice.
            tiles = list(
                store.resolve_artifact(job, "artifact/tiles/tile_0000.png").parent.glob("*.png")
            )
            assert order[0] == "read" and order.count("read") == len(tiles) > 1, (order, tiles)
            todos = (await client.get(f"/jobs/{job}/todos")).json()
            assert todos["todos"] == ["Renew the pier lease", "Order red paint"], (
                store.read_markdown(job)
            )
            extracted = (await client.get(f"/jobs/{job}/extract")).json()
            assert [code["content"] for code in extracted["code_blocks"]] == [
                "if fog > 3:\n    stay_ashore()\n"
            ], extracted
            [table] = extracted["tables"]
            assert (table["headers"], table["rows"]) == (
                ["Ticket", "Weekday", "Sunday"],
                [["Adult", "13 dollars", "13 dollars"]],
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
            for heading, links in (
                ("Open tasks", []),
                ("Fares", [f"{site}/groups"]),
                ("Safety", [f"{site}/crew"]),
            ):
                section = (await client.get(f"/jobs/{job}/headings/{heading}")).json()
                assert section["outbound_links"] == links, section
            # What only helped to put the text together isn't part of the saved evidence.
            assert {box["source"] for box in store.read_dom_overlay(job)} >= {"h1", "li", "td", "a"}
            assert all(box["source"] != "block" for box in store.read_dom_overlay(job))
            assert not any(
                box.get("lines")
                for box in store.read_dom_overlay(job)
                if box["source"] in ("a", "code")
            )
            assert (
                b'"words"'
                not in store.resolve_artifact(job, "artifact/ocr_layout.json").read_bytes()
            )
            for span in (
                "Renew the pier lease",
                "if fog > 3:",
                "    stay_ashore()",
                "See the group prices and the top.",
                "Boats call open_gate() first",
            ):
                cite = await client.post(f"/jobs/{job}/cite", json={"span": span})
                assert cite.is_success and cite.json()["support"] == "ocr_line", cite.text
            # So can a sentence from the Markdown for readers, and the answer has the captured text.
            linked = f"See the [group prices]({site}/groups) and the [top]({site}/guide#top)."
            cite = (await client.post(f"/jobs/{job}/cite", json={"span": linked})).json()
            assert cite["span"] == "See the group prices and the top."
            assert store.read_markdown(job)[cite["start_char"] : cite["end_char"]] == cite["span"]
            for span, problem in (
                ("13 `dollars`", "ambiguous_span"),
                (linked.replace("top", "tip"), "span_not_found"),
            ):
                cite = await client.post(f"/jobs/{job}/cite", json={"span": span})
                assert cite.json()["detail"]["code"] == problem
    finally:
        await manager.shutdown()
        await store.aclose()


async def test_a_page_is_read_in_its_own_language_or_reported_as_unreadable(
    local, tmp_path, monkeypatch
):
    """A real browser and server with an engine that returns Greek only with that language."""
    (tmp_path / "languages").write_text("eng")
    (tmp_path / "eng.traineddata").write_text("eng")
    (tmp_path / "ell.traineddata").write_text("ell")
    binary = program(
        tmp_path,
        """
        root = Path(__file__).parent
        if sys.argv[1:] == ["--version"]:
            print("tesseract 5.5.0")
        elif sys.argv[1:] == ["--list-langs"]:
            names = (root / "languages").read_text().split()
            print(f'List of available languages in "{root}" ({len(names)}):', *names, sep="\\n")
        else:
            png = sys.stdin.buffer.read()
            width, height = (int.from_bytes(png[at : at + 4]) for at in (16, 20))
            text = "Φάρος λιμανιού" if sys.argv[4] == "ell+eng" else "Dapoc Ajaviov"
            names = "level page_num block_num par_num line_num word_num left top width height conf text"
            print(*names.split(), sep="\\t")
            print(1, 1, 0, 0, 0, 0, 0, 0, width, height, -1, "", sep="\\t")
            for number, word in enumerate(text.split(), 1):
                print(5, 1, 1, 1, 1, number, 100 * number, 90, 90, 30, 95, word, sep="\\t")
        """,
    )
    greek = replace(local, ocr=replace(local.ocr, tesseract_executable=binary))
    page = "<!doctype html><html lang=el><title>Φάρος</title><p>Φάρος λιμανιού</p></html>"
    store, manager = _application(greek, tmp_path, monkeypatch)
    monkeypatch.setattr("app.ocr_client.available_cores", lambda: 4)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client,
            await asyncio.start_server(_serving(page), "127.0.0.1", 0) as server,
        ):
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"

            async def captured():
                response = await client.post("/jobs", json={"url": url})
                assert response.is_success, response.text
                job = response.json()["id"]
                await _done(client, job)
                await manager.wait_for_job_cleanup(job)
                read = await client.post(f"/jobs/{job}/read", json={})
                assert read.is_success, read.text
                return job, store.read_manifest(job), read.json()

            first, manifest, answer = await captured()
            [failure] = manifest["validation_failures"]
            assert failure.startswith("100% of the letters on this page are Greek")
            assert "tesseract-ocr-ell" in failure and answer["partial"]
            assert any(failure in warning for warning in answer["warnings"]), answer["warnings"]
            assert [entry["code"] for entry in manifest["warnings"]] == ["ocr-language-missing"]

            (tmp_path / "languages").write_text("eng ell")
            second, manifest, answer = await captured()
            assert second != first and not manifest["validation_failures"]
            assert manifest["ocr_local_service"]["language"] == "ell+eng"
            assert "Φάρος λιμανιού" in store.read_markdown(second) and not answer["partial"]
            # A finished capture is used again as long as its own languages stay the same.
            assert manifest["source_capture_job_id"] == second
            assert (await captured())[1]["source_capture_job_id"] == second
            (tmp_path / "ell.traineddata").write_text("a newer model")
            third, manifest, _ = await captured()
            assert manifest["source_capture_job_id"] == third
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize("seen", [True, False])
async def test_a_pdf_corrects_what_was_misread(local, tmp_path, monkeypatch, seen):
    """By its own text, but not by what another program read in the picture of a scan."""
    (tmp_path / "eng.traineddata").write_text("eng")
    binary = program(
        tmp_path,
        """
        if sys.argv[1:] == ["--version"]:
            print("tesseract 5.5.0")
        elif sys.argv[1:] == ["--list-langs"]:
            print(f'List of available languages in "{Path(__file__).parent}" (1):', "eng", sep="\\n")
        else:
            png = sys.stdin.buffer.read()
            width, height = (int.from_bytes(png[at : at + 4]) for at in (16, 20))
            header = "level page_num block_num par_num line_num word_num left top width height conf text"
            print(*header.split(), sep="\\t")
            print(1, 1, 0, 0, 0, 0, 0, 0, width, height, -1, "", sep="\\t")
            lines = "The Iighthouse of Kie1 is 42 m high", "and very old", "2. Visitors"
            for line, words in enumerate(lines, 1):
                left = 64
                for number, word in enumerate(words.split(), 1):
                    box = (left, 268 + 32 * line, 12 * len(word), 24)
                    left += 12 * len(word) + 10
                    sure = 30 if word in ("Iighthouse", "Kie1") else 96
                    print(5, 1, 1, 1, line, number, *box, sure, word, sep="\\t")
        """,
    )
    words = "The lighthouse of Kiel is 42 m high\nand very old\n2 Visitors"
    data = written(words, mode=0 if seen else 3, bold="2 Visitors")
    engine = replace(local, ocr=replace(local.ocr, tesseract_executable=binary))
    store, manager = _application(engine, tmp_path, monkeypatch)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client,
            await asyncio.start_server(_serving(data), "127.0.0.1", 0) as server,
        ):
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/a.pdf"
            response = await client.post("/jobs", json={"url": url, "capture_mode": "pdf"})
            assert response.is_success, response.text
            first = response.json()["id"]
            await _done(client, first)
            await manager.wait_for_job_cleanup(first)
            # The saved pages are read again without the document, and corrected the same way.
            child = await client.post(f"/jobs/{first}/reprocess", json={"ocr_policy": "tesseract"})
            assert child.is_success, child.text
            second = child.json()["new_job_id"]
            await _done(client, second)
            for job in (first, second):
                text, manifest = store.read_markdown(job), store.read_manifest(job)
                taken = [(a["original_text"], a["dom_text"]) for a in manifest["dom_assists"]]
                contents = (await client.get(f"/jobs/{job}/toc")).json()["sections"]
                assert [(entry["level"], entry["heading"]) for entry in contents] == (
                    [(2, "2 Visitors")] if seen else []
                )
                # A sentence of two lines, and both of them as its evidence.
                both = (await client.post(f"/jobs/{job}/cite", json={"span": "high and"})).json()
                assert both["page_number"] == 1 and both["support"] == "ocr_line", both
                assert (both["y0_px"], both["y1_px"]) == (300, 356), both
                if not seen:
                    assert "The Iighthouse of Kie1 is 42 m high and very old" in text
                    assert not taken
                    continue
                assert "The lighthouse of Kiel is 42 m high and very old" in text
                corrected = [("Iighthouse", "lighthouse"), ("Kie1", "Kiel")]
                assert taken == [*corrected, ("2\\. Visitors", "2 Visitors")]
                assert [(a["tile_index"], a["reason"]) for a in manifest["dom_assists"]] == [
                    (0, "word"),
                    (0, "word"),
                    (0, "heading"),
                ]
                assert not manifest["validation_failures"]
                cite = (await client.post(f"/jobs/{job}/cite", json={"span": "of Kiel"})).json()
                # This line of the page, in the pixels of its picture.
                assert cite["page_number"] == 1 and cite["support"] == "dom_element", cite
                assert 290 <= cite["y0_px"] < cite["y1_px"] <= 332, cite
                span = {"span": "Kiel is 42 m high and very"}
                both = (await client.post(f"/jobs/{job}/cite", json=span)).json()
                assert both["support"] == "dom_element", both
                assert both["y0_px"] == cite["y0_px"] and both["y1_px"] > 332, both
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Optional local Tesseract unavailable")
async def test_a_table_of_a_pdf_can_be_extracted_and_cited(local, tmp_path, monkeypatch):
    """An empty cell stays empty, and each value is still found on the page."""
    around = [(50, 60, "Towers at the coast"), (50, 200, "They are all still in use.")]
    data = drawn([*around, *TOWERS], TOWER_LINES)
    store, manager = _application(local, tmp_path, monkeypatch)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client,
            await asyncio.start_server(_serving(data), "127.0.0.1", 0) as server,
        ):
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/a.pdf"
            body = {"url": url, "capture_mode": "pdf", "long_side_px": 1600}
            response = await client.post("/jobs", json=body)
            assert response.is_success, response.text
            first = response.json()["id"]
            await _done(client, first)
            await manager.wait_for_job_cleanup(first)
            # The saved page is read again without the document.
            child = await client.post(f"/jobs/{first}/reprocess", json={"ocr_policy": "tesseract"})
            assert child.is_success, child.text
            second = child.json()["new_job_id"]
            await _done(client, second)
            for job in (first, second):
                text = (await client.get(f"/jobs/{job}/result.md?raw=true")).text
                [table] = (await client.get(f"/jobs/{job}/extract")).json()["tables"]
                assert [table["headers"], *table["rows"]] == TOWER_ROWS, text
                assert text.split("\n\n")[0].endswith("Towers at the coast"), text
                assert "\n\nThey are all still in use." in text, text
                page = (await client.get(f"/jobs/{job}/tables/0")).json()
                assert page["total_rows"] == len(TOWER_ROWS) - 1, page
                for span, top in (("Hiddensee", 135), ("23 nm", 150)):
                    cite = (await client.post(f"/jobs/{job}/cite", json={"span": span})).json()
                    assert cite["page_number"] == 1 and cite["support"] != "tile", cite
                    # Its line on the page, which is drawn twice as large.
                    assert cite["y0_px"] < 2 * (top - 4) < cite["y1_px"] < 2 * (top + 8), cite
                assert not store.read_manifest(job)["validation_failures"]
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    ("document", "script", "installed", "language", "problem"),
    [
        # Its words tell the language. That it says English comes from the program that made it.
        ("text", "", "eng deu", "deu+eng", ""),
        # Its text also corrects the accents, if it isn't what another program read in a scan.
        ("text", "", "eng", "eng", ""),
        ("hidden", "", "eng", "eng", "Install the language deu"),
        ("scan", "Greek", "eng ell", "ell+eng", ""),
        ("scan", "Latin", "eng deu", "deu+eng", ""),
        ("scan", "Greek", "eng", "eng", "letters in this PDF are Greek"),
        ("scan", "Latin", "eng", "eng", "was unsure of most words in this PDF (20 of 100"),
        # A wrong guess doesn't count.
        ("scan", "Thai", "eng tha", "eng", "was unsure of most words in this PDF (20 of 100"),
    ],
)
async def test_a_pdf_is_read_in_its_own_language(
    local, tmp_path, monkeypatch, document, script, installed, language, problem
):
    """The real path from the request to the result, with an engine that knows two languages."""
    german = "Der Leuchtturm und die Insel sind das Ziel, und der Weg ist nicht mit dem Auto " * 2
    (tmp_path / "script").write_text(script)
    (tmp_path / "languages").write_text(installed)
    for name in installed.split():
        (tmp_path / f"{name}.traineddata").write_text(name)
    (tmp_path / "deu.txt").write_text(german)
    (tmp_path / "ell.txt").write_text("Ο φάρος και το νησί είναι ο προορισμός " * 3)
    binary = program(
        tmp_path,
        """
        root = Path(__file__).parent
        script, names = ((root / name).read_text() for name in ("script", "languages"))
        if sys.argv[1:] == ["--version"]:
            print("tesseract 5.5.0")
        elif sys.argv[1:] == ["--list-langs"]:
            names = names.split()
            print(f'List of available languages in "{root}" ({len(names)}):', *names, sep="\\n")
        elif "osd" in sys.argv:
            sys.stdin.buffer.read()
            print(f"Script: {script}\\nScript confidence: 7.54")
        else:
            png = sys.stdin.buffer.read()
            width, height = (int.from_bytes(png[at : at + 4]) for at in (16, 20))
            wanted = "ell" if script == "Greek" else "deu" if script in ("", "Latin") else ""
            known = wanted in sys.argv[4].split("+")
            # English reads the German words, as their letters are almost the same.
            similar = wanted == "deu" and ("deu" in names or not script)
            text = (root / f"{wanted}.txt").read_text() if known or similar else "Oapoc " * 30
            header = "level page_num block_num par_num line_num word_num left top width height conf text"
            print(*header.split(), sep="\\t")
            print(1, 1, 0, 0, 0, 0, 0, 0, width, height, -1, "", sep="\\t")
            for number, word in enumerate(text.split(), 1):
                sure = 95 if known or similar else 20
                print(5, 1, 1, 1, 1, number, 30 * number, 90, 25, 30, sure, word, sep="\\t")
        """,
    )
    data = _document(pages=1)
    if document != "scan":
        data = written(german, language="en-US", mode=3 if document == "hidden" else 0)
    engine = replace(local, ocr=replace(local.ocr, tesseract_executable=binary))
    store, manager = _application(engine, tmp_path, monkeypatch)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client,
            await asyncio.start_server(_serving(data), "127.0.0.1", 0) as server,
        ):
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/a.pdf"
            response = await client.post("/jobs", json={"url": url, "capture_mode": "pdf"})
            assert response.is_success, response.text
            job = response.json()["id"]
            await _done(client, job)
            manifest = store.read_manifest(job)
            assert manifest["ocr_local_service"]["language"] == language
            failures = manifest["validation_failures"]
            assert problem in failures[0] and len(failures) == 1 if problem else failures == []
            known = [] if document == "scan" else [["Latin", 1.0, "deu"], ["Latin", 1.0, "eng"]]
            assert manifest["navigation"]["pdf_scripts"] == known
            assert manifest["navigation"]["pdf_visible_text"] == (document == "text")
            read = (await client.post(f"/jobs/{job}/read", json={})).json()
            assert read["partial"] == bool(problem), read
        # An archive from before this was read as English, so its text can't tell the language.
        monkeypatch.setattr(bundle_replay, "get_settings", lambda: engine)
        archive, out = await asyncio.to_thread(store.build_bundle, job_id=job), tmp_path / "out.md"
        receipt = await asyncio.to_thread(bundle_replay.replay_bundle, archive, out)
        assert receipt["inference"]["language"] == language
        if document == "text" and language == "eng":  # A replay has only the pictures.
            [failure] = receipt["warnings"]
            assert "Install the language deu" in failure
        else:
            assert receipt["warnings"] == [failure for failure in failures if "Install" in failure]
        assert ("Oapoc" in out.read_text()) == (bool(problem) and "deu" not in problem)
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    ("script", "installed", "readings", "problem"),
    [
        ("Greek", "eng ell", ["eng", "eng", "ell+eng", "ell+eng"], ""),
        ("Greek", "eng", ["eng", "eng", "eng"], "50% of the letters in this PDF are Greek"),
        # Formulas are hard to read in any language.
        ("Thai", "eng tha", ["eng", "eng", "tha+eng"], ""),
        ("Latin", "eng ell", ["eng", "eng"], ""),
    ],
)
async def test_a_scan_has_some_text_in_another_script(
    local, tmp_path, monkeypatch, script, installed, readings, problem
):
    """Its first line is English, so the whole page is. The engine sees which lines a picture has."""
    (tmp_path / "script").write_text(script)
    (tmp_path / "languages").write_text(installed)
    for name in installed.split():
        (tmp_path / f"{name}.traineddata").write_text(name)
    binary = program(
        tmp_path,
        """
        root = Path(__file__).parent
        script, names = ((root / name).read_text() for name in ("script", "languages"))
        if sys.argv[1:] == ["--version"]:
            print("tesseract 5.5.0")
            sys.exit()
        if sys.argv[1:] == ["--list-langs"]:
            names = names.split()
            print(f'List of available languages in "{root}" ({len(names)}):', *names, sep="\\n")
            sys.exit()
        import pyvips
        page = pyvips.Image.new_from_buffer(sys.stdin.buffer.read(), "").colourspace("b-w")
        english, other = (page.crop(x, 0, 700, page.height).min() < 100 for x in (100, 900))
        if "osd" in sys.argv:
            print(f"Script: {'Latin' if english else script}\\nScript confidence: 7.54")
            sys.exit()
        with open(root / "readings", "a") as readings:
            print(sys.argv[4], file=readings)
        known = script == "Greek" and "ell" in sys.argv[4].split("+")
        header = "level page_num block_num par_num line_num word_num left top width height conf text"
        print(*header.split(), sep="\\t")
        print(1, 1, 0, 0, 0, 0, 0, 0, page.width, page.height, -1, "", sep="\\t")
        above = (2560 - page.height) // 2  # The language is found in the middle of the page.
        for block, (shown, left, top, sure, text) in enumerate((
            (english, 100, 1000, 95, "The lamp of the lighthouse is on and that is for the boats"),
            (other, 900, 1400, 95 if known else 20, "Ο φάρος είναι αναμμένος " * 3 if known else "Oapoc " * 13),
        ), 1):
            for number, word in enumerate(text.split() if shown else (), 1):
                box = (left + 50 * number - 50, top - above, 40, 30)
                print(5, 1, block, 1, 1, number, *box, sure, word, sep="\\t")
        """,
    )
    page, scan = Image.new("L", (1810, 2560), 255), BytesIO()
    for left, top in ((100, 1000), (900, 1400)):
        ImageDraw.Draw(page).rectangle((left, top, left + 640, top + 30), fill=0)
    page.save(scan, format="PDF")
    engine = replace(local, ocr=replace(local.ocr, tesseract_executable=binary))
    store, manager = _application(engine, tmp_path, monkeypatch)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://test"
            ) as client,
            await asyncio.start_server(_serving(scan.getvalue()), "127.0.0.1", 0) as server,
        ):
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/a.pdf"
            response = await client.post("/jobs", json={"url": url, "capture_mode": "pdf"})
            assert response.is_success, response.text
            job = response.json()["id"]
            await _done(client, job)
        monkeypatch.setattr(bundle_replay, "get_settings", lambda: engine)
        archive, out = await asyncio.to_thread(store.build_bundle, job_id=job), tmp_path / "out.md"
        assert (tmp_path / "readings").read_text().split() == readings
        receipt = await asyncio.to_thread(bundle_replay.replay_bundle, archive, out)
        assert (tmp_path / "readings").read_text().split() == readings * 2
        manifest = store.read_manifest(job)
        for service, failures, text in (
            (
                manifest["ocr_local_service"],
                manifest["validation_failures"],
                store.read_markdown(job),
            ),
            (receipt["inference"], receipt["warnings"], out.read_text()),
        ):
            assert service["language"] == ("ell+eng" if "ell+eng" in readings else "eng")
            assert problem in failures[0] and len(failures) == 1 if problem else failures == []
            assert "The lamp of the lighthouse" in text
            assert ("φάρος" in text, "Oapoc" in text) == (
                (True, False) if "ell+eng" in readings else (False, True)
            )
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    ("unsure", "greek", "installed", "part", "language", "warning"),
    [
        (6, 4, "eng ell", 50, "ell+eng", ""),
        (7, 10, "eng ell", 50, "eng", ""),
        (0, 3, "eng ell", 50, "eng", ""),
        (9, 0, "eng", 6, "eng", "3% of the letters in this PDF are Greek"),
        (9, 0, "eng", 4, "eng", ""),
        (8, 0, "eng", 50, "eng", ""),
    ],
)
async def test_unsure_lines_are_in_another_script_only_if_it_reads_them_well(
    local, tmp_path, unsure, greek, installed, part, language, warning
):
    """Ten lines of one word. So many stay unsure, and so many are Greek when read as that."""
    rows = [(20 if n < unsure else 90, "Φάρος" if n < greek else "Lamps") for n in range(10)]
    binary = program(
        tmp_path,
        f"""
        if sys.argv[1:] == ["--list-langs"]:
            names = {installed.split()}
            print('List of available languages in "/models/" (2):', *names, sep="\\n")
        elif "osd" in sys.argv:
            print("Script: Greek\\nScript confidence: 7.54")
        else:
            header = "level page_num block_num par_num line_num word_num left top width height conf text"
            print(*header.split(), sep="\\t")
            print(1, 1, 0, 0, 0, 0, 0, 0, 600, 400, -1, "", sep="\\t")
            for number, (sure, word) in enumerate({rows}, 1):
                print(5, 1, 1, 1, number, 1, 50, 30 * number, 80, 20, sure, word, sep="\\t")
        """,
    )

    def line(top, width, sure):
        words = [[0, width, sure]]
        return {"text": "?", "left": 50, "top": top, "width": width, "height": 20, "words": words}

    page = BytesIO()
    Image.new("RGB", (600, 400), "white").save(page, format="PNG")
    layouts = [
        {"lines": [line(50, 90, 95)]},
        {"lines": [line(50, 100 - part, 95), line(90, part, 30)]},
    ]
    engine = replace(local, ocr=replace(local.ocr, tesseract_executable=binary))
    settings, failures = await settings_for_unsure_lines(engine, [page.getvalue()] * 2, layouts)
    assert settings.ocr.tesseract_language == language
    assert [failure.startswith(warning) for failure, _ in failures] == ([True] if warning else [])
