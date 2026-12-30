"""Local CPU transcription of one PNG per Tesseract subprocess."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import struct
import threading
from typing import Any, Literal, overload

import numpy as np

from app.tiler import _require_pyvips

_MAX_TEXT_BYTES = 1024 * 1024
_MAX_DIAGNOSTIC_BYTES = 64 * 1024
_MAX_MODEL_BYTES = 512 * 1024 * 1024
_PNG_PREFIX = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


class TesseractError(RuntimeError):
    """A safe failure message without paths, OCR text, or child diagnostics."""


@dataclass(slots=True)
class TesseractResult:
    """Literal Markdown and the recognized lines in input-image pixel coordinates."""

    markdown: str
    layout: dict[str, Any]


def validate_layout(layout: Any, markdown: str) -> None:
    """Refuse malformed or text-detached geometry, including restored checkpoints."""
    invalid = TesseractError("Invalid Tesseract line evidence")
    if not isinstance(layout, dict) or set(layout) != {"schema", "width", "height", "lines"}:
        raise invalid
    if layout["schema"] != "mdwb.ocr-layout.v1":
        raise invalid
    for key in ("width", "height"):
        if type(layout[key]) is not int or not 1 <= layout[key] <= 4096:
            raise invalid
    lines = layout["lines"]
    if not isinstance(lines, list) or len(lines) > 20000:
        raise invalid
    for line in lines:
        # Published evidence has no word positions; they only help to assemble the text.
        if not isinstance(line, dict) or set(line) - {"words"} != {"text", "left", "top", "width", "height"}:
            raise invalid
        if (
            not isinstance(line["text"], str) or not line["text"].strip()
            or any(char in line["text"] for char in "\r\n\t\x00")
            or any(type(line[key]) is not int for key in ("left", "top", "width", "height"))
            or min(line["left"], line["top"]) < 0 or min(line["width"], line["height"]) <= 0
            or line["left"] + line["width"] > layout["width"]
            or line["top"] + line["height"] > layout["height"]
        ):
            raise invalid
        words = line.get("words")
        if words is not None and (
            not isinstance(words, list) or len(words) != len(line["text"].split())
            or any(
                not isinstance(word, list) or len(word) != 2 or any(type(value) is not int for value in word)
                or word[0] < line["left"] or word[1] <= 0 or word[0] + word[1] > line["left"] + line["width"]
                for word in words
            )
        ):
            raise invalid
    if [line["text"] for line in lines] != [line for line in markdown.splitlines() if line]:
        raise invalid


def _parse_tsv(output: bytes, width: int, height: int) -> TesseractResult:
    """Group actual word boxes into line bands without guessing text locations."""
    rows = output.decode("utf-8").splitlines()
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
    if not rows or rows[0] != header or b"\x00" in output:
        raise TesseractError("Invalid Tesseract TSV output")
    groups: dict[tuple[int, int, int], list[tuple[str, int, int, int, int]]] = {}
    page_seen = False
    previous = None
    for row in rows[1:]:
        values = row.split("\t", 11)
        if len(values) != 12:
            raise TesseractError("Invalid Tesseract TSV row")
        level, page, block, paragraph, line, word, left, top, w, h = map(int, values[:10])
        confidence = float(values[10])
        text = values[11].strip()
        if (
            not 1 <= level <= 5 or page != 1
            or min(block, paragraph, line, word, left, top, w, h) < 0
            or left + w > width or top + h > height
            or not math.isfinite(confidence) or not -1 <= confidence <= 100
            or "\t" in text
        ):
            raise TesseractError("Tesseract word geometry is outside the source image")
        if level == 1:
            if page_seen or (left, top, w, h) != (0, 0, width, height):
                raise TesseractError("Tesseract page dimensions disagree with the source image")
            page_seen = True
        if level != 5 or not text:
            continue
        if not page_seen or min(block, paragraph, line, word, w, h) <= 0:
            raise TesseractError("Invalid Tesseract word evidence")
        key = (block, paragraph, line)
        if key in groups and key != previous:
            raise TesseractError("Tesseract line order is ambiguous")
        groups.setdefault(key, []).append((text, left, top, w, h))
        previous = key
    if not page_seen:
        raise TesseractError("Tesseract output has no source page")
    markdown: list[str] = []
    lines = []
    previous_paragraph = None
    for key, words in groups.items():
        text = _literal_markdown(" ".join(word[0] for word in words).encode("utf-8"))
        left, top = min(word[1] for word in words), min(word[2] for word in words)
        right = max(word[1] + word[3] for word in words)
        bottom = max(word[2] + word[4] for word in words)
        line: dict[str, Any] = {
            "text": text, "left": left, "top": top, "width": right - left, "height": bottom - top,
        }
        if len(text.split()) == len(words):
            line["words"] = [[word[1], word[3]] for word in words]
        lines.append(line)
        if markdown and key[:2] != previous_paragraph:
            markdown.append("")
        markdown.append(text)
        previous_paragraph = key[:2]
    result = TesseractResult(
        "\n".join(markdown),
        {"schema": "mdwb.ocr-layout.v1", "width": width, "height": height, "lines": lines},
    )
    validate_layout(result.layout, result.markdown)
    return result


def validate_language(language: str) -> str:
    """Allow installed language IDs, including ordered combinations like eng+deu."""
    if not isinstance(language, str) or len(language) > 263:
        raise TesseractError("Invalid Tesseract language selection")
    names = language.split("+")
    if (
        len(names) > 8
        or len(set(names)) != len(names)
        or any(
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", name) or name.casefold() == "osd"
            for name in names
        )
    ):
        raise TesseractError("Invalid Tesseract language selection")
    return language


def _resolve(executable: str, timeout_seconds: float) -> str:
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise TesseractError("Tesseract timeout must be finite and positive")
    try:
        binary = shutil.which(executable)
    except (OSError, ValueError, TypeError):
        binary = None
    if not binary:
        raise TesseractError("Tesseract executable unavailable")
    return os.path.abspath(binary)


async def _read(pipe: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while block := await pipe.read(65536):
        if len(data) + len(block) > limit:
            raise TesseractError("Tesseract output exceeded its byte limit")
        data.extend(block)
    return bytes(data)


async def _feed(pipe: asyncio.StreamWriter, data: bytes) -> None:
    try:
        # Early exit (for example a missing language) may close the pipe.
        with suppress(BrokenPipeError, ConnectionResetError):
            for start in range(0, len(data), 65536):
                pipe.write(data[start : start + 65536])
                await pipe.drain()
    finally:
        pipe.close()


async def _stop(
    spawning: asyncio.Task[asyncio.subprocess.Process],
    tasks: list[asyncio.Task[bytes] | asyncio.Task[None]],
) -> None:
    # A cancelled create_subprocess_exec can leave an unowned process. Always
    # join the shielded spawn and reap before releasing the capacity lease.
    try:
        proc = await spawning
    except (OSError, ValueError):
        return
    with suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    if proc.stdin:
        proc.stdin.close()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    # An output limit or cancellation can leave a paused pipe transport.
    # Drain after terminating the group so proc.wait() cannot hang on it.
    for stream in (proc.stdout, proc.stderr):
        if stream:
            while await stream.read(65536):
                pass
    await proc.wait()


async def _command(
    binary: str, args: tuple[str, ...], inherited_fds: tuple[int, ...], data: bytes = b""
) -> bytes:
    spawning = asyncio.create_task(
        asyncio.create_subprocess_exec(
            binary,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"LC_ALL": "C", "OMP_THREAD_LIMIT": "1"},
            pass_fds=inherited_fds,
            start_new_session=os.name == "posix",
        )
    )
    tasks: list[asyncio.Task[bytes] | asyncio.Task[None]] = []
    try:
        proc = await asyncio.shield(spawning)
        assert proc.stdin and proc.stdout and proc.stderr
        limit = _MAX_TEXT_BYTES if data else _MAX_DIAGNOSTIC_BYTES
        tasks = [
            asyncio.create_task(_read(proc.stdout, limit)),
            asyncio.create_task(_read(proc.stderr, _MAX_DIAGNOSTIC_BYTES)),
            asyncio.create_task(_feed(proc.stdin, data)),
        ]
        output, diagnostics, _ = await asyncio.gather(*tasks)
        status = await proc.wait()
    except BaseException:
        cleanup = asyncio.create_task(_stop(spawning, tasks))
        while not cleanup.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(cleanup)
        cleanup.result()
        raise
    assert output is not None and diagnostics is not None
    # Tesseract can exit successfully with just one of multiple requested packs.
    if b"Failed loading language" in diagnostics or b"Error opening data file" in diagnostics:
        raise TesseractError("Tesseract could not load all requested languages")
    if status:
        raise TesseractError(f"Tesseract exited with code {status}")
    return output


def _tessdata(binary: str, languages: set[str]) -> Path:
    """Find the folder whose languages Tesseract 4 listed; only version 5 prints its name."""
    share = Path(binary).resolve().parent.parent / "share"
    # Upstream, Ubuntu 22.04 and Debian 11, Enterprise Linux 9.
    folders = ("tessdata", "tesseract-ocr/4.00/tessdata", "tesseract/tessdata")
    top_level = {name for name in languages if "/" not in name}
    matches = [
        folder for folder in (share / name for name in folders)
        if {path.stem for path in folder.glob("*.traineddata")} == top_level
    ]
    if len(matches) != 1:
        raise TesseractError("The language folder of this Tesseract could not be found")
    return matches[0]


def _identity(
    binary: str, version: str, language: str, listing: bytes, stopped: threading.Event
) -> str:
    """Bind local checkpoints to installed files, preserving language priority."""
    rows = listing.decode("utf-8").splitlines()
    header = rows[0] if rows else ""
    match = re.fullmatch(r'List of available languages(?: in "([^"]+)")? \((\d+)\):', header)
    if not match or int(match[2]) != len(rows) - 1:
        raise TesseractError("Unrecognized Tesseract language inventory")
    names = language.split("+")
    if not set(names).issubset(rows[1:]):
        raise TesseractError("Requested Tesseract language is not installed")
    root = Path(match[1]) if match[1] else _tessdata(binary, set(rows[1:]))
    if not root.is_absolute():
        raise TesseractError("Unrecognized Tesseract language inventory")
    digest = hashlib.sha256(f"mdwb.tesseract.v2\0{version}\0{language}\0".encode())
    for path in [Path(binary), *(root / f"{name}.traineddata" for name in names)]:
        if not path.is_file():
            raise TesseractError("Tesseract installation is incomplete")
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= _MAX_MODEL_BYTES:
                raise TesseractError("Invalid Tesseract installation file")
            file_hash = hashlib.sha256()
            while not stopped.is_set() and (block := source.read(1024 * 1024)):
                file_hash.update(block)
            after = os.fstat(source.fileno())
            if source.tell() != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
                raise TesseractError("Tesseract installation changed during verification")
            digest.update(file_hash.digest())
    return digest.hexdigest()


async def probe_identity(
    *,
    executable: str,
    language: str,
    timeout_seconds: float = 5,
    inherited_fds: tuple[int, ...] = (),
) -> tuple[str, str]:
    """Verify the configured engine and installed packs without returning local paths."""
    validate_language(language)
    binary = _resolve(executable, timeout_seconds)
    stopped = threading.Event()
    try:
        async with asyncio.timeout(timeout_seconds):
            output = await _command(binary, ("--version",), inherited_fds)
            match = re.fullmatch(
                rb"tesseract (\d{1,3}\.\d{1,3}\.\d{1,3}[\w.+-]{0,48})",
                output.partition(b"\n")[0].strip(),
            )
            if not match:
                raise TesseractError("Unrecognized Tesseract version")
            version = match[1].decode("ascii")
            listing = await _command(binary, ("--list-langs",), inherited_fds)
            identity = await asyncio.to_thread(
                _identity, binary, version, language, listing, stopped
            )
            return version, identity
    except TimeoutError:
        raise TesseractError("Tesseract probe timed out") from None
    except (OSError, ValueError):
        raise TesseractError("Tesseract installation could not be verified") from None
    finally:
        stopped.set()


async def probe_version(
    *,
    executable: str,
    language: str,
    timeout_seconds: float = 5,
    inherited_fds: tuple[int, ...] = (),
) -> str:
    version, _ = await probe_identity(
        executable=executable,
        language=language,
        timeout_seconds=timeout_seconds,
        inherited_fds=inherited_fds,
    )
    return version


def escape_line_starts(text: str) -> str:
    """Keep signs and numbers at the start of a line from becoming headings or lists."""
    text = re.sub(r"^(#{1,6}|[-+=])(?=\s|$|[-=])", r"\\\1", text, flags=re.M)
    return re.sub(r"^(\d{1,9})([.)])(?=\s|$)", r"\1\\\2", text, flags=re.M)


def recognized_text(markdown: str) -> str:
    """Undo ``_literal_markdown``, for text that goes into a code block."""
    text = re.sub(r"&(amp|lt|gt|#46|#58|#64);", lambda match: _LITERAL_ENTITIES[match[1]], markdown)
    return re.sub(r"\\(.)", r"\1", text)


_LITERAL_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "#46": ".", "#58": ":", "#64": "@"}


def _literal_markdown(output: bytes) -> str:
    """Keep text paragraphs without inventing source markers, links or headings."""
    text = output.decode("utf-8")
    if "\x00" in text:
        raise TesseractError("Invalid Tesseract text")
    text = "\n".join(line.strip() for line in text.splitlines()).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"&(?=[a-zA-Z0-9#]+;)", "&amp;", text)
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    text = escape_line_starts(re.sub(r"([\\\[\]*_~|`])", r"\\\1", text))
    text = text.replace("$$", r"\$\$")
    # GFM also turns bare URLs and addresses into links.
    text = re.sub(r"(?i)\b(https?|ftp)://", r"\1&#58;//", text)
    text = re.sub(r"(?i)\b(www)\.", r"\1&#46;", text)
    return text.replace("@", "&#64;")


def _legible(png: bytes) -> bytes:
    """Return a gray copy where Tesseract would overlook colored text.

    It separates ink from paper in each color channel, and ignores a channel in which the
    dark part covers between a quarter and three quarters of the picture. Beside a large
    photo only one channel is left, and in the blue one a blue link is as bright as paper.
    """
    vips = _require_pyvips()
    try:
        image = vips.Image.new_from_buffer(png, "", access="sequential")
        if image.format != "uchar" or image.bands < 3:
            return png
        counts = image[:3].hist_find().numpy().reshape(256, 3).astype(float)
        below = np.cumsum(counts, axis=0) / counts.sum(axis=0)
        mean = np.cumsum(counts * np.arange(256)[:, None], axis=0) / counts.sum(axis=0)
        inside = np.where((below > 0) & (below < 1), below * (1 - below), np.inf)
        best = np.argmax((mean[-1] * below - mean) ** 2 / inside, axis=0)
        dark = below[best, np.arange(3)]
        if not np.any((dark >= 0.25) & (dark <= 0.75)):
            return png
        gray = vips.Image.new_from_buffer(png, "", access="sequential")[:3].colourspace("b-w")
        return gray.pngsave_buffer(compression=1)
    except vips.Error:
        return png  # Tesseract says what is wrong with it.


@overload
async def recognize_tile(
    png: bytes, *, executable: str, language: str, timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (), include_layout: Literal[False] = False,
) -> str: ...


@overload
async def recognize_tile(
    png: bytes, *, executable: str, language: str, timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (), include_layout: Literal[True],
) -> TesseractResult: ...


async def recognize_tile(
    png: bytes,
    *,
    executable: str,
    language: str,
    timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (),
    include_layout: bool = False,
) -> str | TesseractResult:
    """Read a single bounded tile through stdin. Blank pages legitimately yield no text."""
    validate_language(language)
    # Tesseract accepts text lists of local filenames as well as image bytes.
    if (
        not isinstance(png, bytes)
        or not 24 <= len(png) <= 128 * 1024 * 1024
        or not png.startswith(_PNG_PREFIX)
    ):
        raise TesseractError("Tesseract requires a PNG tile")
    width, height = struct.unpack_from("!II", png, 16)
    if not 1 <= min(width, height) <= max(width, height) <= 4096:
        raise TesseractError("Tesseract tile dimensions exceed the supported range")
    binary = _resolve(executable, timeout_seconds)
    try:
        async with asyncio.timeout(timeout_seconds):
            args = ("stdin", "stdout", "-l", language, "--dpi", "150")
            if include_layout:
                args += ("tsv",)
            output = await _command(binary, args, inherited_fds, await asyncio.to_thread(_legible, png))
            if include_layout:
                return await asyncio.to_thread(_parse_tsv, output, width, height)
            return await asyncio.to_thread(_literal_markdown, output)
    except TimeoutError:
        raise TesseractError("Tesseract recognition timed out") from None
    except (OSError, ValueError):
        raise TesseractError("Tesseract recognition failed") from None
