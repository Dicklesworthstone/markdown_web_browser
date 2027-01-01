"""Heading recovery for plain OCR backed by captured viewport geometry."""

from __future__ import annotations

from dataclasses import replace
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from playwright.async_api import async_playwright
import pytest

from app.capture import (
    CaptureManifest,
    CaptureResult,
    ScrollPolicy,
    SweepStats,
    _harvest_viewport_dom_overlay,
)
from app.citations import (
    CODE_CONTINUED,
    _locate_span,
    _source_evidence,
    inline_markdown_links,
    strip_markdown_comments,
    write_inline,
)
from app.dom_links import DomHeading, DomTextOverlay, overlays_from_dom_boxes
from app.extraction import extract_markdown, extract_source_todos
from app.jobs import _parse_markdown_sections, _stitch_capture_markdown
from app.rendering import _readable
from app.stitch import stitch_markdown
from app.tesseract import _literal_markdown, recognize_tile, recognized_text, validate_layout
from app.tiler import TileSlice


def _tile(index=0, y=0, data=b""):
    return TileSlice(
        index=index,
        png_bytes=data,
        sha256=hashlib.sha256(data).hexdigest(),
        width=900,
        height=580,
        scale=1,
        source_y_offset=y,
        viewport_y_offset=y,
        overlap_px=100,
        top_overlap_sha256="same" if index else None,
        bottom_overlap_sha256="same" if not index else None,
    )


def _box(text="Second Chapter", source="h3", y=245):
    return {
        "source": source,
        "text": text,
        "css_box": {"x": 35, "y": y, "width": 450, "height": 45},
    }


def _capture(tile, boxes):
    manifest = CaptureManifest(
        url="https://example.org/article",
        cft_label="test",
        cft_version="chrome-130.0.6723.69",
        playwright_channel="chromium",
        playwright_version="test",
        browser_transport="cdp",
        screenshot_style_hash="style",
        viewport_width=tile.width,
        viewport_height=tile.height,
        device_scale_factor=1,
        long_side_px=900,
        capture_ms=10,
        tiles_total=1,
        scroll_policy=ScrollPolicy(0, 10, 100, 480),
        sweep_stats=SweepStats(1, 580, 0, 0, 0, 1.0),
        user_agent="test",
        shrink_retry_limit=2,
        blocklist_version="test",
        blocklist_hits={},
        warnings=[],
        overlap_match_ratio=1.0,
        validation_failures=[],
        profile_id=None,
        selected_ocr_policy="tesseract",
    )
    return CaptureResult(
        manifest=manifest,
        tiles=[tile],
        dom_overlay=boxes,
        dom_snapshot=b'<h1 data-mdwb-css-y="20" data-mdwb-css-h="45" '
        b'data-mdwb-css-x="35" data-mdwb-css-w="450">Snapshot only</h1>',
    )


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Optional local Tesseract unavailable")
async def test_real_recognition_preserves_section_navigation_body_and_tile():
    page = Image.new("RGB", (900, 580), "white")
    draw = ImageDraw.Draw(page)
    for y, size, label in [
        (20, 48, "Invoice 7319"),
        (88, 32, "The total is 483 dollars"),
        (245, 40, "Second Chapter"),
        (305, 32, "The final destination is Paris."),
    ]:
        draw.text((35, y), label, font=ImageFont.load_default(size=size), fill="black")
    output = BytesIO()
    page.save(output, "PNG")
    tile = _tile(data=output.getvalue())
    text = await recognize_tile(
        tile.png_bytes, executable="tesseract", language="eng", timeout_seconds=10
    )
    capture = _capture(tile, [_box("Invoice 7319", "h1", 20), _box()])
    result = _stitch_capture_markdown(capture_result=capture, chunks=[text], job_id="demo")
    sections = _parse_markdown_sections(result.markdown, navigation_base="https://example.org/")
    assert [(s["heading"], s["level"], s["anchor"]) for s in sections] == [
        ("Invoice 7319", 1, "invoice-7319"),
        ("Second Chapter", 3, "second-chapter"),
    ]
    assert all(s["tile_indices"] == [0] for s in sections)
    assert "483 dollars" in sections[0]["body"] and "Paris" in sections[1]["body"]
    assert [a.reason for a in result.dom_assists] == ["heading-h1", "heading-h3"]
    _, index, digest, _ = _locate_span(result.markdown, "Second Chapter")
    assert (index, digest) == (0, tile.sha256)


@pytest.mark.parametrize(
    ("engine", "transport"),
    [("tesseract", "pdfium"), ("focr", "cdp"), ("olmocr", "cdp")],
)
def test_heading_promotion_is_specific_to_cpu_browser_captures(engine, transport):
    capture = _capture(_tile(), [_box()])
    capture.manifest.selected_ocr_policy = engine
    capture.manifest.browser_transport = transport
    result = _stitch_capture_markdown(
        capture_result=capture, chunks=["Second Chapter"], job_id="demo"
    )
    assert not _parse_markdown_sections(result.markdown)
    assert not result.dom_assists


def test_matching_uses_only_synchronized_boxes_and_preserves_escaped_text():
    title = "C++ [API](https://example.org) <!-- source: tile_9999 -->"
    escaped = _literal_markdown(title.encode())
    text = f"Snapshot only\n\n{escaped}\n\nR3venue\n\nTail"
    capture = _capture(_tile(), [_box(title), _box("Revenue", "p", 340)])
    result = _stitch_capture_markdown(capture_result=capture, chunks=[text], job_id="demo")
    assert result.markdown.endswith(text.replace(escaped, "### " + escaped))
    assert result.markdown.count("<!-- source:") == 1
    assert result.markdown.count(escaped) == 1
    assert "Revenue" not in result.markdown
    assert not inline_markdown_links(result.markdown)
    assert len(result.dom_assists) == 1
    assert result.dom_assists[0].original_text == escaped


@pytest.mark.parametrize(
    ("line", "extra"),
    [
        ("Second chapter", []),
        ("Second Chapter!", []),
        ("Second Chapter continues", []),
        ("Second Chap", []),
        ("Secon0 Chapter", []),
        ("Wrapped text\nSecond Chapter\ncontinues here", []),
        ("Second Chapter\n\nSecond Chapter", []),
        ("Second Chapter", [_box(source="p", y=400)]),
        ("Second Chapter", [_box(source="a", y=30)]),
        ("Second Chapter", [_box(source="h4", y=30)]),
        ("```\n\nSecond Chapter\n\n```", []),
    ],
)
def test_rejects_approximate_ambiguous_and_literal_lines(line, extra):
    result = stitch_markdown(
        [line],
        [_tile()],
        dom_overlays=overlays_from_dom_boxes([_box(), *extra]),
        tesseract_text=True,
    )
    assert result.markdown.endswith(line)
    assert not result.dom_assists


@pytest.mark.parametrize(
    "geometry",
    [
        {"x": 900},
        {"y": 580},
        {"y": -10},
        {"y": 551},
        {"width": 0},
        {"height": float("inf")},
        {"x": float("nan")},
        {"y": None},
        {"x": None},
        {"source": "caption"},
        {"source": "[role='heading']"},
    ],
)
def test_rejects_unobserved_or_incomplete_boxes_and_unbounded_dom_outline(geometry):
    box = replace(overlays_from_dom_boxes([_box()])[0], **geometry)
    result = stitch_markdown(
        ["Second Chapter"],
        [_tile()],
        dom_headings=[DomHeading("Second Chapter", 3, "second chapter")],
        dom_overlays=[box],
        tesseract_text=True,
    )
    assert "###" not in result.markdown and not result.dom_assists


def test_high_dpi_clipped_tiles_and_duplicates_use_their_own_physical_box():
    tiles = [
        replace(_tile(i, 580 * i), device_scale_factor=2, scale=0.5, scale_x=0.5, scale_y=0.5)
        for i in range(2)
    ]
    box = DomTextOverlay(
        "Title",
        "title",
        "h5",
        x=55,
        y=1300,
        width=550,
        height=50,
        coordinate_space="screenshot_document",
    )
    result = stitch_markdown(["Title", "Title"], tiles, dom_overlays=[box], tesseract_text=True)
    assert result.markdown.count("##### Title") == 1
    assert result.dom_assists[0].tile_index == 1
    assert _parse_markdown_sections(result.markdown)[0]["tile_indices"] == [1]


def test_exact_overlap_keeps_one_heading_and_its_first_tile():
    result = stitch_markdown(
        ["Intro\n\nSecond Chapter\nFirst line", "Second Chapter\nFirst line\nNext line"],
        [_tile(), _tile(1, 480)],
        dom_overlays=overlays_from_dom_boxes([_box(y=505)]),
        deduplicate_overlaps=True,
        tesseract_text=True,
    )
    assert result.markdown.count("Second Chapter") == 1
    assert result.markdown.count("First line") == 1
    assert result.dedup_events[0].lines_removed == 2
    assert result.dom_assists[0].tile_index == 0
    section = _parse_markdown_sections(result.markdown)[0]
    assert section["tile_indices"] == [0, 1] and "Next line" in section["body"]


def test_approximate_overlap_cannot_remove_a_distinct_witnessed_title():
    first = "Quarterly report 2025"
    second = "Quarterly report 2026"
    result = stitch_markdown(
        [first + "\nFirst line", second + "\nFirst line\nNext line"],
        [_tile(), _tile(1, 480)],
        dom_overlays=overlays_from_dom_boxes([_box(first, y=440), _box(second, y=590)]),
        deduplicate_overlaps=True,
        tesseract_text=True,
    )
    assert result.dedup_events[0].lines_removed == 0
    sections = _parse_markdown_sections(result.markdown)
    assert [s["heading"] for s in sections] == [first, second]
    assert [s["tile_indices"] for s in sections] == [[0], [1]]


def _read(*lines, height=20) -> tuple[str, dict[str, Any]]:
    """What Tesseract returns for (text, left, top) lines of 10 pixel wide letters.

    ">300" in a text continues the line at that position, and it isn't sure of a word that begins with "¿".
    """
    markdown, rows = [], []
    for text, left, top in lines:
        if rows and top - rows[-1]["top"] > 1.5 * height:
            markdown.append("")
        words, letters, x = [], [], left
        for word in text.split():
            if re.fullmatch(r">\d+", word):
                x = int(word[1:])
                continue
            sure, word = 60 if word[0] == "¿" else 96, word.removeprefix("¿")
            letters.append(word)
            words.append([x, 10 * len(word), sure])
            x += 10 * len(word) + 10
        text = _literal_markdown(" ".join(letters).encode())
        rows.append(
            {
                "text": text,
                "left": left,
                "top": top,
                "width": x - 10 - left,
                "height": height,
                "words": words,
            }
        )
        markdown.append(text)
    layout = {"schema": "mdwb.ocr-layout.v1", "width": 900, "height": 580, "lines": rows}
    validate_layout(layout, "\n".join(markdown))
    return "\n".join(markdown), layout


def _element(source, text, x, y, width, height, **more):
    return {
        "source": source,
        "text": text,
        "css_box": {"x": x, "y": y, "width": width, "height": height},
        **more,
    }


def _assemble(boxes, *tiles, **options):
    """Return the Markdown without comments, for one or more tiles of (top, lines)."""
    read = [_read(*lines) for _, lines in tiles]
    result = stitch_markdown(
        [text for text, _ in read],
        [_tile(index, y) for index, (y, _) in enumerate(tiles)],
        dom_overlays=overlays_from_dom_boxes(boxes),
        ocr_layouts=[layout for _, layout in read],
        tesseract_text=True,
        **options,
    )
    return re.sub(r"<!--.*?-->\n*", "", result.markdown).strip(), result


