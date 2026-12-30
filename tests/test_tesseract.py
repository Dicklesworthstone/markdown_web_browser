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
from PIL import Image, ImageDraw, ImageFont
import pytest

from app.citations import CitationError, _literal_span_bounds, _ocr_line_band, inline_markdown_links
from app.stitch import stitch_markdown
from app.tesseract import (
    TesseractError,
    _legible,
    _literal_markdown,
    _parse_tsv,
    probe_identity,
    probe_version,
    recognize_tile,
    recognized_text,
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
        png(), executable="tesseract", language="eng", timeout_seconds=10, include_layout=True,
    )
    assert "Invoice number 7359" in recognized.markdown
    assert (recognized.layout["width"], recognized.layout["height"]) == (720, 340)
    invoice = next(line for line in recognized.layout["lines"] if "7359" in line["text"])
    assert 19 <= invoice["top"] < 45 and invoice["top"] + invoice["height"] < 75
    assert invoice["left"] >= 32 and invoice["width"] < 600
    empty = await recognize_tile(
        png(blank=True), executable="tesseract", language="eng", timeout_seconds=10, include_layout=True,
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


@pytest.mark.parametrize("ink,photo,gray", [
    ((51, 102, 204), True, True),  # a link beside a dark photo
    ((51, 102, 204), False, False),
    ((0, 0, 0), False, False),
])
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
                draw.rectangle((x, y, x + 9, y + 9), fill=(shades.randrange(10, 50), shades.randrange(50, 90), shades.randrange(60, 100)))
    out = BytesIO()
    page.save(out, "PNG")
    picture = out.getvalue()
    legible = _legible(picture)
    assert (Image.open(BytesIO(legible)).mode == "L") if gray else legible is picture
    text = await recognize_tile(picture, executable="tesseract", language="eng", timeout_seconds=30)
    assert "Lamps and lenses serve as a" in text and "navigational aid for pilots" in text


def test_tsv_preserves_reading_order_paragraphs_literal_text_and_word_union():
    result = _parse_tsv(tsv(
        "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\t95.2\tInvoice",
        "5\t1\t1\t1\t1\t2\t225\t20\t90\t28\t87\t7359",
        "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\t**total**",
        "5\t1\t2\t1\t1\t1\t32\t220\t180\t30\t90\t# Heading",
    ), 720, 340)
    assert result.markdown == "Invoice 7359\n\\*\\*total\\*\\*\n\n\\# Heading"
    assert result.layout["lines"][0] == {
        "text": "Invoice 7359", "left": 32, "top": 19, "width": 283, "height": 30,
        "words": [[32, 180], [225, 90]],
    }
    validate_layout(result.layout, result.markdown)
    line = result.layout["lines"][0]
    for words in ([[32, 180]], [[31, 180], [225, 90]], [[32, 180], [225, 91]], [[32, 0], [225, 90]], [[32], [225, 90]], "ab"):
        with pytest.raises(TesseractError, match="evidence"):
            validate_layout({**result.layout, "lines": [{**line, "words": words}, *result.layout["lines"][1:]]}, result.markdown)
    # Saved captures hold only the lines.
    del line["words"]
    validate_layout(result.layout, result.markdown)
    with pytest.raises(TesseractError, match="evidence"):
        validate_layout(result.layout, "An unrelated transcription")


@pytest.mark.parametrize("row", [
    "5\t1\t1\t1\t1\t1\t700\t19\t180\t30\t90\toutside",
    "5\t1\t1\t1\t1\t1\t32\t330\t180\t30\t90\toutside",
    "5\t1\t1\t1\t1\t1\t-1\t19\t180\t30\t90\tnegative",
    "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\tnan\tinvalid",
    "5\t2\t1\t1\t1\t1\t32\t19\t180\t30\t90\twrong page",
    "5\t1\t0\t1\t1\t1\t32\t19\t180\t30\t90\tno block",
    "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\t90\tbad\tcolumn",
    "unexpected columns",
])
def test_tsv_rejects_invalid_or_out_of_bounds_evidence(row):
    with pytest.raises(TesseractError):
        _parse_tsv(tsv(row), 720, 340)


def test_tsv_refuses_conflicting_pages_and_reused_line_identifiers():
    with pytest.raises(TesseractError, match="dimensions"):
        _parse_tsv(tsv(), 721, 340)
    with pytest.raises(TesseractError, match="order"):
        _parse_tsv(tsv(
            "5\t1\t1\t1\t1\t1\t32\t19\t180\t30\t90\tfirst",
            "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\tsecond",
            "5\t1\t1\t1\t1\t2\t225\t19\t90\t30\t90\treordered",
        ), 720, 340)


def test_code_gets_back_every_character_that_was_escaped():
    chosen = random.Random(7)
    parts = [*r"\`*_[]~|#+-=.):;&<>@$!(){}'" + '"', "&lt;", "&#46;", "$$", "http://", "www.", "1.", "2)", "a", " ", "\n"]
    for _ in range(3000):
        text = "".join(chosen.choices(parts, k=chosen.randint(1, 12)))
        markdown = _literal_markdown(text.encode())
        assert recognized_text(markdown).split() == text.split(), (text, markdown)


def test_ocr_line_citation_requires_unique_literal_text_and_verified_geometry():
    result = _parse_tsv(tsv(
        "5\t1\t1\t1\t1\t1\t32\t19\t360\t30\t95\thttps://example.test",
        "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\tTotal 58",
        "5\t1\t2\t1\t1\t1\t32\t220\t180\t30\t90\tTotal 58",
    ), 720, 340)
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
    code = _parse_tsv(tsv(
        "5\t1\t1\t1\t1\t1\t32\t19\t100\t30\t95\trow_ids[0]",
        "5\t1\t1\t1\t1\t2\t200\t19\t100\t30\t95\t=",
        "5\t1\t1\t1\t1\t3\t320\t19\t100\t30\t95\t<none>",
        "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\treturn",
    ), 720, 340)
    layout = {"tile_index": 0, "tile_sha256": tile["sha256"], **code.layout}
    assert _ocr_line_band("    row_ids[0]   = <none>", tile, [layout], code=True) == (19, 49)
    assert _ocr_line_band("row_ids[0] = <none>", tile, [layout]) is None
    assert _ocr_line_band("<none>\n    return", tile, [layout], code=True) == (19, 100)
    assert _ocr_line_band("<none>\nraise", tile, [layout], code=True) is None
    assert _ocr_line_band("&lt;none", tile, [layout], code=True) is None
    # A quotation from a wrapped paragraph covers its lines, also when a divided word was joined.
    prose = _parse_tsv(tsv(
        "5\t1\t1\t1\t1\t1\t32\t19\t360\t30\t95\tThe pier lease ends on the se-",
        "5\t1\t1\t1\t2\t1\t32\t70\t180\t30\t90\tcond of May",
        "5\t1\t1\t1\t3\t1\t32\t120\t180\t30\t90\tunless renewed.",
        "5\t1\t2\t1\t1\t1\t32\t220\t180\t30\t90\tcond of May",
        "5\t1\t2\t1\t2\t1\t32\t270\t180\t30\t90\tunless cancelled.",
    ), 720, 340)
    layout = {"tile_index": 0, "tile_sha256": tile["sha256"], **prose.layout}
    assert _ocr_line_band("ends on the second of May", tile, [layout]) == (19, 100)
    assert _ocr_line_band("lease ends on the second of May unless renewed", tile, [layout]) == (19, 150)
    assert _ocr_line_band("of May unless", tile, [layout]) is None  # It is there twice.
    assert _ocr_line_band("ends on the third of May", tile, [layout]) is None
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
            assert sys.argv[1:] == ["stdin", "stdout", "-l", "chi_sim+eng", "--dpi", "150"]
            os.write({descriptor}, sys.stdin.buffer.read())
            sys.stdout.buffer.write({sample.encode()!r})
            """,
        )
        text = await recognize_tile(
            page,
            executable=binary,
            language="chi_sim+eng",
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
