"""Playwright-based capture routines (viewport sweeps + metadata logging)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields, replace
from html import escape
from importlib import metadata
from pathlib import Path
from typing import Any, Callable, Coroutine, List, Literal, Sequence

from playwright.async_api import (
    Browser,
    BrowserContext,
    CDPSession,
    ElementHandle,
    Error as PlaywrightError,
    Locator,
    Page,
    Request,
    Response,
    async_playwright,
)
from pydantic import TypeAdapter

from app import cft_executable_path
from app.auth import current_owner
from app.blocklist import BlocklistConfig, apply_blocklist, cached_blocklist
from app.capture_warnings import (
    CaptureWarningEntry,
    build_sweep_warning,
    collect_capture_warnings,
)
from app.egress import (
    PAGE_UNREACHABLE,
    EgressDenied,
    EgressProxy,
    network_policy,
    validate_network_url,
)
from app.schemas import CaptureMode, uses_pdf_capture
from app.profiles import (
    ProfileError,
    ProfileSnapshot,
    profile_state_path,
    publish_profile,
    read_profile,
)
from app.settings import BrowserSettings, Settings, WarningSettings, get_settings
from app.tiler import (
    TileSlice,
    align_cross_sweep_overlap,
    overlap_matches,
    set_tile_overlap,
    slice_into_tiles,
    validate_tiles,
)
from app.worker_capacity import SharedResourceCapacity, async_capacity_slot

LOGGER = logging.getLogger(__name__)
CAPTURE_PIPELINE_VERSION = "dominant-scroll-capture-v25"

# Do not spend one full network timeout per picture or per scroll step.
_IMAGE_WAIT_PER_VIEWPORT_MS = 2000
_IMAGE_WAIT_PER_CAPTURE_MS = 5000
_DATA_WAIT_PER_VIEWPORT_S = 2.0
_DATA_WAIT_PER_CAPTURE_S = 5.0
_UNREAD_ANSWER_S = 1.0
_MAX_DOCUMENT_RESTARTS = 2
# Playwright gives a page load or screenshot 30 seconds, but waits forever for the
# answer to a script or for something to close. Each stage gets more than they need.
_STAGE_LIMIT_S = 120.0
_CLOSE_LIMIT_S = 10.0
_STAGE_WORDS = {
    "BROWSER_STARTING": "while it was starting",
    "NAVIGATING": "while the page was loading",
    "CAPTURING": "during a screenshot",
    "TILING": "after a screenshot",
    "SCROLLING": "while the page was scrolled",
}

_VERSION_NUM_RE = re.compile(r"(\d+\.\d+\.\d+(?:\.\d+)?)")


class BrowserPinMismatchError(RuntimeError, ValueError):
    """Raised when the launched browser build or executable does not match a required pin."""


class UnsupportedTransportError(RuntimeError, ValueError):
    """Raised when a requested browser transport protocol is unsupported or unavailable."""


class CaptureStalledError(RuntimeError):
    """Raised when a stage of a browser capture never ends."""


@dataclass(slots=True)
class CaptureConfig:
    """Inputs that describe how we should drive Chromium."""

    url: str
    viewport_width: int = 1280
    viewport_height: int = 2000
    device_scale_factor: int = 2
    color_scheme: str = "light"
    reduced_motion: bool = True
    profile_id: str | None = None
    owner: str | None = None
    long_side_px: int | None = None
    ocr_policy: str | None = None
    ocr_model: str | None = None
    ocr_use_fp8: bool | None = None
    ocr_max_tiles_in_flight: int | None = None
    semantic_post_enabled: bool = False
    semantic_post_max_chars: int | None = None
    cache_seed: str | None = None
    cache_key: str | None = None
    browser_transport: str | None = None
    cft_version: str | None = None
    cft_label: str | None = None
    executable_path: Path | str | None = None
    enforce_version_pin: bool | None = None
    # Internal execution identity, bound by the job's Store rather than a
    # request option. Direct capture callers use the configured run database.
    capacity_db_path: Path | None = None
    # Private admission input. Never put this snapshot in requests, manifests,
    # logs, or durable dispatches: it contains authentication credentials.
    profile_snapshot: ProfileSnapshot | None = field(default=None, repr=False, compare=False)
    stage_callback: Callable[[str, int | None, int | None], None] | None = None
    preview_callback: Callable[[str, dict[str, Any]], None] | None = None
    # Gets the PNGs of each screenshot at once. A page that shrinks can make them worthless.
    # Gets new pictures, the page's elements so far and the language the page says it is in.
    tiles_callback: (
        Callable[[Sequence[bytes], Sequence[Mapping[str, object]], str], None] | None
    ) = None
    capture_mode: CaptureMode = "screenshot"

    def report_stage(self, stage: str, done: int | None = None, total: int | None = None) -> None:
        if self.stage_callback:
            self.stage_callback(stage, done, total)


@dataclass(slots=True)
class ScrollPolicy:
    """Manifest-friendly description of the viewport sweep routine."""

    settle_ms: int
    max_steps: int
    viewport_overlap_px: int
    viewport_step_px: int
    inner_scrollport: tuple[int, int] | None = None  # visible top/bottom in CSS viewport pixels
    inner_scrollport_rect: tuple[int, int, int, int] | None = (
        None  # left/top/right/bottom, CSS viewport pixels
    )
    capture_scope: Literal["document", "reading_pane"] = "document"


@dataclass(slots=True)
class SweepStats:
    """Counters that help ops diagnose scroll instability."""

    sweep_count: int
    total_scroll_height: int
    shrink_events: int
    retry_attempts: int
    overlap_pairs: int
    overlap_match_ratio: float
    attempt_count: int = 1
    abandoned_tile_count: int = 0
    truncated_by_max_steps: bool = False
    busy_timeout_count: int = 0
    attempt_history: list[dict[str, object]] = field(default_factory=list)


@dataclass(slots=True)
class CaptureManifest:
    """Metadata recorded alongside tiles and manifests."""

    url: str
    cft_label: str
    cft_version: str
    playwright_channel: str
    playwright_version: str
    browser_transport: str
    screenshot_style_hash: str
    viewport_width: int
    viewport_height: int
    device_scale_factor: int
    long_side_px: int
    capture_ms: int
    tiles_total: int
    scroll_policy: ScrollPolicy
    sweep_stats: SweepStats
    user_agent: str
    shrink_retry_limit: int
    blocklist_version: str
    blocklist_hits: dict[str, int]
    warnings: list[CaptureWarningEntry]
    overlap_match_ratio: float | None
    validation_failures: list[str]
    profile_id: str | None
    profile_state_sha256: str | None = None
    profile_state_status: str | None = None
    cache_seed: str | None = None
    cache_key: str | None = None
    cache_hit: bool = False
    source_checkpoint_sha256: str | None = None
    source_capture_job_id: str | None = None
    capture_reused: bool = False
    ocr_reused_tiles: int = 0
    backend_id: str | None = None
    backend_mode: str | None = None
    hardware_path: str | None = None
    requested_ocr_policy: str | None = None
    selected_ocr_policy: str | None = None
    ocr_model: str | None = None
    served_ocr_model: str | None = None
    ocr_use_fp8: bool | None = None
    ocr_prompt_template: str | None = None
    ocr_max_tiles_in_flight: int | None = None
    backend_reason_codes: list[str] = field(default_factory=list)
    ocr_global_max_concurrency: int | None = None
    browser_max_concurrency: int | None = None
    browser_capacity_wait_ms: int | None = None
    backend_reevaluate_after_s: int | None = None
    fallback_chain: list[str] = field(default_factory=list)
    hardware_capabilities: dict[str, object] | None = None
    ocr_ms: int | None = None
    selected_ocr_model: str | None = None
    served_ocr_models: list[str] = field(default_factory=list)
    request_options: dict[str, object] = field(default_factory=dict)
    capture_pipeline_version: str = CAPTURE_PIPELINE_VERSION
    configured_cft_version: str | None = None
    cft_pin_verified: bool = False
    configured_screenshot_style_hash: str | None = None
    requested_browser_transport: str | None = None
    requested_browser_channels: str | None = None
    fontconfig_sha256: str | None = None
    stitch_ms: int | None = None
    ocr_batches: list[dict[str, object]] = field(default_factory=list)
    ocr_quota: dict[str, object] | None = None
    ocr_local_service: dict[str, object] | None = None
    ocr_failover_events: list[dict[str, object]] = field(default_factory=list)
    dom_assists: list[dict[str, object]] = field(default_factory=list)
    dom_assist_summary: dict[str, object] | None = None
    ocr_autotune: dict[str, object] | None = None
    seam_markers: list[dict[str, object]] = field(default_factory=list)
    seam_marker_events: list[dict[str, object]] = field(default_factory=list)
    dedup_events: list[dict[str, object]] = field(default_factory=list)
    dedup_summary: dict[str, object] | None = None
    semantic_post_summary: dict[str, object] | None = None
    semantic_post_ms: int | None = None
    embedding_model: str | None = None
    embedding_dim: int | None = None
    sections_embedded: int | None = None
    embedding_requested_model: str | None = None
    embedding_status: str | None = None
    network_policy: dict[str, object] = field(default_factory=dict)
    navigation: dict[str, object] = field(default_factory=dict)
    artifact_sha256: dict[str, str] = field(default_factory=dict)
    source_metadata: dict[str, Any] = field(default_factory=dict)

    def metadata_checklist(self) -> dict[str, Any]:
        """Return the mandatory 6-item capture metadata checklist."""
        return capture_metadata_checklist(self)


def capture_metadata_checklist(manifest: CaptureManifest) -> dict[str, Any]:
    """Return the mandatory AGENTS.md capture metadata checklist."""
    retry_attempts = int(getattr(manifest.sweep_stats, "retry_attempts", 0) or 0)
    shrink_events = int(getattr(manifest.sweep_stats, "shrink_events", 0) or 0)
    return {
        "cft_label": manifest.cft_label,
        "cft_version": manifest.cft_version,
        "browser_transport": manifest.browser_transport,
        "playwright_version": manifest.playwright_version,
        "screenshot_style_hash": manifest.screenshot_style_hash,
        "ocr_model": manifest.ocr_model or manifest.selected_ocr_policy,
        "ocr_policy": manifest.selected_ocr_policy
        or manifest.requested_ocr_policy
        or manifest.ocr_model,
        "viewport_sweep_retries_triggered": retry_attempts > 0,
        "sweep_retry_attempts": retry_attempts,
        "sweep_shrink_events": shrink_events,
    }


@dataclass(slots=True)
class CaptureResult:
    """Tiles plus the manifest metadata required downstream."""

    tiles: List[TileSlice]
    manifest: CaptureManifest
    dom_snapshot: bytes | None = None
    abandoned_tiles: List[TileSlice] = field(default_factory=list)
    dom_overlay: list[dict[str, object]] = field(default_factory=list)
    document_url: str | None = None
    # Derived OCR evidence is intentionally absent from the immutable browser
    # source checkpoint; each OCR attempt publishes its own line geometry.
    ocr_layout: list[dict[str, Any]] = field(default_factory=list)


_SOURCE_MANIFEST_ADAPTER = TypeAdapter(CaptureManifest)
_SOURCE_TILE_ADAPTER = TypeAdapter(TileSlice)
_SOURCE_OVERLAY_ADAPTER = TypeAdapter(list[dict[str, object]])


def serialize_capture_source(
    capture: CaptureResult,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Describe captured pixels independently of mutable OCR output.

    Only the public capture result is serialized. In particular, CaptureConfig
    and its private browser profile snapshot never enter this representation.
    The Store publishes the descriptor only after every artifact is durable.
    """
    artifacts: dict[str, bytes] = {}

    def describe_tiles(tiles: Sequence[TileSlice], directory: str) -> list[dict[str, Any]]:
        result = []
        for ordinal, tile in enumerate(tiles):
            path = f"{directory}/{ordinal:06d}.png"
            artifacts[path] = tile.png_bytes
            entry = {
                item.name: getattr(tile, item.name)
                for item in fields(TileSlice)
                if item.name != "png_bytes"
            }
            entry["png_path"] = path
            result.append(entry)
        return result

    metadata: dict[str, Any] = {
        "schema_version": 1,
        "manifest": asdict(capture.manifest),
        "tiles": describe_tiles(capture.tiles, "tiles"),
        "abandoned_tiles": describe_tiles(capture.abandoned_tiles, "abandoned"),
        "dom_snapshot_path": "dom.html" if capture.dom_snapshot is not None else None,
        "dom_overlay": capture.dom_overlay,
        "document_url": capture.document_url,
    }
    if capture.dom_snapshot is not None:
        artifacts["dom.html"] = capture.dom_snapshot
    # Independent JSON values reject non-finite numbers and unsupported objects
    # before a checkpoint can become visible to a worker.
    metadata = json.loads(json.dumps(metadata, allow_nan=False))
    hydrate_capture_source(metadata, artifacts)
    return metadata, artifacts


def _hydrate_source_tile(
    raw: Any,
    artifacts: Mapping[str, bytes],
    *,
    path: str,
) -> TileSlice:
    expected = {item.name for item in fields(TileSlice)} - {"png_bytes"}
    if not isinstance(raw, dict) or set(raw) != expected | {"png_path"}:
        raise ValueError("Capture source tile has invalid metadata fields")
    if raw["png_path"] != path:
        raise ValueError("Capture source tile has an invalid artifact path")
    png = artifacts.get(path)
    if not isinstance(png, bytes) or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Capture source tile is not a PNG artifact")
    # Check these before TileSlice.__post_init__ can replace an invalid saved
    # value with a construction-time geometry default.
    for name in (
        "width",
        "height",
        "source_crop_width",
        "source_crop_height",
        "source_width",
        "source_height",
        "css_height",
    ):
        if type(raw[name]) is not int or raw[name] <= 0:
            raise ValueError(f"Capture source tile has invalid {name}")
    for name in (
        "index",
        "source_crop_x",
        "source_crop_y",
        "css_y_offset",
        "overlap_px",
        "top_overlap_px",
        "bottom_overlap_px",
    ):
        if type(raw[name]) is not int or raw[name] < 0:
            raise ValueError(f"Capture source tile has invalid {name}")
    for name in ("scale", "scale_x", "scale_y", "device_scale_factor"):
        value = raw[name]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"Capture source tile has invalid {name}")
    for name in ("source_y_offset", "viewport_y_offset"):
        value = raw[name]
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"Capture source tile has invalid {name}")
    rectangle = raw["source_rect"]
    if (
        not isinstance(rectangle, (list, tuple))
        or len(rectangle) != 4
        or any(type(value) not in (int, float) or not math.isfinite(value) for value in rectangle)
        or any(value < 0 for value in rectangle[:2])
        or any(value <= 0 for value in rectangle[2:])
    ):
        raise ValueError("Capture source tile has an invalid source rectangle")
    if (
        raw["source_crop_x"] + raw["source_crop_width"] > raw["source_width"]
        or raw["source_crop_y"] + raw["source_crop_height"] > raw["source_height"]
        or rectangle[0] + rectangle[2] > raw["source_width"] + 1
        or rectangle[1] + rectangle[3] > raw["source_height"] + 1
        or abs(rectangle[2] * raw["scale_x"] - raw["width"]) > 1
        or abs(rectangle[3] * raw["scale_y"] - raw["height"]) > 1
        or any(
            raw[name] > raw["height"]
            for name in (
                "overlap_px",
                "top_overlap_px",
                "bottom_overlap_px",
            )
        )
    ):
        raise ValueError("Capture source tile geometry is out of bounds")
    data = {name: raw[name] for name in expected}
    # Strict JSON validation restores tuples and primitive types without
    # coercing malformed strings to coordinates. PNG bytes stay binary.
    data["png_bytes"] = ""
    tile = _SOURCE_TILE_ADAPTER.validate_json(json.dumps(data, allow_nan=False), strict=True)
    tile.png_bytes = png
    # Construction defaults interpret zero overlap as "not yet calculated".
    # For a saved last tile, zero is the measured lower overlap and must survive.
    tile.top_overlap_px = raw["top_overlap_px"]
    tile.bottom_overlap_px = raw["bottom_overlap_px"]
    tile.css_y_offset = raw["css_y_offset"]
    return tile


