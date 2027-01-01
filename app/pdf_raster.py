"""Convert a bounded PDF to one OCR tile per page in a disposable PDFium process."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import signal
import struct
import sys
import unicodedata
from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, NamedTuple

from app.tiler import TileSlice, _PNG_ENCODE_ARGS, _require_pyvips, validate_tiles

MAX_PDF_BYTES = 32 * 1024 * 1024
MAX_PDF_PAGES = 100
MAX_PDF_PNG_BYTES = 128 * 1024 * 1024
MAX_PDF_LONG_SIDE = 4096
MAX_PDF_URI_BYTES = 4096
MAX_PDF_LINK_BYTES = 256 * 1024
MAX_PDF_LINKS = 1024
_MAX_ANNOTATIONS_PER_PAGE = 4096
_MAX_PAGE_LETTERS = 50_000
_MAX_TEXT_BYTES = 16 * 1024 * 1024
_MAX_BOOKMARKS = 4000
_TEXT_PAGES = 20  # enough to tell the languages of a document
_TEXT_LETTERS = 2000  # of each of these pages
_TIMEOUT_SECONDS = 90  # without another page, so that a long document may take longer
_ENCODERS = 4  # Compressing the picture takes most of the time of a page.

# stdout is a page count and the document's language, followed by (width, height, PNG length, sha256,
# link count, text length), the PNG itself, that page's length-prefixed UTF-8 URI actions and the
# lines of its text as JSON. Errors use exit codes only. Never forward parser diagnostics.
_COUNT = struct.Struct("!I16s")
_PAGE = struct.Struct("!III32sII")
_URI_SIZE = struct.Struct("!H")
_ERRORS = {
    2: "Invalid or damaged PDF",
    3: "Encrypted PDFs are unsupported",
    4: f"PDF exceeds the {MAX_PDF_PAGES} page limit",
    5: "PDF page has invalid or excessive dimensions",
    6: "Rendered PDF exceeds the PNG byte limit",
    7: "PDF renderer is unavailable",
}


class PdfRasterError(ValueError):
    """Safe, document-independent failure message for PDF capture."""


class PdfLine(NamedTuple):
    """A line of a page's own text and where it is in the page's picture."""

    left: int
    top: int
    right: int
    bottom: int
    text: str
    size: float  # of the font of most of its letters, in pixels, 0 if unknown
    bold: bool
    drawn: bool  # False for what nobody sees, such as the text another program read in a scan
    heading: int = 0  # the level of the bookmark for it, 1 is the highest, 0 if it has none
    continued: bool = False  # goes on with the heading of the line before it
    sideways: bool = False  # as the labels of many figures, where OCR reads only signs


@dataclass
class PdfText:
    """What a PDF says about itself: a language such as "de-DE", and the lines of each page.

    The language is often wrong and the text can be gibberish, so neither stands in for reading the page.
    """

    language: str = ""
    pages: list[list[PdfLine]] = field(default_factory=list)

    def sample(self) -> str:
        """Enough of the text to tell its languages."""
        every = math.ceil(len(self.pages) / _TEXT_PAGES) or 1
        return "\n".join(
            "\n".join(line.text for line in page)[:_TEXT_LETTERS] for page in self.pages[::every]
        )

    def visible(self) -> float:
        """The share of the letters that are drawn, 0 if there are none."""
        lines = [line for page in self.pages for line in page]
        drawn = sum(len(line.text) for line in lines if line.drawn)
        return drawn / (sum(len(line.text) for line in lines) or 1)


def _limit_worker() -> None:
    if os.name == "posix":
        import resource

        for kind, cap in (
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_AS, 1536 * 1024 * 1024),
            (resource.RLIMIT_CPU, 600),  # 100 dense pages need 60 s on a fast server.
        ):
            _, hard = resource.getrlimit(kind)
            limit = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
            resource.setrlimit(kind, (limit, limit))


def _page_links(document, page, count: int, budget: int) -> list[bytes]:
    """Read visible Link annotations in document order. Never invoke an action."""
    import ctypes

    import pypdfium2.raw as raw

    hidden = raw.FPDF_ANNOT_FLAG_HIDDEN | raw.FPDF_ANNOT_FLAG_INVISIBLE | raw.FPDF_ANNOT_FLAG_NOVIEW
    left, bottom, right, top = page.get_bbox()
    buf = ctypes.create_string_buffer(MAX_PDF_URI_BYTES + 1)
    result = []
    for index in range(min(raw.FPDFPage_GetAnnotCount(page), _MAX_ANNOTATIONS_PER_PAGE)):
        if len(result) >= count or budget <= _URI_SIZE.size:
            break
        annot = raw.FPDFPage_GetAnnot(page, index)
        if not annot:
            continue
        try:
            if raw.FPDFAnnot_GetSubtype(annot) != raw.FPDF_ANNOT_LINK:
                continue
            # Optional-content visibility depends on layer state. Skip uncertain links.
            if raw.FPDFAnnot_GetFlags(annot) & hidden or raw.FPDFAnnot_HasKey(annot, b"OC"):
                continue
            rect = raw.FS_RECTF()
            if not raw.FPDFAnnot_GetRect(annot, rect) or not (
                max(rect.left, left) < min(rect.right, right)
                and max(rect.bottom, bottom) < min(rect.top, top)
            ):
                continue
            link = raw.FPDFAnnot_GetLink(annot)
            action = raw.FPDFLink_GetAction(link) if link else None
            if not action or raw.FPDFAction_GetType(action) != raw.PDFACTION_URI:
                continue
            size = raw.FPDFAction_GetURIPath(document, action, buf, len(buf))
            if not 1 < size <= len(buf) or size - 1 + _URI_SIZE.size > budget:
                continue
            href = buf.raw[: size - 1]  # The reported length includes a terminating NUL.
            if any(byte < 32 or byte == 127 for byte in href):
                continue
            try:
                href.decode("utf-8")
            except UnicodeDecodeError:
                continue
            frame = _URI_SIZE.pack(len(href)) + href
            result.append(frame)
            budget -= len(frame)
        finally:
            raw.FPDFPage_CloseAnnot(annot)
    return result


def _language(document) -> bytes:
    """The language the document says it is in."""
    import ctypes

    import pypdfium2.raw as raw

    size = raw.FPDFCatalog_GetLanguage(document, None, 0)
    if not 2 < size <= 2 * 16:
        return b""
    buffer = ctypes.create_string_buffer(size)
    raw.FPDFCatalog_GetLanguage(document, ctypes.cast(buffer, ctypes.POINTER(raw.FPDF_WCHAR)), size)
    return buffer.raw[: size - 2].decode("utf-16-le", "ignore").encode("ascii", "ignore")


def _letter(code: int) -> str:
    """A character of a PDF's text. Ligatures and the forms of Arabic letters are ordinary letters."""
    if code == 2:
        return "-"  # PDFium marks a hyphen at the end of a line so, without a line break.
    if code < 32 and code not in (9, 10, 13) or 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
        return "\ufffd"
    letter = chr(code)
    if 0xFB00 <= code <= 0xFDFF or 0xFE70 <= code <= 0xFEFC:
        return unicodedata.normalize("NFKC", letter)
    return letter


