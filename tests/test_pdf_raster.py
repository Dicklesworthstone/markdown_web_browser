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
    assert text == PdfText("", [[], []], [[], []]) and not text.sample().strip()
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
        pdf_raster._checked(b"[%b, []]" % data)
    lines = b'[[1, 2, 3, 4, "a", 8.0, false, true, 2, false]]'
    assert pdf_raster._checked(b"[%b, []]" % lines) == (
        [(1, 2, 3, 4, "a", 8.0, False, True, 2, False, False)],
        [],
    )


@pytest.mark.parametrize(
    "data",
    [
        b"[[1, 2, 3, 4]]",
        b"[[1, 2, 3, 4, []]]",
        b'[[1, 2, 3, 4, [[[1, 2, 3, 4, "a"], null]]]]',  # one row
        b'[[1, 2, 3, 4, [[[1, 2, 3, 4, "a"]], [null]]]]',  # one column
        b'[[1, 2, 3, 4, [[[1, 2, 3, 4, "a"], null], [null]]]]',
        b'[[1, 2, 3.5, 4, [[[1, 2, 3, 4, "a"], null], [null, null]]]]',
        b'[[1, 2, 3, 4, [[[1, 2, 3, 99999999999, "a"], null], [null, null]]]]',
        b'[[1, 2, 3, 4, [[[1, 2, 3, "a"], null], [null, null]]]]',
        b"[[1, 2, 3, 4, [[[1, 2, 3, 4, 5], null], [null, null]]]]",
        b'[[1, 2, 3, 4, [[[1, 2, 3, 4, "\\ud800"], null], [null, null]]]]',
    ],
)
def test_tables_of_a_broken_process_are_refused(data):
    with pytest.raises(PdfRasterError, match="Invalid PDF text"):
        pdf_raster._checked(b"[[], %b]" % data)
    good = b'[[1, 2, 3, 4, [[[1, 2, 3, 4, "a"], null], [null, [5, 6, 7, 8, "b"]]]]]'
    _, [table] = pdf_raster._checked(b"[[], %b]" % good)
    assert table == (1, 2, 3, 4, [[(1, 2, 3, 4, "a"), None], [None, (5, 6, 7, 8, "b")]])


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


def drawn(words, rules=(), entries: str = "/MediaBox[0 0 600 800]", first: str = "") -> bytes:
    """A page with words (left, distance from the top, text) and lines (left, top, right, bottom)."""
    content = [first]
    for left, top, text, *turned in words:
        a, b, c, d = turned or (1, 0, 0, 1)
        content.append(f"BT /F 10 Tf {a} {b} {c} {d} {left} {800 - top} Tm ({text}) Tj ET")
    content += [f"{a} {800 - b} m {c} {800 - d} l S" for a, b, c, d in rules]
    return _pdf(
        "<</Type/Catalog/Pages 2 0 R>>",
        "<</Type/Pages/Kids[3 0 R]/Count 1>>",
        f"<</Type/Page/Parent 2 0 R{entries}/Contents 4 0 R/Resources<</Font<</F 5 0 R>>>>>>",
        _stream("\n".join(content)),
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>",
    )


async def _tables(data: bytes) -> list[list[list[str]]]:
    text = PdfText()
    await render_pdf(data, long_side_px=800, text=text)
    return [
        [[cell.text if cell else "" for cell in row] for row in table.rows]
        for table in text.tables[0]
    ]


def _row(top: float, *cells: str) -> list[tuple[float, float, str]]:
    return [(50 + 120 * n, top, cell) for n, cell in enumerate(cells) if cell]


TOWERS = [
    *_row(100, "Tower", "Height", "Light", "Built"),
    *_row(120, "Kiel", "24 m", "17 nm", "1864"),
    *_row(135, "Hiddensee", "28 m", "", "1888"),
    *_row(150, "Amrum", "64 m", "23 nm", "1875"),
]
_X = (50, 110, 170, 230, 290)
TOWER_LINES = [(50, 88, 500, 88), (50, 106, 500, 106), (50, 156, 500, 156)]
TOWER_ROWS = [
    ["Tower", "Height", "Light", "Built"],
    ["Kiel", "24 m", "17 nm", "1864"],
    ["Hiddensee", "28 m", "", "1888"],
    ["Amrum", "64 m", "23 nm", "1875"],
]