def hydrate_capture_source(
    metadata: Mapping[str, Any],
    artifacts: Mapping[str, bytes],
) -> CaptureResult:
    """Validate and restore a complete source without navigation or OCR."""
    if (
        set(metadata)
        != {
            "schema_version",
            "manifest",
            "tiles",
            "abandoned_tiles",
            "dom_snapshot_path",
            "dom_overlay",
            "document_url",
        }
        or type(metadata["schema_version"]) is not int
        or metadata["schema_version"] != 1
    ):
        raise ValueError("Capture source has an unsupported descriptor")
    raw_manifest = metadata["manifest"]
    if not isinstance(raw_manifest, dict) or set(raw_manifest) - {
        item.name for item in fields(CaptureManifest)
    }:
        raise ValueError("Capture source has invalid manifest fields")
    manifest = _SOURCE_MANIFEST_ADAPTER.validate_json(
        json.dumps(raw_manifest, allow_nan=False),
        strict=True,
    )
    if (
        manifest.viewport_width <= 0
        or manifest.viewport_height <= 0
        or manifest.device_scale_factor <= 0
        or manifest.long_side_px <= 0
        or manifest.capture_ms < 0
        or manifest.tiles_total < 1
    ):
        raise ValueError("Capture source has invalid manifest geometry")
    all_paths: set[str] = set()

    def restore_tiles(key: str, directory: str) -> list[TileSlice]:
        entries = metadata[key]
        if not isinstance(entries, list):
            raise ValueError("Capture source tile collection is invalid")
        result = []
        for ordinal, raw in enumerate(entries):
            path = f"{directory}/{ordinal:06d}.png"
            result.append(_hydrate_source_tile(raw, artifacts, path=path))
            all_paths.add(path)
        return result

    tiles = restore_tiles("tiles", "tiles")
    abandoned_tiles = restore_tiles("abandoned_tiles", "abandoned")
    if len(tiles) != manifest.tiles_total or [tile.index for tile in tiles] != list(
        range(len(tiles))
    ):
        raise ValueError("Capture source tile count or index sequence is invalid")
    dom_path = metadata["dom_snapshot_path"]
    dom_snapshot = None
    if dom_path is not None:
        if dom_path != "dom.html" or not isinstance(artifacts.get(dom_path), bytes):
            raise ValueError("Capture source DOM artifact is invalid")
        dom_snapshot = artifacts[dom_path]
        all_paths.add(dom_path)
    if set(artifacts) != all_paths:
        raise ValueError("Capture source has unexpected or missing artifacts")
    document_url = metadata["document_url"]
    if document_url is not None and not isinstance(document_url, str):
        raise ValueError("Capture source document URL is invalid")
    overlay = _SOURCE_OVERLAY_ADAPTER.validate_json(
        json.dumps(metadata["dom_overlay"], allow_nan=False),
        strict=True,
    )
    validate_tiles([*tiles, *abandoned_tiles])
    return CaptureResult(
        tiles=tiles,
        manifest=manifest,
        dom_snapshot=dom_snapshot,
        abandoned_tiles=abandoned_tiles,
        dom_overlay=overlay,
        document_url=document_url,
    )


def resolve_browser_transport(transport: str) -> str:
    """Report the transport the launcher will actually exercise.

    BiDi-only requests are rejected. A preference list may name bidi only when cdp
    is also present, and the exercised transport is then cdp.
    """

    preferences = [value.strip().lower() for value in transport.split(",") if value.strip()]
    if not preferences or any(value not in {"cdp", "bidi"} for value in preferences):
        raise UnsupportedTransportError(
            "Browser transport must be cdp or a cdp/bidi preference list"
        )
    if "cdp" not in preferences:
        raise UnsupportedTransportError(
            "BiDi is unsupported by this Python capture adapter; select cdp"
        )
    return "cdp"


def format_cft_version(raw_version: str | None, fallback: str = "") -> str:
    """Normalize a browser version string into canonical ``chrome-<version>`` form."""
    cleaned = str(raw_version or "").strip()
    if not cleaned:
        return fallback
    match = _VERSION_NUM_RE.search(cleaned)
    if match:
        return f"chrome-{match.group(1)}"
    if cleaned.lower().startswith(("chrome-", "chromium-")):
        return cleaned
    return f"chrome-{cleaned}"


def verify_browser_build(
    *,
    observed_version: str | None,
    configured_version: str | None,
    enforce_pin: bool = False,
) -> str:
    """Verify the launched browser version against configured pin and return effective build string."""
    obs_raw = str(observed_version or "").strip()
    cfg_raw = str(configured_version or "").strip()
    obs_match = _VERSION_NUM_RE.search(obs_raw)
    cfg_match = _VERSION_NUM_RE.search(cfg_raw)
    obs_num = obs_match.group(1) if obs_match else obs_raw
    cfg_num = cfg_match.group(1) if cfg_match else cfg_raw
    obs_canonical = format_cft_version(obs_raw, fallback=cfg_raw or "chrome-unknown")

    if enforce_pin:
        if not obs_num:
            raise BrowserPinMismatchError(
                f"Browser version pin enforcement failed: expected {cfg_raw!r}, but browser reported no version"
            )
        if cfg_num and obs_num != cfg_num:
            raise BrowserPinMismatchError(
                f"Browser build mismatch: pinned CFT_VERSION {cfg_raw!r} != observed browser {obs_canonical!r}"
            )
    elif obs_num and cfg_num and obs_num != cfg_num:
        LOGGER.info(
            "Observed browser build %s differs from configured CFT_VERSION %s; recording observed build",
            obs_canonical,
            cfg_raw,
        )

    return obs_canonical if obs_num else (cfg_raw or "chrome-unknown")


def build_user_agent_for_version(browser_version: str | None) -> str:
    """User-Agent for the browser that was actually launched, including its platform."""
    match = _VERSION_NUM_RE.search(str(browser_version or ""))
    version_token = match.group(1) if match else "130.0.0.0"
    if sys.platform == "linux":
        platform_token = "X11; Linux x86_64"
    elif sys.platform == "darwin":
        platform_token = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        platform_token = "Windows NT 10.0; Win64; x64"
    return (
        f"Mozilla/5.0 ({platform_token}) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{version_token} Safari/537.36"
    )


def compute_effective_style_hash(
    *,
    settings_browser: Any,
    config: CaptureConfig,
    blocklist_version: str | None = None,
) -> str:
    """Compute effective screenshot style hash reflecting runtime geometry/mask overrides."""
    base_hash = str(getattr(settings_browser, "screenshot_style_hash", "") or "dev-sweeps-v1")
    default_w = int(getattr(settings_browser, "viewport_width", 1280))
    default_h = int(getattr(settings_browser, "viewport_height", 2000))
    default_dpr = int(getattr(settings_browser, "device_scale_factor", 2))
    default_scheme = str(getattr(settings_browser, "color_scheme", "light")).lower()
    default_long_side = int(getattr(settings_browser, "long_side_px", 1288))
    effective_long_side = int(config.long_side_px or default_long_side)

    if (
        config.viewport_width == default_w
        and config.viewport_height == default_h
        and config.device_scale_factor == default_dpr
        and config.color_scheme.lower() == default_scheme
        and effective_long_side == default_long_side
    ):
        return base_hash

    payload = {
        "base_hash": base_hash,
        "viewport": {
            "width": config.viewport_width,
            "height": config.viewport_height,
            "device_scale_factor": config.device_scale_factor,
            "color_scheme": config.color_scheme.lower(),
        },
        "long_side_px": effective_long_side,
        "mask_selectors": list(getattr(settings_browser, "screenshot_mask_selectors", ()) or ()),
        "blocklist_version": blocklist_version or "",
    }
    digest = hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    return f"{base_hash}-{digest[:8]}"


def _pinned_executable(settings_browser: Any) -> Path | None:
    executable = getattr(settings_browser, "cft_executable", None)
    if executable is None:
        executable = getattr(settings_browser, "executable_path", None)
    return executable


async def capture_tiles(config: CaptureConfig) -> CaptureResult:
    """Capture within the shared browser budget, retaining it through cleanup.

    Local API jobs, CLI captures and Redis workers acquire the same browser
    slots. Worker-job slots are separate: a Redis worker already owns one and
    must not acquire it again while it starts a browser. Release browser
    capacity before OCR starts so slow inference does not hold idle browsers.
    """
    settings = get_settings()
    validate_network_url(config.url)
    capacity = SharedResourceCapacity(
        config.capacity_db_path or settings.storage.db_path,
        settings.browser.max_concurrent_browsers,
        resource="browser",
    )
    waiting_since = time.perf_counter()
    try:
        async with async_capacity_slot(capacity):
            waited_ms = int((time.perf_counter() - waiting_since) * 1000)
            stage, since = "", time.monotonic()

            def reached(name: str, done: int | None, total: int | None) -> None:
                nonlocal stage, since
                if stage or name == "BROWSER_STARTING":  # PDFs have limits of their own.
                    stage, since = name, time.monotonic()
                config.report_stage(name, done, total)

            capture = asyncio.create_task(
                _capture_tiles(replace(config, stage_callback=reached), settings)
            )
            try:
                while not capture.done():
                    rest = since + _STAGE_LIMIT_S - time.monotonic() if stage else _STAGE_LIMIT_S
                    if rest <= 0:
                        LOGGER.error(
                            "Capture stalled in stage %s at %s", stage, _suspended_at(capture)
                        )
                        raise CaptureStalledError(
                            f"The browser stopped responding {_STAGE_WORDS.get(stage, '')}, so the capture ended "
                            f"after {_STAGE_LIMIT_S:g} seconds without progress. A script on the page that never "
                            "ends can cause this."
                        )
                    await asyncio.wait([capture], timeout=rest)
            except (asyncio.CancelledError, CaptureStalledError) as error:
                # Only one cancellation reaches the browser task. Further caller
                # cancellation must not interrupt context/browser/driver cleanup
                # and release a slot while its browser is still running.
                reason: BaseException = error
                capture.cancel()
                while not capture.done():
                    try:
                        await asyncio.wait([capture])
                    except asyncio.CancelledError as cancelled:
                        reason = cancelled
                if not capture.cancelled():
                    capture.exception()
                raise reason
            result = capture.result()
            result.manifest.browser_max_concurrency = capacity.limit
            result.manifest.browser_capacity_wait_ms = waited_ms
            return result
    finally:
        await capacity.aclose()


def _suspended_at(task: asyncio.Task[Any]) -> str:
    """List the lines a task is waiting at, from its first function to the last."""
    places = []
    inner: Any = task.get_coro()
    while inner is not None:
        frame = getattr(inner, "cr_frame", None) or getattr(inner, "gi_frame", None)
        if frame is not None:
            places.append(
                f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno} {frame.f_code.co_name}"
            )
        inner = getattr(inner, "cr_await", None) or getattr(inner, "gi_yieldfrom", None)
    return " > ".join(places)


async def _close(resource: Page | BrowserContext | Browser) -> None:
    """Close it, but don't wait for a browser that no longer answers.

    Playwright's driver ends its browsers when it exits, by force after 30 seconds.
    """
    try:
        async with asyncio.timeout(_CLOSE_LIMIT_S):
            await resource.close()
    except TimeoutError:
        LOGGER.warning("The browser didn't close its %s in time", type(resource).__name__)


async def _capture_tiles(config: CaptureConfig, settings: Settings) -> CaptureResult:
    """Own the admitted browser and its resources through their final cleanup."""
    start = time.perf_counter()
    if uses_pdf_capture(config.url, config.capture_mode):
        from app.pdf_capture import capture_pdf

        result = await capture_pdf(config, settings)
        assert result is not None  # Explicit PDF capture never falls back to Chromium.
        return result
    if config.capture_mode == "auto" and not (config.profile_id or config.profile_snapshot):
        from app.pdf_capture import capture_pdf

        # Probe only anonymous captures. An imported browser profile must never
        # be replaced by an unauthenticated download with a different identity.
        result = await capture_pdf(config, settings, auto_detect=True)
        if result is not None:
            return result

    blocklist_cfg = cached_blocklist(str(settings.browser.blocklist_path))
    warning_cfg = settings.warnings
    extra_artifacts: dict[str, Any] = {"abandoned_tiles": [], "dom_overlay": []}
    profile_state_status: str | None = None
    file: _NotAPage | None = None

    async with (
        EgressProxy(network_policy(settings, owner=current_owner())) as egress,
        async_playwright() as playwright,
    ):
        config.report_stage("BROWSER_STARTING")
        browser, actual_channel, actual_transport = await _launch_browser(
            playwright,
            settings.browser.playwright_channel,
            expected_build=settings.browser.cft_version,
            transport=settings.browser.browser_transport,
            executable=_pinned_executable(settings.browser),
            fontconfig_file=getattr(settings.browser, "fontconfig_file", None),
            proxy_url=egress.url,
        )
        actual_build = browser.version
        context = None
        storage_state_path = None
        try:
            context, storage_state_path = await _build_context(
                browser,
                config,
                profiles_root=settings.storage.profiles_root,
            )
            (
                tiles,
                sweep_stats,
                user_agent,
                blocklist_hits,
                warnings,
                dom_snapshot,
                validation_failures,
                seam_markers,
            ) = await _perform_viewport_sweeps(
                context,
                config,
                viewport_overlap_px=settings.browser.viewport_overlap_px,
                tile_overlap_px=settings.browser.tile_overlap_px,
                target_long_side_px=config.long_side_px or settings.browser.long_side_px,
                settle_ms=settings.browser.scroll_settle_ms,
                max_steps=settings.browser.max_viewport_sweeps,
                mask_selectors=settings.browser.screenshot_mask_selectors,
                shrink_retry_limit=settings.browser.shrink_retry_limit,
                blocklist_config=blocklist_cfg,
                warning_settings=warning_cfg,
                _artifacts_out=extra_artifacts,
            )
        except _NotAPage as found:
            file = found
        except EgressDenied:
            # The caller can't be told whether the address was refused or didn't answer.
            LOGGER.warning("Page not opened. Connections refused or failed: %s", egress.denials)
            raise
        finally:
            try:
                if context is not None:
                    try:
                        if storage_state_path is not None:
                            profile_state_status = await _save_profile_context(
                                context, config, settings.storage.profiles_root
                            )
                    finally:
                        await _close(context)
            finally:
                await _close(browser)

    if file is not None:
        # A screenshot would show the browser's PDF viewer: a part of page one, with its toolbar.
        from app.pdf_capture import capture_pdf
        from app.pdf_raster import MAX_PDF_LONG_SIDE

        size = min(config.long_side_px or settings.browser.long_side_px, MAX_PDF_LONG_SIDE)
        result = await capture_pdf(
            replace(config, long_side_px=size), settings, auto_detect=file.download, url=file.url
        )
        if result is None:
            raise RuntimeError("The page can't be opened: it is a download that isn't a PDF")
        result.manifest.capture_ms = int((time.perf_counter() - start) * 1000)
        result.manifest.profile_state_status = profile_state_status
        return result

    capture_ms = int((time.perf_counter() - start) * 1000)
    ocr_cfg = getattr(settings, "ocr", None)
    default_model = getattr(ocr_cfg, "model", None) if ocr_cfg is not None else None
    default_fp8 = getattr(ocr_cfg, "use_fp8", None) if ocr_cfg is not None else None
    selected_model = config.ocr_model or default_model

    manifest_payload = CaptureManifest(
        url=config.url,
        cft_label=settings.browser.cft_label if actual_channel == "cft" else "unqualified-stock",
        cft_version=f"chrome-{actual_build}",
        playwright_channel=actual_channel,
        playwright_version=_playwright_version(),
        browser_transport=actual_transport,
        screenshot_style_hash=effective_screenshot_hash(config, settings.browser),
        viewport_width=config.viewport_width,
        viewport_height=config.viewport_height,
        device_scale_factor=config.device_scale_factor,
        long_side_px=config.long_side_px or settings.browser.long_side_px,
        capture_ms=capture_ms,
        tiles_total=len(tiles),
        scroll_policy=ScrollPolicy(
            settle_ms=settings.browser.scroll_settle_ms,
            max_steps=settings.browser.max_viewport_sweeps,
            viewport_overlap_px=extra_artifacts.get(
                "viewport_overlap_px", settings.browser.viewport_overlap_px
            ),
            viewport_step_px=extra_artifacts.get(
                "viewport_step_px",
                max(1, config.viewport_height - settings.browser.viewport_overlap_px),
            ),
            inner_scrollport=extra_artifacts.get("inner_scrollport"),
            inner_scrollport_rect=extra_artifacts.get("inner_scrollport_rect"),
            capture_scope=extra_artifacts.get("capture_scope", "document"),
        ),
        sweep_stats=sweep_stats,
        user_agent=user_agent,
        shrink_retry_limit=settings.browser.shrink_retry_limit,
        blocklist_version=blocklist_cfg.version,
        blocklist_hits=blocklist_hits,
        warnings=warnings,
        overlap_match_ratio=sweep_stats.overlap_match_ratio,
        validation_failures=validation_failures,
        profile_id=config.profile_id,
        profile_state_sha256=(
            config.profile_snapshot.revision if config.profile_snapshot else None
        ),
        profile_state_status=profile_state_status,
        cache_seed=config.cache_seed,
        cache_key=config.cache_key,
        requested_ocr_policy=config.ocr_policy,
        selected_ocr_policy=config.ocr_policy or selected_model,
        ocr_model=selected_model,
        ocr_use_fp8=config.ocr_use_fp8 if config.ocr_use_fp8 is not None else default_fp8,
        ocr_max_tiles_in_flight=config.ocr_max_tiles_in_flight,
        configured_cft_version=settings.browser.cft_version,
        cft_pin_verified=actual_channel == "cft",
        configured_screenshot_style_hash=settings.browser.screenshot_style_hash,
        requested_browser_transport=settings.browser.browser_transport,
        requested_browser_channels=settings.browser.playwright_channel,
        fontconfig_sha256=fontconfig_digest(getattr(settings.browser, "fontconfig_file", None)),
        network_policy=egress.summary(),
        navigation=extra_artifacts.get("navigation", {}),
    )

    manifest_payload.seam_markers = seam_markers
    return CaptureResult(
        tiles=tiles,
        manifest=manifest_payload,
        dom_snapshot=dom_snapshot,
        abandoned_tiles=list(extra_artifacts.get("abandoned_tiles") or []),
        dom_overlay=list(extra_artifacts.get("dom_overlay") or []),
        document_url=extra_artifacts.get("document_url"),
    )


