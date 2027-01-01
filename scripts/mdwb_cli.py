#!/usr/bin/env python3
"""Minimal mdwb CLI for interacting with the capture API (demo)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from urllib.parse import quote, urlsplit, urlunsplit
import math
import os
import shutil
import re
import shlex
import stat
import subprocess
import tempfile
import time
from collections import Counter, deque
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ContextManager,
    Generator,
    Iterable,
    Mapping,
    NoReturn,
    Literal,
    Optional,
    Sequence,
    TextIO,
    Tuple,
)

import httpx
import sys
import typer
from decouple import Config as DecoupleConfig, RepositoryEmpty, RepositoryEnv
from rich.console import Console
from rich.table import Table
import zstandard as zstd

from scripts.run_server import app as server_cli
from app import config_root
from app.schemas import CaptureMode, CapturePriority, uses_pdf_capture

if TYPE_CHECKING:
    from app.settings import Settings


class _DefaultTimeout:
    """Distinguish an omitted timeout from explicitly disabling timeouts."""


_DEFAULT_TIMEOUT = _DefaultTimeout()
_CAPTURE_MODE_HELP = (
    "All read web pages and PDFs, except pdf, which takes only PDFs and starts no browser. "
    "auto looks for a PDF before it starts one."
)

_TyperOptionInfo: Any | None
_TyperOptionInfo: Any = None
try:  # pragma: no cover - typer internals
    from typer.models import OptionInfo as _TyperOptionInfo
except ImportError:  # pragma: no cover - fallback when typer internals move
    pass

console = Console()
cli = typer.Typer(help="Interact with the Markdown Web Browser API")
cli.add_typer(server_cli, name="serve")
demo_cli = typer.Typer(help="Demo commands hitting the built-in /jobs/demo endpoints.")
cli.add_typer(demo_cli, name="demo")
jobs_cli = typer.Typer(help="Job utilities (events/watch/replay).")
cli.add_typer(jobs_cli, name="jobs")
crawls_cli = typer.Typer(help="List, inspect, export, and cancel durable crawls.")
cli.add_typer(crawls_cli, name="crawls")
batches_cli = typer.Typer(help="List, inspect, and cancel durable batches.")
cli.add_typer(batches_cli, name="batches")
resume_cli = typer.Typer(help="Inspect resume state (done_flags/work_index).")
cli.add_typer(resume_cli, name="resume")
jobs_replay_cli = typer.Typer(help="Replay helpers (manifest, future inputs).")
jobs_cli.add_typer(jobs_replay_cli, name="replay")
jobs_embeddings_cli = typer.Typer(help="Embeddings utilities (search, future helpers).")
jobs_cli.add_typer(jobs_embeddings_cli, name="embeddings")
jobs_artifacts_cli = typer.Typer(help="Download manifests/markdown/links for jobs.")
jobs_cli.add_typer(jobs_artifacts_cli, name="artifacts")
jobs_webhooks_cli = typer.Typer(help="Manage job webhooks.")
jobs_cli.add_typer(jobs_webhooks_cli, name="webhooks")
warnings_cli = typer.Typer(help="Warning/blocklist log helpers.")
cli.add_typer(warnings_cli, name="warnings")

admin_cli = typer.Typer(help="Operational/admin actions: stats, prune, cache-clear.")
cli.add_typer(admin_cli, name="admin")

beads_cli = typer.Typer(help="Bead (issue) helpers: health snapshots, weekly reports.")
cli.add_typer(beads_cli, name="beads")

profiles_cli = typer.Typer(help="Import and inspect owner-scoped saved browser logins.")
cli.add_typer(profiles_cli, name="profiles")

OutputFormat = Literal["json", "toon"]


def _profile_public_metadata(value: Any) -> dict[str, Any]:
    """Keep credential-bearing or malformed API fields out of command output."""
    from app.schemas import validate_profile_id

    if not isinstance(value, dict):
        raise ValueError("Invalid profile metadata")
    profile_id = value["id"]
    if not isinstance(profile_id, str):
        raise ValueError("Invalid profile identifier")
    validate_profile_id(profile_id)
    revision = value["revision"]
    if (
        not isinstance(revision, str)
        or len(revision) != 64
        or any(c not in "0123456789abcdef" for c in revision)
    ):
        raise ValueError("Invalid profile revision")
    updated_at = value["updated_at"]
    datetime.fromisoformat(updated_at)
    counts = {key: value[key] for key in ("cookie_count", "origin_count")}
    if any(type(count) is not int or count < 0 for count in counts.values()):
        raise ValueError("Invalid profile counts")
    return {"id": profile_id, "revision": revision, "updated_at": updated_at, **counts}


def _profile_command_error(code: str, message: str, json_output: bool) -> NoReturn:
    if json_output:
        typer.echo(json.dumps({"error": {"code": code, "message": message}}))
    else:
        typer.echo(message, err=True)
    raise typer.Exit(1)


def _profile_api_request(
    method: str,
    path: str,
    *,
    api_base: str | None,
    json_output: bool,
    payload: dict[str, Any] | None = None,
) -> Any:
    try:
        with _client_ctx(_resolve_settings(api_base)) as client:
            response = client.request(method, path, json=payload)
            response.raise_for_status()
            result = response.json()
        if path == "/profiles":
            return {"profiles": [_profile_public_metadata(item) for item in result["profiles"]]}
        return _profile_public_metadata(result)
    except httpx.HTTPStatusError as exc:
        messages = {
            401: "Sign in with a valid API key to manage saved logins.",
            403: "This request is not allowed for the current account.",
            404: "Saved login not found for this account.",
            409: "Profile changed or already exists; inspect its revision before replacing it.",
            413: "Profile storage state exceeds the 2 MiB limit.",
            422: "Invalid profile ID, revision, or Playwright storage state.",
            503: "Saved login storage is temporarily unavailable.",
        }
        _profile_command_error(
            f"http_{exc.response.status_code}",
            messages.get(
                exc.response.status_code,
                f"Profile request failed (HTTP {exc.response.status_code}).",
            ),
            json_output,
        )
    except httpx.RequestError:
        _profile_command_error("unavailable", "Could not reach the profile API.", json_output)
    except (ValueError, TypeError, KeyError):
        _profile_command_error(
            "invalid_response", "The API returned invalid profile metadata.", json_output
        )


def _print_profile_metadata(result: dict[str, Any], json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    rows = result.get("profiles", [result])
    if not rows:
        typer.echo("No saved logins. Import Playwright storage state with mdwb profiles import.")
    for row in rows:
        typer.echo(
            f"{row['id']}: {row['cookie_count']} cookies, {row['origin_count']} origins; updated {row['updated_at']}"
        )
        typer.echo(f"  revision: {row['revision']}")


@profiles_cli.command("list")
def profiles_list(
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """List this account's saved login metadata, without credentials."""
    result = _profile_api_request("GET", "/profiles", api_base=api_base, json_output=json_output)
    _print_profile_metadata(result, json_output)


