"""Opt-in, source-bound HTML/PDF exports using one verified fmd CLI release.

Markdown is passed on stdin, never as a file input: untrusted captures cannot
include local files or discover local image assets. The renderer receives no
credentials, native config, or permission to fetch remote images.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import html
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from app.citations import _source_evidence, join_continued_code, write_inline

if TYPE_CHECKING:
    from app.settings import RenderingSettings
    from app.store import Store

FMD_VERSION: Literal["0.11.1"] = "0.11.1"
INSTALL_FMD = "uv run python -m scripts.install_helpers install-fmd"
EXPORT_DIRECTORY = f"fmd-{FMD_VERSION}-v2"
EXPORT_POLICY = "mdwb.export.v1"
MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
_DIAGNOSTIC_LIMIT = 128 * 1024
_EXPORT_SLOTS = BoundedSemaphore(2)
_DOWNLOAD_SLOTS = BoundedSemaphore(4)
_DIGEST = r"^[0-9a-f]{64}$"
HTML_CSP = (
    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
    "font-src data:; img-src data:; object-src 'none'; frame-src 'none'; "
    "base-uri 'none'; form-action 'none'"
)
_LISTED_LINK = re.compile(
    r"- \[((?:\\.|[^\\\]])*)\]\((.*)\) — source: [^—]+"
)  # see format_links_appendix
_DIRECTION_MARKS = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u206f]")
_RIGHT_TO_LEFT = (
    "[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc\U00010800-\U00010fff\U0001e800-\U0001efff]+"
)
_RIGHT_TO_LEFT_TEXT = re.compile(f"{_RIGHT_TO_LEFT}(?:[ \u00a0\u200c\u200d]+{_RIGHT_TO_LEFT})*")
ExportFormat = Literal["html", "pdf"]


class ExportError(RuntimeError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: ExportFormat = "html"
    markdown_sha256: str | None = Field(default=None, pattern=_DIGEST)


class ExportReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["mdwb.export.v1"] = EXPORT_POLICY
    format: ExportFormat
    source_sha256: str = Field(pattern=_DIGEST)
    source_bytes: int = Field(ge=0, le=MAX_INPUT_BYTES)
    sha256: str = Field(pattern=_DIGEST)
    size_bytes: int = Field(gt=0, le=MAX_OUTPUT_BYTES)
    renderer: Literal["fmd"] = "fmd"
    renderer_version: Literal["0.11.1"] = FMD_VERSION
    source_date_epoch: Literal[0] = 0
    remote_images: Literal[False] = False
    warnings: list[str] = Field(default_factory=list)


class ExportResponse(ExportReceipt):
    job_id: str
    artifact_path: str
    artifact_url: str
    receipt_url: str
    preview_url: str | None
    reused: bool


@dataclass
class ExportDownload:
    """Verified bytes whose admission slot stays owned through HTTP transmission."""

    content: bytes
    receipt: ExportReceipt
    slots: BoundedSemaphore
    released: bool = False

    def release(self) -> None:
        if not self.released:
            self.released = True
            self.content = b""
            self.slots.release()


@dataclass(frozen=True)
class _Source:
    root: Path
    markdown: bytes
    sha256: str


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ExportError(413, "export_too_large", "Export input or output exceeds its byte limit.")
    return data


def _source(store: Store, job_id: str, expected: str | None) -> _Source:
    record = store.fetch_run(job_id)
    if record is None:
        raise ExportError(404, "not_found", "Job not found.")
    if record.status != "DONE":
        raise ExportError(
            409, "capture_not_complete", "Wait for the capture to finish before exporting."
        )
    try:
        # Store validates the run root and confines the resolved file to it.
        path = store.resolve_artifact(job_id, "out.md")
        from app.store import RunPaths

        root = RunPaths.from_record(record).root.resolve()
        markdown = _read_bounded(path, MAX_INPUT_BYTES)
        markdown.decode("utf-8")
    except (KeyError, OSError, UnicodeError) as exc:
        raise ExportError(
            409, "source_unavailable", "The captured Markdown is unavailable or invalid."
        ) from exc
    digest = _digest(markdown)
    if expected is not None and digest != expected:
        raise ExportError(409, "source_changed", "The captured Markdown revision has changed.")
    return _Source(root, markdown, digest)


def _directory(source: _Source, format: ExportFormat) -> Path:
    path = source.root / "exports" / source.sha256 / EXPORT_DIRECTORY / format
    # Refuse filesystem aliases before opening or writing any derived artifact.
    current = source.root
    for component in path.relative_to(source.root).parts:
        current = current / component
        if current.is_symlink():
            raise ExportError(
                409, "export_path_invalid", "The export directory is not a regular directory."
            )
    if not path.resolve().is_relative_to(source.root):
        raise ExportError(409, "export_path_invalid", "The export directory escapes the capture.")
    return path


def _existing(source: _Source, format: ExportFormat) -> tuple[bytes, ExportReceipt] | None:
    directory = _directory(source, format)
    output = directory / f"out.{format}"
    receipt_path = directory / "receipt.json"
    if output.is_symlink() or receipt_path.is_symlink():
        raise ExportError(409, "export_path_invalid", "Export files must not be symbolic links.")
    if not output.exists() and not receipt_path.exists():
        return None
    try:
        receipt = ExportReceipt.model_validate_json(_read_bounded(receipt_path, _DIAGNOSTIC_LIMIT))
        content = _read_bounded(output, MAX_OUTPUT_BYTES)
        if (
            receipt.format != format
            or receipt.source_sha256 != source.sha256
            or receipt.source_bytes != len(source.markdown)
            or receipt.size_bytes != len(content)
            or receipt.sha256 != _digest(content)
        ):
            raise ValueError("receipt mismatch")
    except (OSError, ValueError) as exc:
        raise ExportError(
            409, "export_invalid", "The stored export does not match its receipt."
        ) from exc
    return content, receipt


async def _settle[T](task: asyncio.Task[T]) -> T:
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def _drained[T](operation: asyncio.Task[T]) -> T:
    """Keep capacity reserved until admitted work has actually stopped."""
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await _settle(operation)
        raise


def _kill(process: asyncio.subprocess.Process) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass


async def _command(
    executable: str, arguments: list[str], payload: bytes, limit: int
) -> tuple[bytes, bytes]:
    environment = {"PATH": os.pathsep.join(os.get_exec_path()), "SOURCE_DATE_EPOCH": "0"}
    if os.name == "nt" and "SystemRoot" in os.environ:
        environment["SystemRoot"] = os.environ["SystemRoot"]
    spawning = asyncio.create_task(
        asyncio.create_subprocess_exec(
            executable,
            *arguments,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name == "posix",
            env=environment,
        )
    )
    cancelled = False
    try:
        process = await asyncio.shield(spawning)
    except asyncio.CancelledError:
        cancelled = True
        try:
            process = await _settle(spawning)
        except OSError as exc:
            raise asyncio.CancelledError from exc
    except OSError as exc:
        raise ExportError(
            503, "renderer_unavailable", "The configured fmd renderer could not start."
        ) from exc
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None

    async def write() -> None:
        assert process.stdin is not None
        try:
            process.stdin.write(payload)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    async def read(pipe: asyncio.StreamReader, maximum: int) -> tuple[bytes, bool]:
        data = bytearray()
        exceeded = False
        while chunk := await pipe.read(64 * 1024):
            remaining = maximum - len(data)
            data.extend(chunk[:remaining])
            if len(chunk) > remaining:
                exceeded = True
                _kill(process)
        return bytes(data), exceeded

    async def collect() -> tuple[tuple[bytes, bool], tuple[bytes, bool]]:
        assert process.stdout is not None and process.stderr is not None
        writing = asyncio.create_task(write())
        stdout = asyncio.create_task(read(process.stdout, limit))
        stderr = asyncio.create_task(read(process.stderr, _DIAGNOSTIC_LIMIT))
        waiting = asyncio.create_task(process.wait())
        operations = [writing, stdout, stderr, waiting]
        try:
            await asyncio.gather(*operations)
        except BaseException:
            _kill(process)
            # gather() alone returns at the first exception. Every sibling
            # must finish draining its pipe, and the child must be reaped.
            await asyncio.gather(*operations, return_exceptions=True)
            raise
        return stdout.result(), stderr.result()

    reading = asyncio.create_task(collect())
    try:
        if cancelled:
            raise asyncio.CancelledError
        (stdout, overflow), (stderr, diagnostics_overflow) = await asyncio.shield(reading)
    except BaseException:
        _kill(process)
        await _settle(reading)
        raise
    if overflow or diagnostics_overflow:
        raise ExportError(422, "render_limit", "The renderer exceeded its output limit.")
    if process.returncode != 0:
        # Diagnostics can contain source content and local paths; never echo them.
        raise ExportError(
            422,
            "render_failed",
            "fmd could not render this Markdown. Includes and remote assets are disabled.",
        )
    return stdout, stderr


def _document(content: bytes, format: ExportFormat, digest: str) -> bytes:
    if format == "pdf":
        if not content.startswith(b"%PDF-") or not content.rstrip().endswith(b"%%EOF"):
            raise ExportError(502, "invalid_render", "fmd returned an invalid PDF document.")
        return content
    try:
        document = content.decode("utf-8")
    except UnicodeError as exc:
        raise ExportError(502, "invalid_render", "fmd returned invalid HTML encoding.") from exc
    if not document.lstrip().lower().startswith("<!doctype html>") or "<head>" not in document:
        raise ExportError(502, "invalid_render", "fmd returned an invalid HTML document.")
    # Keep the downloaded document safe offline too. API preview additionally
    # gets an opaque-origin sandbox and does not grant scripts or same-origin.
    policy = (
        '<meta http-equiv="Content-Security-Policy" content="'
        + html.escape(HTML_CSP, quote=True)
        + '">'
        '<meta name="referrer" content="no-referrer">'
        f'<meta name="mdwb-source-sha256" content="{digest}">'
    )
    return document.replace("<head>", "<head>\n" + policy, 1).encode("utf-8")


def _warnings(diagnostics: bytes) -> list[str]:
    warnings = set()
    for line in diagnostics.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        code = event.get("warning") if isinstance(event, dict) else None
        if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code):
            warnings.add(code)
    return sorted(warnings)


def _publish(
    store: Store, job_id: str, source: _Source, content: bytes, receipt: ExportReceipt
) -> tuple[ExportReceipt, bool]:
    current = _source(store, job_id, source.sha256)
    if current.root != source.root:
        raise ExportError(409, "source_changed", "The captured Markdown revision has changed.")
    directory = _directory(source, receipt.format)
    directory.parent.mkdir(parents=True, exist_ok=True)
    # Stage outside the capture so a concurrent bundle cannot include partial files.
    with tempfile.TemporaryDirectory(prefix="mdwb-export-", dir=source.root.parent) as temporary:
        staged = Path(temporary) / "ready"
        staged.mkdir()
        (staged / f"out.{receipt.format}").write_bytes(content)
        (staged / "receipt.json").write_text(
            receipt.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
        try:
            # Publishing a whole directory makes the document and receipt
            # visible together. A competing process cannot overwrite a winner.
            staged.rename(directory)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            existing = _existing(source, receipt.format)
            if existing is None:
                raise ExportError(
                    409, "export_invalid", "The export destination is unavailable."
                ) from exc
            return existing[1], True
    return receipt, False


def _response(job_id: str, receipt: ExportReceipt, reused: bool) -> ExportResponse:
    base = f"/jobs/{quote(job_id, safe='')}"
    path = f"exports/{receipt.source_sha256}/{EXPORT_DIRECTORY}/{receipt.format}"
    route = f"{base}/exports/{receipt.format}?markdown_sha256={receipt.source_sha256}"
    return ExportResponse(
        **receipt.model_dump(),
        job_id=job_id,
        artifact_path=f"{path}/out.{receipt.format}",
        artifact_url=route + "&download=true",
        receipt_url=f"{base}/artifact/{path}/receipt.json",
        preview_url=route if receipt.format == "html" else None,
        reused=reused,
    )


async def _renderer(settings: RenderingSettings) -> str:
    """Return the installed fmd, refusing any release these exports weren't verified with.

    The installer's own copy lies beside this Python and comes before others on PATH.
    """
    folders = [str(Path(sys.executable).parent), *os.get_exec_path()]
    executable = shutil.which(settings.executable, path=os.pathsep.join(folders))
    if executable is None:
        raise ExportError(
            503,
            "renderer_unavailable",
            f"Install fmd {FMD_VERSION} to enable exports: {INSTALL_FMD}",
        )
    executable = str(Path(executable).resolve())
    version, _ = await _command(executable, ["--version"], b"", 1024)
    if version.strip() != f"fmd {FMD_VERSION}".encode():
        raise ExportError(
            503, "renderer_version", f"Exports require the verified fmd {FMD_VERSION} renderer."
        )
    return executable


def _readable(markdown: str) -> str:
    """Join code that two screenshots share and make one paragraph of the list of links.

    The Markdown gives every link a line that says how it was found. In a PDF that was 26 of
    31 pages for a page of documentation. Links within the original page lead nowhere here.
    """
    markdown = join_continued_code(write_inline(markdown))
    end = _source_evidence(markdown).regions[-1][1]
    heading, *lines = markdown[end:].strip().splitlines() or [""]
    links = [_LISTED_LINK.fullmatch(line) for line in lines[1:]]
    if not links or None in links:
        return markdown
    outside = [
        # Within one paragraph these signs could pair up across two links.
        f"[{re.sub(r'([`<$])', r'\\\1', link[1])}]({link[2]})"
        for link in links
        if link and not link[2].startswith("#")
    ]
    return markdown[:end] + (f"{heading}\n\n{' · '.join(outside)}\n" if outside else "")


def _without_right_to_left(markdown: str) -> tuple[str, bool]:
    """Name the script of text that fmd can't print, and tell whether there was any.

    fmd has no letters for right-to-left scripts in a PDF and refuses the whole document
    over a single word, such as the link to the Arabic edition of an English page.
    """
    text, count = _RIGHT_TO_LEFT_TEXT.subn(
        lambda found: (
            f"({unicodedata.name(found[0][0], 'Unknown').split()[0].capitalize()} script)"
        ),
        _DIRECTION_MARKS.sub("", markdown),
    )
    return text, count > 0


async def _render(
    executable: str, markdown: bytes, digest: str, format: ExportFormat
) -> tuple[bytes, list[str]]:
    replaced = False
    if format == "pdf":
        text, replaced = await asyncio.to_thread(_without_right_to_left, markdown.decode())
        markdown = text.encode()
    content, diagnostics = await _command(
        executable,
        [
            "--no-config",
            "render",
            "-",
            "--to",
            format,
            "--out",
            "-",
            "--no-remote-images",
            "--max-input-bytes",
            str(MAX_INPUT_BYTES),
            "--json",
        ],
        markdown,
        MAX_OUTPUT_BYTES,
    )
    content = _document(content, format, digest)
    if len(content) > MAX_OUTPUT_BYTES:
        raise ExportError(422, "render_limit", "The rendered document exceeds its output limit.")
    warnings = _warnings(diagnostics)
    return content, sorted([*warnings, "right_to_left_text"]) if replaced else warnings


async def check_exports(settings: RenderingSettings) -> None:
    """Render a small page to HTML and PDF, raising ExportError when either fails."""
    markdown = b"# Export check\n\nInvoice 7319\n"
    try:
        async with asyncio.timeout(settings.timeout_seconds):
            executable = await _renderer(settings)
            for format in ("html", "pdf"):
                await _render(executable, markdown, _digest(markdown), format)
    except TimeoutError as exc:
        raise ExportError(504, "render_timeout", "fmd did not finish in time.") from exc


async def export_job(
    store: Store, job_id: str, request: ExportRequest, settings: RenderingSettings
) -> ExportResponse:
    if not _EXPORT_SLOTS.acquire(blocking=False):
        raise ExportError(429, "export_busy", "Both export slots are busy. Retry shortly.")
    try:
        async with asyncio.timeout(settings.timeout_seconds):
            source = await _drained(
                asyncio.create_task(
                    asyncio.to_thread(_source, store, job_id, request.markdown_sha256)
                )
            )
            existing = await _drained(
                asyncio.create_task(asyncio.to_thread(_existing, source, request.format))
            )
            if existing is not None:
                return _response(job_id, existing[1], True)
            executable = await _renderer(settings)
            text = await asyncio.to_thread(_readable, source.markdown.decode("utf-8"))
            content, warnings = await _render(
                executable, text.encode(), source.sha256, request.format
            )
            receipt = ExportReceipt(
                format=request.format,
                source_sha256=source.sha256,
                source_bytes=len(source.markdown),
                sha256=_digest(content),
                size_bytes=len(content),
                warnings=warnings,
            )
            receipt, reused = await _drained(
                asyncio.create_task(
                    asyncio.to_thread(_publish, store, job_id, source, content, receipt)
                )
            )
            return _response(job_id, receipt, reused)
    except TimeoutError as exc:
        raise ExportError(
            504, "render_timeout", "The export timed out; its renderer has been stopped."
        ) from exc
    except OSError as exc:
        raise ExportError(503, "export_io", "Export storage is unavailable.") from exc
    finally:
        _EXPORT_SLOTS.release()


def read_export(
    store: Store, job_id: str, format: ExportFormat, markdown_sha256: str | None
) -> tuple[bytes, ExportReceipt]:
    source = _source(store, job_id, markdown_sha256)
    existing = _existing(source, format)
    if existing is None:
        raise ExportError(404, "export_not_found", "Generate this export before downloading it.")
    return existing


async def download_export(
    store: Store, job_id: str, format: ExportFormat, markdown_sha256: str | None
) -> ExportDownload:
    """Acquire verified bytes; the HTTP response must release the returned lease."""
    slots = _DOWNLOAD_SLOTS
    if not slots.acquire(blocking=False):
        raise ExportError(429, "export_busy", "Export downloads are busy. Retry shortly.")
    try:
        content, receipt = await _drained(
            asyncio.create_task(
                asyncio.to_thread(read_export, store, job_id, format, markdown_sha256)
            )
        )
        return ExportDownload(content, receipt, slots)
    except OSError as exc:
        slots.release()
        raise ExportError(503, "export_io", "Export storage is unavailable.") from exc
    except BaseException:
        slots.release()
        raise