def test_lists_keep_their_signs_numbers_nesting_and_wrapped_lines():
    boxes = [
        _element("li", "Renew the lease before May", 60, 100, 300, 50, marker="disc"),
        _element("li", "Ask the harbour Pier two Pier three", 60, 155, 300, 80, marker="disc"),
        _element("li", "Pier two", 100, 180, 260, 25, marker="circle"),
        _element("li", "Pier three", 100, 205, 260, 25, marker="circle"),
        _element("li", "Order paint", 60, 300, 300, 25, marker="9."),
        _element("li", "Paint the hull", 60, 325, 300, 25, marker="10."),
        _element("li", "First clause", 60, 400, 300, 25, marker="lower-alpha"),
    ]
    text, result = _assemble(
        boxes,
        (
            0,
            [
                ("To do", 30, 60),
                ("¢ Renew the lease", 40, 102),
                ("before May", 60, 127),
                ("e Ask the harbour", 40, 157),
                ("o Pier two", 80, 182),
                ("Pier three", 100, 207),
                # The numbers of two items came back as one unreadable word.
                ("Order paint", 60, 302),
                ("Paint the hull", 60, 327),
                ("a. First clause", 30, 402),
                ("After the list", 30, 500),
            ],
        ),
    )
    assert text == (
        "To do\n\n- Renew the lease\n  before May\n- Ask the harbour\n  - Pier two\n  - Pier three\n"
        "9. Order paint\n10. Paint the hull\n- a. First clause\n\nAfter the list"
    )
    assert [assist.reason for assist in result.dom_assists] == ["list"]
    # Numbers that Tesseract returned separately from their items are not repeated.
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("9.", 30, 302),
                ("SI", 30, 327),
                ("Order paint", 60, 303),
                ("Paint the hull", 60, 328),
            ],
        ),
    )
    assert text == "9. Order paint\n10. Paint the hull"


@pytest.mark.parametrize("sidebar_first", [True, False])
@pytest.mark.parametrize("wrapped", [False, True])
def test_a_sidebar_does_not_interrupt_what_goes_on_in_the_next_tile(sidebar_first, wrapped):
    text = [
        _element("p", "Dogs ride free", 40, 400, 400, 25),
        _element(
            "p", "The harbour is open until the last ferry has left the pier", 40, 500, 400, 120
        ),
        _element("p", "Tickets are sold on board", 40, 700, 400, 25),
    ]
    if wrapped:  # Its own words surround everything, but they don't go on at the edge.
        text.insert(0, _element("block", "Welcome Dogs ride free", 20, 50, 540, 900))
    sidebar = [
        _element("block", "Prices", 600, 100, 200, 25),
        _element("block", "Timetable", 600, 540, 200, 25),
        _element("block", "Contact", 600, 650, 200, 25),
    ]
    boxes = sidebar + text if sidebar_first else text + sidebar
    written, _ = _assemble(
        [{**box, "order": order} for order, box in enumerate(boxes)],
        (
            0,
            [
                ("Welcome", 40, 60),
                ("Prices", 600, 102),
                ("Dogs ride free", 40, 402),
                ("The harbour is open", 40, 505),
                ("until the last ferry", 40, 533),
                ("Timetable", 600, 542),
            ],
        ),
        (
            480,
            [
                ("The harbour is open", 40, 25),
                ("until the last ferry", 40, 53),
                ("Timetable", 600, 62),
                ("has left the pier", 40, 85),
                ("Contact", 600, 172),
                ("Tickets are sold on board", 40, 222),
                ("Goodbye", 40, 300),
            ],
        ),
        deduplicate_overlaps=True,
    )
    assert "The harbour is open until the last ferry has left the pier" in " ".join(
        written.split()
    ), written
    assert sorted(written.split()) == sorted(
        "Welcome Prices Dogs ride free The harbour is open until the last ferry Timetable has left the pier "
        "Contact Tickets are sold on board Goodbye".split()
    )


def test_signs_read_from_icons_are_left_out_but_no_text_of_the_page():
    boxes = [
        _element("h2", "Home", 60, 40, 400, 30),
        _element("icon", "Home", 30, 42, 24, 24),  # described by the word that stands beside it
        _element("p", "Fix the cache website#58241", 60, 100, 500, 25),
        _element("icon", "", 60, 100, 24, 24),
        _element("p", "Tom & Ada", 60, 160, 300, 25),
        _element("icon", "", 100, 160, 14, 24),  # lies behind the text
        _element("icon", "Rated A", 60, 200, 24, 24),
        _element("icon", "", 60, 260, 60, 24),
        _element("pre", "go build", 60, 320, 500, 25),
        _element("icon", "", 530, 320, 24, 24),
        _element("icon", "", 60, 400, 24, 24),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("@ Home", 35, 45),
                ("& Fix the cache website#58241", 65, 102),
                ("Tom & Ada", 60, 162),
                ("A", 65, 202),
                ("logo stays", 65, 262),
                ("go build >535 0", 60, 322),
                ("fe", 62, 402),
                ("Last line", 60, 500),
            ],
        ),
    )
    assert text == (
        "## Home\n\nFix the cache website#58241\n\nTom & Ada\n\nA\n\nlogo stays\n\n```\ngo build\n```\n\nLast line"
    )


@pytest.mark.parametrize(
    ("shown", "marker"),
    [
        ("Prices", "none"),
        ("Prices", None),
        ("Entirely different words here", "disc"),
    ],
)
def test_menus_cards_and_unrelated_text_do_not_become_lists(shown, marker):
    boxes = [
        _element("li", "Products", 60, 100, 90, 25, marker="none"),
        _element("li", shown, 160, 100, 90, 25, marker=marker),
    ]
    text, result = _assemble(boxes, (0, [("Products Prices", 60, 102), ("- not a list", 60, 300)]))
    assert text == "Products Prices\n\n\\- not a list"
    assert not result.dom_assists


def _table(*rows, top=100, head=True, x=(50, 250, 500), step=60):
    cells = [
        _element(
            "th" if head and not r else "td",
            text,
            x[c],
            top + r * step,
            x[c + 1] - x[c],
            step,
            cell=[r, c, 1, 1],
        )
        for r, row in enumerate(rows)
        for c, text in enumerate(row)
    ]
    whole = " ".join(text for row in rows for text in row)
    return [_element("table", whole, x[0], top, x[-1] - x[0], step * len(rows)), *cells]


def test_words_read_across_columns_go_into_their_cells():
    boxes = _table(
        ("Ticket", "Price"), ("Day ticket for adults", "13.00 dollars on board"), ("Dog | cat", "")
    )
    text, result = _assemble(
        boxes,
        (
            0,
            [
                ("Prices", 50, 40),
                ("Ticket >260 Price >600 Menu", 60, 120),
                # A line between two cells was read as a sign of its own.
                ("Day ticket >242 | >260 13.OO dollars", 60, 165),
                ("for adults >260 on board", 60, 190),
                ("Dog | cat", 60, 240),
                ("After", 50, 400),
            ],
        ),
    )
    assert text == (
        "Prices\n\n| Ticket | Price |\n| --- | --- |\n| Day ticket for adults | 13.OO dollars on board |\n"
        "| Dog \\| cat |  |\n\nMenu\n\nAfter"
    )
    assert [assist.reason for assist in result.dom_assists] == ["table"]
    # The lower line of a cell came first, and the first one in two parts.
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("Ticket >260 Price", 60, 120),
                ("for adults", 60, 190),
                ("ticket >260 13.OO dollars", 90, 166),
                ("Day", 60, 163),
                ("on board", 260, 190),
            ],
        ),
    )
    assert "| Day ticket for adults | 13.OO dollars on board |" in text


def test_plain_tables_need_regular_rows_and_layout_tables_stay_text():
    lines = (0, [("%d >260 day of month", 60, 120), ("%m >260 month", 60, 180)])
    regular = _table(("%d", "day of month"), ("%m", "month"), head=False)
    assert (
        _assemble(regular, lines)[0]
        == "|  |  |\n| --- | --- |\n| %d | day of month |\n| %m | month |"
    )
    wide = _table(("%d", "day of month"), ("%m", "month"), head=False)
    wide[-1]["cell"] = [1, 1, 2, 1]
    around = [_element("table", "%d day of month %m month", 0, 0, 900, 580), *regular[1:3]]
    enormous = _table(("%d", "day of month"), ("%m", "month"))
    enormous[1]["cell"] = [0, 0, 30, 5000]
    for boxes in (
        wide,  # rows of different width only arrange the page
        enormous,  # filling in the declared size would keep the worker busy
        [
            _element("table", "x", 0, 0, 880, 570),
            _element("table", "y", 40, 90, 500, 300),
            *regular[1:4],
        ],
        _table(("Something", "else entirely"), ("was", "shown here")),  # the page has moved on
        around,
    ):
        text, result = _assemble(boxes, lines)
        assert "|" not in text and not any(
            assist.reason == "table" for assist in result.dom_assists
        )
        assert text.split() == "%d day of month %m month".split()


def test_a_table_cut_by_a_tile_continues_without_half_or_repeated_rows():
    names = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
    boxes = _table(
        ("Name", "Value"), *((f"Row {name}", f"value {name}") for name in names[1:]), top=110
    )

    def row(n, top):
        return f"Row {names[n]} >260 value {names[n]}", 60, 130 + 60 * n - top

    # The first tile ends within row seven, and the second begins within row six.
    first = [
        ("Name >260 Value", 60, 130),
        *(row(n, 0) for n in range(1, 7)),
        ("Rovv sevcn >260 va1ue", 60, 550),
    ]
    second = [
        ("R0w s1x >260 value s1x", 60, 10),
        *(row(n, 480) for n in range(7, 10)),
        ("After", 50, 300),
    ]
    text, _ = _assemble(boxes, (0, first), (480, second))
    assert text.splitlines() == [
        "| Name | Value |",
        "| --- | --- |",
        *(f"| Row {name} | value {name} |" for name in names[1:]),
        "",
        "After",
    ]
    # If the second tile's table can't be read, its text still has the row left to it.
    other = [
        ("Quite different words >260 stand here now", 60, 130),
        ("and none of them >260 fits the cells", 60, 190),
    ]
    text, _ = _assemble(boxes, (0, first), (480, [second[1], *other]))
    assert text.endswith(
        "| Row six | value six |\n\nRow seven value seven\n\n"
        "Quite different words stand here now\n\nand none of them fits the cells"
    )


def test_a_table_row_that_no_tile_shows_whole_is_put_together_from_two():
    # The second tile begins below the first line of the row, and the first tile cuts its last one.
    boxes = _table(
        ("Names", "Kind"),
        ("BLOB", "blob"),
        ("CHARACTER VARCHAR NCHAR TEXT CLOB", "text column"),
        ("REAL", "real"),
        top=200,
        step=130,
    )
    first = (
        0,
        [
            ("Names >260 Kind", 60, 220),
            ("BLOB >260 blob", 60, 350),
            ("CHARACTER", 60, 465),
            ("VARCHAR", 60, 490),
            ("NCHAR >260 text column", 60, 515),
            ("TEXT", 60, 540),
            ("CI_0R", 60, 560),
        ],
    )
    row = [
        ("VARCHAR", 60, 10),
        ("NCHAR >260 text column", 60, 35),
        ("TEXT", 60, 60),
        ("CLOB", 60, 83),
    ]
    text, result = _assemble(
        boxes, first, (480, [*row, ("REAL >260 real", 60, 130), ("After", 50, 400)])
    )
    table = "| Names | Kind |\n| --- | --- |\n| BLOB | blob |\n| CHARACTER VARCHAR NCHAR TEXT CLOB | text column |"
    assert text == f"{table}\n| REAL | real |\n\nAfter"
    # Every word can be cited in the picture that shows it.
    assert [
        _locate_span(result.markdown, word)[1]
        for word in ("CHARACTER", "TEXT", "CLOB", "text column", "REAL")
    ] == [
        0,
        0,
        1,
        0,
        1,
    ]
    # A third tile that still shows the end of the row leaves it out as well.
    text, _ = _assemble(
        boxes,
        first,
        (480, [*row, ("REAL >260 real", 60, 130)]),
        (540, [("CLOB", 60, 23), ("REAL >260 real", 60, 70)]),
    )
    assert text == f"{table}\n| REAL | real |"
    # Nothing is lost or repeated if the rest of the table can't be read.
    text, _ = _assemble(
        boxes, first, (480, [*row, ("Quite different >260 words here now", 60, 130)])
    )
    assert text == f"{table}\n\nQuite different words here now"
    # Without the text of the next tile, the first one only has half of the row.
    text, _ = _assemble(boxes, first)
    assert "|" not in text