def _address(thing) -> int | None:
    import ctypes

    return ctypes.cast(thing, ctypes.c_void_p).value


def _covered(page) -> set[int | None]:
    """The texts under a picture of the page, where some programs leave what they read in a scan."""
    import ctypes

    import pypdfium2.raw as raw

    sides = [ctypes.c_float() for _ in range(4)]  # left, bottom, right, top
    width, height = page.get_size()
    texts: list[int | None] = []
    covered: set[int | None] = set()
    for index in range(raw.FPDFPage_CountObjects(page)):
        thing = raw.FPDFPage_GetObject(page, index)
        kind = raw.FPDFPageObj_GetType(thing)
        if kind == raw.FPDF_PAGEOBJ_TEXT:
            texts.append(_address(thing))
        elif kind == raw.FPDF_PAGEOBJ_IMAGE and raw.FPDFPageObj_GetBounds(thing, *sides):
            left, bottom, right, top = (side.value for side in sides)
            if 2 * (right - left) * (top - bottom) >= width * height:
                covered.update(texts)
                texts.clear()
    return covered


# Names of fonts, such as Arial-BoldMT, NimbusRomNo9L-Medi and CMBX12. Their weights are often wrong.
_BOLD = re.compile(
    rb"(?i:bold|black|heavy|demi|medi$|cmbx|cmssbx)|-(?:X?Bd|Hv|Blk)(?![a-z])"  # "-BdIt"
)


