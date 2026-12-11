"""Exercise PDF capture with in-memory documents and real isolated PDFium workers."""

from __future__ import annotations

import asyncio
import io
from contextlib import closing

import pypdfium2 as pdfium
import pytest
import pyvips

from app import pdf_raster
from app.pdf_raster import PdfRasterError, render_pdf
from app.tiler import validate_tiles


def _document(*, pages: int = 2, width: int = 120, height: int = 240) -> bytes:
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
        doc.save(output)
    return output.getvalue()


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