class _NotAPage(Exception):
    """The browser shows a PDF in its viewer, or downloads a file that may be one."""

    def __init__(self, url: str, *, download: bool) -> None:
        super().__init__("The address is a file, not a web page")
        self.url = url
        self.download = download


class _DocumentTracker:
    """Pair the committed top-level document with its own browser network response."""

    def __init__(self, session: CDPSession, frame_id: str) -> None:
        self.session = session
        self.frame_id = frame_id
        self.commits = 0
        self.redirects: dict[str, int] = {}
        self.responses: dict[str, dict[str, object]] = {}
        self.denied: set[str] = set()
        self.pdfs: set[str] = set()
        self.requested: dict[str, str] = {}  # the address before any redirects
        session.on("Page.frameNavigated", self._committed)
        session.on("Network.requestWillBeSent", self._request)
        session.on("Network.responseReceived", self._response)

    @classmethod
    async def attach(cls, context: BrowserContext, page: Page) -> _DocumentTracker:
        session = await context.new_cdp_session(page)
        tree = await session.send("Page.getFrameTree")
        tracker = cls(session, tree["frameTree"]["frame"]["id"])
        await session.send("Page.enable")
        await session.send("Network.enable")
        return tracker

    def _committed(self, event: dict[str, Any]) -> None:
        # Chromium sends navigatedWithinDocument for hash/history changes.
        # iframe navigations and those same-document events leave the attempt intact.
        if event["frame"]["id"] == self.frame_id:
            self.commits += 1

    def _request(self, event: dict[str, Any]) -> None:
        if event.get("frameId") != self.frame_id or event.get("type") != "Document":
            return
        loader = event["loaderId"]
        if "redirectResponse" in event:
            self.redirects[loader] = self.redirects.get(loader, 0) + 1
        else:
            self.requested[loader] = event["request"]["url"]

    def _response(self, event: dict[str, Any]) -> None:
        if event.get("frameId") != self.frame_id or event.get("type") != "Document":
            return
        loader = event["loaderId"]
        response = event["response"]
        self.responses[loader] = {
            "response_url": response["url"],
            "status": int(response["status"]),
            "redirect_count": self.redirects.get(loader, 0),
        }
        if response.get("mimeType") == "application/pdf":
            self.pdfs.add(loader)
        if any(key.lower() == "x-mdwb-egress-denied" for key in response["headers"]):
            self.denied.add(loader)

    async def identity(self) -> tuple[int, str]:
        # A protocol round trip is a barrier for prior navigation events. The
        # generation also detects a navigate-away/back to a cached loader.
        tree = await self.session.send("Page.getFrameTree")
        frame = tree["frameTree"]["frame"]
        loader = frame["loaderId"]
        if loader in self.denied:
            raise EgressDenied(PAGE_UNREACHABLE)
        if frame.get("unreachableUrl"):
            raise RuntimeError("The committed main document is a browser navigation error page")
        if frame["url"].startswith(("http://", "https://")) and loader not in self.responses:
            raise RuntimeError("Could not verify the HTTP response for the committed main document")
        return self.commits, loader


@dataclass
class _ViewportActivity:
    pending_data: set[Request] = field(default_factory=set)
    data_ended: asyncio.Event = field(default_factory=asyncio.Event)
    begun: list[Request] = field(default_factory=list)
    remaining_image_wait_ms: int = field(default_factory=lambda: _IMAGE_WAIT_PER_CAPTURE_MS)
    remaining_data_wait: float = field(default_factory=lambda: _DATA_WAIT_PER_CAPTURE_S)

    def started(self, request: Request) -> None:
        if request.resource_type in {"fetch", "xhr"}:
            self.begun.append(request)
            self.pending_data.add(request)

    def answered(self, response: Response) -> None:
        """A page that never reads the answer of its visitor counter keeps that request open.

        Only an answer that has nothing more to bring counts as ended: an error, an empty one,
        or one so short that it came together with its headers.
        """
        length = response.headers.get("content-length", "")
        brings_nothing = response.status == 204 or response.status >= 400
        if response.request in self.pending_data and (
            brings_nothing or length.isdecimal() and int(length) <= 1024
        ):
            asyncio.get_running_loop().call_later(_UNREAD_ANSWER_S, self.ended, response.request)

    def ended(self, request: Request) -> None:
        self.pending_data.discard(request)
        self.data_ended.set()

    async def settle(self, page: Page, limit_s: float, *, only: set[Request] | None = None) -> None:
        """Wait until the open requests have ended and the page shows what they brought."""

        def waiting() -> bool:
            return bool(self.pending_data if only is None else self.pending_data & only)

        started = time.monotonic()
        try:
            async with asyncio.timeout(limit_s):
                while waiting():
                    while waiting():
                        self.data_ended.clear()
                        await self.data_ended.wait()
                    await _stabilize_viewport(page, settle_ms=0)
        except TimeoutError:
            pass
        self.remaining_data_wait -= time.monotonic() - started


