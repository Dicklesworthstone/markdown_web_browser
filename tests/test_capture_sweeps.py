from __future__ import annotations

import asyncio
from typing import Any, Iterator, Sequence, cast

import pytest

import app.capture as capture_module
from app.blocklist import BlocklistConfig
from app.capture import CaptureConfig, _perform_viewport_sweeps
from app.capture_warnings import CaptureWarningEntry
from app.settings import WarningSettings


class _FakeLocator:
    def __init__(self, selector: str) -> None:
        self.selector = selector


class _FakePage:
    def on(self, event, callback):
        self.listeners[event] = callback

    def __init__(self, scroll_heights: Sequence[int], dom_html: str = "<html></html>") -> None:
        self._heights: Iterator[int] = iter(scroll_heights)
        self._current_height = scroll_heights[0]
        self.dom_html = dom_html
        self.user_agent = "FakeAgent/1.0"
        self.url = "about:blank"
        self.scroll_calls: list[float] = []
        self.scroll_x = 0.0
        self.scroll_y = 0.0
        self.screenshot_calls = 0
        self.listeners: dict[str, Any] = {}

    async def add_init_script(self, script: str) -> None:  # noqa: ARG002
        return None

    async def add_style_tag(self, content: str) -> None:  # noqa: ARG002
        return None

    async def goto(self, url: str, wait_until: str = "load", **kwargs: Any) -> None:  # noqa: ARG002
        self.url = url

    async def wait_for_load_state(self, state: str, **kwargs) -> None:
        pass

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(selector)

    async def screenshot(self, **kwargs: Any) -> bytes:  # noqa: ARG002
        self.screenshot_calls += 1
        import pyvips

        return pyvips.Image.black(100, 800).pngsave_buffer()

    async def evaluate(self, script: str, *args: Any) -> Any:
        if "for (const img of document.images)" in script:
            return [0, 0, 0]
        if script == "document.scrollingElement.scrollHeight":
            try:
                self._current_height = next(self._heights)
            except StopIteration:
                pass
            return self._current_height
        if "return { x: window.scrollX, y: window.scrollY, scroll_height:" in script:
            return {"x": self.scroll_x, "y": self.scroll_y, "scroll_height": self._current_height}
        if script == "window.scrollTo(0, 0)":
            self.apply_scroll(0)
            return None
        if script == "window.scrollTo(0, arguments[0])":
            value = args[0] if args else 0
            self.apply_scroll(float(value))
            return None
        # Handle f-string formatted scrollTo calls like "window.scrollTo(0, 200)"
        if script.startswith("window.scrollTo(0, ") and script.endswith(")"):
            offset_str = script[len("window.scrollTo(0, ") : -1]
            try:
                self.apply_scroll(float(offset_str))
            except ValueError:
                pass
            return None
        if script == "navigator.userAgent":
            return self.user_agent
        return None

    async def evaluate_handle(self, script: str) -> Any:
        from unittest.mock import AsyncMock, Mock

        selected = Mock(as_element=Mock(return_value=None), dispose=AsyncMock())
        return Mock(
            evaluate=AsyncMock(return_value=0),
            get_property=AsyncMock(return_value=selected),
            dispose=AsyncMock(),
        )

    def apply_scroll(self, offset: float) -> None:
        self.scroll_calls.append(offset)
        self.scroll_y = offset

    async def wait_for_timeout(self, timeout_ms: int) -> None:  # noqa: ARG002
        return None

    async def content(self) -> str:
        return self.dom_html

    async def close(self) -> None:
        return None


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    async def new_cdp_session(self, page):
        class Session:
            def on(self, event, callback):
                pass

            async def send(self, method):
                return {
                    "frameTree": {
                        "frame": {
                            "id": "root",
                            "loaderId": "fixture-document",
                            "url": "about:blank",
                        }
                    }
                }

        return Session()

    async def new_page(self) -> _FakePage:
        return self._page


async def _sweep_geometry_fixture(page: _FakePage, monkeypatch, *, retries: int = 1):
    monkeypatch.setattr(capture_module, "apply_blocklist", _stub_apply_blocklist)
    monkeypatch.setattr(capture_module, "collect_capture_warnings", _stub_collect_warnings)
    return await _perform_viewport_sweeps(
        context=cast(Any, _FakeContext(page)),
        config=CaptureConfig(
            url="https://example.com",
            viewport_width=100,
            viewport_height=240,
            device_scale_factor=1,
        ),
        viewport_overlap_px=60,
        tile_overlap_px=40,
        target_long_side_px=240,
        settle_ms=1,
        max_steps=6,
        mask_selectors=(),
        shrink_retry_limit=retries,
        blocklist_config=BlocklistConfig("test", (), {}),
        warning_settings=WarningSettings(3, 2, 1, 0.6),
    )


async def test_observed_scroll_offsets_control_pixels_and_seams(monkeypatch) -> None:
    import pyvips
    from app.dedup import deduplicate_tile_overlap

    class SnappedPage(_FakePage):
        def apply_scroll(self, offset: float) -> None:
            super().apply_scroll(offset)
            self.scroll_y = float(round(offset / 240) * 240)

        async def screenshot(self, **kwargs: Any) -> bytes:
            self.screenshot_calls += 1
            y = pyvips.Image.xyz(100, 240)[1]
            return ((y + self.scroll_y) % 256).cast("uchar").pngsave_buffer()

    page = SnappedPage([720] * 4)
    tiles, stats, *_ = await _sweep_geometry_fixture(page, monkeypatch)
    assert page.scroll_calls == [0, 180, 420]
    assert [tile.viewport_y_offset for tile in tiles] == [0, 240, 480]
    assert [tile.source_y_offset for tile in tiles] == [0, 240, 480]
    assert stats.sweep_count == 3
    assert not stats.truncated_by_max_steps
    for tile in tiles:
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert image.getpoint(50, 90)[0] == (tile.source_y_offset + 90) % 256
    for previous, current in zip(tiles, tiles[1:]):
        assert previous.bottom_overlap_px == current.top_overlap_px == 0
        assert current.seam_top_hash is None
        lines = ["Repeated section", "Repeated description", "Unique following text"]
        kept, event = deduplicate_tile_overlap(lines[:2], lines, previous, current)
        assert kept == lines and event.lines_removed == 0


@pytest.mark.parametrize(
    "landed_x,landed_y,error",
    [(0, 0, "stalled"), (0, 300, "skipped document rows"), (20, 180, "horizontally")],
)
async def test_incomplete_scroll_cannot_publish_mislabeled_tiles(
    monkeypatch,
    landed_x: float,
    landed_y: float,
    error: str,
) -> None:
    class RefusedScrollPage(_FakePage):
        def apply_scroll(self, offset: float) -> None:
            super().apply_scroll(offset)
            if offset:
                self.scroll_x, self.scroll_y = landed_x, landed_y

        async def screenshot(self, **kwargs: Any) -> bytes:
            import pyvips

            self.screenshot_calls += 1
            return pyvips.Image.black(100, 240).pngsave_buffer()

    page = RefusedScrollPage([960] * 7)
    with pytest.raises(RuntimeError, match=error):
        await _sweep_geometry_fixture(page, monkeypatch)
    assert page.screenshot_calls == 1


