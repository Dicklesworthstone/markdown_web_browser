"""Local batch OCR using franken_ocr 0.10.0's schema-v1 CLI (upstream 8af3e325)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import shutil
import signal
import stat
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.ocr_client import OCRRequest


FOCR_VERSION = "0.10.0"
_MAX_BATCH_OUTPUT = 64 * 1024 * 1024
_MAX_MODEL_BYTES = 64 * 1024 * 1024 * 1024
_MODEL_SIDECARS = (
    "tokenizer.json",
    "qwen.tiktoken",
    "tokenizer_rhythm.json",
    "tokenizer_pitch.json",
    "tokenizer_lift.json",
    "tokenizer_note.json",
    "vocab.json",
    "merges.txt",
    "added_tokens.json",
    "tokenizer_config.json",
    "config.json",
    "generation_config.json",
    "preprocessor_config.json",
    "processor_config.json",
    "special_tokens_map.json",
)


class FocrError(RuntimeError):
    """The configured local backend could not supply a complete, verified batch."""


@dataclass(slots=True)
class FocrBatchResult:
    markdown_chunks: list[str]
    diagnostics: dict[str, object]


class FocrPartialError(FocrError):
    """An unambiguous batch report containing some fully decoded successes."""

    def __init__(self, message: str, successes: dict[int, str], diagnostics: dict[str, object]):
        super().__init__(message)
        self.successes = successes
        self.diagnostics = diagnostics


@dataclass(frozen=True, slots=True)
class FocrIdentity:
    """Content identity of the installed recognizer, never a claim about its accuracy."""

    fingerprint: str
    executable: str
    model: str
    model_id: str
    files: tuple[tuple[Path, tuple[int, ...] | None], ...] = field(repr=False)
    environment: dict[str, str] = field(repr=False)

    def verify(self) -> None:
        for path, expected in self.files:
            if _file_stamp(path) != expected:
                raise FocrError(
                    "focr installation changed during OCR; no new tiles can be checkpointed"
                )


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
    binary: str,
    args: list[str],
    cwd: Path | None,
    output_limit: int,
    *,
    inherited_fds: tuple[int, ...] = (),
    environment: dict[str, str] | None = None,
) -> tuple[int, bytes, str]:
    # Own the process even if cancellation races with its creation.
    spawning = asyncio.create_task(
        asyncio.create_subprocess_exec(
            binary,
            *args,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name == "posix",
            pass_fds=inherited_fds,
            env=environment,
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
        out, err = await asyncio.gather(
            _read_pipe(out_pipe, output_limit), _read_pipe(err_pipe, 4096)
        )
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
    *,
    executable: str | Path,
    timeout_seconds: float = 5.0,
    inherited_fds: tuple[int, ...] = (),
    environment: dict[str, str] | None = None,
) -> str:
    """Run the installed CLI, checking its machine-readable stdout version line."""
    try:
        async with asyncio.timeout(_timeout(timeout_seconds)):
            code, output, stderr = await _command(
                _resolve_binary(executable),
                ["--version"],
                None,
                1024,
                inherited_fds=inherited_fds,
                environment=environment,
            )
    except TimeoutError as exc:
        raise FocrError("focr version probe timed out") from exc
    if code:
        raise FocrError(f"focr version probe exited with code {code}: {stderr}")
    version = output.decode("utf-8", errors="replace").strip()
    if version != f"focr {FOCR_VERSION}":
        raise FocrError(f"Expected focr {FOCR_VERSION}, observed {version!r}")
    return FOCR_VERSION


def _file_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise FocrError(f"focr installation requires regular files: {path.name}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _installation_identity(
    binary: str,
    artifact: Path,
    model_id: str,
    environment: dict[str, str],
    stopped: threading.Event,
) -> FocrIdentity:
    """Hash weights, shards and every supported tokenizer sidecar, including absence."""
    files = [Path(binary), artifact]
    index_stamp = None
    if artifact.name.endswith(".safetensors.index.json"):
        index_stamp = _file_stamp(artifact)
        if index_stamp is None:
            raise FocrError("focr model index disappeared after preflight")
        with artifact.open("rb") as stream:
            payload = stream.read(16 * 1024 * 1024 + 1)
        if len(payload) > 16 * 1024 * 1024:
            raise FocrError("focr model shard index exceeds 16 MiB")
        try:
            index = json.loads(payload, object_pairs_hook=_unique_json_fields)
        except (ValueError, RecursionError) as exc:
            raise FocrError("focr model shard index is malformed") from exc
        weight_map = index.get("weight_map") if isinstance(index, dict) else None
        if not isinstance(weight_map, dict) or not weight_map:
            raise FocrError("focr model shard index has no weights")
        shards = set()
        for value in weight_map.values():
            if (
                not isinstance(value, str)
                or not value
                or Path(value).is_absolute()
                or ".." in Path(value).parts
            ):
                raise FocrError("focr model shard index contains an invalid shard path")
            shards.add(value)
        if len(shards) > 256:
            raise FocrError("focr model shard index exceeds 256 files")
        files.extend(artifact.parent / shard for shard in sorted(shards))
    required = set(files)
    files.extend(artifact.parent / name for name in _MODEL_SIDECARS)
    # Snapshot the subprocess environment, and bind all focr runtime switches.
    # This is transport inheritance, not an alternate application config loader.
    runtime = {
        key: value
        for key, value in environment.items()
        if key.startswith("FOCR_")
        or key
        in {
            "OMP_NUM_THREADS",
            "RAYON_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
        }
    }
    digest = hashlib.sha256(
        json.dumps(
            {
                "protocol": "mdwb.focr-installation.v1",
                "version": FOCR_VERSION,
                "model_id": model_id,
                "runtime": runtime,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )
    stamps = []
    total_bytes = 0
    for path in dict.fromkeys(files):
        if stopped.is_set():
            raise FocrError("focr identity check cancelled")
        before = _file_stamp(path)
        if path == artifact and index_stamp is not None and before != index_stamp:
            raise FocrError("focr shard index changed while computing checkpoint identity")
        digest.update(str(path).encode("utf-8", errors="surrogateescape") + b"\0")
        if before is None:
            if path in required:
                raise FocrError(f"focr installation file disappeared: {path.name}")
            digest.update(b"missing\0")
        else:
            total_bytes += before[2]
            if total_bytes > _MAX_MODEL_BYTES:
                raise FocrError("focr installation exceeds the 64 GiB checkpoint identity limit")
            digest.update(str(before[2]).encode() + b"\0")
            bytes_read = 0
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    if stopped.is_set():
                        raise FocrError("focr identity check cancelled")
                    bytes_read += len(chunk)
                    if bytes_read > before[2]:
                        raise FocrError(
                            "focr installation grew while computing checkpoint identity"
                        )
                    digest.update(chunk)
            if bytes_read != before[2]:
                raise FocrError("focr installation shrank while computing checkpoint identity")
            if _file_stamp(path) != before:
                raise FocrError("focr installation changed while computing checkpoint identity")
        stamps.append((path, before))
    identity = FocrIdentity(
        digest.hexdigest(), binary, str(artifact), model_id, tuple(stamps), environment
    )
    identity.verify()
    return identity


async def probe_focr_identity(
    *,
    executable: str | Path,
    model: str | Path,
    input_bytes: bytes,
    timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (),
) -> FocrIdentity:
    """Resolve with the real CLI's no-inference preflight, then attest its local files."""
    binary = _resolve_binary(executable)
    selected_model = str(model)
    if not selected_model.strip():
        raise FocrError("Configure a local focr model or installed model ID")
    if os.path.dirname(selected_model) or Path(selected_model).exists():
        selected_model = os.path.abspath(selected_model)
    environment = os.environ.copy()
    stopped = threading.Event()
    binary_stamp = _file_stamp(Path(binary))
    try:
        async with asyncio.timeout(_timeout(timeout_seconds)):
            await probe_focr_version(
                executable=binary,
                timeout_seconds=timeout_seconds,
                inherited_fds=inherited_fds,
                environment=environment,
            )
            with tempfile.TemporaryDirectory(prefix="mdwb-focr-check-") as directory:
                root = Path(directory)
                (root / "input.png").write_bytes(input_bytes)
                code, output, stderr = await _command(
                    binary,
                    [
                        "ocr",
                        "--check",
                        "--json",
                        "--model",
                        selected_model,
                        "input.png",
                    ],
                    root,
                    64 * 1024,
                    inherited_fds=inherited_fds,
                    environment=environment,
                )
                if code:
                    raise FocrError(f"focr model preflight exited with code {code}: {stderr}")
                try:
                    report = json.loads(output, object_pairs_hook=_unique_json_fields)
                except (ValueError, RecursionError) as exc:
                    raise FocrError("focr model preflight returned malformed JSON") from exc
                if (
                    not isinstance(report, dict)
                    or type(report.get("schema_version")) is not int
                    or report["schema_version"] != 1
                    or report.get("command") != "ocr.check"
                    or report.get("ok") is not True
                    or not isinstance(report.get("model"), dict)
                ):
                    raise FocrError("Unrecognized focr model preflight response")
                model_info = report["model"]
                if any(
                    not isinstance(model_info.get(key), str) or not model_info[key]
                    for key in ("id", "path")
                ):
                    raise FocrError("focr model preflight did not identify the installed model")
                artifact = Path(os.path.abspath(root / model_info["path"]))
                hashing = asyncio.create_task(
                    asyncio.to_thread(
                        _installation_identity,
                        binary,
                        artifact,
                        model_info["id"],
                        environment,
                        stopped,
                    )
                )
                try:
                    identity = await asyncio.shield(hashing)
                except asyncio.CancelledError:
                    stopped.set()
                    try:
                        await _settle(hashing)
                    except (FocrError, OSError):
                        pass
                    raise
                if _file_stamp(Path(binary)) != binary_stamp:
                    raise FocrError("focr executable changed during model preflight")
                return identity
    except TimeoutError as exc:
        raise FocrError("focr checkpoint identity probe timed out") from exc
    except OSError as exc:
        raise FocrError(f"focr checkpoint identity probe failed: {exc}") from exc