class _Cutting:
    """The screenshot that becomes tiles while the page already scrolls on. PNG encoding takes long."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None

    def start(self, work: Coroutine[Any, Any, None]) -> None:
        self._task = asyncio.create_task(work)

    async def done(self) -> None:
        if self._task:
            await self._task

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


type _SweepResult = tuple[
    List[TileSlice],
    SweepStats,
    str,
    dict[str, int],
    list[CaptureWarningEntry],
    bytes | None,
    list[str],
    list[dict[str, object]],
]


async def _perform_viewport_sweeps(
    context: BrowserContext,
    config: CaptureConfig,
    *,
    viewport_overlap_px: int,
    tile_overlap_px: int,
    target_long_side_px: int,
    settle_ms: int,
    max_steps: int,
    mask_selectors: Sequence[str],
    shrink_retry_limit: int,
    blocklist_config: BlocklistConfig,
    warning_settings: WarningSettings,
    _artifacts_out: dict[str, Any] | None = None,
) -> _SweepResult:
    page = await context.new_page()
    try:
        activity = _ViewportActivity()
        page.on("request", activity.started)
        page.on("response", activity.answered)
        page.on("requestfinished", activity.ended)
        page.on("requestfailed", activity.ended)
        tracker = await _DocumentTracker.attach(context, page)
        await _mask_automation(page)
        config.report_stage("NAVIGATING")
        try:
            await page.goto(config.url, wait_until="commit", timeout=30000)
        except PlaywrightError as exc:
            # The egress proxy answers a refused or failed HTTPS connection this way.
            if "ERR_TUNNEL_CONNECTION_FAILED" in exc.message:
                raise EgressDenied(PAGE_UNREACHABLE) from exc
            if "Download is starting" in exc.message:
                url = next(reversed(tracker.requested.values()), config.url)
                raise _NotAPage(url, download=True) from exc
            # Without the URL that follows: the server logs this and URLs can hold tokens.
            reason = exc.message.partition("\nCall log:")[0].partition(" at http")[0]
            reason = reason.removeprefix("Page.goto: ")
            raise RuntimeError(f"The page can't be opened: {reason}") from exc
        # A client redirect/reload can invalidate pixels, overlays, blocklist
        # CSS and readiness observations together. Retry on the live page;
        # replaying the URL could repeat a POST or lose browser state.
        for restart in range(_MAX_DOCUMENT_RESTARTS + 1):
            identity = await tracker.identity()
            generation, loader = identity
            navigation = dict(tracker.responses.get(loader, {}))
            if loader in tracker.pdfs:
                # Redirects may set cookies that the file needs, so they are followed again.
                raise _NotAPage(tracker.requested.get(loader, config.url), download=False)
            if restart:
                navigation["document_restarts"] = restart
            artifacts: dict[str, Any] = {}
            cutting = _Cutting()
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=30000)
                result = await _sweep_document(
                    page,
                    config,
                    viewport_overlap_px=viewport_overlap_px,
                    tile_overlap_px=tile_overlap_px,
                    target_long_side_px=target_long_side_px,
                    settle_ms=settle_ms,
                    max_steps=max_steps,
                    mask_selectors=mask_selectors,
                    shrink_retry_limit=shrink_retry_limit,
                    blocklist_config=blocklist_config,
                    warning_settings=warning_settings,
                    _artifacts_out=artifacts,
                    activity=activity,
                    tracker=tracker,
                    cutting=cutting,
                    generation=generation,
                    navigation=navigation,
                )
            except (PlaywrightError, RuntimeError):
                if await tracker.identity() == identity:
                    raise
            else:
                if await tracker.identity() == identity:
                    if _artifacts_out is not None:
                        _artifacts_out.update(artifacts)
                    return result
            finally:
                await cutting.stop()
        raise RuntimeError(
            "The main document kept changing during capture; refusing mixed-document evidence"
        )
    finally:
        await _close(page)


@dataclass(slots=True)
class _InnerScrollport:
    """A single dominant reading pane inside a stationary page shell."""

    element: ElementHandle
    left: int
    top: int
    right: int
    bottom: int

    @classmethod
    async def find(cls, page: Page) -> tuple[_InnerScrollport | None, int]:
        # Semantic reading surfaces and the middle column identify the foreground
        # reader without scanning every element or choosing a small side widget.
        # Multiple independent/nested readers cannot share one vertical source axis.
        handle = await page.evaluate_handle("""() => {
          const root = document.scrollingElement;
          if (!root || root.scrollHeight > innerHeight) return {element: null, unhandled: 0};
          const semantic = 'main,article,[role="main"]';
          const candidates = new Set();
          const readers = new Set();
          const visited = new Set();
          const seeds = [document.elementFromPoint(innerWidth / 2, innerHeight / 2),
                         ...document.querySelectorAll(semantic)];
          for (const seed of seeds) for (let el = seed; el && el !== root; el = el.parentElement) {
            if (visited.has(el)) continue;
            visited.add(el);
            if (el.matches('textarea,select,input,pre,code,nav,aside,[role="listbox"],[role="textbox"]')
                || el.isContentEditable || !['auto','scroll','overlay'].includes(getComputedStyle(el).overflowY)
                || el.scrollHeight <= el.clientHeight || el.clientHeight < innerHeight / 2) continue;
            const rect = el.getBoundingClientRect();
            const top = rect.top + el.clientTop;
            const fullWidth = rect.left === 0 && rect.right === innerWidth;
            const isReader = fullWidth || el.matches(semantic) || !!el.querySelector(semantic);
            if ((!isReader && rect.width < innerWidth * 0.6) || rect.width < innerWidth * 0.4
                || rect.bottom <= 0 || rect.top >= innerHeight
                || rect.right <= 0 || rect.left >= innerWidth) continue;
            const centerY = Math.max(0, top) + (Math.min(innerHeight, top + el.clientHeight) - Math.max(0, top)) / 2;
            if (![0.2, 0.5, 0.8].every(x => el.contains(document.elementFromPoint(
                rect.left + rect.width * x, centerY)))) continue;
            readers.add(el);
            if (!isReader || rect.width < innerWidth * 0.6 || rect.width !== el.offsetWidth
                || rect.height !== el.offsetHeight || !Number.isInteger(rect.left)
                || !Number.isInteger(rect.right) || rect.left < 0 || rect.right > innerWidth
                || !Number.isInteger(top) || top < 0 || top + el.clientHeight > innerHeight) continue;
            candidates.add(el);
          }
          const selected = readers.size === 1 && candidates.size === 1 ? [...candidates][0] : null;
          return {element: selected, unhandled: selected ? 0 : readers.size};
        }""")
        try:
            unhandled = await handle.evaluate("selection => selection.unhandled")
            selected = await handle.get_property("element")
            element = selected.as_element()
            if element is None:
                await selected.dispose()
                return None, int(unhandled)
            left, top, right, bottom = await element.evaluate("""el => {
              const rect = el.getBoundingClientRect();
              const top = rect.top + el.clientTop;
              return [rect.left, top, rect.right, top + el.clientHeight];
            }""")
            return cls(element, left, top, right, bottom), 0
        finally:
            await handle.dispose()

    async def geometry(self) -> dict[str, float]:
        return await self.element.evaluate(
            """(el, [left, top, right, bottom]) => {
          const rect = el.getBoundingClientRect();
          if (!el.isConnected || scrollX !== 0 || scrollY !== 0 || rect.left !== left
              || rect.right !== right || rect.width !== el.offsetWidth || rect.top + el.clientTop !== top
              || rect.height !== el.offsetHeight || el.clientHeight !== bottom - top
              || document.scrollingElement.scrollHeight > innerHeight) {
            throw Error("Reading pane geometry changed during capture; refusing mixed coordinates");
          }
          return {x: el.scrollLeft, y: el.scrollTop,
                  scroll_height: innerHeight + el.scrollHeight - el.clientHeight};
        }""",
            [self.left, self.top, self.right, self.bottom],
        )

    async def scroll_to(self, y: float) -> None:
        await self.element.evaluate(
            '(el, y) => el.scrollTo({left: 0, top: y, behavior: "instant"})', y
        )


async def _screenshot(page: Page, masks: list[Locator]) -> bytes:
    """Take a screenshot of the viewport, again if Chrome had no picture.

    On a busy computer, 15 of 455 browsers that had just started refused the first screenshot,
    and none refused a later one. The second try worked each time.
    """
    options: dict[str, Any] = {
        "type": "png",
        "full_page": False,
        "animations": "disabled",
        "caret": "hide",
        "mask": masks or None,
    }
    for _ in range(2):
        try:
            return await page.screenshot(**options)
        except PlaywrightError as exc:
            if "Unable to capture screenshot" not in exc.message:
                raise
        LOGGER.info("Chrome refused a screenshot, trying again")
        await asyncio.sleep(0.05)
    return await page.screenshot(**options)


async def _sweep_document(
    page: Page,
    config: CaptureConfig,
    *,
    viewport_overlap_px: int,
    tile_overlap_px: int,
    target_long_side_px: int,
    settle_ms: int,
    max_steps: int,
    mask_selectors: Sequence[str],
    shrink_retry_limit: int,
    blocklist_config: BlocklistConfig,
    warning_settings: WarningSettings,
    _artifacts_out: dict[str, Any],
    activity: _ViewportActivity,
    tracker: _DocumentTracker,
    cutting: _Cutting,
    generation: int,
    navigation: dict[str, object],
) -> _SweepResult:
    mask_locators = [page.locator(selector) for selector in mask_selectors]
    blocklist_hits = await apply_blocklist(page, url=page.url, config=blocklist_config)
    await _install_viewport_observers(page)
    warning_entries: list[CaptureWarningEntry] = await collect_capture_warnings(
        page, warning_settings
    )
    await page.evaluate("window.scrollTo(0, 0)")
    busy_timeout_count = 0
    emitted_busy_warning = False
    busy_res = await _stabilize_viewport(page, settle_ms=settle_ms)
    if busy_res.get("busy_timed_out"):
        busy_timeout_count += 1
        if not emitted_busy_warning:
            emitted_busy_warning = True
            warning_entries.append(
                CaptureWarningEntry(
                    code="aria-busy-timeout",
                    message="Elements with [aria-busy='true'] did not settle before timeout; captured best-effort state.",
                    count=float(busy_res.get("busy_count", 1) or 1),
                    threshold=0.0,
                )
            )

    sweep_count = 0
    shrink_events = 0
    retry_attempts = 0
    attempt_count = 1
    overlap_pairs = 0
    matching_pairs = 0
    tile_index = 0
    tiles: List[TileSlice] = []
    abandoned_tiles: List[TileSlice] = []
    attempt_history: list[dict[str, object]] = []
    dom_overlay_entries: list[dict[str, object]] = []
    seen_overlay: dict[tuple[str, str, int, int, str], dict[str, object]] = {}
    validation_failures: list[str] = []
    doubtful_sweeps: dict[int, set[Request]] = {}  # the requests that were open meanwhile
    unsettled_sweeps: set[int] = set()
    viewport_step = max(1, config.viewport_height - viewport_overlap_px)

    pane: _InnerScrollport | None = None
    pane_left, pane_right = 0, config.viewport_width
    pane_top, pane_bottom = 0, config.viewport_height
    scroll_height = await _scroll_height(page)
    page_language = ""
    if config.tiles_callback:
        page_language = str(await page.evaluate("() => `${document.documentElement.lang}`"))[:64]
    y_offset = 0.0
    previous_tile: TileSlice | None = None
    last_offset: float | None = None  # of the last screenshot; its tiles may still be in the making
    reached_bottom = False
    shown_until = 0.0  # the row up to which nothing hides text in the screenshots so far
    end_covered = False  # whether a bar hides text at the end of the last screenshot
    again = False  # the last screenshot is taken once more, without the bar that hid its end
    went_back = 0  # how often this screenshot was moved up, to show what a new bar hides
    covered_sweeps = 0
    moves = 0  # how often the page moved its text before this screenshot
    asked_offset = 0.0  # where the page was last told to scroll to

    async def kept_place(seam: float) -> bool:
        """Whether the page moved its text, and what follows the seam is back where it was."""
        nonlocal scroll_height, moves
        if pane or moves >= 5:
            return False
        height = await _keep_place(page, height=scroll_height, seam=seam)
        if height is None:
            return False
        moves += 1
        scroll_height = height
        # The browser scrolls along with text that something above pushes down.
        await page.evaluate(f"window.scrollTo(0, {asked_offset})")
        await _stabilize_viewport(page, settle_ms=settle_ms)
        return True

    async def cut(
        screenshot: bytes,
        *,
        y_offset: float,
        skip_top_css: float,
        stop_css: float | None,
        bottom_hash: str | None,
        fits_below: float | None,
    ) -> None:
        """Make tiles of a screenshot. Below the row fits_below it has to show what the last one shows."""
        nonlocal previous_tile, tile_index, overlap_pairs, matching_pairs
        new_tiles = await slice_into_tiles(
            screenshot,
            overlap_px=tile_overlap_px,
            tile_index_offset=tile_index,
            viewport_y_offset=y_offset,
            target_long_side_px=target_long_side_px,
            device_scale_factor=config.device_scale_factor,
            skip_top_css=skip_top_css,
            stop_css=stop_css,
            start_x_css=pane_left,
            stop_x_css=pane_right,
        )
        if pane:
            for tile in new_tiles:
                tile.coordinate_space = (
                    "CSS offsets in expanded scroll pane; screenshot physical-pixel source_rect"
                )
        validate_tiles(new_tiles)

        # Coordinate adjacency alone does not prove overlap. A snapped
        # viewport may touch the previous one without sharing any pixels.
        previous_end = (
            previous_tile.source_y_offset
            + previous_tile.height
            / ((previous_tile.scale_y or previous_tile.scale) * previous_tile.device_scale_factor)
            if previous_tile is not None
            else 0.0
        )
        if previous_tile is not None and new_tiles[0].source_y_offset < previous_end:
            top_hash = _seam_hash(new_tiles[0].source_y_offset)
            new_tiles[0].seam_top_hash = top_hash
            previous_tile.seam_bottom_hash = top_hash
        for intra_idx in range(len(new_tiles) - 1):
            intra_seam = _seam_hash(new_tiles[intra_idx + 1].css_y_offset)
            new_tiles[intra_idx].seam_bottom_hash = intra_seam
            new_tiles[intra_idx + 1].seam_top_hash = intra_seam
        if bottom_hash:
            new_tiles[-1].seam_bottom_hash = bottom_hash

        for tile in new_tiles:
            if previous_tile:
                await asyncio.to_thread(set_tile_overlap, previous_tile, tile)
                # Does not rehash when set_tile_overlap already stored strip evidence.
                align_cross_sweep_overlap(previous_tile, tile)
                # Tiles of one screenshot always fit. Where a bar lies in only one of two
                # screenshots, a difference isn't a fault.
                if tile is new_tiles[0] and fits_below is not None:
                    under_bar = fits_below - tile.source_y_offset
                    match = await asyncio.to_thread(
                        overlap_matches,
                        previous_tile,
                        tile,
                        hidden_px=max(
                            0,
                            math.ceil(
                                under_bar * (tile.scale_y or tile.scale) * tile.device_scale_factor
                            ),
                        ),
                    )
                    overlap_pairs += match is not None
                    matching_pairs += bool(match)
            previous_tile = tile
        tiles.extend(new_tiles)
        tile_index += len(new_tiles)
        if config.tiles_callback:
            config.tiles_callback(
                [tile.png_bytes for tile in new_tiles], dom_overlay_entries, page_language
            )

    async def restart_shrunk_attempt(new_height: int) -> None:
        nonlocal shrink_events, retry_attempts, attempt_count, tile_index, sweep_count
        nonlocal overlap_pairs, matching_pairs, previous_tile, last_offset, y_offset, scroll_height
        nonlocal busy_timeout_count, again, went_back, covered_sweeps, moves, asked_offset
        again, went_back, covered_sweeps, moves, asked_offset = False, 0, 0, 0, 0.0
        await cutting.done()
        shrink_events += 1
        if retry_attempts >= shrink_retry_limit:
            raise RuntimeError(
                "Document kept shrinking after the viewport sweep retry limit; "
                "refusing an incomplete capture"
            )
        retry_attempts += 1
        attempt_history.append(
            {
                "attempt": attempt_count,
                "reason": "scroll_height_shrank",
                "previous_scroll_height": scroll_height,
                "new_scroll_height": new_height,
                "sweeps_completed": sweep_count,
                "abandoned_tiles": len(tiles),
            }
        )
        abandoned_tiles.extend(tiles)
        tiles.clear()
        tile_index = 0
        sweep_count = 0
        overlap_pairs = 0
        matching_pairs = 0
        previous_tile = last_offset = None
        dom_overlay_entries.clear()
        seen_overlay.clear()
        validation_failures.clear()
        doubtful_sweeps.clear()
        unsettled_sweeps.clear()
        y_offset = 0.0
        scroll_height = new_height
        attempt_count += 1
        await _forget_places(page)
        if pane:
            await pane.scroll_to(0)
        else:
            await page.evaluate("window.scrollTo(0, 0)")
        retry_busy = await _stabilize_viewport(page, settle_ms=settle_ms)
        if retry_busy.get("busy_timed_out"):
            busy_timeout_count += 1

    while sweep_count < max_steps:
        if tracker.commits != generation:
            raise RuntimeError("Main document changed during capture")
        # DOM quietness can precede hydration or a new batch of feed rows.
        # Observe actual browser requests before sampling geometry and pixels.
        if activity.pending_data and activity.remaining_data_wait > 0:
            await activity.settle(
                page, min(activity.remaining_data_wait, _DATA_WAIT_PER_VIEWPORT_S)
            )
        open_before, begun_before = set(activity.pending_data), len(activity.begun)
        # An image can change layout when its intrinsic size becomes known.
        # Measure coordinates only after waiting for the visible image requests.
        pending_images, broken_images, waited_ms = await _settle_visible_images(
            page, min(_IMAGE_WAIT_PER_VIEWPORT_MS, activity.remaining_image_wait_ms)
        )
        activity.remaining_image_wait_ms = max(0, activity.remaining_image_wait_ms - waited_ms)
        # A requested scroll offset is not evidence of where the browser landed:
        # scroll snapping, anchoring and layout shrink can all move the viewport.
        x_offset, y_offset, observed_height = await _viewport_geometry(page, pane)
        if last_offset is None and pane is None and observed_height <= config.viewport_height:
            pane, unhandled_readers = await _InnerScrollport.find(page)
            if pane:
                pane_left, pane_right = pane.left, pane.right
                pane_top, pane_bottom = pane.top, pane.bottom
                pane_height = pane_bottom - pane_top
                viewport_overlap_px = min(viewport_overlap_px, pane_height // 2)
                viewport_step = max(1, pane_height - viewport_overlap_px)
                await pane.scroll_to(0)
                await _stabilize_viewport(page, settle_ms=settle_ms)
                continue
            if unhandled_readers:
                raise RuntimeError(
                    "The page contains unsupported or ambiguous independently scrolling reading panes; "
                    "refusing to publish an incomplete capture."
                )
        if last_offset is not None and await kept_place(shown_until):
            continue
        if observed_height < scroll_height:
            await restart_shrunk_attempt(observed_height)
            continue
        scroll_height = observed_height
        if x_offset != 0:
            raise RuntimeError(
                f"Viewport moved horizontally to x={x_offset}; "
                "vertical capture cannot label those pixels safely"
            )
        if last_offset is None:
            if y_offset != 0:
                raise RuntimeError(
                    f"Viewport did not reach the document top (y={y_offset}); "
                    "refusing an incomplete capture"
                )
        else:
            if y_offset <= last_offset and not again:
                if scroll_height <= shown_until:
                    # The empty end of the page went away, and everything above it is captured.
                    reached_bottom = True
                    break
                raise RuntimeError(
                    f"Viewport scrolling stalled at y={y_offset} before the document bottom"
                )
            if y_offset + pane_top > shown_until:
                raise RuntimeError(
                    f"Viewport scrolling skipped document rows {shown_until}..{y_offset + pane_top}; "
                    "refusing an incomplete capture"
                )
        covered = await _uncover_viewport(
            page,
            (pane_left, pane_top, pane_right, pane_bottom),
            pane,
            y_offset=y_offset,
            first=last_offset is None,
            again=again,
        )
        if last_offset is not None and y_offset + covered.above > shown_until:
            # A bar that wasn't there before hides rows that the last screenshot didn't have.
            back = max(last_offset + 1, shown_until - covered.above)
            if went_back < 3 and back < y_offset:
                went_back += 1
                asked_offset = back
                await (
                    pane.scroll_to(back) if pane else page.evaluate(f"window.scrollTo(0, {back})")
                )
                await _stabilize_viewport(page, settle_ms=settle_ms)
                continue
            covered.behind += 1
        at_bottom = y_offset + config.viewport_height >= scroll_height
        capture_bottom = config.viewport_height if at_bottom else pane_bottom
        bottom_reference = min(y_offset + capture_bottom, scroll_height)
        bottom_hash = _seam_hash(bottom_reference)
        step_boxes = await _harvest_viewport_dom_overlay(
            page,
            y_offset=y_offset,
            sweep_index=sweep_count,
            dpr=float(config.device_scale_factor),
            pane=pane,
            at_bottom=at_bottom,
        )
        config.report_stage("CAPTURING")
        screenshot = await _screenshot(page, mask_locators)
        screenshot_x, screenshot_y, screenshot_height = await _viewport_geometry(page, pane)
        moved = (screenshot_x, screenshot_y) != (x_offset, y_offset)
        # An ad above the screen can push the page's text down, or a header can shrink.
        if last_offset is not None and await kept_place(shown_until):
            continue
        if moved:
            if screenshot_height < scroll_height:
                await restart_shrunk_attempt(screenshot_height)
                continue
            if moves < 5:
                # The text is in its place, only the view jumped. Take this screenshot again.
                moves += 1
                await (
                    pane.scroll_to(asked_offset)
                    if pane
                    else page.evaluate(f"window.scrollTo(0, {asked_offset})")
                )
                await _stabilize_viewport(page, settle_ms=settle_ms)
                continue
            raise RuntimeError(
                "Viewport moved while taking the screenshot; "
                "refusing to attach incorrect pixel coordinates"
            )
        if pane and at_bottom and screenshot_height != scroll_height:
            # A newly extended reader turns its former footer into unobserved
            # article rows. Resample before retaining terminal chrome.
            if screenshot_height < scroll_height:
                await restart_shrunk_attempt(screenshot_height)
            else:
                scroll_height = screenshot_height
            continue
        if pending_images or broken_images:
            validation_failures.append(
                f"Viewport sweep {sweep_count} at y={y_offset:g}: "
                f"{pending_images} visible image(s) still loading, {broken_images} failed to load"
            )
        # A request may start and finish between measuring the DOM and reading
        # the pixels. Even an empty pending set then cannot establish readiness.
        # Whether it brought anything that this screenshot lacks shows at the end.
        in_doubt = open_before.union(activity.begun[begun_before:])
        if in_doubt:
            doubtful_sweeps[sweep_count] = in_doubt
        for box_entry in step_boxes:
            css_box = box_entry.get("css_box")
            css_x, css_y = (
                (round(float(css_box.get(side, 0))) for side in ("x", "y"))
                if isinstance(css_box, dict)
                else (0, 0)
            )
            dedup_key = (
                str(box_entry.get("tag") or ""),
                str(box_entry.get("text") or ""),
                css_x,
                css_y,
                str(box_entry.get("resolved_href") or box_entry.get("href") or ""),
            )
            if known := seen_overlay.get(dedup_key):
                known["last_viewport_y_offset"] = box_entry["viewport_y_offset"]
            else:
                seen_overlay[dedup_key] = box_entry
                dom_overlay_entries.append(box_entry)
        config.report_stage("TILING")
        await cutting.done()
        # The browser clamps a final scroll to the page bottom. Keep the
        # configured seam, but do not OCR the entire old viewport a second time.
        skip_top_css = 0.0
        if previous_tile is not None:
            # Under a bar the two screenshots have no pixels in common, by which a line
            # that both show could be left out. So begin with the first hidden line.
            first_needed = max(
                previous_tile.source_y_offset,
                shown_until - (2 if end_covered else viewport_overlap_px),
            )
            # The bar for which this screenshot was moved up has to be in it as a whole.
            skip_top_css = (
                float(pane_top) if went_back else max(float(pane_top), first_needed - y_offset)
            )
        cutting.start(
            cut(
                screenshot,
                y_offset=y_offset,
                skip_top_css=skip_top_css,
                stop_css=capture_bottom if pane and not at_bottom else None,
                bottom_hash=bottom_hash,
                fits_below=None if end_covered else y_offset + covered.above,
            )
        )
        last_offset = y_offset
        sweep_count += 1

        # For a terminal pane the screenshot and its surrounding geometry
        # checks establish the instant the bottom and its footer were observed.
        new_height = screenshot_height if pane and at_bottom else await _scroll_height(page, pane)
        free_end = pane_bottom if covered.below is None else covered.below
        if new_height != scroll_height and await kept_place(y_offset + free_end):
            new_height = scroll_height
        if new_height < scroll_height:
            await restart_shrunk_attempt(new_height)
            continue
        scroll_height = new_height

        await _remember_bars(page)
        covered_sweeps += covered.behind > 0
        was_again, again, went_back, moves = again, False, 0, 0
        end_covered = covered.below is not None
        shown_until = y_offset + free_end
        if in_doubt and y_offset + config.viewport_height >= scroll_height:
            # What is still on its way can make the page longer, as in a list that goes on.
            wait_s = min(max(0.0, activity.remaining_data_wait), _DATA_WAIT_PER_VIEWPORT_S)
            await activity.settle(page, wait_s, only=in_doubt)
            new_height = await _scroll_height(page, pane)
            if pane and new_height > scroll_height:
                unsettled_sweeps.add(sweep_count - 1)
            elif new_height > scroll_height:
                scroll_height = new_height
        if y_offset + config.viewport_height >= scroll_height:
            if end_covered and not was_again and sweep_count < max_steps:
                again = True
                continue
            covered_sweeps += end_covered
            reached_bottom = True
            break
        if sweep_count == max_steps:
            break

        step = viewport_step
        if end_covered:
            step = max(
                1.0, free_end - pane_top - min(viewport_overlap_px, (free_end - pane_top) // 2)
            )
        next_offset = min(
            y_offset + step,
            max(0, scroll_height - config.viewport_height),
        )
        if next_offset <= y_offset:
            reached_bottom = True
            break

        config.report_stage("SCROLLING")
        asked_offset = next_offset
        if pane:
            await pane.scroll_to(next_offset)
        else:
            await page.evaluate(f"window.scrollTo(0, {next_offset})")
        step_busy = await _stabilize_viewport(page, settle_ms=settle_ms)
        if step_busy.get("busy_timed_out"):
            busy_timeout_count += 1
            if not emitted_busy_warning:
                emitted_busy_warning = True
                warning_entries.append(
                    CaptureWarningEntry(
                        code="aria-busy-timeout",
                        message="Elements with [aria-busy='true'] did not settle before timeout; captured best-effort state.",
                        count=float(step_busy.get("busy_count", 1) or 1),
                        threshold=0.0,
                    )
                )
        # The next iteration observes the actual viewport and current height.
        # Never advance coordinates merely because scrollTo was requested.

    await cutting.done()
    if validation_failures:
        warning_entries.append(
            CaptureWarningEntry(
                code="visible-images-incomplete",
                message="Some visible images were unavailable at capture time; see validation_failures.",
                count=float(len(validation_failures)),
                threshold=0.0,
            )
        )
    if doubtful_sweeps:
        # Ads and visitor counters send requests all the time. A screenshot only lacks something
        # if its place shows more now, if a request still has no answer, or if nobody can tell.
        last = max(doubtful_sweeps)
        later = await _shown_later(page, pane, last)
        unsettled_sweeps.update(doubtful_sweeps if later is None else later[0])
        for index, requests in doubtful_sweeps.items():
            if index not in unsettled_sweeps and (
                requests & activity.pending_data
                or later
                and index in later[1]
                or any([await _in_large_frame(page, request) for request in requests])
            ):
                unsettled_sweeps.add(index)
        if (
            reached_bottom
            and last == sweep_count - 1
            and await _scroll_height(page, pane) > scroll_height
        ):
            unsettled_sweeps.add(last)
    if unsettled_sweeps:
        validation_failures.append(
            f"Data requests were unsettled on {len(unsettled_sweeps)} viewport(s)"
        )
        warning_entries.append(
            CaptureWarningEntry(
                code="viewport-data-pending",
                message="Something appeared only after its place was captured, or could still have: data was on its way.",
                count=float(len(unsettled_sweeps)),
                threshold=0.0,
            )
        )
    if covered_sweeps:
        warning_entries.append(
            CaptureWarningEntry(
                code="text-covered",
                message="Something that stays on screen, such as a dialog, lies over text that no screenshot shows without it.",
                count=float(covered_sweeps),
                threshold=0.0,
            )
        )
    status = navigation.get("status")
    if isinstance(status, int) and status >= 400:
        failure = f"Main document navigation returned HTTP {status}"
        validation_failures.append(failure)
        warning_entries.append(
            CaptureWarningEntry(
                code="navigation-http-error",
                message=failure,
                count=1.0,
                threshold=0.0,
            )
        )
    truncated_by_max_steps = (
        not reached_bottom
        and sweep_count >= max_steps
        and (y_offset + config.viewport_height < scroll_height)
    )
    if truncated_by_max_steps:
        warning_entries.append(
            CaptureWarningEntry(
                code="max-sweeps-truncated",
                message="Viewport sweep reached max_viewport_sweeps before document bottom; capture is truncated.",
                count=float(sweep_count),
                threshold=float(max_steps),
            )
        )

    attempt_history.append(
        {
            "attempt": attempt_count,
            "reason": "truncated_max_steps" if truncated_by_max_steps else "completed",
            "scroll_height": scroll_height,
            "sweeps_completed": sweep_count,
            "active_tiles": len(tiles),
        }
    )

    user_agent = await page.evaluate("navigator.userAgent")
    await _show_bars(page)
    dom_html = await page.content()
    document_url = page.url

    stats = SweepStats(
        sweep_count=sweep_count,
        total_scroll_height=scroll_height,
        shrink_events=shrink_events,
        retry_attempts=retry_attempts,
        overlap_pairs=overlap_pairs,
        overlap_match_ratio=_safe_ratio(matching_pairs, overlap_pairs),
        attempt_count=attempt_count,
        abandoned_tile_count=len(abandoned_tiles),
        truncated_by_max_steps=truncated_by_max_steps,
        busy_timeout_count=busy_timeout_count,
        attempt_history=attempt_history,
    )
    sweep_warnings = build_sweep_warning(
        shrink_events=stats.shrink_events,
        overlap_pairs=stats.overlap_pairs,
        overlap_match_ratio=stats.overlap_match_ratio,
        settings=warning_settings,
    )
    warning_entries.extend(sweep_warnings)
    dom_bytes: bytes | None = dom_html.encode("utf-8") if dom_html else None
    seam_markers = _collect_seam_markers(tiles)
    _artifacts_out["viewport_overlap_px"] = viewport_overlap_px
    _artifacts_out["viewport_step_px"] = viewport_step
    _artifacts_out["inner_scrollport"] = (pane_top, pane_bottom) if pane else None
    _artifacts_out["inner_scrollport_rect"] = (
        (pane_left, pane_top, pane_right, pane_bottom) if pane else None
    )
    _artifacts_out["capture_scope"] = (
        "reading_pane"
        if pane and (pane_left != 0 or pane_right != config.viewport_width)
        else "document"
    )
    _artifacts_out["abandoned_tiles"] = abandoned_tiles
    _artifacts_out["dom_overlay"] = dom_overlay_entries
    _artifacts_out["document_url"] = document_url
    _artifacts_out["navigation"] = {**navigation, "document_url": document_url}
    return (
        tiles,
        stats,
        user_agent,
        blocklist_hits,
        warning_entries,
        dom_bytes,
        validation_failures,
        seam_markers,
    )


def effective_screenshot_hash(config: CaptureConfig, browser: BrowserSettings) -> str:
    """Bind effective viewport, mask selectors and actual injected style bytes."""
    blocklist = cached_blocklist(str(browser.blocklist_path))
    payload = {
        "configured_style_hash": browser.screenshot_style_hash,
        "blocklist_css": blocklist.css_for_url(config.url),
        "masks": list(browser.screenshot_mask_selectors),
        "viewport": [config.viewport_width, config.viewport_height, config.device_scale_factor],
        "color_scheme": config.color_scheme,
        "reduced_motion": config.reduced_motion,
        "animations": "disabled",
        "caret": "hide",
        "full_page": False,
        "capture_pipeline_version": CAPTURE_PIPELINE_VERSION,
        "fontconfig_sha256": fontconfig_digest(getattr(browser, "fontconfig_file", None)),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


# Without these names every page that brings no fonts is drawn with one and the same font.
# Tesseract reads code in Liberation Mono better than in DejaVu Sans Mono.
_GENERIC_FONTS = {
    "sans-serif": ("Liberation Sans", "Arimo", "DejaVu Sans", "Noto Sans", "FreeSans"),
    "serif": ("Liberation Serif", "Tinos", "DejaVu Serif", "Noto Serif", "FreeSerif"),
    "monospace": ("Liberation Mono", "Cousine", "FreeMono", "DejaVu Sans Mono", "Noto Sans Mono"),
}
# Fonts with letters of the same width, which Chrome accepts in place of the others.
_REPLACEMENT_FONTS = {
    "Arial": ("Liberation Sans", "Arimo"),
    "Helvetica": ("Liberation Sans", "Arimo"),
    "Arial Narrow": ("Liberation Sans Narrow",),
    "Times New Roman": ("Liberation Serif", "Tinos"),
    "Times": ("Liberation Serif", "Tinos"),
    "Courier New": ("Liberation Mono", "Cousine"),
    "Courier": ("Liberation Mono", "Cousine"),
    "Calibri": ("Carlito",),
    "Cambria": ("Caladea",),
    "Georgia": ("Gelasio",),
}


def _system_fontconfig_bytes() -> bytes:
    cache = escape(str(Path.home() / ".cache/mdwb/fontcache"), quote=False)

    def aliases(fonts: Mapping[str, Sequence[str]], attribute: str, kind: str) -> str:
        return "".join(
            f"<alias{attribute}><family>{name}</family><{kind}>"
            + "".join(f"<family>{font}</family>" for font in choices)
            + f"</{kind}></alias>"
            for name, choices in fonts.items()
        )

    # Whatever names none of the generic families, like the font for system-ui, is sans-serif.
    others = (
        '<match target="pattern">'
        + "".join(
            f'<test qual="all" name="family" compare="not_eq"><string>{name}</string></test>'
            for name in _GENERIC_FONTS
        )
        + '<edit name="family" mode="append_last"><string>sans-serif</string></edit></match>'
    )
    return (
        '<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">'
        "<fontconfig><dir>/usr/share/fonts</dir><dir>/usr/local/share/fonts</dir>"
        + aliases(_REPLACEMENT_FONTS, ' binding="same"', "accept")
        + others
        + aliases(_GENERIC_FONTS, "", "prefer")
        + f"<cachedir>{cache}</cachedir></fontconfig>"
    ).encode()


def fontconfig_digest(path: Path | None) -> str | None:
    if sys.platform != "linux":
        if path is not None:
            raise ValueError("Fontconfig overrides are supported only on Linux")
        return None
    content = path.read_bytes() if path else _system_fontconfig_bytes()
    return hashlib.sha256(content).hexdigest()


_MAX_BROWSER_TMPDIR_BYTES = 52
_SHORT_TMPDIR_CANDIDATES: tuple[str, ...] = ("/tmp", "/var/tmp")


def _resolve_browser_tmpdir(
    tmpdir: str | None,
    *,
    platform: str | None = None,
    candidates: Sequence[str] = _SHORT_TMPDIR_CANDIDATES,
) -> str | None:
    """Return a short POSIX temp directory when ``tmpdir`` risks Chromium's sun_path limit.

    Chromium places its ProcessSingleton Unix domain socket at
    ``$TMPDIR/.org.chromium.Chromium.XXXXXX/SingletonSocket`` (+46 bytes).
    POSIX ``sockaddr_un.sun_path`` is limited to 108 bytes on Linux (104 bytes on
    macOS/BSD), so caller ``TMPDIR`` paths longer than ~61 bytes (e.g. per-installer
    temp directories) cause Chromium to abort with ``SIGTRAP``.
    """
    active_platform = sys.platform if platform is None else platform
    if active_platform == "win32" or not tmpdir:
        return None
    stripped = tmpdir.rstrip("/") or "/"
    effective = stripped if os.path.isabs(stripped) else os.path.abspath(stripped)
    effective = effective.rstrip("/") or "/"
    if len(os.fsencode(effective)) <= _MAX_BROWSER_TMPDIR_BYTES:
        return None
    for candidate in candidates:
        normalized = candidate.rstrip("/") or "/"
        if (
            len(os.fsencode(normalized)) <= _MAX_BROWSER_TMPDIR_BYTES
            and os.path.isdir(normalized)
            and os.access(normalized, os.W_OK | os.X_OK)
        ):
            return normalized
    return None


def _browser_font_environment(path: Path | None) -> dict[str, str] | None:
    """Isolate Linux capture fonts from user aliases; preserve the host config."""
    if sys.platform != "linux":
        fontconfig_digest(path)
        return None
    if path is None:
        content = _system_fontconfig_bytes()
        digest = hashlib.sha256(content).hexdigest()
        path = Path.home() / ".cache/mdwb/fonts" / f"{digest}.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as stream:
                stream.write(content)
        except FileExistsError:
            if path.read_bytes() != content:
                raise ValueError("Generated browser font configuration has unexpected bytes")
    if not path.is_file():
        raise ValueError("Browser font configuration is unavailable")
    return {**os.environ, "FONTCONFIG_FILE": str(path.resolve())}


def _browser_launch_environment(path: Path | None) -> dict[str, str] | None:
    """Build browser subprocess environment with font isolation and a sun_path-safe TMPDIR."""
    env = _browser_font_environment(path)
    current_tmpdir = (env if env is not None else os.environ).get("TMPDIR")
    short_tmpdir = _resolve_browser_tmpdir(current_tmpdir)
    if short_tmpdir is None:
        return env
    LOGGER.info(
        "Using short browser TMPDIR=%s instead of %d-byte caller TMPDIR to avoid Chromium socket path overflow",
        short_tmpdir,
        len(os.fsencode(current_tmpdir or "")),
    )
    merged = dict(os.environ) if env is None else dict(env)
    merged["TMPDIR"] = short_tmpdir
    return merged


async def _install_viewport_observers(page: Page) -> None:
    await page.evaluate(
        """
