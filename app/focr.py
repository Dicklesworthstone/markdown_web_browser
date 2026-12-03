"""Local batch OCR using franken_ocr 0.10.0's schema-v1 CLI (upstream 8af3e325)."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import signal
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.ocr_client import OCRRequest


FOCR_VERSION = "0.10.0"
_MAX_BATCH_OUTPUT = 64 * 1024 * 1024


class FocrError(RuntimeError):
    """The configured local backend could not supply a complete, verified batch."""


@dataclass(slots=True)
class FocrBatchResult:
    markdown_chunks: list[str]
    diagnostics: dict[str, object]


def _resolve_binary(executable: str | Path) -> str:
    binary = shutil.which(str(executable))
    if not binary:
        raise FocrError(f"focr executable unavailable: {executable}")
    return os.path.abspath(binary)


async def _read_pipe(pipe: asyncio.StreamReader, limit: int) -> tuple[bytes, bool]:
    data = bytearray()
    overflow = False
    while chunk := await pipe.read(64 * 1024):
        remaining = limit - len(data)
        data.extend(chunk[:remaining])
        overflow |= len(chunk) > remaining
    return bytes(data), overflow


async def _settle[T](task: asyncio.Task[T]) -> T:
    """Wait through repeated cancellation during cleanup. The caller re-raises cancellation."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def _command(
    binary: str, args: list[str], cwd: Path | None, output_limit: int,
    *, inherited_fds: tuple[int, ...] = (),
) -> tuple[int, bytes, str]:
    # Own the process even if cancellation races with its creation.
    spawning = asyncio.create_task(
        asyncio.create_subprocess_exec(
            binary, *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name == "posix",
            pass_fds=inherited_fds,
        )
    )
    cancelled = False
    try:
        proc = await asyncio.shield(spawning)
    except asyncio.CancelledError:
        cancelled = True
        try:
            proc = await _settle(spawning)
        except OSError as exc:
            raise asyncio.CancelledError from exc
    except OSError as exc:
        raise FocrError(f"focr could not start: {exc}") from exc

    out_pipe, err_pipe = proc.stdout, proc.stderr
    assert out_pipe is not None and err_pipe is not None

    async def collect() -> tuple[int, tuple[bytes, bool], tuple[bytes, bool]]:
        out, err = await asyncio.gather(_read_pipe(out_pipe, output_limit), _read_pipe(err_pipe, 4096))
        return await proc.wait(), out, err

    reading = asyncio.create_task(collect())
    try:
        if cancelled:
            raise asyncio.CancelledError
        code, (stdout, overflow), (stderr, _) = await asyncio.shield(reading)
    except asyncio.CancelledError:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        await _settle(reading)
        raise
    if overflow:
        raise FocrError(f"focr output exceeded {output_limit} bytes")
    return code, stdout, stderr.decode("utf-8", errors="replace").strip()


def _timeout(seconds: float) -> float:
    if not math.isfinite(seconds) or seconds <= 0:
        raise FocrError("focr timeout must be finite and positive")
    return seconds


async def probe_focr_version(
    *, executable: str | Path, timeout_seconds: float = 5.0,
    inherited_fds: tuple[int, ...] = (),
) -> str:
    """Run the installed CLI, checking its machine-readable stdout version line."""
    try:
        async with asyncio.timeout(_timeout(timeout_seconds)):
            code, output, stderr = await _command(
                _resolve_binary(executable), ["--version"], None, 1024,
                inherited_fds=inherited_fds,
            )
    except TimeoutError as exc:
        raise FocrError("focr version probe timed out") from exc
    if code:
        raise FocrError(f"focr version probe exited with code {code}: {stderr}")
    version = output.decode("utf-8", errors="replace").strip()
    if version != f"focr {FOCR_VERSION}":
        raise FocrError(f"Expected focr {FOCR_VERSION}, observed {version!r}")
    return FOCR_VERSION


def _stage(root: Path, names: list[str], requests: Sequence[OCRRequest]) -> None:
    for name, request in zip(names, requests, strict=True):
        (root / name).write_bytes(request.tile_bytes)
    (root / "inputs.txt").write_text("\n".join(names) + "\n", encoding="utf-8")


