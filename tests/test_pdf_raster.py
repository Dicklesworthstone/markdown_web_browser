"""Exercise PDF capture with in-memory documents and real isolated PDFium workers."""

from __future__ import annotations

import asyncio
import ctypes
import io
import sys
import time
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


def written(
    *pages: str,
    language: str = "",
    turned: int = 0,
    mode: int = 0,
    picture: float = 0,
    font: bytes = b"Helvetica",
    bold: str = "",
) -> bytes:
    """A document with these lines on its pages, and a picture over that share of their height."""
    raw, output = pdfium.raw, io.BytesIO()

    def wide(text):
        return (ctypes.c_ushort * (len(text) + 1))(*map(ord, text), 0)

    with pdfium.PdfDocument.new() as doc:
        for text in pages:
            with closing(doc.new_page(600, 800)) as page:
                for number, words in enumerate(text.split("\n")):
                    face = b"Helvetica-Bold" if words == bold else font
                    line = raw.FPDFPageObj_NewTextObj(doc, face, 8)
                    assert raw.FPDFText_SetText(line, wide(words))
                    assert raw.FPDFTextObj_SetTextRenderMode(line, mode)
                    raw.FPDFPageObj_Transform(line, 1, 0, 0, 1, 20, 700 - 10 * number)
                    page.insert_obj(pdfium.PdfObject(line))
                if picture:
                    image = pdfium.PdfImage.new(doc)
                    image.set_bitmap(pdfium.PdfBitmap.new_native(6, 8, 2))
                    image.set_matrix(pdfium.PdfMatrix().scale(600, 800 * picture))
                    page.insert_obj(image)
                page.set_rotation(turned)
                page.gen_content()
        if language:
            assert raw.FPDFCatalog_SetLanguage(doc, wide(language))
        doc.save(output)
    return output.getvalue()


async def _lines(data: bytes, side: int = 800) -> list[pdf_raster.PdfLine]:
    """Of the first page. At this size its points are the pixels of the picture."""
    text = PdfText()
    await render_pdf(data, long_side_px=side, text=text)
    return text.pages[0]


async def test_text_and_language_of_a_document():
    text = PdfText()
    plain = written("Die Türme am Meer", "x" * 3000, language="de-DE")
    tiles = await render_pdf(plain, long_side_px=320, text=text)
    assert text.language == "de-DE"
    assert [[line.text for line in page] for page in text.pages] == [
        ["Die Türme am Meer"],
        ["x" * 3000],
    ]
    assert text.sample() == "Die Türme am Meer\n" + "x" * 2000
    assert await render_pdf(plain, long_side_px=320) == tiles
    # A scan has neither, and an absurd language is none.
    text = PdfText()
    await render_pdf(_document(), long_side_px=320, text=text)
    assert text == PdfText("", [[], []]) and not text.sample().strip()
    text = PdfText()
    await render_pdf(written("a", language="x" * 99), long_side_px=320, text=text)
    assert (text.language, text.sample()) == ("", "a")


async def test_twenty_pages_are_enough_to_tell_the_language():
    text = PdfText()
    await render_pdf(written(*map(str, range(41))), long_side_px=64, text=text)
    assert text.sample().split() == [str(page) for page in range(0, 41, 3)]


async def test_lines_and_their_places_in_the_picture():
    first, second = await _lines(written("Die Leucht-\ntürme am Meer"))
    # PDFium joins these lines, as if the word weren't divided.
    assert (first.text, second.text) == ("Die Leucht-", "türme am Meer")
    assert first.left in (20, 21) and 90 <= first.top < first.bottom <= 102
    assert second.top in range(first.top + 9, first.top + 12) and second.right > first.right
    assert first.drawn and second.drawn
    assert (first.size, first.bold) == (8, False)
    # Twice the size, and a page that is turned to the right.
    [large] = await _lines(written("Die Leucht", font=b"Helvetica-Bold"), side=1600)
    assert large.left in (40, 41) and 180 <= large.top < large.bottom <= 204
    assert (large.size, large.bold) == (16, True)
    [turned] = await _lines(written("Die Leucht", turned=90))
    assert turned.top in (20, 21) and 698 <= turned.left < turned.right <= 710
    assert turned.size == 8
    assert turned.sideways and not first.sideways and not large.sideways


@pytest.mark.parametrize(
    ("changes", "drawn"),
    [
        ({"mode": 3}, False),
        # Some programs put what they read in a scan under its picture.
        ({"picture": 1}, False),
        ({"picture": 0.4}, True),  # only the lower part of the page
    ],
)
async def test_text_that_nobody_sees_is_marked(changes, drawn):
    [line] = await _lines(written("Die Türme", **changes))
    assert (line.text, line.drawn) == ("Die Türme", drawn)