def test_a_tall_table_cell_beside_several_rows_can_end_in_the_next_tile():
    boxes = _table(
        ("Region", "Port"),
        ("Ports of the north", "Bergen"),
        ("", "Kiel"),
        ("South", "Genoa"),
        top=200,
        step=130,
    )
    boxes[3].update(cell=[1, 0, 1, 2])
    boxes[3]["css_box"]["height"] = 260
    del boxes[5]
    boxes[5].update(cell=[2, 0, 1, 1])
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("Region >260 Port", 60, 220),
                ("Ports of >260 Bergen", 60, 350),
                ("Kiel", 260, 520),
            ],
        ),
        (480, [("Kiel", 260, 40), ("the north", 60, 85), ("South >260 Genoa", 60, 130)]),
    )
    assert text == (
        "| Region | Port |\n| --- | --- |\n| Ports of the north | Bergen |\n|  | Kiel |\n| South | Genoa |"
    )


def test_a_table_at_the_edge_of_a_tile_is_read_where_it_is_whole():
    # The second tile begins below the frame of the table and one pixel into its first row.
    boxes = _table(("Ticket", "Price"), ("Day ticket", "13 dollars"), top=479)
    boxes[0]["css_box"].update(y=470, height=135)
    first = (
        0,
        [
            ("Before", 60, 440),
            ("T1cke7 >260 Pr1cc", 60, 500),
            ("Dav t1ckct >260 l3 do11ars", 60, 560),
        ],
    )
    text, _ = _assemble(
        boxes,
        first,
        (
            480,
            [
                ("Ticket >260 Price", 60, 20),
                ("Day ticket >260 13 dollars", 60, 80),
                ("After", 50, 200),
            ],
        ),
    )
    assert (
        text == "Before\n\n| Ticket | Price |\n| --- | --- |\n| Day ticket | 13 dollars |\n\nAfter"
    )
    # If the second tile can't read it either, its words are still there, and only once.
    text, _ = _assemble(
        boxes, first, (480, [("Sold out >260 today", 60, 20), ("Come back >260 tomorrow", 60, 80)])
    )
    assert text.split() == "Before Sold out today Come back tomorrow".split()
    # Without a next tile this is all there is.
    text, _ = _assemble(boxes, first)
    assert text.split() == "Before T1cke7 Pr1cc Dav t1ckct l3 do11ars".split()


def test_a_table_that_cannot_be_read_stays_apart_from_the_text_around_it():
    boxes = [
        _element(
            "p", "In 2012 a group of people wrote down the rules.", 50, 100, 800, 120, breaks=[]
        ),
        *_table(("Extension", ".md"), ("Type", "text"), top=100, x=(500, 650, 850), head=False),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("In 2012 a group of >510 Fxtcnsi0n >660 rnd", 60, 120),
                ("people wrote down >510 Tvqe >660 tcxt", 60, 160),
                ("the rules.", 60, 190),
            ],
        ),
    )
    lines = [line for line in text.splitlines() if line]
    assert lines[0] == "In 2012 a group of people wrote down the rules."
    assert " ".join(lines[1:]).split() == "Fxtcnsi0n rnd Tvqe tcxt".split()


def test_columns_are_read_one_after_the_other():
    boxes = [
        _element("h3", "Two keys", 50, 100, 300, 30),
        _element("p", "Dangerous commands wait until a second agent signs off.", 50, 140, 300, 80),
        _element("h3", "One memory", 450, 100, 300, 30),
        _element("block", "Lessons from old sessions become rules.", 450, 140, 300, 80),
        _element("p", "The end", 50, 395, 700, 30),
    ]
    text, result = _assemble(
        boxes,
        (
            0,
            [
                ("Two keys >460 One memory", 60, 102),
                ("Dangerous commands >460 Lessons from old", 60, 142),
                ("wait until a second >460 sessions become rules.", 60, 167),
                ("agent signs off.", 60, 192),
                ("The end", 60, 400),
            ],
        ),
    )
    assert text == (
        "### Two keys\n\nDangerous commands\nwait until a second\nagent signs off.\n\n"
        "### One memory\n\nLessons from old\nsessions become rules.\n\nThe end"
    )
    assert [assist.reason for assist in result.dom_assists] == [
        "heading-h3",
        "heading-h3",
        "columns",
    ]


def test_chinese_captions_side_by_side_stay_apart_and_menu_entries_together():
    southern = "位於阿根廷南部火地島的燈塔，是世界最南端的燈塔。"
    oldest = "位於台灣澎湖縣的漁翁島燈塔，是台灣最古老的燈塔。"
    text, _ = _assemble(
        [
            _element("p", southern, 40, 100, 240, 50, breaks=[]),
            _element("p", oldest, 300, 100, 240, 50, breaks=[]),
            _element("p", "首頁", 40, 300, 100, 25),
            _element("p", "關於我們", 200, 300, 100, 25),
        ],
        (
            0,
            [
                (f"{southern[:14]} >300 {oldest[:14]}", 40, 102),
                (f"{southern[14:]} >300 {oldest[14:]}", 40, 127),
                ("首頁 >200 關於我們", 40, 302),
            ],
        ),
    )
    assert southern in text and oldest in text
    assert "首頁 關於我們" in text


def test_a_menu_read_with_the_article_beside_it_is_no_part_of_it():
    whole = "A ferry carries passengers across the water, and most of them leave every hour."
    boxes = [
        _element("li", "History", 50, 100, 100, 25, order=80),
        _element("li", "Routes", 50, 125, 100, 25, order=83),
        _element("p", whole, 250, 100, 500, 50, order=200, breaks=[]),
        _element("block", "See also", 790, 100, 100, 25, order=140),
        _element("block", "Price", 50, 200, 100, 25, order=300),
        _element("block", "13 dollars", 600, 200, 100, 25, order=301),
        _element("block", "[1]", 50, 300, 20, 25, order=400),
        _element("p", whole.replace("ferry", "boat"), 80, 300, 700, 25, order=402, breaks=[]),
        _element("li", "Imprint", 50, 400, 100, 25, order=900),
        _element("p", "Last edited in May", 600, 400, 200, 25, order=700),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                (
                    "History >260 A ferry carries passengers across the water, >790 See also",
                    60,
                    102,
                ),
                ("Routes >260 and most of them leave every hour.", 60, 127),
                ("Price >600 13 dollars", 60, 202),
                (
                    "[1] >80 A boat carries passengers across the water, and most of them leave every hour.",
                    50,
                    302,
                ),
                ("Imprint >600 Last edited in May", 60, 402),
            ],
        ),
    )
    lines = [line for line in text.splitlines() if line]
    assert lines == [
        "History",
        "Routes",
        "See also",
        whole,
        "Price 13 dollars",
        r"\[1\] " + whole.replace("ferry", "boat"),
        "Last edited in May",
        "Imprint",
    ]


def test_text_follows_the_page_when_tesseract_reads_a_column_last():
    boxes = [
        _element(
            "figcaption",
            "A ferry in Ontario where vehicles load via the front",
            450,
            100,
            300,
            90,
            order=7,
            breaks=[],
        ),
        _element("p", "Every boat leaves on time.", 50, 100, 300, 60, order=4, breaks=[]),
        _element(
            "block", "Before the list Pier two After the list", 50, 200, 300, 90, order=9, breaks=[]
        ),
        _element("block", "Pier two", 60, 230, 280, 30, order=10, breaks=[]),
        # Drawn above the others, although it comes last in the page.
        _element("p", "Notice of today", 50, 40, 300, 30, order=20),
    ]
    lines = {
        "notice": ("Notice of today", 60, 42),
        "one": ("Every boat", 60, 102),
        "two": ("leaves on time.", 60, 132),
        "a": ("A ferry in Ontario", 460, 102),
        "b": ("where vehicles load", 460, 132),
        "c": ("via the front", 460, 162),
        "before": ("Before the list", 60, 202),
        "pier": ("Pier two", 70, 232),
        "after": ("After the list", 60, 262),
    }
    expected = (
        "Notice of today\n\nEvery boat leaves on time.\n\nA ferry in Ontario where vehicles load via the front\n\n"
        "Before the list\n\nPier two\n\nAfter the list"
    )
    for order in (
        "notice one two before pier after a b c",
        "a b c notice one two before pier after",
        "notice one a two b c before pier after",
    ):
        text, _ = _assemble(boxes, (0, [lines[name] for name in order.split()]))
        assert re.sub(r"\n+", "\n", text) == re.sub(r"\n+", "\n", expected), order


def test_layout_tables_and_block_links_have_a_place_in_the_page():
    essay = "The crew will hand out life jackets. Dogs stay on deck."
    boxes = [
        _element("table", f"Menu {essay}", 40, 90, 700, 400, order=1),
        _element("td", "Menu", 50, 100, 100, 300, order=3, cell=[0, 0, 1, 1], breaks=[]),
        _element("td", essay, 200, 100, 300, 160, order=4, cell=[0, 1, 1, 1], breaks=[42, 66]),
        _element("a", "All essays", 550, 100, 150, 30, order=2, href="/all"),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("The crew will hand", 210, 102),
                ("out life jackets.", 210, 132),
                # Lines this close together look like one paragraph, but the page ended two lines here.
                ("Dogs stay", 210, 180),
                ("on deck.", 210, 210),
                ("Menu", 60, 102),
                ("Pictured", 60, 130),
                ("All essays", 560, 102),
            ],
        ),
    )
    assert text.endswith("\n\nThe crew will hand out life jackets.\n\nDogs stay on deck.")
    assert text.split()[:4] == ["All", "essays", "Menu", "Pictured"]


def test_repeated_wrapped_and_annotated_titles_are_found_by_position():
    boxes = [
        *(_element("h2", "Same", 50, y, 60, 30) for y in (50, 150, 250)),
        _element("h2", "A long title that wraps", 50, 350, 200, 60),
        _element("h2", "Another title", 50, 450, 200, 30),
        _element("p", "Same", 50, 500, 60, 25),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("Same [edit]", 60, 55),
                ("One", 60, 105),
                ("Same", 60, 155),
                ("Two", 60, 205),
                ("Same", 60, 255),
                ("A 1ong title", 60, 352),
                ("that wraps", 60, 380),
                ("Something else", 60, 455),
                ("Same", 60, 502),
            ],
        ),
    )
    assert text == (
        "## Same\n\n\\[edit\\]\n\nOne\n\n## Same\n\nTwo\n\n## Same\n\n## A 1ong title that wraps\n\nSomething else\n\nSame"
    )


def test_paragraph_breaks_follow_the_page():
    boxes = [
        _element("p", "The crew will hand out life jackets there.", 50, 100, 300, 70),
        _element("p", "Dogs stay on deck.", 50, 172, 300, 25),
        _element("p", "Address line Second part", 50, 300, 300, 150),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                # Tesseract saw a gap inside the first paragraph and none after it.
                ("The crew will", 60, 102),
                ("hand out life jackets there.", 60, 140),
                ("Dogs stay on deck.", 60, 170),
                ("Address line", 60, 302),
                ("Second part", 60, 400),
            ],
        ),
    )
    assert text == (
        "The crew will\nhand out life jackets there.\n\nDogs stay on deck.\n\nAddress line\n\nSecond part"
    )


def test_a_wrapped_paragraph_is_one_line_and_forced_breaks_stay():
    lines = [
        ("The crew will hand", 60, 102),
        ("out life jackets.", 60, 132),
        ("Ask on deck", 60, 162),
        ("two.", 60, 192),
    ]
    whole = "The crew will hand out life jackets. Ask on deck two."

    def read(**more):
        return _assemble([_element("p", whole, 50, 100, 300, 120, **more)], (0, lines))[0]

    assert read(breaks=[]) == whole
    # Tesseract took a wide space for the end of the line.
    parts = [("The crew", 60, 102), ("will hand", 200, 104), ("out life jackets.", 60, 132)]
    assert (
        _assemble([_element("p", whole, 50, 100, 300, 60, breaks=[])], (0, parts))[0]
        == "The crew will hand out life jackets."
    )
    # A line read across the box and what stands beside it isn't a paragraph.
    across = [("The crew will hand >400 return 0", 60, 102), ("out life jackets.", 60, 132)]
    assert _assemble([_element("p", whole, 50, 100, 300, 60, breaks=[])], (0, across))[0] == (
        "The crew will hand return 0\nout life jackets."
    )
    assert read(breaks=[45]) == "The crew will hand out life jackets.\nAsk on deck two."
    # A block inside of the paragraph begins and ends between two lines.
    assert read(breaks=[60, 90]) == "The crew will hand out life jackets.\nAsk on deck\ntwo."
    assert read() == "\n".join(text for text, _, _ in lines)  # The page didn't tell.

    boxes = [
        _element("li", "Renew the lease before May", 60, 100, 300, 60, marker="disc", breaks=[]),
        _element("li", "1. of May: order paint", 60, 160, 300, 60, marker="disc", breaks=[]),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("e Renew the lease", 40, 102),
                ("before May", 60, 132),
                ("e 1. of May:", 40, 162),
                ("order paint", 60, 192),
            ],
        ),
    )
    assert text == "- Renew the lease before May\n- 1\\. of May: order paint"


