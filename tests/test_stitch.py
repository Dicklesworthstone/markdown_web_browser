from __future__ import annotations

from bs4 import BeautifulSoup
import mistune
import pytest

from app.citations import _source_evidence, strip_markdown_comments
from app.extraction import extract_markdown

from app.dom_links import (
    DomHeading,
    DomTextOverlay,
    extract_dom_text_overlays,
    normalize_heading_text,
    overlays_from_dom_boxes,
)
from app.stitch import read_pdf_text, stitch_markdown
from app.tiler import TileSlice


def _tile(
    index: int,
    viewport_y: int,
    *,
    top_sha: str | None = None,
    bottom_sha: str | None = None,
    height: int = 100,
    source_y: int | None = None,
) -> TileSlice:
    return TileSlice(
        index=index,
        png_bytes=b"",
        sha256=f"sha{index}",
        width=100,
        height=height,
        scale=2.0,
        source_y_offset=viewport_y if source_y is None else source_y,
        viewport_y_offset=viewport_y,
        overlap_px=120,
        top_overlap_sha256=top_sha,
        bottom_overlap_sha256=bottom_sha,
    )


def test_stitch_inserts_provenance_comments() -> None:
    tiles = [_tile(0, 0), _tile(1, 400)]
    chunks = ["First chunk", "Second chunk"]

    result = stitch_markdown(chunks, tiles)
    output = result.markdown

    assert "viewport_y=0" in output
    assert "viewport_y=400" in output
    assert "overlap_px=120" in output


def test_stitch_normalizes_heading_and_notes_original() -> None:
    tiles = [_tile(0, 0)]
    result = stitch_markdown(["#### Deep Heading"], tiles)
    output = result.markdown

    assert "## Deep Heading" in output
    assert "<!-- normalized-heading: #### Deep Heading -->" in output


def test_stitch_uses_dom_outline_for_heading_levels() -> None:
    tiles = [_tile(0, 0)]
    dom_headings = [DomHeading(text="Long Heading", level=4, normalized="long heading")]

    result = stitch_markdown(["###### Long Heading"], tiles, dom_headings=dom_headings)
    output = result.markdown

    assert "#### Long Heading" in output  # DOM level honored even when deeper than clamp
    assert "<!-- normalized-heading: ###### Long Heading -->" in output


def test_stitch_dedupes_table_headers_with_overlap_match() -> None:
    tiles = [
        _tile(0, 0, bottom_sha="aaa"),
        _tile(1, 400, top_sha="aaa"),
    ]
    chunk1 = "| Col |\n| --- |\n| A |\n"
    chunk2 = "| Col |\n| --- |\n| B |\n"

    result = stitch_markdown([chunk1, chunk2], tiles)
    output = result.markdown

    assert output.count("| Col |") == 1  # header only once
    # The duplicate content is removed via overlap-dedup when tiles have matching overlap hashes
    assert "overlap-dedup:" in output or "table-header-trimmed reason=identical" in output


def test_stitch_keeps_table_headers_without_overlap_match() -> None:
    tiles = [
        _tile(0, 0, bottom_sha="aaa"),
        _tile(1, 400, top_sha="bbb"),
    ]
    chunk1 = "| Col |\n| --- |\n| A |\n"
    chunk2 = "| Col |\n| --- |\n| B |\n"

    result = stitch_markdown([chunk1, chunk2], tiles)
    output = result.markdown

    assert output.count("| Col |") == 2  # second header retained without overlap agreement


def test_stitch_emits_seam_marker_for_matching_overlap() -> None:
    tiles = [
        _tile(0, 0, bottom_sha="aaa"),
        _tile(1, 400, top_sha="aaa"),
    ]
    result = stitch_markdown(["chunk A", "chunk B"], tiles)
    output = result.markdown

    assert "seam-marker: prev=tile_0000" in output


def test_seam_marker_includes_hash_when_present() -> None:
    tiles = [
        _tile(0, 0, bottom_sha=None),
        _tile(1, 400, top_sha=None),
    ]
    tiles[0].seam_bottom_hash = "abc123"
    tiles[1].seam_top_hash = "abc123"

    result = stitch_markdown(["chunk A", "chunk B"], tiles)
    output = result.markdown

    assert "seam_hash=abc123" in output


def test_seam_marker_events_recorded_when_seam_hint_used() -> None:
    tiles = [
        _tile(0, 0, bottom_sha="mismatch-a"),
        _tile(1, 400, top_sha="mismatch-b"),
    ]
    tiles[0].seam_bottom_hash = "seam99"
    tiles[1].seam_top_hash = "seam99"

    result = stitch_markdown(["chunk A", "chunk B"], tiles)

    seam_events = getattr(result, "seam_marker_events")
    assert seam_events, "expected seam marker usage to be recorded"
    event = seam_events[0]
    assert event.prev_tile_index == 0
    assert event.curr_tile_index == 1
    assert event.seam_hash == "seam99"


def test_table_header_similarity_trim() -> None:
    tiles = [
        _tile(0, 0, bottom_sha="aaa"),
        _tile(1, 400, top_sha="aaa"),
    ]
    chunk1 = """| Col |
| --- |
| A |
"""
    chunk2 = """|  Col  |
| --- |
| B |
"""

    result = stitch_markdown([chunk1, chunk2], tiles)
    output = result.markdown

    assert output.count("| Col") == 1
    assert "table-header-trimmed reason=similar" in output


def test_table_header_trim_skips_leading_blank_lines_and_comments() -> None:
    tiles = [
        _tile(0, 0, bottom_sha="aaa"),
        _tile(1, 400, top_sha="aaa"),
    ]
    chunk1 = """| Name | Value |
| ---- | ----- |
| A | 1 |
"""
    chunk2 = """
<!-- normalized-heading: ### Stats -->
| Name | Value |
| ---- | ----- |
| B | 2 |
"""

    result = stitch_markdown([chunk1, chunk2], tiles)
    output = result.markdown

    assert output.count("| Name | Value |") == 1
    assert "table-header-trimmed reason=identical" in output


def test_dom_assist_overlays_low_confidence_line() -> None:
    tiles = [_tile(0, 0)]
    overlays = [
        DomTextOverlay(
            text="Revenue Q4", normalized="revenue q4", source="figcaption", y=10, height=20
        )
    ]
    chunk = "Revenue Q4???"

    result = stitch_markdown([chunk], tiles, dom_overlays=overlays)

    assert "Revenue Q4" in result.markdown
    assert result.dom_assists[0].reason == "punctuation"


