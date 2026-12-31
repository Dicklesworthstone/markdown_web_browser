#!/usr/bin/env python3
"""Local native browser/capture smoke; excludes hosted OCR and CfT qualification."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import asdict, replace
from importlib import metadata
from pathlib import Path

import pyvips
import pytest
from playwright.async_api import async_playwright

import app.capture as capture_module
from app.capture import (
    BrowserPinMismatchError,
    CaptureConfig,
    CaptureManifest,
    CaptureResult,
    ScrollPolicy,
    SweepStats,
    UnsupportedTransportError,
    _validate_playwright_version,
    build_user_agent_for_version,
    capture_tiles,
    format_cft_version,
    hydrate_capture_source,
    resolve_browser_transport,
    serialize_capture_source,
    verify_browser_build,
)
from app.capture_warnings import CaptureWarningEntry
from app.tiler import TileSlice, _slice_sync


COLORS = ((230, 20, 30), (20, 210, 40), (20, 80, 220))


@pytest.fixture
def saved_capture_source() -> CaptureResult:
    screenshot = (pyvips.Image.black(320, 490, bands=3) + [20, 80, 220]).cast("uchar")
    tiles = _slice_sync(screenshot.pngsave_buffer(), 24, 0, 17, 160, 2)
    manifest = CaptureManifest(
        url="https://example.com/article#part",
        cft_label="controlled-fixture",
        cft_version="chrome-130.0.6723.69",
        playwright_channel="chromium",
        playwright_version=metadata.version("playwright"),
        browser_transport="cdp",
        screenshot_style_hash="style",
        viewport_width=160,
        viewport_height=245,
        device_scale_factor=2,
        long_side_px=160,
        capture_ms=10,
        tiles_total=len(tiles),
        scroll_policy=ScrollPolicy(0, 10, 24, 221),
        sweep_stats=SweepStats(1, 300, 0, 0, 1, 1.0),
        user_agent="controlled-fixture",
        shrink_retry_limit=2,
        blocklist_version="test",
        blocklist_hits={},
        warnings=[CaptureWarningEntry("test", "captured warning", 1, 1)],
        overlap_match_ratio=1.0,
        validation_failures=[],
        profile_id=None,
    )
    return CaptureResult(
        tiles=tiles,
        manifest=manifest,
        abandoned_tiles=[replace(tiles[0], index=12)],
        dom_snapshot=b"<!doctype html><a href='/tail'>Captured DOM</a>",
        dom_overlay=[{"href": "/tail", "x": 12.5, "y": 24, "text": "Captured DOM"}],
        document_url="https://example.com/final/article#part",
    )


def test_capture_source_round_trip_retains_pixels_geometry_and_typed_metadata(
    saved_capture_source,
):
    metadata, artifacts = serialize_capture_source(saved_capture_source)
    recovered = hydrate_capture_source(json.loads(json.dumps(metadata)), artifacts)
    assert asdict(recovered) == asdict(saved_capture_source)
    assert isinstance(recovered.manifest.scroll_policy, ScrollPolicy)
    assert isinstance(recovered.manifest.sweep_stats, SweepStats)
    assert isinstance(recovered.manifest.warnings[0], CaptureWarningEntry)
    for before, after in zip(saved_capture_source.tiles, recovered.tiles, strict=True):
        assert after.tile_to_source_px(37, 61) == before.tile_to_source_px(37, 61)
        assert pyvips.Image.new_from_buffer(after.png_bytes, "").getpoint(4, 4) == [20, 80, 220]
    saved_capture_source.manifest.warnings[0].message = "changed during OCR"
    saved_capture_source.dom_overlay[0]["text"] = "changed during OCR"
    assert recovered.manifest.warnings[0].message == "captured warning"
    assert metadata["dom_overlay"][0]["text"] == "Captured DOM"


@pytest.mark.parametrize(
    "field,value",
    [
        ("scale_x", 0),
        ("device_scale_factor", -1),
        ("source_crop_width", 0),
        ("source_crop_x", 320),
        ("width", True),
        ("height", "160"),
        ("source_rect", [0, 0, float("inf"), 10]),
        ("top_overlap_px", 1000),
        ("index", 2),
        ("sha256", "0" * 64),
        ("png_path", "../../outside.png"),
    ],
)
def test_capture_source_rejects_invalid_persisted_geometry(saved_capture_source, field, value):
    metadata, artifacts = serialize_capture_source(saved_capture_source)
    metadata["tiles"][0][field] = value
    with pytest.raises(ValueError):
        hydrate_capture_source(metadata, artifacts)


def test_capture_source_rejects_invalid_artifacts_and_nested_metadata(saved_capture_source):
    metadata, artifacts = serialize_capture_source(saved_capture_source)
    first_path = metadata["tiles"][0]["png_path"]
    with pytest.raises(ValueError, match="checksum"):
        hydrate_capture_source(
            metadata, {**artifacts, first_path: artifacts[first_path] + b"changed"}
        )
    with pytest.raises(ValueError, match="PNG"):
        hydrate_capture_source(
            metadata, {key: value for key, value in artifacts.items() if key != first_path}
        )
    with pytest.raises(ValueError, match="unexpected"):
        hydrate_capture_source(metadata, {**artifacts, "unreferenced": b"unexpected"})
    metadata["manifest"]["warnings"][0]["count"] = "1"
    with pytest.raises(ValueError):
        hydrate_capture_source(metadata, artifacts)


async def test_small_final_scroll_after_multitile_viewport(
    monkeypatch: pytest.MonkeyPatch, capture_fixture_url, operator_network_settings
) -> None:
    """Only the 32 CSS-pixel seam and eight new rows belong to the last OCR tile."""
    fixture = b"""<!doctype html><style>*{margin:0}
    .body{height:208px;background:red}.seam{height:32px;background:green}
    .new{height:8px;background:blue}</style>
    <div class="body"></div><div class="seam"></div><div class="new"></div>"""
    settings = replace(
        operator_network_settings,
        browser=replace(
            operator_network_settings.browser,
            playwright_channel="chromium",
            viewport_overlap_px=32,
            tile_overlap_px=16,
            scroll_settle_ms=0,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: settings)
    result = await capture_tiles(
        CaptureConfig(
            url=capture_fixture_url(fixture),
            viewport_width=160,
            viewport_height=240,
            device_scale_factor=2,
            long_side_px=160,
        )
    )
    first, middle, last = result.tiles
    assert [t.viewport_y_offset for t in result.tiles] == [0, 0, 8]
    assert [t.source_y_offset for t in result.tiles] == [0, 144, 208]
    assert (first.height, middle.height, last.height) == (160, 96, 40)
    assert last.source_crop_box == (0, 400, 320, 80)
    assert middle.bottom_overlap_px == last.top_overlap_px == 32
    image = pyvips.Image.new_from_buffer(last.png_bytes, "")
    assert image.getpoint(20, 16)[:3] == [0, 128, 0]
    assert image.getpoint(20, 36)[:3] == [0, 0, 255]


def _assert_tile_coverage(tiles: list[TileSlice], scroll_height: int) -> None:
    assert tiles, "Capture tiles missing"
    assert tiles[0].source_y_offset == 0, "Capture must include the page top"
    previous_end = 0.0
    for index, tile in enumerate(tiles):
        assert tile.index == index
        assert tile.source_y_offset <= previous_end, "Capture left an uncaptured gap"
        assert tile.sha256 == hashlib.sha256(tile.png_bytes).hexdigest(), "Tile checksum mismatch"
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert image.width == 320
        assert image.height == min(240, scroll_height - tile.source_y_offset)
        assert (tile.width, tile.height) == (image.width, image.height)
        assert tile.scale == 1.0
        expected = COLORS[(int(tile.source_y_offset) + 20) // 240]
        assert tuple(image.getpoint(10, 20)[:3]) == expected, "Known tile pixels absent"
        previous_end = tile.source_y_offset + tile.height
    assert previous_end == scroll_height, "Capture must include the page bottom"


@pytest.mark.asyncio
async def test_basic_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capture_fixture_url, operator_network_settings
) -> None:
    """The native capture pipeline returns complete known content and metadata."""
    fixture = tmp_path / "capture.html"
    fixture.write_text(
        """<!doctype html><html><head><title>Capture smoke fixture</title><style>
        body { margin: 0; } section { height: 240px; }
        #top { background: rgb(230, 20, 30); }
        #middle { background: rgb(20, 210, 40); }
        #bottom { background: rgb(20, 80, 220); }
        </style></head><body><section id="top">Top capture section</section>
        <section id="middle">Middle capture section</section>
        <section id="bottom">Bottom capture section</section></body></html>""",
        encoding="utf-8",
    )
    settings = operator_network_settings
    capture_settings = replace(
        settings,
        browser=replace(
            settings.browser,
            playwright_channel="chromium",
            viewport_overlap_px=60,
            tile_overlap_px=40,
            scroll_settle_ms=0,
            max_viewport_sweeps=12,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: capture_settings)
    stages: list[str] = []

    def record_stage(stage: str, done: int | None, total: int | None) -> None:
        stages.append(stage)

    config = CaptureConfig(
        url=capture_fixture_url(fixture.read_bytes()),
        viewport_width=320,
        viewport_height=240,
        device_scale_factor=1,
        long_side_px=320,
        stage_callback=record_stage,
    )
    result = await capture_tiles(config)

    _assert_tile_coverage(result.tiles, scroll_height=720)
    assert [tile.source_y_offset for tile in result.tiles] == [0, 180, 360, 540]
    assert result.tiles[-1].source_crop_y == 60
    assert result.manifest.tiles_total == len(result.tiles)
    assert result.manifest.viewport_width == 320
    assert result.manifest.viewport_height == 240
    assert result.manifest.device_scale_factor == 1
    assert result.manifest.url == config.url
    assert result.manifest.network_policy["mode"] == "public-plus-server-grants"
    connections = result.manifest.network_policy["connections_opened"]
    assert isinstance(connections, int) and connections >= 1
    assert result.manifest.user_agent
    observed_build = result.manifest.cft_version.removeprefix("chrome-")
    assert observed_build in result.manifest.user_agent
    if sys.platform == "linux":
        assert "Linux" in result.manifest.user_agent
        assert "Windows NT" not in result.manifest.user_agent
    assert result.manifest.capture_ms > 0
    assert result.manifest.playwright_version == metadata.version("playwright")
    assert result.manifest.playwright_channel == "chromium"
    assert result.manifest.cft_label and result.manifest.cft_version
    assert (
        result.manifest.configured_screenshot_style_hash
        == capture_settings.browser.screenshot_style_hash
    )
    assert len(result.manifest.screenshot_style_hash) == 64
    assert result.manifest.browser_transport == capture_settings.browser.browser_transport
    assert result.manifest.sweep_stats.sweep_count == 4
    assert result.manifest.sweep_stats.total_scroll_height == 720
    assert result.manifest.validation_failures == []
    assert stages[0] == "BROWSER_STARTING"
    assert stages.count("CAPTURING") == 4
    assert stages.count("TILING") == 4
    assert stages.count("SCROLLING") == 3
    checklist = result.manifest.metadata_checklist()
    assert checklist["cft_label"] == result.manifest.cft_label
    assert checklist["cft_version"] == result.manifest.cft_version
    assert checklist["browser_transport"] == result.manifest.browser_transport
    assert checklist["playwright_version"] == result.manifest.playwright_version
    assert checklist["screenshot_style_hash"] == result.manifest.screenshot_style_hash
    assert checklist["ocr_model"] == result.manifest.ocr_model
    assert isinstance(checklist["viewport_sweep_retries_triggered"], bool)
    assert result.dom_snapshot is not None
    for content in (b"Top capture section", b"Middle capture section", b"Bottom capture section"):
        assert content in result.dom_snapshot

    with pytest.raises(AssertionError, match="page bottom"):
        _assert_tile_coverage(result.tiles[:-1], scroll_height=720)
    corrupt_tile = replace(result.tiles[0], png_bytes=b"invalid PNG bytes")
    with pytest.raises(AssertionError, match="Tile checksum mismatch"):
        _assert_tile_coverage([corrupt_tile, *result.tiles[1:]], scroll_height=720)


@pytest.mark.asyncio
async def test_playwright_installed() -> None:
    """Launch the actual native channel and observe its reported browser build."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True)
        try:
            version_parts = browser.version.split(".")
            assert len(version_parts) == 4 and all(part.isdigit() for part in version_parts)
            assert int(version_parts[0]) > 0
            playwright_version = metadata.version("playwright")
            assert tuple(int(part) for part in playwright_version.split(".")[:2]) >= (1, 50)
            print(f"Native Chromium={browser.version}; Playwright={playwright_version}")
            context = await browser.new_context(viewport={"width": 320, "height": 240})
            page = await context.new_page()
            await page.set_content("<h1>Native browser is running</h1>")
            assert await page.locator("h1").inner_text() == "Native browser is running"
        finally:
            await browser.close()