def _style(text, index: int, thing, scale: float) -> tuple[float, bool, bool, bool]:
    """The font size of a letter in pixels, and whether it is bold, drawn and upright on a page."""
    import ctypes

    import pypdfium2.raw as raw

    size, matrix, name = ctypes.c_float(), raw.FS_MATRIX(), ctypes.create_string_buffer(256)
    pixels = 0.0
    # Unlike that of the text, the matrix of a letter tells the scale of the figure it is in.
    if raw.FPDFTextObj_GetFontSize(thing, size) and raw.FPDFText_GetMatrix(text, index, matrix):
        pixels = size.value * math.hypot(matrix.c, matrix.d) * scale
    if font := raw.FPDFTextObj_GetFont(thing):
        raw.FPDFFont_GetBaseFontName(font, name, len(name))
    return (
        round(pixels, 1) if 0 < pixels < 1e5 else 0.0,
        bool(_BOLD.search(name.value)),
        raw.FPDFTextObj_GetTextRenderMode(thing) not in (3, 7),  # These leave no ink.
        abs(matrix.b) <= abs(matrix.a),
    )


def _bookmarks(document) -> dict[int, list[tuple[int, str, float | None]]]:
    """The document's outline by page: the level of each entry, its title and where it points to."""
    import pypdfium2.raw as raw
    from pypdfium2 import PdfiumError

    # Which number of these views is the upper end of what they show.
    tops = {
        raw.PDFDEST_VIEW_XYZ: 1,
        raw.PDFDEST_VIEW_FITH: 0,
        raw.PDFDEST_VIEW_FITBH: 0,
        raw.PDFDEST_VIEW_FITR: 3,
    }
    pages: dict[int, list[tuple[int, str, float | None]]] = {}
    with suppress(PdfiumError, UnicodeError):
        for entry in islice(document.get_toc(), _MAX_BOOKMARKS):
            if not (target := entry.get_dest()) or (index := target.get_index()) is None:
                continue
            view, place = target.get_view()
            top = tops.get(view, len(place))
            pages.setdefault(index, []).append(
                (entry.level + 1, entry.get_title()[:300], place[top] if top < len(place) else None)
            )
    return pages


_TITLE_NUMBER = re.compile(
    r"\s*(?:(?i:appendix|chapter|section|part)\s+)?"
    r"(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*|[IVXLC]+)[.):]?\s+"
)


def _with_headings(lines: list[PdfLine], marks: list[tuple[int, str, int | None]]) -> list[PdfLine]:
    """Mark the lines that bookmarks point to. A bookmark often leaves out the heading's number."""

    def titles(text: str) -> set[str]:
        number = _TITLE_NUMBER.match(text)
        return {
            "".join(filter(str.isalnum, part.casefold()))
            for part in (text, text[number.end() :] if number else text)
            if any(map(str.isalpha, part))
        }

    places: dict[str, set[tuple[int, int]]] = {}
    for first in range(len(lines)):
        text = ""
        for last in range(first, min(first + 3, len(lines))):
            text += f" {lines[last].text}"
            if not lines[last].drawn or len(text) > 400:
                break
            for title in titles(text):
                places.setdefault(title, set()).add((first, last))
    for level, title, top in marks:
        found = [place for name in titles(title) for place in places.get(name, ())]
        if not found:
            continue
        first, last = min(
            found,
            key=lambda place: (0 if top is None else abs(lines[place[0]].top - top), place),
        )
        for index in range(first, last + 1):
            lines[index] = lines[index]._replace(heading=level, continued=index > first)
    return lines