def test_dom_assist_hyphen_break_merges_lines() -> None:
    tiles = [_tile(0, 0)]
    overlay_text = "Revenue Growth"
    overlays = [
        DomTextOverlay(
            text=overlay_text,
            normalized=normalize_heading_text(overlay_text),
            source="h2",
            y=10,
            height=20,
        )
    ]
    chunk = "## Revenue-\n growth"

    result = stitch_markdown([chunk], tiles, dom_overlays=overlays)

    assert "## Revenue Growth" in result.markdown
    assert "\n growth" not in result.markdown
    assert result.dom_assists[0].reason == "hyphen-break"
    assert "Revenue-" in result.dom_assists[0].original_text


def test_dom_assist_preserves_list_prefix() -> None:
    tiles = [_tile(0, 0)]
    overlays = [
        DomTextOverlay(
            text="Revenue Growth", normalized="revenue growth", source="li", y=10, height=20
        )
    ]
    chunk = "- Revenue Growth???"

    result = stitch_markdown([chunk], tiles, dom_overlays=overlays)

    assert "- Revenue Growth" in result.markdown


def test_dom_assist_queue_consumes_duplicate_normalized_entries() -> None:
    tiles = [_tile(0, 0), _tile(1, 400)]
    overlays = [
        DomTextOverlay(
            text="Revenue Growth", normalized="revenue growth", source="h2", y=10, height=20
        ),
        DomTextOverlay(
            text="Revenue Growth!!", normalized="revenue growth", source="h2", y=410, height=20
        ),
    ]
    chunks = ["## Revenue-\n growth", "## Revenue-\n growth"]

    result = stitch_markdown(chunks, tiles, dom_overlays=overlays)

    assert "Revenue Growth!!" in result.markdown
    dom_texts = [entry.dom_text for entry in result.dom_assists]
    assert dom_texts == ["Revenue Growth", "Revenue Growth!!"]


def test_dom_assist_skips_code_fence_blocks() -> None:
    tiles = [_tile(0, 0)]
    overlays = [
        DomTextOverlay(
            text="Function foo", normalized="function foo", source="code", y=10, height=20
        )
    ]
    chunk = """```
function foo???
```"""

    result = stitch_markdown([chunk], tiles, dom_overlays=overlays)

    assert not result.dom_assists
    assert "function foo???" in result.markdown


def test_dom_assist_detects_spaced_letters() -> None:
    tiles = [_tile(0, 0)]
    overlays = [
        DomTextOverlay(text="Revenue", normalized="revenue", source="heading", y=10, height=20)
    ]
    chunk = "R e v e n u e"

    result = stitch_markdown([chunk], tiles, dom_overlays=overlays)

    assert "Revenue" in result.markdown
    assert result.dom_assists[0].reason == "spaced-letters"


def test_clean_ocr_chunk_strips_olmocr_frontmatter_and_blank_prose() -> None:
    from app.stitch import clean_ocr_chunk

    olmocr_wrapped = """---
primary_language: en
is_rotation_valid: true
rotation_correction: 0
is_table: false
is_diagram: false
---
# Quarterly Report

Revenue increased by 18%."""
    cleaned = clean_ocr_chunk(olmocr_wrapped)
    assert "primary_language:" not in cleaned
    assert "is_rotation_valid:" not in cleaned
    assert cleaned.startswith("# Quarterly Report")

    # Inline or multiline natural_text inside front-matter with empty body
    inline_nat = """---
primary_language: en
is_table: false
natural_text: |
  ## Extracted From YAML
  Body line here.
---
"""
    cleaned_nat = clean_ocr_chunk(inline_nat)
    assert "## Extracted From YAML" in cleaned_nat
    assert "Body line here." in cleaned_nat

    # Blank-tile refusal prose is stripped completely
    blank_chunk = """---
primary_language: null
is_rotation_valid: true
rotation_correction: 0
is_table: false
is_diagram: false
---
This image appears to be completely blank."""
    assert clean_ocr_chunk(blank_chunk) == ""
    assert clean_ocr_chunk("No text is visible in this image.") == ""

    # User YAML front-matter with non-olmOCR keys is preserved!
    user_yaml = """---
title: My Blog Post
author: Ada Lovelace
---
# Welcome"""
    assert clean_ocr_chunk(user_yaml) == user_yaml


def test_stitch_does_not_flag_normal_prose_numbers_as_mixed_numeric() -> None:
    tiles = [_tile(0, 0)]
    overlays = [
        DomTextOverlay(
            text="In 2026 Q4 revenue grew 15% across 3 regions",
            normalized="in 2026 q4 revenue grew 15 across 3 regions",
            source="p",
            y=10,
            height=20,
        )
    ]
    chunk = "In 2026 Q4 revenue grew 15% across 3 regions"
    result = stitch_markdown([chunk], tiles, dom_overlays=overlays)
    assert result.dom_assists == []
    assert "dom-assist:" not in result.markdown


def test_dom_assist_repairs_mixed_numeric_ocr_corruption_and_respects_tile_coordinates() -> None:
    tiles = [
        _tile(0, 0, height=400, source_y=0),
        _tile(1, 400, height=400, source_y=800),
    ]
    overlays = [
        # Located on tile 1 (CSS y=950), NOT tile 0 (CSS y=0..200).
        DomTextOverlay(
            text="Revenue Growth",
            normalized="revenue growth",
            source="h2",
            y=950.0,
            height=32.0,
        ),
    ]
    # With scale=2, each 400-pixel tile covers 200 CSS document pixels.
    chunks = ["## Reven0e Gr0wth", "## Reven0e Gr0wth"]
    result = stitch_markdown(chunks, tiles, dom_overlays=overlays)

    # Only Tile 1 should receive the coordinate-bounded DOM assist!
    assert len(result.dom_assists) == 1
    assert result.dom_assists[0].tile_index == 1
    assert result.dom_assists[0].reason == "mixed-numeric"
    assert result.dom_assists[0].dom_text == "Revenue Growth"