async def test_screenshot_scroll_race_refuses_incorrect_coordinates(monkeypatch) -> None:
    class MovingPage(_FakePage):
        async def screenshot(self, **kwargs: Any) -> bytes:
            image = await super().screenshot(**kwargs)
            self.scroll_y += 1
            return image

    page = MovingPage([960] * 60)
    with pytest.raises(RuntimeError, match="Viewport moved while taking the screenshot"):
        await _sweep_geometry_fixture(page, monkeypatch)
    assert page.screenshot_calls == 6


async def test_a_screenshot_is_taken_again_if_the_view_jumped_meanwhile(monkeypatch) -> None:
    import pyvips

    class JumpingPage(_FakePage):
        async def screenshot(self, **kwargs: Any) -> bytes:
            if self.screenshot_calls in {0, 2, 3}:
                self.scroll_y += 60
            self.screenshot_calls += 1
            y = pyvips.Image.xyz(100, 240)[1]
            return ((y + self.scroll_y) % 256).cast("uchar").pngsave_buffer()

    page = JumpingPage([600] * 60)
    tiles, stats, *_ = await _sweep_geometry_fixture(page, monkeypatch)
    assert page.screenshot_calls == 6
    assert [tile.source_y_offset for tile in tiles] == [0, 180, 360]
    assert (stats.sweep_count, stats.shrink_events) == (3, 0)
    for tile in tiles:
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert image.getpoint(50, 90)[0] == (tile.source_y_offset + 90) % 256


@pytest.mark.parametrize(
    "message,refusals,calls",
    [
        ("Protocol error (Page.captureScreenshot): Unable to capture screenshot", 1, 4),
        ("Protocol error (Page.captureScreenshot): Unable to capture screenshot", 99, 3),
        ("Target page, context or browser has been closed", 1, 1),
    ],
)
async def test_a_refused_screenshot_is_taken_again(monkeypatch, message, refusals, calls) -> None:
    from playwright.async_api import Error

    class RefusingPage(_FakePage):
        async def screenshot(self, **kwargs: Any) -> bytes:
            import pyvips

            self.screenshot_calls += 1
            if self.screenshot_calls <= refusals:
                raise Error(f"Page.screenshot: {message}")
            return pyvips.Image.black(100, 240).pngsave_buffer()

    page = RefusingPage([600] * 60)
    if calls == 4:
        tiles, stats, *_ = await _sweep_geometry_fixture(page, monkeypatch)
        assert [tile.source_y_offset for tile in tiles] == [0, 180, 360]
        assert (stats.sweep_count, stats.shrink_events) == (3, 0)
    else:
        with pytest.raises(Error, match=message.rpartition(": ")[2]):
            await _sweep_geometry_fixture(page, monkeypatch)
    assert page.screenshot_calls == calls


@pytest.mark.parametrize("trouble", [None, "damaged screenshot", "the browser is gone"])
async def test_the_page_scrolls_on_while_a_screenshot_becomes_tiles(monkeypatch, trouble) -> None:
    import pyvips

    slice_into_tiles = capture_module.slice_into_tiles
    scrolled_on, ended = asyncio.Event(), []

    class GrayPage(_FakePage):
        def apply_scroll(self, offset: float) -> None:
            super().apply_scroll(offset)
            if offset:
                scrolled_on.set()

        async def screenshot(self, **kwargs: Any) -> bytes:
            self.screenshot_calls += 1
            await asyncio.sleep(0.01)
            if trouble == "the browser is gone" and self.screenshot_calls == 2:
                raise RuntimeError(trouble)
            y = pyvips.Image.xyz(100, 240)[1]
            return ((y + self.scroll_y) % 256).cast("uchar").pngsave_buffer()

    async def slow(*args, **kwargs):
        try:
            await asyncio.wait_for(scrolled_on.wait(), timeout=3)
            if trouble == "damaged screenshot":
                raise ValueError(trouble)
            if trouble:
                await asyncio.Event().wait()
            return await slice_into_tiles(*args, **kwargs)
        finally:
            ended.append(kwargs["viewport_y_offset"])

    monkeypatch.setattr(capture_module, "slice_into_tiles", slow)
    page = GrayPage([600] * 60)
    if trouble:
        with pytest.raises((RuntimeError, ValueError), match=trouble):
            await _sweep_geometry_fixture(page, monkeypatch)
        assert ended == [0]
        return
    tiles, stats, *_ = await _sweep_geometry_fixture(page, monkeypatch)
    assert ended == [tile.source_y_offset for tile in tiles] == [0, 180, 360]
    assert [tile.index for tile in tiles] == [0, 1, 2] and stats.overlap_match_ratio == 1
    for tile in tiles:
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert image.getpoint(50, 90)[0] == (tile.source_y_offset + 90) % 256


@pytest.mark.parametrize("resource_type", ["xhr", "fetch", "image"])
async def test_data_request_during_pixels_qualifies_capture(monkeypatch, resource_type) -> None:
    class ObservedRequest:
        def __init__(self, kind):
            self.resource_type = kind

    class ActivePage(_FakePage):
        async def screenshot(self, **kwargs: Any) -> bytes:
            request = ObservedRequest(resource_type)
            self.listeners["request"](request)
            pixels = await super().screenshot(**kwargs)
            self.listeners["requestfinished"](request)
            return pixels

    page = ActivePage([240] * 3)
    tiles, _, _, _, warnings, _, failures, _ = await _sweep_geometry_fixture(page, monkeypatch)
    assert tiles
    assert bool(failures) == (resource_type != "image")
    assert ("viewport-data-pending" in {entry.code for entry in warnings}) == bool(failures)


@pytest.mark.parametrize(
    ("status", "headers", "ended"),
    [
        (403, {}, True),
        (204, {}, True),
        (200, {"content-length": "2"}, True),
        (200, {}, False),
        (200, {"content-length": "90000"}, False),
    ],
)
async def test_an_answer_that_nobody_reads_ends_a_request_only_if_it_brings_nothing(
    monkeypatch, status, headers, ended
) -> None:
    """medium.com and stripe.com leave such answers unread; Chrome reports those requests as open for good."""
    from types import SimpleNamespace

    class Asked:
        resource_type = "fetch"

    monkeypatch.setattr(capture_module, "_UNREAD_ANSWER_S", 0)
    activity, request = capture_module._ViewportActivity(), cast(Any, Asked())
    activity.started(request)
    activity.answered(cast(Any, SimpleNamespace(request=request, status=status, headers=headers)))
    assert activity.pending_data == {request}
    await asyncio.sleep(0.01)
    assert activity.pending_data == (set() if ended else {request})


async def test_continued_shrink_after_retry_limit_refuses_mixed_attempt(monkeypatch) -> None:
    page = _FakePage([1000, 900, 800])
    with pytest.raises(RuntimeError, match="kept shrinking"):
        await _sweep_geometry_fixture(page, monkeypatch)
    assert page.screenshot_calls == 2


async def test_fractional_viewport_geometry_is_not_rounded(monkeypatch) -> None:
    from app.tiler import slice_into_tiles
    import pyvips

    page = _FakePage([960])
    page.scroll_y = 180.25
    assert await capture_module._viewport_geometry(cast(Any, page)) == (0, 180.25, 960)
    tiles = await slice_into_tiles(
        pyvips.Image.black(100, 240).pngsave_buffer(),
        viewport_y_offset=180.25,
        target_long_side_px=240,
    )
    assert tiles[0].viewport_y_offset == tiles[0].source_y_offset == 180.25