def _page_lines(
    page, width: int, height: int, budget: int, marks: list[tuple[int, str, float | None]]
) -> bytes:
    """The lines of a page's own text as JSON. They only help, so they may be missing."""
    import ctypes

    import pypdfium2.raw as raw
    from pypdfium2 import PdfiumError

    across, down = ctypes.c_int(), ctypes.c_int()
    sides = [ctypes.c_double() for _ in range(4)]  # left, right, bottom, top
    lines: list[PdfLine] = []
    letters: list[str] = []
    box: list[float] = []
    styles: dict[int | None, tuple[float, bool, bool, bool]] = {}
    fonts: Counter[tuple[float, bool, bool]] = Counter()
    drawn, scale = True, max(width, height) / max(page.get_size())
    turned = page.get_rotation() in (90, 270)

    def finish() -> None:
        text = "".join(letters).strip()
        if box and text:
            corners = []
            for x, y in ((box[0], box[2]), (box[1], box[3])):
                raw.FPDF_PageToDevice(page, 0, 0, width, height, 0, x, y, across, down)
                corners.append((across.value, down.value))
            (a, b), (c, d) = corners  # A turned page has them the other way round.
            place = min(a, c), min(b, d), max(a, c), max(b, d)
            size, _, sideways = fonts.most_common(1)[0][0] if fonts else (0.0, False, False)
            # More than the first words of a paragraph.
            bold = sum(fonts[kind] for kind in fonts if kind[1]) > 0.8 * fonts.total()
            lines.append(PdfLine(*place, text, size, bold, drawn, sideways=sideways))
        letters.clear()
        box.clear()
        fonts.clear()

    try:
        with closing(page.get_textpage()) as text:
            covered = _covered(page)
            for index in range(min(text.count_chars(), _MAX_PAGE_LETTERS)):
                code = raw.FPDFText_GetUnicode(text, index)
                letter = _letter(code)
                if letter in "\r\n":
                    finish()
                    continue
                if not letter.isspace() and raw.FPDFText_GetCharBox(text, index, *sides):
                    left, right, bottom, top = (side.value for side in sides)
                    if thing := raw.FPDFText_GetTextObject(text, index):
                        place = _address(thing)
                        if place not in styles:
                            styles[place] = _style(text, index, thing, scale)
                        size, bold, inked, upright = styles[place]
                        if (inked and place not in covered) != drawn:
                            finish()
                            drawn = not drawn
                        fonts[size, bold, upright == turned] += 1
                    box[:] = (
                        min(left, box[0] if box else left),
                        max(right, box[1] if box else right),
                        min(bottom, box[2] if box else bottom),
                        max(top, box[3] if box else top),
                    )
                letters.append(letter)
                if code == 2:
                    finish()
            finish()
    except PdfiumError:
        return b""
    tops: list[tuple[int, str, int | None]] = []
    for level, title, top in marks:
        if top is not None:
            raw.FPDF_PageToDevice(page, 0, 0, width, height, 0, 0, top, across, down)
        tops.append((level, title, None if top is None else down.value))
    result = json.dumps(_with_headings(lines, tops) if tops else lines).encode("ascii")
    return result if len(result) <= budget else b""