@pytest.mark.parametrize("dpr", [1.0, 1.5, 2.0, 3.0])
@pytest.mark.parametrize(
    "source", ["boxes", "css_only", "screenshot_only", "snapshot", "snapshot_physical"]
)
def test_dom_assist_uses_the_same_document_region_at_every_dpr(dpr, source) -> None:
    # Three different viewport screenshots contain the same damaged OCR text.
    # The DOM fragment belongs to the middle one at CSS y=650..690, regardless
    # of screenshot density or the subsequent resize to the OCR tile size.
    tiles = [
        TileSlice(
            index=index,
            png_bytes=b"",
            sha256=f"sha{index}",
            width=100,
            height=200,
            scale=200 / (400 * dpr),
            source_y_offset=index * 400,
            viewport_y_offset=index * 400,
            source_crop_height=int(400 * dpr),
            device_scale_factor=dpr,
            overlap_px=0,
            top_overlap_sha256=None,
            bottom_overlap_sha256=None,
        )
        for index in range(3)
    ]
    if source.startswith("snapshot"):
        css_attrs = 'data-mdwb-css-y="650" data-mdwb-css-h="40"' if source == "snapshot" else ""
        overlays = extract_dom_text_overlays(
            f"<h2 {css_attrs} "
            f'data-mdwb-src-y="{650 * dpr}" data-mdwb-src-h="{40 * dpr}">'
            "Revenue Growth</h2>"
        )
    else:
        box: dict[str, object] = {"text": "Revenue Growth", "source": "h2"}
        if source != "screenshot_only":
            box["css_box"] = {"x": 0, "y": 650, "width": 100, "height": 40}
        if source != "css_only":
            box["screenshot_box"] = {
                "x": 0,
                "y": 650 * dpr,
                "width": 100 * dpr,
                "height": 40 * dpr,
            }
        overlays = overlays_from_dom_boxes([box])

    result = stitch_markdown(["## Reven0e Gr0wth"] * 3, tiles, dom_overlays=overlays)

    assert [assist.tile_index for assist in result.dom_assists] == [1]
    assert result.markdown.count("## Reven0e Gr0wth") == 2
    assert "## Revenue Growth" in result.markdown


