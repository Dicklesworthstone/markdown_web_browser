"""Actual installed-Chrome/pyvips sweep tests; no CfT pin, DPR-2, or OCR qualification claim."""

from __future__ import annotations

from hashlib import sha256
from importlib import metadata
from pathlib import Path
from typing import AsyncIterator

import pyvips
import pytest
from playwright.async_api import BrowserContext, async_playwright

import app.capture as capture_module
from app.blocklist import BlocklistConfig
from app.capture import CaptureConfig, _perform_viewport_sweeps
from app.settings import WarningSettings

COLORS = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]


@pytest.fixture
async def browser_context(record_property) -> AsyncIterator[BrowserContext]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=True)
        record_property("browser_build", browser.version)
        record_property("browser_channel", "installed chrome; pin not qualified")
        record_property("browser_transport", "native Playwright launch")
        record_property("playwright_version", metadata.version("playwright"))
        context = await browser.new_context(
            viewport={"width": 320, "height": 240},
            device_scale_factor=1,
            color_scheme="light",
            reduced_motion="reduce",
        )
        try:
            yield context
        finally:
            await context.close()
            await browser.close()


@pytest.mark.parametrize(
    "document_height,max_steps,expected_offsets",
    [
        (120, 10, [0]),
        (960, 10, [0, 180, 360, 540, 720]),
        (960, 2, [0, 180]),
        (430, 2, [0, 180]),
    ],
)
async def test_real_viewport_sweeps_reach_content_and_obey_budget(
    browser_context: BrowserContext,
    tmp_path: Path,
    document_height: int,
    max_steps: int,
    expected_offsets: list[int],
) -> None:
    sections = []
    for index, start in enumerate(range(0, document_height, 240)):
        red, green, blue = COLORS[index]
        height = min(240, document_height - start)
        sections.append(
            f'<section style="height:{height}px;background:rgb({red},{green},{blue})">'
            f"band-{index}</section>"
        )
    fixture = tmp_path / "bands.html"
    fixture.write_text(
        '<html><body style="margin:0">' + "".join(sections) + "</body></html>", encoding="utf-8"
    )
    result = await _perform_viewport_sweeps(
        browser_context,
        CaptureConfig(
            url=fixture.as_uri(), viewport_width=320, viewport_height=240, device_scale_factor=1
        ),
        viewport_overlap_px=60,
        tile_overlap_px=60,
        target_long_side_px=1288,
        settle_ms=10,
        max_steps=max_steps,
        mask_selectors=[],
        shrink_retry_limit=1,
        blocklist_config=BlocklistConfig("fixture-v1", (), {}),
        warning_settings=WarningSettings(2, 2, 1, 0.5),
    )
    tiles, stats, user_agent, hits, warnings, dom, failures, markers = result
    assert [tile.viewport_y_offset for tile in tiles] == expected_offsets
    assert [tile.index for tile in tiles] == list(range(len(expected_offsets)))
    assert stats.sweep_count == len(expected_offsets)
    assert stats.truncated_by_max_steps == (expected_offsets[-1] + 240 < document_height)
    assert stats.total_scroll_height == max(240, document_height)
    assert stats.shrink_events == 0
    assert stats.retry_attempts == 0
    assert stats.overlap_pairs == len(expected_offsets) - 1
    assert hits == {}
    assert failures == []
    assert dom is not None and b"band-0" in dom
    assert "Chrome/" in user_agent  # the browser reports its own User-Agent
    assert {(marker["tile_index"], marker["position"]) for marker in markers} == {
        *((index, "bottom") for index in range(len(tiles))),
        *((index, "top") for index in range(1, len(tiles))),
    }
    assert len(markers) == 2 * len(tiles) - 1
    assert all(warning.code != "scroll-shrink" for warning in warnings)
    for tile, offset in zip(tiles, expected_offsets, strict=True):
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert (image.width, image.height) == (320, 240)
        assert (tile.width, tile.height, tile.scale) == (320, 240, 1.0)
        assert tile.sha256 == sha256(tile.png_bytes).hexdigest()
        assert image.getpoint(220, 90)[:3] == list(COLORS[(offset + 90) // 240])


async def test_real_scroll_snap_uses_observed_offsets_without_inventing_overlap(
    browser_context: BrowserContext,
    tmp_path: Path,
) -> None:
    fixture = tmp_path / "snapped-bands.html"
    fixture.write_text(
        "<html><head><style>html{scroll-snap-type:y mandatory}"
        "body{margin:0}section{height:240px;scroll-snap-align:start}</style></head><body>"
        + "".join(
            f'<section style="background:rgb({red},{green},{blue})">'
            f'<p style="margin:0">Snap section {index}</p></section>'
            for index, (red, green, blue) in enumerate(COLORS)
        )
        + "</body></html>",
        encoding="utf-8",
    )
    artifacts: dict = {}
    tiles, stats, *_ = await _perform_viewport_sweeps(
        browser_context,
        CaptureConfig(
            url=fixture.as_uri(), viewport_width=320, viewport_height=240, device_scale_factor=1
        ),
        viewport_overlap_px=60,
        tile_overlap_px=60,
        target_long_side_px=1288,
        settle_ms=10,
        max_steps=10,
        mask_selectors=[],
        shrink_retry_limit=1,
        blocklist_config=BlocklistConfig("fixture-v1", (), {}),
        warning_settings=WarningSettings(2, 2, 1, 0.5),
        _artifacts_out=artifacts,
    )
    assert [tile.viewport_y_offset for tile in tiles] == [0, 240, 480, 720]
    assert [tile.source_y_offset for tile in tiles] == [0, 240, 480, 720]
    assert stats.sweep_count == 4 and not stats.truncated_by_max_steps
    assert stats.overlap_pairs == 0
    for index, tile in enumerate(tiles):
        image = pyvips.Image.new_from_buffer(tile.png_bytes, "")
        assert image.getpoint(220, 90)[:3] == list(COLORS[index])
        observed = next(
            box for box in artifacts["dom_overlay"] if box["text"] == f"Snap section {index}"
        )
        assert observed["viewport_y_offset"] == tile.viewport_y_offset
        assert observed["css_box"]["y"] == tile.source_y_offset
    for previous, current in zip(tiles, tiles[1:]):
        assert previous.bottom_overlap_px == current.top_overlap_px == 0
        assert current.seam_top_hash is None


async def test_sweeps_retain_observed_link_targets_after_base_and_dom_change(
    browser_context: BrowserContext,
    tmp_path: Path,
) -> None:
    fixture = tmp_path / "recycled-links.html"
    fixture.write_text(
        '<html><head><base href="https://example.org/early/"></head>'
        '<body style="margin:0;height:480px">'
        '<div id="panel" style="position:fixed;top:16px;left:16px">'
        '<a href="guide" rel="nofollow" target="_blank">Read more</a> '
        '<a href="other" rel="nofollow" target="_blank">Read more</a>'
        '<a href="icon" style="display:block;width:24px;height:24px">'
        '<svg width="24" height="24"><circle cx="12" cy="12" r="10" /></svg></a></div>'
        '<script>addEventListener("scroll", () => {'
        "if (scrollY <= 0) return;"
        'document.querySelector("base").href = "https://example.org/later/";'
        'document.getElementById("panel").innerHTML = '
        '\'<a href="guide" rel="nofollow" target="_blank">Read more</a>\';'
        "});</script></body></html>",
        encoding="utf-8",
    )
    artifacts: dict = {}
    await _perform_viewport_sweeps(
        browser_context,
        CaptureConfig(
            url=fixture.as_uri(),
            viewport_width=320,
            viewport_height=240,
            device_scale_factor=1,
        ),
        viewport_overlap_px=60,
        tile_overlap_px=60,
        target_long_side_px=1288,
        settle_ms=10,
        max_steps=10,
        mask_selectors=[],
        shrink_retry_limit=1,
        blocklist_config=BlocklistConfig("fixture-v1", (), {}),
        warning_settings=WarningSettings(2, 2, 1, 0.5),
        _artifacts_out=artifacts,
    )
    anchors = [
        item for item in artifacts["dom_overlay"] if item["tag"] == "a" and item["href"] == "guide"
    ]
    assert {item["resolved_href"] for item in anchors} == {
        "https://example.org/early/guide",
        "https://example.org/later/guide",
    }
    assert all(item["href"] == "guide" for item in anchors)
    assert all(item["document_url"] == fixture.as_uri() for item in anchors)
    assert all(item["rel"] == "nofollow" and item["target"] == "_blank" for item in anchors)
    icons = [item for item in artifacts["dom_overlay"] if item["href"] == "icon"]
    assert len(icons) == 1 and icons[0]["text"] == ""
    assert icons[0]["resolved_href"] == "https://example.org/early/icon"
    same_label = [item for item in artifacts["dom_overlay"] if item["href"] == "other"]
    assert len(same_label) == 1 and same_label[0]["text"] == "Read more"
    assert same_label[0]["css_box"]["y"] == anchors[0]["css_box"]["y"]
    assert same_label[0]["resolved_href"] == "https://example.org/early/other"
    assert artifacts["document_url"] == fixture.as_uri()


HEADER = "left:0;right:0;top:0;height:110px;background:rgb(0,0,255)"
NOTICE = "left:0;right:0;bottom:0;height:150px;background:rgb(0,0,255)"
FROM_100 = "<script>onscroll = () => { bar.hidden = scrollY <= 100 }</script>"
BARS = {
    "header": f'<div style="position:fixed;{HEADER}">Harbour</div>',
    "sticky": f'<div style="position:sticky;{HEADER}">Harbour</div>',
    "notice": f'<div style="position:fixed;{NOTICE}">We value your privacy</div>',
    "short": f'<div style="position:fixed;{NOTICE}">We value your privacy</div>',
    "corner": f'<div style="position:fixed;{NOTICE};right:200px">We value your privacy</div>',
    "fading": f'<div style="position:fixed;{NOTICE};transition:all .3s">We value your privacy</div>',
    "fading inside": '<div style="position:fixed;left:0;right:0;bottom:0">'
    f'<p style="margin:0;{NOTICE};transition:all .3s">We value your privacy</p></div>',
    "holder": f'<div style="position:fixed;inset:0;pointer-events:none"><p style="position:absolute;margin:0;{NOTICE}">Hi</p></div>',
    "late header": f'<div id="bar" hidden style="position:fixed;{HEADER}">Harbour</div>{FROM_100}',
    "late notice": f'<div id="bar" hidden style="position:fixed;{NOTICE}">We value your privacy</div>{FROM_100}',
    "component": f'<site-bar><template shadowrootmode="open"><div style="position:fixed;{NOTICE}">Privacy</div></template></site-bar>',
    "changing": f'<div id="bar" style="position:fixed;{HEADER}">0</div>'
    "<script>onscroll = () => { bar.textContent = scrollY }</script>",
}


async def _capture_rows(context: BrowserContext, fixture: Path, bar: str, count: int):
    """Colored rows with a line of text each, and something that stays on screen."""
    rows = "".join(
        f'<p style="margin:0;height:40px;background:rgb({250 - 5 * n},{5 * n},90)">Row {n}</p>'
        for n in range(count)
    )
    fixture.write_text(
        f'<!doctype html><body style="margin:0;font:20px/40px sans-serif;color:transparent">{bar}{rows}',
        encoding="utf-8",
    )
    artifacts: dict = {}
    assert context.browser
    async with await context.browser.new_context(viewport={"width": 320, "height": 400}) as larger:
        result = await _perform_viewport_sweeps(
            larger,
            CaptureConfig(
                url=fixture.as_uri(), viewport_width=320, viewport_height=400, device_scale_factor=1
            ),
            viewport_overlap_px=60,
            tile_overlap_px=60,
            target_long_side_px=1288,
            settle_ms=10,
            max_steps=20,
            mask_selectors=[],
            shrink_retry_limit=1,
            blocklist_config=BlocklistConfig("fixture-v1", (), {}),
            warning_settings=WarningSettings(2, 2, 1, 0.5),
            _artifacts_out=artifacts,
        )
    columns = [
        [tuple(image.getpoint(40, y)[:3]) for y in range(image.height)]
        for image in (
            pyvips.Image.new_from_buffer(tile.png_bytes, "").copy_memory() for tile in result[0]
        )
    ]
    return result, columns, artifacts


@pytest.mark.parametrize("kind", BARS)
async def test_no_line_stays_hidden_behind_a_bar(
    browser_context: BrowserContext, tmp_path: Path, kind: str
) -> None:
    count = 10 if kind == "short" else 40
    result, columns, artifacts = await _capture_rows(
        browser_context, tmp_path / "bars.html", BARS[kind], count
    )
    # At the top of the page, nobody can see what a fixed header covers.
    first = 3 if kind in {"header", "changing"} else 0
    for n in range(first, count):
        line = [(250 - 5 * n, 5 * n, 90)] * 20
        assert any(column[y : y + 20] == line for column in columns for y in range(len(column))), (
            f"Row {n}"
        )
    size = 150 if BARS[kind].count("bottom:0") else 110
    shown = [column.count((0, 0, 255)) for column in columns]
    if kind == "changing":  # The last screenshot only gives the rows that are still missing.
        assert shown == [size] * (len(columns) - 1) + [0]
    else:
        assert [part for part in shown if part] == [size], shown
    warnings, markup = result[4], result[5]
    assert "text-covered" not in {warning.code for warning in warnings}
    assert markup and b"data-mdwb-shown" not in markup
    # What was hidden isn't found at its later places either.
    bars = [
        box
        for box in artifacts["dom_overlay"]
        if "privacy" in str(box["text"]).lower() or box["text"] == "Harbour"
    ]
    assert len({box["viewport_y_offset"] for box in bars}) == (kind not in {"holder", "changing"})


STICKY = f'<div id="bar" style="position:sticky;{HEADER}">Harbour</div>'
SMALLER = "bar.style.height = scrollY > 0 ? '40px' : '110px'"
CHANGING_BARS = {
    "smaller": (STICKY + f"<script>onscroll = () => {{ {SMALLER} }}</script>", 110),
    "margins": (
        STICKY
        + '<h2 style="height:40px;margin:30px 0">Timetable</h2>'
        + f"<script>onscroll = () => {{ {SMALLER} }}</script>",
        210,
    ),
    "animated": (
        STICKY.replace("height:", "transition:all .2s;height:")
        + f"<script>onscroll = () => {{ {SMALLER} }}</script>",
        110,
    ),
    "fixed": (
        STICKY.replace("position:sticky;", "")
        + "<script>onscroll = () => { bar.style.position = scrollY > 0 ? 'fixed' : 'static' }</script>",
        110,
    ),
    "gone": (STICKY + "<script>onscroll = () => { bar.hidden = scrollY > 0 }</script>", 110),
    "removed": (
        STICKY
        + "<script>const bar1 = bar; onscroll = () => { scrollY > 0 ? bar1.remove() : document.body.prepend(bar1) }</script>",
        110,
    ),
    "last": (
        "<script>onload = () => { document.body.insertAdjacentHTML('beforeend', "
        '\'<button id="up" style="position:sticky;bottom:0;display:block;height:60px">Up</button>\');'
        "onscroll = () => { up.style.display = scrollY > 1000 ? 'none' : 'block' } }</script>",
        0,
    ),
    "several parts": (
        '<div id="menu" style="height:62px">Menu</div><div id="logo" style="height:48px">Harbour</div>'
        "<script>onscroll = () => { const down = scrollY > 0; menu.style.position = down ? 'fixed' : 'static';"
        "document.body.style.paddingTop = down ? '62px' : 0; logo.style.height = down ? '39px' : '48px' }</script>",
        110,
    ),
    "advertisement": (
        "<div id=\"ad\"></div><script>onscroll = () => { ad.style.height = '160px' }</script>",
        0,
    ),
    "advertisements beside the text": (
        '<style>#side { float: right; width: 60px } #side div { height: 9px }</style><div id="side"></div><div id="ad"></div>'
        "<script>side.innerHTML = '<div><div>.</div></div>'.repeat(150); onscroll = () => { ad.style.height = '29px' }</script>",
        0,
    ),
    "something else replaced": (
        '<div id="ad"></div><script>onload = () => { document.body.insertAdjacentHTML(\'beforeend\', \'<div id="slot" style="height:90px"></div>\');'
        "onscroll = () => { onscroll = null; ad.style.height = '160px'; slot.replaceWith(slot.cloneNode()) } }</script>",
        0,
    ),
    "same height": (
        '<div id="ad"></div><script>onload = () => { document.body.insertAdjacentHTML(\'beforeend\', \'<div id="end" style="height:300px"></div>\');'
        "onscroll = () => { ad.style.height = '160px'; end.style.height = '140px' } }</script>",
        0,
    ),
    "empty end": (
        "<script>onload = () => { document.body.insertAdjacentHTML('beforeend', '<div id=\"end\" style=\"height:180px\"></div>');"
        "const { end } = window; onscroll = () => { if (scrollY > 1370) end.remove() } }</script>",
        0,
    ),
    "text slides in": (
        "<script>onload = () => { const rows = [...document.querySelectorAll('p')].slice(10);"
        "for (const row of rows) row.style.transform = 'translateY(30px)';"
        "onscroll = () => { for (const row of rows) row.style.transform = '' } }</script>",
        0,
    ),
    "a small box scrolls": (
        "<script>onload = () => { document.querySelectorAll('p')[10].innerHTML = '<span id=\"news\" style=\"display:block;height:20px;overflow:hidden\">'"
        "+ '<b style=\"display:block;height:20px\"></b>'.repeat(20) + '</span>'; onscroll = () => { news.scrollTop = 30 } }</script>",
        0,
    ),
}


def _row_places(result, columns, count: int) -> dict[int, set[int]]:
    """Where each row begins on the page, according to the screenshots that show it whole."""
    places: dict[int, set[int]] = {}
    for tile, column in zip(result[0], columns, strict=True):
        for n in range(count):
            line = [(250 - 5 * n, 5 * n, 90)] * 40
            places.setdefault(n, set()).update(
                round(tile.source_y_offset + y)
                for y in range(len(column))
                if column[y : y + 40] == line
            )
    return places


@pytest.mark.parametrize("kind", CHANGING_BARS)
async def test_rows_keep_their_places_when_the_page_moves_them(
    browser_context: BrowserContext, tmp_path: Path, kind: str
) -> None:
    bar, start = CHANGING_BARS[kind]
    result, columns, _artifacts = await _capture_rows(
        browser_context, tmp_path / "moves.html", bar, 40
    )
    assert _row_places(result, columns, 40) == {n: {start + 40 * n} for n in range(40)}
    assert result[1].shrink_events == 0
    assert result[1].overlap_pairs and result[1].overlap_match_ratio == 1.0
    assert result[5] and b"margin-top" not in result[5]


@pytest.mark.parametrize("anchor", ["auto", "none"])
async def test_a_page_can_move_its_rows_while_the_screenshot_is_taken(
    browser_context: BrowserContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, anchor: str
) -> None:
    harvest = capture_module._harvest_viewport_dom_overlay

    async def loads_an_advertisement(page, **options):
        boxes = await harvest(page, **options)
        if options["y_offset"] > 0:
            await page.evaluate("""() => new Promise((done) => {
              ad.style.height = '160px';
              requestAnimationFrame(() => requestAnimationFrame(done));
            })""")
        return boxes

    monkeypatch.setattr(capture_module, "_harvest_viewport_dom_overlay", loads_an_advertisement)
    page = f'<style>html {{ overflow-anchor: {anchor} }}</style><div id="ad"></div>'
    result, columns, artifacts = await _capture_rows(
        browser_context, tmp_path / "ad.html", page, 40
    )
    assert _row_places(result, columns, 40) == {n: {40 * n} for n in range(40)}
    rows = [
        (int(box["text"][4:]), box["css_box"]["y"])
        for box in artifacts["dom_overlay"]
        if box["text"].startswith("Row ")
    ]
    assert {n for n, _ in rows} == set(range(40))
    assert all(abs(y - 40 * n) < 20 for n, y in rows)


async def test_new_text_at_the_seam_is_not_skipped(
    browser_context: BrowserContext, tmp_path: Path
) -> None:
    """The first screenshot ends with row 9; what appears before row 10 has to be in the next one."""
    script = """<script>onscroll = () => {
      onscroll = null;
      const added = document.createElement('p');
      added.style.cssText = 'margin:0;height:40px;background:rgb(0,200,200)';
      document.querySelectorAll('p')[10].before(added);
    }</script>"""
    result, columns, _artifacts = await _capture_rows(
        browser_context, tmp_path / "new.html", script, 40
    )
    assert _row_places(result, columns, 40) == {n: {40 * n + 40 * (n > 9)} for n in range(40)}
    assert any(column.count((0, 200, 200)) == 40 for column in columns)


@pytest.mark.parametrize(
    ("change", "less"), [("remove()", 40), ("style.setProperty('height', '20px')", 20)]
)
async def test_a_page_that_loses_text_starts_again_even_if_its_header_shrinks(
    browser_context: BrowserContext, tmp_path: Path, change: str, less: int
) -> None:
    bar = (
        STICKY
        + f"<script>let lost; onscroll = () => {{ {SMALLER}; (lost ??= document.querySelectorAll('p')[30]).{change} }}</script>"
    )
    result, columns, _artifacts = await _capture_rows(
        browser_context, tmp_path / "loses.html", bar, 40
    )
    assert result[1].shrink_events == 1
    assert _row_places(result, columns, 40) == {
        n: {110 + 40 * n - less * (n > 30)} if n != 30 else set() for n in range(40)
    }


async def test_what_is_behind_a_dialog_stays_hidden_and_is_reported(
    browser_context: BrowserContext, tmp_path: Path
) -> None:
    dialog = '<div style="position:fixed;inset:0 0 100px 0;background:rgb(0,0,255)">Sign in</div>'
    result, columns, _artifacts = await _capture_rows(
        browser_context, tmp_path / "dialog.html", dialog, 20
    )
    assert all(column.count((0, 0, 255)) for column in columns)
    [warning] = [warning for warning in result[4] if warning.code == "text-covered"]
    assert warning.count == result[1].sweep_count == 3


@pytest.mark.parametrize("masked", [False, True])
async def test_screenshot_mask_changes_pixels_without_hiding_surrounding_content(
    browser_context: BrowserContext, tmp_path: Path, masked: bool
) -> None:
    fixture = tmp_path / "masked.html"
    fixture.write_text(
        '<html><body style="margin:0;height:240px;background:rgb(255,0,0)">'
        '<div id="volatile" style="position:fixed;left:50px;top:50px;'
        'width:100px;height:100px;background:rgb(0,0,255)"></div></body></html>',
        encoding="utf-8",
    )
    tiles, stats, *_ = await _perform_viewport_sweeps(
        browser_context,
        CaptureConfig(
            url=fixture.as_uri(), viewport_width=320, viewport_height=240, device_scale_factor=1
        ),
        viewport_overlap_px=60,
        tile_overlap_px=60,
        target_long_side_px=1288,
        settle_ms=10,
        max_steps=2,
        mask_selectors=["#volatile"] if masked else [],
        shrink_retry_limit=1,
        blocklist_config=BlocklistConfig("fixture-v1", (), {}),
        warning_settings=WarningSettings(2, 2, 1, 0.5),
    )
    assert stats.sweep_count == 1
    assert len(tiles) == 1
    image = pyvips.Image.new_from_buffer(tiles[0].png_bytes, "")
    assert image.getpoint(100, 100)[:3] == ([255, 0, 255] if masked else [0, 0, 255])
    assert image.getpoint(220, 100)[:3] == [255, 0, 0]