async def test_a_table_and_its_place_in_the_picture():
    text = PdfText()
    around = [(50, 60, "Towers at the coast"), (50, 200, "They are all still in use.")]
    await render_pdf(drawn([*around, *TOWERS], TOWER_LINES), long_side_px=1600, text=text)
    [[table]] = text.tables
    assert [[cell.text if cell else "" for cell in row] for row in table.rows] == TOWER_ROWS
    # Twice the size of the page.
    assert table.left in range(98, 103) and table.right in range(998, 1003)
    assert table.top in range(174, 179) and table.bottom in range(310, 316)
    height = table.rows[2][1]
    assert height and height.left in range(338, 344) and height.right in range(375, 390)
    assert 245 <= height.top < 270 <= height.bottom <= 280
    # The lines of the page still have all of it.
    assert "Hiddensee" in " ".join(line.text for line in text.pages[0])


@pytest.mark.parametrize(
    ("words", "rules", "expected"),
    [
        pytest.param(
            [
                *_row(100, "", "Visitors", "", "Cost"),
                *_row(115, "Tower", "2025", "2026", "in euros"),
                *_row(135, "Kiel", "1,200", "1,500", "3.50"),
                *_row(150, "Amrum", "900", "", "4.00"),
            ],
            [(50, 88, 500, 88), (165, 104, 380, 104), (50, 121, 500, 121), (50, 156, 500, 156)],
            [
                ["Tower", "Visitors 2025", "Visitors 2026", "Cost in euros"],
                ["Kiel", "1,200", "1,500", "3.50"],
                ["Amrum", "900", "", "4.00"],
            ],
            id="a name over two columns, and one in two lines",
        ),
        pytest.param(
            [
                *_row(100, "Part", "What it is for"),
                *_row(120, "Lamp", "It gives the light that a ship"),
                *_row(132, "", "can see from far away"),
                *_row(152, "Stairs and", "To go up to the"),
                *_row(164, "the door", "lamp"),
            ],
            [
                *((50, y, 400, y) for y in (88, 106, 138, 170)),
                *((x, 88, x, 170) for x in (50, 165, 400)),
            ],
            [
                ["Part", "What it is for"],
                ["Lamp", "It gives the light that a ship can see from far away"],
                ["Stairs and the door", "To go up to the lamp"],
            ],
            id="cells with several lines between the lines of the table",
        ),
        pytest.param(
            [
                (82, 100, "Size"),
                (243, 100, "Light at night"),
                *((x, 120, name) for x, name in zip(_X, ["High", "Wide", "Far", "Sea", "Land"])),
                *((x, 140, str(x)) for x in _X),
                *((x, 155, str(x + 1)) for x in _X),
            ],
            [(50, y, 340, y) for y in (88, 106, 126, 161)],
            [
                ["Size High", "Size Wide", "Far", "Light at night Sea", "Light at night Land"],
                [str(x) for x in _X],
                [str(x + 1) for x in _X],
            ],
            id="a line below all titles doesn't tell which columns they are over",
        ),
        pytest.param(
            [
                *_row(100, "Language", "Tower", "Light"),
                *_row(120, "", "Kiel", "17"),
                *_row(135, "German", "Amrum", "23"),
                *_row(150, "", "Sylt", "20"),
                *_row(170, "", "Marken", "9"),
                *_row(185, "Dutch", "Texel", "29"),
                *_row(200, "", "Urk", "18"),
            ],
            [
                *((50, y, 330, y) for y in (88, 106, 156, 206)),
                (160, 88, 160, 206),
            ],
            [
                ["Language", "Tower", "Light"],
                ["German", "Kiel", "17"],
                ["", "Amrum", "23"],
                ["", "Sylt", "20"],
                ["Dutch", "Marken", "9"],
                ["", "Texel", "29"],
                ["", "Urk", "18"],
            ],
            id="a name in the middle of its rows",
        ),
        pytest.param(
            [
                *_row(100, "Model", "Cost"),
                *_row(120, "Base", "2.3 \xb7 10"),
                (170 + 31.2, 116, "19", 0.6, 0, 0, 0.6),
                *_row(135, "Big", "1.4 \xb7 10"),
                (170 + 31.2, 131, "20", 0.6, 0, 0, 0.6),
            ],
            [(50, 88, 300, 88), (50, 106, 300, 106), (50, 141, 300, 141)],
            [["Model", "Cost"], ["Base", "2.3 \xb7 10^19"], ["Big", "1.4 \xb7 10^20"]],
            id="raised digits",
        ),
        pytest.param(
            [
                (50, 100, "For a light of this kind:"),
                (250, 100, "Ask:"),
                *(
                    (50, 120 + 15 * n, f"{n + 1}. {text}")
                    for n, text in enumerate(["Tower", "Ship", "Buoy", "Pier", "Bridge"])
                ),
                *(
                    (250, 120 + 15 * n, f"The {text}")
                    for n, text in enumerate(["keeper", "captain", "office", "harbor", "city"])
                ),
            ],
            [(50, 88, 400, 88), (50, 106, 400, 106), (50, 186, 400, 186)],
            [
                ["For a light of this kind:", "Ask:"],
                ["1. Tower", "The keeper"],
                ["2. Ship", "The captain"],
                ["3. Buoy", "The office"],
                ["4. Pier", "The harbor"],
                ["5. Bridge", "The city"],
            ],
            id="numbered rows, which a program has too",
        ),
        pytest.param(
            [
                *_row(100, "Tower", "Light"),
                *_row(120, "Germany"),
                *((62 if n == 50 else n, *more) for n, *more in _row(135, "with a red", "17")),
                *_row(150, "Denmark"),
                *((62 if n == 50 else n, *more) for n, *more in _row(165, "with a tall", "9")),
            ],
            [(50, 88, 300, 88), (50, 106, 300, 106), (50, 171, 300, 171)],
            [
                ["Tower", "Light"],
                ["Germany", ""],
                ["with a red", "17"],
                ["Denmark", ""],
                ["with a tall", "9"],
            ],
            id="a title of a group of rows begins left of the row above it",
        ),
        pytest.param(
            [
                *_row(100, "Tower", "Light", "What it is for"),
                *_row(125, "Kiel", "17", "It shows ships the way into the harbor and warns them"),
                *_row(150, "Amrum", "23", "The tallest"),
                *_row(175, "Sylt", "20", "Works by itself"),
                (50, 230, "All of them can be visited in summer."),
            ],
            [(50, 108, 550, 108)],
            [
                ["Tower", "Light", "What it is for"],
                ["Kiel", "17", "It shows ships the way into the harbor and warns them"],
                ["Amrum", "23", "The tallest"],
                ["Sylt", "20", "Works by itself"],
            ],
            id="only a line below the names, and much space between the rows",
        ),
        pytest.param(
            [
                *_row(100, "Assets", "Change", "Total"),
                *((50, 120 + 15 * n, name) for n, name in enumerate(["Gold", "Loans", "Coins"])),
                *((170, 120 + 15 * n, sign) for n, sign in enumerate("+-+")),
                *((205, 120 + 15 * n, value) for n, value in enumerate(["93", "15", "27"])),
                *((290, 120 + 15 * n, "$") for n in range(3)),
                *((330, 120 + 15 * n, value) for n, value in enumerate(["1,104", "1,520", "18"])),
            ],
            [(50, 88, 400, 88), (50, 106, 400, 106), (50, 156, 400, 156)],
            [
                ["Assets", "Change", "Total"],
                ["Gold", "+93", "$1,104"],
                ["Loans", "-15", "$1,520"],
                ["Coins", "+27", "$18"],
            ],
            id="signs at the other end of the column than their values",
        ),
        pytest.param(
            [
                (189, 100, "2025"),
                (309, 100, "2026"),
                *((x, 114, name) for x, name in zip((163, 223, 283, 343), ["Q1", "Q2"] * 2)),
                (50, 130, "Oil"),
                (50, 145, "Gas"),
                *((182 + 60 * n, 130, f"{n}.5") for n in range(4)),
                *((182 + 60 * n, 145, f"{n}.7") for n in range(3)),
                (193, 160, "-"),
                *((253 + 60 * n, 160, "-") for n in range(3)),
                (50, 160, "Coal"),
            ],
            [
                (50, 88, 380, 88),
                (140, 103, 380, 103),
                (50, 118, 380, 118),
                (50, 166, 380, 166),
                *((x, 88, x, 118) for x in (140, 260)),
                *((x, 103, x, 118) for x in (200, 320)),
            ],
            [
                ["", "2025 Q1", "2025 Q2", "2026 Q1", "2026 Q2"],
                ["Oil", "0.5", "1.5", "2.5", "3.5"],
                ["Gas", "0.7", "1.7", "2.7", ""],
                ["Coal", "-", "-", "-", "-"],
            ],
            id="lines between the names tell where columns and their titles end",
        ),
        pytest.param(
            [
                (50, 106, "Bank"),
                (172, 106, "Minneapolis"),
                (273, 100, "Kansas"),
                (281, 112, "City"),
                (366, 106, "Dallas"),
                (458, 100, "San"),
                (446, 112, "Francisco"),
                *((50, 126 + 15 * n, name) for n, name in enumerate(["Coin", "Swaps", "Due"])),
                *((x, 126, value) for x, value in ((233, "48"), (323, "90"))),
                *((x, 126, value) for x, value in ((407, "108"), (492, "196"))),
                *((x, 141, value) for x, value in ((238, "2"), (328, "5"))),
                *((x, 141, value) for x, value in ((413, "10"), (498, "41"))),
                *((x, 156, sign) for x, sign in ((153, "+"), (247, "+"), (337, "-"), (427, "-"))),
                *((x, 156, value) for x, value in ((219, "7,953"), (303, "20,056"))),
                *((x, 156, value) for x, value in ((399, "4,927"), (478, "29,222"))),
            ],
            [
                *((50, y, 510, y) for y in (88, 120, 182)),
                *((x, 88, x, 182) for x in (150, 245, 335, 425)),
            ],
            [
                ["Bank", "Minneapolis", "Kansas City", "Dallas", "San Francisco"],
                ["Coin", "48", "90", "108", "196"],
                ["Swaps", "2", "5", "10", "41"],
                ["Due", "+7,953", "+20,056", "-4,927", "-29,222"],
            ],
            id="a sign beside the line behind another value, and names in two lines",
        ),
        pytest.param(
            [
                (50, 82, "Table 3. Growth by kind"),
                *((x, 109, name) for x, name in ((50, "Kind"), (110, "Value"), (424, "Nov."))),
                (200, 101, "Yearly"),
                (332, 101, "Rate"),
                *((160 + 40 * n, 118, f"{2023 + n}") for n in range(3)),
                *((290 + 40 * n, 118, f"Q{1 + n}") for n in range(3)),
                *((50, 135 + 15 * n, kind) for n, kind in enumerate(["Crude", "Primary", "Done"])),
                *(
                    (x, 135 + 15 * n, f"{n}.{column}")
                    for column, x in enumerate((114, 164, 204, 244, 290, 330, 370, 428), 1)
                    for n in range(3)
                ),
            ],
            [
                *((50, y, 460, y) for y in (70, 88, 123, 173)),
                (150, 106, 410, 106),
                *((x, 88, x, 173) for x in (150, 280, 410)),
            ],
            [
                [
                    *("Kind", "Value", "Yearly 2023", "Yearly 2024", "Yearly 2025"),
                    *("Rate Q1", "Rate Q2", "Rate Q3", "Nov."),
                ],
                ["Crude", *(f"0.{n}" for n in range(1, 9))],
                ["Primary", *(f"1.{n}" for n in range(1, 9))],
                ["Done", *(f"2.{n}" for n in range(1, 9))],
            ],
            id="years below a line that leaves out some columns are names too",
        ),
        pytest.param(
            [
                *_row(100, "Country", "Output"),
                (205, 100, "Loss"),
                *(
                    word
                    for n, (name, value, loss) in enumerate(
                        [("Kuwait", "560", "-"), ("Oman", "100", "-"), ("Iran", "390", "49")]
                    )
                    for word in (
                        *_row(120 + 20 * n, name, value),
                        (212, 120 + 20 * n, loss),
                        (240, 120 + 20 * n, "1.5"),
                    )
                ),
                (240, 100, "Share"),
            ],
            [
                *((a, 106, b, 106) for a, b in ((50, 160), (163, 200), (203, 300))),
                *((50, y, 300, y) for y in (126, 146, 166)),
            ],
            [
                ["Country", "Output", "Loss", "Share"],
                ["Kuwait", "560", "-", "1.5"],
                ["Oman", "100", "-", "1.5"],
                ["Iran", "390", "49", "1.5"],
            ],
            id="a hyphen for no value, and a line below the names with gaps",
        ),
        pytest.param(
            [
                *_row(100, "Harbor", "Tide"),
                *_row(120, "Kiel", "+"),
                *_row(135, "Husum", "-"),
                *_row(150, "Emden", "+"),
                *((205, y, text) for y, text in ((100, "Depth"), (120, "3.5"), (135, "1.8"))),
                (205, 150, "9.2"),
            ],
            [*((50, y, 250, y) for y in (88, 106, 156)), *((x, 88, x, 156) for x in (160, 198))],
            [
                ["Harbor", "Tide", "Depth"],
                ["Kiel", "+", "3.5"],
                ["Husum", "-", "1.8"],
                ["Emden", "+", "9.2"],
            ],
            id="a line keeps signs and values apart",
        ),
    ],
)
async def test_columns_and_rows_of_a_table(words, rules, expected):
    assert await _tables(drawn(words, rules)) == [expected]