@pytest.mark.parametrize(
    ("y", "height", "should_patch"),
    [
        (399, 2, True),
        (799, 2, True),
        (350, 50, False),  # Touches the top edge without entering the tile.
        (800, 10, False),  # Begins at the next tile, outside this one.
        (750, 0, False),
        (750, -1, False),
        (None, 20, False),
        (650, None, False),
        (float("nan"), 20, False),
        (650, float("inf"), False),
    ],
)
def test_dom_assist_requires_observed_positive_overlap(y, height, should_patch) -> None:
    tile = TileSlice(
        index=1,
        png_bytes=b"",
        sha256="sha1",
        width=200,
        height=200,
        scale=0.25,
        source_y_offset=400,
        viewport_y_offset=400,
        device_scale_factor=2,
        source_crop_height=800,
        overlap_px=120,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    overlay = DomTextOverlay(
        text="Revenue Growth",
        normalized="revenue growth",
        source="h2",
        y=y,
        height=height,
    )

    result = stitch_markdown(["## Reven0e Gr0wth"], [tile], dom_overlays=[overlay])

    assert bool(result.dom_assists) is should_patch
    if not should_patch:
        assert "## Reven0e Gr0wth" in result.markdown


def test_continued_tables_preserve_rendered_cells_extraction_and_source_tiles() -> None:
    header = "| Quarter | Revenue |\n| --- | --- |\n"
    tiles = [
        _tile(0, 0, bottom_sha="a"),
        _tile(1, 100, top_sha="a", bottom_sha="b"),
        _tile(2, 200, top_sha="b"),
    ]
    chunks = [
        "# Quarterly accounts\n\n" + header + "| 2024 Q1 | 105.60 |\n| 2024 Q2 | 106.60 |",
        header + "| 2025 Q1 | 105.61 |\n| 2025 Q2 | 106.61 |",
        header + "| 2025 Q1 | 105.61 |\n| 2025 Q2 | 106.61 |\n| 2026 Q1 | 107.61 |",
    ]
    markdown = stitch_markdown(chunks, tiles, deduplicate_overlaps=True).markdown
    render = mistune.create_markdown(escape=False, plugins=["table"])
    html = render(markdown)
    assert isinstance(html, str)
    soup = BeautifulSoup(html, "html.parser")
    rows = [
        [cell.get_text(strip=True) for cell in row.select("td")] for row in soup.select("tbody tr")
    ]
    expected = [
        ["2024 Q1", "105.60"],
        ["2024 Q2", "106.60"],
        ["2025 Q1", "105.61"],
        ["2025 Q2", "106.61"],
        ["2026 Q1", "107.61"],
    ]
    assert len(soup.select("table")) == 1
    assert rows == expected
    result = extract_markdown(markdown, job_id="tables", url="https://example.org", links=[])
    assert [table.rows for table in result.tables] == [expected]
    evidence = _source_evidence(markdown)
    for cell, tile_index in [("105.60", 0), ("105.61", 1), ("107.61", 2)]:
        offset = markdown.index(cell)
        marker = next(marker for start, end, marker, _ in evidence.regions if start <= offset < end)
        assert f"source: tile_{tile_index:04d}," in marker


@pytest.mark.parametrize("intervening", ["", "This section begins a separate report."])
def test_intervening_tile_ends_table_and_overlap_context(intervening: str) -> None:
    header = "| Code | Value |\n| ---- | ----- |\n"
    tiles = [
        _tile(0, 0, bottom_sha="a"),
        _tile(1, 100, top_sha="a", bottom_sha="b"),
        _tile(2, 200, top_sha="b"),
    ]
    markdown = stitch_markdown(
        [header + "| A | 10 |", intervening, header + "| B | 20 |"],
        tiles,
    ).markdown
    assert markdown.count(header) == 2
    assert "table-header-trimmed" not in markdown


def test_similar_table_labels_with_distinct_years_are_separate() -> None:
    tiles = [_tile(0, 0, bottom_sha="a"), _tile(1, 100, top_sha="a")]
    output = stitch_markdown(
        [
            "| Department | Annual revenue 2024 |\n| --- | --- |\n| Finance | 20 |",
            "| Department | Annual revenue 2025 |\n| --- | --- |\n| Finance | 21 |",
        ],
        tiles,
    ).markdown
    assert "Annual revenue 2025" in output
    assert "table-header-trimmed" not in output


def test_fuzzy_overlap_preserves_distinct_values_in_similar_prose() -> None:
    tiles = [_tile(0, 0, bottom_sha="a"), _tile(1, 100, top_sha="a")]
    before = "First quarterly total was 1023.10.\nSecond quarterly total was 1094.20."
    after = "First quarterly total was 1023.11.\nSecond quarterly total was 1094.21."
    result = stitch_markdown([before, after], tiles, deduplicate_overlaps=True)
    assert before in result.markdown
    assert after in result.markdown


def test_whole_line_dom_repair_cannot_replace_table_cells() -> None:
    tile = _tile(0, 0)
    row = "| 109.12 | 101.26 |"
    overlay = DomTextOverlay(
        text="109.12 101.26",
        normalized=normalize_heading_text(row),
        source="table",
        y=5,
        height=10,
    )
    result = stitch_markdown(
        ["| A | B |\n| --- | --- |\n" + row],
        [tile],
        dom_overlays=[overlay],
    )
    assert row in result.markdown
    assert result.dom_assists == []


def test_code_fence_spanning_tiles_keeps_literal_text_and_citable_sources() -> None:
    tiles = [_tile(0, 0), _tile(1, 0), _tile(2, 0)]
    for i, tile in enumerate(tiles):
        tile.sha256 = f"{i:064x}"
    chunks = [
        "~~~~python\n##### Literal heading\n~~~\n~~~ shorter fence",
        "null",
        "Revenue???\n```\n~~~~~\n###### Article heading",
    ]
    overlay = DomTextOverlay(
        text="Revenue",
        normalized="revenue",
        source="caption",
        y=5,
        height=10,
    )
    result = stitch_markdown(chunks, tiles, dom_overlays=[overlay])
    html = mistune.create_markdown(escape=False)(result.markdown)
    assert isinstance(html, str)
    soup = BeautifulSoup(html, "html.parser")
    assert [block.get_text() for block in soup.select("pre > code.language-python")] == [
        "##### Literal heading\n~~~\n~~~ shorter fence\n",
        "null\n",
        "Revenue???\n```\n",
    ]
    assert strip_markdown_comments(result.markdown).strip().split("\n\n")[0] == (
        "~~~~python\n##### Literal heading\n~~~\n~~~ shorter fence\nnull\nRevenue???\n```\n~~~~"
    )
    assert soup.select("h2")[0].get_text() == "Article heading"
    assert result.dom_assists == []
    evidence = _source_evidence(result.markdown)
    for literal, index in [("##### Literal heading", 0), ("null", 1), ("Revenue???", 2)]:
        offset = result.markdown.index(literal)
        marker = next(marker for a, b, marker, _ in evidence.regions if a <= offset < b)
        assert f"source: tile_{index:04d}," in marker


def test_stitch_preserves_indented_code_and_keeps_it_out_of_heading_outline() -> None:
    chunk = "    ##### Example\n    value???\n\n###### Article"
    result = stitch_markdown([chunk], [_tile(0, 0)])
    assert "    ##### Example\n    value???" in result.markdown
    assert "\n## Article" in result.markdown
    assert "normalized-heading: ##### Example" not in result.markdown


def test_fuzzy_overlap_cannot_discard_distinct_code_or_indentation() -> None:
    tiles = [_tile(0, 0, bottom_sha="a"), _tile(1, 100, top_sha="a")]
    first = "if account.balance >= threshold:\n    handle_transaction(account)"
    second = "if account.balance <= threshold:\n        handle_transaction(account)"
    result = stitch_markdown(
        ["```python\n" + first, second + "\n```"],
        tiles,
        deduplicate_overlaps=True,
    )
    html = mistune.create_markdown(escape=False)(result.markdown)
    assert isinstance(html, str)
    blocks = BeautifulSoup(html, "html.parser").select("pre > code")
    assert [block.get_text() for block in blocks] == [first + "\n", second + "\n"]


def test_stitch_closes_final_code_before_generated_appendix() -> None:
    markdown = stitch_markdown(["```text\nexample"], [_tile(0, 0)]).markdown
    html = mistune.create_markdown(escape=False)(markdown + "\n\n## Links Appendix")
    assert isinstance(html, str)
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select("code")[0].get_text() == "example\n"
    assert soup.select("h2")[0].get_text() == "Links Appendix"


@pytest.mark.parametrize(("opener", "closer"), [("$$", "$$"), (r"\[", r"\]")])
def test_display_math_continuations_preserve_changed_operators_and_sources(
    opener: str,
    closer: str,
) -> None:
    tiles = [_tile(0, 0, bottom_sha="same"), _tile(1, 400, top_sha="same")]
    for index, tile in enumerate(tiles):
        tile.sha256 = f"{index:064x}"
    first = "f(x) = numerator + correction\ng(x) = denominator + correction"
    second = "f(x) = numerator - correction\ng(x) = denominator - correction"
    result = stitch_markdown(
        [opener + "\n" + first, second + "\n" + closer],
        tiles,
        deduplicate_overlaps=True,
    )

    # Similar-looking equations can express different facts. The shared pixel
    # strip does not justify dropping a changed operator from either tile.
    assert first in result.markdown
    assert second in result.markdown
    assert sum(event.lines_removed for event in result.dedup_events) == 0
    evidence = _source_evidence(
        result.markdown,
        known_sources={(tile.index, tile.sha256) for tile in tiles},
    )
    for index, equations in enumerate((first, second)):
        for equation in equations.splitlines():
            start = result.markdown.index(equation)
            marker = next(marker for a, b, marker, _ in evidence.regions if a <= start < b)
            assert f"source: tile_{index:04d}," in marker
            assert any(a <= start and start + len(equation) <= b for a, b in evidence.visible)
    assert not any(line.startswith("%") for line in result.markdown.splitlines())


@pytest.mark.parametrize("wrap", ["`{}`", "``{}``", "${}$", r"\({}\)"])
def test_inline_literal_overlap_keeps_distinct_operators(wrap: str) -> None:
    tiles = [_tile(0, 0, bottom_sha="same"), _tile(1, 400, top_sha="same")]
    first = "\n".join(
        f"Use {wrap.format(expression)} when calculating the payment."
        for expression in ("amount + adjustment", "amount >= threshold")
    )
    second = "\n".join(
        f"Use {wrap.format(expression)} when calculating the payment."
        for expression in ("amount - adjustment", "amount <= threshold")
    )
    result = stitch_markdown([first, second], tiles, deduplicate_overlaps=True)
    assert first in result.markdown
    assert second in result.markdown
    assert all(event.lines_removed == 0 for event in result.dedup_events)

    repeated = stitch_markdown([first, first], tiles, deduplicate_overlaps=True)
    for line in first.splitlines():
        assert repeated.markdown.count(line) == 1
    assert sum(event.lines_removed for event in repeated.dedup_events) == 2


@pytest.mark.parametrize(("opener", "closer"), [("$$", "$$"), (r"\[", r"\]")])
def test_display_math_still_deduplicates_identical_interior_lines(
    opener: str,
    closer: str,
) -> None:
    tiles = [_tile(0, 0, bottom_sha="same"), _tile(1, 400, top_sha="same")]
    repeated = "f(x) = numerator + correction\ng(x) = denominator + correction"
    result = stitch_markdown(
        [opener + "\n" + repeated, repeated + "\nh(x) = total\n" + closer],
        tiles,
        deduplicate_overlaps=True,
    )
    for equation in repeated.splitlines():
        assert result.markdown.count(equation) == 1
    assert "h(x) = total" in result.markdown
    assert sum(event.lines_removed for event in result.dedup_events) == 2


def test_deduplication_cannot_remove_an_unpaired_math_delimiter() -> None:
    tiles = [_tile(0, 0, bottom_sha="same"), _tile(1, 400, top_sha="same")]
    # The previous expression's closing delimiter and following prose happen
    # to match the next expression's opening delimiter and first TeX line.
    result = stitch_markdown(
        ["$$\nx = c\n$$\nShared label", "$$\nShared label\nx = d\n$$"],
        tiles,
        deduplicate_overlaps=True,
    )
    assert result.markdown.count("$$") == 4
    assert "$$\nShared label\nx = d\n$$" in result.markdown
    assert all(event.lines_removed == 0 for event in result.dedup_events)


def test_dom_assist_cannot_replace_math_or_inline_code_with_plain_text() -> None:
    tile = _tile(0, 0)
    lines = [
        "$$",
        "R3venue = total",
        "$$",
        "Use `R3venue`",
        "Use ``R3venue ` literal``",
        "Use $R3venue$",
        r"Use \(R3venue\)",
        "R3venue",
    ]
    overlays = [
        DomTextOverlay(
            text=text,
            normalized=normalize_heading_text(text),
            source="paragraph",
            y=5,
            height=10,
        )
        for text in [
            "Revenue = total",
            "Use Revenue",
            "Use Revenue ` literal",
            "Use Revenue",
            "Use Revenue",
            "Revenue",
        ]
    ]
    result = stitch_markdown(["\n".join(lines)], [tile], dom_overlays=overlays)
    assert "\n".join(lines[:-1]) in result.markdown
    assert result.markdown.endswith("\nRevenue")
    assert len(result.dom_assists) == 1
    assert result.dom_assists[0].original_text == "R3venue"


@pytest.mark.parametrize("price", ["$20 or $30", r"\$20 or \$30", "$unclosed", "a ` lone tick"])
def test_currency_and_unmatched_inline_delimiters_do_not_disable_prose_repair(price: str) -> None:
    overlays = [
        DomTextOverlay(
            text="Revenue",
            normalized="revenue",
            source="paragraph",
            y=5,
            height=10,
        ),
    ]
    result = stitch_markdown(
        [f"Quoted cost: {price}.\nR3venue"],
        [_tile(0, 0)],
        dom_overlays=overlays,
    )
    assert f"Quoted cost: {price}." in result.markdown
    assert result.markdown.endswith("\nRevenue")
    assert len(result.dom_assists) == 1


@pytest.mark.parametrize("price", ["$20 or $30", r"\$20 or \$30", "$unclosed"])
def test_currency_and_unmatched_dollars_keep_normal_prose_deduplication(price: str) -> None:
    tiles = [_tile(0, 0, bottom_sha="same"), _tile(1, 400, top_sha="same")]
    first = (
        f"Plans cost {price} depending on the subscription.\nRegular membership renews annually."
    )
    second = (
        f"Plans cost {price} depending on the subscrlption.\nRegular membership renews annually."
    )
    result = stitch_markdown([first, second], tiles, deduplicate_overlaps=True)
    assert first in result.markdown
    assert "subscrlption" not in result.markdown
    assert sum(event.lines_removed for event in result.dedup_events) == 2


def test_display_math_state_preserves_continuation_and_ends_before_article_heading() -> None:
    result = stitch_markdown(
        [
            "\\[\n\\begin{aligned}\n##### Literal formula",
            "null",
            "\\end{aligned}\n\\]\n###### Article",
        ],
        [_tile(0, 0), _tile(1, 400), _tile(2, 800)],
    )
    assert "##### Literal formula" in result.markdown
    assert "\nnull\n" in result.markdown
    assert result.markdown.count(r"\[") == 1
    assert result.markdown.count(r"\]") == 1
    assert result.markdown.endswith("\n## Article")
    assert "normalized-heading: ##### Literal formula" not in result.markdown


def test_math_markers_in_code_do_not_protect_following_article_prose() -> None:
    result = stitch_markdown(
        ["```text\n$$\n\\[\n```\n###### Article"],
        [_tile(0, 0)],
    )
    assert "```text\n$$\n\\[\n```" in result.markdown
    assert result.markdown.endswith("\n## Article")


@pytest.mark.parametrize(
    ("read", "shown", "expected"),
    [
        # Each line that the PDF has: left end, top and text. The line that was read is at 50, 100.
        (
            "der Leuchttunn von Kiel",
            [(50, 100, "der Leuchtturm von Kiel")],
            "der Leuchtturm von Kiel",
        ),
        # The cells of a table are lines of their own, in any order.
        (
            "Kie1 Leuchttunn Meer",
            [(150, 102, "Leuchtturm Meer"), (50, 98, "Kiel")],
            "Kiel Leuchtturm Meer",
        ),
        # Another line, or another column, or gibberish from a font without a proper table.
        ("der Leuchttunn von Kiel", [(50, 140, "der Leuchtturm von Kiel")], None),
        ("der Leuchttunn von Kiel", [(600, 100, "der Leuchtturm von Kiel")], None),
        ("der Leuchttunn von Kiel", [(50, 100, "efs Mfvdiuuvsn wpo Ljfm")], None),
        # Hebrew letters are in order, but the signs beside them aren't.
        ("מגדל הטברית שלום", [(50, 100, "מגדל העברית שלום")], "מגדל העברית שלום"),
        ("מגדל (הטברית) שלום", [(50, 100, "מגדל )העברית( שלום")], None),
        # Arabic and Hindi letters often aren't, so nothing is taken.
        ("برج المتارة القديم", [(50, 100, "برج المنارة القديم")], None),
        ("यह प्रकाशस्तम्म पुराना है", [(50, 100, "यह प्रकाशस्तम्भ पुराना है")], None),
    ],
)
def test_words_of_a_pdf_are_corrected_only_by_their_own_line(read, shown, expected) -> None:
    boxes, left = [], 50
    for word in read.split():
        boxes.append([left, 10 * len(word), 50])
        left += 10 * len(word) + 8
    layout = {
        "lines": [
            {"text": read, "left": 50, "top": 100, "width": left, "height": 20, "words": boxes}
        ]
    }
    # The second page shows that each one is corrected by its own lines.
    tiles = [_tile(0, 0, height=300), _tile(1, 300, height=300)]
    for tile in tiles:
        tile.scale = tile.scale_x = tile.scale_y = 1.0
    lines = overlays_from_dom_boxes(
        [
            {
                "tag": "line",
                "text": text,
                "css_box": {"x": x, "y": 300 + y, "width": 10 * len(text), "height": 20},
                "viewport_y_offset": 300,
            }
            for x, y, text in shown
        ]
    )
    chunks, assists = read_pdf_text([read, read], tiles, [layout, layout], lines)
    assert chunks == [read, expected or read]
    assert bool(assists) == bool(expected)
    assert all(
        (assist.tile_index, assist.line, assist.reason) == (1, 0, "word") for assist in assists
    )
    # Nothing is known about a line that isn't in the layout.
    assert read_pdf_text([read, f"{read}!"], tiles, [layout, layout], lines)[1] == []
    assert read_pdf_text([read, read], tiles, [None, None], lines) == ([read, read], [])


_WIDE = "These lines are as wide as the others on this"


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        # Left end, top and text of each line, and what the PDF has there: text and font size.
        pytest.param(
            [
                (50, 100, "The lighthouse of Kiel was built in the year"),
                (50, 130, "1864 and is still in use."),
                (50, 160, "It is open to visitors every day except when"),
                (50, 190, "there is a storm."),
            ],
            "The lighthouse of Kiel was built in the year 1864 and is still in use.\n\n"
            "It is open to visitors every day except when there is a storm.",
            id="paragraphs without space between them",
        ),
        pytest.param(
            [
                (50, 100, "The networks and a network of light- and sea-"),
                (50, 130, "marks use self-attention, which is why deep net-"),
                (50, 160, "works with attention have a 101-layer and self-"),
                (50, 190, "attention with 34-"),
            ],
            "The networks and a network of light- and seamarks use self-attention, which is why "
            "deep networks with attention have a 101-layer and self-attention with 34-",
            id="words divided at the end of a line",
        ),
        pytest.param(
            [
                (50, 100, "Kiel Harbour Office and"),
                (50, 130, "Kiel 24103"),
                (50, 160, "Germany and the rest"),
                (50, 300, f"{_WIDE} page"),
                (50, 330, "and go on here."),
            ],
            "Kiel Harbour Office and\nKiel 24103\nGermany and the rest\n\n"
            f"{_WIDE} page and go on here.",
            id="short lines stay",
        ),
        pytest.param(
            [
                (50, 100, "A narrow paragraph beside other"),
                (50, 130, "things has shorter lines than a"),
                (50, 160, "wide one below it."),
                (50, 400, f"{_WIDE} page, and on the next one"),
                (50, 430, "as well."),
            ],
            "A narrow paragraph beside other things has shorter lines than a wide one below it.\n\n"
            f"{_WIDE} page, and on the next one as well.",
            id="a narrow paragraph",
        ),
        pytest.param(
            [
                (50, 100, ["Model", "Layers", "Hidden", "Heads"]),
                (50, 130, ["Base", "12", "768", "12"]),
                (50, 160, ["Large", "24", "1024", "16"]),
            ],
            "Model Layers Hidden Heads\nBase 12 768 12\nLarge 24 1024 16",
            id="the rows of a table",
        ),
        pytest.param(
            [
                (50, 100, "The history of all lighthouses of the coast", "", 26),
                (50, 130, "They were built where ships had been lost and", "", 20),
                (50, 160, "nobody wanted to see it again.", "", 20),
            ],
            "## The history of all lighthouses of the coast\n\n"
            "They were built where ships had been lost and nobody wanted to see it again.",
            id="a title in larger letters",
        ),
        pytest.param(
            [
                (50, 100, "A list follows:"),
                (70, 130, "e A tower that has been seen from far away and", "• A tower that"),
                (90, 160, "is high."),
                (70, 190, "A lamp", "• A lamp"),
                (50, 220, "It ends here."),
            ],
            "A list follows:\n\n- A tower that has been seen from far away and is high.\n- A lamp\n\n"
            "It ends here.",
            id="bullets that the PDF's text has",
        ),
        pytest.param(
            [
                (50, 100, r"\[5\]"),
                (50, 160, r"\[6\]"),
                (110, 100, "Cho and others, on learning with an encoder"),
                (110, 130, "and a decoder."),
                (110, 160, "Chollet, on convolutions."),
            ],
            r"\[5\] Cho and others, on learning with an encoder and a decoder."
            "\n\n"
            r"\[6\] Chollet, on convolutions.",
            id="numbers that were read as a column of their own",
        ),
        pytest.param(
            [
                (70, 100, "An indented first line that is full, and the"),
                (50, 130, "second one, which is the last."),
                (70, 160, "Another indented first line that is full as it"),
                (50, 190, "was above."),
            ],
            "An indented first line that is full, and the second one, which is the last.\n\n"
            "Another indented first line that is full as it was above.",
            id="indented first lines",
        ),
        pytest.param(
            [(50, 100, "灯塔是位于海岸的塔状建筑"), (50, 130, "物，用来引导船只。")],
            "灯塔是位于海岸的塔状建筑物，用来引导船只。",
            id="no spaces in Chinese",
        ),
        pytest.param(
            [(50, 100, "המגדלור הוא מבנה גבוה על חוף הים ומשמש"), (350, 130, "לניווט")],
            "המגדלור הוא מבנה גבוה על חוף הים ומשמש לניווט",
            id="lines that begin at the right",
        ),
    ],
)
def test_lines_of_a_pdf_become_paragraphs(lines, expected) -> None:
    result, _ = _read_pages(lines)
    assert result == [expected]