def _parse_batch(
    payload: bytes, names: list[str], requests: Sequence[OCRRequest], model: str
) -> FocrBatchResult:
    try:
        report = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        raise FocrError("focr returned malformed batch JSON") from exc
    if (not isinstance(report, dict) or type(report.get("schema_version")) is not int
        or report["schema_version"] != 1 or report.get("command") != "ocr-batch"):
        raise FocrError("Unrecognized focr ocr-batch response")
    rows = report.get("results")
    if (report.get("stopped") is not None or type(report.get("count")) is not int
        or report["count"] != len(names) or not isinstance(rows, list) or len(rows) != len(names)):
        raise FocrError("focr returned an incomplete or stopped batch")
    by_name = {}
    for row in rows:
        image = row.get("image") if isinstance(row, dict) else None
        if not isinstance(image, str) or image in by_name:
            raise FocrError("focr returned a missing or duplicate image identity")
        by_name[image] = row
    if by_name.keys() != set(names):
        raise FocrError("focr returned unexpected image identities")
    chunks = []
    telemetry = []
    failures = []
    for name, request in zip(names, requests, strict=True):
        row = by_name[name]
        if row.get("ok") is not True or row.get("error") is not None or not isinstance(row.get("markdown"), str):
            # A batch may exit 0 on mixed success and include partial Markdown on failure.
            reason = str(row.get("error") or "invalid result")[:400]
            failures.append(f"{request.tile_id}: {reason}")
            continue
        if "finish_reason" in row and row["finish_reason"] != "stop":
            # Schema v1 can return ok=true on a token-limit stop. This is the
            # whole decode's reason, not a per-page marker such as "eos".
            # Models without a decode report legitimately omit this field.
            reason = repr(row["finish_reason"])[:100]
            failures.append(f"{request.tile_id}: incomplete or invalid finish_reason {reason}")
            continue
        chunks.append(row["markdown"])
        telemetry.append({"tile_id": request.tile_id, **{
            key: row[key] for key in ("seconds", "finish_reason", "warnings") if key in row
        }})
    if failures:
        sample = "; ".join(failures[:5])
        raise FocrError(f"focr failed {len(failures)} of {len(names)} tiles: {sample}")
    return FocrBatchResult(chunks, {
        "cli_version": FOCR_VERSION, "schema_version": 1, "decode_mode": report.get("decode_mode"),
        "requested_model": model, "tile_count": len(names), "tiles": telemetry,
    })


async def run_focr_batch(
    *, requests: Sequence[OCRRequest], executable: str | Path, model: str | Path,
    timeout_seconds: float, inherited_fds: tuple[int, ...] = (),
) -> FocrBatchResult:
    """Load the local model once for all tiles. Input IDs stay outside filesystem paths."""
    binary = _resolve_binary(executable)
    selected_model = str(model)
    if not selected_model.strip():
        raise FocrError("Configure a local focr model or installed model ID")
    if not requests:
        raise FocrError("focr requires at least one input image")
    if len({r.tile_id for r in requests}) != len(requests):
        raise FocrError("focr tile IDs must be unique")
    if os.path.dirname(selected_model) or Path(selected_model).exists():
        selected_model = os.path.abspath(selected_model)
    names = [f"tile-{i:06d}.png" for i in range(len(requests))]
    try:
        async with asyncio.timeout(_timeout(timeout_seconds)):
            await probe_focr_version(
                executable=binary, timeout_seconds=timeout_seconds, inherited_fds=inherited_fds
            )
            with tempfile.TemporaryDirectory(prefix="mdwb-focr-") as directory:
                root = Path(directory)
                staging = asyncio.create_task(asyncio.to_thread(_stage, root, names, requests))
                try:
                    await asyncio.shield(staging)
                except asyncio.CancelledError:
                    await _settle(staging)
                    raise
                code, output, stderr = await _command(binary, [
                    "ocr-batch", "--json", "--model", selected_model, "--inputs-from", "inputs.txt"
                ], root, _MAX_BATCH_OUTPUT, inherited_fds=inherited_fds)
            try:
                result = await asyncio.to_thread(_parse_batch, output, names, requests, selected_model)
            except FocrError as exc:
                if code:
                    raise FocrError(f"focr exited with code {code}: {exc}. {stderr}".rstrip()) from exc
                raise
            if code:
                raise FocrError(f"focr exited with code {code}: {stderr or 'no diagnostic on stderr'}")
            return result
    except TimeoutError as exc:
        raise FocrError("focr OCR batch timed out") from exc
    except OSError as exc:
        raise FocrError(f"focr input/output failed: {exc}") from exc