def _worker(long_side_px: int, include_links: bool) -> int:
    """Only the subprocess loads PDFium. No forms, JS, action execution or files."""
    _limit_worker()
    try:
        import pypdfium2 as pdfium

        pyvips = _require_pyvips()
    except (ImportError, OSError, RuntimeError):
        return 7

    pyvips.cache_set_max(0)  # The RGB buffer belongs to a short-lived PDFium bitmap.
    data = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
    if len(data) > MAX_PDF_BYTES or not 1 <= long_side_px <= MAX_PDF_LONG_SIDE:
        return 2
    output = sys.stdout.buffer
    remaining = MAX_PDF_PNG_BYTES
    link_count = MAX_PDF_LINKS if include_links else 0
    link_budget = MAX_PDF_LINK_BYTES
    text_budget = _MAX_TEXT_BYTES
    try:
        with pdfium.PdfDocument(data) as document:
            if pdfium.raw.FPDF_GetSecurityHandlerRevision(document) != -1:
                return 3  # Includes encryption with an empty user password.
            if not len(document) or not pdfium.raw.FPDF_DocumentHasValidCrossReferenceTable(
                document
            ):
                return 2
            if len(document) > MAX_PDF_PAGES:
                return 4
            output.write(_COUNT.pack(len(document), _language(document)))
            marks = _bookmarks(document)
            # PDFium draws one page at a time, while the pictures of earlier ones are compressed.
            encoders = ThreadPoolExecutor(_ENCODERS)
            waiting: deque[tuple[Any, Future[bytes], list[bytes], bytes]] = deque()

            def finish() -> bool:
                """Write the first page that waits, if there is still room for its picture."""
                nonlocal remaining
                bitmap, encoded, links, text = waiting.popleft()
                with closing(bitmap):
                    png = encoded.result()
                remaining -= len(png)
                if remaining < 0:
                    return False
                digest = hashlib.sha256(png).digest()
                output.write(
                    _PAGE.pack(bitmap.width, bitmap.height, len(png), digest, len(links), len(text))
                )
                for part in (png, *links, text):
                    output.write(part)
                output.flush()
                return True

            for index in range(len(document)):
                with closing(document[index]) as page:
                    width, height = page.get_size()
                    if not (1 <= width <= 14_400 and 1 <= height <= 14_400):
                        return 5
                    if max(width, height) > 100 * min(width, height):
                        return 5
                    # PDFium rounds up each dimension. Avoid an extra row from float error.
                    scale = math.nextafter(long_side_px / max(width, height), 0.0)
                    bitmap = page.render(
                        scale=scale, rev_byteorder=True, may_draw_forms=False, draw_annots=False
                    )
                    w, h = bitmap.width, bitmap.height
                    if min(w, h) < 1 or max(w, h) != long_side_px:
                        return 5
                    if bitmap.mode != "RGB" or bitmap.stride != 3 * w:
                        return 2
                    image = pyvips.Image.new_from_memory(
                        memoryview(bitmap.buffer), w, h, 3, "uchar"
                    )
                    encoded = encoders.submit(image.pngsave_buffer, **_PNG_ENCODE_ARGS)
                    links = (
                        _page_links(document, page, link_count, link_budget) if link_count else []
                    )
                    text = _page_lines(page, w, h, text_budget, marks.get(index, []))
                link_count -= len(links)
                link_budget -= sum(map(len, links))
                text_budget -= len(text)
                waiting.append((bitmap, encoded, links, text))
                if len(waiting) > _ENCODERS and not finish():
                    return 6
            while waiting:
                if not finish():
                    return 6
    except pdfium.PdfiumError as exc:
        return 3 if exc.err_code == pdfium.raw.FPDF_ERR_PASSWORD else 2
    return 0


def _lines(data: bytes) -> list[PdfLine]:
    """Check the lines that the process read, which had an untrusted file in its memory."""
    try:
        rows = json.loads(data) if data else []
        lines = [PdfLine(*row) for row in rows]
        "".join(line.text for line in lines).encode()  # Half a letter can't be stored later.
    except (ValueError, TypeError, RecursionError):
        raise PdfRasterError("Invalid PDF text") from None
    if not all(
        all(type(place) is int and abs(place) < 2**31 for place in line[:4])
        and type(line.size) is float
        and 0 <= line.size < 1e5
        and type(line.heading) is int
        and 0 <= line.heading <= 15
        and {*map(type, (line.bold, line.drawn, line.continued, line.sideways))} == {bool}
        for line in lines
    ):
        raise PdfRasterError("Invalid PDF text")
    return lines


async def _receive(
    reader: asyncio.StreamReader,
    long_side_px: int,
    progress: Callable[[int, int], None],
    links: list[tuple[int, str]],
    text: PdfText,
) -> list[TileSlice]:
    count, language = _COUNT.unpack(await reader.readexactly(_COUNT.size))
    if not 1 <= count <= MAX_PDF_PAGES:
        raise PdfRasterError("Invalid PDF page count")
    text.language = language.rstrip(b"\0").decode("ascii", "ignore")
    remaining = MAX_PDF_PNG_BYTES
    link_budget = MAX_PDF_LINK_BYTES
    text_budget = _MAX_TEXT_BYTES
    offset = 0
    tiles = []
    for index in range(count):
        width, height, size, digest, link_count, letters = _PAGE.unpack(
            await reader.readexactly(_PAGE.size)
        )
        if min(width, height) < 1 or max(width, height) != long_side_px:
            raise PdfRasterError(_ERRORS[5])
        if not 0 < size <= min(remaining, width * height * 4 + 65536):
            raise PdfRasterError(_ERRORS[6])
        remaining -= size
        png = await reader.readexactly(size)
        if not png.startswith(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack("!II", width, height)
        ):
            raise PdfRasterError("Invalid PDF page image")
        if len(links) + link_count > MAX_PDF_LINKS:
            raise PdfRasterError("PDF link count exceeded")
        for _ in range(link_count):
            (length,) = _URI_SIZE.unpack(await reader.readexactly(_URI_SIZE.size))
            link_budget -= length + _URI_SIZE.size
            if not 0 < length <= MAX_PDF_URI_BYTES or link_budget < 0:
                raise PdfRasterError("PDF link byte limit exceeded")
            try:
                href = (await reader.readexactly(length)).decode("utf-8")
            except UnicodeDecodeError:
                raise PdfRasterError("Invalid PDF link encoding") from None
            links.append((index + 1, href))
        text_budget -= letters
        if text_budget < 0:
            raise PdfRasterError("PDF text byte limit exceeded")
        text.pages.append(_lines(await reader.readexactly(letters)))
        tiles.append(
            TileSlice(
                index=index,
                png_bytes=png,
                sha256=digest.hex(),
                width=width,
                height=height,
                scale=1.0,
                source_y_offset=offset,
                viewport_y_offset=offset,
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
                coordinate_space=(
                    f"PDF page {index + 1} raster pixels, page-local source_rect, "
                    "document offsets sum preceding page heights"
                ),
            )
        )
        offset += height
        progress(index + 1, count)
    if await reader.read(1):
        raise PdfRasterError("Unexpected data after final PDF page")
    return tiles