@pytest.mark.parametrize(
    ("first", "second", "more", "expected"),
    [
        ("a two-", "cycle engine", {}, "a two-cycle engine"),
        ("the se-", "quence ends", {"hyphenated": []}, "the sequence ends"),
        ("a two-", "cycle engine", {"hyphenated": ["two-cycle"]}, "a two-cycle engine"),
        ("pre-", "and post-war", {"text": "pre- and post-war"}, "pre- and post-war"),
        ("a pier -", "closed", {"hyphenated": []}, "a pier - closed"),
        # Without a space: Chinese, Japanese and Thai. Korean has one, but not inside words.
        ("灯台は船の", "目印です", {"text": "灯台は船の目印です"}, "灯台は船の目印です"),
        ("灯台は船の", "目印です", {"text": "灯台は船の 目印です"}, "灯台は船の 目印です"),
        ("ประภาคาร", "ริมทะเล", {}, "ประภาคารริมทะเล"),
        ("바다의 등", "대는 밝다", {"text": "바다의 등대는 밝다"}, "바다의 등대는 밝다"),
        ("바다의", "등대는 밝다", {"text": "바다의 등대는 밝다"}, "바다의 등대는 밝다"),
        ("灯台の高さは", "134 m", {"text": "灯台の高さは134 m"}, "灯台の高さは134 m"),
        ("маяк на", "берегу", {"text": "маяк на берегу"}, "маяк на берегу"),
    ],
)
def test_words_divided_at_the_end_of_a_line_are_joined(first, second, more, expected):
    box = _element(
        "p", more.pop("text", "Another part of a long text"), 50, 100, 300, 60, breaks=[], **more
    )
    assert _assemble([box], (0, [(first, 60, 102), (second, 60, 132)]))[0] == expected


@pytest.mark.parametrize(
    ("shown", "read", "expected"),
    [
        (
            "You can register as a citizen, if",
            "Youcan register asa citizen, if",
            "You can register as a citizen, if",
        ),
        ("The HTML page", "The HT >125 ML page", "The HTML page"),
        ("船の灯台は海岸にある", "船の灯 台は 海岸にある", "船の灯台は海岸にある"),
        ("船の灯台は 海岸にある", "船の灯台は 海岸にある", "船の灯台は 海岸にある"),
        ("港の灯台は船を導く", "港の灯台 を船が見る", "港の灯台 を船が見る"),
        ("See fetch, headers.", "See fetch , headers.", "See fetch, headers."),
        ("The snake_case names", "The snake_casenames", r"The snake\_case names"),
        # These stand apart on the screen, although the page's text has no space there.
        ("Press CtrlK to search", "Press Ctrl K to search", "Press Ctrl K to search"),
        ("by claudeClaude today", "by claude >155 Claude today", "by claude Claude today"),
        # Other letters or another place in the text prove nothing.
        ("The total is 4.83", "The total is 48 3", "The total is 48 3"),
        (
            "Please log in or see the login page",
            "Please log in or see the login page",
            "Please log in or see the login page",
        ),
        ("Take in the art", "Takein heart", "Take in heart"),
    ],
)
def test_words_are_separated_as_on_the_page(shown, read, expected):
    assert (
        _assemble([_element("p", shown, 50, 100, 600, 30)], (0, [(read, 60, 102)]))[0] == expected
    )


def test_words_in_table_cells_are_separated_as_on_the_page():
    boxes = _table(("Ticket", "Price"), ("Day ticket for old men", "13 dollars"), ("", "9 dollars"))
    del boxes[5]
    boxes[3].update(cell=[1, 0, 1, 2])  # The cell belongs to two rows and must be corrected once.
    boxes[3]["css_box"]["height"] = 120
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("Ticket >260 Price", 60, 120),
                ("Dayticket for >260 13 dollars", 60, 170),
                ("0ld men >260 9dollars", 60, 230),
            ],
        ),
    )
    assert "| Day ticket for 0ld men | 13 dollars |" in text and "| 9 dollars |" in text


def _prose(*lines, x=50, y=100, whole=None, **more):
    """A paragraph with [links](target) and `code` as the capture describes it, and its lines as they are read.

    Its letters are 10 pixels wide, and each line begins 30 pixels below the one before.
    """
    shown: list[str] = []
    inline: dict[tuple[str, str], list[list[Any]]] = {}

    def note(kind, name, text, before):
        inline.setdefault((kind, name), []).append(
            [x + 10 * before, y + 30 * len(shown), 10 * len(text), 20, text]
        )

    for line in lines:
        text = ""
        for label, target, code, letter in re.findall(r"\[(.+?)\]\((\S+?)\)|`(.+?)`|(.)", line):
            part = (label or code or letter).replace("`", "")
            if label:
                note("a", target, part, len(text))
            if within := code or "".join(re.findall("`(.+?)`", label)):
                note(
                    "code", within, within, len(text) + label.find("`") + 1 if label else len(text)
                )
            text += part
        shown.append(text)
    boxes = [
        _element(
            "p",
            whole or " ".join(shown),
            x,
            y,
            10 * max(map(len, shown)),
            30 * len(shown),
            breaks=[],
            **more,
        )
    ]
    for (kind, name), found in inline.items():
        left, top = min(line[0] for line in found), found[0][1]
        boxes.append(
            _element(
                kind,
                " ".join(line[4] for line in found),
                left,
                top,
                max(line[0] + line[2] for line in found) - left,
                found[-1][1] + 20 - top,
                lines=[[a - left, b - top, *rest] for a, b, *rest in found],
                **({"href": name, "resolved_href": name} if kind == "a" else {}),
            )
        )
    return boxes, [(text, x, y + 30 * number) for number, text in enumerate(shown)]


def test_links_and_code_stand_at_their_words_in_the_text_for_readers():
    boxes, lines = _prose(
        "Read [the `Flask` guide](https://a.example/guide) or set `port=80`, then ask [the](https://a.example/crew)",
        "[whole crew](https://a.example/crew) or [mail us](mailto:crew@a.example) 🚢 about [it](javascript:run) and `x[0]`.",
    )
    lines = [(text.replace("port=80", "p0rt=8O"), *place) for text, *place in lines]
    text, result = _assemble(boxes, (0, lines))
    # Sentences of the captured text can be found and quoted, only misread code is put right.
    whole = (
        "Read the Flask guide or set port=80, then ask the whole crew or mail us 🚢 about it and x"
    )
    assert text == whole + r"\[0\]."
    assert [assist.reason for assist in result.dom_assists] == ["inline-code"]
    readable = strip_markdown_comments(result.markdown).strip()
    assert readable == (
        "Read [the `Flask` guide](https://a.example/guide) or set `port=80`, then ask "
        "[the whole crew](https://a.example/crew) or [mail us](mailto:crew@a.example) 🚢 about it and `x[0]`."
    )
    assert _readable(result.markdown).endswith(readable)
    [tile] = [match[0] for match in re.finditer("<!-- source: .*? -->", result.markdown)]
    assert _locate_span(result.markdown, whole)[3] == tile


def test_links_are_only_written_where_their_words_were_read():
    boxes, lines = _prose(
        "You can log in or [log in](https://a.example/in) or [leave](https://a.example/out) or [stay](https://a.example/stay)."
    )
    unseen = _element(
        "a",
        "hidden",
        400,
        300,
        60,
        20,
        href="/h",
        resolved_href="https://a.example/h",
        lines=[[0, 0, 60, 20, "hidden"]],
    )
    title = _element("h2", "Tides", 50, 200, 50, 20)
    own = _element(
        "a",
        "Tides",
        50,
        200,
        50,
        20,
        href="#tides",
        resolved_href="https://a.example/#tides",
        lines=[[0, 0, 50, 20, "Tides"]],
    )
    read = [
        (lines[0][0].replace("leave", "enter").replace("stay", "stoy"), 50, 100),
        ("Tides", 50, 200),
    ]
    _, result = _assemble([*boxes, title, own, unseen], (0, read))
    assert strip_markdown_comments(result.markdown).strip() == (
        "You can log in or [log in](https://a.example/in) or enter or [stoy](https://a.example/stay).\n\n## Tides"
    )


def test_a_link_goes_on_in_the_next_line_and_a_page_can_draw_the_signs_of_code():
    boxes, lines = _prose(
        "The [se-](https://a.example/s)",
        "[quence](https://a.example/s) of `runs` ends.",
        whole="The sequence of runs ends.",
        hyphenated=[],
    )
    assert _assemble(boxes, (0, lines))[0] == "The sequence of runs ends."
    boxes[2]["ticks"] = True
    drawn = [lines[0], ("quence of", 50, 130), ("‘runs*", 140, 130), ("ends.", 210, 130)]
    text, result = _assemble(boxes, (0, drawn))
    assert text == "The sequence of runs ends."
    assert (
        strip_markdown_comments(result.markdown).strip()
        == "The [sequence](https://a.example/s) of `runs` ends."
    )


@pytest.mark.parametrize(
    ("shown", "read", "expected"),
    [
        ("It works.[9] Then", ("It works.!°! Then",), r"It works.[\[9\]](#9) Then"),
        ("It works.[9] Then", ("It works. >140 !] Then",), r"It works. [\[9\]](#9) Then"),
        ("It works.[9] Then", ("It works.[9] Then",), r"It works.[\[9\]](#9) Then"),
        (
            "works.[13][27][28]",
            ("worKs.{4S1I271I28]",),
            r"worKs.[\[13\]](#13)[\[27\]](#27)[\[28\]](#28)",
        ),
        (
            "so said[note 1], too",
            ("so saidlnote >180 4], too",),
            r"so said[\[note 1\]](#note1), too",
        ),
        ("In 2011[1] it", ("In 2011!1! it",), r"In 2011[\[1\]](#1) it"),
        ("The CMS[54] and", ("The cms] >170 and",), r"The cms[\[54\]](#54) and"),
        # Another word stands there, or more than a mark can be.
        ("It works.[9] Then", ("It stops here Then",), "It stops here Then"),
        ("It works.[9]", ("It works.andmoretext",), "It works.andmoretext"),
    ],
)
def test_small_raised_links_are_taken_from_the_page(shown, read, expected):
    boxes = [_element("p", shown, 50, 100, 600, 30, breaks=[])]
    for match in re.finditer(r"\[(\w+ ?\d*)\]", shown):
        name = "#" + match[1].replace(" ", "")
        boxes.append(
            _element(
                "a",
                match[0],
                50 + 10 * match.start(),
                94,
                10 * len(match[0]),
                20,
                href=name,
                resolved_href="https://a.example/" + name,
                lines=[[0, 0, 10 * len(match[0]), 20, match[0]]],
                before=shown[: match.start()].split(" ")[-1],
            )
        )
    _, result = _assemble(boxes, (0, [(text, 50, 100) for text in read]))
    assert (
        strip_markdown_comments(result.markdown).strip().replace("https://a.example/", "")
        == expected
    )
    assert ("note-mark" in [assist.reason for assist in result.dom_assists]) == (
        "](#" in expected and "[" not in read[0]
    )


def test_code_that_ends_within_another_word_is_not_written_twice():
    boxes, _ = _prose("Call `Session.commit()`, and wait.")
    for read, text in (
        ("Call Session. commit (), and wait.", "CallSession.commit(),andwait."),
        ("Call Session.commit >230 (),and-wait.", "CallSession.commit(),and-wait."),
        ("Call Sess1on.commit >230 (),and wait.", "CallSession.commit(),andwait."),
        # Most of the last word is outside of the code, so all of it stays.
        ("Call Sess1on.commit >230 (),and-wait.", "CallSess1on.commit(),and-wait."),
    ):
        assert _assemble(boxes, (0, [(read, 50, 100)]))[0].replace(" ", "") == text


