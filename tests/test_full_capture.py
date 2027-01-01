#!/usr/bin/env python3
"""Exercise real browser capture and PNG tiling against local, known content."""

import asyncio
import hashlib
import time
from dataclasses import replace
from importlib import metadata
from pathlib import Path

import psutil
import pyvips
import pytest

import app.capture as capture_module
from app import cft_executable_path
from app.capture import CaptureConfig, capture_tiles
from app.settings import get_settings


@pytest.mark.asyncio
@pytest.mark.parametrize("target_channel", ["chromium", "cft"])
async def test_full_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_channel: str,
    capture_fixture_url,
    operator_network_settings,
) -> None:
    """A local page must produce real, decodable tiles and capture metadata."""
    page = tmp_path / "capture.html"
    page.write_text(
        """<!doctype html><html><head><style>
        body { margin: 0; font: 20px sans-serif; }
        section { height: 600px; }
        .top { background: rgb(20, 80, 220); }
        .bottom { background: rgb(230, 20, 30); animation: pulse 0.1s linear infinite; }
        @keyframes pulse {
            from { background: rgb(230, 20, 30); }
            to { background: rgb(20, 230, 30); }
        }
        </style></head><body>
        <section class="top"><h1>Local capture heading</h1>
        <a href="https://example.com/guide">Guide</a></section>
        <section class="bottom"><h2>Local capture final section</h2></section>
        </body></html>""",
        encoding="utf-8",
    )
    base_settings = operator_network_settings
    capture_settings = replace(
        base_settings,
        browser=replace(
            base_settings.browser,
            playwright_channel=target_channel,
            scroll_settle_ms=0,
            max_viewport_sweeps=8,
            viewport_overlap_px=80,
            tile_overlap_px=64,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: capture_settings)
    config = CaptureConfig(
        url=capture_fixture_url(page.read_bytes()),
        viewport_width=512,
        viewport_height=600,
        device_scale_factor=1,
        color_scheme="light",
        long_side_px=512,
    )
    result = await capture_tiles(config)

    assert result.tiles
    assert result.manifest.tiles_total == len(result.tiles)
    connections = result.manifest.network_policy["connections_opened"]
    assert isinstance(connections, int) and connections >= 1
    assert result.manifest.url == config.url
    assert result.manifest.user_agent
    assert result.manifest.playwright_version == metadata.version("playwright")
    assert result.manifest.cft_label
    assert result.manifest.cft_version
    assert (
        result.manifest.configured_screenshot_style_hash
        == capture_settings.browser.screenshot_style_hash
    )
    assert len(result.manifest.screenshot_style_hash) == 64
    assert result.manifest.browser_transport == "cdp"
    assert result.manifest.requested_browser_transport == capture_settings.browser.browser_transport
    assert result.manifest.capture_ms > 0
    assert result.manifest.playwright_channel == target_channel
    assert result.manifest.cft_pin_verified is (target_channel == "cft")
    observed_build = result.manifest.cft_version.removeprefix("chrome-")
    assert f"Chrome/{observed_build}" in result.manifest.user_agent
    if target_channel == "cft":
        assert result.manifest.cft_version == capture_settings.browser.cft_version
    assert result.manifest.viewport_width == config.viewport_width
    assert result.manifest.viewport_height == config.viewport_height
    assert result.manifest.device_scale_factor == config.device_scale_factor
    assert result.manifest.sweep_stats.sweep_count >= 2
    assert result.manifest.sweep_stats.total_scroll_height >= 1200
    assert result.manifest.validation_failures == []
    assert result.dom_snapshot is not None
    assert b"Local capture heading" in result.dom_snapshot
    assert b"Local capture final section" in result.dom_snapshot
    assert result.tiles[0].source_y_offset == 0
    first_image = pyvips.Image.new_from_buffer(result.tiles[0].png_bytes, "").copy_memory()
    assert first_image.min() == 0, "The known black heading/link glyphs must actually paint"
    assert config.long_side_px is not None
    for index, tile in enumerate(result.tiles):
        assert tile.index == index
        assert tile.sha256 == hashlib.sha256(tile.png_bytes).hexdigest()
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert image.width == tile.width
        assert image.height == tile.height
        assert max(image.width, image.height) <= config.long_side_px

    last_image = pyvips.Image.new_from_buffer(result.tiles[-1].png_bytes, "")
    red, green, blue = last_image.getpoint(last_image.width // 2, last_image.height - 5)[:3]
    assert red > 200 and green < 70 and blue < 70, "The last tile must include the page bottom"

    repeated = await capture_tiles(config)
    assert repeated.manifest.sweep_stats == result.manifest.sweep_stats
    assert [tile.png_bytes for tile in repeated.tiles] == [
        tile.png_bytes for tile in result.tiles
    ], "Repeated captures must freeze the infinite color animation to identical pixels"


@pytest.mark.parametrize(
    ("script", "words"),
    [
        ("while (true) {}", "while the page was loading"),
        ("addEventListener('scroll', () => { while (true) {} })", "while the page was scrolled"),
        ("setTimeout(() => { while (true) alert('Hello') }, 0)", ""),
    ],
)
async def test_a_page_that_blocks_the_browser_ends_the_capture(
    monkeypatch,
    capture_fixture_url,
    operator_network_settings,
    caplog,
    script,
    words,
):
    monkeypatch.setattr(capture_module, "get_settings", lambda: operator_network_settings)
    monkeypatch.setattr(capture_module, "_STAGE_LIMIT_S", 5)
    url = capture_fixture_url(
        f"<!doctype html><p style='height: 3000px'>Text</p><script>{script}</script>".encode()
    )
    before = set(psutil.Process().children(recursive=True))
    with pytest.raises(
        capture_module.CaptureStalledError, match=f"stopped responding {words}.*after 5 seconds"
    ):
        await asyncio.wait_for(capture_tiles(CaptureConfig(url=url, viewport_height=600)), 60)
    assert set(psutil.Process().children(recursive=True)) <= before
    assert "_perform_viewport_sweeps" in caplog.text  # where it hung


@pytest.mark.parametrize(
    "script",
    [
        "setInterval(() => { const end = performance.now() + 300; while (performance.now() < end) {} }, 400)",
        "requestAnimationFrame = () => 0",
    ],
)
async def test_a_slow_page_that_goes_on_is_captured(
    monkeypatch,
    capture_fixture_url,
    operator_network_settings,
    script,
):
    monkeypatch.setattr(capture_module, "get_settings", lambda: operator_network_settings)
    monkeypatch.setattr(capture_module, "_STAGE_LIMIT_S", 5)
    url = capture_fixture_url(
        f"<!doctype html><p style='height: 2600px'>Text</p><script>{script}</script>".encode()
    )
    began = time.monotonic()
    result = await asyncio.wait_for(capture_tiles(CaptureConfig(url=url, viewport_height=600)), 60)
    assert time.monotonic() - began > 5  # more than one stage may take
    assert result.manifest.sweep_stats.total_scroll_height > 2600
    assert not result.manifest.sweep_stats.truncated_by_max_steps


async def test_pinned_browser_exercises_real_cdp_and_refuses_mismatch():
    from playwright.async_api import async_playwright

    settings = get_settings()
    build = settings.browser.cft_version.removeprefix("chrome-")
    executable = settings.browser.cft_executable or cft_executable_path(build)
    async with async_playwright() as playwright:
        browser, channel, transport = await capture_module._launch_browser(
            playwright,
            "cft",
            expected_build=settings.browser.cft_version,
            transport="bidi,cdp",
            executable=executable,
        )
        try:
            context = await browser.new_context()
            page = await context.new_page()
            session = await context.new_cdp_session(page)
            observed = await session.send("Browser.getVersion")
            assert channel == "cft" and transport == "cdp"
            assert browser.version == build
            assert observed["product"].endswith(build)
            await context.close()
        finally:
            await browser.close()
        with pytest.raises(ValueError, match="CfT pin mismatch"):
            await capture_module._launch_browser(
                playwright, "cft", expected_build="0.0.0.0", executable=executable
            )
        with pytest.raises(ValueError, match="BiDi is unsupported"):
            await capture_module._launch_browser(
                playwright, "cft", expected_build=settings.browser.cft_version, transport="bidi"
            )
        with pytest.raises(ValueError, match="Unsupported browser channel"):
            await capture_module._launch_browser(
                playwright, "invented,cft", expected_build=settings.browser.cft_version
            )


def test_effective_style_hash_binds_actual_css_and_masks(tmp_path):
    settings = get_settings()
    config = CaptureConfig(url="https://example.com")
    first = capture_module.effective_screenshot_hash(config, settings.browser)
    masked = replace(settings.browser, screenshot_mask_selectors=("#volatile",))
    assert capture_module.effective_screenshot_hash(config, masked) != first
    blocklist = tmp_path / "blocklist.json"
    blocklist.write_text('{"global":[".volatile"]}', encoding="utf-8")
    custom_css = replace(settings.browser, blocklist_path=blocklist)
    assert capture_module.effective_screenshot_hash(config, custom_css) != first


async def test_pinned_browser_refuses_font_configuration_without_glyphs(tmp_path):
    from playwright.async_api import async_playwright

    fontconfig = tmp_path / "fonts.conf"
    fontconfig.write_text(
        '<?xml version="1.0"?><fontconfig>'
        f"<dir>{tmp_path / 'no-fonts'}</dir><cachedir>{tmp_path / 'cache'}</cachedir>"
        "</fontconfig>"
    )
    settings = get_settings()
    async with async_playwright() as playwright:
        with pytest.raises(ValueError, match="Browser fonts cannot render text"):
            await capture_module._launch_browser(
                playwright,
                "cft",
                expected_build=settings.browser.cft_version,
                executable=settings.browser.cft_executable,
                fontconfig_file=fontconfig,
            )
    assert fontconfig.is_file(), "Negative-control artifacts must be preserved"


async def test_captured_pages_are_drawn_with_the_fonts_they_name():
    """Without names for them, code, headings and text all came out in one and the same font."""
    from playwright.async_api import async_playwright

    settings = get_settings().browser
    if capture_module.sys.platform != "linux":
        pytest.skip("Only Linux needs its own font configuration")
    async with async_playwright() as playwright:
        browser, _, _ = await capture_module._launch_browser(
            playwright,
            "cft",
            expected_build=settings.cft_version,
            executable=settings.cft_executable,
            fontconfig_file=None,
        )
        try:
            page = await browser.new_page()
            widths = await page.evaluate("""() => {
              const context = document.createElement('canvas').getContext('2d');
              const width = (font, text) => { context.font = `40px ${font}`; return context.measureText(text).width; };
              return Object.fromEntries(['monospace', 'Menlo, monospace', 'Courier New', 'serif', 'Times', 'sans-serif', 'system-ui', 'Helvetica']
                .map((font) => [font, [width(font, 'iiiiiiii'), width(font, 'MMMMMMMM')]]));
            }""")
        finally:
            await browser.close()
    for font in ("monospace", "Menlo, monospace", "Courier New"):
        assert widths[font][0] == pytest.approx(widths[font][1]), widths
    assert widths["serif"] == widths["Times"], widths
    assert widths["sans-serif"] == widths["system-ui"] == widths["Helvetica"], widths
    assert (
        widths["serif"] != widths["sans-serif"] and widths["serif"][0] < widths["serif"][1] / 2
    ), widths


def test_effective_style_hash_binds_font_configuration(tmp_path):
    settings = get_settings()
    if capture_module.sys.platform != "linux":
        with pytest.raises(ValueError, match="supported only on Linux"):
            capture_module.fontconfig_digest(tmp_path / "fonts.conf")
        return
    fontconfig = tmp_path / "fonts.conf"
    fontconfig.write_text("<fontconfig><dir>/usr/share/fonts</dir></fontconfig>")
    configured = replace(settings.browser, fontconfig_file=fontconfig)
    config = CaptureConfig(url="https://example.com")
    first = capture_module.effective_screenshot_hash(config, configured)
    fontconfig.write_text("<fontconfig><dir>/usr/local/share/fonts</dir></fontconfig>")
    assert capture_module.effective_screenshot_hash(config, configured) != first


@pytest.mark.asyncio
async def test_launch_browser_succeeds_with_long_tmpdir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #27 regression: _launch_browser must not SIGTRAP when TMPDIR exceeds ~61 bytes."""
    import tempfile
    from playwright.async_api import async_playwright

    long_parent = Path(tempfile.gettempdir()) / ("mdwb-long-tmpdir-" + "a" * 64)
    long_parent.mkdir(parents=True, exist_ok=True)
    assert len(str(long_parent).encode("utf-8")) > 75
    monkeypatch.setenv("TMPDIR", str(long_parent))

    settings = get_settings().browser
    build = settings.cft_version.removeprefix("chrome-")
    cft_executable = settings.cft_executable or cft_executable_path(build)
    use_cft = cft_executable.is_file()
    channel = "cft" if use_cft else "chromium"

    async with async_playwright() as playwright:
        browser, actual_channel, actual_transport = await capture_module._launch_browser(
            playwright,
            channel,
            expected_build=settings.cft_version,
            transport="cdp",
            executable=cft_executable if use_cft else None,
            fontconfig_file=settings.fontconfig_file,
        )
        try:
            assert actual_channel == channel
            assert actual_transport == "cdp"
            assert browser.version
        finally:
            await browser.close()
