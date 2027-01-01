"""Convert a bounded PDF to one OCR tile per page in a disposable PDFium process."""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import signal
import struct
import sys
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field

from app.tiler import TileSlice, _PNG_ENCODE_ARGS, _require_pyvips, validate_tiles

MAX_PDF_BYTES = 32 * 1024 * 1024
MAX_PDF_PAGES = 100
MAX_PDF_PNG_BYTES = 128 * 1024 * 1024
MAX_PDF_LONG_SIDE = 4096
MAX_PDF_URI_BYTES = 4096
MAX_PDF_LINK_BYTES = 256 * 1024
MAX_PDF_LINKS = 1024
_MAX_ANNOTATIONS_PER_PAGE = 4096
_TEXT_PAGES = 20  # enough to tell the languages of a document
_TEXT_LETTERS = 2000  # of each of these pages
_TIMEOUT_SECONDS = 90

# stdout is a page count and the document's language, followed by (width, height, PNG length, sha256,
# link count, text length), the PNG itself, that page's length-prefixed UTF-8 URI actions and its text.
# Errors use exit codes only. Never forward parser diagnostics or document bytes.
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


@dataclass
class PdfText:
    """What a PDF says about its language: a code such as "de-DE", and the text of some pages.

    The code is often wrong and the text can be gibberish, so neither stands in for reading the page.
    """

    language: str = ""
    pages: list[str] = field(default_factory=list)


def _limit_worker() -> None:
    if os.name == "posix":
        import resource

        for kind, cap in (
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_AS, 1536 * 1024 * 1024),
            (resource.RLIMIT_CPU, 60),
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


def _page_text(page) -> bytes:
    """The start of a page's text layer. It only helps to choose a language, so it may be missing."""
    from pypdfium2 import PdfiumError

    try:
        with closing(page.get_textpage()) as text:
            count = min(text.count_chars(), _TEXT_LETTERS)
            return text.get_text_range(0, count).encode("utf-8", "ignore") if count else b""
    except (PdfiumError, AssertionError):  # It checks the size of its buffer with an assertion.
        return b""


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
            every = math.ceil(len(document) / _TEXT_PAGES)
            for index in range(len(document)):
                with closing(document[index]) as page:
                    width, height = page.get_size()
                    if not (1 <= width <= 14_400 and 1 <= height <= 14_400):
                        return 5
                    if max(width, height) > 100 * min(width, height):
                        return 5
                    # PDFium rounds up each dimension. Avoid an extra row from float error.
                    scale = math.nextafter(long_side_px / max(width, height), 0.0)
                    with closing(
                        page.render(
                            scale=scale, rev_byteorder=True, may_draw_forms=False, draw_annots=False
                        )
                    ) as bitmap:
                        w, h = bitmap.width, bitmap.height
                        if min(w, h) < 1 or max(w, h) != long_side_px:
                            return 5
                        if bitmap.mode != "RGB" or bitmap.stride != 3 * w:
                            return 2
                        image = pyvips.Image.new_from_memory(
                            memoryview(bitmap.buffer), w, h, 3, "uchar"
                        )
                        png = image.pngsave_buffer(**_PNG_ENCODE_ARGS)
                    links = (
                        _page_links(document, page, link_count, link_budget) if link_count else []
                    )
                    text = b"" if index % every else _page_text(page)
                remaining -= len(png)
                if remaining < 0:
                    return 6
                digest = hashlib.sha256(png).digest()
                output.write(_PAGE.pack(w, h, len(png), digest, len(links), len(text)))
                output.write(png)
                for frame in links:
                    output.write(frame)
                    link_budget -= len(frame)
                link_count -= len(links)
                output.write(text)
                output.flush()
    except pdfium.PdfiumError as exc:
        return 3 if exc.err_code == pdfium.raw.FPDF_ERR_PASSWORD else 2
    return 0


async def _receive(
    reader: asyncio.StreamReader,
    long_side_px: int,
    progress: Callable[[int, int], None] | None,
    links: list[tuple[int, str]],
    text: PdfText,
) -> list[TileSlice]:
    count, language = _COUNT.unpack(await reader.readexactly(_COUNT.size))
    if not 1 <= count <= MAX_PDF_PAGES:
        raise PdfRasterError("Invalid PDF page count")
    text.language = language.rstrip(b"\0").decode("ascii", "ignore")
    remaining = MAX_PDF_PNG_BYTES
    link_budget = MAX_PDF_LINK_BYTES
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
        if letters > 4 * _TEXT_LETTERS:
            raise PdfRasterError("PDF text byte limit exceeded")
        text.pages.append((await reader.readexactly(letters)).decode("utf-8", "ignore"))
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
        if progress is not None:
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
        async with asyncio.timeout(_TIMEOUT_SECONDS):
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
                    proc.stdout, long_side_px, progress, extracted, text or PdfText()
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
