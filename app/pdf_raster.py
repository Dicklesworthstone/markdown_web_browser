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

from app.tiler import TileSlice, _PNG_ENCODE_ARGS, _require_pyvips, validate_tiles

MAX_PDF_BYTES = 32 * 1024 * 1024
MAX_PDF_PAGES = 100
MAX_PDF_PNG_BYTES = 128 * 1024 * 1024
MAX_PDF_LONG_SIDE = 4096
_TIMEOUT_SECONDS = 90

# stdout is a page count followed by (width, height, byte length, sha256) + PNG.
# Errors use exit codes only. Never forward parser diagnostics or document bytes.
_COUNT = struct.Struct("!I")
_PAGE = struct.Struct("!III32s")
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


def _worker(long_side_px: int) -> int:
    """Only the subprocess loads PDFium. No form environment, JS, actions or files."""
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
            output.write(_COUNT.pack(len(document)))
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
                remaining -= len(png)
                if remaining < 0:
                    return 6
                output.write(_PAGE.pack(w, h, len(png), hashlib.sha256(png).digest()))
                output.write(png)
                output.flush()
    except pdfium.PdfiumError as exc:
        return 3 if exc.err_code == pdfium.raw.FPDF_ERR_PASSWORD else 2
    return 0


async def _receive(
    reader: asyncio.StreamReader,
    long_side_px: int,
    progress: Callable[[int, int], None] | None,
) -> list[TileSlice]:
    (count,) = _COUNT.unpack(await reader.readexactly(_COUNT.size))
    if not 1 <= count <= MAX_PDF_PAGES:
        raise PdfRasterError("Invalid PDF page count")
    remaining = MAX_PDF_PNG_BYTES
    offset = 0
    tiles = []
    for index in range(count):
        width, height, size, digest = _PAGE.unpack(await reader.readexactly(_PAGE.size))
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
) -> list[TileSlice]:
    """Render every page or fail the entire capture. Progress is (completed, total)."""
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
            try:
                tiles = await _receive(proc.stdout, long_side_px, progress)
            except asyncio.IncompleteReadError:
                status = await proc.wait()
                raise PdfRasterError(_ERRORS.get(status, "PDF renderer failed")) from None
            if await proc.wait():
                raise PdfRasterError("PDF renderer failed")
            try:
                await asyncio.to_thread(validate_tiles, tiles)
            except (RuntimeError, ValueError) as exc:
                raise PdfRasterError("PDF tile validation failed") from exc
            return tiles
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


if __name__ == "__main__":
    raise SystemExit(_worker(int(sys.argv[1])))