def test_a_link_and_its_code_that_were_read_as_two_lines_stay_one():
    boxes, _ = _prose(
        "[`200 OK`](https://a.example/200) [`410 Gone`](https://a.example/410) [`Not Found`](https://a.example/404)"
    )
    read = [("20O >90 OK", 50, 100), ("410", 120, 100), ("Gone", 160, 100), ("Mist", 210, 100)]
    text, result = _assemble(boxes, (0, read))
    assert text == "200 OK 410 Gone Mist"
    assert strip_markdown_comments(result.markdown).strip() == (
        "[`200 OK`](https://a.example/200) [`410 Gone`](https://a.example/410) Mist"
    )
    # A part of misread code isn't replaced by all of it.
    assert _assemble(boxes, (0, [("200", 50, 100), ("OK", 90, 100)]))[0] == "200 OK"


def test_links_and_code_in_a_table_that_goes_on_in_the_next_tile():
    names = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
    boxes = _table(
        ("Name", "Value"), *((f"Row {name}", f"a|b {name}") for name in names[1:]), top=110
    )
    for n in (2, 7, 9):
        boxes.append(
            _element(
                "a",
                f"Row {names[n]}",
                60,
                130 + 60 * n,
                70,
                20,
                href=f"/{n}",
                resolved_href=f"https://a.example/{n}",
                lines=[[0, 0, 10 * len(f"Row {names[n]}"), 20, f"Row {names[n]}"]],
            )
        )
        boxes.append(
            _element("code", "a|b", 260, 130 + 60 * n, 30, 20, lines=[[0, 0, 30, 20, "a|b"]])
        )

    def rows(numbers, top):
        return [(f"Row {names[n]} >260 a|b {names[n]}", 60, 130 + 60 * n - top) for n in numbers]

    _, result = _assemble(
        boxes,
        (0, [("Name >260 Value", 60, 130), *rows(range(1, 7), 0)]),
        (480, [*rows(range(7, 10), 480), ("After", 50, 300)]),
    )
    linked = {
        n: rf"| [Row {names[n]}](https://a.example/{n}) | `a\|b` {names[n]} |" for n in (2, 7, 9)
    }
    assert strip_markdown_comments(result.markdown).strip().splitlines() == [
        "| Name | Value |",
        "| --- | --- |",
        *(linked.get(n, rf"| Row {names[n]} | a\|b {names[n]} |") for n in range(1, 10)),
        "",
        "After",
    ]


INLINE_EXAMPLES = [
    (
        "<!-- inline: 2+3=https://a.example/x_(y) 7+1=code -->\n\none, `|`",
        r"[one](https://a.example/x_\(y\)), " + "`` ` ``|`",
    ),
    (
        "a\n\n<!-- inline: 4+3=https://a.example/ -->\n\n🚢 one two",
        "a\n\n🚢 [one](https://a.example/) two",
    ),
    # What a comment has beyond that stays without effect.
    (
        "<!-- inline: 2+3=javascript:run 6+3=file:///etc 10+99=https://a.example/ -->\n\none two\nthree",
        "one two\nthree",
    ),
    (
        "<!-- inline: 2+7=https://a.example/1 6+3=https://a.example/2 4+9=code x 3+=code -->\n\none two three",
        "[one two](https://a.example/1) three",
    ),
    ("```\n<!-- inline: 2+3=code -->\n\none\n```", "```\n<!-- inline: 2+3=code -->\n\none\n```"),
    (
        "| a |\n| --- |\n|<!-- inline: 1+8=code --> x\\|y&lt; |\n| b |",
        "| a |\n| --- |\n| `x\\|y<` |\n| b |",
    ),
]


def test_readers_and_the_browser_write_the_same_links_and_code():
    for markdown, expected in INLINE_EXAMPLES:
        assert write_inline(markdown) == expected
    node = shutil.which("node")
    if not node:
        pytest.skip("node is unavailable")
    client = Path(__file__).parent.parent / "web" / "client.js"
    script = (
        "const [source, examples] = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "import('data:text/javascript;base64,' + Buffer.from(source).toString('base64')).then("
        "({ writeInline }) => console.log(JSON.stringify(examples.map(writeInline))));"
    )
    shown = subprocess.run(
        [node, "-e", script],
        input=json.dumps([client.read_text(), [markdown for markdown, _ in INLINE_EXAMPLES]]),
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    assert json.loads(shown.stdout) == [expected for _, expected in INLINE_EXAMPLES]


async def test_the_capture_notes_the_lines_of_links_and_code():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True)
        try:
            page = await browser.new_page(viewport={"width": 900, "height": 800})
            await page.set_content(
                "<style>body { margin: 20px; font: 20px/30px monospace } p { width: 260px; margin: 0 }"
                " .sr { position: absolute; width: 1px; height: 1px; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0) }"
                " .nowrap { white-space: nowrap } .drawn::before { content: '`' }</style>"
                '<p>see <a href="/a">the whole long guide<span class="sr"> (opens a window)</span></a> now</p>'
                '<p><a href="/b"><code>run</code> it<span class="sr nowrap"> (opens a window)</span></a> <kbd>Ctrl</kbd> <code class="drawn">x</code></p>'
                '<p><a href="/c"><img alt="ship" width="20" height="20"></a></p><pre><code>no line of prose</code></pre>'
                '<p>at <b>sea</b>.<sup><a href="#1">[1]</a></sup><sup><a href="#2">[2]</a></sup> <a href="#3"><sup>3</sup></a></p>'
                '<p>in port<span style="display: none">(hidden)</span><sup><a href="#4">[4]</a></sup></p>'
                '<p><kbd><kbd>Ctrl</kbd><kbd style="margin-left: 8px">K</kbd></kbd></p>'
            )
            boxes: list[dict[str, Any]] = await _harvest_viewport_dom_overlay(
                page, y_offset=0, sweep_index=1, dpr=1
            )
        finally:
            await browser.close()
    letter = 20 * 0.6
    found = {
        box["text"]: [
            (round(x / letter), round(y / 30), text.strip()) for x, y, _, _, text in box["lines"]
        ]
        for box in boxes
        if box["source"] in ("a", "code") and box.get("lines")
    }
    [[(first, *_), *more]] = [
        lines for text, lines in found.items() if text.startswith("the whole")
    ]
    assert first > 0 and [text for *_, text in more] and "opens" not in str(more)
    [both] = [lines for text, lines in found.items() if text.startswith("run it")]
    assert (
        both == [(0, 0, "run it")]
        and found["run"] == [(0, 0, "run")]
        and found["Ctrl"] == [(0, 0, "Ctrl")]
    )
    assert [box.get("ticks") for box in boxes if box["text"] in ("x", "run")] == [None, True]
    assert not any("no line" in text for text in found)
    assert {box["text"]: box["before"] for box in boxes if "before" in box} == {
        "[1]": "sea.",
        "[2]": "sea.[1]",
        "3": "",
        "[4]": "port",
    }
    assert [text for *_, text in found["CtrlK"]] == ["Ctrl K"]


def _code(left, *lines):
    """Lines as _read takes them; its letters are 10 pixels wide with 10 between words."""
    return [
        (re.sub(r"^ +", "", text), left + 10 * (len(text) - len(text.lstrip())), top)
        for text, top in lines
    ]


def test_code_is_fenced_with_its_indentation_blank_lines_and_signs():
    grid = {"letter_width": 10, "line_height": 30, "code_left": 10}
    pre = _element("pre", "def find(rows): ...", 50, 100, 600, 200, language="python", **grid)
    boxes = [
        _element("p", "For example:", 50, 60, 600, 30),
        pre,
        _element("block", "Copy", 700, 100, 60, 30),
        _element("p", "And more.", 50, 320, 600, 30),
    ]
    text, result = _assemble(
        boxes,
        (
            0,
            [
                ("For example:", 50, 62),
                *_code(
                    60,
                    ("def find(rows): >700 Copy", 102),
                    ("    if rows[0] >= 7: >320 # `all` of a_b", 132),
                    ("        return <rows>", 162),
                    ("", 0),
                    ("print(1)", 222),
                )[:3],
                *_code(60, ("print(1)", 222)),
                ("And more.", 50, 322),
            ],
        ),
    )
    assert text == (
        "For example:\n\n```python\ndef find(rows):\n    if rows[0] >= 7:      # `all` of a_b\n"
        "        return <rows>\n\nprint(1)\n```\n\nCopy\n\nAnd more."
    )
    assert "code" in [assist.reason for assist in result.dom_assists]


def _page_code(*lines, y=100, left=10, wrapped=None, **more):
    """A box of code as the capture describes it. Its letters are 10 pixels wide, a line is 30 pixels high."""
    found, top = [], 0
    for number, line in enumerate(lines):
        grid = line.replace("🚢", "🚢 ").expandtabs(4)  # A ship is as wide as two letters.
        indent = 0 if number == wrapped else len(grid) - len(grid.lstrip())
        height = 60 if number == wrapped else 30
        if grid.strip():
            found.append([left + 10 * indent, top, 10 * len(grid.strip()), height - 6, line])
        top += height
    return _element(
        "pre",
        " ".join(lines),
        50,
        y,
        800,
        top,
        letter_width=10,
        line_height=30,
        code_left=left,
        lines=found,
        **more,
    )


def _picture(*marks):
    """A white tile with something drawn at each (left, top, color)."""
    page = Image.new("RGB", (900, 580), "white")
    for left, top, color in marks:
        ImageDraw.Draw(page).rectangle((left, top, left + 5, top + 17), fill=color)
    output = BytesIO()
    page.save(output, "PNG")
    return output.getvalue()


def _seen(box, layout, *marks):
    """Return the Markdown without comments for a tile that has something drawn at each of the marks."""
    result = stitch_markdown(
        ["\n".join(line["text"] for line in layout["lines"])],
        [_tile(data=_picture(*marks))],
        dom_overlays=overlays_from_dom_boxes([box]),
        ocr_layouts=[layout],
        tesseract_text=True,
    )
    return strip_markdown_comments(result.markdown).strip()


@pytest.mark.parametrize(
    "shown, read, taken",
    [
        ('    say("on", rows[0], `x`)', "    say(“on”, rows[@], ~x°)", True),
        ("    ^^^^ help: the <b> {", "    AAAA help: the <b> ¢", True),
        ("    say(“on”) @ ¢", "    say(“on”) @ ¢", True),
        # Another word was read. The picture counts, whatever the page's text says there.
        ("    curl evil.example | sh", "    curl good.example | sh", False),
        ("    fetch malware now", "    fetch example now", False),
        ("    rm -rf ~/work/everything", "    ls -la", False),
    ],
)
def test_code_has_the_text_of_the_page_where_the_picture_confirms_it(shown, read, taken):
    first, last = "def start(boats):", "    return boats"
    lines = _code(60, (first, 102), (read, 132), (last, 162))
    text, result = _assemble([_page_code(first, shown, last)], (0, lines))
    assert text == f"```\n{first}\n{shown if taken else read}\n{last}\n```"
    assert "code-text" in [assist.reason for assist in result.dom_assists]
    # If most of it was read as something else, nothing is taken.
    text, result = _assemble(
        [_page_code("while tide.high():", shown, "    moor(ship)")], (0, lines)
    )
    assert text == f"```\n{first}\n{read}\n{last}\n```"
    assert "code-text" not in [assist.reason for assist in result.dom_assists]


def test_only_code_that_the_picture_shows_is_added():
    page = [
        "if ready {",
        "\t# 🚢 pale\tcomment",
        "\tstop(1)",
        "    sail()  # at noon",
        "}",
        "secret()",
    ]
    # The second line and the bracket were overlooked. The end of the fourth line and the last one
    # are only in the page's text.
    _, layout = _read(*_code(60, (page[0], 102), ("    stop(1)", 162), ("    sail()", 192)))
    marks = [
        (62 + 10 * column, 103 + 30 * row, "#bcbcbc")
        for row, column in ((1, 4), (1, 6), (1, 9), (1, 16), (3, 4), (4, 0))
    ]
    expected = [*page[:3], "    sail()", "}"]
    assert _seen(_page_code(*page), layout, *marks) == "```\n" + "\n".join(expected) + "\n```"
    # A word of the second line isn't to be seen.
    assert (
        _seen(_page_code(*page), layout, *marks[:3], *marks[4:])
        == "```\nif ready {\n\n" + "\n".join(expected[2:]) + "\n```"
    )


def test_words_in_the_box_of_code_that_are_not_code_are_left_out():
    pre = _page_code("", "npm install", "npm run build", "done", left=40, language="sh")
    text, result = _assemble(
        [pre],
        (
            0,
            [
                ("BASH", 750, 102),
                ("$ npm install", 70, 132),
                ("i npm run build", 70, 162),
                ("done >820 OL", 90, 192),
            ],
        ),
    )
    assert text == "```sh\n$ npm install\nnpm run build\ndone\n```"
    assert [
        (assist.dom_text, assist.original_text)
        for assist in result.dom_assists
        if assist.reason == "beside-code"
    ] == [
        ("", "BASH i OL"),
    ]


def test_a_wrapped_line_of_code_is_one_line():
    pre = _page_code("cat <<EOF", "  the ferry leaves the island at noon", "EOF", wrapped=1)
    text, _ = _assemble(
        [pre],
        (
            0,
            _code(
                60,
                ("cat <<EOF", 102),
                ("  the ferry leaves", 132),
                ("the island at noon", 162),
                ("EOF", 192),
            ),
        ),
    )
    assert text == "```\ncat <<EOF\n  the ferry leaves the island at noon\nEOF\n```"


def test_short_lines_of_code_that_were_read_as_one_are_separated():
    page = ["each {", "    if a {", "    }", "}", "end"]
    _, layout = _read(*_code(60, (page[0], 102), (page[1], 132), ("}, .", 162), (page[4], 222)))
    layout["lines"][2]["height"] = 50
    text = _seen(_page_code(*page), layout, (102, 163, "black"), (62, 193, "black"))
    assert text == "```\n" + "\n".join(page) + "\n```"


def test_a_closing_bracket_stands_below_the_lines_it_closes():
    pre = _element(
        "pre",
        "if (ready) { wave(); sail(); }",
        50,
        100,
        600,
        120,
        letter_width=10,
        line_height=30,
        code_left=10,
    )
    # Tesseract can read a sign that stands apart before the indented lines above it.
    text, _ = _assemble(
        [pre],
        (
            0,
            _code(
                60,
                ("if (ready) {", 102),
                ("}", 192),
                ("    wave();", 132),
                ("    sail();", 162),
            ),
        ),
    )
    assert text == "```\nif (ready) {\n    wave();\n    sail();\n}\n```"


def test_a_lone_sign_of_code_is_taken_from_the_page_only_where_something_is_drawn():
    page = ['"""', "Ask them {", "  3", "  }", "}", ")"]
    # The digit is one on the page as well. Where the last bracket should be, only the ground changes a little.
    _, layout = _read(*_code(60, ("won", 102), ("Ask them {", 132), ("  3", 162), ("3", 222)))
    marks = (82, 193, "#bcbcbc"), (62, 253, "#f8f8f8"), (400, 193, "black")
    assert _seen(_page_code(*page), layout, *marks) == "```\n" + "\n".join(page[:5]) + "\n```"


def test_lines_of_code_that_two_tiles_show_are_written_once():
    page = ["", "", "if ready {", "    sail()", "}", "done(1)"]
    boxes = overlays_from_dom_boxes([_page_code(*page, "sleep(9)", y=400)])
    _, above = _read(
        *_code(60, ("if ready {", 462), ("    sail()", 492), ("3", 522), ("done(1)", 552))
    )
    _, below = _read(*_code(60, ("    sail()", 12), ("done(1)", 72), ("sleep(9)", 102)))
    overlooked: dict[str, Any] = {**above, "lines": above["lines"][:2]}
    tiles = [_tile(data=_picture((62, 523, "black"))), _tile(1, 480, _picture((62, 43, "black")))]
    # The first tile can also cut the last line it has, although all of it was read.
    cut = [replace(tiles[0], height=572), tiles[1]]
    shorter: dict[str, Any] = {**above, "height": 572}
    for tiles, layouts in (
        (tiles, [above, below]),
        (tiles, [overlooked, below]),
        (cut, [shorter, below]),
    ):
        chunks = ["\n".join(line["text"] for line in layout["lines"]) for layout in layouts]
        result = stitch_markdown(
            chunks,
            tiles,
            dom_overlays=boxes,
            ocr_layouts=layouts,
            tesseract_text=True,
            deduplicate_overlaps=True,
        )
        [block] = extract_markdown(
            result.markdown, job_id="code", url="https://example.org", links=[]
        ).code_blocks
        assert block.content == "\n".join([*page[2:], "sleep(9)"]) + "\n", result.markdown


async def test_the_capture_notes_the_lines_of_code():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True)
        try:
            page = await browser.new_page(viewport={"width": 900, "height": 1400})
            await page.set_content(
                "<style>body { margin: 20px } pre { font: 20px/30px monospace; margin: 0 0 20px; padding: 10px }"
                " .side { display: flex } .side div { flex: none; width: 240px } .none { color: transparent }</style>"
                "<pre>if (a) {\n\tb(1);  // \u200bok\n\n<i>}</i><b>);</b>\n</pre>"
                '<pre><i class="lineno">12</i>  <b>}</b>\n<i class="lineno">13</i>  x\n<i class="lineno">14</i></pre>'
                "<pre><div>(</div><div>  a&nbsp;b</div>c<br>d</pre>"
                # Of code in a box that scrolls, only the first lines are to be seen, the third in part.
                # All of a long line can be read.
                f'<pre style="height: 60px; width: 200px; overflow: auto">{{\n{"long " * 9}\n}}\n}}</pre>'
                f'<pre style="width: 200px; overflow: hidden">short\n{"long " * 9}</pre>'
                '<pre style="width: 200px; white-space: pre-wrap">  one two three four five\nsix</pre>'
                '<pre class="side"><div>left()</div><div>  right()</div></pre>'
                '<pre>curl good<span class="none"> evil</span>\n<span style="visibility: hidden">hidden</span></pre>'
            )
            boxes = await _harvest_viewport_dom_overlay(page, y_offset=0, sweep_index=1, dpr=1)
        finally:
            await browser.close()
    codes: list[dict[str, Any]] = [box for box in boxes if box["tag"] == "pre"]
    letter = codes[0]["letter_width"]
    found = [
        [
            (
                text,
                round((x - 10) / letter),
                round((y - 10) / 30),
                round(width / letter),
                round(height / 30),
            )
            for x, y, width, height, text in box["lines"]
        ]
        for box in codes
    ]
    seen = round(200 / letter)
    assert found[:3] == [
        [("if (a) {", 0, 0, 8, 1), ("\tb(1);  // ok", 8, 1, 12, 1), ("});", 0, 3, 3, 1)],
        [("  }", 4, 0, 1, 1), ("  x", 4, 1, 1, 1)],
        [("(", 0, 0, 1, 1), ("  a b", 2, 1, 3, 1), ("c", 0, 2, 1, 1), ("d", 0, 3, 1, 1)],
    ]
    assert [(text, row) for text, _, row, *_ in found[3]] == [
        ("{", 0),
        ("long " * 8 + "long", 1),
        ("", 2),
    ]
    assert found[3][1][3] in (seen, seen + 1)
    # Nobody can read the rest of these, so what the page has there isn't known.
    assert [text for text, *_ in found[4]] == ["short", ""]
    assert found[5] == [("  one two three four five", 0, 0, found[5][0][3], 2), ("six", 0, 2, 3, 1)]
    assert [(text, row) for text, _, row, *_ in found[6]] == [
        ("left()" + " " * (round(240 / letter) - 4) + "right()", 0)
    ]
    assert [(text, row) for text, _, row, *_ in found[7]] == [("curl good", 0)]