def _stage(root: Path, names: list[str], requests: Sequence[OCRRequest]) -> None:
    for name, request in zip(names, requests, strict=True):
        (root / name).write_bytes(request.tile_bytes)
    (root / "inputs.txt").write_text("\n".join(names) + "\n", encoding="utf-8")


def _verify_inputs(root: Path, names: list[str], requests: Sequence[OCRRequest]) -> None:
    for name, request in zip(names, requests, strict=True):
        path = root / name
        stamp = _file_stamp(path)
        if stamp is None or stamp[2] != len(request.tile_bytes):
            raise FocrError("focr input image changed during OCR")
        with path.open("rb") as stream:
            if stream.read(len(request.tile_bytes) + 1) != request.tile_bytes:
                raise FocrError("focr input image changed during OCR")


def _unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def validate_tile_diagnostics(value: object, tile_id: str) -> None:
    """Validate the native evidence retained with one complete Markdown row."""
    if not isinstance(value, dict) or set(value) != {"decode_mode", "tile"}:
        raise FocrError("Invalid focr tile diagnostics")
    mode = value["decode_mode"]
    tile = value["tile"]
    if (mode is not None and not isinstance(mode, str)) or not isinstance(tile, dict):
        raise FocrError("Invalid focr decode diagnostics")
    if tile.get("tile_id") != tile_id or not set(tile) <= {
        "tile_id",
        "seconds",
        "finish_reason",
        "warnings",
    }:
        raise FocrError("Invalid focr diagnostic tile identity")
    if "seconds" in tile and (
        type(tile["seconds"]) not in (int, float)
        or not math.isfinite(tile["seconds"])
        or tile["seconds"] < 0
    ):
        raise FocrError("Invalid focr tile timing")
    if "finish_reason" in tile and tile["finish_reason"] != "stop":
        raise FocrError("Incomplete focr tile diagnostics")
    if "warnings" in tile and (
        not isinstance(tile["warnings"], list)
        or any(not isinstance(warning, dict) for warning in tile["warnings"])
    ):
        raise FocrError("Invalid focr tile warnings")


