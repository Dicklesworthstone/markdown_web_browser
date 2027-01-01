"""Exercise the local Tesseract contract with real subprocesses and generated PNGs."""

from __future__ import annotations

import asyncio
from io import BytesIO
import os
from pathlib import Path
import random
import re
import shutil
import sys
from textwrap import dedent
from typing import Any

import mistune
import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pytest

from app.citations import (
    CitationError,
    _code_band,
    _literal_span_bounds,
    _ocr_line_band,
    inline_markdown_links,
)
from app.stitch import stitch_markdown
from app.tesseract import (
    TesseractError,
    TesseractResult,
    _add_brackets,
    _legible,
    _literal_markdown,
    _parse_tsv,
    _Sign,
    certainty,
    guess_script,
    language_for_page,
    probe_identity,
    probe_version,
    recognize_tile,
    recognized_text,
    scripts_of,
    validate_language,
    validate_layout,
)


def png(*, blank=False):
    page = Image.new("RGB", (720, 340), "white")
    if not blank:
        font = ImageFont.load_default(size=36)
        draw = ImageDraw.Draw(page)
        draw.text(
            (32, 19),
            "Invoice number 7359\nThe total is 483 dollars",
            font=font,
            fill="black",
            spacing=13,
        )
        draw.text((32, 220), "Another good line.", font=font, fill="black")
    out = BytesIO()
    page.save(out, "PNG")
    return out.getvalue()


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Optional local Tesseract unavailable")
async def test_real_engine_reads_pages_blanks_and_rejects_missing_languages():
    version, fingerprint = await probe_identity(executable="tesseract", language="eng")
    assert re.match(r"\d+\.\d+\.\d+", version)
    assert re.fullmatch("[a-f0-9]{64}", fingerprint)
    text = await recognize_tile(png(), executable="tesseract", language="eng", timeout_seconds=10)
    assert "Invoice number 7359" in text
    assert "483 dollars" in text
    assert "\n\nAnother good line" in text
    recognized = await recognize_tile(
        png(),
        executable="tesseract",
        language="eng",
        timeout_seconds=10,
        include_layout=True,
    )
    assert "Invoice number 7359" in recognized.markdown
    assert (recognized.layout["width"], recognized.layout["height"]) == (720, 340)
    invoice = next(line for line in recognized.layout["lines"] if "7359" in line["text"])
    assert 19 <= invoice["top"] < 45 and invoice["top"] + invoice["height"] < 75
    assert invoice["left"] >= 32 and invoice["width"] < 600
    empty = await recognize_tile(
        png(blank=True),
        executable="tesseract",
        language="eng",
        timeout_seconds=10,
        include_layout=True,
    )
    assert empty.markdown == "" and empty.layout["lines"] == []
    assert not await recognize_tile(
        png(blank=True), executable="tesseract", language="eng", timeout_seconds=10
    )
    with pytest.raises(TesseractError, match="not installed"):
        await probe_version(executable="tesseract", language="eng+missing_pack")
    with pytest.raises(TesseractError, match="languages"):
        await recognize_tile(
            png(), executable="tesseract", language="eng+missing_pack", timeout_seconds=10
        )
    with pytest.raises(TesseractError):
        await recognize_tile(png()[:30], executable="tesseract", language="eng", timeout_seconds=10)


def tsv(*rows: str) -> bytes:
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    return (header + "\n1\t1\t0\t0\t0\t0\t0\t0\t720\t340\t-1\t\n" + "\n".join(rows) + "\n").encode()


@pytest.mark.parametrize(
    "ink,photo,gray",
    [
        ((51, 102, 204), True, True),  # a link beside a dark photo
        ((51, 102, 204), False, False),
        ((0, 0, 0), False, False),
    ],
)
async def test_colored_text_is_read_beside_a_dark_photo(ink, photo, gray):
    if not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract unavailable")
    page = Image.new("RGB", (1200, 600), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=36)
    draw.text((32, 40), "Lamps and lenses serve as a", font=font, fill="black")
    draw.text((32, 110), "navigational aid for pilots", font=font, fill=ink)
    if photo:
        shades = random.Random(7)
        for x in range(700, 1200, 10):
            for y in range(0, 600, 10):
                draw.rectangle(
                    (x, y, x + 9, y + 9),
                    fill=(
                        shades.randrange(10, 50),
                        shades.randrange(50, 90),
                        shades.randrange(60, 100),
                    ),
                )
    out = BytesIO()
    page.save(out, "PNG")
    picture = out.getvalue()
    legible = _legible(picture)
    assert (Image.open(BytesIO(legible)).mode == "L") if gray else legible is picture
    text = await recognize_tile(picture, executable="tesseract", language="eng", timeout_seconds=30)
    assert "Lamps and lenses serve as a" in text and "navigational aid for pilots" in text


