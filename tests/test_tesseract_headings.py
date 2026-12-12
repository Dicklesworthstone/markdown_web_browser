"""Heading recovery for plain OCR backed by captured viewport geometry."""

from __future__ import annotations

from dataclasses import replace
import hashlib
from io import BytesIO
import shutil

from PIL import Image, ImageDraw, ImageFont
import pytest

from app.capture import CaptureManifest, CaptureResult, ScrollPolicy, SweepStats
from app.citations import _locate_span, inline_markdown_links
from app.dom_links import DomHeading, DomTextOverlay, overlays_from_dom_boxes
from app.jobs import _parse_markdown_sections, _stitch_capture_markdown
from app.stitch import stitch_markdown
from app.tesseract import _literal_markdown, recognize_tile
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