def _parse_batch(
    payload: bytes, names: list[str], requests: Sequence[OCRRequest], model: str
) -> FocrBatchResult:
    try:
        report = json.loads(payload, object_pairs_hook=_unique_json_fields)
    except (ValueError, RecursionError) as exc:
        raise FocrError("focr returned malformed batch JSON") from exc
    if (
        not isinstance(report, dict)
        or type(report.get("schema_version")) is not int
        or report["schema_version"] != 1
        or report.get("command") != "ocr-batch"
    ):
        raise FocrError("Unrecognized focr ocr-batch response")
    rows = report.get("results")
    if (
        type(report.get("count")) is not int
        or report["count"] != len(names)
        or not isinstance(rows, list)
        or len(rows) > len(names)
    ):
        raise FocrError("focr returned an incomplete or stopped batch")
    by_name = {}
    for row in rows:
        image = row.get("image") if isinstance(row, dict) else None
        if not isinstance(image, str) or image in by_name:
            raise FocrError("focr returned a missing or duplicate image identity")
        by_name[image] = row
    if not by_name.keys() <= set(names):
        raise FocrError("focr returned unexpected image identities")
    successes = {}
    telemetry = []
    failures = []
    for index, (name, request) in enumerate(zip(names, requests, strict=True)):
        row = by_name.get(name)
        if row is None:
            failures.append(f"{request.tile_id}: missing result")
            continue
        if (
            row.get("ok") is not True
            or row.get("error") is not None
            or not isinstance(row.get("markdown"), str)
        ):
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
        successes[index] = row["markdown"]
        tile_diagnostics = {
            "tile_id": request.tile_id,
            **{key: row[key] for key in ("seconds", "finish_reason", "warnings") if key in row},
        }
        validate_tile_diagnostics(
            {"decode_mode": report.get("decode_mode"), "tile": tile_diagnostics}, request.tile_id
        )
        telemetry.append(tile_diagnostics)
    diagnostics = {
        "cli_version": FOCR_VERSION,
        "schema_version": 1,
        "decode_mode": report.get("decode_mode"),
        "requested_model": model,
        "tile_count": len(names),
        "tiles": telemetry,
    }
    if failures or report.get("stopped") is not None:
        sample = "; ".join(failures[:5])
        reason = (
            "incomplete or stopped batch; "
            if report.get("stopped") is not None or len(rows) != len(names)
            else ""
        )
        raise FocrPartialError(
            f"focr {reason}failed {len(failures)} of {len(names)} tiles: {sample}",
            successes,
            diagnostics,
        )
    return FocrBatchResult([successes[index] for index in range(len(names))], diagnostics)