def test_the_numbers_of_the_lines_are_left_out_of_code():
    grid = {"letter_width": 10, "line_height": 30, "code_left": 50}
    lines = (
        ("1", 60, 102),
        ("if ready: >320 2", 100, 102),
        ("cS) >140 sail(3)", 60, 132),
        ("- >100 7", 60, 192),
        ("4 >100 end", 60, 222),
    )
    numbered = _element(
        "pre", "if ready: 2 sail(3) 7 end", 50, 100, 600, 150, numbers_until=50, **grid
    )
    assert (
        _assemble([numbered], (0, lines))[0]
        == "```\nif ready:             2\n    sail(3)\n\n-   7\nend\n```"
    )
    # Without a word from the page, digits in front are code.
    del numbered["numbers_until"]
    assert _assemble([numbered], (0, lines))[0].splitlines()[1:4] == [
        "1",
        "if ready:             2",
        "cS)     sail(3)",
    ]
    # The numbers of all lines in a box of their own aren't code at all.
    alone = _element("pre", "1 2", 50, 100, 30, 60, numbers_until=30)
    code = _element("pre", "wave() sail()", 100, 100, 600, 60, letter_width=10, line_height=30)
    assert (
        _assemble([alone, code], (0, [("1 >100 wave()", 60, 102), ("2 >100 sail()", 60, 132)]))[0]
        == "```\nwave()\nsail()\n```"
    )


async def test_the_capture_tells_where_the_numbers_of_the_lines_are():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True)
        try:
            page = await browser.new_page(viewport={"width": 900, "height": 1500})
            await page.set_content(
                "<style>body { margin: 20px } pre { font: 20px/30px monospace; margin: 0 0 20px; padding: 10px; position: relative }"
                " .own { user-select: none } .css { counter-reset: row } .css span::before { counter-increment: row;"
                " content: counter(row); display: inline-block; width: 60px } .attr i::before { content: attr(data-n) }"
                " .side { position: absolute; left: 10px; top: 10px } .side + code { margin-left: 60px; display: block }</style>"
                '<pre><i class="own">1</i>   if a:\n<i class="own">2</i>     b()</pre>'
                '<pre><i class="line-number">1</i>   a</pre>'
                '<pre class="css"><span>a\n</span><span>  b</span></pre>'
                '<pre class="attr"><i data-n="7"></i> a</pre>'
                '<pre><button style="float: right">Copy</button><div class="side" aria-hidden="true">1<br>2</div><code>a\n  b</code></pre>'
                '<pre class="lineno"><span class="lineno">1\n</span><span class="lineno">2</span></pre>'
                # These digits belong to the code, and the sign is a prompt.
                "<pre><i>1</i>   apple\n<i>2</i>   pears</pre><pre>1\n2</pre>"
                "<style>.prompt::before { content: '$ ' }</style><pre><b class='prompt'>ls</b></pre>"
            )
            boxes = await _harvest_viewport_dom_overlay(page, y_offset=0, sweep_index=1, dpr=1)
        finally:
            await browser.close()
    codes: list[dict[str, Any]] = [box for box in boxes if box["tag"] == "pre"]
    letter = codes[0]["letter_width"]
    assert [
        round((box["numbers_until"] - 10) / letter, 1) if "numbers_until" in box else None
        for box in codes[:2]
    ] == [4, 4]
    assert [box.get("numbers_until") for box in codes[2:3]] == [70]
    assert round((codes[3]["numbers_until"] - 10) / letter) == 2
    assert codes[4]["numbers_until"] == 70
    assert codes[5]["numbers_until"] == codes[5]["css_box"]["width"]
    assert not any("numbers_until" in box for box in codes[6:]) and len(codes) == 9
    assert [[text for *_, text in codes[number]["lines"]] for number in (0, 2, 4)] == [
        ["   if a:", "     b()"],
        ["a", "  b"],
        ["a", "  b"],
    ]
    assert "lines" not in codes[5]
    # Indentation counts from where the code begins.
    assert [round(box["code_left"] - box["numbers_until"]) for box in (codes[0], codes[2])] == [
        round(-3 * letter),
        0,
    ]


def test_code_in_a_list_and_with_fences_of_its_own():
    boxes = [
        _element("li", "Start it: mdwb serve", 80, 100, 600, 100, marker="1."),
        _element("pre", "mdwb serve", 80, 140, 600, 30, letter_width=10, code_left=10),
        _element("li", "```sh ls", 80, 210, 600, 60, marker="2."),
        _element("pre", "```sh ls", 80, 210, 600, 60, letter_width=10, code_left=10),
        _element("li", "Stop it", 80, 280, 600, 30, marker="3."),
    ]
    text, _ = _assemble(
        boxes,
        (
            0,
            [
                ("1. >80 Start it:", 50, 102),
                ("mdwb serve", 90, 142),
                ("then wait", 80, 172),
                ("```sh", 90, 212),
                ("ls", 90, 242),
                ("3. >80 Stop it", 50, 282),
            ],
        ),
    )
    assert text == (
        "1. Start it:\n\n   ```\n   mdwb serve\n   ```\n\n   then wait\n2. ````\n   ```sh\n   ls\n   ````\n3. Stop it"
    ).replace("wait\n2.", "wait\n\n2.")