@profiles_cli.command("show")
def profiles_show(
    profile_id: str = typer.Argument(...),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Inspect the revision needed to replace a saved login."""
    result = _profile_api_request(
        "GET",
        f"/profiles/{quote(profile_id, safe='')}",
        api_base=api_base,
        json_output=json_output,
    )
    _print_profile_metadata(result, json_output)


@profiles_cli.command("import")
def profiles_import(
    profile_id: str = typer.Argument(...),
    state_file: Path = typer.Argument(
        ..., help="Playwright storage-state JSON, including cookies and origins."
    ),
    expected_revision: Optional[str] = typer.Option(
        None, "--expected-revision", help="Current SHA-256 required to replace an existing login."
    ),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Create a saved login, or replace exactly the revision you inspected."""
    from app.profiles import MAX_PROFILE_STATE_BYTES
    from app.schemas import validate_profile_id

    try:
        validate_profile_id(profile_id)
        if expected_revision is not None and (
            len(expected_revision) != 64
            or any(c not in "0123456789abcdef" for c in expected_revision)
        ):
            raise ValueError
        with state_file.expanduser().open("rb") as handle:
            encoded = handle.read(MAX_PROFILE_STATE_BYTES + 1)
        if len(encoded) > MAX_PROFILE_STATE_BYTES:
            _profile_command_error(
                "too_large", "Profile storage state exceeds the 2 MiB limit.", json_output
            )
        state = json.loads(encoded)
        if not isinstance(state, dict):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        _profile_command_error(
            "invalid_input",
            "Use a valid profile ID, revision, and readable Playwright storage-state JSON file.",
            json_output,
        )
    result = _profile_api_request(
        "PUT",
        f"/profiles/{quote(profile_id, safe='')}",
        api_base=api_base,
        json_output=json_output,
        payload={"storage_state": state, "expected_revision": expected_revision},
    )
    _print_profile_metadata(result, json_output)


@dataclass(frozen=True)
class _Check:
    """One doctor result. ``ok`` is None for something optional that isn't there."""

    name: str
    ok: bool | None
    detail: str
    fix: str | None = None


async def _check_browser(settings: Settings) -> _Check:
    from playwright.async_api import Error as PlaywrightError, async_playwright

    from app.capture import _launch_browser

    browser_settings = settings.browser
    try:
        async with async_playwright() as playwright:
            browser, channel, _ = await _launch_browser(
                playwright,
                browser_settings.playwright_channel,
                expected_build=browser_settings.cft_version,
                transport=browser_settings.browser_transport,
                executable=browser_settings.cft_executable,
                fontconfig_file=browser_settings.fontconfig_file,
            )
            version = browser.version
            await browser.close()
    except (PlaywrightError, OSError, RuntimeError, ValueError) as exc:
        return _Check(
            "Browser",
            False,
            str(exc).strip().splitlines()[0],
            "Run the installer again, or set CFT_EXECUTABLE to this Chrome for Testing build.",
        )
    return _Check("Browser", True, f"{channel} {version} starts and draws text")


async def _check_ocr(settings: Settings) -> _Check:
    """Read a generated image the way a capture does, including any provider request."""
    from io import BytesIO

    from PIL import Image, ImageDraw, ImageFont

    from app.ocr_client import OCRRequest, healthcheck_ocr_backend, submit_tiles

    started = time.perf_counter()
    fix = "Install it, for example with: sudo apt-get install tesseract-ocr"
    if settings.ocr.local_engine:
        health = await healthcheck_ocr_backend(settings=settings)
        engine, error = settings.ocr.backend, None if health.healthy else health.detail
        if engine == "focr":
            fix = "Check MDWB_FOCR_EXECUTABLE and MDWB_FOCR_MODEL."
    else:
        fix = (
            "Check OLMOCR_SERVER, OLMOCR_API_KEY and OCR_LOCAL_URL. To read pages on this machine "
            "instead, install Tesseract and set MDWB_OCR_BACKEND=tesseract."
        )
        image = Image.new("RGB", (480, 128), "white")
        ImageDraw.Draw(image).text(
            (24, 28),
            "INVOICE 7319",
            fill="black",
            font=ImageFont.load_default(size=42),
        )
        png = BytesIO()
        image.save(png, format="PNG")
        engine, error = settings.ocr.model, None
        try:
            result = await submit_tiles(
                requests=[OCRRequest("doctor", png.getvalue())], settings=settings
            )
            engine = f"{engine} ({result.backend.backend_id})"
            if "7319" not in result.markdown_chunks[0]:
                error = "The engine answered but did not read the test image."
        except Exception as exc:  # A diagnosis reports whatever would have failed the capture.
            root: BaseException = exc
            while root.__cause__ is not None:
                root = root.__cause__
            status = (
                f" {root.response.status_code}" if isinstance(root, httpx.HTTPStatusError) else ""
            )
            error = f"{exc} ({type(root).__name__}{status})"
    if error is not None:
        return _Check("OCR", False, f"{engine}: {error}", fix)
    return _Check(
        "OCR", True, f"{engine} read the test image in {time.perf_counter() - started:.1f} s"
    )


async def _check_exports(settings: Settings) -> _Check:
    from app.rendering import FMD_VERSION, INSTALL_FMD, ExportError, check_exports

    try:
        await check_exports(settings.rendering)
    except ExportError as exc:
        missing = exc.code == "renderer_unavailable"
        return _Check(
            "Exports",
            None if missing else False,
            f"HTML and PDF export are off; to turn them on: {INSTALL_FMD}" if missing else str(exc),
            None if missing else f"Run: {INSTALL_FMD} (and leave MDWB_FMD_EXECUTABLE at fmd)",
        )
    return _Check("Exports", True, f"fmd {FMD_VERSION} made an HTML page and a PDF")


def _server_address(settings: APISettings) -> str:
    """The API address without credentials or query, safe to print."""
    parts = urlsplit(settings.base_url)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def _check_server(settings: APISettings) -> _Check:
    address = _server_address(settings)
    try:
        httpx.get(f"{settings.base_url.rstrip('/')}/health", timeout=3).raise_for_status()
    except (httpx.HTTPError, httpx.InvalidURL):
        return _Check("Server", None, f"none at {address}; start one with: mdwb serve")
    return _Check("Server", True, f"running at {address}")


def _check_machine(ocr_policy: str | None) -> list[_Check]:
    import asyncio
    import logging

    # The result line names the cause; the log would repeat it for every retry.
    logging.basicConfig(level=logging.ERROR)

    async def machine() -> list[_Check]:
        try:
            # Importing the settings already evaluates them.
            from app.ocr_policy import settings_for_policy
            from app.settings import get_settings

            settings = settings_for_policy(get_settings(), ocr_policy)
        except ValueError as exc:
            return [_Check("Settings", False, str(exc), "Correct the value in .env or the option.")]
        return [
            await _check_browser(settings),
            await _check_ocr(settings),
            await _check_exports(settings),
        ]

    return [*asyncio.run(machine()), _check_server(_load_env_settings())]


@cli.command()
def doctor(
    ocr_policy: Optional[str] = typer.Option(
        None, "--ocr-policy", help="Check this OCR policy instead of the configured one."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print the checks as JSON."),
) -> None:
    """Check that this machine can capture, read and export pages.

    Starts the browser, reads a small test image and renders a test document. A
    hosted OCR provider receives that one image. Exits 1 if a check fails.
    """
    checks = _check_machine(ocr_policy)
    ok = all(check.ok is not False for check in checks)
    if json_output:
        typer.echo(json.dumps({"ok": ok, "checks": [asdict(check) for check in checks]}))
    else:
        for check in checks:
            mark = {True: "✓", False: "✗", None: "-"}[check.ok]
            typer.echo(f"{mark} {check.name:<8} {check.detail}")
            if check.fix:
                typer.echo(f"  {'':<8} {check.fix}")
        typer.echo(
            "This machine can capture pages."
            if ok
            else "Fix the lines marked ✗, then run: mdwb doctor"
        )
    if not ok:
        raise typer.Exit(1)


@cli.command("export")
def export_capture(
    job_id: str = typer.Argument(..., help="Completed capture job identifier."),
    out: Path = typer.Option(..., "--out", help="Save the verified document to this path."),
    export_format: str = typer.Option("html", "--format", help="Document format: html or pdf."),
    markdown_sha256: Optional[str] = typer.Option(
        None, "--markdown-sha256", help="Require this captured revision."
    ),
    api_base: Optional[str] = typer.Option(None, "--api-base", help="Override API base URL."),
    timeout: float = typer.Option(65.0, "--timeout", min=1, max=600),
    json_output: bool = typer.Option(
        False, "--json", help="Print the receipt and saved path as JSON."
    ),
) -> None:
    """Export captured Markdown to standalone HTML or PDF using server-side fmd."""
    from app.rendering import ExportRequest, ExportResponse

    try:
        request = ExportRequest.model_validate(
            {"format": export_format, "markdown_sha256": markdown_sha256}
        )
    except ValueError as exc:
        raise typer.BadParameter("Use --format html or pdf and a valid SHA-256 revision.") from exc
    try:
        with _client_ctx(_resolve_settings(api_base), timeout=timeout) as client:
            response = client.post(
                f"/jobs/{quote(job_id, safe='')}/exports",
                json=request.model_dump(exclude_none=True),
            )
            response.raise_for_status()
            receipt = ExportResponse.model_validate(response.json())
            if receipt.job_id != job_id or receipt.format != export_format:
                raise ValueError("Export receipt identifies a different capture or format.")
            if markdown_sha256 is not None and receipt.source_sha256 != markdown_sha256:
                raise ValueError("Export receipt identifies a different Markdown revision.")
            # Construct the continuation locally; an API-supplied URL cannot
            # redirect this download (or its credentials) to another host.
            path = f"/jobs/{quote(job_id, safe='')}/exports/{export_format}"
            target = out.expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="mdwb-export-", dir=target.parent) as temporary:
                staged = Path(temporary) / "document"
                digest = hashlib.sha256()
                size = 0
                with client.stream(
                    "GET",
                    path,
                    params={
                        "markdown_sha256": receipt.source_sha256,
                        "download": "true",
                    },
                ) as download:
                    download.raise_for_status()
                    with staged.open("wb") as handle:
                        for chunk in download.iter_bytes():
                            size += len(chunk)
                            if size > receipt.size_bytes:
                                raise ValueError("Downloaded export exceeds the receipt size.")
                            digest.update(chunk)
                            handle.write(chunk)
                if size != receipt.size_bytes or digest.hexdigest() != receipt.sha256:
                    raise ValueError("Downloaded export does not match its SHA-256 receipt.")
                staged.replace(target)
        if json_output:
            typer.echo(
                json.dumps({**receipt.model_dump(), "saved_to": str(target)}, ensure_ascii=False)
            )
        else:
            typer.echo(f"Saved {export_format.upper()} to {target} ({receipt.size_bytes} bytes)")
            for warning in receipt.warnings:
                typer.echo(f"Export warning: {warning}", err=True)
    except httpx.HTTPStatusError as exc:
        typer.echo(_agent_http_error(exc.response)["message"], err=True)
        raise typer.Exit(1) from exc
    except httpx.RequestError as exc:
        typer.echo(f"Export request failed ({type(exc).__name__}).", err=True)
        raise typer.Exit(1) from exc
    except (ValueError, OSError) as exc:
        typer.echo(f"Could not save a verified export: {exc}", err=True)
        raise typer.Exit(1) from exc


def _resolve_output_format(
    json_output: bool, format_option: Optional[str]
) -> Optional[OutputFormat]:
    """Resolve output format with precedence: CLI flag > MWB_OUTPUT_FORMAT > TOON_DEFAULT_FORMAT > default.

    Args:
        json_output: If True, treat as --json flag (returns "json")
        format_option: Explicit --format value from CLI

    Returns:
        Output format ("json" or "toon") or None if no machine format requested
    """
    # CLI flag has highest precedence
    if format_option is not None:
        normalized = format_option.strip().lower()
        if normalized in {"json", "toon"}:
            return "json" if normalized == "json" else "toon"
        raise typer.BadParameter("format must be 'json' or 'toon'")

    # --json flag
    if json_output:
        return "json"

    # Check environment variables in order of precedence
    config = _load_cli_config()
    env_format = config("MWB_OUTPUT_FORMAT", default="").strip().lower()
    if env_format in {"json", "toon"}:
        return "json" if env_format == "json" else "toon"

    env_format = config("TOON_DEFAULT_FORMAT", default="").strip().lower()
    if env_format in {"json", "toon"}:
        return "json" if env_format == "json" else "toon"

    return None


def _toon_available() -> bool:
    return shutil.which("tru") is not None


def _encode_toon(payload: str) -> str:
    result = subprocess.run(
        ["tru", "--encode"], input=payload, text=True, capture_output=True, check=True
    )
    return result.stdout


def _emit_machine_payload(
    data: Any, *, output_format: OutputFormat, show_stats: bool = False
) -> None:
    """Emit data in the specified machine-readable format.

    Args:
        data: Data to serialize
        output_format: "json" or "toon"
        show_stats: If True, print token savings comparison to stderr
    """
    json_payload = json.dumps(data, indent=2)
    json_bytes = len(json_payload.encode("utf-8"))

    if output_format == "json":
        # Show potential TOON savings if stats requested
        if show_stats and _toon_available():
            try:
                toon_payload = _encode_toon(json_payload)
                toon_bytes = len(toon_payload.encode("utf-8"))
                savings = 100 - (toon_bytes * 100 // json_bytes) if json_bytes > 0 else 0
                typer.echo(
                    f"[mdwb-toon] JSON: {json_bytes} bytes, TOON would be: {toon_bytes} bytes ({savings}% potential savings)",
                    err=True,
                )
            except subprocess.CalledProcessError:
                typer.echo(
                    f"[mdwb-toon] JSON: {json_bytes} bytes (TOON unavailable for comparison)",
                    err=True,
                )
        elif show_stats:
            typer.echo(
                f"[mdwb-toon] JSON: {json_bytes} bytes (TOON unavailable for comparison)", err=True
            )
        console.print_json(data=data)
        return

    # TOON format
    if not _toon_available():
        typer.echo("warning: tru not available, falling back to JSON", err=True)
        if show_stats:
            typer.echo(f"[mdwb-toon] JSON: {json_bytes} bytes (TOON unavailable)", err=True)
        console.print_json(data=data)
        return
    try:
        toon_payload = _encode_toon(json_payload)
    except subprocess.CalledProcessError:
        typer.echo("warning: tru --encode failed, falling back to JSON", err=True)
        if show_stats:
            typer.echo(f"[mdwb-toon] JSON: {json_bytes} bytes (TOON encoding failed)", err=True)
        console.print_json(data=data)
        return

    # Show stats for TOON mode
    if show_stats:
        toon_bytes = len(toon_payload.encode("utf-8"))
        savings = 100 - (toon_bytes * 100 // json_bytes) if json_bytes > 0 else 0
        typer.echo(
            f"[mdwb-toon] JSON: {json_bytes} bytes, TOON: {toon_bytes} bytes ({savings}% savings)",
            err=True,
        )

    if not toon_payload.endswith("\n"):
        toon_payload += "\n"
    sys.stdout.write(toon_payload)


@dataclass
class APISettings:
    base_url: str
    api_key: Optional[str]
    warning_log_path: Path


def _load_cli_config() -> DecoupleConfig:
    """Read CLI configuration through decouple, including environment-only use."""
    env_path = config_root() / ".env"
    repository = RepositoryEnv(str(env_path)) if env_path.is_file() else RepositoryEmpty()
    return DecoupleConfig(repository)


def _load_env_settings() -> APISettings:
    config = _load_cli_config()
    return APISettings(
        base_url=config("API_BASE_URL", default="http://localhost:8000"),
        api_key=config("MDWB_API_KEY", default=None),
        warning_log_path=config_root() / config("WARNING_LOG_PATH", default="ops/warnings.jsonl"),
    )


def _resolve_settings(override_base: Optional[str]) -> APISettings:
    settings = _load_env_settings()
    if override_base:
        settings.base_url = override_base
    return settings


def _auth_headers(settings: APISettings) -> dict[str, str]:
    headers: dict[str, str] = {
        "User-Agent": "mdwb (+https://github.com/Dicklesworthstone/markdown_web_browser)"
    }
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
        headers["X-API-Key"] = settings.api_key
    return headers


class _PatientClient(httpx.Client):
    """Wait when the server refuses a request for now and says for how long.

    It answers 429 before it does any work, so a request of any kind can be sent again.
    Following two captures at once needs more than a key's default 60 requests per minute.
    """

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        # Commands that share a key compete for the next free request, so the
        # request's own timeout ends the waiting, not a number of attempts.
        patience = request.extensions.get("timeout", {}).get("read") or 60
        while True:
            response = super().send(request, **kwargs)
            asked = response.headers.get("Retry-After", "")
            if (
                response.status_code != 429
                or not asked.isdecimal()
                or not isinstance(request.stream, httpx.ByteStream)
            ):
                return response
            delay = max(1, int(asked))
            patience -= delay
            if patience < 0:
                return response
            response.close()
            time.sleep(delay)


def _client(
    settings: APISettings,
    http2: bool = True,
    *,
    timeout: httpx.Timeout | float | None | _DefaultTimeout = _DEFAULT_TIMEOUT,
) -> httpx.Client:
    if isinstance(timeout, _DefaultTimeout):
        effective_timeout: httpx.Timeout | float | None = httpx.Timeout(
            connect=10.0,
            read=60.0,
            write=30.0,
            pool=10.0,
        )
    else:
        effective_timeout = timeout

    api_url = httpx.URL(settings.base_url)
    api_origin = (api_url.scheme, api_url.host, api_url.port)
    api_path = api_url.path.rstrip("/")

    def scope_credentials(request: httpx.Request) -> None:
        """Check every outgoing request, including redirects, before sending credentials."""
        target = request.url
        same_origin = (target.scheme, target.host, target.port) == api_origin
        under_api_path = target.path == api_path or target.path.startswith(api_path + "/")
        if same_origin and under_api_path:
            request.headers.update(_auth_headers(settings))
        else:
            request.headers.pop("Authorization", None)
            request.headers.pop("X-API-Key", None)

    return _PatientClient(
        base_url=settings.base_url,
        timeout=effective_timeout,
        http2=http2,
        headers=_auth_headers(settings),
        event_hooks={"request": [scope_credentials]},
    )


def _client_ctx(
    settings: APISettings,
    *,
    http2: bool = True,
    timeout: httpx.Timeout | float | None | _DefaultTimeout = _DEFAULT_TIMEOUT,
) -> ContextManager[httpx.Client]:
    @contextmanager
    def _ctx() -> Generator[httpx.Client]:
        client = _client(settings, http2=http2, timeout=timeout)
        try:
            yield client
        finally:
            client.close()

    return _ctx()


def _client_ctx_or_shared(
    shared: httpx.Client | None,
    settings: APISettings,
    *,
    http2: bool = True,
    timeout: httpx.Timeout | float | None | _DefaultTimeout = _DEFAULT_TIMEOUT,
) -> ContextManager[httpx.Client]:
    if shared is not None:
        return nullcontext(shared)
    return _client_ctx(settings, http2=http2, timeout=timeout)


def _admission_key(value: str | None) -> str:
    """Keys are opaque operation identities, not authentication credentials."""
    if value is None:
        return "mdwb-" + uuid4().hex
    if not isinstance(value, str) or re.fullmatch(r"[!-~]{1,200}", value) is None:
        raise ValueError(
            "Idempotency keys must contain 1–200 visible ASCII characters without spaces."
        )
    return value


def _resume_admission_key(root: Path, api_base: str, request: Mapping[str, Any]) -> str:
    """Recover one logical resume operation without retaining credentials."""
    endpoint = urlsplit(api_base)
    if endpoint.scheme.lower() not in {"http", "https"} or not endpoint.hostname:
        raise ValueError("API base must be an absolute HTTP or HTTPS URL.")
    host = endpoint.hostname.encode("idna").decode("ascii").lower()
    if ":" in host:
        host = f"[{host}]"
    port = endpoint.port
    scheme = endpoint.scheme.lower()
    if port is not None and port != (443 if scheme == "https" else 80):
        host += f":{port}"
    # Userinfo, query tokens and fragments never enter a resume identity.
    api = urlunsplit((scheme, host, endpoint.path.rstrip("/"), "", ""))
    identity = {
        "schema": "mdwb.cli-admission.v1",
        "operation": "POST /jobs",
        "api_base": api,
        "resume_root": str(root.resolve()),
        "request": dict(request),
    }
    digest = hashlib.sha256(
        json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return "mdwb-resume-v1-" + digest


def _post_job_admission(
    client: httpx.Client,
    path: str,
    *,
    payload: Mapping[str, Any],
    idempotency_key: str,
) -> httpx.Response:
    """Retry only keyed admissions, at most three transport attempts.

    This requires the server's durable Idempotency-Key contract. Other mutation
    requests retain their existing behavior, and HTTP refusals are never retried.
    """
    headers = {"Idempotency-Key": idempotency_key}
    for delay in (0.25, 0.5):
        try:
            return client.post(path, json=payload, headers=headers)
        except httpx.TransportError:
            time.sleep(delay)
    return client.post(path, json=payload, headers=headers)


def _uncertain_admission_message(idempotency_key: str) -> str:
    return (
        "Could not confirm job admission. Retry the same command with "
        f"--idempotency-key {shlex.quote(idempotency_key)} to recover the same job."
    )


def _resume_hash(identifier: str) -> str:
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:32]


class ResumeManager:
    """Tracks completed inputs via done_flags + optional work_index CSV."""

    def __init__(
        self,
        root: Path,
        *,
        index_path: Optional[Path] = None,
        done_dir: Optional[Path] = None,
    ) -> None:
        self.root = root
        self.index_path = index_path or (root / "work_index_list.csv.zst")
        self.done_dir = done_dir or (root / "done_flags")
        self._index_cache: dict[str, set[str]] | None = None
        self._done_cache: set[str] | None = None
        self._done_entries_cache: dict[str, str | None] | None = None

    def status(self) -> tuple[int, Optional[int]]:
        mapping = self._load_index()
        done_hashes = self._done_hashes()
        if mapping is None:
            return len(done_hashes), None
        total = sum(len(entries) for entries in mapping.values())
        done = sum(len(mapping.get(h, ())) for h in done_hashes if h in mapping)
        missing = len([h for h in done_hashes if h not in mapping])
        done += missing
        total += missing
        return done, total

    def list_entries(self, limit: Optional[int] = None) -> list[str]:
        return self.list_completed_entries(limit)

    def list_completed_entries(self, limit: Optional[int] = None) -> list[str]:
        mapping = self._load_index()
        done_hashes = self._done_hashes()
        done_entries = self._done_entries()
        if mapping:
            completed: list[str] = []
            for group_hash, entries in mapping.items():
                if group_hash not in done_hashes:
                    continue
                completed.extend(sorted(entries))
            placeholders: list[str] = []
            for hash_value in sorted(done_hashes):
                if hash_value in mapping:
                    continue
                entry_value = done_entries.get(hash_value)
                placeholders.append(entry_value or f"hash:{hash_value}")
            all_entries = completed + placeholders
        else:

            def _sort_key(item: tuple[str, str | None]) -> tuple[int, str]:
                hash_value, entry_value = item
                if entry_value:
                    return (0, entry_value)
                return (1, hash_value)

            ordered = sorted(done_entries.items(), key=_sort_key)
            all_entries = [entry or f"hash:{hash_value}" for hash_value, entry in ordered]
        if limit is not None and limit > 0:
            return all_entries[:limit]
        return all_entries

    def list_pending_entries(self, limit: Optional[int] = None) -> list[str]:
        mapping = self._load_index()
        if not mapping:
            return []
        done_hashes = self._done_hashes()
        pending: list[str] = []
        for group_hash in sorted(mapping.keys()):
            if group_hash in done_hashes:
                continue
            pending.extend(sorted(mapping[group_hash]))
            if limit is not None and limit > 0 and len(pending) >= limit:
                return pending[:limit]
        if limit is not None and limit > 0:
            return pending[:limit]
        return pending

    def is_complete(self, entry: str) -> bool:
        group_hash = _resume_hash(entry)
        if group_hash not in self._done_hashes():
            return False
        mapping = self._load_index()
        if mapping is None:
            return True
        entries = mapping.get(group_hash)
        if not entries:
            return True
        return entry in entries

    def mark_complete(self, entry: str) -> None:
        group_hash = _resume_hash(entry)
        self.done_dir.mkdir(parents=True, exist_ok=True)
        flag = self.done_dir / f"done_{group_hash}.flag"
        if not flag.exists():
            payload = {"timestamp": datetime.now(timezone.utc).isoformat(), "entry": entry}
            flag.write_text(json.dumps(payload), encoding="utf-8")
            self._done_cache = None
            self._done_entries_cache = None

    def _done_hashes(self) -> set[str]:
        if self._done_cache is not None:
            return self._done_cache
        hashes: set[str] = set()
        entries: dict[str, str | None] = {}
        if self.done_dir.exists():
            for child in self.done_dir.iterdir():
                if not child.is_file():
                    continue
                name = child.name
                if name.startswith("done_") and name.endswith(".flag"):
                    hash_value = name[len("done_") : -len(".flag")]
                    hashes.add(hash_value)
                    entries.setdefault(hash_value, self._read_flag_entry(child))
        self._done_cache = hashes
        self._done_entries_cache = entries
        return hashes

    def _done_entries(self) -> dict[str, str | None]:
        if self._done_entries_cache is None:
            self._done_hashes()
        return self._done_entries_cache or {}

    def _read_flag_entry(self, flag_path: Path) -> str | None:
        try:
            raw = flag_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not raw:
            return None
        if raw.startswith("{"):
            try:
                payload = json.loads(raw)
                entry = payload.get("entry")
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()
            except json.JSONDecodeError:
                return None
            return None
        lines = raw.splitlines()
        if len(lines) >= 2:
            candidate = lines[1].strip()
            return candidate or None
        return None

    def _load_index(self) -> dict[str, set[str]] | None:
        if self._index_cache is not None:
            return self._index_cache
        if not self.index_path.exists():
            return None
        mapping: dict[str, set[str]] = {}
        try:
            dctx = zstd.ZstdDecompressor()
            with self.index_path.open("rb") as compressed:
                with dctx.stream_reader(compressed) as reader:
                    with io.TextIOWrapper(
                        reader, encoding="utf-8", errors="replace"
                    ) as text_stream:
                        csv_reader = csv.reader(text_stream)
                        for row in csv_reader:
                            if not row:
                                continue
                            group_hash, *entries = row
                            cleaned = {value for value in entries if value}
                            if cleaned:
                                mapping[group_hash] = cleaned
        except Exception as exc:  # pragma: no cover - best effort guard
            console.print(f"[yellow]Resume index unreadable[/]: {exc}")
            return None
        self._index_cache = mapping
        return mapping


class _ProgressMeter:
    def __init__(self) -> None:
        self._start = time.monotonic()
        self._last_print: tuple[int | None, int | None] | None = None

    def describe(self, done: int | None, total: int | None) -> str | None:
        if done is None and total is None:
            return None
        key = (done, total)
        if self._last_print == key:
            return None
        self._last_print = key
        parts: list[str] = []
        if total and total > 0 and done is not None:
            pct = min(max(done / total * 100, 0.0), 100.0)
            parts.append(f"{pct:5.1f}%")
        rate = None
        elapsed = max(time.monotonic() - self._start, 1e-6)
        if done is not None and done > 0:
            rate = done / elapsed
        if rate is not None and done is not None and total is not None and total > done:
            remaining = (total - done) / rate
            parts.append(f"ETA {_format_duration_short(remaining)}")
        elif rate is not None and total is not None and done is not None and total == done:
            parts.append("ETA 0s")
        if not parts:
            return None
        return "(" + ", ".join(parts) + ")"


def _format_duration_short(seconds: float) -> str:
    seconds = max(0, int(seconds))
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


@resume_cli.command("status")
def resume_status(
    root: Path = typer.Option(
        Path("."), "--root", "-r", help="Resume root containing done_flags/work_index."
    ),
    limit: int = typer.Option(10, min=0, help="Maximum entries to display (0 = unlimited)."),
    pending: bool = typer.Option(
        False, "--pending/--no-pending", help="Also list pending entries (from work_index)."
    ),
    json_output: bool = typer.Option(
        False, "--json/--no-json", help="Emit JSON instead of tables."
    ),
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        help="Emit json or toon output (env: MWB_OUTPUT_FORMAT, TOON_DEFAULT_FORMAT).",
    ),
    stats: bool = typer.Option(
        False, "--stats", help="Show token savings comparison (JSON vs TOON bytes)."
    ),
) -> None:
    """Inspect the completion state tracked by --resume."""

    root = root.resolve()
    manager = ResumeManager(root)
    review_dir = root / "done_flags_review"
    index_mapping = manager._load_index() or {}
    done_entries = manager._done_entries()
    if index_mapping:
        orphan_flags = sorted(
            hash_value for hash_value in manager._done_hashes() if hash_value not in index_mapping
        )
    else:
        orphan_flags = sorted(hash_value for hash_value, entry in done_entries.items() if not entry)
    if orphan_flags:
        review_dir.mkdir(parents=True, exist_ok=True)
        for hash_value in orphan_flags:
            flag_path = manager.done_dir / f"done_{hash_value}.flag"
            marker = review_dir / f"{hash_value}.flag"
            if flag_path.exists() and not marker.exists():
                marker.write_text(flag_path.read_text(), encoding="utf-8")
    orphan_count = len(orphan_flags)
    done, total = manager.status()
    entry_limit = None if limit == 0 else limit
    completed_entries = manager.list_completed_entries(entry_limit)
    resolved_format = _resolve_output_format(json_output, output_format)
    pending_entries = (
        manager.list_pending_entries(entry_limit) if pending or resolved_format else []
    )
    data = {
        "root": str(manager.root),
        "done_dir": str(manager.done_dir),
        "index_path": str(manager.index_path),
        "done": done,
        "total": total,
        "entries": completed_entries,
        "completed_entries": completed_entries,
        "pending_entries": pending_entries,
        "orphan_flag_count": orphan_count,
        "orphan_flag_hashes": orphan_flags,
        "orphan_flag_review_dir": str(review_dir),
    }
    if resolved_format:
        _emit_machine_payload(data, output_format=resolved_format, show_stats=stats)
        return

    table = Table("Field", "Value", title="Resume Status")
    table.add_row("Root", data["root"])
    table.add_row("done_flags", data["done_dir"])
    table.add_row("index", data["index_path"])
    table.add_row("Completed", str(done))
    table.add_row("Total", "?" if total is None else str(total))
    console.print(table)
    if completed_entries:
        console.print(
            f"Completed entries ({len(completed_entries)})"
            f" (limit={'all' if entry_limit is None else entry_limit}):"
        )
        for entry in completed_entries:
            console.print(f"- {entry}")
    else:
        console.print("[dim]No resume entries recorded yet.[/]")
    if orphan_count:
        console.print(
            f"[yellow]{orphan_count} orphan done flag(s) copied to {review_dir} for audit.[/]"
        )
    if pending:
        if pending_entries:
            console.print(
                f"Pending entries ({len(pending_entries)})"
                f" (limit={'all' if entry_limit is None else entry_limit}):"
            )
            for entry in pending_entries:
                console.print(f"- {entry}")
        else:
            console.print("[dim]No pending entries recorded (index required).[/]")


def _print_job(job: dict) -> None:
    manifest = job.get("manifest")
    sweep_row = "-"
    validation_row = "-"
    if isinstance(manifest, dict):
        sweep_row = _format_sweep_summary(
            {
                "sweep_stats": manifest.get("sweep_stats"),
                "overlap_match_ratio": manifest.get("overlap_match_ratio"),
            }
        )
        validation_row = _format_validation_summary(manifest.get("validation_failures"))
    table = Table("Field", "Value", title=f"Job {job.get('id', 'unknown')}")
    for key in ("state", "url", "progress", "manifest", "warnings", "blocklist_hits"):
        value = job.get(key)
        if isinstance(value, (dict, list)):
            value = json.dumps(value, indent=2)
        table.add_row(key, str(value))
    if sweep_row != "-":
        table.add_row("sweep", sweep_row)
    if validation_row != "-":
        table.add_row("validation", validation_row)
    console.print(table)
    seam_payload = _resolve_seam_data(manifest if isinstance(manifest, dict) else None, job)
    if seam_payload:
        _print_seam_markers(seam_payload)
    else:
        _print_seam_marker_counts(job.get("seam_marker_count"), job.get("seam_hash_count"))


def _print_ocr_metrics(manifest: dict[str, Any], *, output_format: Optional[OutputFormat]) -> None:
    batches = manifest.get("ocr_batches") or []
    quota = manifest.get("ocr_quota") or {}
    autotune = manifest.get("ocr_autotune") or {}
    seam_markers = manifest.get("seam_markers") or []
    seam_marker_events = manifest.get("seam_marker_events") or []
    if output_format:
        _emit_machine_payload(
            {
                "batches": batches,
                "quota": quota,
                "autotune": autotune,
                "seam_markers": seam_markers,
                "seam_marker_events": seam_marker_events,
            },
            output_format=output_format,
        )
        return

    if quota:
        quota_table = Table("Limit", "Used", "Threshold", "Warning", title="OCR Quota")
        threshold = quota.get("threshold_ratio", 0)
        quota_table.add_row(
            str(quota.get("limit", "—")),
            str(quota.get("used", "—")),
            f"{float(threshold) * 100:.0f}%",
            "⚠" if quota.get("warning_triggered") else "—",
        )
        console.print(quota_table)

    _print_ocr_autotune(autotune)

    table = Table(
        "Tile IDs",
        "Latency (ms)",
        "Status",
        "Attempts",
        "Request ID",
        "Payload (bytes)",
        title="OCR Batches",
    )
    if not batches:
        table.add_row("—", "—", "—", "—", "—", "—")
    else:
        for batch in batches:
            tile_ids = ", ".join(batch.get("tile_ids", []))
            table.add_row(
                tile_ids or "—",
                str(batch.get("latency_ms", "—")),
                str(batch.get("status_code", "—")),
                str(batch.get("attempts", "—")),
                batch.get("request_id") or "—",
                str(batch.get("payload_bytes", "—")),
            )
    console.print(table)
    _print_seam_markers(seam_markers)


def _print_links(links: Iterable[dict]) -> None:
    table = Table("Text", "Href", "Domain", "Source", "Δ", "Target", "Rel", title="Links")
    for row in links:
        rel_tokens = row.get("rel")
        if isinstance(rel_tokens, (list, tuple)):
            rel_value = ", ".join(str(token) for token in rel_tokens if token)
        else:
            rel_value = row.get("rel", "") or ""
        table.add_row(
            row.get("text", ""),
            row.get("href", ""),
            row.get("domain", ""),
            row.get("source", ""),
            row.get("delta", ""),
            row.get("target", ""),
            rel_value,
        )
    console.print(table)


def _print_ocr_autotune(autotune: Mapping[str, Any] | None) -> None:
    if not autotune:
        console.print("[dim]No OCR concurrency telemetry recorded yet.[/]")
        return
    summary = Table("Metric", "Value", title="OCR Concurrency Autotune")
    summary.add_row("Initial", str(autotune.get("initial_limit", "—")))
    summary.add_row("Peak", str(autotune.get("peak_limit", "—")))
    summary.add_row("Final", str(autotune.get("final_limit", "—")))
    summary.add_row(
        "Events", str(len(autotune.get("events") or []) or autotune.get("event_count", 0))
    )
    console.print(summary)
    events = autotune.get("events") or []
    if not isinstance(events, list) or not events:
        return
    event_table = Table("Δ", "Reason", "Status", "Latency", title="Recent Autotune Events")
    for entry in events[-5:][::-1]:
        if not isinstance(entry, Mapping):
            continue
        event_table.add_row(
            f"{entry.get('previous_limit', '—')}→{entry.get('new_limit', '—')}",
            str(entry.get("reason", "—")),
            str(entry.get("status_code", "—")),
            f"{entry.get('latency_ms', '—')} ms",
        )
    console.print(event_table)


def _print_webhooks(records: Iterable[dict[str, Any]]) -> None:
    rows = list(records)
    if not rows:
        console.print("[dim]No webhooks registered yet.[/]")
        return
    table = Table("URL", "Events", "Created", title="Webhooks")
    for row in rows:
        events = row.get("events") or []
        pretty_events = ", ".join(events) if events else "DONE, FAILED"
        created = row.get("created_at", "—")
        table.add_row(str(row.get("url", "—")), pretty_events, str(created))
    console.print(table)


def _parse_vector_input(vector: str | None, vector_file: Path | None) -> list[float]:
    """Parse embedding vector from inline JSON/whitespace or a file."""

    raw = None
    source = "--vector"
    if vector_file is not None:
        source = "--vector-file"
        raw = vector_file.read_text(encoding="utf-8")
    elif vector is not None:
        raw = vector
    if raw is None:
        raise typer.BadParameter("Provide --vector or --vector-file", param_hint="--vector")

    raw = raw.strip()
    if not raw:
        raise typer.BadParameter("Vector input is empty", param_hint=source)

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    else:
        if isinstance(parsed, list):
            try:
                return [float(value) for value in parsed]
            except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
                raise typer.BadParameter(
                    "Vector list must contain numbers", param_hint=source
                ) from exc

    parts = raw.replace(",", " ").split()
    if not parts:
        raise typer.BadParameter("Vector input is empty", param_hint=source)
    try:
        return [float(part) for part in parts]
    except ValueError as exc:  # pragma: no cover - defensive
        raise typer.BadParameter("Vector input must be numeric", param_hint=source) from exc


def _print_embedding_matches(total_sections: int, matches: Iterable[dict[str, Any]]) -> None:
    table = Table("Section", "Tiles", "Similarity", "Distance", title="Embedding Matches")
    for match in matches:
        tile_start = match.get("tile_start")
        tile_end = match.get("tile_end")
        if tile_start is None and tile_end is None:
            tile_range = "—"
        else:
            start = tile_start if tile_start is not None else "?"
            end = tile_end if tile_end is not None else "?"
            tile_range = f"{start}–{end}"
        similarity = match.get("similarity")
        distance = match.get("distance")
        table.add_row(
            str(match.get("section_id", "—")),
            tile_range,
            f"{similarity:.3f}" if isinstance(similarity, (int, float)) else str(similarity),
            f"{distance:.3f}" if isinstance(distance, (int, float)) else str(distance),
        )
    console.print(table)
    console.print(f"[dim]Total sections indexed: {total_sections}[/]")


def _parse_event_hooks(values: Optional[list[str]]) -> dict[str, list[str]]:
    hooks: dict[str, list[str]] = {}
    if not values:
        return hooks
    for spec in values:
        if "=" not in spec:
            raise typer.BadParameter("Use EVENT=COMMAND syntax for --on", param_hint="--on")
        event, command = spec.split("=", 1)
        event = event.strip()
        command = command.strip()
        if not event or not command:
            raise typer.BadParameter("EVENT=COMMAND entries must be non-empty", param_hint="--on")
        hooks.setdefault(event, []).append(command)
    return hooks


def _trigger_event_hooks(entry: Mapping[str, Any], hooks: Optional[dict[str, list[str]]]) -> None:
    if not hooks:
        return
    event_name = entry.get("event")
    if not isinstance(event_name, str):
        if "snapshot" in entry:
            event_name = "snapshot"
        else:
            return

    commands: list[str] = []
    commands.extend(hooks.get(event_name, []))

    if event_name == "snapshot":
        snapshot = entry.get("snapshot")
        if isinstance(snapshot, dict):
            state = snapshot.get("state")
            if isinstance(state, str):
                commands.extend(hooks.get(f"state:{state}", []))
    elif event_name == "state":
        payload = entry.get("payload")
        if isinstance(payload, str) and payload:
            commands.extend(hooks.get(f"state:{payload}", []))
        elif isinstance(payload, Mapping):
            state = payload.get("state")
            if isinstance(state, str):
                commands.extend(hooks.get(f"state:{state}", []))

    commands.extend(hooks.get("*", []))

    if not commands:
        return

    for command in commands:
        _run_hook(command, event_name, entry)


def _run_hook(command: str, event_name: str, payload: Mapping[str, Any]) -> None:
    env = os.environ.copy()
    env["MDWB_EVENT_NAME"] = shlex.quote(event_name)
    try:
        payload_str = json.dumps(payload)
    except Exception:  # pragma: no cover - defensive
        payload_str = str(payload)
    env["MDWB_EVENT_PAYLOAD"] = shlex.quote(payload_str)

    try:
        subprocess.run(command, shell=True, check=False, env=env)
    except Exception as exc:  # pragma: no cover - defensive
        console.print(f"[yellow]Hook command '{command}' failed: {exc}[/]")


def _iter_sse(response: httpx.Response) -> Iterable[Tuple[str, str]]:
    event = "message"
    data_lines: list[str] = []
    for line in response.iter_lines():
        if not line:
            if data_lines:
                yield event, "\n".join(data_lines)
            event = "message"
            data_lines = []
            continue
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
    if data_lines:
        yield event, "\n".join(data_lines)


_TERMINAL_STATES = {"DONE", "FAILED", "CANCELLED"}
# Keep-alives, provisional tile text and telemetry are for programs that read --raw.
_RAW_ONLY_EVENTS = {"heartbeat", "markdown-reset", "markdown-chunk", "ocr_telemetry"}


def _stream_job(
    job_id: str,
    settings: APISettings,
    *,
    raw: bool,
    hooks: Optional[dict[str, list[str]]] = None,
    on_terminal: Optional[Callable[[str, dict[str, Any] | None], None]] = None,
    progress_meter: _ProgressMeter | None = None,
    client: httpx.Client | None = None,
    watch: bool = False,
) -> None:
    with _client_ctx_or_shared(client, settings, timeout=None) as active_client:
        with active_client.stream("GET", f"/jobs/{job_id}/stream") as response:
            response.raise_for_status()
            for event, payload in _iter_sse(response):
                data = _parse_json_payload(payload)
                entry = {"event": event, "payload": payload if data is None else data}
                if raw:
                    typer.echo(
                        json.dumps(entry, ensure_ascii=False) if watch else f"{event}\t{payload}"
                    )
                else:
                    formatted = payload
                    if event == "progress" and progress_meter and isinstance(data, dict):
                        formatted = _format_progress_text(data, meter=progress_meter) or payload
                    _log_event(event, formatted)
                if hooks:
                    _trigger_event_hooks(entry, hooks)
                if event in {"gap", "error"}:
                    _event_feed_error(job_id, data)
                if event == "state" and (watch or on_terminal):
                    state = payload.strip().upper()
                    if state in _TERMINAL_STATES:
                        if on_terminal:
                            on_terminal(state, None)
                        return


def _event_feed_error(job_id: str, detail: Any) -> NoReturn:
    code = (
        detail.get("code", "event-feed-error") if isinstance(detail, dict) else "event-feed-error"
    )
    typer.echo(
        f"{code}: event history interrupted. Inspect /jobs/{job_id} before resuming.", err=True
    )
    raise typer.Exit(1)


def _iter_event_lines(
    job_id: str,
    settings: APISettings,
    *,
    cursor: str | None,
    follow: bool,
    interval: float,
    client: httpx.Client | None = None,
    after: int | None = None,
):
    params = {"since": cursor} if cursor else {}
    if after is not None:
        params["after"] = str(after)
    with nullcontext(client) if client is not None else _client_ctx(settings) as active_client:
        if not follow:
            response = active_client.get(f"/jobs/{job_id}/events.json", params=params)
            if response.status_code == 409:
                _event_feed_error(job_id, response.json().get("detail"))
            response.raise_for_status()
            for entry in response.json()["events"]:
                yield json.dumps(entry, ensure_ascii=False)
            return

        connected = False
        while True:
            try:
                with active_client.stream(
                    "GET", f"/jobs/{job_id}/events", params=params
                ) as response:
                    if response.status_code == 409:
                        response.read()
                        _event_feed_error(job_id, response.json().get("detail"))
                    if connected and response.status_code in {404, 405, 406, 501}:
                        _event_feed_error(job_id, {"code": "event-feed-unavailable"})
                    response.raise_for_status()
                    connected = True
                    for line in response.iter_lines():
                        if not line:
                            continue
                        entry = _parse_json_payload(line)
                        if isinstance(entry, dict):
                            event = entry.get("event")
                            if event in {"gap", "error"}:
                                yield line
                                _event_feed_error(job_id, entry)
                            sequence = entry.get("sequence")
                            if type(sequence) is int:
                                if after is not None and sequence <= after:
                                    continue
                                after = sequence
                                params = {"after": str(sequence)}
                            elif after is None and event != "heartbeat":
                                cursor = _cursor_from_line(line, cursor)
                                if cursor:
                                    params["since"] = cursor
                        yield line
            except httpx.TransportError:
                if not connected:
                    raise
            time.sleep(interval)


def _watch_job_events(
    job_id: str,
    settings: APISettings,
    *,
    cursor: str | None,
    follow: bool,
    interval: float,
    output: TextIO,
    client: httpx.Client | None = None,
    after: int | None = None,
) -> None:
    for line in _iter_event_lines(
        job_id,
        settings,
        cursor=cursor,
        follow=follow,
        interval=interval,
        client=client,
        after=after,
    ):
        output.write(line + "\n")
        output.flush()


def _watch_job_events_pretty(
    job_id: str,
    settings: APISettings,
    *,
    cursor: str | None,
    follow: bool,
    interval: float,
    raw: bool,
    hooks: Optional[dict[str, list[str]]] = None,
    client: httpx.Client | None = None,
    progress_meter: _ProgressMeter | None = None,
    on_terminal: Optional[Callable[[str, dict[str, Any] | None], None]] = None,
    after: int | None = None,
) -> None:
    for line in _iter_event_lines(
        job_id,
        settings,
        cursor=cursor,
        follow=follow,
        interval=interval,
        client=client,
        after=after,
    ):
        entry = _parse_json_payload(line)
        if isinstance(entry, dict):
            _trigger_event_hooks(entry, hooks)

        if raw:
            typer.echo(line)
        elif not isinstance(entry, dict):
            console.print(line)
        elif entry.get("event") in _RAW_ONLY_EVENTS:
            pass
        elif entry.get("event") == "dom_assist":
            _print_dom_assist_event(entry)
        elif entry.get("event") == "seams":
            _print_seam_event(entry)
        elif isinstance(entry.get("snapshot"), dict):
            # on_terminal reports the error of a capture that is followed to its end.
            _render_snapshot(
                entry["snapshot"], meter=progress_meter, show_error=not (follow and on_terminal)
            )
        else:
            console.print_json(data=entry)

        snapshot = entry.get("snapshot") if isinstance(entry, dict) else None
        if follow and isinstance(snapshot, dict):
            state = str(snapshot.get("state", "")).upper()
            if state in _TERMINAL_STATES:
                if on_terminal:
                    on_terminal(state, snapshot)
                return


SAVED_COPY_NOTICE = (
    "This is a saved copy, up to 24 hours old. Use --no-cache to load the page again."
)


def _exit_unless_captured(state: str, snapshot: dict[str, Any] | None) -> None:
    """End a command that waited for a capture the way the capture ended."""
    if state == "DONE":
        return
    error = (snapshot or {}).get("error")
    typer.echo(f"Capture {state.lower()}{f': {error}' if error else '.'}", err=True)
    if state == "FAILED":
        typer.echo("If every capture fails, run this on the server: mdwb doctor", err=True)
    raise typer.Exit(1)


def _watch_events_with_fallback(
    job_id: str,
    settings: APISettings,
    *,
    cursor: str | None,
    follow: bool,
    interval: float,
    raw: bool,
    hooks: Optional[dict[str, list[str]]] = None,
    on_terminal: Optional[Callable[[str, dict[str, Any] | None], None]] = None,
    progress_meter: _ProgressMeter | None = None,
    client: httpx.Client | None = None,
    after: int | None = None,
) -> None:
    """Stream `/jobs/{id}/events`, falling back to SSE when unavailable."""

    try:
        _watch_job_events_pretty(
            job_id,
            settings,
            cursor=cursor,
            follow=follow,
            interval=interval,
            raw=raw,
            hooks=hooks,
            client=client,
            after=after,
            progress_meter=progress_meter,
            on_terminal=on_terminal,
        )
    except httpx.HTTPStatusError as exc:
        if (
            not follow
            or cursor
            or after is not None
            or exc.response.status_code not in {404, 405, 406, 501}
        ):
            raise
        typer.echo("Events endpoint unavailable; falling back to SSE stream.", err=True)
        _stream_job(
            job_id,
            settings,
            raw=raw,
            hooks=hooks,
            on_terminal=on_terminal,
            progress_meter=progress_meter,
            client=client,
            watch=True,
        )


def _render_snapshot(
    snapshot: dict[str, Any], *, meter: _ProgressMeter | None = None, show_error: bool = True
) -> None:
    state = snapshot.get("state")
    if state:
        _log_event("state", str(state))
    profile_id = snapshot.get("profile_id")
    if profile_id:
        _log_event("log", f"profile: {profile_id}")
    if snapshot.get("cache_hit"):
        _log_event("log", "cache: hit")
    progress = snapshot.get("progress")
    if isinstance(progress, dict):
        text = _format_progress_text(progress, meter=meter)
        if text:
            _log_event("progress", text)
    manifest_path = snapshot.get("manifest_path")
    if manifest_path:
        _log_event("log", f"manifest: {manifest_path}")
    manifest = snapshot.get("manifest")
    if isinstance(manifest, dict):
        warnings = manifest.get("warnings")
        if warnings:
            _log_event("warnings", json.dumps(warnings))
        blocklist_hits = manifest.get("blocklist_hits")
        if blocklist_hits:
            blocklist_summary = _format_blocklist(blocklist_hits)
            if blocklist_summary != "-":
                _log_event("log", f"blocklist: {blocklist_summary}")
        sweep_summary = _format_sweep_summary(
            {
                "sweep_stats": manifest.get("sweep_stats"),
                "overlap_match_ratio": manifest.get("overlap_match_ratio"),
            }
        )
        if sweep_summary != "-":
            _log_event("log", f"sweep: {sweep_summary}")
        validation_summary = _format_validation_summary(manifest.get("validation_failures"))
        if validation_summary != "-":
            _log_event("log", f"validation: {validation_summary}")
    seam_data = _resolve_seam_data(manifest if isinstance(manifest, dict) else None, snapshot)
    seam_summary = _format_seam_log_summary(seam_data)
    if seam_summary != "-":
        _log_event("log", f"seams: {seam_summary}")
    error = snapshot.get("error")
    if error and show_error:
        _log_event("log", json.dumps({"error": error}))


@cli.command()
def fetch(
    url: str = typer.Argument(..., help="URL to capture"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    capture_mode: CaptureMode = typer.Option(
        "screenshot", "--capture-mode", help=_CAPTURE_MODE_HELP
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="Browser profile identifier"),
    ocr_policy: Optional[str] = typer.Option(None, "--ocr-policy", help="OCR policy/model id"),
    priority: CapturePriority = typer.Option(
        "normal", "--priority", help="Redis queue for this capture."
    ),
    tag: Optional[list[str]] = typer.Option(
        None, "--tag", help="Tag for the job (repeat for multiple)."
    ),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Recover the same admission after a lost response; generated when omitted.",
    ),
    watch: bool = typer.Option(
        False, "--watch/--no-watch", help="Stream job progress after submission"
    ),
    raw: bool = typer.Option(False, "--raw", help="When watching, print raw NDJSON lines"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
    progress_eta: bool = typer.Option(
        True, "--progress/--no-progress", help="Show percent/ETA while streaming events."
    ),
    resume: bool = typer.Option(
        False,
        "--resume/--no-resume",
        help=(
            "Skip completed URLs and recover the same keyed submission after restart (auto-enables --watch). "
            "Failed/cancelled jobs are recovered too; use a fresh explicit --idempotency-key for new work."
        ),
    ),
    resume_root: Path = typer.Option(
        Path("."),
        "--resume-root",
        help="Directory containing work_index_list.csv.zst and done_flags/ when using --resume.",
    ),
    resume_index: Optional[Path] = typer.Option(
        None,
        "--resume-index",
        help="Override the default work_index_list.csv.zst path (defaults to RESUME_ROOT/work_index_list.csv.zst).",
    ),
    resume_done_dir: Optional[Path] = typer.Option(
        None,
        "--resume-done-dir",
        help="Override the default done_flags directory (defaults to RESUME_ROOT/done_flags).",
    ),
    cache: bool = typer.Option(
        True,
        "--cache/--no-cache",
        help="Reuse cached captures when an identical configuration already exists.",
    ),
    semantic_post: bool = typer.Option(
        False,
        "--semantic-post/--no-semantic-post",
        help=(
            "Run the optional LLM semantic post-processing pass on the stitched "
            "Markdown. Requires SEMANTIC_POST_ENDPOINT in the server environment."
        ),
    ),
    semantic_post_max_chars: Optional[int] = typer.Option(
        None,
        "--semantic-post-max-chars",
        help="Cap Markdown characters sent to the semantic fixer (default 50000).",
    ),
    reuse_session: bool = typer.Option(
        False,
        "--reuse-session/--no-reuse-session",
        help="Reuse a single HTTP/2 client for job submission and streaming (reduces TLS/H2 churn).",
    ),
    webhook_url: Optional[list[str]] = typer.Option(
        None,
        "--webhook-url",
        help="Register a callback with the capture, before its first event (repeat for multiple URLs).",
    ),
    webhook_event: Optional[list[str]] = typer.Option(
        None,
        "--webhook-event",
        help="States that trigger the registered webhooks (defaults to DONE/FAILED).",
    ),
    on_event: Optional[list[str]] = typer.Option(
        None,
        "--on",
        help="When using --watch, run COMMAND whenever EVENT fires (format EVENT=COMMAND). Repeat flag for multiple hooks.",
    ),
) -> None:
    """Submit a new capture job and optionally stream progress."""

    if idempotency_key is not None:
        try:
            idempotency_key = _admission_key(idempotency_key)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--idempotency-key") from exc
    if webhook_event and not webhook_url:
        raise typer.BadParameter(
            "Use --webhook-event together with --webhook-url.", param_hint="--webhook-event"
        )

    hook_map = {}
    if on_event:
        hook_map = _parse_event_hooks(on_event)
        if not watch:
            raise typer.BadParameter(
                "--on requires --watch so hooks have events to monitor.", param_hint="--on"
            )

    settings = _resolve_settings(api_base)

    resume_manager: ResumeManager | None = None
    if resume:
        resolved_root = resume_root.resolve()
        index_path = (
            resume_index.resolve() if resume_index else (resolved_root / "work_index_list.csv.zst")
        )
        done_dir = resume_done_dir.resolve() if resume_done_dir else (resolved_root / "done_flags")
        resume_manager = ResumeManager(resolved_root, index_path=index_path, done_dir=done_dir)
        done_count, total_entries = resume_manager.status()
        if total_entries is not None:
            percent = (done_count / total_entries * 100) if total_entries else 0.0
            console.print(
                f"[dim]Resume progress[/]: {done_count}/{total_entries} entries ({percent:.1f}%)."
            )
        elif done_count:
            console.print(f"[dim]Resume progress[/]: {done_count} entries marked complete.")
        if resume_manager.is_complete(url):
            console.print(
                f"[green]Resume[/]: {url} already marked complete under {resume_manager.done_dir}; skipping submission."
            )
            return
        if not watch:
            watch = True
            console.print(
                "[dim]Resume requires watching job completion; enabling --watch automatically.[/]"
            )

    from app.schemas import JobSubmissionRequest

    payload: dict[str, Any] = {"url": url, "reuse_cache": cache}
    if capture_mode != "screenshot":
        payload["capture_mode"] = capture_mode
    if priority != "normal":
        payload["priority"] = priority
    if profile:
        payload["profile_id"] = profile
    if tag:
        payload["tags"] = list(tag)
    if semantic_post:
        payload["semantic_post_enabled"] = True
    if semantic_post_max_chars:
        payload["semantic_post_max_chars"] = semantic_post_max_chars
    if ocr_policy:
        payload["ocr_policy"] = ocr_policy
    if webhook_url:
        payload["webhooks"] = [
            {"url": target, **({"events": webhook_event} if webhook_event else {})}
            for target in webhook_url
        ]
    try:
        submission = JobSubmissionRequest.model_validate(payload)
        # Preserve prior hook-free resume identities and bind callback sets
        # independently of option order, matching the server's receipt.
        validated = submission.model_dump(mode="json", exclude={"webhooks"})
        if submission.webhooks:
            validated["webhooks"] = sorted(
                {
                    (hook.url, tuple(sorted(set(hook.events or ("DONE", "FAILED")))))
                    for hook in submission.webhooks
                }
            )
        admission_key = idempotency_key or (
            _resume_admission_key(resume_manager.root, settings.base_url, validated)
            if resume_manager is not None
            else _admission_key(None)
        )
    except ValueError as exc:
        raise typer.BadParameter("Invalid capture options or API base.") from exc

    shared_client: httpx.Client | None = _client(settings, http2=http2) if reuse_session else None
    try:
        with _client_ctx_or_shared(shared_client, settings, http2=http2) as client:
            try:
                response = _post_job_admission(
                    client,
                    "/jobs",
                    payload=payload,
                    idempotency_key=admission_key,
                )
                response.raise_for_status()
                job = response.json()
                if (
                    not isinstance(job, dict)
                    or not isinstance(job.get("id"), str)
                    or not job["id"].strip()
                ):
                    raise ValueError("Invalid admission receipt")
            except httpx.HTTPStatusError as exc:
                typer.echo(
                    f"Capture admission failed (HTTP {exc.response.status_code}). "
                    f"Idempotency key: {admission_key}",
                    err=True,
                )
                raise typer.Exit(1) from exc
            except (httpx.RequestError, ValueError, KeyboardInterrupt) as exc:
                if isinstance(exc, httpx.ConnectError):
                    typer.echo(
                        f"No server answers at {_server_address(settings)}. "
                        "Start one in another terminal with: mdwb serve",
                        err=True,
                    )
                typer.echo(_uncertain_admission_message(admission_key), err=True)
                raise typer.Exit(1) from exc
            typer.echo(f"Idempotency key: {admission_key}")
            job_id = job["id"]
            console.print(f"[green]Created job {job_id}[/]")
            if webhook_url:
                typer.echo(f"Admission included {len(validated['webhooks'])} webhook(s).")

        outcome: tuple[str, dict[str, Any] | None] | None = None

        def _handle_terminal(state: str, snapshot: dict[str, Any] | None) -> None:
            nonlocal outcome
            if resume_manager and state == "DONE" and outcome is None:
                resume_manager.mark_complete(url)
            outcome = state, snapshot

        progress_meter = _ProgressMeter() if progress_eta else None

        if watch:
            console.rule(f"Streaming {job_id}")
            _watch_events_with_fallback(
                job_id,
                settings,
                cursor=None,
                follow=True,
                interval=2.0,
                raw=raw,
                hooks=hook_map or None,
                on_terminal=_handle_terminal,
                progress_meter=progress_meter,
                client=shared_client,
            )
            if outcome is not None:
                _exit_unless_captured(*outcome)
                if (outcome[1] or {}).get("cache_hit"):
                    typer.echo(SAVED_COPY_NOTICE, err=True)
        if not raw:
            typer.echo(
                f"Read the page with: mdwb jobs result {job_id}"
                if watch
                else f"Follow it with: mdwb watch {job_id}"
            )
    finally:
        if shared_client is not None:
            shared_client.close()


@cli.command()
def show(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
    ocr_metrics: bool = typer.Option(
        False, "--ocr-metrics/--no-ocr-metrics", help="Print OCR batch telemetry when available."
    ),
) -> None:
    """Display the latest snapshot for a real job."""

    settings = _resolve_settings(api_base)
    snapshot = _fetch_job_snapshot(job_id, settings, http2=http2)
    _print_job(snapshot)
    if ocr_metrics:
        manifest = snapshot.get("manifest")
        if not manifest:
            console.print(
                "[yellow]Manifest not available yet; try again after the job completes.[/]"
            )
        else:
            _print_ocr_metrics(manifest, output_format=None)


def _fetch_job_snapshot(
    job_id: str, settings: APISettings, *, http2: bool = True
) -> dict[str, Any]:
    with _client_ctx(settings, http2=http2) as client:
        response = client.get(f"/jobs/{job_id}")
        response.raise_for_status()
        return response.json()


@cli.command()
def stream(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    raw: bool = typer.Option(
        False, "--raw", help="Print raw event payloads instead of colored labels."
    ),
) -> None:
    """Tail the live SSE stream for a job."""

    settings = _resolve_settings(api_base)
    _stream_job(job_id, settings, raw=raw)


@cli.command()
def diag(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(
        False, "--json/--no-json", help="Emit JSON payload instead of tables."
    ),
    output_format: Optional[str] = typer.Option(None, "--format", help="Emit json or toon output."),
) -> None:
    """Print manifest/environment details for a job."""

    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.get(f"/jobs/{job_id}")
        if response.status_code == 404:
            detail = _extract_detail(response) or f"Job {job_id} not found."
            console.print(f"[red]{detail}[/]")
            raise typer.Exit(1)
        response.raise_for_status()
        snapshot = response.json()

        manifest = snapshot.get("manifest")
        manifest_source = "snapshot"
        manifest_error: str | None = None
        if not manifest:
            manifest_response = client.get(f"/jobs/{job_id}/manifest.json")
            if manifest_response.status_code < 400:
                manifest = manifest_response.json()
                manifest_source = "manifest.json"
            else:
                manifest_error = _extract_detail(manifest_response) or "Manifest unavailable"

    payload = {
        "snapshot": snapshot,
        "manifest": manifest,
        "manifest_source": manifest_source,
        "manifest_error": manifest_error,
    }
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(payload, output_format=resolved_format)
        return
    _print_diag_report(snapshot, manifest, manifest_source, manifest_error)


def _open_output_stream(path_value: str) -> tuple[TextIO, bool]:
    if path_value == "-":
        return sys.stdout, False
    handle = open(path_value, "a", encoding="utf-8")
    return handle, True


@cli.command()
def events(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    since: Optional[str] = typer.Option(None, help="ISO timestamp cursor for incremental polling."),
    after: Optional[int] = typer.Option(None, min=-1, help="Resume after this job event sequence."),
    follow: bool = typer.Option(
        False, "--follow/--no-follow", help="Continue polling for new events."
    ),
    interval: float = typer.Option(
        2.0, "--interval", min=0.05, help="Delay in seconds before reconnecting."
    ),
    output_path: str = typer.Option(
        "-", "--output", "-o", help="File to append NDJSON events to (default stdout)."
    ),
) -> None:
    """Fetch newline-delimited job events (JSONL)."""

    settings = _resolve_settings(api_base)
    output, should_close = _open_output_stream(output_path)
    try:
        _watch_job_events(
            job_id,
            settings,
            cursor=since,
            follow=follow,
            interval=interval,
            output=output,
            after=after,
        )
    finally:
        if should_close:
            output.close()


@cli.command()
def watch(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    since: Optional[str] = typer.Option(None, help="ISO timestamp cursor for incremental polling."),
    after: Optional[int] = typer.Option(None, min=-1, help="Resume after this job event sequence."),
    follow: bool = typer.Option(
        True, "--follow/--once", help="Keep polling for new events instead of exiting."
    ),
    interval: float = typer.Option(
        2.0, "--interval", min=0.05, help="Delay in seconds before reconnecting."
    ),
    raw: bool = typer.Option(
        False, "--raw", help="Print raw NDJSON events instead of formatted output."
    ),
    progress_eta: bool = typer.Option(
        True, "--progress/--no-progress", help="Show percent/ETA while streaming events."
    ),
    reuse_session: bool = typer.Option(
        False,
        "--reuse-session/--no-reuse-session",
        help="Reuse a single HTTP client for the event stream.",
    ),
    on_event: Optional[list[str]] = typer.Option(
        None,
        "--on",
        help="Run COMMAND when EVENT fires (format EVENT=COMMAND). Repeat flag to add multiple hooks.",
    ),
) -> None:
    """Stream `/jobs/{id}/events` with optional fallback to SSE."""

    settings = _resolve_settings(api_base)
    hook_map = _parse_event_hooks(on_event)
    shared_client: httpx.Client | None = _client(settings) if reuse_session else None
    outcome: tuple[str, dict[str, Any] | None] | None = None

    def _handle_terminal(state: str, snapshot: dict[str, Any] | None) -> None:
        nonlocal outcome
        outcome = state, snapshot

    try:
        if follow and (after is not None or since):
            # A cursor can already include the final transition. Once the run
            # is terminal, only a finite journal read can still produce output.
            with _client_ctx_or_shared(shared_client, settings) as client:
                response = client.get(f"/jobs/{job_id}")
                response.raise_for_status()
                current = response.json()
                if current.get("state") in _TERMINAL_STATES:
                    follow = False
                    _handle_terminal(current["state"], current)
        _watch_events_with_fallback(
            job_id,
            settings,
            cursor=since,
            after=after,
            follow=follow,
            interval=interval,
            raw=raw,
            hooks=hook_map or None,
            on_terminal=_handle_terminal,
            progress_meter=_ProgressMeter() if progress_eta else None,
            client=shared_client,
        )
        if outcome is not None:
            _exit_unless_captured(*outcome)
    finally:
        if shared_client is not None:
            shared_client.close()


def _crawl_receipt(
    value: Any,
    *,
    seed_url: str,
    crawl_id: str | None = None,
    max_concurrency: int | None = None,
) -> dict[str, Any]:
    """Require the acknowledged parent and seed before following any crawl."""
    from pydantic import HttpUrl

    if not isinstance(value, dict):
        raise ValueError("Crawl response is not an object")
    identity = value.get("crawl_id")
    if not isinstance(identity, str) or not identity.strip() or len(identity) > 128:
        raise ValueError("Crawl response has no identifier")
    if crawl_id is not None and identity != crawl_id:
        raise ValueError("Crawl response identity changed")
    if not isinstance(value.get("seed_url"), str) or str(HttpUrl(value["seed_url"])) != seed_url:
        raise ValueError("Crawl response belongs to another seed")
    if value.get("status") not in {"pending", "running", "completed", "failed", "cancelled"}:
        raise ValueError("Crawl response has an unknown state")
    if "max_concurrency" in value and (
        type(value["max_concurrency"]) is not int
        or not 1 <= value["max_concurrency"] <= 16
        or (max_concurrency is not None and value["max_concurrency"] != max_concurrency)
    ):
        raise ValueError("Crawl response concurrency changed")
    if "started_at" in value and (
        not isinstance(value["started_at"], str)
        or not value["started_at"]
        or datetime.fromisoformat(value["started_at"]).tzinfo is None
    ):
        raise ValueError("Invalid crawl admission time")
    return dict(value)


@cli.command()
def crawl(
    url: str = typer.Argument(..., help="Seed URL to crawl"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    capture_mode: CaptureMode = typer.Option(
        "screenshot", "--capture-mode", help=_CAPTURE_MODE_HELP
    ),
    max_pages: int = typer.Option(
        10, "--max-pages", min=1, max=200, help="Hard cap on captured pages"
    ),
    max_depth: int = typer.Option(1, "--max-depth", min=0, max=2, help="Maximum link depth (0-2)"),
    max_concurrency: int = typer.Option(
        1,
        "--max-concurrency",
        min=1,
        max=16,
        help="Maximum active page captures (1-16)",
    ),
    domain_allowlist: Optional[str] = typer.Option(
        None,
        "--domain-allowlist",
        help="Comma-separated domain list to restrict expansion",
    ),
    respect_robots_txt: bool = typer.Option(
        True, "--respect-robots/--no-respect-robots", help="Honor robots.txt"
    ),
    crawl_delay_ms: int = typer.Option(
        500,
        "--crawl-delay-ms",
        min=0,
        max=60_000,
        help="Minimum spacing between page admissions (ms)",
    ),
    reuse_cache: bool = typer.Option(True, "--reuse-cache/--no-cache"),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Recover the same crawl; use a fresh key for intentional new work.",
    ),
    profile: Optional[str] = typer.Option(None, "--profile"),
    ocr_policy: Optional[str] = typer.Option(None, "--ocr-policy"),
    priority: CapturePriority = typer.Option(
        "normal", "--priority", help="Redis queue for every captured page."
    ),
    watch: bool = typer.Option(
        True,
        "--watch/--no-watch",
        help="Poll /crawl/{id} until completion and print live progress.",
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", min=0.01, help="Seconds between polls."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit final crawl status as JSON."),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Crawl a seed URL with bounded breadth-first expansion (PLAN §15)."""
    from app.schemas import CrawlRequest, CrawlStatusResponse

    try:
        admission_key = _admission_key(idempotency_key)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--idempotency-key") from exc
    if not math.isfinite(poll_interval):
        raise typer.BadParameter("Poll interval must be finite.", param_hint="--poll-interval")
    try:
        api_settings = _resolve_settings(api_base)
        api_root = _batch_api_root(api_settings.base_url)
        httpx.URL(api_root)
    except (httpx.InvalidURL, OSError, ValueError, TypeError, typer.BadParameter):
        _crawl_command_error(
            "configuration_error", "Could not load a valid API configuration.", json_output
        )
    payload: dict[str, Any] = {
        "url": url,
        "max_pages": max_pages,
        "max_depth": max_depth,
        "max_concurrency": max_concurrency,
        "domain_allowlist": [d.strip() for d in (domain_allowlist or "").split(",") if d.strip()],
        "respect_robots_txt": respect_robots_txt,
        "crawl_delay_ms": crawl_delay_ms,
        "reuse_cache": reuse_cache,
    }
    if capture_mode != "screenshot":
        payload["capture_mode"] = capture_mode
    if profile:
        payload["profile_id"] = profile
    if ocr_policy:
        payload["ocr_policy"] = ocr_policy
    if priority != "normal":
        payload["priority"] = priority
    try:
        payload = CrawlRequest.model_validate(payload).model_dump(mode="json", exclude_unset=True)
    except ValueError as exc:
        raise typer.BadParameter(
            "Invalid crawl seed, domain scope, profile, or OCR policy."
        ) from exc
    arguments = ["mdwb", "crawl", f"--idempotency-key={admission_key}"]
    for option in ("max_pages", "max_depth", "max_concurrency", "crawl_delay_ms"):
        arguments.extend(["--" + option.replace("_", "-"), str(payload[option])])
    if payload["domain_allowlist"]:
        arguments.append("--domain-allowlist=" + ",".join(payload["domain_allowlist"]))
    arguments.append("--respect-robots" if payload["respect_robots_txt"] else "--no-respect-robots")
    arguments.append("--reuse-cache" if payload["reuse_cache"] else "--no-cache")
    for option, field in (
        ("--capture-mode", "capture_mode"),
        ("--profile", "profile_id"),
        ("--ocr-policy", "ocr_policy"),
        ("--priority", "priority"),
    ):
        if payload.get(field) is not None:
            arguments.append(f"{option}={payload[field]}")
    arguments.extend(
        [
            "--watch" if watch else "--no-watch",
            "--poll-interval",
            str(poll_interval),
            payload["url"],
        ]
    )
    next_actions = [
        _batch_command(arguments, api_root=api_root, http2=http2, json_output=json_output)
    ]
    typer.echo(f"Idempotency key: {admission_key}", err=True)
    snapshot: dict[str, Any] | None = None
    try:
        with _client(api_settings, http2=http2, timeout=30.0) as client:
            response = _post_job_admission(
                client,
                f"{api_root}/jobs/crawl",
                payload=payload,
                idempotency_key=admission_key,
            )
            response.raise_for_status()
            snapshot = _crawl_receipt(
                response.json(),
                seed_url=payload["url"],
                max_concurrency=payload["max_concurrency"],
            )
            crawl_id = snapshot["crawl_id"]
            started_at = (
                datetime.fromisoformat(snapshot["started_at"])
                if snapshot.get("started_at")
                else None
            )
            next_actions = [
                _batch_command(
                    ["mdwb", "crawls", "show", crawl_id],
                    api_root=api_root,
                    http2=http2,
                    json_output=json_output,
                )
            ]
            if not json_output:
                if watch:
                    typer.echo(
                        f"crawl_id={crawl_id} seed={snapshot['seed_url']} queued={snapshot.get('queued_urls', [])}"
                    )
                else:
                    typer.echo(
                        f"crawl_id={crawl_id} seed={snapshot['seed_url']} status={snapshot['status']}"
                    )
            # A completed replay may contain failed pages. Even --no-watch
            # reads that already-terminal parent once before reporting success.
            observe = watch or snapshot["status"] == "completed"
            failures = 0
            last_progress: tuple[Any, ...] | None = None
            while observe:
                try:
                    poll = client.get(f"{api_root}/crawl/{quote(crawl_id, safe='')}")
                    poll.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    failures += 1
                    code = exc.response.status_code
                    if failures >= 3 or (code not in {408, 429} and code < 500):
                        raise
                    time.sleep(poll_interval)
                    continue
                except httpx.TransportError:
                    failures += 1
                    if failures >= 3:
                        raise
                    time.sleep(poll_interval)
                    continue
                candidate = _crawl_receipt(
                    CrawlStatusResponse.model_validate(poll.json(), strict=True).model_dump(
                        mode="json"
                    ),
                    seed_url=payload["url"],
                    crawl_id=crawl_id,
                    max_concurrency=payload["max_concurrency"],
                )
                candidate_started = datetime.fromisoformat(candidate["started_at"])
                if started_at is not None and candidate_started != started_at:
                    raise ValueError("Crawl admission time changed")
                if any(
                    candidate[field] < 0
                    for field in ("visited", "active", "completed", "failed", "pending")
                ):
                    raise ValueError("Invalid crawl counters")
                if any(
                    item["status"] not in {"pending", "success", "failed", "skipped", "cancelled"}
                    for item in candidate["results"]
                ):
                    raise ValueError("Invalid crawl member state")
                if candidate["status"] in {"completed", "failed", "cancelled"}:
                    finished_at = candidate.get("finished_at")
                    if (
                        candidate["active"] != 0
                        or not isinstance(finished_at, str)
                        or not finished_at
                        or datetime.fromisoformat(finished_at).tzinfo is None
                    ):
                        raise ValueError(
                            "Terminal crawl has no verified completion time or still has active captures"
                        )
                snapshot = candidate
                started_at = candidate_started
                failures = 0
                progress = tuple(
                    snapshot.get(key)
                    for key in ("status", "visited", "active", "completed", "failed", "pending")
                )
                if progress != last_progress and not json_output:
                    typer.echo(
                        f"[{snapshot['visited']} visited / {snapshot['active']} active / "
                        f"{snapshot['completed']} done / {snapshot['failed']} failed / "
                        f"{snapshot['pending']} pending] status={snapshot['status']}"
                    )
                    last_progress = progress
                if not watch or snapshot["status"] in {"completed", "failed", "cancelled"}:
                    break
                time.sleep(poll_interval)
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        KeyboardInterrupt,
    ) as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            error = _agent_http_error(exc.response)
        elif isinstance(exc, (httpx.InvalidURL, OSError)):
            error = {
                "code": "configuration_error",
                "message": "Could not load a valid API configuration.",
            }
        elif snapshot is None:
            error = {
                "code": "admission_uncertain",
                "message": "Could not confirm crawl admission. Retry the recovery command with the same key.",
            }
        elif isinstance(exc, KeyboardInterrupt):
            error = {
                "code": "interrupted",
                "message": "Stopped waiting. Inspect the persisted crawl to continue.",
            }
        elif isinstance(exc, httpx.RequestError):
            error = {"code": "unavailable", "message": "Could not read the persisted crawl status."}
        else:
            error = {
                "code": "invalid_response",
                "message": "The API returned an invalid crawl result.",
            }
        output = {
            **(snapshot or {}),
            "idempotency_key": admission_key,
            "error": error,
            "next_actions": next_actions,
        }
        if isinstance(exc, KeyboardInterrupt):
            output["interrupted"] = True
        if json_output:
            typer.echo(json.dumps(output, ensure_ascii=False))
        else:
            typer.echo(error["message"], err=True)
            for action in next_actions:
                typer.echo(f"Continue with: {action}", err=True)
        raise typer.Exit(130 if isinstance(exc, KeyboardInterrupt) else 1) from exc
    assert snapshot is not None
    snapshot["idempotency_key"] = admission_key
    snapshot["next_actions"] = next_actions
    if json_output:
        typer.echo(json.dumps(snapshot, indent=2, ensure_ascii=False))
    elif watch:
        for item in snapshot.get("results", []):
            typer.echo(f"  - [{item['status']:>7}] {item['url']} job_id={item['job_id']}")
    if (
        snapshot["status"] in {"failed", "cancelled"}
        or snapshot.get("failed", 0)
        or any(item["status"] in {"failed", "cancelled"} for item in snapshot.get("results", []))
    ):
        raise typer.Exit(1)


def _crawl_command_error(code: str, message: str, json_output: bool) -> NoReturn:
    if json_output:
        typer.echo(json.dumps({"error": {"code": code, "message": message}}))
    else:
        typer.echo(message, err=True)
    raise typer.Exit(1)


def _crawl_api_request(
    method: str,
    path: str,
    *,
    api_base: str | None,
    json_output: bool,
    http2: bool,
    params: dict[str, str | int] | None = None,
    crawl_id: str | None = None,
) -> dict[str, Any]:
    from app.crawler import CrawlStatus
    from app.schemas import CrawlListResponse, CrawlStatusResponse

    try:
        with _client_ctx(_resolve_settings(api_base), http2=http2) as client:
            response = client.request(method, path, params=params)
            response.raise_for_status()
            result = response.json()
        if crawl_id is None:
            catalog = CrawlListResponse.model_validate(result)
            for item in catalog.items:
                CrawlStatus(item.status)
            return catalog.model_dump(mode="json")
        else:
            snapshot = CrawlStatusResponse.model_validate(result)
            CrawlStatus(snapshot.status)
            if snapshot.crawl_id != crawl_id:
                raise ValueError("Crawl identity does not match the request")
            return snapshot.model_dump(mode="json")
    except httpx.HTTPStatusError as exc:
        messages = {
            401: "A valid API key is required to manage crawls.",
            403: "This request is not allowed for the current account.",
            404: "Crawl not found for this account.",
            422: "Invalid crawl identifier or catalog filters.",
            503: "Crawl storage is temporarily unavailable.",
        }
        _crawl_command_error(
            f"http_{exc.response.status_code}",
            messages.get(
                exc.response.status_code, f"Crawl request failed (HTTP {exc.response.status_code})."
            ),
            json_output,
        )
    except httpx.RequestError:
        _crawl_command_error("unavailable", "Could not reach the crawl API.", json_output)
    except (ValueError, TypeError, KeyError):
        _crawl_command_error(
            "invalid_response", "The API returned an invalid crawl result.", json_output
        )
    except (httpx.InvalidURL, OSError):
        _crawl_command_error(
            "configuration_error", "Could not load a valid API configuration.", json_output
        )


def _print_crawl_summary(snapshot: Mapping[str, Any]) -> None:
    typer.echo(
        f"crawl_id={snapshot['crawl_id']} status={snapshot['status']} seed={snapshot['seed_url']}"
    )
    typer.echo(
        f"  {snapshot['visited']} visited / {snapshot.get('active', 0)} active / "
        f"{snapshot['completed']} done / {snapshot['failed']} failed / {snapshot['pending']} pending"
    )
    if snapshot.get("cancel_requested") and snapshot["status"] not in {
        "completed",
        "failed",
        "cancelled",
    }:
        typer.echo("  Cancellation requested; waiting for the crawler to stop.")
    if snapshot.get("error"):
        typer.echo(f"  error: {snapshot['error']}")


@crawls_cli.command("list")
def crawls_list(
    status: Optional[str] = typer.Option(
        None,
        "--status",
        help="pending, running, completed, failed, or cancelled",
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    offset: int = typer.Option(0, "--offset", min=0),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Recover crawl identifiers and progress, including after a server restart."""
    from app.crawler import CrawlStatus

    if status is not None:
        try:
            CrawlStatus(status)
        except ValueError as exc:
            raise typer.BadParameter(
                "Status must be pending, running, completed, failed, or cancelled."
            ) from exc
    params: dict[str, str | int] = {"limit": limit, "offset": offset}
    if status is not None:
        params["status"] = status
    result = _crawl_api_request(
        "GET",
        "/crawl",
        api_base=api_base,
        json_output=json_output,
        http2=http2,
        params=params,
    )
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    typer.echo(
        f"Showing {result['filtered']} of {result['total']} matching crawls; offset={offset}."
    )
    for item in result["items"]:
        _print_crawl_summary(item)


@crawls_cli.command("show")
def crawls_show(
    crawl_id: str = typer.Argument(..., help="Identifier from crawl submission or crawls list"),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Inspect persisted crawl progress and exact child capture identifiers."""
    result = _crawl_api_request(
        "GET",
        f"/crawl/{quote(crawl_id, safe='')}",
        crawl_id=crawl_id,
        api_base=api_base,
        json_output=json_output,
        http2=http2,
    )
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    _print_crawl_summary(result)
    typer.echo(f"  started={result['started_at']} finished={result['finished_at'] or '—'}")
    for page in result["results"]:
        typer.echo(f"  - [{page['status']:>7}] {page['url']} job_id={page['job_id']}")
    for url in result["queued_urls"]:
        typer.echo(f"  - [pending] {url}")


@crawls_cli.command("cancel")
def crawls_cancel(
    crawl_id: str = typer.Argument(..., help="Identifier of the crawl to stop"),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Request cancellation and report its observed state without waiting."""
    result = _crawl_api_request(
        "POST",
        f"/crawl/{quote(crawl_id, safe='')}/cancel",
        crawl_id=crawl_id,
        api_base=api_base,
        json_output=json_output,
        http2=http2,
    )
    terminal = result["status"] in {"completed", "failed", "cancelled"}
    if not terminal and not result.get("cancel_requested"):
        _crawl_command_error(
            "cancel_not_acknowledged", "The API did not acknowledge cancellation.", json_output
        )
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    _print_crawl_summary(result)
    if result["status"] == "cancelled":
        typer.echo("Cancellation completed; the crawl is cancelled.")
    elif terminal:
        typer.echo(f"The crawl is already terminal (status={result['status']}).")
    else:
        arguments = ["mdwb", "crawls", "show", crawl_id]
        if api_base:
            from urllib.parse import urlsplit, urlunsplit

            endpoint = urlsplit(api_base)
            safe_api_base = urlunsplit(
                (endpoint.scheme, endpoint.netloc.rsplit("@", 1)[-1], endpoint.path, "", "")
            )
            arguments.extend(["--api-base", safe_api_base])
        if not http2:
            arguments.append("--no-http2")
        typer.echo(f"Inspect progress with {shlex.join(arguments)}")


@crawls_cli.command("resume")
def crawls_resume(
    crawl_id: str = typer.Argument(
        ..., help="Terminal crawl whose unfinished pages should be continued."
    ),
    max_pages: Optional[int] = typer.Option(
        None,
        "--max-pages",
        min=1,
        max=200,
        help="Total page budget, including reused successes; defaults to the original limit.",
    ),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Recover the same continuation after an interrupted response.",
    ),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Continue a partial crawl in a new parent without recapturing successful pages."""
    from app.schemas import CrawlResumeRequest, CrawlStatusResponse

    if not crawl_id.strip() or len(crawl_id) > 128:
        raise typer.BadParameter("Use a nonempty crawl identifier of at most 128 characters.")
    try:
        key = _admission_key(idempotency_key)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--idempotency-key") from exc
    payload = CrawlResumeRequest(max_pages=max_pages).model_dump(mode="json", exclude_none=True)
    try:
        settings = _resolve_settings(api_base)
        api_root = _batch_api_root(settings.base_url)
        httpx.URL(api_root)
    except (httpx.InvalidURL, OSError, ValueError, TypeError, typer.BadParameter):
        _crawl_command_error(
            "configuration_error", "Could not load a valid API configuration.", json_output
        )
    arguments = ["mdwb", "crawls", "resume", f"--idempotency-key={key}"]
    if max_pages is not None:
        arguments.extend(["--max-pages", str(max_pages)])
    recovery = (
        _batch_command(
            arguments,
            api_root=api_root,
            http2=http2,
            json_output=json_output,
        )
        + " -- "
        + shlex.quote(crawl_id)
    )
    typer.echo(f"Idempotency key: {key}", err=True)
    try:
        with _client_ctx(settings, http2=http2, timeout=60.0) as client:
            response = _post_job_admission(
                client,
                f"{api_root}/crawl/{quote(crawl_id, safe='')}/resume",
                payload=payload,
                idempotency_key=key,
            )
            response.raise_for_status()
            result = CrawlStatusResponse.model_validate(response.json(), strict=True).model_dump(
                mode="json"
            )
        result = _crawl_receipt(result, seed_url=result["seed_url"])
        if (
            result.get("source_crawl_id") != crawl_id
            or result["crawl_id"] == crawl_id
            or type(result.get("reused_pages")) is not int
            or not 0 <= result["reused_pages"] <= result["completed"]
            or not 1 <= result["max_pages"] <= 200
            or max_pages is not None
            and result["max_pages"] != max_pages
            or any(
                result[field] < 0
                for field in ("visited", "active", "completed", "failed", "pending")
            )
        ):
            raise ValueError("Invalid crawl continuation receipt")
        result.update(
            idempotency_key=key,
            next_actions=[
                _batch_command(
                    ["mdwb", "crawls", "show"],
                    api_root=api_root,
                    http2=http2,
                    json_output=json_output,
                )
                + " -- "
                + shlex.quote(result["crawl_id"])
            ],
        )
        if json_output:
            typer.echo(json.dumps(result, ensure_ascii=False))
        else:
            _print_crawl_summary(result)
            typer.echo(
                f"  continued from {crawl_id}; reused {result['reused_pages']} completed pages"
            )
            typer.echo(f"Inspect progress with {result['next_actions'][0]}")
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        KeyboardInterrupt,
    ) as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            error = _agent_http_error(exc.response)
        elif isinstance(exc, (httpx.InvalidURL, OSError)):
            error = {
                "code": "configuration_error",
                "message": "Could not load a valid API configuration.",
            }
        else:
            error = {
                "code": "admission_uncertain",
                "message": "Could not confirm crawl continuation. Recover it with the same source, page limit, and key.",
            }
        output = {
            "source_crawl_id": crawl_id,
            "idempotency_key": key,
            "error": error,
            "next_actions": [recovery],
        }
        if json_output:
            typer.echo(json.dumps(output, ensure_ascii=False))
        else:
            typer.echo(error["message"], err=True)
            typer.echo(f"Recover with: {recovery}", err=True)
        raise typer.Exit(130 if isinstance(exc, KeyboardInterrupt) else 1) from exc


@crawls_cli.command("export")
def crawls_export(
    crawl_id: str = typer.Argument(
        ..., help="Identifier of a completed, failed, or cancelled crawl."
    ),
    out: Path = typer.Option(..., "--out", help="Save the verified JSONL corpus to this path."),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    timeout: float = typer.Option(60.0, "--timeout", min=1, max=600),
    json_output: bool = typer.Option(
        False, "--json", help="Print the export receipt and saved path."
    ),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Download exact captured text, source evidence, and every crawl page outcome."""
    from app.crawl_export import MAX_EXPORT_BYTES, validate_crawl_export

    if not crawl_id.strip() or not math.isfinite(timeout):
        raise typer.BadParameter("Use a nonempty crawl identifier and a finite timeout.")
    try:
        with _client_ctx(_resolve_settings(api_base), http2=http2, timeout=timeout) as client:
            with client.stream(
                "GET",
                f"/crawl/{quote(crawl_id, safe='')}/export.jsonl",
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                length = response.headers.get("Content-Length", "")
                expected_sha256 = response.headers.get("X-Content-SHA256", "")
                if (
                    not re.fullmatch(r"[0-9]{1,10}", length)
                    or not 0 < int(length) <= MAX_EXPORT_BYTES
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
                    or response.headers.get("Content-Type", "").split(";", 1)[0]
                    != "application/x-ndjson"
                ):
                    raise ValueError("Invalid crawl export receipt")
                payload = bytearray()
                for chunk in response.iter_bytes():
                    if len(payload) + len(chunk) > int(length):
                        raise ValueError("Crawl export exceeds its declared size")
                    payload.extend(chunk)
            if len(payload) != int(length):
                raise ValueError("Incomplete crawl export")
            receipt = validate_crawl_export(
                bytes(payload),
                crawl_id=crawl_id,
                expected_sha256=expected_sha256,
            )
        target = out.expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        # A failed or interrupted transfer must never replace an existing corpus.
        with tempfile.TemporaryDirectory(prefix="mdwb-crawl-", dir=target.parent) as temporary:
            staged = Path(temporary) / "crawl.jsonl"
            staged.write_bytes(payload)
            staged.replace(target)
        result = {
            **receipt,
            "sha256": expected_sha256,
            "size_bytes": len(payload),
            "saved_to": str(target),
        }
        if json_output:
            typer.echo(json.dumps(result, ensure_ascii=False))
        else:
            typer.echo(f"Saved verified crawl corpus to {target} ({len(payload)} bytes)")
            if receipt.get("partial"):
                typer.echo(
                    "The corpus records incomplete or unsuccessful pages; inspect its summary.",
                    err=True,
                )
    except httpx.HTTPStatusError as exc:
        messages = {
            401: "A valid API key is required to export crawls.",
            403: "This request is not allowed for the current account.",
            404: "Crawl or a captured page is unavailable to this account.",
            409: "The crawl is still active or its saved source evidence is unavailable or has changed.",
            413: "The crawl corpus exceeds the export size limit.",
            429: "Crawl export capacity is busy. Retry later.",
            503: "Crawl export is temporarily unavailable. Retry later.",
        }
        _crawl_command_error(
            f"http_{exc.response.status_code}",
            messages.get(
                exc.response.status_code, f"Crawl export failed (HTTP {exc.response.status_code})."
            ),
            json_output,
        )
    except httpx.RequestError:
        _crawl_command_error(
            "unavailable", "Could not download a complete crawl corpus.", json_output
        )
    except (ValueError, TypeError, KeyError, UnicodeError):
        _crawl_command_error(
            "invalid_export", "The downloaded crawl corpus failed verification.", json_output
        )
    except (httpx.InvalidURL, OSError):
        _crawl_command_error(
            "configuration_error",
            "Could not load the API configuration or save the corpus.",
            json_output,
        )


def _watch_jobs_blocking(
    job_ids: list[str],
    api_root: str,
    poll_interval: float = 1.0,
    *,
    quiet: bool = False,
    http2: bool = True,
) -> dict[str, dict[str, Any]]:
    """Collect terminal snapshots, bounding consecutive status-request failures.

    UNAVAILABLE describes an observation failure, not a server-side job state.
    Permanent HTTP errors and invalid responses stop that job's watch immediately;
    transport failures, 408/429 and server errors get three consecutive attempts.
    Other jobs continue even after one capture fails or becomes unavailable.
    """
    pending = dict.fromkeys(jid for jid in job_ids if jid)
    outcomes: dict[str, dict[str, Any]] = {}
    failures: Counter[str] = Counter()
    terminal = {"DONE", "FAILED", "CANCELLED"}
    running = {
        "PENDING",
        "QUEUED",
        "BROWSER_STARTING",
        "NAVIGATING",
        "SCROLLING",
        "CAPTURING",
        "TILING",
        "OCR_SUBMITTING",
        "OCR_WAITING",
        "STITCHING",
        "PERSISTING",
    }
    if not pending:
        return outcomes
    with _client(_resolve_settings(api_root), http2=http2, timeout=10.0) as client:
        while pending:
            for jid in list(pending):
                outcome: dict[str, Any]
                try:
                    response = client.get(f"{api_root}/jobs/{quote(jid, safe='')}")
                    response.raise_for_status()
                    snap = response.json()
                    state = snap.get("state") if isinstance(snap, dict) else None
                    if not isinstance(state, str) or state.upper() not in terminal | running:
                        raise ValueError("Missing or unrecognized job state")
                    if (snap.get("id") or snap.get("job_id") or jid) != jid:
                        raise ValueError("Job status returned a different job identifier")
                    state = state.upper()
                    failures[jid] = 0
                    if state not in terminal:
                        continue
                    outcome = {**snap, "job_id": jid, "state": state}
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    failures[jid] += 1
                    if (status_code in {408, 429} or status_code >= 500) and failures[jid] < 3:
                        continue
                    outcome = {
                        "job_id": jid,
                        "state": "UNAVAILABLE",
                        "http_status": status_code,
                        "error": _agent_http_error(exc.response)["message"],
                    }
                except httpx.RequestError as exc:
                    failures[jid] += 1
                    if failures[jid] < 3:
                        continue
                    outcome = {
                        "job_id": jid,
                        "state": "UNAVAILABLE",
                        "error": f"Capture API request failed after 3 attempts ({type(exc).__name__})",
                    }
                except ValueError as exc:
                    outcome = {
                        "job_id": jid,
                        "state": "UNAVAILABLE",
                        "error": f"Invalid job status response: {exc}",
                    }
                outcomes[jid] = outcome
                del pending[jid]
                if not quiet:
                    detail = str(outcome.get("url") or "")[:60]
                    if outcome.get("error"):
                        detail += f"  {outcome['error']}"
                    console.print(
                        f"  {outcome['state'].lower()}  {jid}  {detail}",
                        style="green" if outcome["state"] == "DONE" else "red",
                        markup=False,
                    )
            if pending:
                time.sleep(poll_interval)
    return outcomes


def _complete_job_submissions(
    items: list[dict[str, Any]],
    api_root: str,
    *,
    quiet: bool,
    http2: bool,
) -> dict[str, Any]:
    """Retain one outcome per submitted URL, including admission failures."""
    job_ids = [
        item["job_id"]
        for item in items
        if isinstance(item.get("job_id"), str) and item["job_id"] and not item.get("error")
    ]
    outcomes = _watch_jobs_blocking(job_ids, api_root, quiet=quiet, http2=http2)
    completed = []
    for item in items:
        jid = item.get("job_id")
        if item.get("error"):
            completed.append({**item, "state": "FAILED"})
        elif isinstance(jid, str) and jid in outcomes:
            completed.append({**item, **outcomes[jid]})
        else:
            completed.append(
                {
                    **item,
                    "state": "UNAVAILABLE",
                    "error": "Submission returned no job identifier",
                }
            )
    if not completed:
        completed.append({"state": "UNAVAILABLE", "error": "Submission returned no job outcomes"})
    counts = Counter(item["state"] for item in completed)
    summary = {
        "ok": counts["DONE"] == len(completed),
        "total": len(completed),
        "done": counts["DONE"],
        "failed": counts["FAILED"],
        "cancelled": counts["CANCELLED"],
        "unavailable": counts["UNAVAILABLE"],
        "items": completed,
    }
    if not quiet:
        console.print(
            f"Completion: {summary['done']} done, {summary['failed']} failed, "
            f"{summary['cancelled']} cancelled, {summary['unavailable']} unavailable",
        )
    return summary


@cli.command()
def rerun(
    job_id: str = typer.Argument(..., help="Job to re-capture (URL + profile + tags persist)"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    reuse_cache: bool = typer.Option(False, "--reuse-cache/--no-cache"),
    priority: Optional[CapturePriority] = typer.Option(
        None, "--priority", help="Override the source job's Redis queue."
    ),
    watch: bool = typer.Option(True, "--watch/--no-watch"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Re-capture the same URL with the same profile + tags (POST /jobs/{id}/rerun)."""
    api_root = _resolve_settings(api_base).base_url
    params = {"reuse_cache": "true" if reuse_cache else "false"}
    if priority is not None:
        params["priority"] = priority
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.post(f"{api_root}/jobs/{job_id}/rerun", params=params)
        response.raise_for_status()
        data = response.json()
    if not json_output:
        console.print(
            f"[green]Rerun submitted[/]: original={data['original_job_id']} "
            f"new={data['new_job_id']}  reuse_cache={data['reuse_cache']}"
        )
    if watch:
        data["completion"] = _complete_job_submissions(
            [{"job_id": data.get("new_job_id"), "url": data.get("url")}],
            api_root,
            quiet=json_output,
            http2=http2,
        )
    if json_output:
        typer.echo(json.dumps(data, indent=2))
    if watch and not data["completion"]["ok"]:
        raise typer.Exit(1)


@cli.command()
def diff(
    a: str = typer.Argument(..., help="First job id (the 'before' capture)"),
    b: str = typer.Argument(..., help="Second job id (the 'after' capture)"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    include_links: bool = typer.Option(True, "--links/--no-links", help="Also diff link sets"),
    max_chars_per_section: int = typer.Option(
        2000, "--max-chars", help="Cap excerpt length per section"
    ),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Diff two captures section-by-section (POST /jobs/{id}/diff)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.post(
            f"{api_root}/jobs/{a}/diff",
            json={
                "other_job_id": b,
                "include_links": include_links,
                "max_chars_per_section": max_chars_per_section,
            },
        )
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"[dim]A[/] {data['a_url']} (words={data['a_word_count']})  "
        f"[dim]B[/] {data['b_url']} (words={data['b_word_count']})"
    )
    counts = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for s in data.get("sections", []):
        counts[s["state"]] = counts.get(s["state"], 0) + 1
    console.print(
        f"  added={counts['added']}  removed={counts['removed']}  "
        f"changed={counts['changed']}  unchanged={counts['unchanged']}"
    )
    for s in data.get("sections", []):
        if s["state"] == "unchanged":
            continue
        marker = {"added": "[green]+[/]", "removed": "[red]-[/]", "changed": "[yellow]~[/]"}.get(
            s["state"], "?"
        )
        console.print(f"  {marker} {s['heading']}  (a={s['a_chars']}c, b={s['b_chars']}c)")
    if include_links:
        la = data.get("links_a_only") or []
        lb = data.get("links_b_only") or []
        if la:
            console.print(f"  [red]links only in A[/]: {len(la)} (e.g. {la[0] if la else ''})")
        if lb:
            console.print(f"  [green]links only in B[/]: {len(lb)} (e.g. {lb[0] if lb else ''})")


@cli.command()
def search(
    query: str = typer.Argument(..., help="Search query. Quoted phrases match literally."),
    mode: str = typer.Option("lexical", "--mode", help="lexical, vector, or hybrid"),
    model: Optional[str] = typer.Option(
        None, "--model", help="Embedding backend; defaults to the server's capture backend"
    ),
    job_id: Optional[str] = typer.Option(None, "--job-id", help="Search one owned capture"),
    crawl_id: Optional[str] = typer.Option(
        None, "--crawl-id", help="Search completed captures belonging to one owned crawl"
    ),
    distinct_revisions: bool = typer.Option(
        True,
        "--distinct-revisions/--all-captures",
        help="Group repeated captures of the same URL and exact Markdown revision.",
    ),
    state: Optional[str] = typer.Option(None, "--state", help="Restrict to a job state"),
    url_contains: Optional[str] = typer.Option(
        None, "--url-contains", help="Substring match on URL"
    ),
    tag: Optional[str] = typer.Option(None, "--tag"),
    limit: int = typer.Option(25, "--limit"),
    cursor: Optional[str] = typer.Option(
        None, "--cursor", help="Resume the same ranked search page"
    ),
    rank_window: Optional[int] = typer.Option(
        None, "--rank-window", help="Fixed candidate budget per ranking tier (200–2000)"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Search stored Markdown with lexical, vector, or fused ranks."""
    from app.schemas import JobSearchRequest

    api_root = _resolve_settings(api_base).base_url
    try:
        body = JobSearchRequest.model_validate(
            {
                "query": query,
                "mode": mode,
                "model": model,
                "job_id": job_id,
                "crawl_id": crawl_id,
                "limit": limit,
                "state": state,
                "url_contains": url_contains,
                "tag": tag,
                "distinct_revisions": distinct_revisions,
                "cursor": cursor,
                "rank_window": rank_window,
            }
        ).model_dump(mode="json", exclude_none=True)
    except ValueError as exc:
        raise typer.BadParameter("Invalid search query, mode, or filters.") from exc
    with _client(_resolve_settings(api_root), http2=http2, timeout=60.0) as client:
        response = client.post(f"{api_root}/jobs/search", json=body)
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"[dim]Scanned {data['total_scanned']} jobs, returned {data['returned']} for[/] "
        f"[bold]{query!r}[/]"
    )
    for hit in data.get("matches", []):
        excerpt = hit.get("quote") or hit.get("matched_line") or ""
        console.print(
            f"  {hit['job_id'][:8]} [{hit['state']:>8s}] (score={hit['score']:.3f}) "
            f"L{hit['line_number']:>4d}  {excerpt[:100]}"
        )
    for warning in data.get("warnings", []):
        console.print(f"[yellow]{warning}[/]")
    if data.get("next_cursor"):
        typer.echo(f"Next page: repeat the same search with --cursor {data['next_cursor']}")
    if data.get("rank_window_exhausted"):
        typer.echo(_SEARCH_WINDOW_WARNING, err=True)


agent_cli = typer.Typer(help="Agent commands with versioned JSON results.")
cli.add_typer(agent_cli, name="agent")


class _AgentFailure(Exception):
    def __init__(self, code: str, message: str, *, http_status: int | None = None) -> None:
        super().__init__(message)
        self.detail: dict[str, Any] = {"code": code, "message": message}
        if http_status is not None:
            self.detail["http_status"] = http_status


def _agent_http_error(response: httpx.Response) -> dict[str, Any]:
    detail: Any = None
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        pass
    error: dict[str, Any] = {
        "code": "not_found" if response.status_code == 404 else "http_error",
        "message": f"Capture API returned HTTP {response.status_code}",
        "http_status": response.status_code,
    }
    if isinstance(detail, str) and detail:
        error["message"] = detail
    elif isinstance(detail, dict):
        for name in ("code", "message"):
            if isinstance(detail.get(name), str) and detail[name]:
                error[name] = detail[name]
    return error


def _run_agent(
    verb: str,
    operation: Callable[[dict[str, Any]], None],
    *,
    json_output: bool = True,
    api_base: str | None = None,
) -> None:
    """Emit exactly one validated result, including refusal and partial outcomes."""
    from app.schemas import AgentEnvelope

    started_at = datetime.now(timezone.utc)
    clock = time.monotonic()
    outcome: dict[str, Any] = {
        "status": "complete",
        "data": {},
        "diagnostics": {},
        "warnings": [],
        "next_actions": [],
    }
    error: dict[str, Any] | None = None
    safe_api_base: str | None = None
    try:
        if api_base:
            from urllib.parse import urlsplit, urlunsplit

            endpoint = urlsplit(api_base)
            if endpoint.scheme not in {"http", "https"} or not endpoint.netloc:
                raise _AgentFailure(
                    "invalid_request", "API base must be an absolute HTTP or HTTPS URL."
                )
            # Continuations retain the endpoint and path without exposing
            # userinfo, query tokens, or fragments in machine-readable output.
            safe_api_base = urlunsplit(
                (endpoint.scheme, endpoint.netloc.rsplit("@", 1)[-1], endpoint.path, "", "")
            )
        operation(outcome)
    except _AgentFailure as exc:
        error = exc.detail
    except httpx.HTTPStatusError as exc:
        error = _agent_http_error(exc.response)
    except httpx.TimeoutException as exc:
        if outcome["data"].get("job_id"):
            outcome["status"] = "partial"
            outcome["warnings"].append(
                "Timed out reading the capture. Use agent watch to resume; the remote job was not cancelled."
            )
        else:
            error = {
                "code": "transport_error",
                "message": f"Capture API request timed out ({type(exc).__name__})",
            }
    except httpx.RequestError as exc:
        # Request exceptions can contain credential-bearing URLs; report the
        # failure category without copying the request or authentication data.
        error = {
            "code": "transport_error",
            "message": f"Capture API request failed ({type(exc).__name__})",
        }
    except (ValueError, KeyError, TypeError) as exc:
        error = {
            "code": "invalid_response",
            "message": f"Capture API returned an invalid result ({type(exc).__name__})",
        }
    except OSError as exc:
        error = {
            "code": "configuration_error",
            "message": f"Cannot read the local client configuration ({type(exc).__name__})",
        }
    except KeyboardInterrupt:
        if outcome["data"].get("job_id"):
            outcome["status"] = "partial"
            outcome["warnings"].append("Stopped waiting. The remote capture was not cancelled.")
        else:
            error = {
                "code": "interrupted",
                "message": "Command interrupted before a job was acknowledged.",
            }
    except Exception as exc:
        error = {"code": "command_error", "message": f"Agent command failed ({type(exc).__name__})"}
    if error is not None:
        outcome["status"] = "error"
        outcome["diagnostics"]["error"] = error
    if safe_api_base:
        actions = []
        for action in outcome["next_actions"]:
            arguments = shlex.split(action)
            actions.append(
                shlex.join(
                    [
                        *arguments[:3],
                        "--api-base",
                        safe_api_base,
                        *arguments[3:],
                    ]
                )
            )
        outcome["next_actions"] = actions
    envelope = AgentEnvelope.model_validate(
        {
            "verb": verb,
            "ok": error is None,
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc),
            "elapsed_ms": max(0, round((time.monotonic() - clock) * 1000)),
            **outcome,
        }
    )
    payload = envelope.model_dump(mode="json", by_alias=True, exclude_none=True)
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    elif error is not None:
        typer.echo(error["message"], err=True)
    else:
        typer.echo(json.dumps(payload["data"], ensure_ascii=False, indent=2, allow_nan=False))
        for warning in envelope.warnings:
            typer.echo(warning, err=True)
        for action in envelope.next_actions:
            typer.echo(f"Next: {action}", err=True)
    if envelope.status != "complete":
        raise typer.Exit(1 if envelope.status == "error" else 2)


def _agent_reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON number: {value}")


def _agent_parse_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON number exceeds the finite float range")
    return number


def _agent_json(response: httpx.Response, model: Any) -> dict[str, Any]:
    response.raise_for_status()
    payload = response.json(
        parse_constant=_agent_reject_json_constant, parse_float=_agent_parse_json_float
    )
    model.model_validate(payload)
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    return payload


def _agent_snapshot(response: httpx.Response, job_id: str | None = None) -> dict[str, Any]:
    from app.schemas import JobSnapshotResponse

    snapshot = _agent_json(response, JobSnapshotResponse)
    if not snapshot["id"].strip() or not snapshot["state"].strip():
        raise ValueError("Empty capture identity or state")
    if job_id is not None and snapshot["id"] != job_id:
        raise ValueError("Capture identity changed")
    return snapshot


def _agent_command(*arguments: str) -> str:
    return shlex.join(["mdwb", "agent", *arguments])


_SEARCH_WINDOW_WARNING = (
    "The ranking window was exhausted. Restart with a larger --rank-window (up to 2000) "
    "or narrow the search filters."
)


def _agent_search_command(request: Mapping[str, Any], *, mode: str | None = None) -> str:
    """Retain the exact retrieval scope in retries and explicit lexical fallbacks."""
    selected_mode = mode or request["mode"]
    arguments = ["search", "--mode", selected_mode]
    for name in (
        "model",
        "crawl_id",
        "job_id",
        "tag",
        "state",
        "url_contains",
        "limit",
        "context_chars",
        "rank_window",
        "cursor",
    ):
        value = request.get(name)
        if name == "cursor" and selected_mode != request["mode"]:
            continue
        if (
            name == "state"
            and value is None
            and selected_mode == "lexical"
            and request["mode"] != "lexical"
        ):
            # Semantic search defaults to DONE. Lexical's broader default must
            # not introduce unfinished captures into the fallback corpus.
            value = "DONE"
        if value is not None:
            arguments.extend(["--" + name.replace("_", "-"), str(value)])
    arguments.append("--distinct-revisions" if request["distinct_revisions"] else "--all-captures")
    arguments.extend(["--", request["query"]])
    return _agent_command(*arguments)


def _agent_reindex_command(
    request: Mapping[str, Any],
    *,
    timeout: float = 300.0,
    lexical: bool = False,
) -> str:
    """Resume one bounded rebuild page without broadening its capture scope."""
    arguments = ["reindex"]
    if lexical:
        arguments.append("--lexical")
    for name in ("job_id", "crawl_id"):
        if request.get(name) is not None:
            arguments.extend(["--" + name.replace("_", "-"), str(request[name])])
    if request.get("all"):
        arguments.append("--all")
    for name in ("model", "limit", "cursor"):
        if request.get(name) is not None:
            arguments.extend(["--" + name, str(request[name])])
    if timeout != 300.0:
        arguments.extend(["--timeout", str(timeout)])
    return _agent_command(*arguments)


def _agent_observed_diagnostics(snapshot: dict[str, Any]) -> dict[str, Any]:
    manifest = snapshot.get("manifest")
    if not isinstance(manifest, dict):
        return {}
    observed = {
        key: manifest[key]
        for key in ("backend_id", "backend_mode", "ocr_model", "requested_ocr_policy")
        if manifest.get(key) is not None
    }
    environment = manifest.get("environment")
    if not isinstance(environment, dict):
        environment = {}
    for key in (
        "cft_version",
        "cft_label",
        "playwright_version",
        "browser_transport",
        "screenshot_style_hash",
    ):
        value = environment.get(key, manifest.get(key))
        if value is not None:
            observed[key] = value
    return observed


def _agent_capture_warnings(outcome: dict[str, Any], snapshot: dict[str, Any]) -> None:
    manifest = snapshot.get("manifest")
    if isinstance(manifest, dict):
        sweeps = manifest.get("sweep_stats")
        if isinstance(sweeps, dict) and sweeps.get("truncated_by_max_steps"):
            outcome["status"] = "partial"
            outcome["warnings"].append(
                "Capture reached its viewport-sweep limit; the document may be incomplete."
            )
        if failures := manifest.get("validation_failures"):
            from app.capture_warnings import describe_failures

            outcome["status"] = "partial"
            outcome["warnings"].append(describe_failures(failures))


def _agent_validate_wait_options(timeout: float, poll_interval: float) -> None:
    if (
        not math.isfinite(timeout)
        or timeout <= 0
        or not math.isfinite(poll_interval)
        or poll_interval <= 0
    ):
        raise _AgentFailure(
            "invalid_request", "Timeout and poll interval must be finite and positive."
        )


def _agent_navigation_policy(value: str | None) -> str | None:
    """Carry an explicitly chosen OCR policy through read-only continuations."""
    from app.ocr_policy import validate_ocr_policy

    try:
        return validate_ocr_policy(value) if value is not None else None
    except ValueError as exc:
        raise _AgentFailure("invalid_request", "Invalid OCR policy for link navigation.") from exc


def _agent_watch_command(
    job_id: str,
    *,
    read_chars: int | None = None,
    ocr_policy: str | None = None,
) -> str:
    arguments = ["watch"]
    if read_chars is not None:
        arguments.extend(["--read-chars", str(read_chars)])
    if ocr_policy is not None:
        arguments.extend(["--ocr-policy", ocr_policy])
    return _agent_command(*arguments, job_id)


def _agent_read_command(job_id: str, digest: str, start_char: int, max_chars: int = 4096) -> str:
    return _agent_command(
        "read",
        "--markdown-sha256",
        digest,
        "--start-char",
        str(start_char),
        "--max-chars",
        str(max_chars),
        "--",
        job_id,
    )


def _agent_read_page(
    client: httpx.Client,
    job_id: str,
    *,
    start_char: int,
    max_chars: int,
    markdown_sha256: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    from app.schemas import ArticleReadPage, ArticleReadRequest

    try:
        request = ArticleReadRequest(
            start_char=start_char, max_chars=max_chars, markdown_sha256=markdown_sha256
        )
    except ValueError as exc:
        raise _AgentFailure(
            "invalid_request", "Invalid article offset, page size, or Markdown revision."
        ) from exc
    data = _agent_json(
        client.post(
            f"/jobs/{quote(job_id, safe='')}/read",
            json=request.model_dump(exclude_none=True),
            timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
        ),
        ArticleReadPage,
    )
    if (
        data["job_id"] != job_id
        or data["start_char"] != start_char
        or data["max_chars"] != max_chars
        or (markdown_sha256 and data["markdown_sha256"] != markdown_sha256.lower())
    ):
        raise ValueError("Read response identity changed")
    return data


def _agent_capture_result(
    client: httpx.Client,
    outcome: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    follow: bool,
    timeout: float,
    poll_interval: float,
    read_chars: int | None,
    ocr_policy: str | None = None,
) -> None:
    _agent_validate_wait_options(timeout, poll_interval)
    job_id = snapshot["id"]
    path = f"/jobs/{quote(job_id, safe='')}"
    outcome["data"].update(job_id=job_id, snapshot=snapshot)
    outcome["next_actions"] = [
        _agent_watch_command(job_id, read_chars=read_chars, ocr_policy=ocr_policy)
    ]
    deadline = time.monotonic() + timeout
    pause = min(0.1, poll_interval)  # a saved copy is there almost at once
    while snapshot["state"] not in {"DONE", "FAILED", "CANCELLED"}:
        remaining = deadline - time.monotonic()
        if not follow or remaining <= 0:
            outcome["status"] = "partial"
            outcome["warnings"].append(
                "Capture is still active. Use agent watch to retrieve its result."
            )
            return
        time.sleep(min(pause, remaining))
        pause = min(pause * 2, poll_interval)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            continue
        snapshot = _agent_snapshot(client.get(path, timeout=remaining), job_id)
        outcome["data"]["snapshot"] = snapshot
    outcome["diagnostics"].update(_agent_observed_diagnostics(snapshot))
    if snapshot["state"] != "DONE":
        raise _AgentFailure(
            "capture_failed" if snapshot["state"] == "FAILED" else "capture_cancelled",
            snapshot.get("error") or f"Capture ended in {snapshot['state']}",
        )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        outcome["status"] = "partial"
        outcome["warnings"].append(
            "Capture finished; the wait budget expired before reading its artifact."
        )
        return
    if read_chars is None:
        response = client.get(f"{path}/result.md", timeout=remaining)
        response.raise_for_status()
        markdown = response.text
        digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        outcome["data"]["markdown"] = markdown
        read_actions = [_agent_read_command(job_id, digest, 0)]
    else:
        page = _agent_read_page(
            client, job_id, start_char=0, max_chars=read_chars, timeout=remaining
        )
        digest = page["markdown_sha256"]
        outcome["data"]["reading_page"] = page
        if page["partial"]:
            outcome["status"] = "partial"
        outcome["warnings"].extend(page["warnings"])
        read_actions = (
            []
            if page["next_start_char"] is None
            else [
                _agent_read_command(job_id, digest, page["next_start_char"], read_chars),
            ]
        )
    outcome["data"]["markdown_sha256"] = digest
    from app.dom_links import source_identity

    manifest = snapshot.get("manifest")
    outcome["data"]["source_metadata"] = source_identity(
        snapshot["url"],
        manifest if isinstance(manifest, dict) else {},
    )
    outcome["next_actions"] = [
        _agent_command("extract", job_id),
        _agent_command("summarize", job_id),
        _agent_command("todos", job_id),
        *read_actions,
        _agent_links_command(job_id, ocr_policy=ocr_policy),
    ]
    _agent_capture_warnings(outcome, snapshot)
    outcome["warnings"] = list(dict.fromkeys(outcome["warnings"]))


def _agent_submit_capture(
    client: httpx.Client,
    outcome: dict[str, Any],
    payload: Mapping[str, Any],
    *,
    admission_key: str,
    retry: str,
    follow: bool,
    timeout: float,
    poll_interval: float,
    read_chars: int | None,
) -> None:
    """Retain the exact keyed operation until the API acknowledges a capture."""
    outcome["data"]["idempotency_key"] = admission_key
    outcome["next_actions"] = [retry]
    try:
        snapshot = _agent_snapshot(
            _post_job_admission(
                client,
                "/jobs",
                payload=payload,
                idempotency_key=admission_key,
            )
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code < 500 and exc.response.status_code not in {408, 429}:
            outcome["next_actions"] = []
        raise
    except (httpx.RequestError, ValueError, TypeError, KeyError, KeyboardInterrupt) as exc:
        raise _AgentFailure(
            "admission_uncertain", _uncertain_admission_message(admission_key)
        ) from exc
    _agent_capture_result(
        client,
        outcome,
        snapshot,
        follow=follow,
        timeout=timeout,
        poll_interval=poll_interval,
        read_chars=read_chars,
        ocr_policy=payload.get("ocr_policy"),
    )
    if outcome["data"]["snapshot"].get("cache_hit"):
        outcome["warnings"].append(SAVED_COPY_NOTICE)


@agent_cli.command("doctor")
def agent_doctor(
    ocr_policy: Optional[str] = typer.Option(
        None, "--ocr-policy", help="Check this OCR policy instead of the configured one."
    ),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Check that this machine can capture, read and export pages, like `mdwb doctor`."""

    def operation(outcome: dict[str, Any]) -> None:
        checks = _check_machine(ocr_policy)
        outcome["data"]["checks"] = [asdict(check) for check in checks]
        failed = [f"{check.name}: {check.detail}" for check in checks if check.ok is False]
        if failed:
            raise _AgentFailure("not_ready", " | ".join(failed))

    _run_agent("doctor", operation, json_output=json_output)


@agent_cli.command("capture")
def agent_capture(
    url: str = typer.Argument(..., help="URL to capture"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    capture_mode: CaptureMode = typer.Option(
        "screenshot", "--capture-mode", help=_CAPTURE_MODE_HELP
    ),
    profile: Optional[str] = typer.Option(None, "--profile"),
    ocr_policy: Optional[str] = typer.Option(None, "--ocr-policy"),
    priority: CapturePriority = typer.Option(
        "normal", "--priority", help="Redis queue for this capture."
    ),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Recover a prior admission; generated when omitted.",
    ),
    reuse_cache: bool = typer.Option(True, "--cache/--no-cache"),
    follow: bool = typer.Option(True, "--wait/--no-wait"),
    timeout: float = typer.Option(300.0, min=0.01, help="Seconds to wait for the capture result."),
    poll_interval: float = typer.Option(1.0, "--poll-interval", min=0.01),
    read_chars: Optional[int] = typer.Option(
        None,
        "--read-chars",
        min=1,
        max=8192,
        help="Return a bounded first reading page when the capture completes.",
    ),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Capture a page and return Markdown, a source digest, and continuation commands."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import JobCreateRequest

        _agent_validate_wait_options(timeout, poll_interval)
        try:
            request = JobCreateRequest(
                url=url,
                profile_id=profile,
                ocr_policy=ocr_policy,
                reuse_cache=reuse_cache,
                priority=priority,
                capture_mode=capture_mode,
            )
            admission_key = _admission_key(idempotency_key)
        except ValueError as exc:
            raise _AgentFailure(
                "invalid_request", "Invalid capture URL, profile, OCR policy, or idempotency key."
            ) from exc
        arguments = [
            "capture",
            "--idempotency-key",
            admission_key,
            "--cache" if reuse_cache else "--no-cache",
            "--wait" if follow else "--no-wait",
            "--timeout",
            str(timeout),
            "--poll-interval",
            str(poll_interval),
        ]
        if capture_mode != "screenshot":
            arguments.extend(["--capture-mode", capture_mode])
        if profile is not None:
            arguments.extend(["--profile", profile])
        if ocr_policy is not None:
            arguments.extend(["--ocr-policy", ocr_policy])
        if priority != "normal":
            arguments.extend(["--priority", priority])
        if read_chars is not None:
            arguments.extend(["--read-chars", str(read_chars)])
        arguments.extend(["--", url])
        with _client_ctx(_resolve_settings(api_base), timeout=timeout) as client:
            _agent_submit_capture(
                client,
                outcome,
                request.model_dump(mode="json"),
                admission_key=admission_key,
                retry=_agent_command(*arguments),
                follow=follow,
                timeout=timeout,
                poll_interval=poll_interval,
                read_chars=read_chars,
            )

    _run_agent("capture", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("watch")
def agent_watch(
    job_id: str = typer.Argument(..., help="Capture to wait for or inspect"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    follow: bool = typer.Option(True, "--follow/--once"),
    timeout: float = typer.Option(300.0, min=0.01),
    poll_interval: float = typer.Option(1.0, "--poll-interval", min=0.01),
    read_chars: Optional[int] = typer.Option(
        None,
        "--read-chars",
        min=1,
        max=8192,
        help="Return a bounded first reading page when the capture completes.",
    ),
    ocr_policy: Optional[str] = typer.Option(
        None,
        "--ocr-policy",
        help="OCR policy for generated link-follow commands; does not alter this capture.",
    ),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Wait for a capture or inspect it once; stdout contains one final envelope."""

    def operation(outcome: dict[str, Any]) -> None:
        _agent_validate_wait_options(timeout, poll_interval)
        policy = _agent_navigation_policy(ocr_policy)
        outcome["data"] = {"job_id": job_id}
        outcome["next_actions"] = [
            _agent_watch_command(job_id, read_chars=read_chars, ocr_policy=policy)
        ]
        with _client_ctx(_resolve_settings(api_base), timeout=timeout) as client:
            snapshot = _agent_snapshot(client.get(f"/jobs/{quote(job_id, safe='')}"), job_id)
            _agent_capture_result(
                client,
                outcome,
                snapshot,
                follow=follow,
                timeout=timeout,
                poll_interval=poll_interval,
                read_chars=read_chars,
                ocr_policy=policy,
            )

    _run_agent("watch", operation, json_output=json_output, api_base=api_base)


def _agent_links_command(
    job_id: str,
    *,
    query: str | None = None,
    source: str | None = None,
    offset: int = 0,
    limit: int = 25,
    digest: str | None = None,
    ocr_policy: str | None = None,
) -> str:
    arguments = ["links"]
    if query is not None:
        arguments.extend(["--query", query])
    if source is not None:
        arguments.extend(["--source", source])
    if limit != 25:
        arguments.extend(["--limit", str(limit)])
    if offset:
        arguments.extend(["--offset", str(offset)])
    if digest is not None:
        arguments.extend(["--links-sha256", digest])
    if ocr_policy is not None:
        arguments.extend(["--ocr-policy", ocr_policy])
    return _agent_command(*arguments, "--", job_id)


def _agent_link_page(
    client: httpx.Client,
    outcome: dict[str, Any],
    job_id: str,
    *,
    offset: int,
    limit: int,
    digest: str | None,
    relist: str,
    query: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    from app.dom_links import _http_source_url
    from app.egress import validate_network_url
    from app.schemas import LinkPage

    if (
        not job_id.strip()
        or job_id in {".", ".."}
        or offset < 0
        or not 1 <= limit <= 100
        or (query is not None and (not query.strip() or len(query) > 512))
        or source not in {None, "dom", "ocr", "pdf", "both", "other"}
    ):
        raise _AgentFailure("invalid_request", "Invalid capture ID, link filter or page bounds.")
    if offset and digest is None:
        raise _AgentFailure(
            "invalid_request", "Use --links-sha256 from the first page to resume listing links."
        )
    if digest is not None:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise _AgentFailure(
                "invalid_request", "Expected a 64-digit hexadecimal link snapshot digest."
            )
        digest = digest.lower()
    params: dict[str, str | int] = {"offset": offset, "limit": limit}
    if query is not None:
        params["q"] = query
    if source is not None:
        params["source"] = source
    if digest is not None:
        params["links_sha256"] = digest
    response = client.get(f"/jobs/{quote(job_id, safe='')}/navigation", params=params)
    if response.is_error and _agent_http_error(response)["code"] == "stale_links":
        outcome["next_actions"] = [relist]
    response.raise_for_status()
    page = LinkPage.model_validate_json(response.content, strict=True)
    if (
        page.job_id != job_id
        or page.offset != offset
        or page.limit != limit
        or (digest is not None and page.links_sha256 != digest)
    ):
        raise ValueError("Link page identity changed")
    for position, link in enumerate(page.links, start=offset):
        if query is None and source is None and link.index != position:
            raise ValueError("Unfiltered link ordinal changed")
        if source is not None and link.source != source:
            raise ValueError("Link source changed")
        if link.target_url is not None:
            if _http_source_url(link.target_url) != link.target_url:
                raise ValueError("Invalid navigation target")
            validate_network_url(link.target_url)
    return page.model_dump(mode="json")


@agent_cli.command("links")
def agent_links(
    job_id: str = typer.Argument(..., help="Capture whose stored links to inspect"),
    query: Optional[str] = typer.Option(None, "--query", help="Substring in link text or href"),
    source: Optional[str] = typer.Option(None, "--source", help="dom, ocr, pdf, both, or other"),
    limit: int = typer.Option(25, "--limit", help="Page size from 1 to 100"),
    offset: int = typer.Option(0, "--offset", help="Offset within the filtered result"),
    links_sha256: Optional[str] = typer.Option(
        None, "--links-sha256", help="Required for continuing a page"
    ),
    ocr_policy: Optional[str] = typer.Option(
        None,
        "--ocr-policy",
        help="Use this policy in generated follow commands without starting a capture.",
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """List links with their absolute indices and ready-to-run navigation commands."""

    def operation(outcome: dict[str, Any]) -> None:
        policy = _agent_navigation_policy(ocr_policy)
        with _client_ctx(_resolve_settings(api_base)) as client:
            page = _agent_link_page(
                client,
                outcome,
                job_id,
                query=query,
                source=source,
                offset=offset,
                limit=limit,
                digest=links_sha256,
                relist=_agent_links_command(
                    job_id, query=query, source=source, limit=limit, ocr_policy=policy
                ),
            )
        outcome["data"] = page
        outcome["warnings"].extend(page["warnings"])
        if page["partial"]:
            outcome["status"] = "partial"
        digest = page["links_sha256"]
        if page["next_offset"] is not None:
            outcome["next_actions"].append(
                _agent_links_command(
                    job_id,
                    query=query,
                    source=source,
                    offset=page["next_offset"],
                    limit=limit,
                    digest=digest,
                    ocr_policy=policy,
                )
            )
        navigable = [link for link in page["links"] if link["target_url"] is not None]
        for link in navigable[:5]:
            options = (
                ["--capture-mode", "auto"] if uses_pdf_capture(link["target_url"], "auto") else []
            )
            if policy is not None:
                options.extend(["--ocr-policy", policy])
            outcome["next_actions"].append(
                _agent_command(
                    "follow",
                    "--links-sha256",
                    digest,
                    *options,
                    "--",
                    job_id,
                    str(link["index"]),
                )
            )

    _run_agent("links", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("follow")
def agent_follow(
    job_id: str = typer.Argument(..., help="Source capture from agent links"),
    index: int = typer.Argument(..., help="Absolute zero-based index from agent links"),
    links_sha256: str = typer.Option(
        ..., "--links-sha256", help="Link snapshot digest from agent links"
    ),
    capture_mode: CaptureMode = typer.Option(
        "screenshot", "--capture-mode", help=_CAPTURE_MODE_HELP
    ),
    profile: Optional[str] = typer.Option(
        None, "--profile", help="Explicit saved login for the destination capture."
    ),
    ocr_policy: Optional[str] = typer.Option(
        None, "--ocr-policy", help="OCR policy for the destination and subsequent navigation."
    ),
    priority: CapturePriority = typer.Option(
        "normal", "--priority", help="Redis queue for the destination capture."
    ),
    reuse_cache: bool = typer.Option(True, "--cache/--no-cache"),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Recover a prior admission; generated when omitted.",
    ),
    follow: bool = typer.Option(True, "--wait/--no-wait"),
    timeout: float = typer.Option(300.0, min=0.01, help="Seconds to wait for the capture result."),
    poll_interval: float = typer.Option(1.0, "--poll-interval", min=0.01),
    read_chars: Optional[int] = typer.Option(
        None,
        "--read-chars",
        min=1,
        max=8192,
        help="Return a bounded first reading page.",
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Capture a verified link with explicitly selected login and OCR settings."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import JobCreateRequest, validate_profile_id

        _agent_validate_wait_options(timeout, poll_interval)
        policy = _agent_navigation_policy(ocr_policy)
        try:
            key = _admission_key(idempotency_key)
            if profile is not None:
                validate_profile_id(profile)
        except ValueError as exc:
            raise _AgentFailure("invalid_request", "Invalid profile or idempotency key.") from exc
        with _client_ctx(_resolve_settings(api_base), timeout=timeout) as client:
            page = _agent_link_page(
                client,
                outcome,
                job_id,
                offset=index,
                limit=1,
                digest=links_sha256,
                relist=_agent_links_command(job_id, ocr_policy=policy),
            )
            if not page["links"] or page["links"][0]["target_url"] is None:
                outcome["next_actions"] = [_agent_links_command(job_id, ocr_policy=policy)]
                if not page["links"]:
                    raise _AgentFailure("link_not_found", "The link index is outside this capture.")
                raise _AgentFailure(
                    "link_not_navigable", "This link has no navigable HTTP or HTTPS target."
                )
            selected = page["links"][0]
            digest = page["links_sha256"]
            # Only caller-selected options cross the navigation boundary. The
            # stored source cannot silently nominate credentials or an engine.
            try:
                request = JobCreateRequest(
                    url=selected["target_url"],
                    capture_mode=capture_mode,
                    profile_id=profile,
                    ocr_policy=policy,
                    priority=priority,
                    reuse_cache=reuse_cache,
                )
            except ValueError as exc:
                raise _AgentFailure(
                    "invalid_request", "Invalid destination capture settings."
                ) from exc
            outcome["data"].update(
                source_job_id=job_id, links_sha256=digest, selected_link=selected
            )
            outcome["warnings"].extend(page["warnings"])
            arguments = [
                "follow",
                "--links-sha256",
                digest,
                "--idempotency-key",
                key,
                "--wait" if follow else "--no-wait",
                "--timeout",
                str(timeout),
                "--poll-interval",
                str(poll_interval),
                "--cache" if reuse_cache else "--no-cache",
            ]
            if capture_mode != "screenshot":
                arguments.extend(["--capture-mode", capture_mode])
            if read_chars is not None:
                arguments.extend(["--read-chars", str(read_chars)])
            if profile is not None:
                arguments.extend(["--profile", profile])
            if policy is not None:
                arguments.extend(["--ocr-policy", policy])
            if priority != "normal":
                arguments.extend(["--priority", priority])
            _agent_submit_capture(
                client,
                outcome,
                request.model_dump(mode="json"),
                admission_key=key,
                retry=_agent_command(*arguments, "--", job_id, str(index)),
                follow=follow,
                timeout=timeout,
                poll_interval=poll_interval,
                read_chars=read_chars,
            )

    _run_agent("follow", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("search")
def agent_search(
    query: str = typer.Argument(..., help="Terms or quoted phrases to find in stored captures"),
    mode: str = typer.Option("lexical", "--mode", help="lexical, vector, or hybrid"),
    model: Optional[str] = typer.Option(
        None, "--model", help="Embedding backend; defaults to the server's capture backend"
    ),
    job_id: Optional[str] = typer.Option(None, "--job-id", help="Search one owned capture"),
    crawl_id: Optional[str] = typer.Option(
        None, "--crawl-id", help="Search completed captures belonging to one owned crawl"
    ),
    distinct_revisions: bool = typer.Option(
        True,
        "--distinct-revisions/--all-captures",
        help="Group repeated captures of the same URL and exact Markdown revision.",
    ),
    limit: int = typer.Option(25, "--limit", min=1, max=200),
    cursor: Optional[str] = typer.Option(None, "--cursor", help="Resume the same ranked search"),
    rank_window: Optional[int] = typer.Option(
        None, "--rank-window", help="Fixed candidate budget per ranking tier (200–2000)"
    ),
    context_chars: int = typer.Option(80, "--context-chars", min=0, max=400),
    tag: Optional[str] = typer.Option(None, "--tag"),
    state: Optional[str] = typer.Option(None, "--state"),
    url_contains: Optional[str] = typer.Option(None, "--url-contains"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Search owned captures and return exact excerpts with revision-bound cite commands."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import JobSearchRequest, JobSearchResponse

        try:
            request = JobSearchRequest.model_validate(
                {
                    "query": query,
                    "mode": mode,
                    "model": model,
                    "job_id": job_id,
                    "crawl_id": crawl_id,
                    "limit": limit,
                    "context_chars": context_chars,
                    "tag": tag,
                    "state": state,
                    "url_contains": url_contains,
                    "distinct_revisions": distinct_revisions,
                    "cursor": cursor,
                    "rank_window": rank_window,
                }
            )
        except ValueError as exc:
            raise _AgentFailure("invalid_request", "Invalid search query or filters.") from exc
        response_model: Any = JobSearchResponse
        if request.mode != "lexical":
            from app.retrieval import RetrievalResponse

            response_model = RetrievalResponse
        body = request.model_dump(mode="json", exclude_none=True)
        retry = _agent_search_command(body)
        try:
            with _client_ctx(_resolve_settings(api_base)) as client:
                data = _agent_json(client.post("/jobs/search", json=body), response_model)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {408, 429} or exc.response.status_code >= 500:
                outcome["next_actions"] = [retry]
            elif cursor and _agent_http_error(exc.response)["code"] == "stale_search":
                outcome["next_actions"] = [_agent_search_command({**body, "cursor": None})]
            raise
        except httpx.RequestError:
            outcome["next_actions"] = [retry]
            raise
        outcome["data"] = data
        if data.get("partial") or data.get("unreadable", 0):
            outcome["status"] = "partial"
        if data.get("unreadable", 0):
            outcome["warnings"].append(
                "Some captures have absent or unreadable Markdown; see data.unreadable."
            )
        outcome["warnings"].extend(data.get("warnings") or [])
        from app.citations import shown_pattern

        find_actions = []
        read_actions = []
        phrase = re.fullmatch(r'"([^"]+)"', request.query)
        literal = phrase[1] if phrase else request.query
        shown = shown_pattern(literal, ignore_case=True)
        for match in data["matches"][:5]:
            span, digest = match.get("quote"), match.get("markdown_sha256")
            if isinstance(span, str) and span and isinstance(digest, str) and digest:
                position = match.get("match_start")
                if type(position) is not int or position < 0:
                    raise ValueError("Search match has no valid character offset")
                outcome["next_actions"].append(
                    _agent_command(
                        "cite",
                        "--markdown-sha256",
                        digest,
                        "--start-char",
                        str(position),
                        "--",
                        match["job_id"],
                        span,
                    )
                )
                if match.get("state") == "DONE":
                    read_actions.append(_agent_read_command(match["job_id"], digest, position))
                if match.get("state") == "DONE" and shown.search(span):
                    command = _agent_command(
                        "find",
                        "--markdown-sha256",
                        digest,
                        "--context-chars",
                        str(request.context_chars),
                        "--limit",
                        str(min(100, request.limit)),
                        "--",
                        match["job_id"],
                        literal,
                    )
                    if command not in find_actions:
                        find_actions.append(command)
        outcome["next_actions"].extend(find_actions)
        outcome["next_actions"].extend(dict.fromkeys(read_actions))
        if data.get("next_cursor"):
            continuation = {**body, "cursor": data["next_cursor"]}
            if request.mode != "lexical" and data.get("model"):
                continuation["model"] = data["model"]
            outcome["next_actions"].append(_agent_search_command(continuation))
        if outcome["status"] == "partial":
            outcome["next_actions"].append(retry)
            if request.mode != "lexical":
                outcome["next_actions"].append(_agent_search_command(body, mode="lexical"))
        if data.get("rank_window_exhausted"):
            outcome["status"] = "partial"
            outcome["warnings"].append(_SEARCH_WINDOW_WARNING)
            current_window = data.get("candidate_limit") or request.rank_window or 2000
            if current_window < 2000:
                outcome["next_actions"].append(
                    _agent_search_command(
                        {
                            **body,
                            "cursor": None,
                            "rank_window": min(2000, 2 * current_window),
                        }
                    )
                )

    _run_agent("search", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("reindex")
def agent_reindex(
    job_id: Optional[str] = typer.Option(
        None, "--job-id", help="Rebuild one owned capture's search index"
    ),
    crawl_id: Optional[str] = typer.Option(
        None, "--crawl-id", help="Select completed captures from one owned crawl"
    ),
    all_captures: bool = typer.Option(
        False, "--all", help="Select all owned completed captures; process one page only"
    ),
    model: Optional[str] = typer.Option(
        None, "--model", help="Embedding backend; defaults to the server's capture backend"
    ),
    lexical: bool = typer.Option(
        False,
        "--lexical",
        help="Rebuild local lexical source indexes without an embedding provider",
    ),
    limit: int = typer.Option(1, "--limit", help="Captures to rebuild in this page (1–5)"),
    cursor: Optional[str] = typer.Option(
        None, "--cursor", help="Opaque continuation from a previous rebuild page"
    ),
    timeout: float = typer.Option(
        300.0, "--timeout", help="Maximum seconds to wait for the rebuild response"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Rebuild one bounded page of captured search indexes and return resume commands."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import (
            EmbeddingRebuildRequest,
            EmbeddingRebuildResponse,
            SourceIndexRebuildRequest,
            SourceIndexRebuildResponse,
        )

        try:
            scope = {
                "job_id": job_id,
                "crawl_id": crawl_id,
                "all": all_captures,
                "limit": limit,
                "cursor": cursor,
            }
            request: EmbeddingRebuildRequest | SourceIndexRebuildRequest
            response_model: type[EmbeddingRebuildResponse] | type[SourceIndexRebuildResponse]
            if lexical:
                if model is not None:
                    raise ValueError("Local source indexes do not use an embedding model")
                request = SourceIndexRebuildRequest.model_validate(scope)
                response_model = SourceIndexRebuildResponse
                endpoint = "/source-index/rebuild"
            else:
                request = EmbeddingRebuildRequest.model_validate({**scope, "model": model})
                response_model = EmbeddingRebuildResponse
                endpoint = "/embeddings/rebuild"
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError("Rebuild timeout must be finite and positive")
        except ValueError as exc:
            raise _AgentFailure(
                "invalid_request",
                "Choose exactly one rebuild scope and valid page options; --lexical cannot be combined with --model.",
            ) from exc
        body = request.model_dump(mode="json", exclude_none=True)
        retry = _agent_reindex_command(body, timeout=timeout, lexical=lexical)
        try:
            with _client_ctx(
                _resolve_settings(api_base),
                timeout=httpx.Timeout(connect=10.0, read=timeout, write=30.0, pool=10.0),
            ) as client:
                data = _agent_json(client.post(endpoint, json=body), response_model)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {408, 429} or exc.response.status_code >= 500:
                outcome["next_actions"] = [retry]
            raise
        except httpx.RequestError:
            outcome["next_actions"] = [retry]
            raise
        except KeyboardInterrupt as exc:
            outcome["next_actions"] = [retry]
            raise _AgentFailure(
                "interrupted", "Index rebuild interrupted before a response was received."
            ) from exc

        items = data["items"]
        if len(items) > request.limit or len({item["job_id"] for item in items}) != len(items):
            raise ValueError("Rebuild result exceeds the page or repeats a capture")
        if (
            isinstance(request, EmbeddingRebuildRequest)
            and request.model is not None
            and data["model"] != request.model
        ):
            raise ValueError("Rebuild result changed the requested embedding backend")
        identity_key = "version" if lexical else "model"
        if any(
            item[identity_key] != data[identity_key]
            or (request.job_id is not None and item["job_id"] != request.job_id)
            for item in items
        ):
            raise ValueError("Rebuild result changed the capture or index identity")
        outcome["data"] = data
        effective_model = {} if lexical else {"model": data["model"]}
        if data.get("next_cursor"):
            outcome["next_actions"].append(
                _agent_reindex_command(
                    {**body, **effective_model, "cursor": data["next_cursor"]},
                    timeout=timeout,
                    lexical=lexical,
                )
            )
        failed = [item for item in items if item["status"] == "failed"]
        if failed:
            outcome["status"] = "partial"
            outcome["warnings"].append(
                "Some capture indexes could not be rebuilt; see data.items for each failure."
            )
            outcome["next_actions"].extend(
                _agent_reindex_command(
                    {"job_id": item["job_id"], **effective_model, "limit": 1},
                    timeout=timeout,
                    lexical=lexical,
                )
                for item in failed
            )

    _run_agent("reindex", operation, json_output=json_output, api_base=api_base)


def _agent_article_extraction(
    client: httpx.Client,
    outcome: dict[str, Any],
    job_id: str,
    *,
    endpoint: str,
    params: dict[str, int],
    model: Any,
) -> None:
    path = f"/jobs/{quote(job_id, safe='')}"
    snapshot = _agent_snapshot(client.get(path), job_id)
    outcome["data"] = {"job_id": job_id, "snapshot": snapshot}
    outcome["next_actions"] = [_agent_command("watch", job_id)]
    if snapshot["state"] in {"FAILED", "CANCELLED"}:
        raise _AgentFailure("capture_unavailable", snapshot.get("error") or snapshot["state"])
    if snapshot["state"] != "DONE":
        outcome["status"] = "partial"
        outcome["warnings"].append("Capture is still active; article extraction is not ready.")
        return
    data = _agent_json(client.get(f"{path}/{endpoint}", params=params), model)
    if data["job_id"] != job_id:
        raise ValueError("Article extraction identity changed")
    outcome["data"] = data
    outcome["diagnostics"].update(_agent_observed_diagnostics(snapshot))
    _agent_capture_warnings(outcome, snapshot)
    if data.get("partial"):
        outcome["status"] = "partial"
    outcome["warnings"] = list(dict.fromkeys([*outcome["warnings"], *data.get("warnings", [])]))
    outcome["next_actions"] = [
        _agent_command(
            "cite",
            "--markdown-sha256",
            data["markdown_sha256"],
            "--start-char",
            str(span["start_char"]),
            "--",
            job_id,
            span["quote"],
        )
        for source in data["sources"]
        for span in source["spans"]
    ]


@agent_cli.command("read")
def agent_read(
    job_id: str = typer.Argument(..., help="Completed capture to read"),
    start_char: int = typer.Option(
        0, "--start-char", min=0, help="Unicode offset in the stored Markdown"
    ),
    max_chars: int = typer.Option(4096, "--max-chars", min=1, max=8192),
    markdown_sha256: Optional[str] = typer.Option(
        None, "--markdown-sha256", help="Require this Markdown revision"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Read the next page of visible Markdown with exact source spans."""

    def operation(outcome: dict[str, Any]) -> None:
        with _client_ctx(_resolve_settings(api_base)) as client:
            page = _agent_read_page(
                client,
                job_id,
                start_char=start_char,
                max_chars=max_chars,
                markdown_sha256=markdown_sha256,
            )
        outcome["data"] = page
        outcome["warnings"].extend(page["warnings"])
        if page["partial"]:
            outcome["status"] = "partial"
        if page["next_start_char"] is not None:
            outcome["next_actions"].append(
                _agent_read_command(
                    job_id, page["markdown_sha256"], page["next_start_char"], max_chars
                ),
            )

    _run_agent("read", operation, json_output=json_output, api_base=api_base)


def _heading_lookup(
    client: httpx.Client,
    job_id: str,
    heading: str,
    occurrence: int,
    markdown_sha256: str | None,
    *,
    require_location: bool,
) -> dict[str, Any]:
    from app.schemas import HeadingBodyResponse, heading_matches

    if not heading.strip() or occurrence < 0:
        raise _AgentFailure("invalid_request", "Provide a heading and a zero-based occurrence.")
    params = {"occurrence": str(occurrence)}
    if markdown_sha256 is not None:
        if not re.fullmatch(r"[a-fA-F0-9]{64}", markdown_sha256):
            raise _AgentFailure(
                "invalid_request", "Expected a 64-character hexadecimal Markdown digest."
            )
        params["markdown_sha256"] = markdown_sha256.lower()
    encoded = quote(heading, safe="")
    if encoded in {".", ".."}:
        encoded = encoded.replace(".", "%2E")
    response = client.get(f"/jobs/{quote(job_id, safe='')}/headings/{encoded}", params=params)
    response.raise_for_status()
    data = response.json(
        parse_constant=_agent_reject_json_constant, parse_float=_agent_parse_json_float
    )
    if (
        not isinstance(data, dict)
        or data.get("job_id") != job_id
        or not isinstance(data.get("heading"), str)
        or data["heading"].casefold() != heading.casefold()
        and not heading_matches(data["heading"], heading)
    ):
        raise ValueError("Heading response identity changed")
    # An unpinned human lookup can still display older, unlocated captures.
    if (
        not require_location
        and not occurrence
        and markdown_sha256 is None
        and "markdown_sha256" not in data
    ):
        return data
    section = HeadingBodyResponse.model_validate(data, strict=True)
    digest = section.markdown_sha256
    if (
        not digest
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or (markdown_sha256 is not None and digest != markdown_sha256.lower())
        or section.occurrence != occurrence
        or occurrence >= section.match_count
        or section.start_char is None
        or section.body_start_char is None
        or section.end_char is None
        or not section.start_char < section.body_start_char <= section.end_char
    ):
        raise ValueError("Heading occurrence, revision or source location changed")
    return section.model_dump(mode="json")


@agent_cli.command("heading")
def agent_heading(
    job_id: str = typer.Argument(..., help="Completed capture to navigate"),
    heading: str = typer.Argument(
        ..., help="Heading text in any case. A number in front may be left out"
    ),
    occurrence: int = typer.Option(0, "--occurrence", help="Zero-based match in article order"),
    markdown_sha256: Optional[str] = typer.Option(
        None, "--markdown-sha256", help="Require this Markdown revision"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Read one heading, its direct links and subheadings, then visit the next match."""

    def operation(outcome: dict[str, Any]) -> None:
        with _client_ctx(_resolve_settings(api_base)) as client:
            section = _heading_lookup(
                client, job_id, heading, occurrence, markdown_sha256, require_location=True
            )
        outcome["data"] = section
        digest = section["markdown_sha256"]
        outcome["next_actions"].append(_agent_read_command(job_id, digest, section["start_char"]))
        if occurrence + 1 < section["match_count"]:
            outcome["next_actions"].append(
                _agent_command(
                    "heading",
                    "--markdown-sha256",
                    digest,
                    "--occurrence",
                    str(occurrence + 1),
                    "--",
                    job_id,
                    heading,
                )
            )

    _run_agent("heading", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("diff")
def agent_diff(
    job_a: str = typer.Argument(..., help="Earlier completed capture"),
    job_b: str = typer.Argument(..., help="Later completed capture"),
    offset: int = typer.Option(
        0, "--offset", help="Zero-based section offset. Continuing requires both hashes."
    ),
    limit: int = typer.Option(10, "--limit", help="Sections per page, from 1 to 100"),
    changes_only: bool = typer.Option(True, "--changes-only/--all-sections"),
    a_markdown_sha256: Optional[str] = typer.Option(None, "--a-markdown-sha256"),
    b_markdown_sha256: Optional[str] = typer.Option(None, "--b-markdown-sha256"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Compare saved revisions and read or verify the text on each side of a change."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import JobDiffRequest, JobDiffResponse

        try:
            request = JobDiffRequest(
                other_job_id=job_b,
                include_links=False,
                max_chars_per_section=240,
                changes_only=changes_only,
                offset=offset,
                limit=limit,
                a_markdown_sha256=a_markdown_sha256,
                b_markdown_sha256=b_markdown_sha256,
            )
        except ValueError as exc:
            raise _AgentFailure(
                "invalid_request",
                "Use a nonnegative offset and limit 1–100. Supply both SHA-256 hashes to resume.",
            ) from exc
        with _client_ctx(_resolve_settings(api_base)) as client:
            response = client.post(
                f"/jobs/{quote(job_a, safe='')}/diff",
                json=request.model_dump(exclude_none=True),
            )
            response.raise_for_status()
            page = JobDiffResponse.model_validate_json(response.content, strict=True)
        for job, expected, returned, digest in (
            (job_a, a_markdown_sha256, page.a_job_id, page.a_markdown_sha256),
            (job_b, b_markdown_sha256, page.b_job_id, page.b_markdown_sha256),
        ):
            if (
                job != returned
                or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or (expected is not None and expected.lower() != digest)
            ):
                raise ValueError("Comparison identity changed")
        end = offset + len(page.sections)
        if (
            page.changes_only != changes_only
            or page.offset != offset
            or page.limit != limit
            or len(page.sections) != min(limit, max(0, page.total - offset))
            or page.next_offset != (end if end < page.total else None)
            or page.links_a_only
            or page.links_b_only
            or page.links_common
        ):
            raise ValueError("Unexpected comparison page")

        actions: list[str] = []
        if page.next_offset is not None:
            options = [] if changes_only else ["--all-sections"]
            actions.append(
                _agent_command(
                    "diff",
                    "--a-markdown-sha256",
                    page.a_markdown_sha256,
                    "--b-markdown-sha256",
                    page.b_markdown_sha256,
                    "--offset",
                    str(page.next_offset),
                    "--limit",
                    str(limit),
                    *options,
                    "--",
                    job_a,
                    job_b,
                )
            )
        for section in page.sections:
            if section.state == "unchanged" and not changes_only:
                continue
            if section.state not in {"added", "changed", "removed"}:
                raise ValueError("Unexpected comparison state")
            for job, digest, source in (
                (job_a, page.a_markdown_sha256, section.a_source),
                (job_b, page.b_markdown_sha256, section.b_source),
            ):
                if source is None:
                    continue
                if len(source.quote) > request.max_chars_per_section:
                    raise ValueError("Unexpected comparison quote length")
                actions.append(_agent_read_command(job, digest, source.start_char))
                if source.tile_index is not None and "\x00" not in source.quote:
                    actions.append(
                        _agent_command(
                            "cite",
                            "--markdown-sha256",
                            digest,
                            "--start-char",
                            str(source.start_char),
                            "--",
                            job,
                            source.quote,
                        )
                    )
        outcome["data"] = page.model_dump(mode="json")
        outcome["next_actions"] = actions
        outcome["warnings"].extend(page.warnings)
        if page.partial:
            outcome["status"] = "partial"

    _run_agent("diff", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("find")
def agent_find(
    job_id: str = typer.Argument(..., help="Completed capture to search"),
    query: str = typer.Argument(..., help="Text to find in capture order, as the page shows it"),
    case_sensitive: bool = typer.Option(False, "--case-sensitive"),
    start_char: int = typer.Option(0, "--start-char", min=0),
    limit: int = typer.Option(25, "--limit", min=1, max=100),
    context_chars: int = typer.Option(80, "--context-chars", min=0, max=400),
    markdown_sha256: Optional[str] = typer.Option(None, "--markdown-sha256"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Find repeated wording in one revision and cite a specific occurrence."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import FindRequest, FindResponse

        try:
            request = FindRequest(
                query=query,
                start_char=start_char,
                case_sensitive=case_sensitive,
                markdown_sha256=markdown_sha256,
                context_chars=context_chars,
                limit=limit,
            )
        except ValueError as exc:
            raise _AgentFailure(
                "invalid_request", "Invalid literal query, limits or Markdown revision."
            ) from exc
        with _client_ctx(_resolve_settings(api_base)) as client:
            data = _agent_json(
                client.post(
                    f"/jobs/{quote(job_id, safe='')}/find",
                    json=request.model_dump(exclude_none=True),
                ),
                FindResponse,
            )
        digest = data["markdown_sha256"]
        if (
            data["job_id"] != job_id
            or data["query"] != query
            or data["start_char"] != start_char
            or data["case_sensitive"] != case_sensitive
            or (markdown_sha256 is not None and digest != markdown_sha256.lower())
        ):
            raise ValueError("Find response identity changed")
        outcome["data"] = data
        outcome["warnings"].extend(data.get("warnings", []))
        if data.get("partial"):
            outcome["status"] = "partial"
        if data.get("next_start_char") is not None:
            options = ["--case-sensitive"] if case_sensitive else []
            outcome["next_actions"].append(
                _agent_command(
                    "find",
                    "--markdown-sha256",
                    digest,
                    "--start-char",
                    str(data["next_start_char"]),
                    "--limit",
                    str(limit),
                    "--context-chars",
                    str(context_chars),
                    *options,
                    "--",
                    job_id,
                    query,
                )
            )
        outcome["next_actions"].extend(
            _agent_read_command(job_id, digest, hit["start_char"]) for hit in data["matches"][:5]
        )
        for hit in data["matches"]:
            if hit.get("tile_index") is not None:
                outcome["next_actions"].append(
                    _agent_command(
                        "cite",
                        "--markdown-sha256",
                        digest,
                        "--start-char",
                        str(hit["start_char"]),
                        "--",
                        job_id,
                        hit["quote"],
                    )
                )
        if any(hit.get("tile_index") is None for hit in data["matches"]):
            outcome["warnings"].append(
                "Some occurrences have no unambiguous source tile. Their Markdown offsets are available."
            )

    _run_agent("find", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("summarize")
def agent_summarize(
    job_id: str = typer.Argument(..., help="Completed capture to summarize"),
    sentences: int = typer.Option(5, min=1, max=12),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Return an extractive first-sentences summary of captured article text."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import JobSummaryResponse

        with _client_ctx(_resolve_settings(api_base)) as client:
            _agent_article_extraction(
                client,
                outcome,
                job_id,
                endpoint="summary",
                params={"sentences": sentences},
                model=JobSummaryResponse,
            )

    _run_agent("summarize", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("todos")
def agent_todos(
    job_id: str = typer.Argument(..., help="Completed capture containing tasks"),
    limit: int = typer.Option(8, min=1, max=200),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Extract unfinished source tasks without inventing additional actions."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import JobTodosResponse

        with _client_ctx(_resolve_settings(api_base)) as client:
            _agent_article_extraction(
                client,
                outcome,
                job_id,
                endpoint="todos",
                params={"limit": limit},
                model=JobTodosResponse,
            )

    _run_agent("todos", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("extract")
def agent_extract(
    job_id: str = typer.Argument(..., help="Completed capture to inspect"),
    table: Optional[int] = typer.Option(
        None, "--table", min=0, help="Read this zero-based table index."
    ),
    values: bool = typer.Option(
        False, "--values", help="Page through numeric and date occurrences."
    ),
    code: bool = typer.Option(False, "--code", help="Page through whole code blocks."),
    kind: Optional[str] = typer.Option(None, "--kind", help="Filter --values to number or date."),
    table_preview_rows: Optional[int] = typer.Option(
        None,
        "--table-preview-rows",
        min=0,
        max=200,
        help="Overview rows per table (default 3; 0 for headers).",
    ),
    full_tables: bool = typer.Option(
        False, "--full-tables", help="Include all rows of the overview tables."
    ),
    offset: int = typer.Option(
        0, "--offset", min=0, help="First table row, code block or filtered value occurrence."
    ),
    limit: int = typer.Option(
        25, "--limit", min=1, max=200, help="Table rows, code blocks or value occurrences per page."
    ),
    markdown_sha256: Optional[str] = typer.Option(
        None, "--markdown-sha256", help="Require this captured revision."
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Extract tables, links, code and revision-bound numeric or date spans."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.schemas import CodePage, ExtractResponse, TablePage, ValuePage

        if values and code:
            raise _AgentFailure("invalid_request", "Choose --values or --code.")
        if (values or code) and (
            table is not None or table_preview_rows is not None or full_tables
        ):
            raise _AgentFailure(
                "invalid_request",
                f"Choose {'--values' if values else '--code'} or table extraction options.",
            )
        if kind is not None and (not values or kind not in {"number", "date"}):
            raise _AgentFailure(
                "invalid_request", "Use --kind number or --kind date with --values."
            )
        if table_preview_rows is not None and full_tables:
            raise _AgentFailure("invalid_request", "Choose --table-preview-rows or --full-tables.")
        if table is not None and (table_preview_rows is not None or full_tables):
            raise _AgentFailure("invalid_request", "Preview options apply to the table overview.")
        overview = table is None and not values and not code
        if overview and (markdown_sha256 is not None or offset or limit != 25):
            raise _AgentFailure(
                "invalid_request",
                "Select --table, --values or --code before supplying page options.",
            )
        if markdown_sha256 is not None and not re.fullmatch(r"[a-fA-F0-9]{64}", markdown_sha256):
            raise _AgentFailure(
                "invalid_request", "Expected a 64-character hexadecimal Markdown digest."
            )

        path = f"/jobs/{quote(job_id, safe='')}"
        with _client_ctx(_resolve_settings(api_base)) as client:
            snapshot = _agent_snapshot(client.get(path), job_id)
            outcome["data"] = {"job_id": job_id, "snapshot": snapshot}
            outcome["next_actions"] = [_agent_command("watch", job_id)]
            if snapshot["state"] in {"FAILED", "CANCELLED"}:
                raise _AgentFailure(
                    "capture_unavailable", snapshot.get("error") or snapshot["state"]
                )
            if snapshot["state"] != "DONE":
                outcome["status"] = "partial"
                outcome["warnings"].append("Capture is still active; extraction is not ready.")
                return
            if overview:
                overview_params = (
                    {}
                    if full_tables
                    else {
                        "table_preview_rows": 3
                        if table_preview_rows is None
                        else table_preview_rows,
                    }
                )
                data = _agent_json(
                    client.get(f"{path}/extract", params=overview_params), ExtractResponse
                )
            else:
                params: dict[str, str | int] = {"offset": offset, "limit": limit}
                if markdown_sha256 is not None:
                    params["markdown_sha256"] = markdown_sha256
                if values:
                    if kind is not None:
                        params["kind"] = kind
                    data = _agent_json(client.get(f"{path}/values", params=params), ValuePage)
                    if data["kind"] != kind or data["limit"] != limit:
                        raise ValueError("Value page selection changed")
                elif code:
                    data = _agent_json(client.get(f"{path}/code", params=params), CodePage)
                    if data["limit"] != limit:
                        raise ValueError("Code page selection changed")
                else:
                    data = _agent_json(
                        client.get(f"{path}/tables/{table}", params=params), TablePage
                    )
                    if data["table_index"] != table:
                        raise ValueError("Table page selection changed")
                if data["offset"] != offset or (
                    markdown_sha256 is not None
                    and data["markdown_sha256"] != markdown_sha256.lower()
                ):
                    raise ValueError("Extraction page identity changed")
            if data["job_id"] != job_id:
                raise ValueError("Extraction identity changed")
            outcome["data"] = data
            outcome["diagnostics"].update(_agent_observed_diagnostics(snapshot))
            _agent_capture_warnings(outcome, snapshot)
            if data.get("partial"):
                outcome["status"] = "partial"
            for warning in data.get("warnings", []):
                if warning not in outcome["warnings"]:
                    outcome["warnings"].append(warning)
            if data.get("values_truncated"):
                outcome["status"] = "partial"
                outcome["warnings"].append(
                    "The overview contains the first 200 values; use --values to continue."
                )
            outcome["next_actions"] = []
            digest = data.get("markdown_sha256")
            if overview and data["total_links"] > len(data["links"]):
                outcome["warnings"].append(
                    f"The overview has the first {len(data['links'])} of {data['total_links']} links; use agent links for all of them.",
                )
                outcome["next_actions"].append(_agent_links_command(job_id))
            if overview and digest:
                if data["code_blocks"]:
                    cut = next(
                        (
                            index
                            for index, block in enumerate(data["code_blocks"])
                            if block["content_truncated"]
                        ),
                        len(data["code_blocks"]),
                    )
                    if cut < data["total_code_blocks"]:
                        outcome["warnings"].append(
                            f"The overview shortens or omits code blocks from number {cut} on; use --code for all of them.",
                        )
                    outcome["next_actions"].append(
                        _agent_command(
                            "extract",
                            "--code",
                            "--offset",
                            str(cut if cut < data["total_code_blocks"] else 0),
                            "--markdown-sha256",
                            digest,
                            "--",
                            job_id,
                        )
                    )
                for index, preview in enumerate(data["tables"]):
                    args = ["extract", "--table", str(index), "--markdown-sha256", digest]
                    outcome["next_actions"].append(_agent_command(*args, "--", job_id))
                    if preview["next_offset"]:
                        outcome["next_actions"].append(
                            _agent_command(
                                *args,
                                "--offset",
                                str(preview["next_offset"]),
                                "--",
                                job_id,
                            )
                        )
                if any(preview["rows_truncated"] for preview in data["tables"]):
                    outcome["warnings"].append(
                        "Some tables have more rows. Use their next_offset to continue."
                    )
                if data["total_tables"] > len(data["tables"]):
                    outcome["warnings"].append(
                        "Table previews are limited; use --table for each additional index."
                    )
                    outcome["next_actions"].append(
                        _agent_command(
                            "extract",
                            "--table",
                            str(len(data["tables"])),
                            "--markdown-sha256",
                            digest,
                            "--",
                            job_id,
                        )
                    )
                if data["values"]:
                    value_offset = len(data["values"]) if data["values_truncated"] else 0
                    outcome["next_actions"].append(
                        _agent_command(
                            "extract",
                            "--values",
                            "--offset",
                            str(value_offset),
                            "--markdown-sha256",
                            digest,
                            "--",
                            job_id,
                        )
                    )
            elif values:
                if data["next_offset"] is not None:
                    args = [
                        "extract",
                        "--values",
                        "--offset",
                        str(data["next_offset"]),
                        "--limit",
                        str(limit),
                        "--markdown-sha256",
                        data["markdown_sha256"],
                    ]
                    if kind is not None:
                        args.extend(["--kind", kind])
                    outcome["next_actions"].append(_agent_command(*args, "--", job_id))
                for value in data["values"]:
                    for start in range(0, len(value["text"]), 8192):
                        outcome["next_actions"].append(
                            _agent_command(
                                "cite",
                                "--markdown-sha256",
                                data["markdown_sha256"],
                                "--start-char",
                                str(value["start_char"] + start),
                                "--",
                                job_id,
                                value["text"][start : start + 8192],
                            )
                        )
            elif code:
                if data["next_offset"] is not None:
                    outcome["next_actions"].append(
                        _agent_command(
                            "extract",
                            "--code",
                            "--offset",
                            str(data["next_offset"]),
                            "--limit",
                            str(limit),
                            "--markdown-sha256",
                            data["markdown_sha256"],
                            "--",
                            job_id,
                        )
                    )
            elif table is not None:
                if data.get("next_offset") is not None:
                    outcome["next_actions"].append(
                        _agent_command(
                            "extract",
                            "--table",
                            str(table),
                            "--offset",
                            str(data["next_offset"]),
                            "--limit",
                            str(limit),
                            "--markdown-sha256",
                            data["markdown_sha256"],
                            "--",
                            job_id,
                        )
                    )
                for row in (data["headers"], *data["rows"]):
                    for cell in row:
                        for span in cell["spans"]:
                            outcome["next_actions"].append(
                                _agent_command(
                                    "cite",
                                    "--markdown-sha256",
                                    data["markdown_sha256"],
                                    "--start-char",
                                    str(span["start_char"]),
                                    "--",
                                    job_id,
                                    span["quote"],
                                )
                            )

    _run_agent("extract", operation, json_output=json_output, api_base=api_base)


@agent_cli.command("cite")
def agent_cite(
    job_id: str = typer.Argument(..., help="Job containing the quotation"),
    span: str = typer.Argument(
        ..., help="Text as the page or its Markdown has it; exact with --start-char"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    markdown_sha256: Optional[str] = typer.Option(
        None, "--markdown-sha256", help="Require the captured revision returned by agent search."
    ),
    start_char: Optional[int] = typer.Option(
        None,
        "--start-char",
        min=0,
        help="Select this zero-based Unicode character offset in the original Markdown.",
    ),
    json_output: bool = typer.Option(True, "--json/--text", help="Select JSON or human output."),
) -> None:
    """Verify a quotation's source tile and available OCR line or DOM band."""

    def operation(outcome: dict[str, Any]) -> None:
        from app.citations import SpanCitation, shown_pattern
        from app.schemas import CitationRequest

        if markdown_sha256 is not None and (
            len(markdown_sha256) != 64
            or any(char not in "0123456789abcdefABCDEF" for char in markdown_sha256)
        ):
            raise _AgentFailure(
                "invalid_request", "Expected a 64-character hexadecimal Markdown digest."
            )
        if not span or len(span) > 8192:
            raise _AgentFailure(
                "invalid_request", "Citation span must contain between 1 and 8192 characters."
            )
        request = CitationRequest(
            span=span,
            start_char=start_char,
            markdown_sha256=markdown_sha256,
        )
        with _client_ctx(_resolve_settings(api_base)) as client:
            data = _agent_json(
                client.post(
                    f"/jobs/{quote(job_id, safe='')}/cite",
                    json=request.model_dump(exclude_none=True),
                ),
                SpanCitation,
            )
        if (
            data["job_id"] != job_id
            or data["span"] != span
            and (start_char is not None or not shown_pattern(span).fullmatch(data["span"]))
        ):
            raise ValueError("Citation identity changed")
        if start_char is not None and data["start_char"] != start_char:
            raise ValueError("Citation occurrence changed")
        if markdown_sha256 is not None and data["markdown_sha256"] != markdown_sha256.lower():
            raise _AgentFailure(
                "stale_capture",
                "Captured Markdown changed since search; repeat the search before citing.",
                http_status=409,
            )
        outcome["data"] = data
        if data["support"] == "tile":
            outcome["status"] = "partial"
            outcome["warnings"].append(
                "Tile verified. A unique OCR line or DOM element band is unavailable."
            )

    _run_agent("cite", operation, json_output=json_output, api_base=api_base)


@cli.command()
def embedders(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """List available text-embedder backends (GET /embedders)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/embedders")
        response.raise_for_status()
        data = response.json()
    console.print(f"[dim]default=[bold]{data.get('default')}[/bold][/]")
    for name in data.get("embedders", []):
        console.print(f"  - {name}")


@cli.command()
def embed(
    text: str = typer.Argument(..., help="Text to embed (returns 1536-dim float32 vector)"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Compute a deterministic embedding vector (POST /embeddings/text).

    Uses the built-in hash-bucket-v1 embedder; no model weights required.
    The output is a 1536-dim L2-normalized float32 vector suitable for
    /jobs/{id}/embeddings/search.
    """
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.post(f"{api_root}/embeddings/text", json={"text": text})
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"[dim]model={data['model']} dim={data['dim']} text_chars={data['text_chars']}[/]"
    )
    head = ", ".join(f"{v:.4f}" for v in data["vector"][:8])
    console.print(f"  vector[:8]=[{head}, ...]")


@cli.command(name="events-json")
def events_json(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    since: Optional[str] = typer.Option(None, "--since", help="ISO timestamp cursor"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Single-shot JSON dump of the event log (vs. the streaming NDJSON from `mdwb events`).

    Hits GET /jobs/{id}/events.json.
    """
    api_root = _resolve_settings(api_base).base_url
    params: dict = {}
    if since:
        params["since"] = since
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/events.json", params=params)
        response.raise_for_status()
        typer.echo(json.dumps(response.json(), indent=2))


@cli.command(name="links")
def links_cmd(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    source: Optional[str] = typer.Option(
        None,
        "--source",
        help="Filter to a specific source: dom|ocr|pdf|both|other",
    ),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Per-source link breakdown (GET /jobs/{id}/links)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/links")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    counts = data.get("counts") or {}
    console.print(f"[dim]{data['total']} anchors across sources:[/] {counts}")
    for src, items in (data.get("by_source") or {}).items():
        if source and src != source:
            continue
        console.print(f"  [bold]{src}[/] ({len(items)}):")
        for item in items[:10]:
            console.print(
                f"    - {item.get('text') or '<no text>'}  {item.get('href')}", markup=False
            )
        if len(items) > 10:
            console.print(f"    ... ({len(items) - 10} more; --json prints all)")


@cli.command(name="artifacts")
def artifacts_cmd(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Enumerate every artifact file (GET /jobs/{id}/artifacts)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/artifacts")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(f"[dim]artifact_root={data['artifact_root']}[/]")
    console.print(f"  {data['file_count']} files, {data['total_bytes']} bytes total")
    for f in data.get("files", []):
        console.print(f"  - {f['path']:60s}  {f['size']:>10d}  ({f['kind']})")
    if data.get("synthetic"):
        console.print("[bold]synthetic endpoints (computed on demand):[/]")
        for label, url in data["synthetic"].items():
            console.print(f"  - {label:25s}  {url}")


@cli.command()
def cancel(
    job_id: str = typer.Argument(..., help="Job to cancel"),
    reason: str = typer.Option(
        "cancelled by user", "--reason", help="Cancellation reason recorded on the job"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Cancel an in-flight job (POST /jobs/{id}/cancel)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.post(
            f"{api_root}/jobs/{job_id}/cancel",
            params={"reason": reason},
        )
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
    else:
        console.print(f"[yellow]Cancelled {job_id}[/]: state={data.get('state')}")


@cli.command(name="tags")
def tags_cmd(
    job_id: str = typer.Argument(..., help="Job identifier"),
    action: str = typer.Argument("list", help="list|add|rm"),
    tag: Optional[list[str]] = typer.Argument(
        None, help="Tag value(s) (for add/rm); repeat for multiple"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Manage tags on a job (list/add/rm)."""
    api_root = _resolve_settings(api_base).base_url
    if action == "list":
        # Use the existing single-tag GET to fetch the current set
        with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
            # We added a /jobs/{id}/tags multi-add but no list endpoint;
            # use the add endpoint's response shape by reading from /jobs/{id}
            response = client.get(f"{api_root}/jobs/{job_id}")
            response.raise_for_status()
            data = response.json()
        tags = data.get("tags") or []
        if json_output:
            typer.echo(json.dumps({"job_id": job_id, "tags": tags}, indent=2))
        else:
            if not tags:
                console.print(f"  {job_id} has no tags")
            else:
                for t in tags:
                    console.print(f"  - {t}")
    elif action == "add":
        if not tag:
            raise typer.BadParameter("add requires at least one tag")
        with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
            response = client.post(
                f"{api_root}/jobs/{job_id}/tags",
                json={"tags": list(tag)},
            )
            response.raise_for_status()
            data = response.json()
        if json_output:
            typer.echo(json.dumps(data, indent=2))
        else:
            console.print(f"[green]Tags updated[/]: {data.get('tags')}")
    elif action == "rm":
        if not tag or len(tag) != 1:
            raise typer.BadParameter("rm requires exactly one tag")
        with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
            response = client.delete(
                f"{api_root}/jobs/{job_id}/tag/{quote(tag[0], safe='')}",
            )
            response.raise_for_status()
            data = response.json()
        if json_output:
            typer.echo(json.dumps(data, indent=2))
        else:
            console.print(f"[green]Removed[/]: tags={data.get('tags')}")
    else:
        raise typer.BadParameter(f"Unknown action {action!r}; use list|add|rm")


@cli.command(name="batch-status")
def batch_status_cmd(
    job_ids: Optional[list[str]] = typer.Argument(
        None, help="Job ids (one or more); omit to read from stdin (one per line)."
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Bulk-poll N job ids in one call (POST /jobs/batch/status)."""
    api_root = _resolve_settings(api_base).base_url
    ids: list[str] = list(job_ids or [])
    if not ids:
        # Read from stdin
        stdin_data = sys.stdin.read()
        ids = [line.strip() for line in stdin_data.splitlines() if line.strip()]
    if not ids:
        raise typer.BadParameter("Provide at least one job id (or pipe via stdin).")
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.post(
            f"{api_root}/jobs/batch/status",
            json={"job_ids": ids},
        )
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    for s in data.get("statuses", []):
        marker = "[cyan]hit[/]" if s.get("cache_hit") else " "
        console.print(f"  {s['job_id'][:8]:8s} [{s['state']:>9s}] {marker} {s.get('url', '')[:60]}")


@beads_cli.command("health")
def beads_health(
    out: Optional[Path] = typer.Option(
        None, "--out", help="JSONL output path (default: ops/bead_health.jsonl)"
    ),
    read: bool = typer.Option(False, "--read", help="Print the most recent snapshot and exit."),
) -> None:
    """Run or read the bead-health telemetry.

    ``mdwb beads health`` (no args) computes a fresh snapshot from ``br list``
    and appends it to ``ops/bead_health.jsonl`` (or ``--out``).

    ``mdwb beads health --read`` prints the most recent snapshot.
    """
    from scripts import bead_health

    out_path = out or Path(
        _load_cli_config()("MDWB_BEAD_HEALTH_OUT", default=str(bead_health.DEFAULT_OUTPUT))
    )
    if read:
        snap = bead_health.read_latest(out_path)
        typer.echo(json.dumps(snap, indent=2))
        return
    written = bead_health.write_report(out_path)
    snap = bead_health.read_latest(out_path)
    console.print(f"[green]Wrote bead-health snapshot to {written}[/]")
    console.print(f"  total={snap.get('total')}  by_status={snap.get('by_status')}")
    age = snap.get("open_age") or {}
    if age.get("count", 0) > 0:
        console.print(
            f"  open_age: oldest={age['oldest_days']}d  "
            f"median={age['median_days']}d  p95={age['p95_days']}d"
        )


@cli.command()
def share(
    job_id: str = typer.Argument(..., help="Job to share"),
    ttl_seconds: int = typer.Option(86_400, "--ttl", help="Token TTL in seconds (default 24h)"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Mint a signed share token (POST /jobs/{id}/share).

    Anyone with the token can GET /jobs/share/{token} to view a redacted
    public snapshot without an API key. Default TTL is 24 hours.
    """
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.post(
            f"{api_root}/jobs/{job_id}/share",
            params={"ttl_seconds": ttl_seconds},
        )
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
    else:
        console.print(
            f"[green]Share token issued[/]: expires={data['expires_at']}  "
            f"share_url={data['share_url']}"
        )
        console.print(f"  token: {data['token']}")


@cli.command(name="store-embeddings")
def store_embeddings_cmd(
    job_id: str = typer.Argument(..., help="Job identifier"),
    model: Optional[str] = typer.Option(
        None, "--model", help="Embedding backend; defaults to the server's capture backend"
    ),
    replace: bool = typer.Option(False, "--replace/--no-replace"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Re-compute and persist passage embeddings (POST /jobs/{id}/embeddings/store)."""
    api_root = _resolve_settings(api_base).base_url
    body: dict[str, Any] = {"replace": replace}
    if model is not None:
        body["model"] = model
    with _client(_resolve_settings(api_root), http2=http2, timeout=60.0) as client:
        response = client.post(
            f"{api_root}/jobs/{job_id}/embeddings/store",
            json=body,
        )
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
    else:
        console.print(
            f"[green]Embeddings stored[/]: model={data['model']}  "
            f"stored={data['stored']}  replaced={data['replaced']}  dim={data['dim']}"
        )


@cli.command(name="schema.json")
def schema_json_cmd(
    out: Optional[Path] = typer.Option(
        None, "--out", help="Write JSON to file (default: stdout pretty-print)"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Print or save the live /schema.json payload for offline reference."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/schema.json")
        response.raise_for_status()
        data = response.json()
    payload = json.dumps(data, indent=2)
    if out:
        Path(out).write_text(payload, encoding="utf-8")
        console.print(f"[green]Wrote {out}[/] ({len(payload)} bytes)")
    else:
        typer.echo(payload)


@cli.command()
def health(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    ready: bool = typer.Option(False, "--ready", help="Hit /health/ready (503 if watchdog down)"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Hit /health/live (or /health/ready with --ready) and print the response."""
    api_root = _resolve_settings(api_base).base_url
    path = "/health/ready" if ready else "/health/live"
    with _client(_resolve_settings(api_root), http2=http2, timeout=10.0) as client:
        response = client.get(f"{api_root}{path}")
        body = (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        if response.status_code != 200:
            console.print(f"[red]{path} returned {response.status_code}[/]  body={body}")
            raise typer.Exit(code=1)
    if json_output:
        typer.echo(json.dumps({"status_code": response.status_code, "body": body}, indent=2))
        return
    console.print(f"[green]{path}[/]: status={response.status_code}  body={body}")


@admin_cli.command("stats")
def admin_stats(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Per-day counts (last 90 days) + per-state + per-embedder (GET /admin/stats)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/admin/stats")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"[bold]total jobs[/] {data.get('total', 0)}  cache_hits={data.get('cache_hits', 0)}"
    )
    by_state = data.get("by_state", {})
    for st, n in sorted(by_state.items(), key=lambda x: -x[1]):
        console.print(f"  {st:>12s}  {n}")
    by_day = data.get("by_day", {})
    if by_day:
        console.print(f"[dim]  last 90 days: {len(by_day)} active days[/]")
    embedder_counts = data.get("embedder_counts", {})
    if embedder_counts:
        console.print("[bold]embedder usage[/]")
        for name, n in sorted(embedder_counts.items(), key=lambda x: -x[1]):
            console.print(f"  {name:>20s}  {n}")


@admin_cli.command("prune")
def admin_prune(
    older_than_days: int = typer.Option(
        ..., "--older-than-days", help="Delete DONE/FAILED jobs older than N days"
    ),
    state: Optional[str] = typer.Option(None, "--state", help="Restrict to a given state"),
    yes: bool = typer.Option(False, "--yes", help="Skip the dry-run confirmation"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Bulk-delete jobs older than N days (POST /admin/jobs/prune)."""
    if not yes:
        confirmed = typer.confirm(
            f"Delete jobs older than {older_than_days} days? Start with --dry-run via no --yes to preview.",
            default=False,
        )
        if not confirmed:
            raise typer.Abort()
    api_root = _resolve_settings(api_base).base_url
    body: dict = {"older_than_days": older_than_days, "dry_run": not yes}
    if state:
        body["state"] = state
    with _client(_resolve_settings(api_root), http2=http2, timeout=120.0) as client:
        response = client.post(f"{api_root}/admin/jobs/prune", json=body)
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    if data.get("dry_run"):
        console.print(
            f"[yellow]dry-run[/]: {data.get('candidates', 0)} candidates  cutoff={data.get('cutoff')}"
        )
    else:
        console.print(
            f"[green]Pruned[/]: {data.get('deleted', 0)}/{data.get('candidates', 0)} jobs"
        )


@admin_cli.command("cache-invalidate")
def admin_cache_invalidate(
    url: str = typer.Argument(..., help="URL to evict from the capture cache"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Drop a specific URL from the capture cache (POST /admin/cache/invalidate)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.post(f"{api_root}/admin/cache/invalidate", params={"url": url})
        response.raise_for_status()
        data = response.json()
    if data.get("removed"):
        console.print(f"[green]Invalidated[/]: {url}")
    else:
        console.print(f"[yellow]Not in cache:[/] {url}")


@admin_cli.command("cache-clear")
def admin_cache_clear(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Clear the in-process cache (POST /admin/cache/clear)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.post(f"{api_root}/admin/cache/clear")
        response.raise_for_status()
        data = response.json()
    console.print(
        f"[green]Cache cleared[/]: {data.get('cache_name')} "
        f"cleared_entries={data.get('cleared_entries')} "
        f"at={data.get('cleared_at')}"
    )


@cli.command()
def metrics(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Pretty-print /metrics/job-counts + /metrics/embedders (one HTTP call each)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        counts = client.get(f"{api_root}/metrics/job-counts").json()
        embedders = client.get(f"{api_root}/metrics/embedders").json()
    if json_output:
        typer.echo(json.dumps({"counts": counts, "embedders": embedders}, indent=2))
        return
    console.print(f"[bold]total jobs[/] {counts.get('total', 0)}")
    for state, n in sorted((counts.get("by_state") or {}).items(), key=lambda x: -x[1]):
        console.print(f"  {state:>12s}  {n}")
    by_day = counts.get("by_day") or {}
    if by_day:
        console.print(f"[dim]  last 30 days: {len(by_day)} active days[/]")
    console.print(f"[bold]embedder usage[/] {embedders.get('default')} (default)")
    for name, n in sorted((embedders.get("counts") or {}).items(), key=lambda x: -x[1]):
        console.print(f"  {name:>20s}  {n}")


def _batch_snapshot(
    value: Any,
    *,
    batch_id: str | None = None,
    urls: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Refuse an unkeyed, reordered, or contradictory durable parent receipt."""
    from app.schemas import BatchJobResponse

    result = BatchJobResponse.model_validate(value, strict=True).model_dump(mode="json")
    identity = result.get("batch_id")
    if not isinstance(identity, str) or not identity.strip() or len(identity) > 128:
        raise ValueError("Missing durable batch identifier")
    if batch_id is not None and identity != batch_id:
        raise ValueError("Batch identity changed")
    if result.get("state") not in {"running", "completed", "failed", "cancelled"}:
        raise ValueError("Unrecognized batch state")
    items = result["items"]
    if not 1 <= result["submitted"] <= 200 or len(items) != result["submitted"]:
        raise ValueError("Batch membership is incomplete")
    if urls is not None and [item["url"] for item in items] != list(urls):
        raise ValueError("Batch URLs or their order changed")
    for field in (
        "pending",
        "admitted",
        "active",
        "completed",
        "cancelled",
        "unavailable",
        "failed",
        "queued",
        "cache_hits",
    ):
        if type(result.get(field)) is not int or not 0 <= result[field] <= result["submitted"]:
            raise ValueError("Invalid batch counters")
    if (
        type(result.get("cancel_requested")) is not bool
        or not result.get("created_at")
        or datetime.fromisoformat(result["created_at"]).tzinfo is None
    ):
        raise ValueError("Missing durable batch metadata")
    active = {
        "QUEUED",
        "BROWSER_STARTING",
        "NAVIGATING",
        "SCROLLING",
        "CAPTURING",
        "TILING",
        "OCR_SUBMITTING",
        "OCR_WAITING",
        "STITCHING",
        "PERSISTING",
    }
    for index, item in enumerate(items):
        if type(item.get("index")) is not int or item["index"] != index:
            raise ValueError("Batch slot identity changed")
        admission = item.get("admission_status")
        if admission not in {"pending", "admitted", "failed", "cancelled", "unavailable"}:
            raise ValueError("Invalid batch slot status")
        if admission in {"pending", "admitted"} and (
            not isinstance(item.get("job_id"), str) or not item["job_id"].strip()
        ):
            raise ValueError("Batch slot has no reserved capture identifier")
        if admission == "admitted" and item.get("state") not in active | _TERMINAL_STATES:
            raise ValueError("Admitted slot has no valid capture state")
        if result["state"] != "running" and (
            admission == "pending" or (admission == "admitted" and item["state"] in active)
        ):
            raise ValueError("Terminal batch still contains pending work")
    counts = {
        "pending": sum(item["admission_status"] == "pending" for item in items),
        "active": sum(
            item["admission_status"] == "admitted" and item["state"] in active for item in items
        ),
        "completed": sum(
            item["admission_status"] == "admitted" and item["state"] == "DONE" for item in items
        ),
        "failed": sum(
            item["admission_status"] in {"failed", "unavailable"}
            or (item["admission_status"] == "admitted" and item["state"] == "FAILED")
            for item in items
        ),
        "cancelled": sum(
            item["admission_status"] == "cancelled"
            or (item["admission_status"] == "admitted" and item["state"] == "CANCELLED")
            for item in items
        ),
        "unavailable": sum(item["admission_status"] == "unavailable" for item in items),
    }
    if any(result[field] != count for field, count in counts.items()):
        raise ValueError("Batch counters disagree with its slots")
    if result["state"] == "completed" and (
        result["completed"] != len(items)
        or any(
            result[field] for field in ("pending", "active", "failed", "cancelled", "unavailable")
        )
        or any(item["admission_status"] != "admitted" or item["state"] != "DONE" for item in items)
    ):
        raise ValueError("Completed batch contains unsuccessful captures")
    return result


def _batch_api_root(api_base: str) -> str:
    """Append API routes to the configured path, never to a query or fragment."""
    try:
        endpoint = urlsplit(api_base)
        if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
            raise ValueError("Invalid API origin")
        _ = endpoint.port
    except ValueError as exc:
        raise typer.BadParameter(
            "API base must be an absolute HTTP or HTTPS URL.", param_hint="--api-base"
        ) from exc
    return urlunsplit((endpoint.scheme, endpoint.netloc, endpoint.path.rstrip("/"), "", ""))


def _batch_command(
    arguments: list[str],
    *,
    api_root: str,
    http2: bool,
    json_output: bool,
) -> str:
    endpoint = urlsplit(api_root)
    safe_endpoint = urlunsplit(
        (endpoint.scheme, endpoint.netloc.rsplit("@", 1)[-1], endpoint.path, "", "")
    )
    arguments = [*arguments, "--api-base", safe_endpoint]
    if not http2:
        arguments.append("--no-http2")
    if json_output:
        arguments.append("--json")
    return shlex.join(arguments)


def _batch_error(
    exc: Exception | KeyboardInterrupt,
    *,
    json_output: bool,
    next_actions: list[str],
    idempotency_key: str | None = None,
    snapshot: dict[str, Any] | None = None,
) -> NoReturn:
    interrupted = isinstance(exc, KeyboardInterrupt)
    if interrupted:
        error = {
            "code": "interrupted",
            "message": "Stopped waiting; inspect the persisted batch to continue.",
        }
    elif isinstance(exc, httpx.HTTPStatusError):
        error = _agent_http_error(exc.response)
    elif isinstance(exc, httpx.RequestError):
        error = {"code": "unavailable", "message": "Could not reach the batch API."}
    else:
        error = {"code": "invalid_response", "message": "The API returned an invalid batch result."}
    if (
        snapshot is None
        and idempotency_key is not None
        and not isinstance(exc, httpx.HTTPStatusError)
    ):
        error = {
            "code": "admission_uncertain",
            "message": "Could not confirm batch admission. Retry the recovery command with the same key.",
        }
    output: dict[str, Any] = {**(snapshot or {}), "error": error, "next_actions": next_actions}
    if idempotency_key is not None:
        output["idempotency_key"] = idempotency_key
    if snapshot is not None:
        output["completion"] = _batch_completion(snapshot)
        output["completion"]["ok"] = False
        if interrupted:
            output["completion"]["interrupted"] = True
    if json_output:
        typer.echo(json.dumps(output, ensure_ascii=False))
    else:
        typer.echo(error["message"], err=True)
        for action in next_actions:
            typer.echo(f"Continue with: {action}", err=True)
    raise typer.Exit(130 if interrupted else 1)


def _observe_batch(
    client: httpx.Client,
    snapshot: dict[str, Any],
    *,
    api_root: str,
    poll_interval: float,
) -> Iterable[dict[str, Any]]:
    """Observe the durable parent, including slots admitted after the first response."""
    yield snapshot
    failures = 0
    batch_id = snapshot["batch_id"]
    urls = [item["url"] for item in snapshot["items"]]
    job_ids = [item["job_id"] for item in snapshot["items"]]
    while snapshot["state"] == "running":
        try:
            response = client.get(f"{api_root}/batches/{quote(batch_id, safe='')}")
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            failures += 1
            code = exc.response.status_code
            if failures >= 3 or (code not in {408, 429} and code < 500):
                raise
            time.sleep(poll_interval)
            continue
        except httpx.RequestError:
            failures += 1
            if failures >= 3:
                raise
            time.sleep(poll_interval)
            continue
        snapshot = _batch_snapshot(response.json(), batch_id=batch_id, urls=urls)
        if [item["job_id"] for item in snapshot["items"]] != job_ids:
            raise ValueError("Reserved batch capture identifiers changed")
        failures = 0
        yield snapshot
        if snapshot["state"] == "running":
            time.sleep(poll_interval)


def _batch_completion(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ok": snapshot["state"] == "completed",
        "total": snapshot["submitted"],
        "done": snapshot["completed"],
        "failed": snapshot["failed"],
        "cancelled": snapshot["cancelled"],
        "unavailable": snapshot["unavailable"],
        "pending": snapshot["pending"],
        "items": snapshot["items"],
    }


def _print_batch_summary(snapshot: Mapping[str, Any]) -> None:
    typer.echo(
        f"batch_id={snapshot['batch_id']} state={snapshot['state']}: "
        f"{snapshot['completed']} done / {snapshot['failed']} failed / "
        f"{snapshot['cancelled']} cancelled / {snapshot['unavailable']} unavailable / {snapshot['pending']} pending"
    )
    if snapshot["cancel_requested"] and snapshot["state"] == "running":
        typer.echo("Cancellation requested; admitted captures are still stopping.")


@cli.command()
def batch(
    urls: Optional[str] = typer.Argument(
        None, help="Path to a file with one URL per line, or `-` for stdin. Omit to read stdin."
    ),
    url_inline: Optional[list[str]] = typer.Option(
        None, "--url", help="Inline URL(s) to capture (repeatable)."
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    capture_mode: CaptureMode = typer.Option(
        "screenshot", "--capture-mode", help=_CAPTURE_MODE_HELP
    ),
    profile: Optional[str] = typer.Option(None, "--profile"),
    ocr_policy: Optional[str] = typer.Option(None, "--ocr-policy"),
    priority: CapturePriority = typer.Option(
        "normal", "--priority", help="Redis queue for every batch item."
    ),
    tag: Optional[list[str]] = typer.Option(
        None, "--tag", help="Tag applied to every job (repeat for multiple)."
    ),
    reuse_cache: bool = typer.Option(True, "--reuse-cache/--no-cache"),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Recover the same durable batch; use a fresh key for intentional new work.",
    ),
    watch: bool = typer.Option(
        True,
        "--watch/--no-watch",
        "--wait/--no-wait",
        help="Wait for every batch slot; exit nonzero on any failure.",
    ),
    poll_interval: float = typer.Option(
        1.0, "--poll-interval", min=0.01, help="Seconds between parent status polls."
    ),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Persist an ordered URL batch and recover its work with a stable operation key."""
    from app.schemas import BatchJobRequest

    try:
        admission_key = _admission_key(idempotency_key)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--idempotency-key") from exc
    if not math.isfinite(poll_interval):
        raise typer.BadParameter("Poll interval must be finite.", param_hint="--poll-interval")
    payload_urls: list[str] = []
    if url_inline:
        payload_urls.extend(url_inline)
    if urls:
        if urls == "-":
            stdin_data = sys.stdin.read()
            payload_urls.extend(line.strip() for line in stdin_data.splitlines() if line.strip())
        else:
            p = Path(urls)
            if not p.exists():
                raise typer.BadParameter(f"File not found: {urls}")
            payload_urls.extend(line.strip() for line in p.read_text().splitlines() if line.strip())
    if not payload_urls:
        raise typer.BadParameter("No URLs provided. Pass --url, a file path, or `-` for stdin.")
    if len(payload_urls) > 200:
        raise typer.BadParameter(f"Too many URLs ({len(payload_urls)}). Max 200 per batch.")
    api_settings = _resolve_settings(api_base)
    api_root = _batch_api_root(api_settings.base_url)
    body: dict[str, Any] = {
        "urls": payload_urls,
        "reuse_cache": reuse_cache,
    }
    if capture_mode != "screenshot":
        body["capture_mode"] = capture_mode
    if profile:
        body["profile_id"] = profile
    if ocr_policy:
        body["ocr_policy"] = ocr_policy
    if priority != "normal":
        body["priority"] = priority
    if tag:
        body["tags"] = list(tag)
    try:
        body = BatchJobRequest.model_validate(body).model_dump(mode="json", exclude_unset=True)
    except ValueError as exc:
        raise typer.BadParameter("Invalid batch profile, OCR policy, tags, or URLs.") from exc
    recovery_args = ["mdwb", "batch", f"--idempotency-key={admission_key}"]
    recovery_args.extend(f"--url={url}" for url in body["urls"])
    recovery_args.append("--reuse-cache" if reuse_cache else "--no-cache")
    for option, field in (
        ("--capture-mode", "capture_mode"),
        ("--profile", "profile_id"),
        ("--ocr-policy", "ocr_policy"),
        ("--priority", "priority"),
    ):
        if body.get(field) is not None:
            recovery_args.append(f"{option}={body[field]}")
    for label in body.get("tags", []):
        recovery_args.append(f"--tag={label}")
    recovery_args.extend(
        ["--watch" if watch else "--no-watch", "--poll-interval", str(poll_interval)]
    )
    next_actions = [
        _batch_command(recovery_args, api_root=api_root, http2=http2, json_output=json_output)
    ]
    typer.echo(f"Idempotency key: {admission_key}", err=True)
    result: dict[str, Any] | None = None
    try:
        with _client(api_settings, http2=http2, timeout=60.0) as client:
            response = _post_job_admission(
                client,
                f"{api_root}/jobs/batch",
                payload=body,
                idempotency_key=admission_key,
            )
            response.raise_for_status()
            result = _batch_snapshot(response.json(), urls=body["urls"])
            next_actions = [
                _batch_command(
                    ["mdwb", "batches", "show", result["batch_id"], *(["--wait"] if watch else [])],
                    api_root=api_root,
                    http2=http2,
                    json_output=json_output,
                )
            ]
            if not json_output:
                typer.echo(f"Batch submitted: {result['submitted']} URLs")
            observations = (
                _observe_batch(client, result, api_root=api_root, poll_interval=poll_interval)
                if watch
                else [result]
            )
            for result in observations:
                if not json_output:
                    _print_batch_summary(result)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, KeyboardInterrupt) as exc:
        _batch_error(
            exc,
            json_output=json_output,
            next_actions=next_actions,
            idempotency_key=admission_key,
            snapshot=result,
        )
    assert result is not None
    result["idempotency_key"] = admission_key
    result["next_actions"] = next_actions
    if watch:
        result["completion"] = _batch_completion(result)
        if not json_output:
            typer.echo(f"Completion: {result['state']}")
    if json_output:
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
    if result["state"] in {"failed", "cancelled"} or any(
        result[field] for field in ("failed", "cancelled", "unavailable")
    ):
        raise typer.Exit(1)


@batches_cli.command("list")
def batches_list(
    limit: int = typer.Option(50, "--limit", min=1, max=100),
    offset: int = typer.Option(0, "--offset", min=0),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Find this account's durable batches, including after client or server restarts."""
    from app.schemas import BatchListResponse

    try:
        settings = _resolve_settings(api_base)
        api_root = _batch_api_root(settings.base_url)
        with _client(settings, http2=http2) as client:
            response = client.get(f"{api_root}/batches", params={"limit": limit, "offset": offset})
            response.raise_for_status()
            result = BatchListResponse.model_validate(response.json(), strict=True).model_dump(
                mode="json"
            )
        result["items"] = [_batch_snapshot(item) for item in result["items"]]
        if (
            result["filtered"] != len(result["items"])
            or result["total"] < result["filtered"]
            or result["limit"] != limit
            or result["offset"] != offset
        ):
            raise ValueError("Batch catalog counts or page changed")
    except (httpx.HTTPError, ValueError, TypeError, KeyError, KeyboardInterrupt) as exc:
        _batch_error(exc, json_output=json_output, next_actions=[])
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    typer.echo(f"Showing {result['filtered']} of {result['total']} batches; offset={offset}.")
    for item in result["items"]:
        _print_batch_summary(item)


@batches_cli.command("show")
def batches_show(
    batch_id: str = typer.Argument(..., help="Identifier from batch submission or batches list"),
    watch: bool = typer.Option(
        False, "--watch/--no-watch", "--wait/--no-wait", help="Wait for every persisted batch slot."
    ),
    poll_interval: float = typer.Option(1.0, "--poll-interval", min=0.01),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Inspect original slot order and resume waiting for pending admissions."""
    if not math.isfinite(poll_interval):
        raise typer.BadParameter("Poll interval must be finite.", param_hint="--poll-interval")
    settings = _resolve_settings(api_base)
    api_root = _batch_api_root(settings.base_url)
    next_actions = [
        _batch_command(
            ["mdwb", "batches", "show", batch_id, *(["--wait"] if watch else [])],
            api_root=api_root,
            http2=http2,
            json_output=json_output,
        )
    ]
    result: dict[str, Any] | None = None
    try:
        with _client(settings, http2=http2) as client:
            response = client.get(f"{api_root}/batches/{quote(batch_id, safe='')}")
            response.raise_for_status()
            result = _batch_snapshot(response.json(), batch_id=batch_id)
            observations = (
                _observe_batch(client, result, api_root=api_root, poll_interval=poll_interval)
                if watch
                else [result]
            )
            for result in observations:
                if not json_output:
                    _print_batch_summary(result)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, KeyboardInterrupt) as exc:
        _batch_error(exc, json_output=json_output, next_actions=next_actions, snapshot=result)
    assert result is not None
    if watch:
        result["completion"] = _batch_completion(result)
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
    else:
        for item in result["items"]:
            state = (
                item["state"]
                if item["admission_status"] == "admitted"
                else item["admission_status"]
            )
            typer.echo(
                f"  {item['index'] + 1}. [{state}] {item['url']} job_id={item.get('job_id') or '—'}"
            )
    if result["state"] in {"failed", "cancelled"} or any(
        result[field] for field in ("failed", "cancelled", "unavailable")
    ):
        raise typer.Exit(1)


@batches_cli.command("cancel")
def batches_cancel(
    batch_id: str = typer.Argument(..., help="Identifier of the batch to stop"),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Cancel pending admissions and request cancellation of admitted captures."""
    settings = _resolve_settings(api_base)
    api_root = _batch_api_root(settings.base_url)
    next_actions = [
        _batch_command(
            ["mdwb", "batches", "show", batch_id, "--wait"],
            api_root=api_root,
            http2=http2,
            json_output=json_output,
        )
    ]
    try:
        with _client(settings, http2=http2) as client:
            response = client.post(f"{api_root}/batches/{quote(batch_id, safe='')}/cancel")
            response.raise_for_status()
            result = _batch_snapshot(response.json(), batch_id=batch_id)
        if result["state"] == "running" and not result["cancel_requested"]:
            raise ValueError("Cancellation was not acknowledged")
    except (httpx.HTTPError, ValueError, TypeError, KeyError, KeyboardInterrupt) as exc:
        _batch_error(exc, json_output=json_output, next_actions=next_actions)
    result["next_actions"] = next_actions
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
    else:
        _print_batch_summary(result)
        typer.echo(f"Inspect progress with: {next_actions[0]}")


@cli.command()
def schema(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON."),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Print the live agent-oriented /schema payload.

    This is a thin wrapper around GET /schema — the endpoint that exists
    specifically so AI agents can orient without reading source code.
    """
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/schema")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    typer.echo(f"{data.get('service', 'markdown-web-browser')} v{data.get('version', '?')}")
    typer.echo(data.get("intent", ""))
    typer.echo("")
    for surface, items in (data.get("endpoints") or {}).items():
        typer.echo(f"== {surface} ==")
        for endpoint, desc in items.items():
            typer.echo(f"  {endpoint}")
            typer.echo(f"    {desc}")
        typer.echo("")
    if data.get("agent_tips"):
        typer.echo("== agent_tips ==")
        for tip in data["agent_tips"]:
            typer.echo(f"  - {tip}")


@cli.command()
def slo(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json", help="Emit raw JSON instead of a table."),
    budget_file: Optional[Path] = typer.Option(
        None,
        "--budget-file",
        help="Path to the SLO budget YAML (defaults to scripts/slo_budgets.yaml if present).",
    ),
) -> None:
    """Print the latest capture/OCR SLO rollup.

    Hits /metrics/slo (which runs compute_slo_summary in-process against the
    freshest manifest index) and prints the per-category p50/p95 + breaches.
    """
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=False, timeout=15.0) as client:
        response = client.get(f"{api_root}/metrics/slo")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    if data.get("status") == "no-data":
        typer.echo("No manifests recorded yet. Run a capture or smoke first.")
        return
    typer.echo(
        f"SLO rollup generated_at={data.get('generated_at')} entries={data.get('entry_count', 0)}"
    )
    for category, metrics in (data.get("categories") or {}).items():
        if not isinstance(metrics, dict):
            continue
        p50 = metrics.get("p50_total_ms") or metrics.get("p50_ms") or "-"
        p95 = metrics.get("p95_total_ms") or metrics.get("p95_ms") or "-"
        breaches = metrics.get("breach_count") or metrics.get("breaches") or 0
        budget = metrics.get("budget_p95_ms") or "-"
        typer.echo(f"  {category:>20s}  p50={p50}  p95={p95}  budget={budget}  breaches={breaches}")


def _command_catalog() -> dict[str, str]:
    """Every command as this program accepts it, with the first sentence of its help."""
    found: dict[str, str] = {}

    def walk(group: Any, words: list[str]) -> None:
        for name, command in group.commands.items():
            if command.hidden:
                continue
            subcommands = getattr(command, "commands", None)
            if not subcommands or command.invoke_without_command:
                pieces = command.collect_usage_pieces(typer.Context(command, info_name=name))
                usage = (
                    []
                    if subcommands is not None
                    else [piece for piece in pieces if piece != "[OPTIONS]"]
                )
                found[" ".join([*words, name, *usage])] = command.get_short_help_str(160)
            if subcommands:
                walk(command, [*words, name])

    walk(typer.main.get_command(cli), ["mdwb"])
    return found


@cli.command()
def discover(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON instead of text."),
    live: bool = typer.Option(
        True,
        "--live/--no-live",
        help="Augment the static catalog with the live /openapi.json summary (offline-safe).",
    ),
) -> None:
    """Print a machine-friendly catalog of every endpoint + command.

    Lists this program's own commands next to the most used endpoints, and adds
    the live FastAPI OpenAPI schema so an agent can discover what the running
    server actually exposes without reading source code.
    """
    api_root = _resolve_settings(api_base).base_url  # validated for default api base
    live_endpoints: list[dict[str, Any]] = []
    if live:
        try:
            with _client(_resolve_settings(api_root), http2=False, timeout=10.0) as client:
                schema_resp = client.get(f"{api_root}/openapi.json")
                schema_resp.raise_for_status()
                schema = schema_resp.json()
            for path, ops in schema.get("paths", {}).items():
                for method, info in ops.items():
                    if method.lower() not in {"get", "post", "put", "delete", "patch"}:
                        continue
                    summary = (info or {}).get("summary") or (info or {}).get("description", "")
                    live_endpoints.append(
                        {"method": method.upper(), "path": path, "summary": summary[:200]}
                    )
        except Exception as exc:  # pragma: no cover - offline-safe
            typer.echo(f"discover: live schema fetch failed: {exc}", err=True)

    catalog = {
        "api": {
            "POST /jobs": "Create a capture (returns job_id; supports profile_id, ocr_policy, reuse_cache)",
            "POST /jobs/crawl": "Start a bounded breadth-first crawl using the capture pipeline",
            "POST /replay": "Replay a stored manifest",
            "GET /jobs/{id}": "Fetch latest job snapshot",
            "GET /jobs/{id}/stream": "SSE: live state + manifest progress",
            "GET /jobs/{id}/events": "NDJSON: structured event log",
            "GET /jobs/{id}/links.json": "DOM-harvested anchors/forms/headings",
            "GET /jobs/{id}/manifest.json": "Full CfT + timings + OCR telemetry",
            "GET /jobs/{id}/result.md": "Final Markdown output",
            "GET /jobs/{id}/artifact/highlight": "HTML viewer for a tile region",
            "GET /jobs/{id}/artifacts": "List every artifact with its path",
            "GET /jobs/{id}/artifact/{path}": "Read any artifact, such as links.json or artifact/dom.html",
            "POST /jobs/{id}/embeddings/search": "Search sqlite-vec section embeddings",
            "POST /jobs/{id}/webhooks": "Register a webhook callback",
            "GET /jobs/{id}/webhooks": "List active webhook subscriptions",
            "DELETE /jobs/{id}/webhooks": "Remove a webhook (by id or url)",
            "GET /crawl/{id}": "Live crawl status",
            "GET /crawl": "List this account's persisted crawls with status and pagination filters",
            "POST /crawl/{id}/cancel": "Request durable cancellation and inspect the observed state",
            "GET /health": "Health check",
            "GET /metrics": "Prometheus scrape endpoint",
        },
        "cli": _command_catalog(),
        "artifacts": {
            "out.md": "Final Markdown with provenance comments",
            "links.json": "DOM-harvested anchors/forms/headings/meta",
            "artifact/dom.html": "Raw DOM capture",
            "artifact/tiles/tile_*.png": "Viewport-sweep tiles (1288 px long side)",
            "manifest.json": "CfT label/build + Playwright version + screenshot style hash + timings",
            "bundle.tar.zst": "Optional tarball (via jobs bundle)",
        },
        "capabilities": {
            "cache_key": "url + CfT + viewport + DSF + OCR model + profile (content-addressed)",
            "ocr_models": "Hosted (olmOCR-2-7B-1025-FP8 default) + local vLLM/SGLang adapters",
            "ocr_autotune": "Adaptive concurrency min->max based on latency/error",
            "profiles": "Persistent Chromium storage_state, slug-safe ids",
            "embeddings": "sqlite-vec section-level search (1536 dim)",
            "determinism": "Chrome for Testing pinned + reduced motion + animation freeze",
        },
    }
    catalog["api_live"] = {f"{e['method']} {e['path']}": e["summary"] for e in live_endpoints}

    if json_output:
        typer.echo(json.dumps(catalog, indent=2))
        return
    for surface, items in catalog.items():
        typer.echo(f"== {surface} ==")
        for endpoint, description in items.items():
            typer.echo(f"  {endpoint}")
            typer.echo(f"    {description}")
        typer.echo("")


@demo_cli.command("snapshot")
def demo_snapshot(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json", help="Print raw JSON instead of tables."),
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        help="Emit json or toon output (env: MWB_OUTPUT_FORMAT, TOON_DEFAULT_FORMAT).",
    ),
    stats: bool = typer.Option(
        False, "--stats", help="Show token savings comparison (JSON vs TOON bytes)."
    ),
) -> None:
    """Fetch the demo job snapshot from /jobs/demo."""

    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.get("/jobs/demo")
        response.raise_for_status()
        data = response.json()
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(data, output_format=resolved_format, show_stats=stats)
    else:
        _print_job(data)
        if links := data.get("links"):
            _print_links(links)


@demo_cli.command("links")
def demo_links(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json", help="Print raw JSON."),
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        help="Emit json or toon output (env: MWB_OUTPUT_FORMAT, TOON_DEFAULT_FORMAT).",
    ),
    stats: bool = typer.Option(
        False, "--stats", help="Show token savings comparison (JSON vs TOON bytes)."
    ),
) -> None:
    """Fetch the demo links JSON."""

    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.get("/jobs/demo/links.json")
        response.raise_for_status()
        data = response.json()
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(data, output_format=resolved_format, show_stats=stats)
    else:
        _print_links(data)


def _log_event(event: str, payload: str) -> None:
    if event == "state":
        console.print(f"[cyan]{payload}[/]")
        return
    if event == "progress":
        console.print(f"[magenta]{payload}[/]")
        return
    if event in {"warning", "warnings"}:
        console.print(f"[red]warning[/]: {payload}")
        return
    if event == "blocklist":
        data = _parse_json_payload(payload)
        if isinstance(data, dict):
            summary = ", ".join(f"{sel}:{count}" for sel, count in data.items()) or "no hits"
            console.print(f"[yellow]blocklist[/]: {summary}")
            return
    if event == "sweep":
        data = _parse_json_payload(payload) or {}
        stats = data.get("sweep_stats") or {}
        ratio = data.get("overlap_match_ratio")
        parts = []
        if ratio is not None:
            parts.append(f"ratio {float(ratio):.2f}")
        if stats.get("shrink_events"):
            parts.append(f"shrink {stats['shrink_events']}")
        if stats.get("retry_attempts"):
            parts.append(f"retries {stats['retry_attempts']}")
        summary = ", ".join(parts) or "no sweep data"
        console.print(f"[blue]sweep[/]: {summary}")
        return
    if event == "validation":
        data = _parse_json_payload(payload)
        if isinstance(data, list) and data:
            console.print(f"[red]validation[/]: {'; '.join(map(str, data))}")
            return
        console.print("[green]validation[/]: none")
        return
    if event == "seams":
        data = _parse_json_payload(payload)
        summary = _format_seam_log_summary(data)
        console.print(f"[blue]seams[/]: {summary}")
        return
    console.print(f"[bold]{event}[/]: {payload}")


def _extract_detail(response) -> str | None:  # noqa: ANN001
    try:
        data = response.json()
    except Exception:  # pragma: no cover - defensive
        return getattr(response, "text", None)
    if isinstance(data, dict):
        return data.get("detail") or data.get("error")
    return getattr(response, "text", None)


def _option_value(value):  # noqa: ANN001
    if _TyperOptionInfo and isinstance(value, _TyperOptionInfo):
        return value.default
    return value


def _delete_job_webhooks(
    client: httpx.Client,
    job_id: str,
    *,
    webhook_id: int | None,
    url: str | None,
) -> tuple[httpx.Response, dict[str, Any]]:
    payload: dict[str, Any] = {}
    if webhook_id is not None:
        payload["id"] = webhook_id
    if url:
        payload["url"] = url
    response = client.request("DELETE", f"/jobs/{job_id}/webhooks", json=payload or None)
    return response, payload


def _parse_json_payload(payload: str) -> Any:
    try:
        return json.loads(payload)
    except Exception:  # pragma: no cover - best effort
        return None


def _write_text_output(content: str, path: str | None, *, description: str) -> None:
    if path:
        out_path = Path(path)
        out_path.write_text(content, encoding="utf-8")
        console.print(f"[green]Saved {description} to {out_path}[/]")
    else:
        console.print(content)


def _write_binary_output(content: bytes, path: str | None, *, description: str) -> None:
    if path:
        out_path = Path(path)
        out_path.write_bytes(content)
        console.print(f"[green]Saved {description} to {out_path}[/]")
    else:
        console.print(content.decode("utf-8", errors="ignore"))


def _download_bundle(job_id: str, api_base: Optional[str], out: Optional[str]) -> None:
    from app.store import Store

    settings = _resolve_settings(api_base)
    target = Path(out or f"{job_id}-bundle.tar.zst")
    try:
        with tempfile.TemporaryDirectory(dir=target.parent) as staging:
            staged = Path(staging) / "bundle.tar.zst"
            with _client_ctx(settings) as client:
                with client.stream("GET", f"/jobs/{job_id}/artifact/bundle.tar.zst") as response:
                    if response.status_code == 404:
                        console.print(f"[red]Job {job_id} or bundle not found.[/]")
                        raise typer.Exit(code=1)
                    response.raise_for_status()
                    with staged.open("wb") as stream:
                        for chunk in response.iter_bytes():
                            stream.write(chunk)
            Store.load_bundle(staged, require_tiles=True)
            staged.replace(target)
    except (OSError, ValueError, httpx.HTTPError) as exc:
        typer.echo(f"Bundle download failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Saved bundle to {target}[/]")


def _import_bundle(
    bundle: Path,
    *,
    idempotency_key: str | None,
    api_base: str | None,
    http2: bool,
    outcome: dict[str, Any],
    agent: bool = False,
) -> dict[str, Any]:
    """Freeze a bounded upload once, then recover only the same archive admission."""
    from app.bundle_replay import MAX_BUNDLE_IMPORT_BYTES
    from app.schemas import BundleImportResponse

    try:
        explicit_key = _admission_key(idempotency_key) if idempotency_key is not None else None
    except ValueError as exc:
        raise _AgentFailure("invalid_request", str(exc)) from exc
    settings = _resolve_settings(api_base)
    api_root = _batch_api_root(settings.base_url)
    try:
        descriptor = os.open(bundle, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise _AgentFailure("invalid_bundle", "Cannot open the capture bundle.") from exc
    with os.fdopen(descriptor, "rb") as original, tempfile.TemporaryFile() as frozen:
        metadata = os.fstat(original.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise _AgentFailure("invalid_bundle", "Choose a regular capture bundle file.")
        if not 0 < metadata.st_size <= MAX_BUNDLE_IMPORT_BYTES:
            raise _AgentFailure(
                "bundle_too_large", "Choose a nonempty capture bundle of at most 128 MiB."
            )
        digest = hashlib.sha256()
        size = 0
        while block := original.read(64 * 1024):
            size += len(block)
            if size > MAX_BUNDLE_IMPORT_BYTES:
                raise _AgentFailure("bundle_too_large", "The capture bundle exceeds 128 MiB.")
            digest.update(block)
            frozen.write(block)
        if not size:
            raise _AgentFailure("invalid_bundle", "The capture bundle is empty.")
        archive_sha256 = digest.hexdigest()
        key = explicit_key or "bundle-import-" + archive_sha256
        command = ["mdwb", "agent" if agent else "jobs", "import-bundle", "--idempotency-key", key]
        if not agent:
            recovery = _batch_command(command, api_root=api_root, http2=http2, json_output=True)
        else:
            if not http2:
                command.append("--no-http2")
            recovery = shlex.join(command)
        recovery += " -- " + shlex.quote(str(bundle))
        outcome["data"] = {"bundle_sha256": archive_sha256, "idempotency_key": key}
        outcome["next_actions"] = [recovery]
        with _client_ctx(settings, http2=http2, timeout=120.0) as client:
            for attempt in range(3):
                frozen.seek(0)
                try:
                    response = client.post(
                        f"{api_root}/jobs/import",
                        content=frozen,
                        follow_redirects=False,
                        headers={
                            "Content-Type": "application/zstd",
                            "Content-Length": str(size),
                            "Idempotency-Key": key,
                        },
                    )
                    break
                except httpx.TransportError:
                    if attempt == 2:
                        raise
                    time.sleep(0.25 * (attempt + 1))
            response.raise_for_status()
            receipt = BundleImportResponse.model_validate_json(response.content, strict=True)
        if receipt.bundle_sha256 != archive_sha256:
            raise _AgentFailure(
                "invalid_response", "The import receipt belongs to a different archive."
            )
        if response.status_code not in {200, 201} or receipt.reused != (
            response.status_code == 200
        ):
            raise _AgentFailure(
                "invalid_response", "The import receipt has an inconsistent admission state."
            )
        result = receipt.model_dump(mode="json", by_alias=True)
        result["idempotency_key"] = key
        outcome["data"] = result
        outcome["warnings"] = result["warnings"]
        outcome["status"] = "partial" if result["partial"] else "complete"
        outcome["next_actions"] = [
            _agent_read_command(receipt.job_id, receipt.markdown_sha256, 0),
            _agent_command("extract", "--", receipt.job_id),
        ]
        return result


@jobs_cli.command("import-bundle")
def jobs_import_bundle(
    bundle: Path = typer.Argument(..., help="Full capture .tar.zst archive to restore."),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Defaults to the archive SHA-256. A new key creates a separate copy.",
    ),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Restore a portable capture into the saved library without visiting its URL or running OCR."""
    outcome: dict[str, Any] = {"data": {}, "warnings": [], "next_actions": [], "status": "complete"}
    try:
        result = _import_bundle(
            bundle,
            idempotency_key=idempotency_key,
            api_base=api_base,
            http2=http2,
            outcome=outcome,
        )
    except (
        _AgentFailure,
        httpx.HTTPError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        KeyboardInterrupt,
    ) as exc:
        if isinstance(exc, _AgentFailure):
            error = exc.detail
        elif isinstance(exc, httpx.HTTPStatusError):
            error = _agent_http_error(exc.response)
        elif isinstance(exc, (httpx.RequestError, KeyboardInterrupt)):
            error = {
                "code": "import_uncertain",
                "message": "Could not confirm the import. Retry the same archive and key.",
            }
        elif isinstance(exc, OSError):
            error = {"code": "file_error", "message": "Could not read or stage the capture bundle."}
        else:
            error = {
                "code": "invalid_response",
                "message": "The API returned an invalid import receipt.",
            }
        output = {**outcome["data"], "error": error, "next_actions": outcome["next_actions"]}
        if json_output:
            typer.echo(json.dumps(output, ensure_ascii=False))
        else:
            typer.echo(error["message"], err=True)
            for action in outcome["next_actions"]:
                typer.echo(f"Recover with: {action}", err=True)
        raise typer.Exit(130 if isinstance(exc, KeyboardInterrupt) else 1) from exc
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, allow_nan=False))
    else:
        typer.echo(
            f"{'Recovered' if result['reused'] else 'Imported'} saved capture {result['job_id']}: {result['url']}"
        )
        typer.echo(
            f"Verified {result['tiles_verified']} source images; Markdown SHA-256 {result['markdown_sha256']}"
        )
        typer.echo(f"Idempotency key: {result['idempotency_key']}")
        for warning in result["warnings"]:
            typer.echo(warning, err=True)
    if result["partial"]:
        raise typer.Exit(2)


@agent_cli.command("import-bundle")
def agent_import_bundle(
    bundle: Path = typer.Argument(..., help="Full capture .tar.zst archive to restore."),
    idempotency_key: Optional[str] = typer.Option(None, "--idempotency-key"),
    api_base: Optional[str] = typer.Option(None, "--api-base"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
    json_output: bool = typer.Option(True, "--json/--text"),
) -> None:
    """Restore archived evidence and return revision-bound reading and extraction actions."""

    def operation(outcome: dict[str, Any]) -> None:
        _import_bundle(
            bundle,
            idempotency_key=idempotency_key,
            api_base=api_base,
            http2=http2,
            outcome=outcome,
            agent=True,
        )

    _run_agent("import-bundle", operation, json_output=json_output, api_base=api_base)


def _cursor_from_line(line: str, fallback: str | None) -> str | None:
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return fallback
    timestamp = entry.get("timestamp")
    snapshot = entry.get("snapshot")
    if timestamp:
        return _bump_timestamp(timestamp)
    if isinstance(snapshot, dict):
        ts = snapshot.get("timestamp")
        if isinstance(ts, str):
            return _bump_timestamp(ts)
    return fallback


def _bump_timestamp(value: str) -> str:
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return value
    return (dt + timedelta(microseconds=1)).isoformat()


def _load_warning_records(path: Path, limit: int) -> list[dict[str, Any]]:
    if limit <= 0 or not path.exists():
        return []
    records: deque[dict[str, Any]] = deque(maxlen=limit)
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            records.append(payload)
    return list(records)


def _print_warning_records(
    records: list[dict[str, Any]], *, output_format: Optional[OutputFormat]
) -> None:
    if not records:
        console.print("[dim]No warning entries found.[/]")
        return
    if output_format == "json":
        for record in records:
            console.print(json.dumps(_augment_warning_record(record)))
        return
    if output_format == "toon":
        if not _toon_available():
            typer.echo("warning: tru not available, falling back to JSON", err=True)
            for record in records:
                console.print(json.dumps(_augment_warning_record(record)))
            return
        for record in records:
            payload = json.dumps(_augment_warning_record(record), indent=2)
            try:
                toon_payload = _encode_toon(payload)
            except subprocess.CalledProcessError:
                typer.echo("warning: tru --encode failed, falling back to JSON", err=True)
                console.print(json.dumps(_augment_warning_record(record)))
                continue
            if not toon_payload.endswith("\n"):
                toon_payload += "\n"
            sys.stdout.write(toon_payload)
        return
    table = Table(title="Warning Log")
    table.add_column("timestamp")
    table.add_column("job")
    table.add_column("warnings", overflow="fold")
    table.add_column("blocklist")
    table.add_column("sweep")
    table.add_column("validation")
    table.add_column("dom")
    table.add_column("seams", overflow="fold")
    for row in _warning_rows(records):
        table.add_row(*row)
    console.print(table)


def _warning_rows(
    records: Iterable[dict[str, Any]],
) -> Iterable[tuple[str, str, str, str, str, str, str, str]]:
    for record in records:
        timestamp = record.get("timestamp", "-")
        job = record.get("job_id", "-")
        warnings = _format_warning_summary(record.get("warnings"))
        blocklist = _format_blocklist(record.get("blocklist_hits"))
        sweep = _format_sweep_summary(record)
        validation = _format_validation_summary(record.get("validation_failures"))
        dom_summary = _format_dom_assist_summary(record.get("dom_assist_summary"))
        seams = _format_seam_log_summary(record.get("seam_markers"))
        yield (str(timestamp), str(job), warnings, blocklist, sweep, validation, dom_summary, seams)


def _augment_warning_record(record: dict[str, Any]) -> dict[str, Any]:
    enriched = dict(record)
    validations = record.get("validation_failures")
    if isinstance(validations, list):
        enriched.setdefault("validation_failure_count", len(validations))
    stats = record.get("sweep_stats")
    ratio = record.get("overlap_match_ratio")
    if ratio is None and isinstance(stats, dict):
        ratio = stats.get("overlap_match_ratio")
    enriched["sweep_summary"] = _format_sweep_summary(
        {"sweep_stats": stats if isinstance(stats, dict) else {}, "overlap_match_ratio": ratio}
    )
    if ratio is not None:
        enriched["overlap_match_ratio"] = ratio
    seam_summary = record.get("seam_markers")
    if isinstance(seam_summary, Mapping):
        enriched["seam_summary_text"] = _format_seam_log_summary(seam_summary)
    dom_summary = record.get("dom_assist_summary")
    if isinstance(dom_summary, Mapping):
        enriched["dom_assist_summary_text"] = _format_dom_assist_summary(dom_summary)
    return enriched


def _format_warning_summary(values: Any) -> str:
    if not isinstance(values, list) or not values:
        return "-"
    formatted: list[str] = []
    for entry in values:
        if not isinstance(entry, dict):
            formatted.append(str(entry))
            continue
        code = entry.get("code", "?")
        count = entry.get("count")
        threshold = entry.get("threshold")
        if count is not None and threshold is not None:
            formatted.append(f"{code} ({count}/{threshold})")
        elif count is not None:
            formatted.append(f"{code} ({count})")
        else:
            formatted.append(str(code))
    return "; ".join(formatted)


def _format_seam_log_summary(data: Any) -> str:
    if not isinstance(data, Mapping) or not data:
        return "-"
    parts: list[str] = []
    count = data.get("count")
    tiles = data.get("unique_tiles")
    hashes = data.get("unique_hashes")
    if isinstance(count, int):
        suffix = "marker" if count == 1 else "markers"
        parts.append(f"{count} {suffix}")
    if isinstance(tiles, int) and tiles > 0:
        parts.append(f"{tiles} tiles")
    if isinstance(hashes, int) and hashes > 0:
        parts.append(f"{hashes} hashes")
    sample = data.get("sample")
    if isinstance(sample, Sequence) and sample:
        preview = [
            entry.get("hash")
            for entry in sample
            if isinstance(entry, Mapping) and isinstance(entry.get("hash"), str)
        ]
        if preview:
            parts.append("hashes " + ", ".join(preview))
    usage = data.get("usage")
    if isinstance(usage, Mapping):
        fallback_count = usage.get("count")
        if isinstance(fallback_count, int) and fallback_count > 0:
            parts.append(f"fallbacks={fallback_count}")
    return " | ".join(parts) if parts else "-"


def _format_blocklist(values: Any) -> str:
    if not isinstance(values, dict) or not values:
        return "-"
    parts = [f"{selector}:{count}" for selector, count in values.items()]
    return ", ".join(parts)


def _format_dom_assist_summary(summary: Any) -> str:
    if not isinstance(summary, Mapping) or not summary:
        return "-"
    count = summary.get("count")
    reasons = summary.get("reasons") or []
    reason_counts = summary.get("reason_counts") or []
    if isinstance(reason_counts, list) and reason_counts:
        formatted_counts = ", ".join(_format_reason_count(entry) for entry in reason_counts)
    elif reasons:
        formatted_counts = ", ".join(str(reason) for reason in reasons)
    else:
        formatted_counts = "-"
    sample = summary.get("sample") or {}
    sample_reason = sample.get("reason")
    density = summary.get("assist_density")
    density_text = None
    if isinstance(density, (int, float)):
        density_text = f"density={density:.3f}"
    parts = [f"{count} assist(s)" if count is not None else "assists", formatted_counts]
    if density_text:
        parts.append(density_text)
    if sample_reason:
        parts.append(f"sample={sample_reason}")
    return " | ".join(part for part in parts if part and part != "-")


def _format_reason_count(entry: Mapping[str, Any]) -> str:
    reason = entry.get("reason", "unknown")
    count = entry.get("count")
    ratio = entry.get("ratio")
    ratio_text = ""
    if isinstance(ratio, (int, float)):
        ratio_text = f", {ratio * 100:.1f}%"
    return f"{reason}({count}{ratio_text})"


def _format_sweep_summary(record: dict[str, Any]) -> str:
    stats = record.get("sweep_stats")
    if not isinstance(stats, dict):
        stats = {}
    parts: list[str] = []
    shrink = stats.get("shrink_events")
    retry = stats.get("retry_attempts")
    overlap_pairs = stats.get("overlap_pairs")
    if shrink:
        parts.append(f"shrink={shrink}")
    if retry:
        parts.append(f"retry={retry}")
    if overlap_pairs:
        parts.append(f"pairs={overlap_pairs}")
    ratio = record.get("overlap_match_ratio", stats.get("overlap_match_ratio"))
    if isinstance(ratio, (int, float)):
        precise = f"{ratio:.2f}"
        parts.append(f"ratio={precise}")
        truncated = math.floor(ratio * 10) / 10
        truncated_str = f"{truncated:.1f}"
        if truncated_str != precise:
            parts.append(f"ratio={truncated_str}")
    if not parts:
        return "-"
    if len(parts) == 1:
        return parts[0]
    return "\n".join(parts)


def _format_validation_summary(values: Any) -> str:
    if not isinstance(values, list) or not values:
        return "-"
    return "; ".join(str(entry) for entry in values)


def _format_progress_text(progress: Any, *, meter: _ProgressMeter | None = None) -> str:
    if not isinstance(progress, dict):
        return "-"
    done = progress.get("done")
    total = progress.get("total")
    if done is None and total is None:
        return "-"
    base: str
    if done is None:
        base = f"? / {total}"
    elif total is None:
        base = f"{done} / ?"
    else:
        base = f"{done} / {total}"
    extra = None
    if meter is not None:
        extra = meter.describe(
            done if isinstance(done, int) else None, total if isinstance(total, int) else None
        )
    if extra:
        return f"{base} {extra}"
    return base


def _print_diag_report(
    snapshot: dict[str, Any],
    manifest: dict[str, Any] | None,
    manifest_source: str,
    manifest_error: str | None,
) -> None:
    summary = Table("Field", "Value", title=f"Job {snapshot.get('id', 'unknown')}")
    summary.add_row("URL", snapshot.get("url", "—"))
    summary.add_row("State", str(snapshot.get("state", "—")))
    summary.add_row("Profile", snapshot.get("profile_id") or "—")
    summary.add_row("Cache", "hit" if snapshot.get("cache_hit") else "miss")
    summary.add_row("Progress", _format_progress_text(snapshot.get("progress")))
    summary.add_row("Manifest Path", snapshot.get("manifest_path") or "—")
    summary.add_row("Manifest Source", manifest_source if manifest else "not available")
    if manifest_error:
        summary.add_row("Manifest Error", manifest_error)
    if snapshot.get("error"):
        summary.add_row("Error", str(snapshot.get("error")))
    console.print(summary)

    env = (manifest or {}).get("environment")
    if isinstance(env, dict):
        env_table = Table("Field", "Value", title="Environment")
        env_table.add_row("CfT", f"{env.get('cft_label', '—')} / {env.get('cft_version', '—')}")
        env_table.add_row(
            "Playwright",
            f"{env.get('playwright_channel', '—')} / {env.get('playwright_version', '—')}",
        )
        env_table.add_row("Browser Transport", env.get("browser_transport", "—"))
        viewport = env.get("viewport") or {}
        env_table.add_row(
            "Viewport",
            f"{viewport.get('width', '—')}×{viewport.get('height', '—')} @ {viewport.get('device_scale_factor', '—')}x",
        )
        env_table.add_row("Screenshot Style Hash", env.get("screenshot_style_hash", "—"))
        console.print(env_table)

    timings = (manifest or {}).get("timings")
    if isinstance(timings, dict):
        timings_table = Table("Stage", "Milliseconds", title="Timings")
        timings_table.add_row("Capture", str(timings.get("capture_ms", "—")))
        timings_table.add_row("OCR", str(timings.get("ocr_ms", "—")))
        timings_table.add_row("Stitch", str(timings.get("stitch_ms", "—")))
        timings_table.add_row("Total", str(timings.get("total_ms", "—")))
        console.print(timings_table)

    warnings = (manifest or {}).get("warnings") or []
    if warnings:
        warn_table = Table("Code", "Count", "Threshold", "Message", title="Warnings")
        for entry in warnings:
            if not isinstance(entry, dict):
                warn_table.add_row(str(entry), "-", "-", "-")
                continue
            warn_table.add_row(
                str(entry.get("code", "—")),
                str(entry.get("count", "—")),
                str(entry.get("threshold", "—")),
                entry.get("message", "—"),
            )
        console.print(warn_table)
    else:
        console.print("[dim]No manifest warnings recorded.[/]")

    blocklist_hits = (manifest or {}).get("blocklist_hits")
    console.print(f"Blocklist Hits: {_format_blocklist(blocklist_hits)}")

    dom_assists = (manifest or {}).get("dom_assists") or []
    if dom_assists:
        counter = _dom_assist_counter(dom_assists)
        if counter:
            summary_table = Table("Reason", "Count", title="DOM Assist Reasons")
            for reason, count in counter.most_common():
                summary_table.add_row(reason, str(count))
            console.print(summary_table)
        assist_table = Table("Tile", "Line", "Reason", "Replacement", title="DOM Assists")
        for entry in dom_assists[:10]:
            if not isinstance(entry, dict):
                continue
            assist_table.add_row(
                str(entry.get("tile_index", "—")),
                str(entry.get("line", "—")),
                str(entry.get("reason", "—")),
                entry.get("dom_text", "—"),
            )
        if len(dom_assists) > 10:
            assist_table.caption = f"Showing 10 of {len(dom_assists)} entries"
        console.print(assist_table)
    else:
        console.print("[dim]No DOM assists recorded.[/]")

    seam_payload = _resolve_seam_data(manifest if isinstance(manifest, dict) else None, snapshot)
    if seam_payload:
        _print_seam_markers(seam_payload)
    else:
        _print_seam_marker_counts(
            snapshot.get("seam_marker_count"),
            snapshot.get("seam_hash_count"),
        )

    autotune_data = (manifest or {}).get("ocr_autotune")
    _print_ocr_autotune(autotune_data)


def _print_dom_assist_event(entry: Mapping[str, Any]) -> None:
    data = entry.get("data")
    if not isinstance(data, Mapping):
        console.print_json(data=entry)
        return
    count = data.get("count")
    reasons = data.get("reasons") or []
    sample = data.get("sample") or {}
    table = Table("Metric", "Value", title="DOM Assist Summary")
    table.add_row("Total", str(count or 0))
    if reasons:
        table.add_row("Reasons", ", ".join(str(reason) for reason in reasons))
    tile_info = sample.get("tile_index")
    if tile_info is not None:
        table.add_row("Sample Tile", str(tile_info))
    if sample.get("reason"):
        table.add_row("Sample Reason", str(sample.get("reason")))
    if sample.get("dom_text"):
        table.add_row("Sample Text", str(sample.get("dom_text")))
    console.print(table)
    counts = data.get("reason_counts")
    if isinstance(counts, list) and counts:
        reason_table = Table("Reason", "Count")
        for entry in counts:
            reason_table.add_row(str(entry.get("reason", "—")), str(entry.get("count", "—")))
        console.print(reason_table)


def _print_seam_event(entry: Mapping[str, Any]) -> None:
    payload = entry.get("data") or entry.get("payload")
    if payload is None:
        console.print_json(data=entry)
        return
    _print_seam_markers(payload)


def _dom_assist_counter(entries: Sequence[Mapping[str, Any]]) -> Counter[str]:
    counter: Counter[str] = Counter()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        reason = entry.get("reason")
        if isinstance(reason, str) and reason:
            counter[reason] += 1
    return counter


def _normalize_seam_rows(entries: Sequence[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        tile = entry.get("tile_index", entry.get("tile"))
        rows.append(
            {
                "tile": tile,
                "position": entry.get("position"),
                "hash": entry.get("hash"),
            }
        )
    return rows


def _resolve_seam_data(
    manifest: Mapping[str, Any] | None,
    snapshot: Mapping[str, Any] | None,
) -> Any:
    manifest_data: Mapping[str, Any] | None = manifest if isinstance(manifest, Mapping) else None
    if manifest_data:
        markers = manifest_data.get("seam_markers")
        if isinstance(markers, list):
            payload: dict[str, Any] = {"markers": markers}
            events = manifest_data.get("seam_marker_events")
            if isinstance(events, list):
                payload["events"] = events
            return payload
        if markers:
            return markers
    snapshot_data: Mapping[str, Any] | None = snapshot if isinstance(snapshot, Mapping) else None
    if snapshot_data:
        seam_field = snapshot_data.get("seam_markers")
        if seam_field:
            return seam_field
        count = snapshot_data.get("seam_marker_count")
        hash_count = snapshot_data.get("seam_hash_count")
        if isinstance(count, int):
            summary: dict[str, Any] = {"count": count}
            if isinstance(hash_count, int):
                summary["unique_hashes"] = hash_count
            return summary
    return None


def _summarize_seam_data(entries: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if isinstance(entries, Mapping) and "markers" not in entries:
        summary = dict(entries)
        sample_entries = summary.get("sample")
        rows = _normalize_seam_rows(sample_entries) if isinstance(sample_entries, Sequence) else []
        return summary, rows

    markers: list[Mapping[str, Any]] = []
    events: list[Mapping[str, Any]] = []
    if isinstance(entries, Mapping):
        raw_markers = entries.get("markers")
        if isinstance(raw_markers, Sequence):
            markers = [entry for entry in raw_markers if isinstance(entry, Mapping)]
        raw_events = entries.get("events")
        if isinstance(raw_events, Sequence):
            events = [entry for entry in raw_events if isinstance(entry, Mapping)]
    elif isinstance(entries, Sequence):
        markers = [entry for entry in entries if isinstance(entry, Mapping)]

    if not markers:
        return ({}, [])

    tile_ids = {
        entry.get("tile_index") for entry in markers if isinstance(entry.get("tile_index"), int)
    }
    hashes = {entry.get("hash") for entry in markers if entry.get("hash")}
    summary: dict[str, Any] = {
        "count": len(markers),
        "unique_tiles": len(tile_ids) or None,
        "unique_hashes": len(hashes) or None,
    }
    if events:
        summary["usage"] = {
            "count": len(events),
            "sample": [
                {
                    "prev_tile_index": evt.get("prev_tile_index"),
                    "curr_tile_index": evt.get("curr_tile_index"),
                    "seam_hash": evt.get("seam_hash"),
                }
                for evt in events[:3]
            ],
        }

    rows = [
        {
            "tile": entry.get("tile_index"),
            "position": entry.get("position"),
            "hash": entry.get("hash"),
        }
        for entry in markers
    ]
    return summary, rows


def _print_seam_marker_counts(count: Any, hash_count: Any) -> None:
    if not isinstance(count, int):
        console.print("[dim]No seam markers recorded yet.[/]")
        return
    message = f"Seam markers: {count}"
    if isinstance(hash_count, int):
        message += f" (unique hashes: {hash_count})"
    console.print(message)


def _print_seam_markers(entries: Any) -> None:
    summary, rows = _summarize_seam_data(entries)
    if not summary and not rows:
        console.print("[dim]No seam markers recorded yet.[/]")
        return

    total = summary.get("count") if summary else len(rows)
    if total is None and rows:
        total = len(rows)
    tile_count = (
        summary.get("unique_tiles")
        if summary
        else len({row["tile"] for row in rows if row.get("tile")})
    )
    hash_count = (
        summary.get("unique_hashes")
        if summary
        else len({row["hash"] for row in rows if row.get("hash")})
    )

    table = Table("Metric", "Value", title="Seam Markers")
    table.add_row("Markers", str(total if total is not None else "—"))
    table.add_row("Tiles", str(tile_count if tile_count is not None else "—"))
    table.add_row("Distinct hashes", str(hash_count if hash_count is not None else "—"))
    console.print(table)

    usage = summary.get("usage") if summary else None
    if isinstance(usage, Mapping):
        usage_count = usage.get("count")
        if isinstance(usage_count, int) and usage_count > 0:
            console.print(f"Seam fallback events: {usage_count}")
            samples = usage.get("sample")
            if isinstance(samples, Sequence) and samples:
                usage_table = Table("Prev Tile", "Curr Tile", "Seam Hash", title="Fallback Samples")
                sample_total = min(len(samples), 5)
                for entry in samples[:sample_total]:
                    usage_table.add_row(
                        str(entry.get("prev_tile_index", "—")),
                        str(entry.get("curr_tile_index", "—")),
                        str(entry.get("seam_hash", "—")),
                    )
                console.print(usage_table)

    if rows:
        position_order = {"top": 0, "bottom": 1}

        def _tile_key(row: Mapping[str, Any]) -> tuple[int, Any]:
            tile = row.get("tile")
            if isinstance(tile, (int, float)):
                return (0, float(tile))
            return (1, str(tile or ""))

        def _position_key(value: Any) -> int:
            if isinstance(value, str):
                return position_order.get(value.lower(), 2)
            return 2

        sorted_rows = sorted(
            rows, key=lambda row: (_tile_key(row), _position_key(row.get("position")))
        )
        detail = Table("Tile", "Position", "Hash")
        sample_count = min(len(sorted_rows), 10)
        for entry in sorted_rows[:sample_count]:
            tile_value = entry.get("tile", "—")
            position = entry.get("position", "—")
            seam_hash = entry.get("hash", "—")
            detail.add_row(
                str(tile_value if tile_value is not None else "—"),
                str(position or "—"),
                str(seam_hash or "—"),
            )
        if len(sorted_rows) > sample_count:
            detail.caption = f"Showing {sample_count} of {len(sorted_rows)} markers"
        console.print(detail)
    else:
        _print_seam_marker_counts(
            summary.get("count") if summary else None,
            summary.get("unique_hashes") if summary else None,
        )


def _follow_warning_log(
    path: Path, *, output_format: Optional[OutputFormat], interval: float
) -> None:
    handle: TextIO | None = None
    last_inode: int | None = None
    try:
        while True:
            if handle is None:
                try:
                    handle = path.open("r", encoding="utf-8")
                    handle.seek(0, os.SEEK_END)
                    last_inode = os.fstat(handle.fileno()).st_ino
                    console.print(f"[dim]Now tailing {path}…[/]")
                except FileNotFoundError:
                    console.print(f"[dim]{path} not found; waiting…[/]")
                    time.sleep(interval)
                    continue
            line = handle.readline()
            if not line:
                if _log_rotated_or_truncated(handle, path, last_inode):
                    handle.close()
                    handle = None
                    last_inode = None
                    continue
                time.sleep(interval)
                continue
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            _print_warning_records([record], output_format=output_format)
    finally:
        if handle:
            handle.close()


def _log_rotated_or_truncated(handle: TextIO, path: Path, last_inode: int | None) -> bool:
    try:
        stat = path.stat()
    except FileNotFoundError:
        console.print(f"[dim]{path} removed; waiting for recreation…[/]")
        return True
    try:
        current_pos = handle.tell()
    except (OSError, ValueError):
        return True
    if stat.st_size < current_pos:
        console.print(f"[dim]{path} truncated; reopening…[/]")
        return True
    if last_inode is not None and stat.st_ino != last_inode:
        console.print(f"[dim]{path} rotated; reopening…[/]")
        return True
    return False


@demo_cli.command("stream")
def demo_stream(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    raw: bool = typer.Option(
        False, "--raw", help="Print raw event payloads instead of colored labels."
    ),
) -> None:
    """Tail the demo SSE stream."""

    settings = _resolve_settings(api_base)
    with _client_ctx(settings, timeout=None) as client:
        with client.stream("GET", "/jobs/demo/stream") as response:
            response.raise_for_status()
            for event, payload in _iter_sse(response):
                if raw:
                    console.print(f"{event}\t{payload}")
                else:
                    _log_event(event, payload)


@demo_cli.command("watch")
def demo_watch(api_base: Optional[str] = typer.Option(None, help="Override API base URL")) -> None:
    """Convenience alias for `demo stream`."""

    demo_stream(api_base=api_base)


@warnings_cli.command("tail")
def warnings_tail(
    count: int = typer.Option(20, "--count", "-n", help="Number of entries to display."),
    follow: bool = typer.Option(
        False, "--follow/--no-follow", help="Stream new entries as they arrive."
    ),
    interval: float = typer.Option(
        1.0, "--interval", help="Polling interval in seconds when following."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit raw JSON lines instead of a table."
    ),
    output_format: Optional[str] = typer.Option(None, "--format", help="Emit json or toon output."),
    log_path: Optional[Path] = typer.Option(None, "--log-path", help="Override WARNING_LOG_PATH."),
) -> None:
    """Tail the structured warning/blocklist log."""

    settings = _resolve_settings(None)
    target_path = log_path or settings.warning_log_path
    resolved_format = _resolve_output_format(json_output, output_format)
    if target_path.exists():
        records = _load_warning_records(target_path, count)
        _print_warning_records(records, output_format=resolved_format)
    else:
        console.print(f"[yellow]Warning log not found at {target_path}[/]")

    if follow:
        console.print(f"[dim]Following {target_path} (Ctrl+C to stop)...[/]")
        try:
            _follow_warning_log(target_path, output_format=resolved_format, interval=interval)
        except KeyboardInterrupt:  # pragma: no cover - manual interaction
            console.print("[dim]Stopped tailing warning log.[/]")


@demo_cli.command("events")
def demo_events(
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    output: typer.FileTextWrite = typer.Option(
        "-", "--output", "-o", help="File to append JSON events to (default stdout)."
    ),
) -> None:
    """Emit demo SSE events as JSON lines (automation-friendly)."""

    import json as jsonlib

    settings = _resolve_settings(api_base)
    with _client_ctx(settings, timeout=None) as client:
        with client.stream("GET", "/jobs/demo/stream") as response:
            response.raise_for_status()
            for event, payload in _iter_sse(response):
                jsonlib.dump({"event": event, "data": payload}, output)
                output.write("\n")
                output.flush()


dom_cli = typer.Typer(help="DOM snapshot utilities.")
cli.add_typer(dom_cli, name="dom")


@dom_cli.command("links")
def dom_links(
    snapshot: Optional[Path] = typer.Argument(
        None, exists=True, dir_okay=False, help="Path to DOM snapshot HTML file."
    ),
    job_id: Optional[str] = typer.Option(
        None, "--job-id", help="Lookup DOM snapshot for an existing job."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Print raw JSON list instead of a table."
    ),
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        help="Emit json or toon output (env: MWB_OUTPUT_FORMAT, TOON_DEFAULT_FORMAT).",
    ),
    stats: bool = typer.Option(
        False, "--stats", help="Show token savings comparison (JSON vs TOON bytes)."
    ),
) -> None:
    """Extract links from a DOM snapshot using the ogf helper."""

    from app.dom_links import extract_links_from_dom, serialize_links
    from app.store import Store

    path = snapshot
    if job_id:
        store = Store()
        path = store.dom_snapshot_path(job_id=job_id)
    if not path:
        raise typer.BadParameter("Provide either a snapshot path or --job-id")
    if not path.exists():
        raise typer.BadParameter(f"DOM snapshot not found: {path}")

    records = extract_links_from_dom(path)
    data = serialize_links(records)
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(data, output_format=resolved_format, show_stats=stats)
        return
    _print_links(data)


@jobs_webhooks_cli.command("list")
def jobs_webhooks_list(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(
        False, "--json", help="Emit structured JSON instead of a table."
    ),
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        help="Emit json or toon output (env: MWB_OUTPUT_FORMAT, TOON_DEFAULT_FORMAT).",
    ),
    stats: bool = typer.Option(
        False, "--stats", help="Show token savings comparison (JSON vs TOON bytes)."
    ),
) -> None:
    """List registered webhooks for a job."""

    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.get(f"/jobs/{job_id}/webhooks")
        if response.status_code == 404:
            detail = _extract_detail(response) or f"Job {job_id} not found."
            resolved_format = _resolve_output_format(json_output, output_format)
            _print_webhook_list_error(detail, job_id, resolved_format)
        response.raise_for_status()
        data = response.json()
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(
            {"status": "ok", "job_id": job_id, "webhooks": data},
            output_format=resolved_format,
            show_stats=stats,
        )
        return
    _print_webhooks(data)


@jobs_webhooks_cli.command("add")
def jobs_webhooks_add(
    job_id: str = typer.Argument(..., help="Job identifier"),
    url: str = typer.Argument(..., help="Webhook endpoint to invoke on state changes."),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    event: list[str] = typer.Option(
        None,
        "--event",
        "-e",
        help="Job state to trigger the webhook (repeat flag for multiple states). Defaults to DONE+FAILED.",
    ),
    json_output: bool = typer.Option(
        False, "--json/--no-json", help="Emit JSON payload instead of text."
    ),
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        help="Emit json or toon output (env: MWB_OUTPUT_FORMAT, TOON_DEFAULT_FORMAT).",
    ),
    stats: bool = typer.Option(
        False, "--stats", help="Show token savings comparison (JSON vs TOON bytes)."
    ),
) -> None:
    """Register a webhook for a job."""

    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        payload: dict[str, Any] = {"url": url}
        if event:
            payload["events"] = event
        response = client.post(f"/jobs/{job_id}/webhooks", json=payload)
        if response.status_code in {400, 404}:
            detail = _extract_detail(response) or (
                "Job not found." if response.status_code == 404 else "Webhook rejected."
            )
            resolved_format = _resolve_output_format(json_output, output_format)
            _print_webhook_add_error(detail, job_id, resolved_format)
        response.raise_for_status()
        body = response.json()
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(
            {"status": "ok", **body}, output_format=resolved_format, show_stats=stats
        )
        return
    console.print(
        f"[green]Registered webhook for {job_id} ({url}).[/] Trigger states: {', '.join(event) if event else 'DONE, FAILED'}."
    )


@jobs_webhooks_cli.command("delete")
def jobs_webhooks_delete(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    webhook_id: Optional[int] = typer.Option(None, "--id", help="Webhook record id"),
    url: Optional[str] = typer.Option(None, "--url", help="Webhook URL to delete"),
    json_output: bool = typer.Option(
        False, "--json/--no-json", help="Emit JSON payload instead of text."
    ),
    output_format: Optional[str] = typer.Option(
        None,
        "--format",
        help="Emit json or toon output (env: MWB_OUTPUT_FORMAT, TOON_DEFAULT_FORMAT).",
    ),
    stats: bool = typer.Option(
        False, "--stats", help="Show token savings comparison (JSON vs TOON bytes)."
    ),
) -> None:
    """Remove a webhook subscription from a job."""

    webhook_id = _option_value(webhook_id)
    url = _option_value(url)
    if webhook_id is None and not url:
        raise typer.BadParameter("Provide --id or --url to delete a webhook")

    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response, payload = _delete_job_webhooks(client, job_id, webhook_id=webhook_id, url=url)
        if response.status_code == 404:
            detail = _extract_detail(response) or "Webhook or job not found."
            resolved_format = _resolve_output_format(json_output, output_format)
            _print_delete_error(detail, job_id, resolved_format)
            return
        if response.status_code == 400:
            detail = _extract_detail(response) or "Webhook deletion rejected."
            resolved_format = _resolve_output_format(json_output, output_format)
            _print_delete_error(detail, job_id, resolved_format)
            return
        response.raise_for_status()
        body = response.json()
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(
            {"status": "ok", **body, "request": payload},
            output_format=resolved_format,
            show_stats=stats,
        )
        return
    console.print(f"[green]Deleted {body.get('deleted', 0)} webhook(s) from {job_id}.[/]")


@jobs_artifacts_cli.command("manifest")
def jobs_manifest(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    out: Optional[str] = typer.Option(None, "--out", help="Write manifest JSON to this path"),
    pretty: bool = typer.Option(True, "--pretty/--raw", help="Pretty-print JSON before writing."),
) -> None:
    """Print or save a job's manifest.json."""
    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.get(f"/jobs/{job_id}/manifest.json")
        if response.status_code == 404:
            console.print(f"[red]Job {job_id} not found.[/]")
            raise typer.Exit(code=1)
        response.raise_for_status()
        text = response.text
        if pretty:
            parsed = _parse_json_payload(text)
            if parsed is not None:
                text = json.dumps(parsed, indent=2)
        _write_text_output(text, out, description="manifest")


@jobs_artifacts_cli.command("markdown")
def jobs_markdown(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    out: Optional[str] = typer.Option(None, "--out", help="Write markdown to this path"),
) -> None:
    """Print or save a job's final Markdown."""
    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.get(f"/jobs/{job_id}/result.md")
        if response.status_code == 404:
            console.print(f"[red]Job {job_id} not found.[/]")
            raise typer.Exit(code=1)
        response.raise_for_status()
        _write_text_output(response.text, out, description="markdown")


@jobs_artifacts_cli.command("links")
def jobs_links(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    out: Optional[str] = typer.Option(None, "--out", help="Write links JSON to this path"),
    pretty: bool = typer.Option(True, "--pretty/--raw", help="Pretty-print JSON before writing."),
) -> None:
    """Print or save the links, forms and headings of a job's page."""
    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.get(f"/jobs/{job_id}/links.json")
        if response.status_code == 404:
            console.print(f"[red]Job {job_id} not found.[/]")
            raise typer.Exit(code=1)
        response.raise_for_status()
        text = response.text
        if pretty:
            parsed = _parse_json_payload(text)
            if parsed is not None:
                text = json.dumps(parsed, indent=2)
        _write_text_output(text, out, description="links")


@jobs_artifacts_cli.command("verify")
def verify_capture_bundle(
    bundle: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),
) -> None:
    """Verify a full saved capture bundle locally and print its evidence receipt."""
    from app.store import Store

    try:
        capture = Store.load_bundle(bundle, require_tiles=True)
        files = {entry["path"]: entry for entry in capture["files"]}
        if "out.md" not in files:
            raise ValueError("Capture bundle is missing out.md")
    except (OSError, ValueError) as exc:
        typer.echo(f"Bundle verification failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    manifest = capture["manifest"]
    typer.echo(
        json.dumps(
            {
                "url": manifest.get("url"),
                "manifest_sha256": files["manifest.json"]["sha256"],
                "markdown_sha256": files["out.md"]["sha256"],
                "capture_file_hashes_verified": bool(manifest.get("artifact_sha256")),
                "tiles_verified": capture["tiles_verified"],
            }
        )
    )


@jobs_artifacts_cli.command("bundle")
def jobs_bundle(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    out: Optional[str] = typer.Option(
        None,
        "--out",
        help="Write tar bundle to this path (defaults to <job-id>-bundle.tar.zst).",
    ),
) -> None:
    """Download everything saved for a job as one archive, like `mdwb jobs bundle`."""
    _download_bundle(job_id, api_base, out)


@jobs_cli.command("list")
def jobs_list(
    state: Optional[str] = typer.Option(
        None, "--state", help="Filter by job state (DONE|FAILED|PENDING|...)"
    ),
    profile_id: Optional[str] = typer.Option(None, "--profile", help="Filter by profile_id"),
    url_contains: Optional[str] = typer.Option(
        None, "--url-contains", help="Substring match on URL"
    ),
    cache_hit: Optional[bool] = typer.Option(
        None, "--cache-hit/--no-cache-hit", help="Filter by cache state"
    ),
    tag: Optional[str] = typer.Option(None, "--tag", help="Filter by tag"),
    limit: int = typer.Option(50, "--limit", help="Max jobs to return"),
    offset: int = typer.Option(0, "--offset"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON instead of a table."),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """List jobs with filters (mirrors GET /jobs).

    Defaults to the most recent 50 jobs in any state. Combine --state DONE
    with --tag <label> to scope a follow-up query cheaply.
    """
    api_root = _resolve_settings(api_base).base_url
    params: dict[str, str] = {"limit": str(limit), "offset": str(offset)}
    if state:
        params["state"] = state
    if profile_id:
        params["profile_id"] = profile_id
    if url_contains:
        params["url_contains"] = url_contains
    if cache_hit is not None:
        params["cache_hit"] = "true" if cache_hit else "false"
    if tag:
        params["tag"] = tag
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.get(f"{api_root}/jobs", params=params)
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"[dim]{data.get('filtered', 0)} of {data.get('total', 0)} jobs (filters={data.get('filters', {})})[/]"
    )
    for item in data.get("items", []):
        tags = ",".join(item.get("tags") or [])
        cache_marker = "[cyan]hit[/]" if item.get("cache_hit") else " "
        console.print(
            f"  {item.get('id', '?')[:8]:8s} [{item.get('state', '?'):>8s}] {cache_marker} "
            f"{item.get('url', '?')[:60]}{'  [' + tags + ']' if tags else ''}"
        )
        if item.get("error"):
            console.print(f"           {item['error']}", style="red", markup=False)


@jobs_cli.command("tag")
def jobs_tag(
    job_id: str = typer.Argument(..., help="Job to tag"),
    tag: str = typer.Argument(..., help="Tag label (e.g. 'dataset:2026-q1')"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Append a tag to a job (persists on the run record)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.post(
            f"{api_root}/jobs/{job_id}/tag",
            json={"tag": tag},
        )
        response.raise_for_status()
    console.print(f"[green]Tagged {job_id}[/] with {tag!r}")


@jobs_cli.command("result")
def jobs_result(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(
        False, "--json", help="Emit structured result.json instead of raw Markdown."
    ),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Fetch a job's result: raw Markdown by default, structured sections + links with --json."""
    api_root = _resolve_settings(api_base).base_url
    if json_output:
        with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
            response = client.get(f"{api_root}/jobs/{job_id}/result.json")
            response.raise_for_status()
            data = response.json()
        typer.echo(json.dumps(data, indent=2))
        return
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/result.md")
        response.raise_for_status()
        typer.echo(response.text)


@jobs_cli.command("bundle")
def jobs_bundle_alias(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    out: Optional[str] = typer.Option(
        None,
        "--out",
        help="Write tar bundle to this path (defaults to <job-id>-bundle.tar.zst).",
    ),
) -> None:
    """Download the tar bundle (tiles, manifest, markdown, links) for a job."""

    _download_bundle(job_id, api_base, out)


@jobs_cli.command("compare")
def jobs_compare(
    a: str = typer.Argument(..., help="First job id ('before' capture)"),
    b: str = typer.Argument(..., help="Second job id ('after' capture)"),
    max_chars: int = typer.Option(2000, "--max-chars"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Diff two captures (alias for `mdwb diff`)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.post(
            f"{api_root}/jobs/{a}/diff",
            json={"other_job_id": b, "include_links": True, "max_chars_per_section": max_chars},
        )
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    counts = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for s in data.get("sections", []):
        counts[s["state"]] = counts.get(s["state"], 0) + 1
    console.print(
        f"[dim]A[/] {data['a_url']} (words={data['a_word_count']})  "
        f"[dim]B[/] {data['b_url']} (words={data['b_word_count']})"
    )
    console.print(
        f"  added={counts['added']}  removed={counts['removed']}  "
        f"changed={counts['changed']}  unchanged={counts['unchanged']}"
    )
    for s in data.get("sections", []):
        if s["state"] == "unchanged":
            continue
        marker = {"added": "[green]+[/]", "removed": "[red]-[/]", "changed": "[yellow]~[/]"}.get(
            s["state"], "?"
        )
        console.print(f"  {marker} {s['heading']}  (a={s['a_chars']}c, b={s['b_chars']}c)")


@jobs_cli.command("toc")
def jobs_toc(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    max_links: int = typer.Option(
        50,
        "--max-links",
        min=0,
        max=200,
        help="Links in the --json output; mdwb links has them all",
    ),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Print the text-only table of contents (GET /jobs/{id}/toc)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(
            f"{api_root}/jobs/{job_id}/toc",
            params={"max_links": max_links},
        )
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(f"[dim]{data.get('url', '')}[/]")
    for s in data.get("sections", []):
        indent = "  " * (max(1, s.get("level", 1)) - 1)
        console.print(f"{indent}- [bold]{s.get('heading')}[/]  ({s.get('body_chars', 0)} chars)")
    outbound = data.get("outbound_links") or []
    if outbound:
        total = data["total_outbound_links"]
        shown = " (showing first 5)" if total > 5 else ""
        console.print(f"  [dim]{total} outbound link{'s' if total != 1 else ''}{shown}[/]")
        for href in outbound[:5]:
            console.print(f"    - {href}", markup=False)


@jobs_cli.command("summary")
def jobs_summary(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Print a 1-paragraph natural-language summary (GET /jobs/{id}/summary)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/summary")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(f"[dim]{data.get('url', '')}[/]")
    console.print(f"  {data.get('summary', '')}")
    console.print(
        f"  [dim]sections={data.get('section_count', 0)}  "
        f"chars={data.get('char_count', 0)}  "
        f"outbound_links={data.get('outbound_link_count', 0)}[/]"
    )


@jobs_cli.command("headings")
def jobs_headings(
    job_id: str = typer.Argument(..., help="Job identifier"),
    heading: str = typer.Argument(..., help="Heading text to fetch"),
    occurrence: int = typer.Option(
        0, "--occurrence", min=0, help="Zero-based match in article order"
    ),
    markdown_sha256: Optional[str] = typer.Option(
        None, "--markdown-sha256", help="Require this Markdown revision"
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Get the body + sub-sections for a specific heading (GET /jobs/{id}/headings/{heading})."""
    try:
        with _client(_resolve_settings(api_base), http2=http2, timeout=15.0) as client:
            data = _heading_lookup(
                client, job_id, heading, occurrence, markdown_sha256, require_location=False
            )
    except _AgentFailure as exc:
        raise typer.BadParameter(str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        error = _agent_http_error(exc.response)
        typer.echo(f"{error['code']}: {error['message']}", err=True)
        raise typer.Exit(1) from exc
    except ValueError as exc:
        typer.echo(
            "The response did not identify the requested heading and Markdown revision.", err=True
        )
        raise typer.Exit(1) from exc
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"{data['heading']}  ({data.get('body_chars', 0)} chars)", style="bold", markup=False
    )
    if data.get("match_count", 1) > 1:
        console.print(
            f"  Match {occurrence + 1} of {data['match_count']} (--occurrence {occurrence})"
        )
    body = (data.get("body") or "").strip()
    if body:
        for line in body.splitlines()[:30]:
            console.print(f"  {line}", markup=False)
        if len(body.splitlines()) > 30:
            console.print("  ... (truncated)")
    subs = data.get("subsections", [])
    if subs:
        console.print(f"[dim]  subsections: {len(subs)}[/]")


@jobs_cli.command("follow")
def jobs_follow(
    job_id: str = typer.Argument(..., help="Job identifier"),
    anchor: str = typer.Argument(..., help="Anchor (e.g. 'section-1' or 'pricing')"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Resolve an in-page anchor to its link target (GET /jobs/{id}/follow?anchor=…)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/follow", params={"anchor": anchor})
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    if data.get("resolved_href"):
        console.print(
            f"[green]{anchor}[/] -> [bold]{data.get('resolved_text') or '?'}[/]  {data.get('resolved_href')}"
        )
    else:
        console.print(f"[yellow]No link found for anchor {anchor!r}[/]")
        candidates = data.get("candidates") or []
        if candidates:
            console.print(f"  candidates: {candidates[:3]}")


@jobs_cli.command("export")
def jobs_export(
    job_id: str = typer.Argument(..., help="Job identifier"),
    out: Optional[Path] = typer.Option(None, "--out", help="Write Markdown to this file"),
    max_chars: Optional[int] = typer.Option(None, "--max-chars", help="Cap output length"),
    keep_provenance: bool = typer.Option(False, "--keep-provenance/--strip-provenance"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Export cleaned Markdown (GET /jobs/{id}/export.md)."""
    api_root = _resolve_settings(api_base).base_url
    params: dict = {"strip_provenance": not keep_provenance}
    if max_chars:
        params["max_chars"] = max_chars
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/export.md", params=params)
        response.raise_for_status()
        data = response.json()
    md = data.get("markdown", "")
    if out:
        out.write_text(md, encoding="utf-8")
        console.print(f"[green]Wrote {len(md)} chars to {out}[/]")
    else:
        typer.echo(md)
    if data.get("truncated"):
        console.print(f"[yellow]Truncated at {data.get('char_count')} chars[/]")


@jobs_cli.command("sections")
def jobs_sections(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    max_depth: int = typer.Option(6, "--max-depth", help="Max heading level to render (1-6)"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Print flat list of sections (GET /jobs/{id}/sections)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/sections")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"[dim]{data.get('url', '')}[/]  [bold]{len(data.get('sections', []))} sections, {data.get('total_chars', 0)} chars[/]"
    )
    for s in data.get("sections", []):
        if s.get("level", 1) > max_depth:
            continue
        indent = "  " * (max(1, s.get("level", 1)) - 1)
        console.print(
            f"{indent}- [bold]{s.get('heading')}[/]  (#{s.get('anchor') or '?'}, {s.get('body_chars', 0)} chars)"
        )


@jobs_cli.command("extract")
def jobs_extract(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    only: Optional[str] = typer.Option(
        None, "--only", help="Restrict to: links|tables|code|values"
    ),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Extract links, tables, code blocks, numbers and dates from a job."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        if only == "code" and not json_output:
            offset: int | None = 0
            while offset is not None:
                response = client.get(
                    f"{api_root}/jobs/{job_id}/code", params={"offset": offset, "limit": 200}
                )
                response.raise_for_status()
                page = response.json()
                for number, block in enumerate(page["code_blocks"], offset + 1):
                    console.print(
                        f"[bold]Code block {number} of {page['total_code_blocks']}[/], line {block['source_line']}",
                    )
                    typer.echo(block["content"])
                offset = page["next_offset"]
            return
        response = client.get(f"{api_root}/jobs/{job_id}/extract")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    if not only or only == "links":
        links = data.get("links", [])
        console.print(f"[bold]{data['total_links']} outbound links[/]")
        for link in links[:20]:
            console.print(
                f"  - {link.get('text') or '<no text>'}  {link.get('href')}", markup=False
            )
        if data["total_links"] > 20:
            console.print(
                f"  ... ({data['total_links'] - 20} more; mdwb links {job_id} --json prints all)"
            )
    if not only or only == "tables":
        tables = data.get("tables", [])
        if tables:
            console.print(f"[bold]{len(tables)} tables[/]")
            for i, t in enumerate(tables[:3], start=1):
                console.print(
                    f"  Table {i}: {len(t.get('headers', []))} cols x {len(t.get('rows', []))} rows"
                )
    if not only and data.get("total_code_blocks"):
        console.print(f"[bold]{data['total_code_blocks']} code blocks[/] (--only code prints them)")
    if not only or only == "values":
        values = data.get("values", [])
        if values:
            console.print(f"[bold]{len(values)} numeric and date spans[/]")
            for value in values[:20]:
                console.print(f"  Line {value['source_line']}: {value['text']}", markup=False)


@jobs_cli.command("tree")
def jobs_tree(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    max_depth: int = typer.Option(3, "--max-depth", help="Heading levels to render (1-6)"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Print an ASCII tree of the job's heading structure (from /jobs/{id}/result.json)."""
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=15.0) as client:
        response = client.get(f"{api_root}/jobs/{job_id}/result.json")
        response.raise_for_status()
        data = response.json()
    if json_output:
        typer.echo(json.dumps(data.get("sections", []), indent=2))
        return
    sections = data.get("sections", [])
    if not sections:
        console.print(f"  (no sections for {job_id})")
        return
    for s in sections:
        lvl = max(1, min(6, int(s.get("level", 1))))
        if lvl > max_depth:
            continue
        indent = "  " * (lvl - 1)
        body_chars = len((s.get("body") or "").strip())
        console.print(f"{indent}- [bold]{s.get('heading')}[/]  ({body_chars} chars)")


@jobs_cli.command("reprocess")
def jobs_reprocess(
    job_id: str = typer.Argument(..., help="Job whose saved pixels and DOM should be reprocessed"),
    idempotency_key: Optional[str] = typer.Option(
        None,
        "--idempotency-key",
        help="Recover the same reprocess job; use a fresh key for intentional new OCR work.",
    ),
    ocr_policy: Optional[str] = typer.Option(
        None,
        "--ocr-policy",
        help="Override the source job's OCR policy/model id",
    ),
    priority: Optional[CapturePriority] = typer.Option(
        None, "--priority", help="Override the source job's Redis queue."
    ),
    semantic_post: Optional[bool] = typer.Option(
        None,
        "--semantic-post/--no-semantic-post",
        help="Enable or disable semantic post-processing; omitted inherits the source job",
    ),
    semantic_post_max_chars: Optional[int] = typer.Option(
        None,
        "--semantic-post-max-chars",
        min=1,
        max=200_000,
        help="Override the semantic post-processing character limit",
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    watch: bool = typer.Option(
        True, "--watch/--no-watch", help="Wait for the new job's final outcome"
    ),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Run OCR again on frozen capture evidence, producing a new job without navigation."""
    try:
        admission_key = _admission_key(idempotency_key)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--idempotency-key") from exc
    api_settings = _resolve_settings(api_base)
    api_root = api_settings.base_url
    body: dict[str, Any] = {}
    if ocr_policy is not None:
        body["ocr_policy"] = ocr_policy
    if priority is not None:
        body["priority"] = priority
    if semantic_post is not None:
        body["semantic_post_enabled"] = semantic_post
    if semantic_post_max_chars is not None:
        body["semantic_post_max_chars"] = semantic_post_max_chars
    try:
        with _client(api_settings, http2=http2, timeout=30.0) as client:
            response = _post_job_admission(
                client,
                f"{api_root}/jobs/{quote(job_id, safe='')}/reprocess",
                payload=body,
                idempotency_key=admission_key,
            )
            response.raise_for_status()
            data = response.json()
            from app.schemas import JobReprocessResponse

            receipt = JobReprocessResponse.model_validate(data)
            if receipt.original_job_id != job_id:
                raise ValueError("Reprocess receipt belongs to another source job")
            data["idempotency_key"] = admission_key
    except httpx.HTTPStatusError as exc:
        detail = _extract_detail(exc.response) or f"HTTP {exc.response.status_code}"
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "status": "error",
                        "detail": detail,
                        "http_status": exc.response.status_code,
                        "idempotency_key": admission_key,
                    }
                )
            )
        else:
            console.print(f"Reprocess failed: {detail}", style="red", markup=False)
            typer.echo(f"Idempotency key: {admission_key}", err=True)
        raise typer.Exit(1) from exc
    except (httpx.RequestError, ValueError, TypeError, KeyError, KeyboardInterrupt) as exc:
        detail = _uncertain_admission_message(admission_key)
        if json_output:
            typer.echo(
                json.dumps(
                    {
                        "status": "error",
                        "code": "admission_uncertain",
                        "detail": detail,
                        "idempotency_key": admission_key,
                    }
                )
            )
        else:
            console.print(f"Reprocess failed: {detail}", style="red", markup=False)
        raise typer.Exit(1) from exc
    if not json_output:
        console.print(
            f"Reprocess submitted: original={data['original_job_id']} new={data['new_job_id']}",
            style="green",
            markup=False,
        )
        typer.echo(f"Idempotency key: {admission_key}")
    interrupted = False
    if watch:
        try:
            data["completion"] = _complete_job_submissions(
                [{"job_id": data.get("new_job_id"), "url": data.get("url")}],
                api_root,
                quiet=json_output,
                http2=http2,
            )
        except KeyboardInterrupt:
            interrupted = True
            data["completion"] = {
                "ok": False,
                "interrupted": True,
                "total": 1,
                "done": 0,
                "failed": 0,
                "cancelled": 0,
                "unavailable": 1,
                "items": [
                    {
                        "job_id": data["new_job_id"],
                        "url": data["url"],
                        "state": "UNAVAILABLE",
                        "error": "Observation interrupted; the capture may still be running",
                    }
                ],
            }
            if not json_output:
                typer.echo(
                    f"Observation interrupted. Inspect job {data['new_job_id']} or retry with "
                    f"--idempotency-key {shlex.quote(admission_key)}.",
                    err=True,
                )
    if json_output:
        typer.echo(json.dumps(data, indent=2))
    if interrupted:
        raise typer.Exit(130)
    if watch and not data["completion"]["ok"]:
        raise typer.Exit(1)


@jobs_cli.command("retry")
def jobs_retry(
    job_id: str = typer.Argument(..., help="Job to replay"),
    reuse_cache: bool = typer.Option(True, "--reuse-cache/--no-cache"),
    profile: Optional[str] = typer.Option(None, "--profile"),
    ocr_policy: Optional[str] = typer.Option(None, "--ocr-policy"),
    priority: Optional[CapturePriority] = typer.Option(
        None, "--priority", help="Override the source job's Redis queue."
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    watch: bool = typer.Option(True, "--watch/--no-watch"),
    json_output: bool = typer.Option(False, "--json"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Re-emit a job as a fresh run (POST /jobs/{id}/replay)."""
    api_root = _resolve_settings(api_base).base_url
    body: dict = {"reuse_cache": reuse_cache}
    if profile:
        body["profile_id"] = profile
    if ocr_policy:
        body["ocr_policy"] = ocr_policy
    if priority is not None:
        body["priority"] = priority
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.post(f"{api_root}/jobs/{job_id}/replay", json=body)
        response.raise_for_status()
        data = response.json()
    if not json_output:
        console.print(
            f"[green]Replay submitted[/]: original={data['original_job_id']} "
            f"new={data['new_job_id']}"
        )
    if watch:
        data["completion"] = _complete_job_submissions(
            [{"job_id": data.get("new_job_id"), "url": data.get("url")}],
            api_root,
            quiet=json_output,
            http2=http2,
        )
    if json_output:
        typer.echo(json.dumps(data, indent=2))
    if watch and not data["completion"]["ok"]:
        raise typer.Exit(1)


@jobs_cli.command("delete")
def jobs_delete(
    job_id: str = typer.Argument(..., help="Job to delete (irreversible)"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    yes: bool = typer.Option(False, "--yes", help="Skip the confirmation prompt"),
    http2: bool = typer.Option(True, "--http2/--no-http2"),
) -> None:
    """Purge a job (DELETE /jobs/{id}; irreversible)."""
    if not yes:
        confirmed = typer.confirm(f"Delete job {job_id}? This is irreversible.", default=False)
        if not confirmed:
            raise typer.Abort()
    api_root = _resolve_settings(api_base).base_url
    with _client(_resolve_settings(api_root), http2=http2, timeout=30.0) as client:
        response = client.delete(f"{api_root}/jobs/{job_id}")
        response.raise_for_status()
        data = response.json()
    if data.get("deleted"):
        console.print(
            f"[green]Deleted[/] {job_id}: "
            f"{data.get('artifacts_removed', 0)} artifacts, "
            f"{data.get('bytes_freed', 0)} bytes freed"
        )
    else:
        console.print(f"[yellow]{job_id} not found (no-op)[/]")


@jobs_cli.command("ocr-metrics")
def jobs_ocr_metrics(
    job_id: str = typer.Argument(..., help="Job identifier"),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(False, "--json", help="Emit OCR telemetry as JSON"),
    output_format: Optional[str] = typer.Option(None, "--format", help="Emit json or toon output."),
) -> None:
    """Show OCR batch latency + quota telemetry for a job."""

    settings = _resolve_settings(api_base)
    snapshot = _fetch_job_snapshot(job_id, settings)
    manifest = snapshot.get("manifest")
    if not manifest:
        raise typer.BadParameter("Manifest not available yet; rerun once the job completes.")
    resolved_format = _resolve_output_format(json_output, output_format)
    _print_ocr_metrics(manifest, output_format=resolved_format)


@jobs_replay_cli.command("bundle")
def jobs_replay_bundle(
    bundle: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),
    out: Path = typer.Option(..., "--out", help="Destination for the newly recognized Markdown."),
    model: Optional[str] = typer.Option(
        None, "--model", help="Installed focr model. Defaults to MDWB_FOCR_MODEL."
    ),
    ocr_policy: Optional[str] = typer.Option(
        None,
        "--ocr-policy",
        help="Offline engine (focr or tesseract). Defaults to focr unless Tesseract is required.",
    ),
) -> None:
    """Run local OCR on the bundle's verified screenshot tiles and print a JSON receipt."""
    from app.bundle_replay import replay_bundle
    from app.focr import FocrError
    from app.tesseract import TesseractError
    from PIL import Image

    try:
        receipt = replay_bundle(bundle, out, model, ocr_policy=ocr_policy)
    except (
        OSError,
        ValueError,
        FocrError,
        TesseractError,
        Image.DecompressionBombError,
        SyntaxError,
    ) as exc:
        typer.echo(f"Bundle replay failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(receipt))


@jobs_replay_cli.command("manifest")
def jobs_replay_manifest(
    manifest_path: Path = typer.Argument(
        ...,
        exists=True,
        dir_okay=False,
        readable=True,
        resolve_path=True,
        help="Path to manifest.json",
    ),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    priority: Optional[CapturePriority] = typer.Option(
        None, "--priority", help="Override the manifest's Redis queue."
    ),
    http2: bool = typer.Option(
        True, "--http2/--no-http2", help="Use HTTP/2 for the replay request."
    ),
    json_output: bool = typer.Option(
        False, "--json/--no-json", help="Emit JSON instead of text output."
    ),
    output_format: Optional[str] = typer.Option(None, "--format", help="Emit json or toon output."),
) -> None:
    """Replay a capture manifest via POST /replay."""

    try:
        manifest_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(
            f"Manifest is not valid JSON ({exc})", param_hint="manifest_path"
        ) from exc

    settings = _resolve_settings(api_base)
    body = {"manifest": manifest_payload}
    if priority is not None:
        body["priority"] = priority
    with _client_ctx(settings, http2=http2) as client:
        response = client.post("/replay", json=body)
        if response.status_code >= 400:
            detail = _extract_detail(response) or response.text or f"HTTP {response.status_code}"
            resolved_format = _resolve_output_format(json_output, output_format)
            if resolved_format:
                _emit_machine_payload(
                    {"status": "error", "detail": detail},
                    output_format=resolved_format,
                )
            else:
                console.print(f"[red]Replay failed:[/] {detail}")
            raise typer.Exit(1)

        job = response.json()
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload({"status": "ok", "job": job}, output_format=resolved_format)
        return
    console.print("[green]Replay submitted.[/]")
    _print_job(job)


@jobs_embeddings_cli.command("search")
def jobs_embeddings_search(
    job_id: str = typer.Argument(..., help="Job identifier"),
    vector: Optional[str] = typer.Option(
        None,
        "--vector",
        help="Inline JSON/whitespace-separated floats representing the embedding vector.",
    ),
    vector_file: Optional[Path] = typer.Option(
        None,
        "--vector-file",
        exists=True,
        dir_okay=False,
        readable=True,
        resolve_path=True,
        help="Path to a JSON/whitespace vector file.",
    ),
    top_k: int = typer.Option(5, "--top-k", "-k", help="Number of sections to return."),
    api_base: Optional[str] = typer.Option(None, help="Override API base URL"),
    json_output: bool = typer.Option(
        False, "--json/--no-json", help="Emit JSON instead of a table."
    ),
    output_format: Optional[str] = typer.Option(None, "--format", help="Emit json or toon output."),
) -> None:
    """Search section embeddings for a job."""

    vector_values = _parse_vector_input(vector, vector_file)
    if top_k < 1:
        raise typer.BadParameter("top-k must be at least 1", param_hint="--top-k")

    settings = _resolve_settings(api_base)
    with _client_ctx(settings) as client:
        response = client.post(
            f"/jobs/{job_id}/embeddings/search",
            json={"vector": vector_values, "top_k": top_k},
        )
        if response.status_code >= 400:
            detail = _extract_detail(response) or response.text or f"HTTP {response.status_code}"
            console.print(f"[red]Embeddings search failed:[/] {detail}")
            raise typer.Exit(1)
        data = response.json()
    resolved_format = _resolve_output_format(json_output, output_format)
    if resolved_format:
        _emit_machine_payload(data, output_format=resolved_format)
        return
    _print_embedding_matches(data.get("total_sections", 0), data.get("matches", []))


def _print_delete_error(detail: str, job_id: str, output_format: Optional[OutputFormat]) -> None:
    if output_format:
        _emit_machine_payload(
            {"status": "error", "job_id": job_id, "detail": detail},
            output_format=output_format,
        )
    else:
        console.print(f"[red]{detail}[/]")
    raise typer.Exit(1)


def _print_webhook_add_error(
    detail: str, job_id: str, output_format: Optional[OutputFormat]
) -> None:
    if output_format:
        _emit_machine_payload(
            {"status": "error", "job_id": job_id, "detail": detail},
            output_format=output_format,
        )
    else:
        console.print(f"[red]{detail}[/]")
    raise typer.Exit(1)


def _print_webhook_list_error(
    detail: str, job_id: str, output_format: Optional[OutputFormat]
) -> None:
    if output_format:
        _emit_machine_payload(
            {"status": "error", "job_id": job_id, "detail": detail},
            output_format=output_format,
        )
    else:
        console.print(f"[red]{detail}[/]")
    raise typer.Exit(1)


if __name__ == "__main__":
    cli()