(() => {
  if (window.__mdwbObserverState) return;
  const state = {
    lastMutationTs: performance.now(),
    lastIntersectionTs: performance.now(),
    intersectedCount: 0,
  };
  window.__mdwbObserverState = state;
  try {
    if (typeof IntersectionObserver !== 'undefined') {
      const io = new IntersectionObserver((entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            state.intersectedCount += 1;
            state.lastIntersectionTs = performance.now();
            const target = entry.target;
            if (target && target.getAttribute) {
              const dataSrc = target.getAttribute('data-src') || target.getAttribute('data-lazy-src');
              if (dataSrc && target.tagName === 'IMG' && !target.getAttribute('src')) {
                target.setAttribute('src', dataSrc);
              }
            }
          }
        }
      }, { root: null, rootMargin: '200px 0px', threshold: 0.01 });
      const observeAll = () => {
        const nodes = document.querySelectorAll('img[loading="lazy"], [data-lazy], [data-src], section, article, main, table, pre');
        nodes.forEach((n) => io.observe(n));
      };
      observeAll();
      state.observeAll = observeAll;
    }
    if (typeof MutationObserver !== 'undefined' && document.documentElement) {
      const mo = new MutationObserver(() => {
        state.lastMutationTs = performance.now();
        if (state.observeAll) state.observeAll();
      });
      mo.observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['aria-busy', 'style', 'class', 'hidden'] });
    }
  } catch (_err) {}
})();
        """
    )


async def _stabilize_viewport(page: Page, *, settle_ms: int) -> dict[str, Any]:
    """Wait for fonts, bounded [aria-busy='true'] completion, and IntersectionObserver layout settling."""
    busy_timeout_ms = min(2000, max(80, int(settle_ms) * 5))
    quiet_window_ms = min(150, max(20, int(settle_ms) // 2))
    res = await page.evaluate(
        """
async ({ busyTimeoutMs, quietWindowMs }) => {
  const start = performance.now();
  try {
    if (document.fonts && document.fonts.ready) {
      await Promise.race([
        document.fonts.ready,
        new Promise((r) => setTimeout(r, Math.min(800, busyTimeoutMs))),
      ]);
    }
  } catch (_e) {}

  const hasBusy = () => {
    const busyNodes = document.querySelectorAll('[aria-busy="true"]');
    return busyNodes ? busyNodes.length : 0;
  };

  const getScrollHeight = () => {
    const el = document.scrollingElement || document.documentElement || document.body;
    return el ? el.scrollHeight : 0;
  };

  let lastHeight = getScrollHeight();
  let stableSince = performance.now();

  while ((performance.now() - start) < busyTimeoutMs) {
    const busyCount = hasBusy();
    const currHeight = getScrollHeight();
    const obs = window.__mdwbObserverState;
    const recentObs = obs ? Math.max(obs.lastMutationTs || 0, obs.lastIntersectionTs || 0) : 0;
    const now = performance.now();

    if (currHeight !== lastHeight) {
      lastHeight = currHeight;
      stableSince = now;
    }

    const quietFor = now - Math.max(stableSince, recentObs);
    if (busyCount === 0 && quietFor >= quietWindowMs) {
      break;
    }
    await new Promise((r) => setTimeout(r, 25));
  }

  // A page that isn't drawn gets no animation frames.
  await Promise.race([
    new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))),
    new Promise((r) => setTimeout(r, 1000)),
  ]);
  const remainingBusy = hasBusy();
  return {
    supported: true,
    busy_timed_out: remainingBusy > 0,
    busy_count: remainingBusy,
    scroll_height: getScrollHeight(),
  };
}
        """,
        {"busyTimeoutMs": busy_timeout_ms, "quietWindowMs": quiet_window_ms},
    )
    await page.wait_for_timeout(settle_ms)
    if isinstance(res, dict):
        return res
    return {"supported": False, "busy_timed_out": False, "busy_count": 0}


async def _settle_visible_images(page: Page, timeout_ms: int) -> tuple[int, int, int]:
    """Return pending/failed image counts and time spent waiting for this viewport."""
    result = await page.evaluate(
        """
async (timeoutMs) => {
  const start = performance.now();
  while (true) {
    let pending = 0, broken = 0;
    for (const img of document.images) {
      if (img.complete && img.naturalWidth > 0) continue;
      if (!img.currentSrc && !img.getAttribute('src')?.trim() && !img.srcset
          && !img.closest('picture')?.querySelector('source[srcset]')) continue;
      if (!img.checkVisibility({opacityProperty: true, visibilityProperty: true})
          || !img.getClientRects().length) continue;
      const rect = img.getBoundingClientRect();
      // An image without dimensions can be a zero-sized inline box until its
      // bytes arrive. Include it if that position lies inside the viewport.
      if (rect.left >= innerWidth || rect.top >= innerHeight
          || (rect.width ? rect.right <= 0 : rect.left < 0)
          || (rect.height ? rect.bottom <= 0 : rect.top < 0)) continue;
      if (img.complete) broken++;
      else pending++;
    }
    const elapsed = performance.now() - start;
    if (!pending || elapsed >= timeoutMs) return [pending, broken, Math.ceil(elapsed)];
    await new Promise(resolve => setTimeout(resolve, Math.min(50, timeoutMs - elapsed)));
  }
}
        """,
        timeout_ms,
    )
    pending, broken, elapsed = result
    return pending, broken, elapsed


async def _viewport_geometry(
    page: Page, pane: _InnerScrollport | None = None
) -> tuple[float, float, int]:
    """Read observed CSS scroll coordinates and document height together."""
    result = (
        await pane.geometry()
        if pane
        else await page.evaluate(
            """
() => {
  const el = document.scrollingElement || document.documentElement || document.body;
  return { x: window.scrollX, y: window.scrollY, scroll_height: el ? el.scrollHeight : 0 };
}
        """
        )
    )
    if not isinstance(result, dict):
        raise ValueError("Browser did not report viewport geometry")
    coordinates: list[float] = []
    for key in ("x", "y", "scroll_height"):
        value = result.get(key)
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
        ):
            raise ValueError("Browser reported invalid viewport geometry")
        coordinates.append(float(value))
    x, y, height = coordinates
    if y < 0 or height <= 0:
        raise ValueError("Browser reported invalid viewport geometry")
    return x, y, int(height)


async def _harvest_viewport_dom_overlay(
    page: Page,
    *,
    y_offset: float,
    sweep_index: int,
    dpr: float,
    pane: _InnerScrollport | None = None,
    at_bottom: bool = False,
) -> list[dict[str, object]]:
    """Harvest viewport-synchronized DOM element bounding boxes and stamp coordinates onto elements."""
    raw = await page.evaluate(
        """