async def test_colored_words_of_dark_code_are_read_on_a_light_page():
    if not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract unavailable")
    page = Image.new("RGB", (1400, 900), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=32)
    pink, white = (249, 38, 114), (248, 248, 242)
    draw.text((40, 30), "This function tells who may sail", font=font, fill="black")
    draw.rectangle((40, 100, 1000, 440), fill=(39, 40, 34))
    draw.rectangle((40, 260, 1000, 319), fill=(72, 77, 91))  # a marked line
    for number, (keyword, rest) in enumerate(
        [
            ("export default function", "sail(crew) {"),
            ("const", "ready = crew.length"),
            ("switch", "(ready) {"),
            ("return", "harbour"),
        ]
    ):
        draw.text((80, 120 + 72 * number), keyword, font=font, fill=pink)
        draw.text(
            (100 + draw.textlength(keyword, font=font), 120 + 72 * number),
            rest,
            font=font,
            fill=white,
        )
    shades = random.Random(7)
    for x in range(1100, 1400, 10):
        for y in range(500, 900, 10):
            draw.rectangle(
                (x, y, x + 9, y + 9), fill=tuple(shades.randrange(0, 100) for _ in range(3))
            )
    out = BytesIO()
    page.save(out, "PNG")
    picture = out.getvalue()
    ready = Image.open(BytesIO(_legible(picture))).convert("RGB")
    assert ready.getpixel((60, 110)) == ready.getpixel((60, 290)) == (255, 255, 255)
    photo = (1100, 500, 1400, 900)  # A dark photo isn't paper with writing on it.
    assert ready.crop(photo).tobytes() == page.crop(photo).tobytes()
    text = await recognize_tile(picture, executable="tesseract", language="eng", timeout_seconds=30)
    words = "This function tells who may sail export default function const ready switch return harbour".split()
    assert not [word for word in words if word not in text], text


async def test_paragraphs_with_dotted_or_dashed_lines_below_words_are_read():
    if not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract unavailable")
    page = Image.new("RGB", (1400, 760), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=30)
    assert isinstance(font, ImageFont.FreeTypeFont)
    baseline = font.getmetrics()[0]
    draw.rectangle((20, 340, 1000, 740), fill="#f8f8f8")
    below: list[tuple[int, int, int, int]] = []

    def write(x, y, *parts):
        for text, stroke, gap in parts:
            draw.text((x, y), text, font=font, fill="#0c3c26")
            end = x + int(draw.textlength(text, font=font))
            top = y + baseline + 6
            for left in range(x, end - stroke, stroke + gap) if stroke else ():
                draw.rectangle((left, top, left + stroke - 1, top + 1), fill="#0c3c26")
            if stroke:
                below.append((x, top, end, top + 2))
            x = end + 12

    write(
        40,
        30,
        ("The", 0, 0),
        ("path", 2, 2),
        ("function expects at least two arguments, and the", 0, 0),
    )
    write(
        40,
        74,
        ("harbour", 2, 2),
        ("function allows referencing", 0, 0),
        ("other", 2, 2),
        ("sailors. Whenever a boat", 0, 0),
    )
    write(
        40,
        118,
        ("leaves, it chops off whatever part of the rope is", 0, 0),
        ("left", 2, 2),
        ("over.", 0, 0),
    )
    code = [
        ("FROM", "crew"),
        ("WORKDIR", "boat"),
        ("ENV", "harbour"),
        ("RUN", "sail"),
        ("COPY", "ropes"),
        ("EXPOSE", "deck"),
    ]
    for number, (keyword, rest) in enumerate(code):
        write(60, 360 + 60 * number, (keyword, 6, 4), (rest, 0, 0))
    draw.text((40, 200), "Chapter one .................... 7", font=font, fill="black")
    draw.text((40, 244), "----------------------------", font=font, fill="black")
    # The bars of "++" are at even distances too, on both sides of the stems.
    draw.text((40, 288), "count", font=font, fill="black")
    for left in (130, 147):
        draw.rectangle((left, 308, left + 13, 310), fill="black")
        draw.rectangle((left + 6, 302, left + 7, 317), fill="black")
    out = BytesIO()
    page.save(out, "PNG")
    picture = out.getvalue()
    ready = Image.open(BytesIO(_legible(picture))).convert("L")
    for area in below:
        shade = ready.crop(area).tobytes()
        # What is left are the ends of letters.
        assert sum(value < 128 for value in shade) < 0.2 * len(shade), area
    for area in ((0, 0, 1400, 60), (0, 190, 1400, 340), (0, 360, 1400, 360 + baseline)):
        assert ready.crop(area).tobytes() == page.convert("L").crop(area).tobytes()
    text = await recognize_tile(picture, executable="tesseract", language="eng", timeout_seconds=30)
    prose = "path expects arguments harbour allows referencing other sailors leaves whatever rope left over"
    words = [*prose.split(), *(word for line in code for word in line)]
    assert not [word for word in words if word not in text], text