def test_resolve_browser_transport_validates_and_rejects_unexercised_bidi() -> None:
    """Transport resolution must report exercised CDP and reject strict BiDi spoofing."""
    assert resolve_browser_transport("cdp") == "cdp"
    assert resolve_browser_transport("CDP") == "cdp"
    assert resolve_browser_transport("bidi,cdp") == "cdp"

    with pytest.raises(UnsupportedTransportError, match="BiDi is unsupported"):
        resolve_browser_transport("bidi")

    with pytest.raises(UnsupportedTransportError, match="Browser transport must be cdp"):
        resolve_browser_transport("websocket-magic")


def test_verify_browser_build_enforces_pin_mismatch() -> None:
    """When enforce_pin is enabled, version mismatches raise BrowserPinMismatchError."""
    observed = verify_browser_build(
        observed_version="155.0.8059.79",
        configured_version="chrome-130.0.6723.69",
        enforce_pin=False,
    )
    assert observed == "chrome-155.0.8059.79"

    matched = verify_browser_build(
        observed_version="155.0.8059.79",
        configured_version="chrome-155.0.8059.79",
        enforce_pin=True,
    )
    assert matched == "chrome-155.0.8059.79"

    with pytest.raises(BrowserPinMismatchError, match="Browser build mismatch"):
        verify_browser_build(
            observed_version="155.0.8059.79",
            configured_version="chrome-130.0.6723.69",
            enforce_pin=True,
        )