@pytest.mark.parametrize(
    ("words", "rules", "first"),
    [
        pytest.param(TOWERS, [], "", id="no lines"),
        pytest.param(TOWERS, TOWER_LINES, "3 Tr", id="nobody sees the words"),
        pytest.param(
            [
                (50, 100, "A box has lines above and below it, but what it has"),
                (50, 115, "inside are only sentences that go on in the next line"),
                (50, 130, "until they end."),
            ],
            [(50, 88, 400, 88), (50, 136, 400, 136)],
            "",
            id="sentences between two lines",
        ),
        pytest.param(
            [
                *((30, 100 + 40 * n, str(100 - 20 * n)) for n in range(5)),
                *((60 + 80 * n, 290, str(2020 + n)) for n in range(5)),
            ],
            [
                *((55, 97 + 40 * n, 450, 97 + 40 * n) for n in range(5)),
                *((60 + 80 * n, 250 - 30 * n, 140 + 80 * n, 220 - 30 * n) for n in range(4)),
            ],
            "",
            id="a chart",
        ),
        pytest.param(
            [
                *((50, 120 + 14 * n, f"{n + 1}:") for n in range(4)),
                *((70, 120 + 14 * n, f"let x be the value of f at {n}") for n in range(4)),
                (50, 100, "Algorithm 1 How to light the lamp"),
            ],
            [(50, 88, 400, 88), (50, 106, 400, 106), (50, 168, 400, 168)],
            "",
            id="a program with numbered lines",
        ),
        pytest.param(
            [
                (50, 100, "Input:"),
                (100, 100, "a tower"),
                *((50, 120 + 14 * n, str(n + 1)) for n in range(5)),
                *((100, 120 + 14 * n, f"light = {text}") for n, text in enumerate("abcde")),
            ],
            [(50, 88, 300, 88), (50, 106, 300, 106), (50, 182, 300, 182)],
            "",
            id="a program that begins with its input",
        ),
        pytest.param(
            [
                (60, 100, "Plan of the tower"),
                *((60, 120 + 15 * n, name) for n, name in enumerate(["Door", "Lamp", "Roof"])),
                (260, 100, "High"),
                (340, 100, "Wide"),
                *((260, 120 + 15 * n, f"{n + 1}.5") for n in range(3)),
                *((340, 120 + 15 * n, f"{n + 2}.1") for n in range(3)),
            ],
            [
                *((50, y, 400, y) for y in (88, 106, 156)),
                *((250, y, 400, y) for y in (126, 141)),
                *((100 + 20 * n, 110, 110 + 20 * n, 150) for n in range(6)),
            ],
            "",
            id="two columns of something with a drawing",
        ),
    ],
)
async def test_what_is_no_table(words, rules, first):
    assert await _tables(drawn(words, rules, first=first)) == []


