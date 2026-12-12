"""Exercise the local Tesseract contract with real subprocesses and generated PNGs."""

from __future__ import annotations

import asyncio
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import sys
from textwrap import dedent

import mistune
from PIL import Image, ImageDraw, ImageFont
import pytest

from app.citations import inline_markdown_links
from app.stitch import stitch_markdown
from app.tesseract import (
    TesseractError,
    probe_identity,
    probe_version,
    recognize_tile,
    validate_language,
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