async def _reap(spawning: asyncio.Task[asyncio.subprocess.Process]) -> None:
    try:
        proc = await spawning
    except OSError:
        return
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
    # A paused stdout transport can otherwise prevent wait() from completing.
    if proc.stdout is not None:
        while await proc.stdout.read(65536):
            pass
    await proc.wait()


async def render_pdf(
    data: bytes,
    *,
    long_side_px: int,
    progress: Callable[[int, int], None] | None = None,
    links: list[tuple[int, str]] | None = None,
    text: PdfText | None = None,
) -> list[TileSlice]:
    """Render every page or fail. Append untrusted (one-based page, URI) pairs on success."""
    if len(data) > MAX_PDF_BYTES:
        raise PdfRasterError("PDF exceeds the input byte limit")
    if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
        raise PdfRasterError(_ERRORS[2])
    if type(long_side_px) is not int or not 1 <= long_side_px <= MAX_PDF_LONG_SIDE:
        raise PdfRasterError("Invalid PDF raster long side")

    environment = {"VIPS_CONCURRENCY": "1", "MALLOC_ARENA_MAX": "2", "OMP_NUM_THREADS": "1"}
    if os.name == "nt" and "SystemRoot" in os.environ:
        environment["SystemRoot"] = os.environ["SystemRoot"]
    spawning = asyncio.create_task(
        asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-B",
            "-m",
            "app.pdf_raster",
            str(long_side_px),
            *(["--links"] if links is not None else []),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=environment,
            start_new_session=os.name == "posix",
        )
    )
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS) as limit:

            def received(done: int, total: int) -> None:
                limit.reschedule(asyncio.get_running_loop().time() + _TIMEOUT_SECONDS)
                if progress is not None:
                    progress(done, total)

            proc = await asyncio.shield(spawning)
            assert proc.stdin is not None and proc.stdout is not None
            try:
                with suppress(BrokenPipeError, ConnectionResetError):
                    for start in range(0, len(data), 65536):
                        proc.stdin.write(data[start : start + 65536])
                        await proc.stdin.drain()
            finally:
                proc.stdin.close()
            extracted: list[tuple[int, str]] = []
            try:
                tiles = await _receive(
                    proc.stdout, long_side_px, received, extracted, text or PdfText()
                )
            except asyncio.IncompleteReadError:
                status = await proc.wait()
                raise PdfRasterError(_ERRORS.get(status, "PDF renderer failed")) from None
            if await proc.wait():
                raise PdfRasterError("PDF renderer failed")
            try:
                await asyncio.to_thread(validate_tiles, tiles)
            except (RuntimeError, ValueError) as exc:
                raise PdfRasterError("PDF tile validation failed") from exc
    except TimeoutError as exc:
        raise PdfRasterError("PDF rendering timed out") from exc
    except OSError as exc:
        raise PdfRasterError(_ERRORS[7]) from exc
    finally:
        # Shield both spawn and reap, even if cancellation arrives during launch.
        cleanup = asyncio.create_task(_reap(spawning))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            while not cleanup.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            cleanup.result()
            raise
    if links is not None:
        links.extend(extracted)
    return tiles


if __name__ == "__main__":
    raise SystemExit(_worker(int(sys.argv[1]), sys.argv[2:] == ["--links"]))