def _table_boxes(table: list[tuple[int, int, list[str]]]) -> list[dict]:
    """A table as it is recorded for a PDF: itself, and the cells of each row from top to bottom."""

    def box(tag, text, x, y, width, height, **more):
        place = {"x": x, "y": y, "width": width, "height": height}
        return {"tag": tag, "text": text, "css_box": place, "viewport_y_offset": 0, **more}

    top, bottom = table[0][0], table[-1][1]
    return [
        box("table", "table", 50, top, 300 * len(table[0][2]), bottom - top),
        *(
            box("td", text, 50 + 300 * n, y, 10 * len(text), end - y, cell=[row, n, 1, 1])
            for row, (y, end, texts) in enumerate(table)
            for n, text in enumerate(texts)
            if text
        ),
    ]


@pytest.mark.parametrize(
    ("read", "table", "expected", "misread"),
    [
        # What was read at a height in each column, and the rows that the PDF has.
        pytest.param(
            [
                (190, ["Light", "Height", "Seen"]),
                (220, ["Kiel", "2Am", "17nm"]),
                (250, ["Amrum", "", "23nm"]),
            ],
            [
                (190, 210, ["Light", "Height", "Seen"]),
                (220, 240, ["Kiel", "24m", "17nm"]),
                (250, 270, ["Amrum", "", "23nm"]),
            ],
            ["| Light | Height | Seen |", "| Kiel | 24m | 17nm |", "| Amrum |  | 23nm |"],
            [(2, "| Kiel | 24m | 17nm |", "Kiel 2Am 17nm")],
            id="a misread value and an empty cell",
        ),
        pytest.param(
            [(190, ["Setting", "Meaning"]), (220, [r"light\_on", r"a\|b"]), (250, ["max", "2"])],
            [
                (190, 210, ["Setting", "Meaning"]),
                (220, 240, ["light on", "a|b"]),
                (250, 270, ["max", "2"]),
            ],
            ["| Setting | Meaning |", r"| light\_on | a\|b |", "| max | 2 |"],
            [],
            id="signs with a meaning in Markdown, and one that a PDF has as a line",
        ),
        pytest.param(
            [
                (190, ["Kind", "Name"]),
                (220, ["sea-", "light-33b-"]),
                (250, ["marks", "large"]),
            ],
            [(190, 210, ["Kind", "Name"]), (220, 270, ["sea- marks", "light-33b- large"])],
            ["| Kind | Name |", "| seamarks | light-33b-large |"],
            [],
            id="words divided in a cell",
        ),
        pytest.param(
            [(190, ["Light", "Height"]), (220, ["Kiel", "24m"])],
            [(190, 210, ["Mjhiu", "Ifjhiu"]), (220, 240, ["Ljfm", "57n"])],
            None,
            [],
            id="gibberish from a font without a proper table",
        ),
        pytest.param(
            [(190, ["المنارة", "24m"]), (220, ["القديمة", "17m"])],
            [(190, 210, ["المنارة", "24m"]), (220, 240, ["القديمة", "17m"])],
            None,
            [],
            id="letters that can be in another order",
        ),
    ],
)
def test_tables_of_a_pdf(read, table, expected, misread) -> None:
    # A paragraph doesn't go on behind a table, and what is beside one isn't part of it.
    above, beside, below = "These towers are at the coast, and", "north", "they are still in use."
    lines = [(top, [*texts, "", beside] if top == read[0][0] else texts) for top, texts in read]
    rows = [
        *_page_rows([(50, 100, above)], 0)[0],
        *(
            {
                "text": " ".join(filter(None, texts)),
                "left": 50,
                "top": top,
                "width": 300 * len(texts),
                "height": 20,
                "words": [
                    [50 + 300 * n, 10 * len(text), 95] for n, text in enumerate(texts) if text
                ],
            }
            for top, texts in lines
        ),
        *_page_rows([(50, 400, below)], 0)[0],
    ]
    chunk = "\n".join(str(row["text"]) for row in rows)
    tile = _tile(0, 0, height=1000)
    tile.scale = tile.scale_x = tile.scale_y = 1.0
    boxes = overlays_from_dom_boxes(_table_boxes(table))
    [result], noted = read_pdf_text([chunk], [tile], [{"lines": rows}], boxes)
    if expected is None:
        assert (result.split(), noted) == (chunk.split(), [])
        return
    names, *others = expected
    line = "|" + " --- |" * len(read[0][1])
    written = "\n".join([names, line, *others])
    assert result == f"{above}\n{beside}\n\n{written}\n\n{below}"
    assert [(note.line, note.dom_text, note.original_text) for note in noted] == misread
    assert {note.reason for note in noted} <= {"table"}