async def run_focr_batch(
    *,
    requests: Sequence[OCRRequest],
    executable: str | Path,
    model: str | Path,
    timeout_seconds: float,
    inherited_fds: tuple[int, ...] = (),
    identity: FocrIdentity | None = None,
) -> FocrBatchResult:
    """Load the local model once for all tiles. Input IDs stay outside filesystem paths."""
    binary = identity.executable if identity else _resolve_binary(executable)
    selected_model = str(model)
    if not selected_model.strip():
        raise FocrError("Configure a local focr model or installed model ID")
    if not requests:
        raise FocrError("focr requires at least one input image")
    if len({r.tile_id for r in requests}) != len(requests):
        raise FocrError("focr tile IDs must be unique")
    if os.path.dirname(selected_model) or Path(selected_model).exists():
        selected_model = os.path.abspath(selected_model)
    if identity is not None:
        selected_model = identity.model
    names = [f"tile-{i:06d}.png" for i in range(len(requests))]
    try:
        async with asyncio.timeout(_timeout(timeout_seconds)):
            if identity is None:
                await probe_focr_version(
                    executable=binary,
                    timeout_seconds=timeout_seconds,
                    inherited_fds=inherited_fds,
                )
            else:
                await asyncio.to_thread(identity.verify)
            with tempfile.TemporaryDirectory(prefix="mdwb-focr-") as directory:
                root = Path(directory)
                staging = asyncio.create_task(asyncio.to_thread(_stage, root, names, requests))
                try:
                    await asyncio.shield(staging)
                except asyncio.CancelledError:
                    await _settle(staging)
                    raise
                code, output, stderr = await _command(
                    binary,
                    [
                        "ocr-batch",
                        "--json",
                        "--model",
                        selected_model,
                        "--inputs-from",
                        "inputs.txt",
                    ],
                    root,
                    _MAX_BATCH_OUTPUT,
                    inherited_fds=inherited_fds,
                    environment=identity.environment if identity else None,
                )
                if identity is not None:
                    checking = asyncio.create_task(
                        asyncio.to_thread(_verify_inputs, root, names, requests)
                    )
                    try:
                        await asyncio.shield(checking)
                    except asyncio.CancelledError:
                        try:
                            await _settle(checking)
                        except (FocrError, OSError):
                            pass
                        raise
            if identity is not None:
                await asyncio.to_thread(identity.verify)
            try:
                result = await asyncio.to_thread(
                    _parse_batch, output, names, requests, selected_model
                )
            except FocrPartialError as exc:
                if code:
                    raise FocrPartialError(
                        f"focr exited with code {code}: {exc}. {stderr}".rstrip(),
                        exc.successes,
                        exc.diagnostics,
                    ) from exc
                raise
            except FocrError as exc:
                if code:
                    raise FocrError(
                        f"focr exited with code {code}: {exc}. {stderr}".rstrip()
                    ) from exc
                raise
            if code:
                raise FocrError(
                    f"focr exited with code {code}: {stderr or 'no diagnostic on stderr'}"
                )
            return result
    except TimeoutError as exc:
        raise FocrError("focr OCR batch timed out") from exc
    except OSError as exc:
        raise FocrError(f"focr input/output failed: {exc}") from exc