def test_playwright_version_gate_and_user_agent_builder() -> None:
    """Playwright version gate requires >= 1.50 and UA reflects the launched browser."""
    assert _validate_playwright_version("1.57.0") == "1.57.0"
    with pytest.raises(RuntimeError, match=">= 1.50"):
        _validate_playwright_version("1.49.0")

    ua = build_user_agent_for_version("chrome-155.0.8059.79")
    assert "Chrome/155.0.8059.79" in ua
    assert "130.0.0.0" not in ua
    if sys.platform == "linux":
        assert "Linux" in ua
        assert "Windows NT" not in ua
    assert format_cft_version("155.0.8059.79") == "chrome-155.0.8059.79"


@pytest.mark.asyncio
async def test_capture_fails_fast_on_pinned_version_or_missing_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Honest CFT launch fails before navigation when the pinned executable is absent."""
    base_settings = capture_module.get_settings()
    missing = Path("/nonexistent/cft/chrome-linux64/chrome")
    pinned_browser = replace(
        base_settings.browser,
        playwright_channel="cft",
        cft_version="chrome-99.0.1234.56",
        cft_executable=missing,
        executable_path=missing,
        browser_transport="cdp",
    )
    monkeypatch.setattr(
        capture_module,
        "get_settings",
        lambda: replace(base_settings, browser=pinned_browser),
    )

    with pytest.raises(ValueError, match="Pinned CfT executable is missing"):
        await capture_tiles(
            CaptureConfig(
                url="https://example.com",
                viewport_width=800,
                viewport_height=600,
                device_scale_factor=1,
            )
        )


def test_resolve_browser_tmpdir_handles_short_long_multibyte_and_fallbacks(tmp_path: Path) -> None:
    """Long POSIX TMPDIR values are replaced with a short writable dir to avoid Chromium SIGTRAP."""
    short_dir = "/tmp/mdwb-short"
    assert capture_module._resolve_browser_tmpdir(None, platform="linux") is None
    assert capture_module._resolve_browser_tmpdir("", platform="linux") is None
    assert capture_module._resolve_browser_tmpdir(short_dir, platform="linux") is None
    # Standard macOS /var/folders/xx/<30 chars>/T/ is 49 chars (48 without trailing slash) -> preserved
    macos_default = "/var/folders/aa/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/T/"
    assert capture_module._resolve_browser_tmpdir(macos_default, platform="darwin") is None
    # Exact boundary (52 bytes) stays untouched; 53 bytes and ACFS-style ~73-byte path are shortened
    exact_limit = f"/{'a' * (capture_module._MAX_BROWSER_TMPDIR_BYTES - 1)}"
    assert capture_module._resolve_browser_tmpdir(exact_limit, platform="linux") is None
    over_limit = f"/{'a' * capture_module._MAX_BROWSER_TMPDIR_BYTES}"
    acfs_like = f"/home/user/.cache/acfs/installer-tmp/mdwb.{'0' * 32}"
    assert capture_module._resolve_browser_tmpdir(over_limit, platform="linux") == "/tmp"
    assert capture_module._resolve_browser_tmpdir(acfs_like, platform="linux") == "/tmp"
    assert capture_module._resolve_browser_tmpdir(f"{acfs_like}///", platform="darwin") == "/tmp"
    # Multibyte UTF-8 characters are counted by filesystem byte length, not code-point count
    multibyte_over = f"/tmp/{'é' * 25}"  # 5 + 50 = 55 UTF-8 bytes > 52
    assert capture_module._resolve_browser_tmpdir(multibyte_over, platform="linux") == "/tmp"
    # Windows does not use POSIX sun_path Unix sockets
    assert capture_module._resolve_browser_tmpdir(acfs_like, platform="win32") is None
    # Fallback selection skips missing candidates and fails open if none are writable
    short_fallback = "/var/tmp"
    assert (
        capture_module._resolve_browser_tmpdir(
            acfs_like,
            platform="linux",
            candidates=("/nonexistent-mdwb-tmp", short_fallback),
        )
        == short_fallback
    )
    assert (
        capture_module._resolve_browser_tmpdir(
            acfs_like,
            platform="linux",
            candidates=(str(tmp_path / "missing-a"), str(tmp_path / "missing-b")),
        )
        is None
    )


def test_browser_launch_environment_overrides_long_tmpdir_and_preserves_fontconfig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_browser_launch_environment shortens long TMPDIR while preserving fontconfig and env vars."""
    long_tmpdir = f"/home/user/.cache/acfs/installer-tmp/mdwb.{'f' * 32}"
    monkeypatch.setenv("TMPDIR", long_tmpdir)
    monkeypatch.setenv("MDWB_TEST_KEEP_ENV", "preserved-value")

    if sys.platform == "linux":
        fontconfig = tmp_path / "fonts.conf"
        fontconfig.write_text("<fontconfig><dir>/usr/share/fonts</dir></fontconfig>")
        env = capture_module._browser_launch_environment(fontconfig)
        assert env is not None
        assert env["TMPDIR"] == "/tmp"
        assert env["FONTCONFIG_FILE"] == str(fontconfig.resolve())
        assert env["MDWB_TEST_KEEP_ENV"] == "preserved-value"
    else:
        env = capture_module._browser_launch_environment(None)
        assert env is not None
        assert env["TMPDIR"] == "/tmp"
        assert env["MDWB_TEST_KEEP_ENV"] == "preserved-value"

    monkeypatch.setenv("TMPDIR", "/tmp")
    if sys.platform != "linux":
        assert capture_module._browser_launch_environment(None) is None