def _read_pages(*pages):
    """What becomes of these pages: left end, top and text of each line, and what the PDF has."""
    chunks, tiles, layouts, shown = [], [], [], []
    for index, lines in enumerate(pages):
        tile = _tile(index, 1000 * index, height=1000)
        tile.scale = tile.scale_x = tile.scale_y = 1.0
        rows, own = _page_rows(lines, tile.source_y_offset)
        chunks.append("\n".join(row["text"] for row in rows))
        tiles.append(tile)
        layouts.append({"lines": rows})
        shown += own
    return read_pdf_text(chunks, tiles, layouts, overlays_from_dom_boxes(shown))


def _page_rows(lines, offset):
    names = ("font_size", "bold", "heading", "continued")
    rows, shown = [], []
    for left, top, text, *own in lines:
        words, wide = (text, 60) if isinstance(text, list) else (text.split(), 8)
        size = [20 if "\u4e00" <= word[0] <= "\u9fff" else 10 for word in words]
        boxes, end = [], left
        for word, letter in zip(words, size, strict=True):
            boxes.append([end, letter * len(word), 95])
            end += letter * len(word) + wide
        right = end - wide
        if "\u05d0" <= words[0][0] <= "\u05ea":  # The first word is at the right.
            boxes = [[left + right - x - width, width, sure] for x, width, sure in boxes]
        row = {"text": " ".join(words), "left": left, "top": top, "width": right - left}
        rows.append({**row, "height": 20, "words": boxes})
        if own:
            shown.append(
                {
                    "tag": "line",
                    "text": own[0] or row["text"],
                    "font_size": 20,
                    **dict(zip(names, own[1:], strict=False)),
                    "css_box": {
                        "x": left,
                        "y": offset + top,
                        "width": right - left,
                        "height": 20,
                    },
                    "viewport_y_offset": offset,
                }
            )
    return rows, shown


