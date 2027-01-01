"""Exercise PDF capture with in-memory documents and real isolated PDFium workers."""

from __future__ import annotations

import asyncio
import ctypes
import io
from contextlib import closing

import pypdfium2 as pdfium
import pytest
import pyvips

from app import pdf_raster
from app.pdf_raster import PdfRasterError, PdfText, render_pdf
from app.tiler import validate_tiles


def _add_link(page, href: str, *, flags: int = 0, x: int = 5) -> None:
    raw = pdfium.raw
    annotation = raw.FPDFPage_CreateAnnot(page, raw.FPDF_ANNOT_LINK)
    assert annotation
    try:
        rect = raw.FS_RECTF(left=x, top=20, right=x + 40, bottom=5)
        assert raw.FPDFAnnot_SetRect(annotation, rect)
        assert raw.FPDFAnnot_SetFlags(annotation, flags)
        assert raw.FPDFAnnot_SetURI(annotation, href.encode("utf-8"))
    finally:
        raw.FPDFPage_CloseAnnot(annotation)


def _document(
    *,
    pages: int = 2,
    width: int = 120,
    height: int = 240,
    links: list[tuple[int, str]] | None = None,
) -> bytes:
    """Red portrait followed by blue rotated landscape, then blank pages."""
    output = io.BytesIO()
    with pdfium.PdfDocument.new() as doc:
        for index in range(pages):
            with closing(doc.new_page(width, height)) as page:
                if index < 2:
                    rect = pdfium.raw.FPDFPageObj_CreateNewRect(0, 0, width, height)
                    rgb = (255, 0, 0) if index == 0 else (0, 0, 255)
                    pdfium.raw.FPDFPageObj_SetFillColor(rect, *rgb, 255)
                    pdfium.raw.FPDFPath_SetDrawMode(rect, pdfium.raw.FPDF_FILLMODE_ALTERNATE, 0)
                    page.insert_obj(pdfium.PdfObject(rect))
                    if index == 1:
                        page.set_rotation(90)
                    page.gen_content()
                for page_number, href in links or ():
                    if page_number == index + 1:
                        _add_link(page, href)
        doc.save(output)
    return output.getvalue()


def written(*pages: str, language: str = "") -> bytes:
    """A document with one line of text on each page."""
    raw, output = pdfium.raw, io.BytesIO()

    def wide(text):
        return (ctypes.c_ushort * (len(text) + 1))(*map(ord, text), 0)

    with pdfium.PdfDocument.new() as doc:
        for text in pages:
            with closing(doc.new_page(600, 800)) as page:
                line = raw.FPDFPageObj_NewTextObj(doc, b"Helvetica", 8)
                assert raw.FPDFText_SetText(line, wide(text))
                raw.FPDFPageObj_Transform(line, 1, 0, 0, 1, 20, 700)
                page.insert_obj(pdfium.PdfObject(line))
                page.gen_content()
        if language:
            assert raw.FPDFCatalog_SetLanguage(doc, wide(language))
        doc.save(output)
    return output.getvalue()


async def test_text_and_language_of_a_document():
    text = PdfText()
    plain = written("Die Türme am Meer", "x" * 3000, language="de-DE")
    tiles = await render_pdf(plain, long_side_px=320, text=text)
    assert text == PdfText("de-DE", ["Die Türme am Meer", "x" * 2000])
    assert await render_pdf(plain, long_side_px=320) == tiles
    # A scan has neither, and an absurd language is none.
    text = PdfText()
    await render_pdf(_document(), long_side_px=320, text=text)
    assert text == PdfText("", ["", ""])
    text = PdfText()
    await render_pdf(written("a", language="x" * 99), long_side_px=320, text=text)
    assert text == PdfText("", ["a"])


async def test_twenty_pages_are_enough_to_tell_the_language():
    text = PdfText()
    await render_pdf(written(*["Meer"] * 41), long_side_px=64, text=text)
    assert [index for index, page in enumerate(text.pages) if page] == list(range(0, 41, 3))


async def test_real_pdf_pixels_rotation_offsets_and_progress():
    data = _document()
    progress = []
    tiles = await render_pdf(
        data, long_side_px=301, progress=lambda done, total: progress.append((done, total))
    )
    validate_tiles(tiles)
    assert progress == [(1, 2), (2, 2)]
    assert [(t.index, t.width, t.height) for t in tiles] == [(0, 151, 301), (1, 301, 151)]
    for tile, offset, rgb in zip(tiles, [0, 301], [[255, 0, 0], [0, 0, 255]], strict=True):
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert image(60, 60) == rgb
        assert tile.source_rect == (0, 0, tile.width, tile.height)
        assert tile.source_y_offset == tile.viewport_y_offset == tile.css_y_offset == offset
        assert tile.source_height == tile.css_height == tile.height
        assert tile.tile_to_source_px(30, 50) == (30, 50)
        assert tile.scale == tile.scale_x == tile.scale_y == 1.0
        assert tile.overlap_px == tile.top_overlap_px == tile.bottom_overlap_px == 0
        assert tile.top_overlap_sha256 is tile.bottom_overlap_sha256 is None
        assert f"PDF page {tile.index + 1} " in tile.coordinate_space
    assert await render_pdf(data, long_side_px=301) == tiles