({ yOffset, sweepIndex, dpr, pane, left, top, right, bottom, atBottom }) => {
  const selectors = 'h1,h2,h3,h4,h5,h6,p,li,figcaption,caption,pre,code,table,th,td,a,[role="heading"]';
  // All elements in page order, also those inside of web components.
  const elements = [];
  const collect = (root, depth) => {
    for (const el of root.querySelectorAll('*')) {
      elements.push(el);
      if (el.shadowRoot && depth < 50) collect(el.shadowRoot, depth + 1);
    }
  };
  collect(document, 0);
  const parentOf = (el) => el.parentElement || el.getRootNode().host || null;
  // Other text stands in blocks too, mostly a div. Their boxes keep columns apart.
  const blocks = new Set();
  for (const element of elements) {
    if (![...element.childNodes].some((node) => node.nodeType === Node.TEXT_NODE && node.data.trim())) continue;
    if (element.closest('h1,h2,h3,h4,h5,h6,p,figcaption,caption,pre,[role="heading"],script,style,noscript')) continue;
    let el = element;
    while (el && /^(inline|contents)/.test(window.getComputedStyle(el).display)) el = parentOf(el);
    if (el && !el.matches(selectors)) blocks.add(el);
  }
  // Tasks begin with a checkbox. Mostly each is a list item, but GitHub puts several into one.
  // Checkboxes that filter a list of products can be clicked and aren't tasks.
  const tasks = new Map();
  const checkboxes = new Map();
  for (const box of elements) {
    const item = box.matches('input[type="checkbox"]') && box.getBoundingClientRect().width > 0 && box.closest('li');
    if (item) checkboxes.set(item, [...(checkboxes.get(item) || []), box]);
  }
  for (const [item, inside] of checkboxes) {
    for (const box of inside.slice(0, 200)) {
      let entry = inside.length > 1 ? box : item;
      while (entry !== item && inside.every((el) => el === box || !entry.parentElement.contains(el))) entry = entry.parentElement;
      if (entry === box || !(box.disabled || /task|to-?do|check-?list/i.test(`${box.className} ${entry.className}`))) continue;
      const before = document.createRange();
      before.setStart(entry, 0);
      before.setEndBefore(box);
      if (!before.toString().trim()) tasks.set(entry, box);
    }
  }
  const typed = 'kbd,samp,tt'; // written like code
  const nodes = [...elements.entries()].filter(([, el]) => blocks.has(el) || tasks.has(el) || el.matches(selectors)
    || el.matches(typed) && !el.closest('pre'));
  // The numbers of a list's items, as the browser counts them.
  const lists = new Map();
  const ordinal = (item) => {
    const list = item.parentElement;
    if (!list) return 1;
    if (!lists.has(list)) {
      const items = [...list.children].filter((el) => el.localName === 'li' && window.getComputedStyle(el).display === 'list-item');
      let next = list.reversed && !list.hasAttribute('start') ? items.length : (list.start ?? 1);
      lists.set(list, new Map(items.map((el) => {
        if (el.hasAttribute('value')) next = el.value;
        next += list.reversed ? -1 : 1;
        return [el, list.reversed ? next + 1 : next - 1];
      })));
    }
    return lists.get(list).get(item);
  };
  // A menu that stays on screen is in every screenshot. Remember what was already shown whole.
  const memory = Symbol.for('mdwb.shown');
  if (yOffset === 0 || !(window[memory] instanceof WeakMap)) window[memory] = new WeakMap();
  const shown = window[memory];
  // Whether something is true of an element or of anything around it.
  const around = (isTrue) => {
    const known = new Map();
    return (element) => {
      const path = [];
      let el = element;
      while (el && !known.has(el) && !isTrue(el)) {
        path.push(el);
        el = parentOf(el);
      }
      const found = Boolean(el) && (known.get(el) ?? true);
      for (const inner of [...path, element]) known.set(inner, found);
      return found;
    };
  };
  const staysOnScreen = around((el) => /^(fixed|sticky)$/.test(window.getComputedStyle(el).position));
  // Closed menus lie over the text, transparent or cut off by a parent without height.
  // What is just fading in is in the picture, because the screenshot ends animations.
  const moving = new Set(document.getAnimations().map((animation) => animation.effect?.target));
  const transparent = around((el) => parseFloat(window.getComputedStyle(el).opacity) === 0 && !moving.has(el));
  const windows = new Map([[document.body, null], [document.documentElement, null]]);
  const windowOf = (el) => {
    // The part of the page in which an element can show its content, null for all of it.
    if (!el || windows.has(el)) return windows.get(el) ?? null;
    windows.set(el, null);
    const style = window.getComputedStyle(el);
    let outer = style.position === 'fixed' ? null : parentOf(el);
    while (outer && style.position === 'absolute' && window.getComputedStyle(outer).position === 'static') outer = parentOf(outer);
    let area = windowOf(outer);
    const [cutsX, cutsY] = [style.overflowX, style.overflowY].map((value) => value !== 'visible');
    if ((cutsX || cutsY) && !/^(inline|contents)$/.test(style.display)) {
      const own = el.getBoundingClientRect();
      const [left, top, right, bottom] = area || [-Infinity, -Infinity, Infinity, Infinity];
      area = [
        cutsX ? Math.max(left, own.left) : left, cutsY ? Math.max(top, own.top) : top,
        cutsX ? Math.min(right, own.right) : right, cutsY ? Math.min(bottom, own.bottom) : bottom,
      ];
    }
    windows.set(el, area);
    return area;
  };
  const cutOff = (el, rect, least = 0) => {
    const area = windowOf(el);
    return Boolean(area) && (Math.min(rect.right, area[2]) - Math.max(rect.left, area[0]) <= least
      || Math.min(rect.bottom, area[3]) - Math.max(rect.top, area[1]) <= least);
  };
  // The number of a line is no code: the page marks it as such or leaves it out of a copy.
  const numbersLine = (el, node) => {
    if (!/^\\s*\\d+\\s*$/.test(node.data)) return false;
    for (let outer = node.parentElement; outer && outer !== el; outer = outer.parentElement) {
      if (outer.ariaHidden === 'true' || window.getComputedStyle(outer).userSelect === 'none'
          || /(^|[ _-])(line-?(no|nos|nums?|numbers?)|gutter|ln)($|[ _-])/i.test(outer.getAttribute('class') || '')) return true;
    }
    return false;
  };
  // Where lines of code begin inside its box, how wide a space is and how high a line:
  // these tell indentation and blank lines.
  const codeGrid = (el, box) => {
    const texts = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const round = (value) => Math.round(value * 1000) / 1000;
    const range = document.createRange();
    let left = null, width = 0, height = 0;
    for (let count = 0; count < 200 && texts.nextNode(); count++) {
      const node = texts.currentNode;
      if (numbersLine(el, node)) continue;
      const measure = (found) => {
        if (!found) return null;
        range.setStart(node, found.index);
        range.setEnd(node, found.index + found[0].length);
        const area = range.getBoundingClientRect();
        return area.width > 0 ? area : null;
      };
      const style = window.getComputedStyle(node.parentElement || el);
      const start = left === null && measure(/[^\\r\\n]/.exec(node.data));
      if (start) {
        left = start.left - box.left;
        height = parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.2 || 0;
      }
      const gap = /^(pre|break)/.test(style.whiteSpace) && / +/.exec(node.data);
      const space = measure(gap);
      if (space) {
        width = space.width / gap[0].length;
        break;
      }
      const word = !width && /[!-~]+/.exec(node.data);
      width ||= (measure(word)?.width ?? 0) / (word ? word[0].length : 1);
    }
    return left === null ? {} : { code_left: round(left), letter_width: round(width), line_height: round(height) };
  };
  // The lines of code as the page has them and where they are drawn in its box: OCR misreads
  // single characters and overlooks pale comments and lone brackets. Also how far the numbers
  // of the lines reach if the page has some.
  const codeLines = (el, box, space) => {
    const inner = document.createTreeWalker(el, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    const wide = (gap) => space > 0 ? ' '.repeat(Math.min(200, Math.max(0, Math.round(gap / space)))) : '';
    let numbered = [...el.querySelectorAll('*')].slice(0, 50)
      .some((inside) => /^(counter\\(|"\\s*\\d+\\s*"$)/.test(window.getComputedStyle(inside, '::before').content));
    let numbers_until = box.width; // No code begins left of this. Numbers can have a box of their own.
    const found = [];
    let line = null, blank = '', block = null;
    for (let count = 0; inner.nextNode();) {
      const node = inner.currentNode;
      if (node.nodeType === Node.ELEMENT_NODE) {
        if (node.localName === 'br') [line, blank] = [null, ''];
        continue;
      }
      if (numbersLine(el, node)) {
        numbered = true;
        continue;
      }
      const inside = node.parentElement || el;
      const style = window.getComputedStyle(inside);
      if (style.visibility === 'hidden' || transparent(inside)
          || /^rgba\\(.*, 0\\)$|\\/ 0\\)$/.test(style.webkitTextFillColor)) continue;
      const button = inside.closest('button, [role="button"]');
      if (button && button !== el && el.contains(button)) continue; // such as "Copy"
      let outer = inside;
      while (outer !== el && /^(inline|contents)/.test(window.getComputedStyle(outer).display)) outer = outer.parentElement;
      if (outer !== block) [line, blank, block] = [null, '', outer];
      const kept = /^(pre|break)/.test(style.whiteSpace);
      for (const { 0: part, index } of node.data.matchAll(/\\n|[^\\S\\n]+|\\S(?:[^\\n]*\\S)?/g)) {
        if (part === '\\n' && kept) {
          [line, blank] = [null, ''];
          continue;
        }
        if (!part.trim()) {
          blank = kept ? blank + part : ' ';
          continue;
        }
        if (count++ >= 10000) return {};
        range.setStart(node, index);
        range.setEnd(node, index + part.length);
        const { left, top, right, bottom, width, height } = range.getBoundingClientRect();
        if (width <= 0 || height <= 0) continue;
        numbers_until = Math.min(numbers_until, left - box.left);
        if (line) {
          line.text += blank || wide(left - line.end);
          line.left = Math.min(line.left, left);
          line.right = Math.max(line.right, right);
          line.bottom = Math.max(line.bottom, bottom);
        } else {
          line = { left, top, right, bottom, inside, height: range.getClientRects()[0].height, text: kept ? blank : '' };
          found.push(line);
        }
        line.text += kept ? part : part.replace(/\\s+/g, ' ');
        line.end = right;
        blank = '';
      }
    }
    // Elements beside each other show one line.
    const rows = [];
    for (const each of found.sort((a, b) => a.top - b.top)) {
      const row = rows.at(-1);
      if (row && each.top + each.height / 2 < Math.max(...row.map((other) => other.bottom))) row.push(each);
      else rows.push([each]);
    }
    const lines = [];
    if (rows.length > 5000) return { ...(numbered && { numbers_until }) };
    for (const row of rows) {
      row.sort((a, b) => a.left - b.left);
      const [{ left, top, height, inside }] = row;
      const [ends, bottom] = ['right', 'bottom'].map((side) => Math.max(...row.map((each) => each[side])));
      if (cutOff(inside, { left, right: ends, top, bottom })) continue;
      const right = Math.min(ends, windowOf(inside)?.[2] ?? Infinity, window.innerWidth);
      // Readers can scroll to the rest of a long line, but not to what is hidden.
      let scroller = ends > right + 1 ? inside : null;
      while (scroller && window.getComputedStyle(scroller).overflowX === 'visible') scroller = parentOf(scroller);
      let text = row.map((each, index) => index ? wide(each.left - row[index - 1].right) + each.text.trimStart() : each.text)
        .join('').replace(/[\\u200b\\u2060\\ufeff]/g, '').replace(/[\\u00a0\\u202f]/g, ' ');
      // Without its text, a line only tells that there is code at this place.
      if (scroller && !/^(auto|scroll)$/.test(window.getComputedStyle(scroller).overflowX)
          || [top, bottom - height].some((y) => cutOff(inside, { left, right: ends, top: y + height / 2 - 1, bottom: y + height / 2 + 1 }))
          // One of them goes on below, because its box is too narrow.
          || row.length > 1 && row.some((each) => each.bottom - each.top > 1.5 * each.height)
          || !text.trim() || text.length > 1000) text = '';
      lines.push([left - box.left, top - box.top, right - left, bottom - top]
        .map((value) => Math.round(value * 10) / 10).concat(text));
    }
    return { ...(numbered && { numbers_until }), ...(lines.length && { lines }) };
  };
  // The lines of a link, or of code within text, in its box: the words that are read there
  // belong to it. Text that only a screen reader finds isn't one of them.
  const inlineLines = (el, box) => {
    if (el.closest('pre')) return {};
    // Small raised marks like [9] are seldom read right. What stands before one tells where it begins.
    let before = null;
    if (el.localName === 'a' && el.textContent.trim().length <= 12 && (el.closest('sup') || el.querySelector('sup'))) {
      const earlier = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      earlier.currentNode = el;
      before = '';
      const extent = document.createRange();
      for (let count = 0; count < 100 && !/\\s/.test(before) && before.length < 100 && earlier.previousNode(); count++) {
        const node = earlier.currentNode;
        extent.selectNodeContents(node);
        const last = [...extent.getClientRects()].at(-1);
        if (!last || cutOff(node.parentElement, last, 1)) continue; // hidden
        if (last.top > box.bottom || last.bottom < box.top || last.left > box.left) break; // another line
        before = node.data + before;
      }
      before = /\\S*$/.exec(before)[0].slice(-100);
    }
    const texts = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    const found = [];
    let blank = '';
    for (let count = 0; texts.nextNode();) {
      const node = texts.currentNode;
      const inside = node.parentElement || el;
      if (!node.data.trim() || inside !== el && !inPicture(inside, inside.getBoundingClientRect())) {
        blank = ' ';
        continue;
      }
      range.selectNodeContents(node);
      const parts = range.getClientRects().length === 1 ? /\\S(?:[^]*\\S)?/g : /\\S+/g;
      let end = 0;
      for (const { 0: part, index } of node.data.matchAll(parts)) {
        if (index > end) blank = ' ';
        range.setStart(node, index);
        range.setEnd(node, index + part.length);
        end = index;
        // A long address or name can be broken anywhere.
        for (const letters of range.getClientRects().length > 1 ? part : [part]) {
          if (count++ >= 2000) return {};
          range.setStart(node, end);
          range.setEnd(node, end + letters.length);
          end += letters.length;
          const { left, top, right, bottom, width, height } = range.getBoundingClientRect();
          // What only a screen reader should find often has a window of one pixel.
          if (width <= 0 || height <= 0 || cutOff(inside, { left, top, right, bottom }, 1)) continue;
          const line = found.at(-1);
          if (line && left >= line.right - 2 && Math.abs(top + bottom - line.top - line.bottom) < Math.min(height, line.bottom - line.top)) {
            line.text += (blank || (left - line.right > height / 4 ? ' ' : '')) + letters;
            [line.right, line.top, line.bottom] = [right, Math.min(line.top, top), Math.max(line.bottom, bottom)];
          } else {
            found.push({ left, top, right, bottom, text: letters });
          }
          blank = '';
        }
      }
      if (end < node.data.length) blank = ' ';
    }
    const lines = found.map(({ left, top, right, bottom, text }) => [left - box.left, top - box.top, right - left, bottom - top]
      .map((value) => Math.round(value * 10) / 10)
      .concat(text.replace(/[\\u00ad\\u200b\\u2060\\ufeff]/g, '').replace(/\\s+/g, ' ')))
      .filter((line) => line[4].trim() && line[4].length <= 1000);
    const ticks = el.localName !== 'a' && window.getComputedStyle(el, '::before').content.includes('`');
    return lines.length ? { lines, ...(ticks && { ticks }), ...(before !== null && { before }) } : {};
  };
  // Lines that end where the page says so, measured from the top of the box: all others
  // only end because the box is full. Without an answer, no lines may be joined.
  const forcedBreaks = (el, box, shownText) => {
    const breaks = [];
    if (!shownText.includes('\\n')) return { breaks };
    const add = (y) => breaks.push(Math.round((y - box.top) * 10) / 10);
    const inside = document.createTreeWalker(el, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    for (let count = 0; inside.nextNode(); count++) {
      if (count >= 5000 || breaks.length >= 1000) return {};
      const node = inside.currentNode;
      if (node.localName === 'br') {
        const area = node.getBoundingClientRect();
        if (area.height > 0) add((area.top + area.bottom) / 2);
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        const style = window.getComputedStyle(node);
        const area = node.getBoundingClientRect();
        if (/^(inline|contents|none)/.test(style.display) || style.float !== 'none' || area.height <= 0
            || /^(absolute|fixed)$/.test(style.position)
            || /(flex|grid)$/.test(window.getComputedStyle(node.parentElement || el).display)) continue;
        add(area.top);
        add(area.bottom);
      } else if (node.data.includes('\\n')
          && /^(pre|break)/.test(window.getComputedStyle(node.parentElement || el).whiteSpace)) {
        for (const found of node.data.matchAll(/\\n/g)) {
          range.setStart(node, found.index);
          range.setEnd(node, found.index + 1);
          const area = range.getBoundingClientRect();
          if (area.height > 0) add((area.top + area.bottom) / 2);
          if (breaks.length >= 1000) return {};
        }
      }
    }
    return { breaks };
  };
  // Where the browser hyphenates words itself, the words that have a hyphen of their own.
  const hyphenated = (style, shownText) => style.hyphens === 'auto' || shownText.includes('\\u00ad')
    ? { hyphenated: [...new Set(shownText.match(/[^\\s-]+(?:-[^\\s-]+)+/g))].slice(0, 200).map((word) => word.slice(0, 80)) } : {};
  // Syntax highlighters keep the language in a class of the code or of what surrounds it.
  const language = (el) => {
    for (const place of [el.querySelector('code'), el, el.parentElement, el.parentElement?.parentElement]) {
      const name = /(?:^| )(?:language|lang|highlight-source|mw-highlight-lang|highlight)-([a-z0-9+#]{1,20})(?= |$)/i
        .exec(place?.getAttribute('class') || '');
      if (name && !/^(default|none|text|plain|plaintext|notranslate)$/i.test(name[1])) return name[1].toLowerCase();
    }
    return '';
  };
  const vh = window.innerHeight || 2000;
  const vw = window.innerWidth || 1280;
  const scrollY = pane ? yOffset : window.scrollY;
  const scrollX = typeof window.scrollX === 'number' ? window.scrollX : 0;
  const results = [];
  const inPicture = (el, rect) => {
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
    if (!rect || rect.width <= 0 || rect.height <= 0) return false;
    if (rect.bottom <= 0 || rect.top >= vh || rect.right <= 0 || rect.left >= vw) return false;
    // A closed <details> keeps the places of what it holds, but doesn't draw it.
    if (!el.checkVisibility() || transparent(el) || cutOff(el, rect)) return false;
    if (!pane) return true;
    if (rect.right <= left || rect.left >= right) return false;
    if (pane.contains(el)) return rect.bottom > top && rect.top < bottom;
    return (yOffset === 0 && rect.top < top) || (atBottom && rect.bottom > bottom);
  };
  for (const [order, el] of nodes) {
    const style = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    if (!inPicture(el, rect)) continue;
    const tag = (el.tagName || '').toLowerCase();
    const grid = tag === 'pre' ? codeGrid(el, rect) : {};
    const href = tag === 'a' ? (el.getAttribute('href') || null) : null;
    const shownText = el.innerText || el.textContent || '';
    const text = shownText.replace(/\\s+/g, ' ').trim();
    const row = tag === 'td' || tag === 'th' ? el.closest('tr') : null;
    if (!text && !href && !row) continue;
    const cssX = Math.round((rect.left + scrollX) * 10) / 10;
    const cssY = Math.round((rect.top + scrollY) * 10) / 10;
    const cssW = Math.round(rect.width * 10) / 10;
    const cssH = Math.round(rect.height * 10) / 10;
    const srcX = Math.round(cssX * dpr * 10) / 10;
    const srcY = Math.round(cssY * dpr * 10) / 10;
    const srcW = Math.round(cssW * dpr * 10) / 10;
    const srcH = Math.round(cssH * dpr * 10) / 10;
    if (!blocks.has(el)) try {
      el.setAttribute('data-mdwb-css-y', String(cssY));
      el.setAttribute('data-mdwb-css-h', String(cssH));
      el.setAttribute('data-mdwb-src-y', String(srcY));
      el.setAttribute('data-mdwb-src-h', String(srcH));
    } catch (_e) {}
    const role = el.getAttribute('role');
    const source = role === 'heading' ? "[role='heading']" : tasks.has(el) ? 'li' : blocks.has(el) ? 'block'
      : el.matches(typed) ? 'code' : tag;
    let resolvedHref = null;
    if (href) {
      try {
        const targetUrl = new URL(href, document.baseURI).href;
        if (targetUrl.length <= 16384) resolvedHref = targetUrl;
      } catch (_e) {}
    }
    let marker = null;
    if (tasks.has(el)) {
      marker = tasks.get(el).checked ? '[x]' : '[ ]';
    } else if (tag === 'li' && style.display === 'list-item') {
      const own = window.getComputedStyle(el, '::marker').content;
      marker = own && own !== 'normal' ? 'none'
        : style.listStyleImage !== 'none' ? 'image'
        : /^decimal/.test(style.listStyleType) ? `${ordinal(el)}.` : style.listStyleType;
    }
    const before = shown.get(el);
    const repeated = Boolean(before) && before.text === text && before.y !== yOffset && staysOnScreen(el);
    if (!before && rect.top >= 0 && rect.bottom <= vh && rect.left >= 0 && rect.right <= vw) {
      shown.set(el, { text, y: yOffset });
    }
    results.push({
      tag,
      source,
      order,
      ...(marker && { marker }),
      ...(repeated && { repeated }),
      ...(tag === 'pre' && { ...grid, ...codeLines(el, rect, grid.letter_width), language: language(el) }),
      ...((source === 'code' || source === 'a' && href) && inlineLines(el, rect)),
      ...(/^(p|li|figcaption|caption|td|th|block)$/.test(source) && {
        ...forcedBreaks(el, rect, shownText), ...hyphenated(style, shownText),
      }),
      ...(row && { cell: [row.rowIndex, el.cellIndex, el.colSpan, el.rowSpan] }),
      text: text.slice(0, source === 'block' ? 80 : 2000),
      href,
      resolved_href: resolvedHref,
      document_url: document.URL,
      rel: tag === 'a' ? (el.getAttribute('rel') || '') : '',
      target: tag === 'a' ? (el.getAttribute('target') || null) : null,
      sweep_index: sweepIndex,
      viewport_y_offset: yOffset,
      css_box: { x: cssX, y: cssY, width: cssW, height: cssH },
      screenshot_box: { x: srcX, y: srcY, width: srcW, height: srcH },
    });
  }
  // Tesseract takes small pictures without any text for letters. Formulas are pictures of text.
  const isIcon = (el) => {
    if (el.localName === 'svg') {
      return !el.querySelector('text') && !el.closest('mjx-container, .MathJax, .katex, math');
    }
    if (el.localName === 'img') return !/\\\\|math|latex|formula/i.test(`${el.alt} ${el.className}`);
    if (el instanceof SVGElement || el.firstElementChild || el.localName === 'input') return false;
    const style = window.getComputedStyle(el);
    if (el.textContent.trim()) return /material (icons|symbols)/i.test(style.fontFamily);
    return /url\\(/.test(`${style.backgroundImage} ${style.maskImage}`) || ['::before', '::after'].some((name) => {
      const inner = window.getComputedStyle(el, name);
      return !/^(none|normal)$/.test(inner.content)
        && /url\\(|[\\ue000-\\uf8ff]/.test(`${inner.content} ${inner.backgroundImage} ${inner.maskImage}`);
    });
  };
  for (const el of elements) {
    const rect = el.getBoundingClientRect();
    if ([rect.width, rect.height].some((size) => size < 5 || size > 64)) continue;
    // A wide one is more likely a badge with words.
    if (rect.width > 2 * rect.height || !isIcon(el) || !inPicture(el, rect)) continue;
    // Text can lie over it. An invisible field over the arrow of a selection doesn't count.
    const seen = el.getRootNode().elementsFromPoint((rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2)
      .find((over) => !transparent(over));
    if (!seen || !(el.contains(seen) || seen.contains(el))) continue;
    const [x, y, width, height] = [rect.left + scrollX, rect.top + scrollY, rect.width, rect.height]
      .map((value) => Math.round(value * 10) / 10);
    results.push({
      tag: el.localName, source: 'icon',
      text: (el.getAttribute('alt') || el.getAttribute('aria-label') || '').slice(0, 80), href: null,
      sweep_index: sweepIndex, viewport_y_offset: yOffset, css_box: { x, y, width, height },
    });
  }
  return results;
}
        """,
        {
            "yOffset": y_offset,
            "sweepIndex": int(sweep_index),
            "dpr": float(dpr),
            "pane": pane.element if pane else None,
            "left": pane.left if pane else 0,
            "top": pane.top if pane else 0,
            "right": pane.right if pane else 0,
            "bottom": pane.bottom if pane else 0,
            "atBottom": at_bottom,
        },
    )
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, dict)]
    return []


@dataclass(slots=True)
class _Covered:
    """Text of the page that lies behind something that stays on screen."""

    above: float = 0.0  # the lowest edge of a line that a bar in the upper half hides
    below: float | None = None  # the highest edge of a line that a bar in the lower half hides
    behind: int = 0  # lines behind something too tall to scroll past


async def _uncover_viewport(
    page: Page,
    area: tuple[int, int, int, int],
    pane: _InnerScrollport | None,
    *,
    y_offset: float,
    first: bool,
    again: bool,
) -> _Covered:
    """Hide the bars that earlier screenshots showed whole, and find the text behind all others.

    Headers and cookie notices are in one screenshot. After that they would only hide the
    text they lie over. Nothing that takes half of the screen is hidden: what is behind a
    dialog can't be reached by scrolling, so it isn't revealed either.

    ``again`` means that the last screenshot was taken at the same place.
    """
    left, top, right, bottom = area
    raw = await page.evaluate(
        """
({ pane, left, top, right, bottom, yOffset, first, again }) => {
  const memory = Symbol.for('mdwb.bars');
  if (!window[memory]) {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(`
      [data-mdwb-shown], [data-mdwb-shown] * { transition: none !important }
      [data-mdwb-shown=""], [data-mdwb-shown=""] * { visibility: hidden !important }
      :root {}
    `);
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
    // What an element itself shows: its own text, without that of the elements in it, or a picture.
    const reads = (el) => {
      if (/^(script|style|noscript|template)$/.test(el.localName)) return '';
      if (/^(img|canvas|video)$/.test(el.localName)) return el.currentSrc || el.src || el.localName;
      let text = '';
      for (let node = el.firstChild; node; node = node.nextSibling) if (node.nodeType === Node.TEXT_NODE) text += node.data;
      return text.trim();
    };
    window[memory] = { sheet, hidden: [], shift: 0, reads, seen: [] };
  }
  const { sheet, hidden } = window[memory];
  // Look at the page with everything that was hidden before: a bar can have new text. It keeps
  // a mark meanwhile, since an element with a transition would still count as hidden now.
  const earlier = hidden.splice(0);
  for (const el of earlier) el.setAttribute('data-mdwb-shown', 'look');
  if (first) window[memory].shown = new WeakMap();
  const shown = window[memory].shown;
  const parentOf = (el) => el.parentElement || el.getRootNode().host || null;
  const within = (el, outer) => {
    while (el && el !== outer) el = parentOf(el);
    return Boolean(el);
  };
  const elements = [];
  const collect = (root, depth) => {
    for (const el of root.querySelectorAll('*')) {
      elements.push(el);
      if (el.shadowRoot && depth < 50) collect(el.shadowRoot, depth + 1);
    }
  };
  collect(pane || document, 0);
  const visible = (el) => el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
  const hasColor = (style) => style.backgroundImage !== 'none' || style.backdropFilter !== 'none'
    || !/^rgba\\(.*, 0\\)$|\\/ 0\\)$|^transparent$/.test(style.backgroundColor);
  const range = document.createRange();
  // Where an element draws something: often the bar itself is an empty box over the whole screen.
  const drawn = (el, found) => {
    if (found.length > 200) return found;
    const add = (area) => {
      // A closed menu waits beside or above the screen.
      if (area.width <= 0 || area.height <= 0 || area.right <= left || area.left >= right || area.bottom <= top) return;
      found.push({
        left: Math.max(left, area.left), top: Math.max(top, area.top),
        right: Math.min(right, area.right), bottom: Math.min(bottom, area.bottom),
        whole: area.left >= left - 1 && area.top >= top - 1 && area.right <= right + 1 && area.bottom <= bottom + 1,
      });
    };
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || parseFloat(style.opacity) === 0) return found;
    // A list that scrolls on its own shows only a part of its entries.
    if (/^(auto|scroll)$/.test(style.overflowY) && el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 1) {
      add(el.getBoundingClientRect());
      if (found.length) found.at(-1).whole = false;
      return found;
    }
    const filled = hasColor(style) || /^(img|svg|canvas|video|iframe|input|button|select|textarea)$/.test(el.localName)
      || ['::before', '::after'].some((name) => {
        const inner = window.getComputedStyle(el, name);
        return inner.content !== 'none' && inner.position === 'absolute' && hasColor(inner);
      });
    if (filled && style.visibility === 'visible') {
      add(el.getBoundingClientRect());
      return found;
    }
    for (const node of (el.shadowRoot || el).childNodes) {
      if (node.nodeType === Node.ELEMENT_NODE) drawn(node, found);
      else if (node.nodeType === Node.TEXT_NODE && node.data.trim() && style.visibility === 'visible') {
        range.selectNodeContents(node);
        for (const area of range.getClientRects()) add(area);
      }
    }
    return found;
  };
  const bars = [];
  const half = (bottom - top) / 2;
  const places = window[memory].places = new Map();
  const floating = new Set();
  const { reads } = window[memory];
  const view = window[memory].view = { from: top + yOffset, to: bottom + yOffset, shows: new Set(), canvas: false };
  for (const el of elements) {
    const { position, transform, translate, overflowY } = window.getComputedStyle(el);
    const content = reads(el);
    const area = content ? el.getBoundingClientRect() : null;
    if (area && area.bottom > top && area.top < bottom && visible(el)) {
      view.shows.add(content);
      view.canvas ||= el.localName === 'canvas' && area.width >= 100 && area.height >= 100;
    }
    // Where the page's text from here on is, for _keep_place. What slides in, or runs through a
    // small box, moves on its own.
    if (floating.has(el) || floating.has(parentOf(el)) || /^(fixed|absolute|sticky)$/.test(position)
        || (transform !== 'none' && new DOMMatrix(transform).m42) || /^\\S+ [^0]/.test(translate)) {
      floating.add(el);
    } else {
      if (overflowY !== 'visible' && el.clientHeight < half && el.scrollHeight > el.clientHeight + 1) {
        for (const child of el.children) floating.add(child);
      }
      if (area?.height > 0 && area.top >= top) places.set(el, { start: area.top + yOffset, end: area.bottom + yOffset });
    }
    if (!/^(fixed|sticky)$/.test(position) || !visible(el)) continue;
    const boxes = drawn(el, []);
    if (!boxes.some((box) => box.bottom > box.top)) continue;
    const place = el.getBoundingClientRect().top + yOffset;
    const words = [
      ...(el.innerText || '').split(/\\s+/),
      ...[el, ...el.querySelectorAll('a[href]')].map((link) => String(link.href || '')),
    ];
    const before = shown.get(el);
    // A sticky element that stands where it was is a part of the text.
    const stays = again || position === 'fixed' || (before && Math.abs(before.place - place) > 1);
    if (before && stays && boxes.every((box) => box.bottom - box.top < half)
        && words.every((word) => before.words.has(word))) {
      hidden.push(el);
      const root = el.getRootNode();
      if (!root.adoptedStyleSheets.includes(sheet)) root.adoptedStyleSheets = [...root.adoptedStyleSheets, sheet];
    } else {
      bars.push({ el, boxes, words, place });
    }
  }
  for (const el of earlier) if (!hidden.includes(el)) el.removeAttribute('data-mdwb-shown');
  for (const el of hidden) el.setAttribute('data-mdwb-shown', '');
  window[memory].visible = bars.filter(({ boxes }) => boxes.every((box) => box.whole));
  const result = { above: 0, below: null, behind: 0 };
  const covering = bars.filter(({ el }) => visible(el));
  if (!covering.length) return result;
  const outside = new Set(covering.map(({ el }) => el));
  const inBar = new Map();
  const partOfBar = (el) => {
    if (!el) return false;
    if (!inBar.has(el)) inBar.set(el, outside.has(el) || partOfBar(parentOf(el)));
    return inBar.get(el);
  };
  // Whether a bar is drawn over an element at a point: some lie behind the page's text.
  const over = (bar, el, x, y) => {
    const stack = document.elementsFromPoint(x, y);
    const place = stack.findIndex((other) => within(other, bar) || (other.shadowRoot && within(bar, other)));
    if (place < 0) {
      const style = window.getComputedStyle(bar);
      return style.pointerEvents === 'none' && !(parseInt(style.zIndex) < 0);
    }
    const own = stack.findIndex((other) => other === el || within(el, other));
    return own < 0 || place < own;
  };
  for (const el of elements) {
    if (partOfBar(el)) continue;
    const texts = [...el.childNodes].filter((node) => node.nodeType === Node.TEXT_NODE && node.data.trim());
    if (!texts.length) continue;
    const area = el.getBoundingClientRect();
    if (area.bottom <= top || area.top >= bottom || !visible(el)) continue;
    for (const node of texts) {
      range.selectNodeContents(node);
      for (const line of range.getClientRects()) {
        for (const { el: bar, boxes } of covering) for (const box of boxes) {
          const x = [Math.max(line.left, box.left), Math.min(line.right, box.right)];
          const y = [Math.max(line.top, box.top), Math.min(line.bottom, box.bottom)];
          if (x[1] - x[0] < 2 || y[1] - y[0] < 2 || !over(bar, el, (x[0] + x[1]) / 2, (y[0] + y[1]) / 2)) continue;
          if (box.bottom - box.top >= half) result.behind += 1;
          else if (box.top + box.bottom < top + bottom) result.above = Math.max(result.above, line.bottom);
          else result.below = Math.min(result.below ?? line.top, line.top);
        }
      }
    }
  }
  return result;
}
        """,
        {
            "pane": pane.element if pane else None,
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "yOffset": y_offset,
            "first": first,
            "again": again,
        },
    )
    return _Covered(**raw) if isinstance(raw, dict) else _Covered()


async def _remember_bars(page: Page) -> None:
    """The last screenshot is kept, so the bars it showed whole can be hidden from now on."""
    await page.evaluate("""() => {
      const memory = window[Symbol.for('mdwb.bars')];
      memory?.seen.push(memory.view);
      for (const { el, words, place } of memory?.visible ?? []) {
        const before = memory.shown.get(el);
        memory.shown.set(el, { place, words: new Set([...(before?.words ?? []), ...words]) });
      }
    }""")


async def _keep_place(page: Page, *, height: int, seam: float) -> int | None:
    """Move the page so that the text after the last screenshot is where it was.

    Many headers get smaller as soon as the page scrolls, and an ad that loads late pushes
    everything down. The text that isn't captured yet moves with them, which would tear or repeat
    rows at the ``seam``, the end of what the screenshots show so far. Returns the page's new
    height, or None if nothing moved or if text that isn't captured yet could be missing.
    """
    result = await page.evaluate(
        """
({ height, seam }) => {
  const memory = window[Symbol.for('mdwb.bars')];
  if (!memory?.places?.size) return null;
  const total = () => document.scrollingElement.scrollHeight;
  // How far the text just before and just after the seam moved, and whether all text and pictures
  // that follow are there: then only empty space can have made the page shorter.
  const moves = () => {
    const before = [], after = [];
    let whole = true;
    for (const [el, { start, end }] of memory.places) {
      const { top, width, height: size } = el.getBoundingClientRect();
      const gone = !el.isConnected || size <= 0;
      if (end > seam && (gone || end - start - size > 0.5)) whole = false;
      if (!gone) (start < seam ? before : after).push({ far: Math.abs(start - seam), move: top + window.scrollY - start, area: width * size });
    }
    // The larger text decides: beside an article that moves there can be a column that doesn't.
    const near = [before, after].map((list) => {
      const first = list.sort((a, b) => a.far - b.far).slice(0, 9).sort((a, b) => a.move - b.move);
      let half = first.reduce((sum, { area }) => sum + area, 0) / 2;
      return first.find(({ area }) => (half -= area) <= 0)?.move ?? null;
    });
    return [...near, whole];
  };
  const shift = (pixels) => {
    const { style } = memory.sheet.cssRules[2];
    memory.shift = pixels;
    style.cssText = pixels ? `margin-top: ${pixels}px !important; transition: none !important` : '';
  };
  const [before, after, whole] = moves();
  const move = after ?? before ?? 0;
  if (Math.abs(move) < 0.5) return whole && total() < height ? total() : null;
  // If the text before the seam stayed, something new appeared right there.
  if (move > 0 && (before === null || Math.abs(before - move) > 1)) return null;
  const earlier = memory.shift;
  shift(earlier - move);
  const rest = moves();
  if (Math.abs(rest[1] ?? rest[0] ?? 0) < 1 && (rest[2] || total() >= height - 1)) return total();
  shift(earlier);
  return null;
}
        """,
        {"height": height, "seam": seam},
    )
    return result if isinstance(result, int) else None


async def _show_bars(page: Page) -> None:
    """Take the marks of hidden bars out of the page before its markup is saved."""
    await page.evaluate("""() => {
      for (const el of window[Symbol.for('mdwb.bars')]?.hidden.splice(0) ?? []) el.removeAttribute('data-mdwb-shown');
    }""")


async def _forget_places(page: Page) -> None:
    """Undo _keep_place before a new attempt from the top."""
    await page.evaluate("""() => {
      const memory = window[Symbol.for('mdwb.bars')];
      if (!memory) return;
      memory.sheet.cssRules[2].style.cssText = '';
      memory.shift = 0;
      memory.places = null;
      memory.seen = [];
    }""")


async def _shown_later(
    page: Page, pane: _InnerScrollport | None, last: int
) -> tuple[set[int], set[int]] | None:
    """Which screenshots up to this one lack text or a picture that is in their place now.

    Second, those with a canvas: what a page draws there can't be compared. None if there is no
    record of what the screenshots show.
    """
    _, y_offset, _ = await _viewport_geometry(page, pane)
    raw = await page.evaluate(
        """
({ pane, last, yOffset }) => {
  const memory = window[Symbol.for('mdwb.bars')];
  if (!memory) return null;
  const { seen, reads } = memory;
  // A screenshot further down can have it, and what repeats on a page is no news.
  const known = new Set(seen.flatMap(({ shows }) => [...shows]));
  const earlier = seen.slice(0, last + 1);
  const later = new Set();
  const look = (root, depth) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot && depth < 50) look(el.shadowRoot, depth + 1);
      const content = reads(el);
      if (!content || known.has(content)) continue;
      const { top, width, height } = el.getBoundingClientRect();
      const middle = top + height / 2 + yOffset;
      const index = earlier.findIndex(({ from, to }) => from <= middle && middle < to);
      // Visitor counters add tiny pictures, and text for screen readers is in a box of one pixel.
      const least = /^(img|canvas|video)$/.test(el.localName) ? 32 : 4;
      if (index >= 0 && width >= least && height >= least
          && el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) later.add(index);
    }
  };
  look(pane || document, 0);
  return [[...later], earlier.flatMap(({ canvas }, index) => canvas ? [index] : [])];
}
        """,
        {"pane": pane.element if pane else None, "last": last, "yOffset": y_offset},
    )
    return (set(raw[0]), set(raw[1])) if isinstance(raw, list) else None


async def _in_large_frame(page: Page, request: Request) -> bool:
    """Whether a page within the page asked, one that fills a fifth of the screen or more.

    It can hold what the reader came for, and its text isn't compared. Ads are smaller.
    """
    try:
        frame = request.frame
        if frame == page.main_frame:
            return False
        while frame.parent_frame and frame.parent_frame != page.main_frame:
            frame = frame.parent_frame
        box = await (await frame.frame_element()).bounding_box()
    except PlaywrightError:  # a service worker asked, or the frame is gone
        return False
    screen = page.viewport_size
    return bool(
        box and screen and box["width"] * box["height"] * 5 >= screen["width"] * screen["height"]
    )


def _seam_hash(value: float) -> str:
    digest = hashlib.sha1(str(value).encode("utf-8")).hexdigest()
    return digest[:6]


def _collect_seam_markers(tiles: Sequence[TileSlice]) -> list[dict[str, object]]:
    markers: list[dict[str, object]] = []
    for tile in tiles:
        if tile.seam_top_hash:
            markers.append(
                {
                    "tile_index": tile.index,
                    "position": "top",
                    "hash": tile.seam_top_hash,
                }
            )
        if tile.seam_bottom_hash:
            markers.append(
                {
                    "tile_index": tile.index,
                    "position": "bottom",
                    "hash": tile.seam_bottom_hash,
                }
            )
    return markers


_CHANNEL_ALIASES = {
    "chrome-for-testing": "cft",
}


async def _launch_browser(
    playwright,
    channel: str,
    *,
    expected_build: str | None = None,
    transport: str = "cdp",
    executable: Path | None = None,
    fontconfig_file: Path | None = None,
    proxy_url: str | None = None,
) -> tuple[Browser, str, str]:
    actual_transport = resolve_browser_transport(transport)
    version = _playwright_version()
    parts = re.match(r"^(\d+)\.(\d+)", version)
    if parts is None or (int(parts[1]), int(parts[2])) < (1, 50):
        raise ValueError(f"Playwright >=1.50 is required; found {version}")
    preferences = [_normalize_channel(value) for value in channel.split(",") if value.strip()]
    allowed = {
        "cft",
        "chromium",
        "chrome",
        "chrome-beta",
        "chrome-dev",
        "chrome-canary",
        "msedge",
        "msedge-beta",
        "msedge-dev",
        "msedge-canary",
    }
    if not preferences or any(value not in allowed for value in preferences):
        raise ValueError("Unsupported browser channel or empty preference list")
    browser_env = _browser_launch_environment(fontconfig_file)

    launch_args = [
        "--headless=new",
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--window-size=1920,1080",
    ]
    if proxy_url:
        launch_args.extend(
            [
                "--disable-quic",
                # WebRTC would send UDP past the proxy. Chrome renamed this switch and
                # ignores the name it doesn't know; older pinned builds need the second.
                "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ]
        )
    proxy = {"server": proxy_url, "bypass": "<-loopback>"} if proxy_url else None

    failures = []
    for selected in preferences:
        browser: Browser | None = None
        try:
            if selected == "cft":
                build = (expected_build or "").removeprefix("chrome-")
                if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", build):
                    raise ValueError("CFT_VERSION must name an exact four-part Chrome build")
                path = executable or cft_executable_path(build)
                if not path.is_file():
                    raise ValueError(
                        f"Pinned CfT executable is missing: {path}. Install that build or set CFT_EXECUTABLE."
                    )
                browser = await playwright.chromium.launch(
                    executable_path=str(path),
                    headless=True,
                    args=launch_args,
                    env=browser_env,
                    proxy=proxy,
                )
                if browser.version != build:
                    observed = browser.version
                    raise ValueError(f"CfT pin mismatch: expected {build}, launched {observed}")
            else:
                browser = await playwright.chromium.launch(
                    channel=selected,
                    headless=True,
                    args=launch_args,
                    env=browser_env,
                    proxy=proxy,
                )
            probe = await browser.new_page()
            try:
                width = await probe.evaluate("""() => {
                    const context = document.createElement('canvas').getContext('2d');
                    context.font = '16px sans-serif';
                    return context.measureText('Capture text 7319').width;
                }""")
            finally:
                await _close(probe)
            if not isinstance(width, (int, float)) or width <= 0:
                raise ValueError(
                    "Browser fonts cannot render text; configure PLAYWRIGHT_FONTCONFIG_FILE"
                )
            LOGGER.info(
                "Launched browser build=%s channel=%s transport=%s",
                browser.version,
                selected,
                actual_transport,
            )
            return browser, selected, actual_transport
        except BaseException as exc:
            if browser is not None:
                await _close(browser)
            if not isinstance(exc, Exception):
                raise
            failures.append(f"{selected}: {exc}")
            LOGGER.warning("Browser candidate failed: %s", failures[-1])
    raise ValueError("Browser launch failed: " + "; ".join(failures))


async def _build_context(
    browser: Browser,
    config: CaptureConfig,
    *,
    profiles_root: Path | None = None,
) -> tuple[BrowserContext, Path | None]:
    raw_version = getattr(browser, "version", None)
    user_agent = build_user_agent_for_version(
        str(raw_version) if isinstance(raw_version, str) else None
    )

    options: dict[str, Any] = {
        "viewport": {"width": config.viewport_width, "height": config.viewport_height},
        "device_scale_factor": config.device_scale_factor,
        "color_scheme": config.color_scheme,
        "locale": "en-US",
        "user_agent": user_agent,
        "reduced_motion": "reduce" if config.reduced_motion else "no-preference",
    }
    storage_state_path: Path | None = None
    if config.profile_id and profiles_root is not None:
        snapshot = await asyncio.to_thread(bind_profile_snapshot, config, profiles_root)
        assert snapshot is not None
        storage_state_path = _profile_storage_state_path(
            profiles_root, config.profile_id, owner=snapshot.owner
        )
        state = snapshot.storage_state
        if state is not None:
            options["storage_state"] = state
    try:
        context = await browser.new_context(**options)
    except Exception:
        if config.profile_id:
            # Browser validation/restore exceptions can quote cookies or tokens.
            raise ProfileError(
                "unavailable", "Browser could not restore the selected profile"
            ) from None
        raise
    return context, storage_state_path


def bind_profile_snapshot(config: CaptureConfig, profiles_root: Path) -> ProfileSnapshot | None:
    """Bind authentication input once before calculating admission identity."""
    if not config.profile_id:
        return None
    owner = config.owner if config.owner is not None else current_owner()
    if config.profile_snapshot is None:
        config.profile_snapshot = read_profile(profiles_root, config.profile_id, owner=owner)
    elif (config.profile_snapshot.profile_id, config.profile_snapshot.owner) != (
        config.profile_id,
        owner,
    ):
        raise ProfileError("invalid_profile", "Profile snapshot does not belong to this capture")
    return config.profile_snapshot


async def _save_profile_context(
    context: BrowserContext, config: CaptureConfig, profiles_root: Path
) -> str:
    """Keep completed capture output even if refreshed state cannot be saved."""
    snapshot = config.profile_snapshot
    if snapshot is None:
        return "unavailable"
    cancelled = False
    try:
        async with asyncio.timeout(_STAGE_LIMIT_S / 4):
            state = await context.storage_state(indexed_db=True)
        # A cancelled to_thread call keeps writing. Drain it before releasing
        # the browser slot or completing cleanup, including repeated cancels.
        task = asyncio.create_task(
            asyncio.to_thread(publish_profile, profiles_root, snapshot, state)
        )
        while True:
            try:
                published = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if task.done():
                    task.result()
                    raise
        if cancelled:
            raise asyncio.CancelledError
        return "saved" if published else "conflict"
    except ProfileError as exc:
        if cancelled:
            raise asyncio.CancelledError from None
        LOGGER.warning("Profile state publication was refused: %s", exc.code)
        return exc.code
    except Exception:
        if cancelled:
            raise asyncio.CancelledError from None
        # Never let browser/IO error messages echo authentication contents.
        LOGGER.warning("Profile state publication was unavailable")
        return "unavailable"


async def _mask_automation(page: Page) -> None:
    """Comprehensive automation masking to evade bot detection."""
    await page.add_init_script(
        """
        // Mask webdriver property
        Object.defineProperty(navigator, 'webdriver', {
            get: () => undefined,
        });

        // Mask automation-controlled flag
        delete navigator.__proto__.webdriver;

        // Override plugins to show realistic values (not empty array)
        Object.defineProperty(navigator, 'plugins', {
            get: () => [
                { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: 'Portable Document Format' },
                { name: 'Native Client', filename: 'internal-nacl-plugin', description: 'Native Client Executable' }
            ]
        });

        // Override languages to look more realistic
        Object.defineProperty(navigator, 'languages', {
            get: () => ['en-US', 'en']
        });

        // Add realistic chrome runtime
        if (!window.chrome) {
            window.chrome = {
                runtime: {},
                loadTimes: function() {},
                csi: function() {},
                app: {}
            };
        }

        // Mask permissions API that exposes automation
        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications' ?
                Promise.resolve({ state: Notification.permission }) :
                originalQuery(parameters)
        );

        // Override connection type which can leak headless status
        Object.defineProperty(navigator, 'connection', {
            get: () => ({
                effectiveType: '4g',
                rtt: 50,
                downlink: 10,
                saveData: false
            })
        });

        // Add realistic hardware concurrency
        Object.defineProperty(navigator, 'hardwareConcurrency', {
            get: () => 8
        });

        // Mask device memory which can leak
        Object.defineProperty(navigator, 'deviceMemory', {
            get: () => 8
        });
        """
    )


async def _scroll_height(page: Page, pane: _InnerScrollport | None = None) -> int:
    if pane:
        return int((await pane.geometry())["scroll_height"])
    return await page.evaluate("document.scrollingElement.scrollHeight")


def _playwright_version() -> str:
    try:
        return metadata.version("playwright")
    except metadata.PackageNotFoundError:  # pragma: no cover - dev fallback
        return "unknown"


def _validate_playwright_version(version_str: str | None = None) -> str:
    """Validate that Playwright is >= 1.50 as required by screenshot animation freeze."""
    ver = (version_str if version_str is not None else _playwright_version()).strip()
    if not ver or ver == "unknown":
        return ver or "unknown"
    parts = re.findall(r"\d+", ver)
    if len(parts) >= 2:
        major, minor = int(parts[0]), int(parts[1])
        if (major, minor) < (1, 50):
            raise RuntimeError(
                f"Playwright >= 1.50 is required for deterministic screenshot animation freeze; found {ver!r}"
            )
    return ver


def _normalize_channel(channel: str) -> str:
    if not channel:
        return "chromium"
    lowered = channel.strip().lower()
    return _CHANNEL_ALIASES.get(lowered, lowered)


def _profile_storage_state_path(base: Path, profile_id: str, *, owner: str | None = None) -> Path:
    return profile_state_path(base, profile_id, owner=owner)


def _safe_ratio(numerator: int, denominator: int) -> float:
    if denominator == 0:
        return 0.0
    return round(numerator / denominator, 4)
