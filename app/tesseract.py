"""Local CPU transcription of one PNG per Tesseract subprocess."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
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
# Getting a tile ready takes up to 300 MB for a few tenths of a second, reading it 110 MB for some seconds.
_GET_READY = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mdwb-tile")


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
        if not isinstance(line, dict) or set(line) - {"words"} != {
            "text",
            "left",
            "top",
            "width",
            "height",
        }:
            raise invalid
        if (
            not isinstance(line["text"], str)
            or not line["text"].strip()
            or any(char in line["text"] for char in "\r\n\t\x00")
            or any(type(line[key]) is not int for key in ("left", "top", "width", "height"))
            or min(line["left"], line["top"]) < 0
            or min(line["width"], line["height"]) <= 0
            or line["left"] + line["width"] > layout["width"]
            or line["top"] + line["height"] > layout["height"]
        ):
            raise invalid
        words = line.get("words")
        if words is not None and (
            not isinstance(words, list)
            or len(words) != len(line["text"].split())
            # Its left end, its width and how sure Tesseract was, which older captures don't have.
            or any(
                not isinstance(word, list)
                or len(word) not in (2, 3)
                or any(type(value) is not int for value in word)
                or word[0] < line["left"]
                or word[1] <= 0
                or word[0] + word[1] > line["left"] + line["width"]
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
    groups: dict[tuple[int, int, int], list[tuple[str, int, int, int, int, int]]] = {}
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
            not 1 <= level <= 5
            or page != 1
            or min(block, paragraph, line, word, left, top, w, h) < 0
            or left + w > width
            or top + h > height
            or not math.isfinite(confidence)
            or not -1 <= confidence <= 100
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
        groups.setdefault(key, []).append((text, left, top, w, h, math.floor(confidence)))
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
            "text": text,
            "left": left,
            "top": top,
            "width": right - left,
            "height": bottom - top,
        }
        if len(text.split()) == len(words):
            line["words"] = [[word[1], word[3], word[5]] for word in words]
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
        folder
        for folder in (share / name for name in folders)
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
    digest = hashlib.sha256(f"mdwb.tesseract.v4\0{version}\0{language}\0".encode())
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


# How dark something is drawn on white that differs this much from the dark color behind it.
_INK = np.clip(255 - 1.2 * np.arange(256), 0, 255).astype(np.uint8)


def _dark_areas(image: Any) -> list[tuple[_Box, np.ndarray]]:
    """Find plain dark areas, such as boxes with code, and the color behind each row of pixels."""
    cell = 16
    if min(image.width, image.height) < 10 * cell:
        return []
    dark = (image < 110).bandand()
    cells = dark.shrink(cell, cell) > 127
    if not cells.max():
        return []
    dark, cells, regions = dark.numpy() > 0, cells.numpy() > 0, cells.labelregions().numpy()
    pixels = image.numpy()
    areas: list[tuple[_Box, np.ndarray]] = []
    for number in np.unique(regions[cells]).tolist():
        y, x = np.nonzero(regions == number)
        rows, columns = int(y.max() - y.min()) + 1, int(x.max() - x.min()) + 1
        if rows < 3 or columns < 10 or len(y) < 0.7 * rows * columns:
            continue
        top, left = max(0, int(y.min()) - 1) * cell, max(0, int(x.min()) - 1) * cell
        area = dark[top : (int(y.max()) + 2) * cell, left : (int(x.max()) + 2) * cell]
        lines = np.flatnonzero(area.mean(axis=1) > 0.5)
        if not lines.size:
            continue
        area = area[lines[0] : lines[-1] + 1]
        sides = np.flatnonzero(area.mean(axis=0) > 0.5)
        if not sides.size:
            continue
        box = (
            left + int(sides[0]),
            top + int(lines[0]),
            left + int(sides[-1]) + 1,
            top + int(lines[-1]) + 1,
        )
        # Every row has its own color, as a menu or a marked line of code can differ from what is
        # around it. The rows beside it decide where the strokes of letters fill most of a row.
        sample = pixels[box[1] : box[3], box[0] : box[2] : 8]
        ground = np.pad(np.median(sample, axis=1), ((7, 7), (0, 0)), mode="edge")
        ground = np.median(np.lib.stride_tricks.sliding_window_view(ground, 15, axis=0), axis=2)
        ground = ground.astype(np.uint8)[:, None]
        # A photo has many colors.
        if (np.abs(sample.astype(np.int16) - ground).max(axis=2) < 10).mean() >= 0.5:
            areas.append((box, ground))
    return areas


def _dotted_lines(image: Any) -> tuple[np.ndarray, np.ndarray]:
    """Find dotted and dashed lines, such as those below links, and the brightness of the paper.

    They are rows of short, thin strokes at equal distances. Most of them touch nothing else,
    unlike the bars of a "++". A row of hyphens or dots that is text has wider gaps, or no
    letters just above it.
    """
    gray = image.colourspace("b-w")
    paper = gray.rank(25, 1, 24)  # the brightest pixel nearby in the row
    ink = (paper - gray > 40).copy_memory()
    letters = ink.rank(1, 7, 0).rank(1, 7, 6).numpy() > 0  # strokes at least seven pixels high
    lines = np.zeros_like(letters)
    dark = np.flatnonzero(ink.numpy())
    if not dark.size:
        return lines, paper.numpy()
    rows, shape = dark // image.width, ink.labelregions().numpy().ravel()[dark]
    height = np.zeros(int(shape.max()) + 1, dtype=np.int64)
    height[shape] = rows  # the pixels are in order, so that the lowest one stays
    height[shape[::-1]] -= rows[::-1]
    alone = np.zeros_like(letters)
    alone.ravel()[dark] = ((height >= 1) & (height <= 5))[shape]
    thin = np.pad((ink.numpy() > 0) & ~letters, ((0, 0), (1, 1)))
    starts, ends = np.flatnonzero(np.diff(thin.ravel())).reshape(-1, 2).T
    alone = np.pad(alone, ((0, 0), (1, 1))).ravel()[starts + 1]
    widths, steps = ends - starts, np.diff(starts)
    alike = (
        (steps >= 3)
        & (steps <= 13)
        & (np.maximum(widths[1:], widths[:-1]) <= 9)
        & (np.abs(np.diff(widths)) <= 2)
    )
    even = alike[1:] & alike[:-1] & (np.abs(np.diff(steps)) <= 1)
    last = (-1, 0)
    for first, stop in (
        np.flatnonzero(np.diff(even, prepend=False, append=False)).reshape(-1, 2).tolist()
    ):
        row, left = divmod(int(starts[first]), thin.shape[1])
        right = left + int(ends[stop + 1] - starts[first])
        if stop - first < 2 or right - left < 28 or letters[row, left:right].mean() > 0.2:
            continue
        if alone[first : stop + 2].mean() < 0.7:
            continue
        above = letters[max(0, row - 18) : row, left:right].any(axis=0).mean()
        below = letters[row + 1 : row + 8, left:right].any(axis=0).mean()
        tiny = (
            right - left >= 40
            and widths[first : stop + 2].max() <= 3
            and steps[first : stop + 1].max() <= 6
        )
        if below > 0.2 or not tiny and above < 0.1:
            continue
        # The end of a "p" or "g" can interrupt it.
        begin = last[1] if last[0] == row and left - last[1] <= 40 else max(0, left - 2)
        lines[row, begin : right + 2] = True
        last = (row, right)
    return lines & ~letters, paper.numpy()


def _legible(png: bytes) -> bytes:
    """Return a copy without what Tesseract would stumble over, or the picture itself.

    It separates ink from paper by one brightness per color channel for the whole picture.
    Beside white paper, red words on a dark box are as dark as the box, so dark areas are
    drawn as dark text on white. It also ignores a channel in which the dark part covers
    between a quarter and three quarters of the picture. Beside a large photo only one
    channel is left, and in the blue one a blue link is as bright as paper. And it skips
    whole paragraphs that have a dotted line in them, so these lines are painted over.
    """
    vips = _require_pyvips()
    try:
        image = vips.Image.new_from_buffer(png, "")
        if image.format != "uchar" or image.bands < 3:
            return png
        image = image[:3].copy_memory()
        areas = _dark_areas(image)
        if areas:
            pixels = image.numpy().copy()
            for (left, top, right, bottom), ground in areas:
                area = pixels[top:bottom, left:right]
                away = np.maximum(area, ground) - np.minimum(area, ground)
                away = np.maximum(np.maximum(away[..., 0], away[..., 1]), away[..., 2])
                area[:] = _INK[away][..., None]
            image = vips.Image.new_from_array(pixels)
        lines, paper = _dotted_lines(image)
        if lines.any():
            pixels = image.numpy().copy()
            pixels[lines] = paper[lines][:, None]
            image = vips.Image.new_from_array(pixels)
        counts = image.hist_find().numpy().reshape(256, 3).astype(float)
        below = np.cumsum(counts, axis=0) / counts.sum(axis=0)
        mean = np.cumsum(counts * np.arange(256)[:, None], axis=0) / counts.sum(axis=0)
        inside = np.where((below > 0) & (below < 1), below * (1 - below), np.inf)
        best = np.argmax((mean[-1] * below - mean) ** 2 / inside, axis=0)
        dark = below[best, np.arange(3)]
        if np.any((dark >= 0.25) & (dark <= 0.75)):
            image = image.colourspace("b-w")
        elif not areas and not lines.any():
            return png
        return image.pngsave_buffer(compression=1)
    except vips.Error:
        return png  # Tesseract says what is wrong with it.


# Lines of code without any word. A lone "[]" or "()" is rather an empty box or circle.
_BRACKETS = re.compile(r"[\])}]+(?:\(\)\)*)?[;,]?|[\[({]")
_Box = tuple[int, int, int, int]  # left, top, right, bottom


@dataclass(slots=True)
class _Sign:
    """A line with one short sign, which Tesseract takes for dirt or misreads without any context."""

    box: _Box
    line: int  # the recognized line it follows, or that is this sign
    missed: bool
    place: _Box = (0, 0, 0, 0)  # in the picture that shows it behind some text


def _runs(ink: np.ndarray, axis: int) -> list[tuple[int, int]]:
    """Where the columns (axis 0) or rows (axis 1) with ink begin and end."""
    edges = np.flatnonzero(
        np.diff(ink.any(axis=axis).astype(np.int8), prepend=0, append=0)
    ).tolist()
    return list(zip(edges[::2], edges[1::2], strict=True))


def _marks(area: np.ndarray, height: float) -> list[_Box]:
    """The boxes of what is drawn on an area of one color, without the lines of frames."""
    ink = np.abs(area.astype(np.int16) - int(np.median(area))) > 60
    for lines, longest in ((ink, 4 * height), (ink.T, 1.6 * height)):
        for number in np.flatnonzero(np.count_nonzero(lines, axis=1) > longest).tolist():
            for start, stop in _runs(lines[number : number + 1], 0):
                if stop - start > longest:
                    lines[number, start:stop] = False
    return [
        (left, top, right, bottom)
        for left, right in _runs(ink, 0)
        for top, bottom in _runs(ink[:, left:right], 1)
    ]


def _lone_signs(gray: np.ndarray, lines: list[dict[str, Any]]) -> list[_Sign]:
    """Find short signs that stand alone below a recognized line, and lines read as one."""
    height = float(np.median([line["height"] for line in lines]))
    boxes: list[_Box] = [
        (line["left"], line["top"], line["left"] + line["width"], line["top"] + line["height"])
        for line in lines
    ]
    signs = [
        _Sign(box, number, missed=False)
        for number, (line, box) in enumerate(zip(lines, boxes, strict=True))
        if line["width"] <= 3.5 * height
        and len(text := recognized_text(line["text"])) <= 3
        and not _BRACKETS.fullmatch(text)
    ]
    for left, above, right, bottom in boxes:  # grows by the signs found
        start, stop = (
            max(0, int(left - 8 * height)),
            min(gray.shape[1], int(max(right, left + 8 * height))),
        )
        top, end = bottom + 2, int(min(gray.shape[0], bottom + 3.2 * height))
        if end - top < 0.8 * height or bottom - above > 3 * height:
            continue
        # What has been read already is painted over.
        area = gray[top:end, start:stop].copy()
        paper = np.median(area)
        for box in boxes:
            if box[1] < end and box[3] > top and box[0] < stop and box[2] > start:
                area[
                    max(0, box[1] - 2 - top) : box[3] + 2 - top,
                    max(0, box[0] - 2 - start) : box[2] + 2 - start,
                ] = paper
        marks = _marks(area, height)
        for mark in marks:
            if (
                mark[1] == 0
                or mark[3] == end - top
                or mark[2] - mark[0] > 0.9 * height
                or not 0.6 * height <= mark[3] - mark[1] <= 1.5 * height
            ):
                continue
            row = [
                other
                for other in marks
                if other[1] < mark[3]
                and other[3] > mark[1]
                and other[0] < mark[2] + 4 * height
                and other[2] > mark[0] - 4 * height
            ]
            found = (
                start + min(other[0] for other in row),
                top + min(other[1] for other in row),
                start + max(other[2] for other in row),
                top + max(other[3] for other in row),
            )
            if (
                found[2] - found[0] > 3.5 * height
                or found[3] - found[1] > 2 * height
                or found[3] >= gray.shape[0] - 2
                # It isn't alone in its line, or is known already.
                or any(
                    box[1] < found[3] - 2
                    and box[3] > found[1] + 2
                    and box[0] < found[2] + 4 * height
                    and box[2] > found[0] - 4 * height
                    for box in boxes
                )
            ):
                continue
            boxes.append(found)
            before = max(
                (
                    (box[3], -number)
                    for number, box in enumerate(boxes[: len(lines)])
                    if box[3] <= found[1] + 2
                    and box[0] < found[2] + 8 * height
                    and box[2] > found[0] - 8 * height
                ),
                default=None,
            )
            if before:
                signs.append(_Sign(found, -before[1], missed=True))
    return signs


def _in_context(png: bytes, lines: list[dict[str, Any]]) -> tuple[bytes, list[_Sign]] | None:
    """Draw each lone sign behind the end of a line above it, as Tesseract reads it there."""
    if not lines:
        return None
    vips = _require_pyvips()
    try:
        image = vips.Image.new_from_buffer(png, "")
        if image.format != "uchar":
            return None
        gray = (image[:3].colourspace("b-w") if image.bands >= 3 else image[0]).numpy()
    except vips.Error:
        return None
    height = float(np.median([line["height"] for line in lines]))
    edge, space = int(0.35 * height) + 1, int(0.8 * height) + 1

    def cut(left: int, right: int, middle: float, size: int) -> np.ndarray:
        """Take a piece out of the picture as black ink on white paper."""
        top = max(0, int(middle - size / 2))
        area = gray[top : top + size, left:right]
        ink = np.abs(area.astype(np.int16) - int(np.median(area)))
        paper = np.full((size, right - left), 255, np.uint8)
        paper[: area.shape[0]] = 255 - ink * 255 // max(1, int(ink.max()))
        return paper

    signs: list[_Sign] = []
    rows: list[np.ndarray] = []
    top = edge
    for sign in _lone_signs(gray, lines):
        left, upper, right, lower = sign.box
        above = max(
            (
                line
                for line in lines
                if len(line["text"]) >= 4
                and upper - 5 * height < line["top"]
                and line["top"] + line["height"] <= upper + 3
                and line["left"] < right + 9 * height
                and line["left"] + line["width"] > left - 9 * height
            ),
            key=lambda line: line["top"],
            default=None,
        )
        size = lower - upper + 2 * edge
        if above is None or top + size + edge > 4096:
            continue
        end = above["left"] + above["width"]
        words = [
            word[0] for word in above.get("words", []) if word[0] + word[1] > end - 14 * height
        ]
        begin = max(0, min(words, default=max(above["left"], int(end - 14 * height))) - 2)
        text = cut(begin, min(gray.shape[1], end + 2), above["top"] + above["height"] / 2, size)
        row = np.concatenate(
            [
                text,
                np.full((size, space), 255, np.uint8),
                cut(left, right, (upper + lower) / 2, size),
            ],
            axis=1,
        )
        sign.place = (edge + text.shape[1] + space, top, edge + row.shape[1], top + size)
        signs.append(sign)
        rows.append(row)
        top += size + edge
    width = max((row.shape[1] for row in rows), default=0) + 2 * edge
    if not rows or width > 4096:
        return None
    sheet = np.full((top, width), 255, np.uint8)
    for row, sign in zip(rows, signs, strict=True):
        sheet[sign.place[1] : sign.place[3], edge : edge + row.shape[1]] = row
    return vips.Image.new_from_array(sheet).copy(interpretation="b-w").pngsave_buffer(
        compression=1
    ), signs


def _add_brackets(
    result: TesseractResult, output: bytes, sheet: bytes, signs: list[_Sign]
) -> TesseractResult:
    """Put the signs that turned out to be brackets into the text, at their place."""
    read = _parse_tsv(output, *struct.unpack_from("!II", sheet, 16)).layout["lines"]
    lines = result.layout["lines"]
    changed: dict[int, dict[str, Any]] = {}
    added: dict[int, list[dict[str, Any]]] = {}
    for sign in signs:
        left, top, right, bottom = sign.place
        words = [
            (start, word)
            for line in read
            if "words" in line and top <= line["top"] + line["height"] / 2 <= bottom
            for word, (start, size, *_) in zip(
                recognized_text(line["text"]).split(), line["words"], strict=False
            )
            if start < right and start + size > left
        ]
        text = "".join(word for _, word in words)
        # A word that begins further left also holds the end of the text before the sign.
        if not _BRACKETS.fullmatch(text) or min(words)[0] < left - 4:
            continue
        left, top, right, bottom = sign.box
        entry: dict[str, Any] = {
            "text": _literal_markdown(text.encode()),
            "left": left,
            "top": top,
            "width": right - left,
            "height": bottom - top,
            "words": [[left, right - left]],
        }
        if sign.missed:
            added.setdefault(sign.line, []).append(entry)
        else:
            changed[sign.line] = entry
    if not changed and not added:
        return result
    markdown: list[str] = []
    complete: list[dict[str, Any]] = []
    numbers = iter(range(len(lines)))
    for row in result.markdown.split("\n"):
        if not row:  # between two paragraphs
            markdown.append(row)
            continue
        number = next(numbers)
        entries = [
            changed.get(number, lines[number]),
            *sorted(added.get(number, []), key=lambda entry: entry["top"]),
        ]
        complete += entries
        markdown += [entry["text"] for entry in entries]
    result = TesseractResult("\n".join(markdown), {**result.layout, "lines": complete})
    validate_layout(result.layout, result.markdown)
    return result


@overload
async def recognize_tile(
    png: bytes,
    *,
    executable: str,
    language: str,
    timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (),
    include_layout: Literal[False] = False,
) -> str: ...


@overload
async def recognize_tile(
    png: bytes,
    *,
    executable: str,
    language: str,
    timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (),
    include_layout: Literal[True],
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
    binary, loop = _resolve(executable, timeout_seconds), asyncio.get_running_loop()
    try:
        async with asyncio.timeout(timeout_seconds):
            args = ("stdin", "stdout", "-l", language, "--dpi", "150")
            if include_layout:
                args += ("tsv",)
            png = await loop.run_in_executor(_GET_READY, _legible, png)
            output = await _command(binary, args, inherited_fds, png)
            if include_layout:
                result = await asyncio.to_thread(_parse_tsv, output, width, height)
                if again := await loop.run_in_executor(
                    _GET_READY, _in_context, png, result.layout["lines"]
                ):
                    output = await _command(
                        binary, (*args[:-1], "--psm", "6", "tsv"), inherited_fds, again[0]
                    )
                    result = await asyncio.to_thread(_add_brackets, result, output, *again)
                return result
            return await asyncio.to_thread(_literal_markdown, output)
    except TimeoutError:
        raise TesseractError("Tesseract recognition timed out") from None
    except (OSError, ValueError):
        raise TesseractError("Tesseract recognition failed") from None