@pytest.mark.parametrize("max_steps", [1, 2])
async def test_multitile_sweeps_only_emit_new_rows_and_the_seam(monkeypatch, max_steps) -> None:
    import pyvips

    class RowPage(_FakePage):
        async def screenshot(self, **kwargs: Any) -> bytes:
            # An independent physical-pixel oracle: CSS row y has gray value y.
            y = pyvips.Image.xyz(320, 480)[1]
            return ((y / 2).floor() + self.scroll_calls[-1]).cast("uchar").pngsave_buffer()

    page = RowPage([248, 248, 248])
    monkeypatch.setattr(capture_module, "apply_blocklist", _stub_apply_blocklist)
    monkeypatch.setattr(capture_module, "collect_capture_warnings", _stub_collect_warnings)
    tiles, stats, _, _, warnings, *_ = await _perform_viewport_sweeps(
        context=cast(Any, _FakeContext(page)),
        config=CaptureConfig(
            url="https://example.com",
            viewport_width=160,
            viewport_height=240,
            device_scale_factor=2,
        ),
        viewport_overlap_px=32,
        tile_overlap_px=16,
        target_long_side_px=160,
        settle_ms=1,
        max_steps=max_steps,
        mask_selectors=(),
        shrink_retry_limit=1,
        blocklist_config=BlocklistConfig("test", (), {}),
        warning_settings=WarningSettings(3, 2, 1, 0.6),
    )
    assert stats.truncated_by_max_steps == (max_steps == 1)
    assert ("max-sweeps-truncated" in {w.code for w in warnings}) == (max_steps == 1)
    assert [tile.source_y_offset for tile in tiles] == [0, 144, 208][: max_steps + 1]
    assert [tile.height for tile in tiles] == [160, 96, 40][: max_steps + 1]
    if max_steps == 2:
        final = tiles[-1]
        assert final.source_crop_box == (0, 400, 320, 80)
        assert final.top_overlap_px == 32
        image = pyvips.Image.new_from_buffer(final.png_bytes, "")
        for row in range(1, 39):
            assert image.getpoint(20, row)[0] == pytest.approx(208 + row, abs=1)


@pytest.mark.parametrize("dpr,max_steps", [(1, 8), (2, 8), (2, 2)])
async def test_selected_reading_pane_pixels_reach_bottom_without_sidebar_repetition(
    monkeypatch, dpr, max_steps
):
    """Synthetic browser pixels exercise the sweep/tiler contract; real DOM selection is tested below."""
    import pyvips

    class PanePage(_FakePage):
        pane_y = 0.0
        content_height = 480

        async def screenshot(self, **kwargs: Any) -> bytes:
            self.screenshot_calls += 1
            xy = pyvips.Image.xyz(100 * dpr, 240 * dpr)
            x, y = (xy[0] / dpr).floor(), (xy[1] / dpr).floor()
            article = ((y - 20 + self.pane_y) % 251).cast("uchar")
            strip = (y < 20).ifthenelse(252, (y >= 220).ifthenelse(253, article))
            return (x < 20).ifthenelse(254, strip).cast("uchar").pngsave_buffer()

    page = PanePage([240])

    class PaneElement:
        async def evaluate(self, script, argument):
            if isinstance(argument, (int, float)):
                if argument:
                    page.content_height = 720  # The scroll loads another article page.
                page.pane_y = min(float(argument), page.content_height - 200)
                return None
            return {"x": 0, "y": page.pane_y, "scroll_height": 240 + page.content_height - 200}

    pane = capture_module._InnerScrollport(cast(Any, PaneElement()), 20, 20, 100, 220)

    async def selected_pane(_page):
        return pane, 0

    monkeypatch.setattr(capture_module._InnerScrollport, "find", selected_pane)
    monkeypatch.setattr(capture_module, "apply_blocklist", _stub_apply_blocklist)
    monkeypatch.setattr(capture_module, "collect_capture_warnings", _stub_collect_warnings)
    artifacts: dict[str, Any] = {}
    tiles, stats, _, _, warnings, _, failures, _ = await _perform_viewport_sweeps(
        context=cast(Any, _FakeContext(page)),
        config=CaptureConfig(
            url="https://example.com",
            viewport_width=100,
            viewport_height=240,
            device_scale_factor=dpr,
        ),
        viewport_overlap_px=60,
        tile_overlap_px=20 * dpr,
        target_long_side_px=160 * dpr,
        settle_ms=1,
        max_steps=max_steps,
        mask_selectors=(),
        shrink_retry_limit=1,
        blocklist_config=BlocklistConfig("test", (), {}),
        warning_settings=WarningSettings(3, 2, 1, 0.6),
        _artifacts_out=artifacts,
    )
    truncated = max_steps == 2
    assert stats.total_scroll_height == 760
    assert stats.truncated_by_max_steps is truncated
    assert ("max-sweeps-truncated" in {item.code for item in warnings}) is truncated
    assert stats.overlap_match_ratio == 1 and failures == []
    assert artifacts["inner_scrollport_rect"] == (20, 20, 100, 220)
    assert artifacts["capture_scope"] == "reading_pane"
    pixels: dict[int, float] = {}
    for tile in tiles:
        assert tile.source_crop_x == 20 * dpr and tile.source_crop_width == 80 * dpr
        assert tile.source_width == 100 * dpr and tile.source_height == 240 * dpr
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "").copy_memory()
        for row in range(0, tile.height, dpr):
            y = int(tile.source_y_offset) + row // dpr
            expected = 252 if y < 20 else 253 if y >= 740 else (y - 20) % 251
            actual = image.getpoint(0, row)[0]
            assert actual == expected, (y, actual, expected)
            pixels[y] = actual
    assert sorted(pixels) == list(range(360 if truncated else 760))


async def test_unsupported_major_reader_cannot_publish_a_completed_first_viewport(monkeypatch):
    page = _FakePage([240])

    async def ambiguous_readers(_page):
        return None, 2

    monkeypatch.setattr(capture_module._InnerScrollport, "find", ambiguous_readers)
    with pytest.raises(RuntimeError, match="refusing to publish an incomplete capture"):
        await _sweep_geometry_fixture(page, monkeypatch)
    assert page.screenshot_calls == 0


async def _stub_apply_blocklist(page, *, url: str, config: BlocklistConfig) -> dict[str, int]:  # noqa: ARG001
    await page.add_style_tag(content="/* masked */")
    return {"#banner": 2}


async def _stub_collect_warnings(page, settings: WarningSettings) -> list[CaptureWarningEntry]:  # noqa: ARG002
    return [
        CaptureWarningEntry(code="canvas-heavy", message="canvas", count=5, threshold=3),
    ]