@pytest.mark.parametrize(
    ("turned", "matrix", "box"),
    [
        (90, "0 1 -1 0 800 0 cm", "0 0 800 600"),
        (180, "-1 0 0 -1 600 800 cm", "0 0 600 800"),
        (270, "0 -1 1 0 0 600 cm", "0 0 800 600"),
        # Only a part of the page is shown, and its corner isn't at 0.
        (0, "1 0 0 1 300 -40 cm", "320 300 840 760"),
    ],
)
async def test_tables_of_a_page_that_is_stored_differently(turned, matrix, box):
    entries = f"/MediaBox[{box}]/Rotate {turned}"
    assert await _tables(drawn(TOWERS, TOWER_LINES, entries, first=matrix)) == [TOWER_ROWS]


@pytest.mark.parametrize(
    ("color", "rows", "expected"),
    [
        ("0.9 g", (110, 140), [TOWER_ROWS]),
        ("1 g", (110, 140), []),
        ("0.9 g", (110,), []),  # That can be anything.
    ],
)
async def test_colored_rows_are_as_good_as_lines(color, rows, expected):
    boxes = (f"{x} {800 - y - 15} 225 15 re f" for y in rows for x in (50, 275))
    assert await _tables(drawn(TOWERS, first=" ".join([color, *boxes, "0 g"]))) == expected


