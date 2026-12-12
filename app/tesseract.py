"""Local CPU transcription of one PNG per Tesseract subprocess."""

from __future__ import annotations

import asyncio
from contextlib import suppress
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

_MAX_TEXT_BYTES = 1024 * 1024
_MAX_DIAGNOSTIC_BYTES = 64 * 1024
_MAX_MODEL_BYTES = 512 * 1024 * 1024
_PNG_PREFIX = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


class TesseractError(RuntimeError):
    """A safe failure message without paths, OCR text, or child diagnostics."""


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


def _identity(
    binary: str, version: str, language: str, listing: bytes, stopped: threading.Event
) -> str:
    """Bind local checkpoints to installed files, preserving language priority."""
    rows = listing.decode("utf-8").splitlines()
    header = rows[0] if rows else ""
    match = re.fullmatch(r'List of available languages in "([^"]+)" \((\d+)\):', header)
    if not match or not Path(match[1]).is_absolute() or int(match[2]) != len(rows) - 1:
        raise TesseractError("Unrecognized Tesseract language inventory")
    names = language.split("+")
    if not set(names).issubset(rows[1:]):
        raise TesseractError("Requested Tesseract language is not installed")
    root = Path(match[1])
    digest = hashlib.sha256(f"mdwb.tesseract.v1\0{version}\0{language}\0".encode())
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


def _literal_markdown(output: bytes) -> str:
    """Keep text paragraphs without inventing source markers, links or headings."""
    text = output.decode("utf-8")
    if "\x00" in text:
        raise TesseractError("Invalid Tesseract text")
    text = "\n".join(line.strip() for line in text.splitlines()).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"&(?=[a-zA-Z0-9#]+;)", "&amp;", text)
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"([\\\[\]*_~|`])", r"\\\1", text)
    text = re.sub(r"^(#{1,6}|[-+=])(?=\s|$|[-=])", r"\\\1", text, flags=re.M)
    text = text.replace("$$", r"\$\$")
    text = re.sub(r"^(\d{1,9})([.)])(?=\s|$)", r"\1\\\2", text, flags=re.M)
    # GFM also turns bare URLs and addresses into links.
    text = re.sub(r"(?i)\b(https?|ftp)://", r"\1&#58;//", text)
    text = re.sub(r"(?i)\b(www)\.", r"\1&#46;", text)
    return text.replace("@", "&#64;")


async def recognize_tile(
    png: bytes,
    *,
    executable: str,
    language: str,
    timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (),
) -> str:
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
            output = await _command(
                binary, ("stdin", "stdout", "-l", language, "--dpi", "150"), inherited_fds, png
            )
            return await asyncio.to_thread(_literal_markdown, output)
    except TimeoutError:
        raise TesseractError("Tesseract recognition timed out") from None
    except (OSError, ValueError):
        raise TesseractError("Tesseract recognition failed") from None