@pytest.mark.asyncio()
async def test_perform_viewport_sweeps_handles_shrink_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failed image in the abandoned attempt consumes the capture's budget
    # but must not invalidate the replacement pixels.
    image_budgets = []

    async def settle_images(_page, budget):
        image_budgets.append(budget)
        return (1, 0, budget) if len(image_budgets) == 1 else (0, 0, 0)

    monkeypatch.setattr(capture_module, "_IMAGE_WAIT_PER_CAPTURE_MS", 1500)
    monkeypatch.setattr(capture_module, "_settle_visible_images", settle_images)
    page = _FakePage(scroll_heights=[3000, 2500, 2500, 2500, 2500, 2500])
    context = cast(Any, _FakeContext(page))
    blocklist_config = BlocklistConfig(version="test", global_selectors=(), domain_selectors={})
    warning_settings = WarningSettings(
        canvas_warning_threshold=3,
        video_warning_threshold=2,
        shrink_warning_threshold=1,
        overlap_warning_ratio=0.6,
    )
    monkeypatch.setattr(capture_module, "apply_blocklist", _stub_apply_blocklist)
    monkeypatch.setattr(capture_module, "collect_capture_warnings", _stub_collect_warnings)

    (
        tiles,
        stats,
        user_agent,
        blocklist_hits,
        warnings,
        dom_bytes,
        failures,
        sweep_events,
    ) = await _perform_viewport_sweeps(
        context=cast(capture_module.BrowserContext, context),
        config=CaptureConfig(
            url="https://example.com",
            viewport_width=100,
            viewport_height=800,
            device_scale_factor=1,
        ),
        viewport_overlap_px=200,
        tile_overlap_px=50,
        target_long_side_px=800,
        settle_ms=1,
        max_steps=5,
        mask_selectors=(),
        shrink_retry_limit=1,
        blocklist_config=blocklist_config,
        warning_settings=warning_settings,
    )

    assert stats.shrink_events == 1
    assert stats.retry_attempts == 1
    assert stats.attempt_count == 2
    assert stats.abandoned_tile_count == 1
    assert image_budgets == [1500, 0, 0, 0, 0]
    assert all(warning.code != "visible-images-incomplete" for warning in warnings)
    assert len(stats.attempt_history) == 2
    assert stats.attempt_history[0]["reason"] == "scroll_height_shrank"
    assert stats.attempt_history[1]["reason"] == "completed"
    assert stats.sweep_count == 4
    assert stats.overlap_pairs == stats.sweep_count - 1
    assert stats.overlap_match_ratio == pytest.approx(1.0)
    assert user_agent == "FakeAgent/1.0"
    assert blocklist_hits == {"#banner": 2}
    codes = {warning.code for warning in warnings}
    assert "canvas-heavy" in codes
    assert "scroll-shrink" in codes
    assert dom_bytes == b"<html></html>"
    assert failures == []
    assert sweep_events, "sweep events should capture per-step telemetry"
    assert len(tiles) == stats.sweep_count
    # Active tiles must not duplicate y_offset=0 from the abandoned attempt
    assert [t.viewport_y_offset for t in tiles] == [0, 600, 1200, 1700]
    assert [t.source_y_offset for t in tiles] == [0, 600, 1200, 1800]
    # Ensure scrollTo was invoked with the expected offsets (0 for reset plus >0 for sweeps).
    assert page.scroll_calls[0] == 0
    assert any(offset > 0 for offset in page.scroll_calls[1:])