async def test_lines_of_brackets_are_read_and_other_lone_signs_stay_as_they_are():
    if not shutil.which("tesseract"):
        pytest.skip("Optional local Tesseract unavailable")
    code = [
        (0, "function leave(boat) {"),
        (1, "if (boat.ready) {"),
        (2, "boat.sail();"),
        (1, "}"),
        (0, "}"),
        (0, "crew.forEach((sailor) => {"),
        (1, "sailor.wave();"),
        (0, "});"),
    ]
    page = Image.new("RGB", (1400, 900), "white")
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=30)
    draw.rectangle((20, 20, 660, 440), fill="#eeeeee", outline="#333333", width=2)
    for number, (indent, line) in enumerate(code):
        draw.text((40 + 36 * indent, 40 + 46 * number), line, font=font, fill="black")
    draw.text((760, 40), "Boats in the harbour today", font=font, fill="black")
    draw.text((760, 86), "3", font=font, fill="black")
    draw.text((760, 200), "Boats on the river today", font=font, fill="black")
    draw.ellipse((760, 250, 780, 270), outline="black", width=3)
    out = BytesIO()
    page.save(out, "PNG")
    found = await recognize_tile(
        out.getvalue(),
        executable="tesseract",
        language="eng",
        timeout_seconds=30,
        include_layout=True,
    )
    lines = [(line["left"], recognized_text(line["text"])) for line in found.layout["lines"]]
    left = [text for x, text in lines if x < 700]
    assert left[2:5] == ["boat.sail();", "}", "}"] and left[-2:] == ["sailor.wave();", "});"], left
    assert [x // 36 for x, text in lines if text == "}"] == [2, 1]  # each at its place
    assert not [text for x, text in lines if x > 700 and set(text) & set("()[]{}")]
    validate_layout(found.layout, found.markdown)


def test_signs_are_only_taken_over_if_they_are_brackets_and_apart_from_the_text():
    height = 25
    lines = [
        {"text": text, "left": 40, "top": top, "width": 200, "height": height, "words": [[40, 200]]}
        for text, top in (("sail\\(\\)", 40), ("3", 80), ("wave\\(\\)", 200))
    ]
    before = TesseractResult(
        "sail\\(\\)\n3\n\nwave\\(\\)",
        {
            "schema": "mdwb.ocr-layout.v1",
            "width": 400,
            "height": 300,
            "lines": lines,
        },
    )
    sheet = png()  # Only its size counts here.

    def words(*found):
        return tsv(
            *(
                f"5\t1\t1\t1\t{number}\t1\t{left}\t{top}\t{width}\t20\t90\t{text}"
                for number, (left, top, width, text) in enumerate(found, 1)
            )
        )

    signs = [
        _Sign((20, 80, 30, 105), 1, missed=False, place=(300, 10, 310, 60)),
        _Sign((20, 120, 30, 145), 1, missed=True, place=(300, 70, 310, 120)),
        _Sign((20, 240, 30, 265), 2, missed=True, place=(300, 130, 310, 180)),
    ]
    after = _add_brackets(
        before, words((300, 20, 10, "}"), (300, 80, 10, "]"), (298, 140, 12, "}")), sheet, signs
    )
    assert after.markdown == "sail\\(\\)\n}\n\\]\n\nwave\\(\\)\n}"
    assert [line["top"] for line in after.layout["lines"]] == [40, 80, 120, 200, 240]
    # A digit stays, and a word that begins in the text before the sign may hold a bracket of that text.
    assert (
        _add_brackets(
            before,
            words((300, 20, 10, "3"), (250, 80, 60, "x)}"), (300, 140, 10, "a")),
            sheet,
            signs,
        )
        is before
    )


def test_tsv_preserves_reading_order_paragraphs_literal_text_and_word_union():
    result = _parse_tsv(
        tsv(
            "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\t95.2\tInvoice",
            "5\t1\t1\t1\t1\t2\t225\t20\t90\t28\t87\t7359",
            "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\t**total**",
            "5\t1\t2\t1\t1\t1\t32\t220\t180\t30\t90\t# Heading",
        ),
        720,
        340,
    )
    assert result.markdown == "Invoice 7359\n\\*\\*total\\*\\*\n\n\\# Heading"
    assert result.layout["lines"][0] == {
        "text": "Invoice 7359",
        "left": 32,
        "top": 19,
        "width": 283,
        "height": 30,
        "words": [[32, 180, 95], [225, 90, 87]],
    }
    validate_layout(result.layout, result.markdown)
    line = result.layout["lines"][0]

    def with_words(words):
        return {**result.layout, "lines": [{**line, "words": words}, *result.layout["lines"][1:]]}

    # Captures from before words had it don't say how sure Tesseract was.
    validate_layout(with_words([[32, 180], [225, 90]]), result.markdown)
    for words in (
        [[32, 180]],
        [[31, 180], [225, 90]],
        [[32, 180], [225, 91]],
        [[32, 0], [225, 90]],
        [[32], [225, 90]],
        "ab",
        [[32, 180, 95.5], [225, 90, 87]],
        [[32, 180, 95, 1], [225, 90, 87]],
    ):
        with pytest.raises(TesseractError, match="evidence"):
            validate_layout(with_words(words), result.markdown)
    # Saved captures hold only the lines.
    del line["words"]
    validate_layout(result.layout, result.markdown)
    with pytest.raises(TesseractError, match="evidence"):
        validate_layout(result.layout, "An unrelated transcription")


@pytest.mark.parametrize(
    "row",
    [
        "5\t1\t1\t1\t1\t1\t700\t19\t180\t30\t90\toutside",
        "5\t1\t1\t1\t1\t1\t32\t330\t180\t30\t90\toutside",
        "5\t1\t1\t1\t1\t1\t-1\t19\t180\t30\t90\tnegative",
        "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\tnan\tinvalid",
        "5\t2\t1\t1\t1\t1\t32\t19\t180\t30\t90\twrong page",
        "5\t1\t0\t1\t1\t1\t32\t19\t180\t30\t90\tno block",
        "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\t90\tbad\tcolumn",
        "unexpected columns",
    ],
)
def test_tsv_rejects_invalid_or_out_of_bounds_evidence(row):
    with pytest.raises(TesseractError):
        _parse_tsv(tsv(row), 720, 340)


def test_tsv_refuses_conflicting_pages_and_reused_line_identifiers():
    with pytest.raises(TesseractError, match="dimensions"):
        _parse_tsv(tsv(), 721, 340)
    with pytest.raises(TesseractError, match="order"):
        _parse_tsv(
            tsv(
                "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\t90\tfirst",
                "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\tsecond",
                "5\t1\t1\t1\t1\t2\t225\t19\t90\t30\t90\treordered",
            ),
            720,
            340,
        )


def test_code_gets_back_every_character_that_was_escaped():
    chosen = random.Random(7)
    parts = [
        *r"\`*_[]~|#+-=.):;&<>@$!(){}'" + '"',
        "&lt;",
        "&#46;",
        "$$",
        "http://",
        "www.",
        "1.",
        "2)",
        "a",
        " ",
        "\n",
    ]
    for _ in range(3000):
        text = "".join(chosen.choices(parts, k=chosen.randint(1, 12)))
        markdown = _literal_markdown(text.encode())
        assert recognized_text(markdown).split() == text.split(), (text, markdown)


def test_ocr_line_citation_requires_unique_literal_text_and_verified_geometry():
    result = _parse_tsv(
        tsv(
            "5\t1\t1\t1\t1\t1\t32\t19\t360\t30\t95\thttps://example.test",
            "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\tTotal 58",
            "5\t1\t2\t1\t1\t1\t32\t220\t180\t30\t90\tTotal 58",
        ),
        720,
        340,
    )
    tile = {"index": 0, "sha256": "a" * 64, "width": 720, "height": 340}
    layout: dict[str, Any] = {"tile_index": 0, "tile_sha256": tile["sha256"], **result.layout}
    assert _ocr_line_band("example.test", tile, [layout]) == (19, 49)
    assert _ocr_line_band("Total 58", tile, [layout]) is None
    assert _ocr_line_band("https&#58;//example.test", tile, [layout]) == (19, 49)
    assert _ocr_line_band("#58", tile, [layout]) is None
    document = "58 https&#58;//example.test"
    assert _literal_span_bounds(document, 0, 2)
    start = document.index("58", 2)
    assert not _literal_span_bounds(document, start, start + 2)
    assert not _literal_span_bounds("&lt;script&gt;", 1, 3)
    assert not _literal_span_bounds(r"\# Heading", 0, 1)
    with pytest.raises(CitationError) as mismatch:
        _ocr_line_band("example.test", tile, [{**layout, "tile_sha256": "b" * 64}])
    assert mismatch.value.code == "source_mismatch"
    # Code is written without escapes and with its indentation.
    code = _parse_tsv(
        tsv(
            "5\t1\t1\t1\t1\t1\t32\t19\t100\t30\t95\trow_ids[0]",
            "5\t1\t1\t1\t1\t2\t200\t19\t100\t30\t95\t=",
            "5\t1\t1\t1\t1\t3\t320\t19\t100\t30\t95\t<none>",
            "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\treturn",
        ),
        720,
        340,
    )
    layout = {"tile_index": 0, "tile_sha256": tile["sha256"], **code.layout}
    assert _ocr_line_band("    row_ids[0]   = <none>", tile, [layout], code=True) == (19, 49)
    assert _ocr_line_band("row_ids[0] = <none>", tile, [layout]) is None
    assert _ocr_line_band("<none>\n    return", tile, [layout], code=True) == (19, 100)
    assert _ocr_line_band("<none>\nraise", tile, [layout], code=True) is None
    assert _ocr_line_band("&lt;none", tile, [layout], code=True) is None
    # Lines of code from the page have the place the page gives them.
    located = {
        **tile,
        "source_y_offset": 1000,
        "viewport_y_offset": 900,
        "scale_y": 1,
        "device_scale_factor": 2,
        "height": 340,
    }
    box = {
        "css_box": {"x": 0, "y": 1010, "width": 300, "height": 160},
        "viewport_y_offset": 0,
        "last_viewport_y_offset": 900,
        "lines": [
            [10, 0, 90, 15, "if ready:"],
            [30, 20, 90, 15, '    say("on")'],
            [30, 40, 90, 15, '    say("on")  # twice'],
            [10, 200, 90, 15, "below this tile"],
        ],
    }
    assert _code_band('ready:\n    say("on")', located, [box]) == (20, 90)
    assert _code_band("say( 'on' )", located, [box]) is None
    assert _code_band("# twice", located, [box, dict(box)]) == (
        100,
        130,
    )  # The same place, noted twice.
    for span, other in (
        ('say("on")', box),  # It is there twice.
        ("below this tile", box),
        ("# twice", {**box, "last_viewport_y_offset": 800}),  # not in this screenshot
        ("# twice", {**box, "lines": [["10", 0, 90, 15, "# twice"]]}),
        ("# twice", {**box, "lines": None}),
    ):
        assert _code_band(span, located, [other]) is None, span
    # A quotation from a wrapped paragraph covers its lines, also when a divided word was joined.
    prose = _parse_tsv(
        tsv(
            "5\t1\t1\t1\t1\t1\t32\t19\t360\t30\t95\tThe pier lease ends on the se-",
            "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\tcond of May",
            "5\t1\t1\t1\t3\t1\t32\t120\t180\t30\t90\tunless renewed.",
            "5\t1\t2\t1\t1\t1\t32\t220\t180\t30\t90\tcond of May",
            "5\t1\t2\t1\t2\t1\t32\t270\t180\t30\t90\tunless cancelled.",
        ),
        720,
        340,
    )
    layout = {"tile_index": 0, "tile_sha256": tile["sha256"], **prose.layout}
    assert _ocr_line_band("ends on the second of May", tile, [layout]) == (19, 100)
    assert _ocr_line_band("lease ends on the second of May unless renewed", tile, [layout]) == (
        19,
        150,
    )
    assert _ocr_line_band("of May unless", tile, [layout]) is None  # It is there twice.
    assert _ocr_line_band("ends on the third of May", tile, [layout]) is None
    # The Markdown separates words as the page does, the recognized line can differ.
    spaced = _parse_tsv(
        tsv(
            "5\t1\t1\t1\t1\t1\t32\t19\t360\t30\t95\tacitizen of Denmark",
            "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\ta citizen of Poland",
        ),
        720,
        340,
    )
    layout = {"tile_index": 0, "tile_sha256": tile["sha256"], **spaced.layout}
    assert _ocr_line_band("a citizen of Denmark", tile, [layout]) == (19, 49)
    assert _ocr_line_band("a citizen of", tile, [layout]) is None  # It is there twice as well.
    malformed = {**layout, "lines": [{**layout["lines"][0], "top": 339}]}
    with pytest.raises(CitationError):
        _ocr_line_band("example.test", tile, [malformed])


def program(root: Path, body: str) -> str:
    path = root / "local ocr"
    path.write_text(
        f"#!{sys.executable}\nimport os, sys, time\nfrom pathlib import Path\n" + dedent(body)
    )
    path.chmod(0o700)
    return str(path)


async def test_identity_binds_executable_version_language_order_and_selected_models(tmp_path):
    for name in ("eng", "deu"):
        (tmp_path / f"{name}.traineddata").write_text(name)
    version = tmp_path / "version"
    version.write_text("5.1.2")
    binary = program(
        tmp_path,
        """
        root = Path(__file__).parent
        if sys.argv[1:] == ["--version"]:
            print("tesseract", (root / "version").read_text())
        elif sys.argv[1:] == ["--list-langs"]:
            print(f'List of available languages in "{root}" (2):')
            print("eng", "deu", sep="\\n")
        else:
            sys.exit(1)
        """,
    )

    async def identity(language="eng"):
        return await probe_identity(executable=binary, language=language)

    first = await identity()
    assert first[0] == "5.1.2"
    both = await identity("eng+deu")
    reversed_order = await identity("deu+eng")
    (tmp_path / "deu.traineddata").write_text("updated")
    assert await identity() == first
    changed_model = await identity("eng+deu")
    version.write_text("5.2.1")
    changed_version = await identity()
    Path(binary).write_text(Path(binary).read_text() + "\n# build 2\n")
    changed_build = await identity()
    results = (first, both, reversed_order, changed_model, changed_version, changed_build)
    assert len({fingerprint for _, fingerprint in results}) == len(results)
    with pytest.raises(TesseractError, match="not installed"):
        await identity("eng+fra")
    (tmp_path / "eng.traineddata").write_bytes(b"")
    with pytest.raises(TesseractError, match="Invalid"):
        await identity()


@pytest.mark.parametrize(
    "folder", ["tessdata", "tesseract-ocr/4.00/tessdata", "tesseract/tessdata"]
)
async def test_identity_finds_the_languages_of_tesseract_4(tmp_path, folder):
    """Ubuntu 22.04 and Enterprise Linux 9 ship 4.1.1, which lists languages without their folder."""
    bin_folder, languages = tmp_path / "bin", tmp_path / "share" / folder
    bin_folder.mkdir()
    languages.mkdir(parents=True)
    for name in ("eng", "osd"):
        (languages / f"{name}.traineddata").write_text(name)
    binary = program(
        bin_folder,
        """
        if sys.argv[1:] == ["--version"]:
            print("tesseract 4.1.1")
        else:
            print("List of available languages (3):", "eng", "osd", "script/Latin", sep="\\n")
        """,
    )

    version, first = await probe_identity(executable=binary, language="eng")
    assert version == "4.1.1"
    (languages / "eng.traineddata").write_text("updated")
    assert (await probe_identity(executable=binary, language="eng"))[1] != first
    (languages / "deu.traineddata").write_text("never listed by this program")
    with pytest.raises(TesseractError, match="folder"):
        await probe_identity(executable=binary, language="eng")


@pytest.mark.parametrize(
    "language",
    [
        "",
        "eng+",
        "eng++deu",
        "../eng",
        "eng/deu",
        "-abc",
        "eng\n",
        "ö",
        "eng+eng",
        "eng+osd",
        "a+b+c+d+e+f+g+h+i",
        "a" * 33,
    ],
)
def test_unsafe_languages_rejected(language):
    assert validate_language("eng+chi_sim") == "eng+chi_sim"
    with pytest.raises(TesseractError, match="language"):
        validate_language(language)


@pytest.mark.parametrize(
    ("text", "declared", "configured", "expected"),
    [
        ("Маяк на берегу моря", "ru", "eng", "rus+eng"),
        ("Маяк на березі моря", "uk-UA", "eng", "ukr+eng"),
        ("Фар на брегу", "sr", "eng", "rus+eng"),  # Serbian isn't installed.
        ("灯台は船の目印です", "ja", "eng", "jpn+eng"),
        ("灯塔为船只指引方向", None, "eng", "chi_sim+eng"),
        ("燈塔為船隻指引方向", "zh-Hant", "eng", "chi_tra+eng"),
        ("燈塔為船隻指引方向 灯塔为船只指引", "zh", "eng", "chi_tra+chi_sim+eng"),
        ("Die Türme am Meer", "de_AT", "eng", "deu+eng"),
        ("Die Türme am Meer", None, "eng", "eng"),
        ("Маяк lighthouse", "ru", "eng+rus", "eng+rus"),
        ("A lighthouse guides the ships at night, in Russian: маяк", "en", "eng", "eng"),
        ("7.50 + 3 = ?", "../ru", "eng", "eng"),
        ("", None, "deu", "deu"),
    ],
)
async def test_a_page_is_read_in_the_installed_languages_of_its_text(
    tmp_path, text, declared, configured, expected
):
    binary = program(
        tmp_path,
        """
        assert sys.argv[1:] == ["--list-langs"]
        names = "chi_sim chi_tra deu eng jpn osd rus ukr".split()
        print('List of available languages in "/models/" (8):', *names, sep="\\n")
        """,
    )
    scripts = scripts_of(text, declared)
    assert await language_for_page(scripts, configured=configured, executable=binary) == (
        expected,
        [],
    )


async def test_scripts_without_an_installed_language_are_named(tmp_path):
    binary = program(
        tmp_path, """print('List of available languages in "/models/" (1):', "eng", sep="\\n")"""
    )

    async def language(text, declared=None):
        scripts = scripts_of(text, declared)
        return await language_for_page(scripts, configured="eng", executable=binary)

    assert await language("Φάρος abcde", "el") == ("eng", [("Greek", 0.5, "ell")])
    assert await language("灯台 あ ab", "ja") == ("eng", [("Japanese", 0.6, "jpn")])
    assert await language("Ein schöner Tag", "de") == ("eng", [("Latin", 1.0, "deu")])
    with pytest.raises(TesseractError, match="unavailable"):
        await language_for_page(
            scripts_of("Φάρος", "el"), configured="eng", executable="/missing/binary"
        )


async def test_the_script_of_a_picture_is_guessed(tmp_path):
    binary = program(
        tmp_path,
        """
        assert sys.argv[1:6] == ["stdin", "stdout", "--psm", "0", "-l"] and sys.argv[6] == "osd"
        sys.stdin.buffer.read()
        answer = (Path(__file__).parent / "answer").read_text()
        print(answer)
        sys.exit(not answer)
        """,
    )

    async def guess(answer):
        (tmp_path / "answer").write_text(answer)
        return await guess_script(png(), executable=binary, timeout_seconds=9)

    rows = "Page number: 0\nRotate: 0\nScript: {}\nScript confidence: 7.54"
    assert await guess(rows.format("Greek")) == (7.54, ["Greek"])
    assert await guess(rows.format("Hangul")) == (7.54, ["Korean"])
    assert await guess(rows.format("Han")) == (7.54, ["Simplified Chinese", "Traditional Chinese"])
    for answer in ("", "Script: Greek", "Too few characters"):
        with pytest.raises(TesseractError):
            await guess(answer)
    with pytest.raises(TesseractError, match="PNG"):
        await guess_script(b"/etc/passwd", executable=binary, timeout_seconds=9)


def test_certainty_counts_long_words_more_and_needs_enough_of_them():
    def layout(*words):
        return {"lines": [{"words": [[0, width, sure] for width, sure in words]}, {"text": "?"}]}

    assert certainty([layout(*[(30, 90)] * 10), None, layout(*[(10, 10)] * 10)]) == 70
    assert certainty([layout(*[(30, 5)] * 19)]) == 100
    assert certainty([]) == 100
    assert certainty([{"lines": [{"words": [[0, 9]] * 30}]}]) == 100  # from an older capture


# The first article of the Universal Declaration of Human Rights.
ARTICLE = {
    "eng": "All human beings are born free and equal in dignity and rights. They are endowed with reason and conscience and should act towards one another in a spirit of brotherhood.",
    "deu": "Alle Menschen sind frei und gleich an Würde und Rechten geboren. Sie sind mit Vernunft und Gewissen begabt und sollen einander im Geist der Brüderlichkeit begegnen.",
    "fra": "Tous les êtres humains naissent libres et égaux en dignité et en droits. Ils sont doués de raison et de conscience et doivent agir les uns envers les autres dans un esprit de fraternité.",
    "spa": "Todos los seres humanos nacen libres e iguales en dignidad y derechos y, dotados como están de razón y conciencia, deben comportarse fraternalmente los unos con los otros.",
    "por": "Todos os seres humanos nascem livres e iguais em dignidade e em direitos. Dotados de razão e de consciência, devem agir uns para com os outros em espírito de fraternidade.",
    "ita": "Tutti gli esseri umani nascono liberi ed eguali in dignità e diritti. Essi sono dotati di ragione e di coscienza e devono agire gli uni verso gli altri in spirito di fratellanza.",
    "nld": "Alle mensen worden vrij en gelijk in waardigheid en rechten geboren. Zij zijn begiftigd met verstand en geweten, en behoren zich jegens elkander in een geest van broederschap te gedragen.",
    "swe": "Alla människor är födda fria och lika i värde och rättigheter. De är utrustade med förnuft och samvete och bör handla gentemot varandra i en anda av broderskap.",
    "pol": "Wszyscy ludzie rodzą się wolni i równi pod względem swej godności i swych praw. Są oni obdarzeni rozumem i sumieniem i powinni postępować wobec innych w duchu braterstwa.",
    "tur": "Bütün insanlar hür, haysiyet ve haklar bakımından eşit doğarlar. Akıl ve vicdana sahiptirler ve birbirlerine karşı kardeşlik zihniyeti ile hareket etmelidirler.",
    "vie": "Tất cả mọi người sinh ra đều được tự do và bình đẳng về nhân phẩm và quyền lợi. Mọi con người đều được tạo hoá ban cho lý trí và lương tâm và cần phải đối xử với nhau trong tình anh em.",
    "rus": "Все люди рождаются свободными и равными в своем достоинстве и правах. Они наделены разумом и совестью и должны поступать в отношении друг друга в духе братства.",
    "ukr": "Всі люди народжуються вільними і рівними у своїй гідності та правах. Вони наділені розумом і совістю і повинні діяти у відношенні один до одного в дусі братерства.",
}


@pytest.mark.parametrize("language", ARTICLE)
def test_the_commonest_words_tell_a_language(language):
    # One sentence is little. Two or three paragraphs of a PDF have ten times as many of them.
    text = " ".join(ARTICLE[language] for _ in range(4))
    assert [name for _, _, name in scripts_of(text, None)] == [language]


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        # left, width and text; the words are 20 high
        ([(10, 20, "灯"), (36, 20, "台"), (62, 20, "は")], "灯台は"),
        ([(10, 20, "灯台"), (46, 20, "船")], "灯台 船"),
        ([(10, 20, "등"), (34, 20, "대"), (62, 20, "는")], "등대 는"),
        ([(10, 20, "ประ"), (40, 20, "ภา"), (74, 20, "คาร")], "ประภา คาร"),
        ([(10, 20, "第"), (33, 10, "4"), (50, 20, "等")], "第4 等"),
        ([(10, 20, "light"), (31, 20, "house")], "light house"),
    ],
)
def test_characters_are_joined_to_words_where_the_picture_has_no_space(words, expected):
    rows = (
        f"5\t1\t1\t1\t1\t{number}\t{left}\t30\t{width}\t20\t{90 - number}\t{text}"
        for number, (left, width, text) in enumerate(words, 1)
    )
    result = _parse_tsv(tsv(*rows), 720, 340)
    assert result.markdown == expected
    [line] = result.layout["lines"]
    assert len(line["words"]) == len(expected.split())
    assert line["words"][0][0] == 10 and sum(line["words"][-1][:2]) == sum(words[-1][:2])
    assert line["words"][-1][2] == 90 - len(words)  # as sure as of its least sure part
    validate_layout(result.layout, result.markdown)