async def test_ordered_uri_actions_only_from_visible_page_links():
    wanted = [
        (1, "https://example.org/report?year=2026#results"),
        (1, "appendix.pdf"),
        (2, "https://example.org/further-reading"),
    ]
    raw = pdfium.raw
    output = io.BytesIO()
    with pdfium.PdfDocument(_document(links=wanted)) as doc:
        with closing(doc[0]) as page:
            for flag in [
                raw.FPDF_ANNOT_FLAG_HIDDEN,
                raw.FPDF_ANNOT_FLAG_INVISIBLE,
                raw.FPDF_ANNOT_FLAG_NOVIEW,
            ]:
                _add_link(page, "https://example.org/hidden", flags=flag)
            _add_link(page, "https://example.org/offpage", x=200)
            _add_link(page, "https://example.org/" + "a" * pdf_raster.MAX_PDF_URI_BYTES)
            _add_link(page, "https://example.org/not-a-link-action")
            _add_link(page, "https://example.org/not-a-script-action")
        doc.save(output)
    data = output.getvalue()
    # Replace just the action dictionaries, keeping all cross-reference offsets intact.
    for suffix, action in [
        (b"link", b"/S/Launch/F(example.txt)"),
        (b"script", b"/S/JavaScript/JS(void 0)"),
    ]:
        original = b"/S/URI/Type/Action/URI(https://example.org/not-a-" + suffix + b"-action)"
        assert original in data
        data = data.replace(original, action.ljust(len(original)))
    links = []
    tiles = await render_pdf(data, long_side_px=64, links=links)
    assert len(tiles) == 2
    assert links == wanted


async def test_link_budget_spans_all_pages_and_never_truncates_a_uri():
    size = pdf_raster.MAX_PDF_URI_BYTES
    url = "https://example.org/".ljust(size, "x")
    data = _document(links=[(1, url)] * 40 + [(2, url)] * 40)
    links = []
    await render_pdf(data, long_side_px=64, links=links)
    capacity = pdf_raster.MAX_PDF_LINK_BYTES // (size + pdf_raster._URI_SIZE.size)
    assert links == [(1, url)] * 40 + [(2, url)] * (capacity - 40)


async def test_no_partial_links_if_link_count_exceeds_receiver_limit(monkeypatch):
    data = _document(links=[(1, "a.pdf"), (2, "b.pdf")])
    monkeypatch.setattr(pdf_raster, "MAX_PDF_LINKS", 1)
    links = []
    with pytest.raises(PdfRasterError, match="link count"):
        await render_pdf(data, long_side_px=64, links=links)
    assert links == []


@pytest.mark.parametrize(
    "data", [b"not a document", b"%PDF-1.7\ntruncated", b"%PDF-1.7\ninvalid xref\n%%EOF\n"]
)
async def test_refuse_malformed_pdf(data: bytes):
    with pytest.raises(PdfRasterError, match="Invalid or damaged PDF"):
        await render_pdf(data, long_side_px=320)


async def test_reject_encryption():
    # Declare password protection in the trailer, preserving the actual xref offsets.
    protection = b"/Encrypt<</Filter/Standard/V 1/R 2/O<%s>/U<%s>/P -4>>" % (b"0" * 64, b"0" * 64)
    data = _document().replace(b"trailer\r\n<<", b"trailer\r\n<<" + protection)
    with pytest.raises(PdfRasterError, match="Encrypted"):
        await render_pdf(data, long_side_px=320)


async def test_reject_page_count_and_geometry_before_rendering():
    for data, reason in [
        (_document(pages=pdf_raster.MAX_PDF_PAGES + 1), "page limit"),
        (_document(width=24_000), "dimensions"),
        (_document(width=1), "dimensions"),
    ]:
        with pytest.raises(PdfRasterError, match=reason):
            await render_pdf(data, long_side_px=320, progress=lambda *_: pytest.fail("late check"))


async def test_reject_over_budget_before_reading_page_body(monkeypatch):
    data = _document()
    with pytest.raises(PdfRasterError, match="long side"):
        await render_pdf(data, long_side_px=4097)
    monkeypatch.setattr(pdf_raster, "MAX_PDF_PNG_BYTES", 8)
    with pytest.raises(PdfRasterError, match="PNG byte limit"):
        await render_pdf(data, long_side_px=320)
    monkeypatch.setattr(pdf_raster, "MAX_PDF_BYTES", len(data) - 1)
    with pytest.raises(PdfRasterError, match="input byte limit"):
        await render_pdf(data, long_side_px=320)


async def test_cancel_during_startup_reaps_worker_and_strips_parent_secrets(monkeypatch):
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    release = asyncio.Event()
    workers = []
    monkeypatch.setenv("OCR_API_KEY", "test-secret")

    async def pause_after_spawn(*args, **kwargs):
        assert "OCR_API_KEY" not in kwargs["env"]
        process = await spawn(*args, **kwargs)
        workers.append(process)
        started.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", pause_after_spawn)
    task = asyncio.create_task(render_pdf(_document(), long_side_px=320))
    try:
        await asyncio.wait_for(started.wait(), 5)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert workers[0].returncode is not None


async def test_worker_deadline(monkeypatch):
    monkeypatch.setattr(pdf_raster, "_TIMEOUT_SECONDS", 0)
    with pytest.raises(PdfRasterError, match="timed out"):
        await render_pdf(_document(), long_side_px=320)