@pytest.mark.parametrize("status", [200, 404, 503])
async def test_redirected_main_document_status_qualifies_capture(
    status,
    monkeypatch,
    operator_network_settings,
):
    from dataclasses import asdict, replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/article")
                self.end_headers()
                return
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h1>Response body</h1>")

        def log_message(self, format, *args):
            pass

    settings = replace(
        operator_network_settings,
        browser=replace(
            operator_network_settings.browser,
            playwright_channel="cft",
            scroll_settle_ms=0,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: settings)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = await capture_module.capture_tiles(
                CaptureConfig(
                    url=origin + "/start",
                    viewport_width=200,
                    viewport_height=160,
                    device_scale_factor=1,
                    long_side_px=200,
                )
            )
        finally:
            server.shutdown()
            thread.join()
    manifest = asdict(result.manifest)
    assert result.tiles and manifest["url"] == origin + "/start"
    assert manifest["navigation"] == {
        "status": status,
        "redirect_count": 1,
        "response_url": origin + "/article",
        "document_url": origin + "/article",
    }
    assert bool(manifest["validation_failures"]) == (status >= 400)
    assert ("navigation-http-error" in {w["code"] for w in manifest["warnings"]}) == (status >= 400)


@pytest.mark.parametrize("stalled", [False, True])
async def test_capture_waits_for_hydration_and_scroll_fetches(
    stalled,
    monkeypatch,
    operator_network_settings,
):
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time

    import pyvips

    release = threading.Event()
    html = b"""<!doctype html><style>*{margin:0}section{height:160px}</style>
    <section id="lead"></section><script>
    const more = color => {
      const row = document.createElement('section');
      row.style.background = color; document.body.appendChild(row);
    };
    fetch('/first').then(r => r.text()).then(color => {
      lead.style.background = color; more('#114477');
      addEventListener('scroll', () => {
        fetch('/next').then(r => r.text()).then(more);
      }, {once:true});
    });
    </script>"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/":
                data, mime = html, "text/html"
            else:
                if self.path == "/next" and stalled:
                    release.wait(8)
                    return
                time.sleep(0.55)
                data = b"#33aa55" if self.path == "/first" else b"#cc6622"
                mime = "text/plain"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            pass

    settings = replace(
        operator_network_settings,
        browser=replace(
            operator_network_settings.browser,
            playwright_channel="cft",
            scroll_settle_ms=0,
            viewport_overlap_px=0,
            tile_overlap_px=0,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: settings)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            result = await capture_module.capture_tiles(
                CaptureConfig(
                    url=f"http://127.0.0.1:{server.server_port}/",
                    viewport_width=160,
                    viewport_height=160,
                    device_scale_factor=1,
                    long_side_px=160,
                )
            )
        finally:
            release.set()
            server.shutdown()
            server_thread.join()
    colors = [
        pyvips.Image.new_from_buffer(t.png_bytes, "").getpoint(20, 20)[:3] for t in result.tiles
    ]
    assert colors == [[51, 170, 85], [17, 68, 119]] + ([] if stalled else [[204, 102, 34]])
    assert ("viewport-data-pending" in {w.code for w in result.manifest.warnings}) == stalled
    assert bool(result.manifest.validation_failures) == stalled


@pytest.mark.parametrize(
    ("first_screen", "script", "lacking"),
    [
        pytest.param(
            "",
            "setInterval(() => fetch('/count', {method: 'POST'}), 40)",
            False,
            id="visitor counter",
        ),
        pytest.param(
            "",
            "fetch('/two'); fetch('/denied', {method: 'POST'})",
            False,
            id="answers nobody reads",
        ),
        pytest.param(
            "<iframe src='/inner' width=100 height=60></iframe>",
            "",
            False,
            id="ad in a small frame",
        ),
        pytest.param(
            "<p id=late style='position:absolute;width:1px;height:1px;overflow:hidden'></p>",
            "slow(() => late.textContent = 'New page')",
            False,
            id="text for screen readers",
        ),
        pytest.param(
            "<iframe src='/inner' width=300 height=300></iframe>", "", True, id="embedded page"
        ),
        pytest.param(
            "<p id=late></p>", "slow(() => late.textContent = 'New words')", True, id="text"
        ),
        pytest.param(
            "<p id=late style='opacity:0'>Words</p>",
            "slow(() => late.style.opacity = 1)",
            True,
            id="text that was invisible",
        ),
        pytest.param(
            "",
            """addEventListener('scroll', () => slow(
        () => document.querySelector('section').textContent = 'New words'), {once: true})""",
            True,
            id="text on a screen before the request",
        ),
        pytest.param(
            "<img id=late width=64 height=64 src='/first.svg'>",
            "slow(() => late.src = '/second.svg')",
            True,
            id="picture",
        ),
        pytest.param(
            "<canvas id=late width=200 height=150></canvas>",
            "slow(() => late.getContext('2d').fillRect(0, 0, 99, 99))",
            True,
            id="chart",
        ),
        pytest.param(
            "",
            "fetch('/part').then(answer => answer.text())",
            True,
            id="answer that is still coming",
        ),
    ],
)
async def test_only_requests_that_can_bring_something_count_against_a_capture(
    first_screen,
    script,
    lacking,
    monkeypatch,
    operator_network_settings,
):
    """Three of four ordinary pages counted as incomplete because of their ads and visitor counters."""
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    at_the_end, over = threading.Event(), threading.Event()
    slow = "const slow = (then) => fetch('/slow').then(answer => answer.text()).then(then);"
    page = f"""<!doctype html><style>*{{margin:0;border:0}}section{{height:320px}}</style>
    <section>{first_screen}</section><section>Second</section><section>Third</section><script>
    addEventListener('scroll', () => {{ if (scrollY >= 640) navigator.sendBeacon('/end'); }});
    {slow} {script}</script>"""
    inner = f"<!doctype html><p id=late></p><script>{slow} slow(() => late.textContent = 'New words')</script>"
    picture = "<svg xmlns='http://www.w3.org/2000/svg' width='64' height='64'><rect width='64' height='64'/></svg>"
    answers = {
        "/": (200, "text/html", page),
        "/inner": (200, "text/html", inner),
        "/slow": (200, "text/plain", "done"),
        "/two": (200, "application/json", "{}"),
        "/denied": (403, "text/html", "No"),
        "/first.svg": (200, "image/svg+xml", picture),
        "/second.svg": (200, "image/svg+xml", picture),
        "/part": (200, "text/plain", "The first half"),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/end":
                at_the_end.set()
            if self.path == "/slow":
                at_the_end.wait(20)
            status, mime, text = answers.get(self.path, (204, "text/plain", ""))
            self.send_response(status)
            self.send_header("Content-Type", mime)
            if self.path not in {"/denied", "/part"}:
                self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text.encode())
            self.wfile.flush()
            if self.path == "/part":
                over.wait(20)

        do_POST = do_GET

        def log_message(self, format, *args):
            pass

    settings = replace(
        operator_network_settings,
        browser=replace(
            operator_network_settings.browser,
            playwright_channel="cft",
            scroll_settle_ms=0,
            viewport_overlap_px=0,
            tile_overlap_px=0,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: settings)
    monkeypatch.setattr(capture_module, "_DATA_WAIT_PER_VIEWPORT_S", 0.5)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            result = await capture_module.capture_tiles(
                CaptureConfig(
                    url=f"http://127.0.0.1:{server.server_port}/",
                    viewport_width=320,
                    viewport_height=320,
                    device_scale_factor=1,
                    long_side_px=320,
                )
            )
        finally:
            at_the_end.set()
            over.set()
            server.shutdown()
            server_thread.join()
    assert len(result.tiles) == 3
    assert ("viewport-data-pending" in {w.code for w in result.manifest.warnings}) == lacking
    assert bool(result.manifest.validation_failures) == lacking


@pytest.mark.asyncio()
@pytest.mark.parametrize("incomplete", [False, True])
async def test_visible_images_settle_before_their_viewport_is_captured(
    incomplete: bool,
    monkeypatch: pytest.MonkeyPatch,
    operator_network_settings,
) -> None:
    """Exercise actual network, scrolling, PNG decoding and manifest completeness on CfT."""
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    import pyvips

    next_src = "/unresolved.png" if incomplete else "/second.png"
    broken = '<img src="/broken.png" width="20" height="20">' if incomplete else ""
    html = f"""<!doctype html><style>body{{margin:0}}section{{height:160px}}</style>
    <section><img src="/first.png"></section>
    <section><img id="chart" width="64" height="64">{broken}</section>
    <div style="opacity:0;position:fixed;top:0"><img src="/hidden.png" width="20" height="20"></div>
    <img style="position:fixed;left:200px;top:0" src="/offscreen.png" width="20" height="20">
    <script>addEventListener('scroll', () => {{
      if (scrollY > 0) document.querySelector('#chart').srcset = '{next_src} 1x';
    }}, {{once:true}})</script>""".encode()
    colors = {"/first.png": [25, 160, 30], "/second.png": [20, 40, 190]}
    images = {
        path: pyvips.Image.black(64, 64).new_from_image(color).pngsave_buffer()
        for path, color in colors.items()
    }
    finish = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/":
                data, mime = html, "text/html"
            elif self.path in images:
                time.sleep(0.45)  # Later than the DOM quiet window.
                data, mime = images[self.path], "image/png"
            elif self.path == "/unresolved.png":
                finish.wait(10)
                return
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    settings = replace(
        operator_network_settings,
        browser=replace(
            operator_network_settings.browser,
            playwright_channel="cft",
            scroll_settle_ms=0,
            viewport_overlap_px=0,
            tile_overlap_px=0,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: settings)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = await capture_module.capture_tiles(
                CaptureConfig(
                    url=f"http://127.0.0.1:{server.server_port}/",
                    viewport_width=160,
                    viewport_height=160,
                    device_scale_factor=1,
                    long_side_px=160,
                )
            )
        finally:
            finish.set()
            server.shutdown()
            thread.join()

    assert [tile.source_y_offset for tile in result.tiles] == [0, 160]
    pixels = [
        pyvips.Image.new_from_buffer(tile.png_bytes, "").getpoint(20, 20)[:3]
        for tile in result.tiles
    ]
    assert pixels[0] == colors["/first.png"]
    warning_codes = [entry.code for entry in result.manifest.warnings]
    if incomplete:
        assert result.manifest.validation_failures == [
            "Viewport sweep 1 at y=160: 1 visible image(s) still loading, 1 failed to load"
        ]
        assert warning_codes.count("visible-images-incomplete") == 1
    else:
        assert pixels[1] == colors["/second.png"]
        assert result.manifest.validation_failures == []
        assert "visible-images-incomplete" not in warning_codes


@pytest.mark.asyncio()
async def test_adversarial_lazy_content_seam_alignment_and_dom_overlay(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    operator_network_settings,
) -> None:
    """Real browser capture settles [aria-busy], triggers lazy growth, aligns cross-sweep seams, and harvests dom_overlay."""
    from dataclasses import replace
    from datetime import datetime, timezone
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from app.capture import capture_tiles
    from app.store import StorageConfig, Store

    html_doc = b"""<!doctype html>
    <html>
    <head>
      <meta charset="utf-8">
      <title>Adversarial Lazy & Seam Test</title>
      <style>
        body { margin: 0; font-family: sans-serif; background: #ffffff; color: #111111; }
        .block { height: 500px; padding: 20px; box-sizing: border-box; border-bottom: 2px solid #333; }
      </style>
    </head>
    <body>
      <main id="app" aria-busy="true">
        <section class="block" id="sec-1"><h1>Section One Alpha</h1><div id="mdwb-watermark-bottom">Initial visible paragraph.</div></section>
        <section class="block" id="sec-2"><h2>Section Two Beta</h2><p>Overlap seam region content.</p></section>
        <div id="lazy-slot" data-lazy="true" style="min-height: 50px;"></div>
      </main>
      <script>
        setTimeout(() => {
          const lazy = document.getElementById('lazy-slot');
          if (lazy) {
            lazy.innerHTML = '<section class="block" id="sec-3"><h2>Section Three Lazy</h2><p><a href="https://example.com/lazy">Lazy Link</a></p></section>';
          }
          document.getElementById('app').setAttribute('aria-busy', 'false');
        }, 40);
      </script>
    </body>
    </html>"""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_doc)))
            self.end_headers()
            self.wfile.write(html_doc)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_settings = operator_network_settings
        browser_cfg = replace(
            base_settings.browser,
            viewport_overlap_px=120,
            tile_overlap_px=120,
            scroll_settle_ms=60,
        )
        monkeypatch.setattr(
            "app.capture.get_settings",
            lambda: replace(base_settings, browser=browser_cfg),
        )

        url = f"http://127.0.0.1:{server.server_port}/"
        config = CaptureConfig(
            url=url,
            viewport_width=800,
            viewport_height=600,
            device_scale_factor=1,
        )
        result = await capture_tiles(config)

        # 3 sections * 500px = 1500px > 600px viewport -> multiple sweeps
        assert len(result.tiles) >= 2
        assert result.manifest.sweep_stats.busy_timeout_count == 0
        assert result.dom_snapshot is not None
        dom_text = result.dom_snapshot.decode("utf-8")
        assert "Section Three Lazy" in dom_text
        # Verify no visible watermark DOM element was injected
        assert "mdwb-watermark-top" not in dom_text
        assert "__mdwb_capture_watermark" not in dom_text
        # The old marker ID can legitimately belong to the captured page.
        assert '<div id="mdwb-watermark-bottom">Initial visible paragraph.</div>' in dom_text
        assert "#onetrust-consent-sdk{display:none!important}" not in dom_text

        # Cross-sweep seam hashes AND pixel overlap SHA256 must match across sweeps!
        assert result.tiles[0].seam_bottom_hash is not None
        assert result.tiles[0].seam_bottom_hash == result.tiles[1].seam_top_hash
        assert result.tiles[0].bottom_overlap_sha256 is not None
        assert result.tiles[0].bottom_overlap_sha256 == result.tiles[1].top_overlap_sha256
        assert result.manifest.sweep_stats.overlap_match_ratio == pytest.approx(1.0)

        # Verify viewport-synchronized dom_overlay boxes were harvested and persist via Store
        assert len(result.dom_overlay) >= 3
        overlay_texts = {str(item.get("text")) for item in result.dom_overlay}
        assert "Section One Alpha" in overlay_texts
        assert "Section Three Lazy" in overlay_texts

        store = Store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
        store.allocate_run(
            job_id="job-overlay-1",
            url=url,
            started_at=datetime.now(timezone.utc),
        )
        overlay_path = store.write_dom_overlay(job_id="job-overlay-1", overlay=result.dom_overlay)
        assert overlay_path is not None and overlay_path.exists()
        loaded_overlay = store.read_dom_overlay("job-overlay-1")
        assert len(loaded_overlay) == len(result.dom_overlay)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio()
async def test_adversarial_busy_timeout_and_max_steps_truncation(
    monkeypatch: pytest.MonkeyPatch,
    operator_network_settings,
) -> None:
    """Real browser capture bounds stuck [aria-busy='true'] and flags max_steps truncation."""
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from app.capture import capture_tiles

    html_doc = b"""<!doctype html>
    <html>
    <body style="margin:0">
      <div aria-busy="true" style="height: 4000px; background: #eee;">
        <h1>Stuck Busy Tall Document</h1>
      </div>
    </body>
    </html>"""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_doc)))
            self.end_headers()
            self.wfile.write(html_doc)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_settings = operator_network_settings
        browser_cfg = replace(
            base_settings.browser,
            scroll_settle_ms=20,
            max_viewport_sweeps=2,
        )
        monkeypatch.setattr(
            "app.capture.get_settings",
            lambda: replace(base_settings, browser=browser_cfg),
        )

        result = await capture_tiles(
            CaptureConfig(
                url=f"http://127.0.0.1:{server.server_port}/",
                viewport_width=800,
                viewport_height=600,
                device_scale_factor=1,
            )
        )
        assert result.manifest.sweep_stats.sweep_count == 2
        assert result.manifest.sweep_stats.truncated_by_max_steps is True
        assert result.manifest.sweep_stats.busy_timeout_count >= 1
        warning_codes = {w.code for w in result.manifest.warnings}
        assert "aria-busy-timeout" in warning_codes
        assert "max-sweeps-truncated" in warning_codes
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "scenario", ["redirect", "pane-redirect", "reload", "snapshot", "history", "loop", "denied"]
)
async def test_capture_follows_only_committed_main_documents(
    scenario, monkeypatch, operator_network_settings
):
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    import pyvips

    source_requests = opened = sweeps = 0

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal source_requests, opened
            if self.path == "/hop":
                self.send_response(302)
                self.send_header("Location", "/destination")
                self.end_headers()
                return
            if self.path == "/subframe":
                status, html = 404, "<p>Child frame only</p>"
            else:
                if self.path == "/start":
                    source_requests += 1
                    opened += self.headers["Sec-Fetch-Site"] == "none"  # not by the page itself
                final = self.path == "/destination" or scenario == "reload" and source_requests > 1
                color, name = ("#ff0000", "Final article") if final else ("#0000ff", "First page")
                status = (
                    503 if final and scenario in {"redirect", "pane-redirect", "snapshot"} else 200
                )
                html = (
                    f"<style>body{{margin:0;height:600px;background:{color}}}</style>"
                    f'<a href="./article">{name}</a>'
                )
                if not final:
                    action = {
                        "redirect": "location.replace('/hop')",
                        "pane-redirect": "location.replace('/hop')",
                        "reload": "location.reload()",
                        "loop": "location.reload()",
                        "snapshot": "",
                        "denied": f"location.replace('http://127.0.0.2:{self.connection.getsockname()[1]}/blocked')",
                        "history": "history.replaceState(null, '', '/virtual#section')",
                    }[scenario]
                    if scenario == "pane-redirect":
                        html = (
                            "<!doctype html><style>body{margin:0;background:blue}"
                            "main{height:100vh;overflow:auto}article{height:600px}</style>"
                            '<main id="reader"><article><a href="./old">First page</a></article></main>'
                        )
                    listener = "reader" if scenario == "pane-redirect" else "window"
                    html += f'<script>{listener}.addEventListener("scroll", () => {{{action}}}, {{once:true}})</script>'
                    if scenario == "history":
                        html += '<iframe style="display:none" src="/subframe"></iframe>'
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html.encode())

        def log_message(self, format, *args):
            pass

    settings = replace(
        operator_network_settings,
        browser=replace(
            operator_network_settings.browser,
            playwright_channel="cft",
            scroll_settle_ms=25,
            viewport_overlap_px=30,
            tile_overlap_px=30,
        ),
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: settings)
    if scenario == "snapshot":
        # Commit a real navigation exactly between the last PNG and final DOM
        # serialization. The two pages have identical viewport geometry.
        from playwright.async_api import Page

        real_content = Page.content

        async def content_after_navigation(page, **kwargs):
            if page.url.endswith("/start"):
                await page.evaluate("location.replace('/hop')")
                await page.wait_for_url("**/destination", wait_until="domcontentloaded")
            return await real_content(page, **kwargs)

        monkeypatch.setattr(Page, "content", content_after_navigation)
    real_sweep = capture_module._sweep_document

    async def counted_sweep(*args, **kwargs):
        nonlocal sweeps
        sweeps += 1
        return await real_sweep(*args, **kwargs)

    monkeypatch.setattr(capture_module, "_sweep_document", counted_sweep)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            capture = capture_module.capture_tiles(
                CaptureConfig(
                    url=origin + "/start",
                    viewport_width=200,
                    viewport_height=160,
                    device_scale_factor=1,
                    long_side_px=200,
                )
            )
            if scenario == "denied":
                with pytest.raises(capture_module.EgressDenied, match="network policy"):
                    await capture
                return
            if scenario == "loop":
                with pytest.raises(RuntimeError, match="document.*chang"):
                    await capture
                # How often the page reloads itself depends on the machine. The capture opens it
                # once, because that could repeat an order, and gives up after a few new starts.
                assert source_requests >= 2 and opened == 1
                assert sweeps <= capture_module._MAX_DOCUMENT_RESTARTS + 1
                return
            result = await capture
        finally:
            server.shutdown()
            thread.join()

    navigation = result.manifest.navigation
    if scenario == "pane-redirect":
        assert result.manifest.scroll_policy.inner_scrollport is None
        assert {box["resolved_href"] for box in result.dom_overlay if box["tag"] == "a"} == {
            origin + "/article"
        }
    redirected = scenario in {"redirect", "pane-redirect", "snapshot"}
    changed = redirected or scenario == "reload"
    assert len(result.tiles) >= 3 and result.tiles[0].source_y_offset == 0
    expected_label = "Final article" if changed else "First page"
    assert result.dom_snapshot and expected_label.encode() in result.dom_snapshot
    assert {box["text"] for box in result.dom_overlay if box["tag"] == "a"} == {expected_label}
    for tile in result.tiles:
        png = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert png.getpoint(190, png.height // 2)[:3] == ([255, 0, 0] if changed else [0, 0, 255])
    assert navigation.get("document_restarts", 0) == int(changed)
    assert navigation["status"] == (503 if redirected else 200)
    assert navigation["redirect_count"] == int(redirected)
    assert navigation["response_url"] == origin + ("/destination" if redirected else "/start")
    assert (
        result.document_url
        == navigation["document_url"]
        == (origin + "/virtual#section" if scenario == "history" else navigation["response_url"])
    )
    assert bool(result.manifest.validation_failures) == (redirected)


@pytest.mark.parametrize(
    "sidebar,dpr,max_steps",
    [
        (None, 2, 12),
        (None, 1, 2),
        ("left", 1, 12),
        ("left", 2, 12),
        ("left", 2, 2),
        ("right", 1, 12),
    ],
)
async def test_reading_pane_scrolls_and_preserves_source_rows(
    sidebar,
    dpr,
    max_steps,
    capture_fixture_url,
    operator_network_settings,
    monkeypatch,
):
    """A fixed-height reading app must expose the same pixels and anchors as scrolling it."""
    from dataclasses import replace
    import pyvips

    colors = [
        (37, 67, 97),
        (141, 85, 51),
        (73, 119, 54),
        (28, 154, 160),
        (176, 65, 155),
        (234, 177, 62),
    ]
    sections = [
        f'<section style="background:rgb{color}"><a href="/row/{i}">Row {i}</a></section>'
        for i, color in enumerate(colors)
    ]
    left, right = (80, 320) if sidebar == "left" else (0, 240) if sidebar == "right" else (0, 320)
    html = (
        "<!doctype html><style>*{box-sizing:border-box}html,body{margin:0;height:100%;overflow:hidden}"
        "header{height:32px;background:#842830}footer{height:24px;background:#254c8a}"
        "main{height:calc(100% - 56px);overflow-y:auto}section{height:120px}a{display:block}"
        f"#shell{{height:100%;margin-left:{left}px;width:{right - left}px}}"
        "nav{position:absolute;top:0;width:80px;height:100%;background:#e53173}</style>"
        + (
            f'<nav style="left:{0 if sidebar == "left" else 240}px"><a href="/outside">Outside navigation</a></nav>'
            if sidebar
            else ""
        )
        + '<div id="shell">'
        '<header><a href="/index">Index</a></header><main id="reader">'
        + "".join(sections[:4])
        + '</main><footer><a href="/help">Help</a></footer></div>'
        + '<template id="nextPage">'
        + "".join(sections[4:])
        + "</template>"
        + '<script>reader.addEventListener("scroll", () => {'
        "reader.append(nextPage.content);}, {once:true})</script>"
    )
    settings = operator_network_settings
    browser = replace(
        settings.browser,
        viewport_overlap_px=40,
        tile_overlap_px=20,
        scroll_settle_ms=5,
        max_viewport_sweeps=max_steps,
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: replace(settings, browser=browser))
    result = await capture_module.capture_tiles(
        CaptureConfig(
            url=capture_fixture_url(html.encode()),
            viewport_width=320,
            viewport_height=240,
            device_scale_factor=dpr,
            long_side_px=320 * dpr,
        )
    )
    assert result.manifest.sweep_stats.total_scroll_height == 776
    truncated = max_steps == 2
    assert result.manifest.sweep_stats.truncated_by_max_steps is truncated
    assert result.manifest.scroll_policy.viewport_step_px == 144
    assert result.manifest.scroll_policy.inner_scrollport == (32, 216)
    assert result.manifest.scroll_policy.inner_scrollport_rect == (left, 32, right, 216)
    assert result.manifest.scroll_policy.capture_scope == (
        "reading_pane" if sidebar else "document"
    )
    assert result.manifest.sweep_stats.overlap_match_ratio == 1.0
    assert result.manifest.validation_failures == []
    # Reconstruct every source scanline independently, including each overlap.
    pixels = {}
    for tile in result.tiles:
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "").copy_memory()
        assert tile.source_height == 240 * dpr and tile.source_width == 320 * dpr
        assert tile.source_crop_x == left * dpr
        assert tile.source_crop_width == (right - left) * dpr
        assert tile.source_rect is not None and tile.source_rect[0] == left * dpr
        assert tile.tile_to_source_px(0, 0) == (left * dpr, tile.source_crop_y)
        assert tile.source_y_offset == tile.viewport_y_offset + tile.source_crop_y / dpr
        for row in range(0, tile.height, dpr):
            y = int(tile.source_y_offset) + row // dpr
            if y < 32:
                wanted = (132, 40, 48)
            elif y >= 752:
                wanted = (37, 76, 138)
            else:
                wanted = colors[(y - 32) // 120]
            actual = tuple(image.getpoint((right - left - 30) * dpr, row)[:3])
            assert actual == wanted, (y, actual, wanted)
            pixels[y] = actual
    assert sorted(pixels) == list(range(360 if truncated else 776))
    anchors: list[tuple[str, float]] = []
    for entry in result.dom_overlay:
        if entry["tag"] != "a":
            continue
        text, box = entry["text"], entry["css_box"]
        assert isinstance(text, str) and isinstance(box, dict)
        anchors.append((text, box["y"]))
    assert not any(name == "Outside navigation" for name, _y in anchors)
    assert anchors.count(("Index", 0.0)) == 1
    assert [y for name, y in anchors if name == "Help"] == ([] if truncated else [752.0])
    assert {(name, y) for name, y in anchors if name.startswith("Row")} == {
        (f"Row {i}", float(32 + 120 * i)) for i in range(3 if truncated else 6)
    }


@pytest.mark.parametrize("layout", ["side-widget", "scrolling-page", "moving-pane", "moving-main"])
async def test_inner_scrollport_selection_preserves_the_main_source(
    layout,
    capture_fixture_url,
    operator_network_settings,
    monkeypatch,
):
    from dataclasses import replace
    from playwright.async_api import Error as PlaywrightError

    settings = operator_network_settings
    browser = replace(
        settings.browser, viewport_overlap_px=40, scroll_settle_ms=5, max_viewport_sweeps=8
    )
    monkeypatch.setattr(capture_module, "get_settings", lambda: replace(settings, browser=browser))
    width = "35%" if layout == "side-widget" else "75%" if layout == "moving-main" else "100%"
    html = (
        "<!doctype html><style>*{box-sizing:border-box}body{margin:0}"
        f"main{{height:200px;width:{width};overflow-y:auto}}a{{display:block}}</style>"
        '<main id="pane"><a href="/one">Pane top</a><div style="height:500px"></div>'
        '<a href="/two">Pane end</a></main>'
    )
    if layout == "scrolling-page":
        html += '<div style="height:480px"></div><a href="/end">Document end</a>'
    if layout == "moving-pane":
        html += '<script>pane.onscroll=()=>{if(pane.scrollTop)pane.style.height="190px"}</script>'
    if layout == "moving-main":
        html += (
            '<script>pane.onscroll=()=>{if(pane.scrollTop)pane.style.marginLeft="20px"}</script>'
        )
    config = CaptureConfig(
        url=capture_fixture_url(html.encode()),
        viewport_width=320,
        viewport_height=240,
        device_scale_factor=1,
        long_side_px=320,
    )
    if layout in {"moving-pane", "moving-main"}:
        with pytest.raises(PlaywrightError, match="Reading pane geometry changed"):
            await capture_module.capture_tiles(config)
        return
    result = await capture_module.capture_tiles(config)
    assert result.manifest.scroll_policy.inner_scrollport is None
    assert (result.manifest.sweep_stats.sweep_count == 1) == (layout == "side-widget")
    texts = {box["text"] for box in result.dom_overlay}
    assert ("Document end" in texts) == (layout == "scrolling-page")


async def test_only_small_pictures_without_text_are_recorded_as_icons(
    capture_fixture_url,
    operator_network_settings,
    monkeypatch,
):
    monkeypatch.setattr(capture_module, "get_settings", lambda: operator_network_settings)
    path = '<path d="M2 2h16v16z"/>'
    picture = (
        "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='20' height='20'/%3E"
    )
    shapes = [
        f'<svg aria-label="Open">{path}</svg>',
        f'<img alt="Rated A" src="{picture}">',
        f'<span style="background-image:url(&quot;{picture}&quot;)"></span>',
        '<i class="glyph"></i>',
        f'<a href="/open"><svg style="pointer-events:none">{path}</svg></a>',
        f'<div><svg>{path}</svg><select style="position:absolute;inset:0;opacity:0"><option>Go</select></div>',
        # Not icons: text drawn as a picture, large, hidden or covered pictures, and a number.
        '<svg><text y="15">Ag</text></svg>',
        f'<img class="mwe-math-fallback-image-inline" alt="x squared" src="{picture}">',
        f'<img alt="{{\\alpha }}" src="{picture}">',
        f'<span class="katex"><svg>{path}</svg></span>',
        f'<svg style="width:90px;height:90px">{path}</svg>',
        f'<img style="width:50px" alt="passing" src="{picture}">',
        f'<svg style="visibility:hidden">{path}</svg>',
        f'<div><svg>{path}</svg><b style="position:absolute;inset:0">Over</b></div>',
        '<i class="number"></i>',
    ]
    html = (
        "<!doctype html><style>body{margin:0}body>*{position:absolute;left:0;width:20px;height:20px}"
        "svg,img,span,i{display:block;width:20px;height:20px}"
        '.glyph::before{content:"\\e001"}.number::before{content:"7."}</style>'
        + "".join(
            f'<section style="top:{30 * row}px">{shape}</section>'
            for row, shape in enumerate(shapes)
        )
    )
    result = await capture_module.capture_tiles(
        CaptureConfig(
            url=capture_fixture_url(html.encode()),
            viewport_width=320,
            viewport_height=480,
            device_scale_factor=1,
            long_side_px=480,
        )
    )
    icons = {}
    for box in result.dom_overlay:
        if box["source"] == "icon":
            place = box["css_box"]
            assert isinstance(place, dict)
            icons[place["y"]] = box["text"]
    assert icons == {0: "Open", 30: "Rated A", 60: "", 90: "", 120: "", 150: ""}


@pytest.mark.parametrize("layout", ["split-readers", "unmarked-reader"])
async def test_unsupported_readers_refuse_incomplete_capture(
    layout,
    capture_fixture_url,
    operator_network_settings,
    monkeypatch,
):
    from dataclasses import replace

    settings = operator_network_settings
    browser = replace(settings.browser, scroll_settle_ms=5, max_viewport_sweeps=8)
    monkeypatch.setattr(capture_module, "get_settings", lambda: replace(settings, browser=browser))
    html = (
        "<!doctype html><style>*{box-sizing:border-box}html,body{margin:0;height:100%;overflow:hidden}"
        "main{position:absolute;top:0;width:45%;height:100%;overflow-y:auto}</style>"
        '<main style="left:0">First reader<div style="height:600px"></div>First end</main>'
        '<main style="right:0">Second reader<div style="height:600px"></div>Second end</main>'
    )
    if layout == "unmarked-reader":
        html = (
            "<!doctype html><style>*{box-sizing:border-box}html,body{margin:0;height:100%;overflow:hidden}"
            "#reader{margin-left:25%;width:75%;height:100%;overflow-y:auto}</style>"
            '<div id="reader">Reader top<div style="height:600px"></div>Reader end</div>'
        )
    with pytest.raises(
        RuntimeError, match="unsupported or ambiguous independently scrolling reading panes"
    ):
        await capture_module.capture_tiles(
            CaptureConfig(
                url=capture_fixture_url(html.encode()),
                viewport_width=320,
                viewport_height=240,
                device_scale_factor=1,
                long_side_px=320,
            )
        )