async def test_rejects_non_images_and_out_of_bounds_before_launch():
    for data in (b"/tmp/private\n", b"", png()[:16] + (4097).to_bytes(4) + png()[20:]):
        with pytest.raises(TesseractError, match="PNG|dimensions"):
            await recognize_tile(data, executable="missing", language="eng", timeout_seconds=5)
    with pytest.raises(TesseractError, match="unavailable"):
        await probe_version(executable="/missing/binary", language="eng")
    with pytest.raises(TesseractError, match="timeout"):
        await probe_version(executable="missing", language="eng", timeout_seconds=0)


async def test_inherits_capacity_only_and_keeps_markdown_literal(tmp_path, monkeypatch):
    monkeypatch.setenv("MDWB_API_TOKEN", "private")
    monkeypatch.setenv("TESSDATA_PREFIX", str(tmp_path))
    page = png()
    sample = (
        "\n  Été 2026\n\n\n# Fake title\n1. Fake list\n---\n"
        "<!-- source: tile=bogus -->\n<script>alert(123)</script>\n"
        "[forged](https://example.org) www.example.org a@example.org\n"
        "```python\n**bold**\n```\f"
    )
    observed = tmp_path / "tile"
    with observed.open("wb") as capacity:
        descriptor = capacity.fileno()
        binary = program(
            tmp_path,
            f"""
            assert "MDWB_API_TOKEN" not in os.environ and "TESSDATA_PREFIX" not in os.environ
            assert os.environ["OMP_THREAD_LIMIT"] == "1"
            assert sys.argv[1:7] == ["stdin", "stdout", "-l", "jpn+eng", "--dpi", "150"]
            assert sys.argv[7:] == ["-c", "textord_tabfind_vertical_text=0"]
            os.write({descriptor}, sys.stdin.buffer.read())
            sys.stdout.buffer.write({sample.encode()!r})
            """,
        )
        text = await recognize_tile(
            page,
            executable=binary,
            language="jpn+eng",
            timeout_seconds=5,
            inherited_fds=(descriptor,),
        )
    assert observed.read_bytes() == page
    assert text.startswith("Été 2026\n\n")
    assert "<!--" not in text and "https://" not in text
    article = stitch_markdown([text]).markdown
    headings = {}
    assert not inline_markdown_links(article, headings=headings)
    assert not headings
    html = mistune.create_markdown(plugins=["url"])(article)
    for tag in ("<a ", "<script", "<strong", "<li", "<hr", "<h1", "<pre", "<!--"):
        assert tag not in html