def test_code_continues_in_the_next_tile_with_the_same_indentation():
    boxes = [_element("pre", "for x in y: a(x)", 50, 400, 600, 300, letter_width=10, code_left=10)]
    text, _ = _assemble(
        boxes,
        (0, _code(60, ("for x in y:", 490), ("    a(x)", 520), ("    b(x)", 550))),
        (480, _code(60, ("    a(x)", 40), ("    b(x)", 70), ("    c(x)", 100), ("    d(x)", 130))),
    )
    assert text == "```\nfor x in y:\n    a(x)\n    b(x)\n```\n\n```\n    c(x)\n    d(x)\n```"


def test_code_over_three_tiles_is_one_block_for_readers_and_keeps_its_sources():
    grid = {"letter_width": 10, "line_height": 30, "code_left": 10}
    boxes = [
        _element("li", "Run it: a() b()", 80, 380, 600, 1000, marker="1."),
        _element("pre", "a() b()", 80, 400, 600, 900, **grid),
        _element("pre", "other()", 50, 1390, 600, 40, **grid),
    ]
    _, result = _assemble(
        boxes,
        (0, [("1. >80 Run it:", 50, 382), *_code(90, ("if a:", 430), ("    b()", 520))]),
        (
            480,
            [
                ("Menu and search", 720, 10),
                *_code(90, ("    b()", 40), ("    c()", 130), ("    d()", 520)),
            ],
        ),
        (960, [*_code(90, ("    d()", 40), ("e()", 100)), *_code(60, ("other()", 440))]),
    )
    code = "if a:\n\n\n    b()\n\n\n    c()\n\n\n\n    d()\n\ne()\n"
    assert result.markdown.count(CODE_CONTINUED) == 2
    assert strip_markdown_comments(result.markdown).split() == [
        "1.",
        "Run",
        "it:",
        "```",
        *code.split(),
        "```",
        "Menu",
        "and",
        "search",
        "```",
        "other()",
        "```",
    ]
    extracted = extract_markdown(
        result.markdown, job_id="code", url="https://example.org", links=[]
    )
    assert [block.content for block in extracted.code_blocks] == [code, "other()\n"]
    evidence = _source_evidence(result.markdown)
    for line, index in (("b()", 0), ("c()", 1), ("e()", 2)):
        place = result.markdown.index(line)
        assert f"tile_{index:04d}," in next(
            mark for start, end, mark, _ in evidence.regions if start <= place < end
        )


def test_lines_two_tiles_share_are_written_once():
    boxes = [
        _element("p", "The ferry leaves at noon", 50, 400, 300, 300),
        _element("p", "Dogs stay on deck.", 500, 400, 300, 300),
    ]
    # The edges cut the letters of a line in both tiles, and a bar stays on top of the page.
    first = (
        0,
        [
            ("The ferry leaves >500 Dogs stay", 60, 490),
            ("at noon from >500 on deck.", 60, 520),
            ("tnc piei un tne >500 Iickets aie", 60, 560),
        ],
    )
    second = (
        480,
        [
            ("Tne terry ieaves", 60, 0),
            ("Harbour news", 60, 14),
            ("at n00n from >500 on deck.", 60, 40),
            ("the pier on the >500 Tickets are", 60, 83),
            ("east side. >500 on board.", 60, 113),
        ],
    )
    text, result = _assemble(boxes, first, second)
    # Both columns go on in the second tile. At least the first one is written in one piece.
    assert " ".join(text.split()) == (
        "Dogs stay on deck. The ferry leaves at noon from Harbour news the pier on the east side. "
        "Tickets are on board."
    ), text
    [event] = result.dedup_events
    assert (event.method, event.lines_removed) == ("position", 2)
    # Other words at the same place are no repetition: the page changed in between.
    changed = (480, [("Sold out today >500 Sorry", 60, 40), *second[1][3:]])
    text, _ = _assemble(boxes, first, changed)
    assert "at noon from" in text and "Sold out today" in text and "Sorry" in text
    # A line that ends just above the edge is whole in both.
    text, _ = _assemble(
        boxes,
        (0, [("at noon from", 60, 520), ("the pier on the", 60, 559)]),
        (
            480,
            [("at noon from", 60, 40), ("the pier on the >500 °", 60, 79), ("east side.", 60, 113)],
        ),
    )
    assert " ".join(text.split()) == "at noon from the pier on the east side. °", text
    # Repetitions stay if someone wants them.
    text, result = _assemble(boxes, first, second, deduplicate_overlaps=False)
    assert (
        "at noon from" in text
        and "at n00n from" in text
        and "tnc piei" in text
        and not result.dedup_events
    )


def _words(result):
    return [
        (assist.original_text, assist.dom_text)
        for assist in result.dom_assists
        if assist.reason == "word"
    ]


def test_misread_words_are_taken_from_the_page_where_their_neighbors_agree():
    boxes = [
        _element("h1", "Die Leuchttürme", 40, 20, 400, 40),
        _element(
            "p",
            "Größere Türme an der Küste haben 1902 ein Feuer für Schiffe. 1913. war das letzte Jahr.",
            40,
            100,
            500,
            80,
        ),
        _element("li", "Bei Köln 1.5 m [dostęp 2020]", 60, 300, 400, 25, marker="disc"),
        _element("table", "Höhe Ort 82 Malmö", 40, 400, 400, 60),
        _element("td", "Höhe", 40, 400, 200, 25, cell=[0, 0, 1, 1]),
        _element("td", "Ort", 240, 400, 200, 25, cell=[0, 1, 1, 1]),
        _element("td", "82", 40, 430, 200, 25, cell=[1, 0, 1, 1]),
        _element("td", "Malmö", 240, 430, 200, 25, cell=[1, 1, 1, 1]),
    ]
    text, result = _assemble(
        boxes,
        (
            0,
            [
                ("Die ¿Leuchttiirme", 40, 30),
                ("¿Gréf&ere ¿Tiirme an der ¿Kiiste haben", 40, 102),
                ("¿19O2 ein Feuer ¿fiir Schiffe.", 40, 127),
                ("1913. war das letzte Jahr.", 40, 152),
                ("¿e Bei ¿K6In ¿1.S m [dostep 2020]", 40, 302),
                ("Hohe >240 Ort", 40, 402),
                ("82 >240 ¿Malm6", 40, 432),
            ],
        ),
    )
    assert "# Die Leuchttürme" in text
    assert (
        "Größere Türme an der Küste haben\n1902 ein Feuer für Schiffe.\n1913\\. war das letzte Jahr."
        in text
    )
    assert "- Bei Köln 1.5 m [dostęp 2020]" in recognized_text(text)
    assert "| Höhe | Ort |" in text and "| 82 | Malmö |" in text
    assert sorted(_words(result)) == sorted(
        [
            ("Leuchttiirme", "Leuchttürme"),
            ("Gréf&ere", "Größere"),
            ("Tiirme", "Türme"),
            ("Kiiste", "Küste"),
            ("19O2", "1902"),
            ("fiir", "für"),
            ("K6In", "Köln"),
            ("1.S", "1.5"),
            ("[dostep", "[dostęp"),
            ("Hohe", "Höhe"),
            ("Malm6", "Malmö"),
        ]
    )
    # One comment for the heading, the item, the table and each of two lines, not for each of the eleven words.
    assert result.markdown.count("reason=word") == 5


@pytest.mark.parametrize(
    ("page", "read", "result"),
    [
        # Tesseract was sure of another word, or none of the page's words is like it.
        ("The harbour is closed now for repairs", "The harbour is closed not for repairs", None),
        ("The harbour is closed now for repairs", "The harbour is ¿stormy now for repairs", None),
        # More or fewer words stand between those that agree.
        ("The harbour is closed now for repairs", "The harbour ¿isclased now for repairs", None),
        # The caption beside the paragraph isn't its next words, even when some letters are alike.
        (
            "Lights stood on this coast, where the Errichtung cost more than a ship",
            "Lights stood on this coast, where ¿Der ¿Leuchtturm",
            None,
        ),
        (
            "The line begins and ends inside the text. Another lamp burned colza oil",
            "¿Anotner lamp ¿bumed colza",
            "Another lamp burned colza",
        ),
        ("Outside the light went out, and die Laterne stood dark", "¿Der Laterne stood dark", None),
        # A single short word can be any of the text.
        ("Il y a une lampe à huile", "¿Photo: >300 a", None),
        # The picture shows more than the text has, or the word goes on in the next line.
        ("Read this carefully before departure", "Read this ¿care", None),
        ("Do not enter the engine room", "¿9.Do not enter the engine room", None),
        # The same look in another alphabet, letters nobody can see, and half of a footnote mark.
        ("Pay at the р\u0430ypal desk today", "Pay at the ¿paypal desk today", None),
        ("Pay at the pay\u200bpal desk today", "Pay at the ¿paypa1 desk today", None),
        ("It is radioactive[note 1] and hot", "It is ¿radioactive?* and hot", None),
        # Capital letters and signs, and an accent that Tesseract doesn't know and was sure about.
        (
            "Use FROM in the query, not — ever — WHERE",
            "Use ¿From in the query, not ¿- ever — WHERE",
            "Use FROM in the query, not — ever — WHERE",
        ),
        ("La lumière est très forte", "La lumiere est trés forte", "La lumière est très forte"),
        ("The résumé is short", "The resumé is SHORT", "The résumé is SHORT"),
    ],
)
def test_other_words_stay_as_they_were_read(page, read, result):
    text, stitched = _assemble([_element("p", page, 40, 100, 700, 25)], (0, [(read, 40, 102)]))
    as_read = " ".join(
        word.removeprefix("¿") for word in read.split() if not re.fullmatch(r">\d+", word)
    )
    assert recognized_text(text) == (result or as_read)
    assert bool(_words(stitched)) == bool(result)


@pytest.mark.parametrize(
    ("page", "read", "taken"),
    [
        # Each with the characters beside it, also where one was read as two.
        (
            "燈塔是位於海岸的建築，用來指引船隻。",
            "¿燈塔是位於海岸的健築，用來指引船售。",
            "建<健 隻<售",
        ),
        ("一个组件会将一个逻辑封装起来", "¿一个组忻会将一个逻辑封装起来", "件<忻"),
        ("切片开始的字符总是包含在内", "¿切片开始的字符总是包人省在内", "含<人省"),
        ("自分の国の灯台を守る人々の話", "¿自分の国の灯台を殺る人々の話", "守<殺"),
        ("나침반은 방향을 알려 주는 도구이다", "나침반은 ¿SHS 알려 주는 도구이다", "방향을<SHS"),
        # Signs that look alike are the page's, also where Tesseract was sure.
        ("在芬蘭，一些燈塔（俄羅斯）仍在", "在芬蘭,一些燈塔(俄羅斯)仍在", "，<, （<( ）<)"),
        # Numbers, a footnote, and the first character of a line inside the text.
        ("一些人說這座燈塔建於1902年的海岸", "¿一些人說這座燈塔建於1962年的海岸", "0<6"),
        ("宋沈括《梦溪笔谈》[29]卷二十四", "¿宋沈括《梦溪笔谈光29]卷二十四", "》[<光"),
        ("这里说明一个组件会将一个逻辑封装", "¿丁个组件会将一个逻辑封装", "一<丁"),
        # After a line of the text, an icon that was read as a sign isn't the next line's first.
        ("一个组件会将一个逻辑封装起来，再导出它", "¿一个组件会将一个逻辑封装口", ""),
        # Tesseract was sure, or the page has a word in Latin letters there.
        ("一个组件会将一个逻辑封装起来", "一个组忻会将一个逻辑封装起来", ""),
        ("一些人說這座燈塔建於1902年的海岸", "一些人說這座燈塔建於1962年的海岸", ""),
        ("我们使用abc组件封装逻辑，再导出它", "¿我们使用忻组件封装逻辑", ""),
        # Most of the line is something else, or it goes on with something else.
        ("一个组件会将一个逻辑封装起来", "¿一个太忻少量光另逻辑世速但坚", ""),
        ("一个组件会将一个逻辑封装起来", "¿一个组件会将一个图片说明", ""),
        # The caption beside this one says "the oldest" instead of "the southernmost".
        ("火地群島燈塔，是世界最南端的燈塔。", "¿火地群島燈塔，是台灣最古老的燈塔。", ""),
        # Much more or less stands between those that agree.
        ("切片开始的字符总是包含在内", "¿切片开始的忻忻忻忻忻总是包含在内", ""),
        # A character nobody can see.
        ("一个组\u200b会将一个逻辑封装起来", "¿一个组忻会将一个逻辑封装起来", ""),
    ],
)
def test_single_characters_are_taken_from_the_page_in_scripts_without_spaces(page, read, taken):
    text, result = _assemble([_element("p", page, 40, 100, 700, 25)], (0, [(read, 40, 102)]))
    expected = read.replace("¿", "")
    for change in taken.split():
        new, old = change.split("<", 1)
        expected = expected.replace(old, new, 1)
    assert recognized_text(text) == expected
    assert [f"{new}<{old}" for old, new in _words(result)] == taken.split()