async def test_color_in_a_table_with_lines_adds_no_rows():
    """It marks the best values there, not where a table is."""
    boxes = " ".join(f"{x} {800 - y - 15} 110 15 re f" for x in (165, 285) for y in (110, 140))
    data = drawn(TOWERS, TOWER_LINES, first=f"0.8 g {boxes} 0 g")
    assert await _tables(data) == [TOWER_ROWS]


@pytest.mark.parametrize("rows", [(682, 652), (668, 653)])
async def test_color_can_be_a_thick_line(rows):
    """It is as high as the row that it colors, and can be a little wider than the table."""
    bars = " ".join(f"45 {y} m 506 {y} l S" for y in rows)
    data = drawn(TOWERS, TOWER_LINES, first=f"q 0.8 G 14 w {bars} Q")
    assert await _tables(data) == [TOWER_ROWS]


@pytest.mark.parametrize(("color", "expected"), [("0 g", [TOWER_ROWS]), ("1 g", [])])
async def test_lines_can_be_pictures_of_one_pixel(color, expected):
    """That is how dvips and Ghostscript draw them. White ones can't be seen."""
    lines = (
        f"q {right - left} 0 0 0.8 {left} {800 - y} cm BI/W 1/H 1/IM true/BPC 1 ID @ EI Q"
        for left, y, right, _ in TOWER_LINES
    )
    pictures = " ".join([color, *lines, "0 g"])
    assert await _tables(drawn(TOWERS, first=pictures)) == expected


async def test_words_that_run_in_another_direction_are_not_in_the_columns():
    side, slanted = (0, 1, -1, 0), (0.7, 0.7, -0.7, 0.7)
    words = [*TOWERS, (40, 150, "Germany", *side), (470, 150, "draft", *slanted)]
    assert await _tables(drawn(words, TOWER_LINES)) == [TOWER_ROWS]
    # A table on its side isn't read, as Tesseract can't read it either.
    data = drawn(TOWERS, TOWER_LINES, "/MediaBox[0 0 600 800]/Rotate 90")
    assert await _tables(data) == []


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