def _text(top: int, *lines: str) -> list[tuple]:
    """A paragraph, which is _TEXT unless told otherwise."""
    lines = lines or ("The tower has stood on the island for many", "years and is still in use.")
    return [(50, top + 30 * number, line, "", 20) for number, line in enumerate(lines)]


_TEXT = "The tower has stood on the island for many years and is still in use."


@pytest.mark.parametrize(
    ("pages", "expected"),
    [
        # Left end, top and text of each line, then the PDF's own text, font size, whether it is
        # bold, the level of its bookmark and whether that goes on from the line before.
        pytest.param(
            [
                [
                    (50, 100, "The Lighthouse of Kiel", "", 40),
                    (50, 180, "1 Where it is", "", 20, True),
                    *_text(220),
                    (50, 300, "1.1 The lsland", "1.1 The Island", 20, True),
                    *_text(340),
                    (50, 420, "Sources", "", 20, True),
                    *_text(460),
                ]
            ],
            f"# The Lighthouse of Kiel\n\n## 1 Where it is\n\n{_TEXT}\n\n### 1.1 The Island\n\n"
            f"{_TEXT}\n\n## Sources\n\n{_TEXT}",
            id="numbers and bold letters",
        ),
        pytest.param(
            [
                [
                    (50, 100, "Foreword", "", 20, False, 1),
                    *_text(140),
                    (50, 220, "The tower in the", "", 20, False, 2),
                    (50, 250, "old town", "", 20, False, 2, True),
                    *_text(290),
                    (50, 370, "Visitors", "", 20, False, 2),
                    *_text(410),
                    (50, 490, "Important", "", 20, True),
                    *_text(530),
                ]
            ],
            f"## Foreword\n\n{_TEXT}\n\n### The tower in the old town\n\n{_TEXT}\n\n"
            f"### Visitors\n\n{_TEXT}\n\nImportant\n\n{_TEXT}",
            id="bookmarks",
        ),
        pytest.param(
            [
                [
                    (50, 100, "ABSTRACT", "", 16),
                    *_text(140),
                    (50, 220, "1 INTRODUCTION", "", 16),
                    *_text(260),
                    (50, 340, "1.1 RELATED WORK", "", 16),
                    *_text(380),
                    (50, 460, "NASA", "", 16),
                    (50, 500, "1958", "", 20),
                ]
            ],
            f"## ABSTRACT\n\n{_TEXT}\n\n## 1 INTRODUCTION\n\n{_TEXT}\n\n"
            f"### 1.1 RELATED WORK\n\n{_TEXT}\n\nNASA\n1958",
            id="small capitals",
        ),
        pytest.param(
            [
                [
                    (50, 100, "II.", "", 24, True),
                    (50, 130, "The Tower", "", 24, True),
                    (50, 180, "Art 20", "", 20, True),
                    *_text(220),
                    (50, 300, "Art 21", "", 20, True),
                    *_text(340),
                ]
            ],
            f"## II. The Tower\n\n### Art 20\n\n{_TEXT}\n\n### Art 21\n\n{_TEXT}",
            id="a number in a line of its own",
        ),
        pytest.param(
            [
                [
                    (50, 20, "Annual Report 2026", "", 20, True),
                    *_text(60),
                    (50, 140, "Figure 1: The tower", "", 20, True),
                    *_text(180),
                    (50, 260, "The tower . . . . . . . . 4", "", 20, True),
                    *_text(300),
                    (50, 380, "Height", "", 20, True),
                    (130, 380, "41 metres", "", 20),
                    *_text(420),
                    (50, 500, "Important:", "", 20, True),
                    *_text(540),
                ],
                [(50, 20, "Annual Report 2026", "", 20, True), *_text(60)],
            ],
            f"Annual Report 2026\n\n{_TEXT}\n\nFigure 1: The tower\n\n{_TEXT}\n\n"
            f"The tower . . . . . . . . 4\n\n{_TEXT}\n\nHeight\n41 metres\n\n{_TEXT}\n\n"
            f"Important:\n\n{_TEXT}",
            id="other bold lines",
        ),
        pytest.param(
            [
                [
                    (50, 100, "1. The tower is old and nobody has painted it", "", 20, True),
                    (50, 130, "for years. It is still in use.", "", 20),
                    *_text(190),
                    (50, 270, "Anna Berg*", "", 20, True),
                    *_text(310),
                ]
            ],
            "1. The tower is old and nobody has painted it for years. It is still in use.\n\n"
            f"{_TEXT}\n\nAnna Berg*\n\n{_TEXT}",
            id="bold words in an item and an author",
        ),
        pytest.param(
            [
                [
                    (50, 100, "第一章 灯塔的历史", "", 20, True),
                    *_text(140, "这座灯塔建于一八六四年，至今仍在使", "用，游客很多。"),
                    (50, 220, "参观", "", 20, True),
                    *_text(260, "除了暴风雨的日子以外，每天都向游客", "开放。"),
                ]
            ],
            "## 第一章 灯塔的历史\n\n这座灯塔建于一八六四年，至今仍在使用，游客很多。\n\n"
            "## 参观\n\n除了暴风雨的日子以外，每天都向游客开放。",
            id="Chinese",
        ),
    ],
)
def test_headings_of_a_pdf(pages, expected) -> None:
    result, assists = _read_pages(*pages)
    assert result[0] == expected
    assert all(assist.reason == "heading" for assist in assists)


def test_inline_literal_heading_can_still_follow_the_dom_outline() -> None:
    result = stitch_markdown(
        ["###### Use `reader()` or $f(x)$"],
        [_tile(0, 0)],
        dom_headings=[
            DomHeading(
                text="Use `reader()` or $f(x)$",
                level=3,
                normalized=normalize_heading_text("Use `reader()` or $f(x)$"),
            )
        ],
    )
    assert result.markdown.endswith("### Use `reader()` or $f(x)$")