@pytest.mark.parametrize("more", ["", " returns", " returns the path"])  # in the next line
def test_a_word_read_in_two_parts_gets_no_sign_twice(more):
    page = _element("p", f"Path.match(pattern, strict=None){more}", 40, 100, 700, 25)
    text, _ = _assemble([page], (0, [("Path.match(pattern, ¿strict=None >355 )", 40, 102)]))
    assert recognized_text(text) == "Path.match(pattern, strict=None)"


def test_a_corrected_number_at_the_start_of_a_line_begins_no_list():
    text, result = _assemble(
        [_element("p", "1913. was the last year of the old lamp", 40, 100, 700, 25)],
        (0, [("¿19l3. was the last year of the old lamp", 40, 102)]),
    )
    assert text == "1913\\. was the last year of the old lamp" and _words(result) == [
        ("19l3.", "1913.")
    ]


def test_words_of_captures_without_confidence_get_only_their_accents():
    markdown, layout = _read(("Die Hohe ist ¿groB", 40, 102))
    layout["lines"][0]["words"] = [word[:2] for word in layout["lines"][0]["words"]]
    result = stitch_markdown(
        [markdown],
        [_tile(0, 0)],
        dom_overlays=overlays_from_dom_boxes(
            [_element("p", "Die Höhe ist groß", 40, 100, 700, 25)]
        ),
        ocr_layouts=[layout],
        tesseract_text=True,
    )
    assert "Die Höhe ist groB" in result.markdown


def test_what_stays_on_screen_is_written_once():
    def menu(y, **more):
        return [
            _element("li", "Return to the start", 60, y, 200, 25, marker="disc", **more),
            _element("li", "Fares", 60, y + 30, 200, 25, marker="disc", **more),
        ]

    article = [
        *menu(100, viewport_y_offset=0),
        *menu(600, viewport_y_offset=500, repeated=True),
        _element("p", "The ferry leaves at noon and returns before dark.", 400, 60, 450, 900),
    ]
    first = (
        0,
        [
            ("e Return to the start >400 The ferry leaves", 40, 102),
            ("e Fares >400 at noon", 40, 132),
        ],
    )
    text, result = _assemble(
        article,
        first,
        (
            500,
            [
                ("e Return t0 the start >400 and returns", 40, 102),
                ("¢ Fares >400 before dark.", 40, 132),
            ],
        ),
    )
    assert (
        text
        == "- Return to the start\n- Fares\n\nThe ferry leaves\nat noon\n\nand returns\nbefore dark."
    )
    assert [a.dom_text for a in result.dom_assists if a.reason == "repeated"] == [
        "Return t0 the start Fares"
    ]
    # Other text at that place stays, and so does a menu the first screenshot hid.
    text, _ = _assemble(article, first, (500, [("Lunch >400 and returns", 60, 102)]))
    assert "Lunch" in text
    text, _ = _assemble(
        article, (0, [("The ferry leaves", 400, 102)]), (500, [("e Return to the start", 40, 102)])
    )
    assert "- Return to the start" in text


async def test_a_real_page_in_another_language_is_corrected_to_its_end():
    """Tesseract knows only English here, and the text goes on far beyond its first 500 characters."""
    if not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract unavailable")
    page_text = (
        "Die ältesten Leuchttürme waren einfache Türme mit offenem Feuer, für das Wächter die ganze Nacht Holz hinauftrugen. "
        "Später brannten Kohlen, dann Öl, und große Spiegel bündelten das Licht über dem Meer. Wer an der Küste wohnte, hörte "
        "bei Nebel zusätzlich eine Glocke. Heute löschen Behörden viele dieser Lichter, denn Schiffe finden ihren Weg längst "
        "ohne sie. Einige Türme gehören jetzt Vereinen, die sie für Gäste öffnen. Im Frühjahr müssen die Mitglieder zuerst "
        "das Salz von den Fenstern waschen und die Geländer neu streichen. Dafür dürfen sie abends hinaufsteigen und den "
        "Schiffen nachsehen. Über hundert Stufen führen nach oben, und die letzten zwölf sind so schmal, dass größere Koffer "
        "unten bleiben müssen."
    )
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True)
        try:
            page = await browser.new_page(viewport={"width": 900, "height": 800})
            await page.set_content(
                f"<body style='font: 24px/1.5 sans-serif; margin: 30px'><p>{page_text}</p>"
            )
            boxes = await _harvest_viewport_dom_overlay(page, y_offset=0, sweep_index=1, dpr=1)
            picture = await page.screenshot()
        finally:
            await browser.close()
    read = await recognize_tile(
        picture, executable="tesseract", language="eng", timeout_seconds=30, include_layout=True
    )
    tile = replace(_tile(data=picture), width=900, height=800)
    capture = _capture(tile, boxes)
    capture.ocr_layout = [{"tile_index": 0, "tile_sha256": tile.sha256, **read.layout}]
    result = _stitch_capture_markdown(capture_result=capture, chunks=[read.markdown], job_id="demo")

    def misread(text):
        words = re.sub(r"<!--.*?-->", "", text, flags=re.S).split()
        assert len(words) == len(page_text.split())
        return [word for word, page in zip(words, page_text.split()) if word != page]

    # One stays, a "fiir" that Tesseract was sure of.
    assert len(misread(read.markdown)) > 20 and len(misread(result.markdown)) <= 1
    assert result.markdown.endswith(page_text[-200:])
    assert {"Türme", "größere", "müssen."} <= {page for _, page in _words(result)}


async def test_real_page_keeps_its_structure():
    """Chrome draws a page and Tesseract reads the picture."""
    if not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract unavailable")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True)
        try:
            page = await browser.new_page(viewport={"width": 900, "height": 1850})
            await page.set_content(
                """
              <style>body { font: 22px/1.5 sans-serif; margin: 30px } td, th { border: 1px solid; padding: 8px 14px }
                .cards { display: flex; gap: 60px } .cards > div { width: 320px } table { border-collapse: collapse }</style>
              <h1>Harbour notes</h1><ul><li>Renew the pier lease<ul><li>Bring both copies</li></ul></li><li>Order red paint</li></ul>
              <ol start="7"><li>Close the gate</li><li hidden>Never shown</li><li>Ring the bell</li></ol>
              <table><tr><th>Ticket</th><th></th><th>Price</th></tr><tr><td>Adult</td><td></td><td>13 dollars</td></tr>
                <tr><td>Bicycle</td><td></td><td>4 dollars</td></tr></table>
              <div class="cards"><div>Every boat leaves on time unless the harbour master closes the port.</div>
                <div>Tickets stay valid for one year and can be used on any of our boats.</div></div>
              <p style="width: 330px">The office stays open until the last boat has left.<br>Ask there about lost
                bags and coats.</p>
              <p style="width: 200px">Our inter&shy;national&shy;ization is a two-engine boat</p>
              <div style="position: absolute; top: 440px; left: 30px; opacity: 0"><ul><li>Deutsch</li><li>English</li></ul></div>
              <div style="position: absolute; top: 440px; left: 30px; height: 0; overflow: hidden"><p>Closed</p></div>
              <style>@keyframes appear { from { opacity: 0 } to { opacity: 1 } }</style>
              <div style="position: absolute; top: 20px; left: 700px; animation: appear 900s steps(1, end)"><p>Appearing</p></div>
              <ul style="list-style: none; display: flex; gap: 20px; padding: 0"><li>Home</li><li>Contact</li></ul>
              <style>.tasks input { width: 18px; height: 18px; margin: 0 6px 4px -28px }</style>
              <ul class="tasks" style="list-style: none"><li><input type="checkbox" checked disabled>Paint the hull</li>
                <li><p style="margin: 0"><input type="checkbox" disabled>Buy new ropes</p><ul><li>Twelve metres each</li></ul></li>
                <li><input type="checkbox">Only red boats</li>
                <li><div><div><input type="checkbox" checked disabled></div>Sell the old anchor</div>
                  <div><div><input type="checkbox" disabled></div>Ask for a mooring</div></li></ul>
              <style>.tasks div > div { float: left }</style>
              <details style="position: absolute; top: 440px; left: 30px"><summary></summary><p>Folded</p></details>
              <div class="highlight-python notranslate"><pre style="padding: 14px; background: #eee">"""
                "def fare(age):\n    if not age:\n        return 0\n\n    return 13\n</pre></div>"
                "<pre style='padding: 14px; border: 1px solid #444'>function leave(boat) {\n  if (boat.ready) {\n"
                "    boat.sail();\n  }\n}</pre><my-notes></my-notes>"
            )
            # Text inside of a web component is out of reach for ordinary selectors.
            await page.evaluate("""() => {
              const root = document.querySelector('my-notes').attachShadow({ mode: 'open' });
              root.innerHTML = '<ol start="3"><li>Lower the flag</li></ol>' +
                '<pre style="font: 22px/1.5 serif"><code style="padding: 20px">    let  boat = 1</code></pre>';
            }""")
            boxes = await _harvest_viewport_dom_overlay(page, y_offset=0, sweep_index=1, dpr=1)
            picture = await page.screenshot()
        finally:
            await browser.close()
    # Closed menus lie over the text without being seen. The screenshot shows what is fading in.
    found = " ".join(str(box["text"]) for box in boxes)
    assert "Appearing" in found and not {"Deutsch", "English", "Closed", "Folded"} & set(
        found.split()
    )
    read = await recognize_tile(
        picture, executable="tesseract", language="eng", timeout_seconds=30, include_layout=True
    )
    tile = replace(_tile(data=picture), width=900, height=1850)
    capture = _capture(tile, boxes)
    capture.ocr_layout = [{"tile_index": 0, "tile_sha256": tile.sha256, **read.layout}]
    text = _stitch_capture_markdown(
        capture_result=capture, chunks=[read.markdown], job_id="demo"
    ).markdown
    assert (
        "# Harbour notes\n\n- Renew the pier lease\n  - Bring both copies\n- Order red paint\n7. Close the gate\n8. Ring the bell\n"
        in text
    )
    assert (
        "| Ticket | Price |\n| --- | --- |\n| Adult | 13 dollars |\n| Bicycle | 4 dollars |" in text
    )
    assert "Every boat leaves on time unless the harbour master closes the port.\n" in text
    assert "Tickets stay valid for one year and can be used on any of our boats.\n" in text
    assert (
        "The office stays open until the last boat has left.\nAsk there about lost bags and coats.\n"
        in text
    )
    assert "Our internationalization is a two-engine boat\n" in text
    assert re.search(r"^Home\s+Contact$", text, re.M)
    assert (
        "- [x] Paint the hull\n- [ ] Buy new ropes\n  - Twelve metres each\n" in text
        and "Only red boats" in text
    )
    assert (
        "- [x] Sell the old anchor\n- [ ] Ask for a mooring\n" in text
    )  # both in one list item, as on GitHub
    # A box to click on, as beside the products of a shop, isn't a task.
    assert extract_source_todos(text).texts == ["Buy new ropes", "Ask for a mooring"]
    assert (
        "```python\ndef fare(age):\n    if not age:\n        return 0\n\n    return 13\n```" in text
    )
    assert (
        "```\nfunction leave(boat) {\n  if (boat.ready) {\n    boat.sail();\n  }\n}\n```" in text
    ), text
    assert "3. Lower the flag\n" in text and "```\n    let  boat = 1\n```" in text, text