@pytest.mark.parametrize(
    "data",
    [
        b"{",
        b"[[1, 2, 3, 4]]",
        b'[[1, 2, 3, 4, "a", 8.0, false, 1]]',
        b'[[1, 2, 3, 4, "a", 8.0, 0, true]]',
        b'[[1, 2, 3, 4, "a", NaN, false, true]]',
        b'[[1, 2, 3, 4, "a", "8", false, true]]',
        b"[[1, 2, 3, 4, 5, 8.0, false, true]]",
        b'[[1, 2, 3, 4.5, "a", 8.0, false, true]]',
        b'[[1, 2, 3, 99999999999, "a", 8.0, false, true]]',
        b'[[1, 2, 3, 4, "\\ud800", 8.0, false, true]]',
        b'[[1, 2, 3, 4, "a", 8.0, false, true, -1, false]]',
        b'[[1, 2, 3, 4, "a", 8.0, false, true, 1, 0]]',
        b'[[1, 2, 3, 4, "a", 8.0, false, true, 1, false, "no"]]',
        b"[" * 100_000,
    ],
)
def test_lines_of_a_broken_process_are_refused(data):
    with pytest.raises(PdfRasterError, match="Invalid PDF text"):
        pdf_raster._lines(data)
    assert pdf_raster._lines(b'[[1, 2, 3, 4, "a", 8.0, false, true, 2, false]]') == [
        (1, 2, 3, 4, "a", 8.0, False, True, 2, False, False)
    ]


def _pdf(*objects: str) -> bytes:
    """A document from its objects, the first of which is its catalog."""
    data, places = b"%PDF-1.7\n", []
    for number, text in enumerate(objects, 1):
        places.append(len(data))
        data += f"{number} 0 obj\n{text}\nendobj\n".encode("latin-1")
    table = "".join(f"{place:010} 00000 n \n" for place in places)
    size = f"0 {len(objects) + 1}"
    end = f"xref\n{size}\n0000000000 65535 f \n{table}trailer\n<</Root 1 0 R/Size {size[2:]}>>\n"
    return data + f"{end}startxref\n{len(data)}\n%%EOF".encode()


def _stream(text: str, entries: str = "") -> str:
    return f"<<{entries}/Length {len(text)}>>\nstream\n{text}\nendstream"


async def test_bookmarks_and_the_scale_of_a_figure():
    lines = ["The Tower", "1 The Tower", "It is old.", "A very long", "heading", "See The Tower"]
    written_ = "BT /F 8 Tf 20 700 Td 10 TL " + " ".join(f"({line}) Tj T*" for line in lines)
    fonts = "/Resources<</Font<</F 5 0 R>>/XObject<</X 6 0 R>>>>"
    data = _pdf(
        "<</Type/Catalog/Pages 2 0 R/Outlines 7 0 R>>",
        "<</Type/Pages/Kids[3 0 R]/Count 1>>",
        f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents 4 0 R{fonts}>>",
        _stream(f"{written_} ET q .5 0 0 .5 20 400 cm /X Do Q"),
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        _stream(
            "BT /F 16 Tf (In a figure) Tj ET",
            f"/Type/XObject/Subtype/Form/BBox[0 0 600 800]{fonts.replace('/XObject<</X 6 0 R>>', '')}",
        ),
        "<</First 8 0 R/Last 8 0 R/Count 3>>",
        # It points to the second of two lines that could be meant.
        "<</Title(The Tower)/Parent 7 0 R/First 9 0 R/Last 10 0 R/Count 2/Dest[3 0 R/XYZ 0 698 0]>>",
        "<</Title(A very long heading)/Parent 8 0 R/Next 10 0 R/Dest[3 0 R/Fit]>>",
        "<</Title(Something else)/Parent 8 0 R/Prev 9 0 R/Dest[3 0 R/Fit]>>",
    )
    found = {line.text: line for line in await _lines(data)}
    assert [(text, line.heading, line.continued) for text, line in found.items()] == [
        ("The Tower", 0, False),
        ("1 The Tower", 1, False),
        ("It is old.", 0, False),
        ("A very long", 2, False),
        ("heading", 2, True),
        ("See The Tower", 0, False),
        ("In a figure", 0, False),
    ]
    assert {line.size for line in found.values()} == {8}


async def test_a_long_document_may_take_longer_than_a_page(tmp_path, monkeypatch):
    """Here a page arrives every half second, and the limit is three seconds."""
    picture = pyvips.Image.black(1, 1, bands=3).copy(interpretation="srgb")
    worker = tmp_path / "slow"
    worker.write_text(
        f"#!{sys.executable}\n"
        "import hashlib, struct, sys, time\n"
        f"png = {picture.pngsave_buffer()!r}\n"
        "sys.stdin.buffer.read()\n"
        "sys.stdout.buffer.write(struct.pack('!I16s', 8, b''))\n"
        "for _ in range(8):\n"
        "    time.sleep(0.5)\n"
        f"    head = struct.pack({pdf_raster._PAGE.format!r}, 1, 1, len(png), "
        "hashlib.sha256(png).digest(), 0, 0)\n"
        "    sys.stdout.buffer.write(head + png)\n"
        "    sys.stdout.buffer.flush()\n"
    )
    worker.chmod(0o700)
    monkeypatch.setattr(pdf_raster.sys, "executable", str(worker))
    monkeypatch.setattr(pdf_raster, "_TIMEOUT_SECONDS", 3)
    began = time.monotonic()
    assert len(await render_pdf(written("a"), long_side_px=1)) == 8
    assert time.monotonic() - began > 3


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