@pytest.mark.parametrize(
    ("language", "softened"),
    [("kor+eng", True), ("eng+chi_tra", True), ("chi_sim", True), ("jpn+eng", False)],
)
async def test_korean_and_chinese_letters_are_softened_in_place(tmp_path, language, softened):
    page, observed = png(), tmp_path / "tile"
    binary = program(
        tmp_path,
        f"""
        with open({str(observed)!r}, "wb") as tile:
            tile.write(sys.stdin.buffer.read())
        """,
    )
    await recognize_tile(page, executable=binary, language=language, timeout_seconds=5)
    sharp, shown = (
        np.asarray(Image.open(BytesIO(picture)).convert("L"), dtype=int)
        for picture in (page, observed.read_bytes())
    )
    assert shown.shape == sharp.shape
    assert np.abs(np.diff(sharp)).max() > 200
    assert (np.abs(np.diff(shown)).max() < 100) == softened
    # The words stay where they are, so their boxes still fit the original picture.
    places = [np.argwhere(picture < 200) for picture in (sharp, shown)]
    assert np.abs(places[0].min(axis=0) - places[1].min(axis=0)).max() <= 2
    assert np.abs(places[0].max(axis=0) - places[1].max(axis=0)).max() <= 2


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("print('private', file=sys.stderr); sys.exit(42)", "code 42"),
        ("sys.stdout.buffer.write(b'\\xff')", "failed"),
        ("print('x\\0y')", "Invalid"),
        ("print('x' * 2**21); time.sleep(10)", "exceeded"),
        ("print('x' * 2**17, file=sys.stderr); time.sleep(10)", "exceeded"),
    ],
)
async def test_invalid_and_excessive_output_does_not_escape(tmp_path, command, message):
    binary = program(tmp_path, command)
    with pytest.raises(TesseractError, match=message) as error:
        await recognize_tile(png(), executable=binary, language="eng", timeout_seconds=3)
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "command",
    [
        "print('private version')",
        "print('tesseract 5.5.0' if '--version' in sys.argv else 'private')",
        "print('tesseract 5.5.0' if '--version' in sys.argv else 'eng')",
    ],
)
async def test_malformed_inventory_fails_closed_without_echoing_output(tmp_path, command):
    with pytest.raises(TesseractError, match="Unrecognized") as error:
        await probe_version(executable=program(tmp_path, command), language="eng")
    assert "private" not in str(error.value)


async def test_timeout_reaps_probe_process(tmp_path):
    pid = tmp_path / "pid"
    binary = program(tmp_path, f"Path({str(pid)!r}).write_text(str(os.getpid()))\ntime.sleep(30)")
    with pytest.raises(TesseractError, match="timed out"):
        await probe_version(executable=binary, language="eng", timeout_seconds=1)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


async def test_cancellation_kills_group_and_reaps_subprocess(tmp_path):
    pid = tmp_path / "pid"
    binary = program(
        tmp_path,
        f"""
        import subprocess
        assert os.getpgrp() == os.getpid()
        # A descendant intentionally inherits the pipes. Killing just the parent hangs.
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(12)"])
        Path({str(pid)!r}).write_text(str(os.getpid()))
        time.sleep(30)
        """,
    )
    task = asyncio.create_task(
        recognize_tile(png(), executable=binary, language="eng", timeout_seconds=20)
    )
    async with asyncio.timeout(5):
        while not pid.exists() or not pid.read_text():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
