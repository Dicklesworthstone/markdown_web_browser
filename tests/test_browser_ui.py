"""Actual browser/renderer contracts with a deterministic HTTP API fixture.

The fixture controls OCR output and job timing; it proves UI behavior, not OCR
quality or production capture readiness. All shipped renderer assets are loaded.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import shutil
import subprocess
import threading
import socket
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TypedDict
from urllib.parse import parse_qs, urljoin, urlparse

import pytest
import uvicorn
from PIL import Image, ImageDraw
from playwright.async_api import Browser, Page, Playwright, async_playwright, expect

from app import main, jobs
from app.auth import AUTH_CONTEXT, authenticate, claim_resource, create_api_key
from app.capture import _launch_browser
from app.crawler import CrawlConfig, CrawlOrchestrator, RobotsChecker
from app.crawl_store import CrawlStore
from app.jobs import JobManager
from app.profiles import import_profile
from app.schemas import JobCreateRequest
from app.settings import get_settings
from app.stitch import stitch_markdown
from app.store import StorageConfig, Store
from app.tiler import TileSlice
from tests.test_agent_surfaces import _publish_source_fixture

WEB_ROOT = Path(__file__).resolve().parents[1] / "web"
PAYLOAD = """# Safe content

- [x] Done task
- [ ] Pending task

[safe](https://example.org/guide) [script](javascript:window.auditMarker=1)
[vb](vbscript:window.auditMarker=2) [data](data:text/html;base64,PHNjcmlwdD4=)
[text message](sms:+15550100) ![inline](data:image/gif;base64,R0lGODlhAQABAAAAACw=)

<img src="bad" onerror="window.auditMarker=3">
<svg><a xlink:href="javascript:window.auditMarker=4">svg link</a></svg>
<iframe srcdoc="<script>window.auditMarker=5</script>"></iframe>
<p onclick="window.auditMarker=6">event handler</p>
<math><mtext><table><mglyph><style><!--</style><img title="--><img src=bad onerror=window.auditMarker=7>"></table></mtext></math>
<table><tr><th>Invoice</th></tr><tr><td>42</td></tr></table>
<math><mi>x</mi><mo>=</mo><mn>42</mn></math>

```html
<script>window.auditMarker=8</script>
```
"""


class UIState(TypedDict):
    requests: list[dict]
    idempotency_keys: list[str | None]
    admissions: dict[tuple[str | None, str], tuple[dict, str]]
    jobs: dict[str, str]
    markdown: str
    demo_event: str
    fail_next: bool
    slow_started: threading.Event
    release_slow: threading.Event
    event_requests: list[str]
    event_responses: list[tuple[int, list[dict]]]
    profiles: dict[str, dict[str, dict]]
    profile_requests: list[dict]
    profile_owner: str | None
    auth_required: bool


@pytest.fixture
def ui_server():
    state: UIState = {
        "requests": [],
        "idempotency_keys": [],
        "admissions": {},
        "jobs": {},
        "markdown": PAYLOAD,
        "demo_event": "raw",
        "fail_next": False,
        "slow_started": threading.Event(),
        "release_slow": threading.Event(),
        "event_requests": [],
        "event_responses": [],
        "profiles": {"alice": {}, "bob": {}},
        "profile_requests": [],
        "profile_owner": "alice",
        "auth_required": False,
    }

    class Handler(BaseHTTPRequestHandler):
        def send(self, body, kind="application/json", status=200):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                # Superseding navigation intentionally aborts the old request.
                pass

        def do_POST(self):
            if urlparse(self.path).path == "/auth/session":
                state["profile_owner"] = (
                    "bob" if self.headers.get("X-API-Key") == "bob-key" else "alice"
                )
                self.send('{"ok":true}')
                return
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            state["requests"].append(body)
            key = self.headers.get("Idempotency-Key")
            state["idempotency_keys"].append(key)
            scope = (state["profile_owner"], key) if key else None
            previous = state["admissions"].get(scope) if scope is not None else None
            if previous is not None:
                if previous[0] != body:
                    self.send('{"detail":"Idempotency conflict"}', status=409)
                    return
                job_id = previous[1]
            else:
                job_id = str(len(state["jobs"]) + 1)
                state["jobs"][job_id] = body["url"]
                if scope is not None:
                    state["admissions"][scope] = (body, job_id)
            if state["fail_next"]:
                state["fail_next"] = False
                self.send('{"detail":"fixture failure"}', status=503)
            else:
                self.send(json.dumps({"id": job_id}))

        def do_DELETE(self):
            if urlparse(self.path).path == "/auth/session":
                state["profile_owner"] = None
                self.send('{"ok":true}')
            else:
                self.send("missing", status=404)

        def do_PUT(self):
            path = urlparse(self.path).path
            owner = state["profile_owner"]
            if not path.startswith("/profiles/") or owner is None:
                self.send('{"detail":"Unavailable profile"}', status=401 if owner is None else 404)
                return
            profile_id = path.rsplit("/", 1)[1]
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            state["profile_requests"].append({"id": profile_id, "owner": owner, **body})
            profiles = state["profiles"][owner]
            expected = profiles.get(profile_id, {}).get("revision")
            if body.get("expected_revision") != expected:
                self.send('{"detail":"Profile changed"}', status=409)
                return
            storage = body["storage_state"]
            metadata = {
                "id": profile_id,
                "revision": hashlib.sha256(
                    json.dumps(storage, sort_keys=True).encode()
                ).hexdigest(),
                "cookie_count": len(storage.get("cookies", [])),
                "origin_count": len(storage.get("origins", [])),
            }
            profiles[profile_id] = metadata
            self.send(json.dumps(metadata))

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/auth/config":
                self.send(json.dumps({"required": state["auth_required"], "header": "X-API-Key"}))
            elif path == "/profiles":
                owner = state["profile_owner"]
                if owner is None:
                    self.send('{"detail":"Sign in"}', status=401)
                else:
                    self.send(json.dumps({"profiles": list(state["profiles"][owner].values())}))
            elif path in {"/", "/browser"}:
                page = "index.html" if path == "/" else "browser.html"
                self.send((WEB_ROOT / page).read_text(), "text/html")
            elif path.startswith("/static/"):
                file = (WEB_ROOT / path.removeprefix("/static/")).resolve()
                if not file.is_relative_to(WEB_ROOT) or not file.is_file():
                    self.send("missing", status=404)
                    return
                kind = "text/javascript" if file.suffix == ".js" else "text/css"
                self.send(file.read_text(), kind)
            elif path == "/jobs/demo/stream":
                lines = "\n".join(f"data: {line}" for line in state["markdown"].split("\n"))
                self.send(f"event: {state['demo_event']}\n{lines}\n\n", "text/event-stream")
            elif path.endswith("/links.json") or path.endswith("/manifest.json"):
                self.send("[]" if path.endswith("/links.json") else "{}")
            elif path == "/jobs/events-reconnect/events":
                index = len(state["event_requests"])
                state["event_requests"].append(self.path)
                status, entries = (
                    state["event_responses"][index]
                    if index < len(state["event_responses"])
                    else (200, [])
                )
                self.send(
                    "".join(json.dumps(entry) + "\n" for entry in entries),
                    "application/x-ndjson",
                    status,
                )
            elif path.endswith("/events"):
                self.send("", "application/x-ndjson")
            elif path.endswith("/result.md"):
                job_id = path.split("/")[2]
                url = state["jobs"][job_id]
                if "slow" in url:
                    state["slow_started"].set()
                    assert state["release_slow"].wait(10), "test never released old navigation"
                self.send(state["markdown"] + f"\n\nURL: {url}\nJob: {job_id}", "text/markdown")
            elif path.startswith("/jobs/"):
                saved = "saved-copy" in state["jobs"].get(path.split("/")[2], "")
                self.send(
                    json.dumps(
                        {"state": "DONE", "progress": {"done": 3, "total": 3}, "cache_hit": saved}
                    )
                )
            else:
                self.send("missing", status=404)

        def log_message(self, format, *args):
            # HTTP access is asserted in state[requests]; pytest prints failures.
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    state["release_slow"].set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
async def browser_page(ui_server):
    base, _ = ui_server
    async with async_playwright() as playwright:
        browser = await _launch_ui_browser(playwright)
        context = await browser.new_context()
        page = await context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        # CSS/fonts on external CDNs are decorative; all runtime JS is local.
        async def local_only(route):
            if route.request.url.startswith(base):
                await route.continue_()
            else:
                await route.abort()

        await page.route("**/*", local_only)
        await page.goto(base + "/browser")
        await page.wait_for_function("!!window.mdwbBrowser?.elements.goBtn")
        print(
            f"UI contract browser build={browser.version}; OCR=fixture; renderer=marked11+DOMPurify3.4.16"
        )
        yield page, errors
        await context.close()
        await browser.close()


async def _launch_ui_browser(playwright: Playwright) -> Browser:
    """Use the application's configured browser and its actual build checks."""
    settings = get_settings().browser
    browser, channel, transport = await _launch_browser(
        playwright,
        settings.playwright_channel,
        expected_build=settings.cft_version,
        transport=settings.browser_transport,
        executable=settings.cft_executable,
        fontconfig_file=settings.fontconfig_file,
    )
    print(f"UI browser build={browser.version}; channel={channel}; transport={transport}")
    return browser


async def assert_safe_render(page, selector):
    content = page.locator(selector)
    await content.locator("table").filter(has_text="Invoice").wait_for()
    assert await content.locator("table").filter(has_text="Invoice").inner_text() == "Invoice\n42"
    assert await content.locator("math mn").last.text_content() == "42"
    assert await content.locator('a[href="https://example.org/guide"]').count() == 1
    checkboxes = content.locator('input[type="checkbox"]')
    assert await checkboxes.count() == 2
    assert await checkboxes.first.is_checked()
    assert await checkboxes.evaluate_all("items => items.every(input => input.disabled)")
    assert await content.locator("script,iframe,form,style").count() == 0
    assert await content.evaluate(
        "el => [...el.querySelectorAll('*')].every(e => [...e.attributes].every(a => !a.name.startsWith('on'))) "
    )
    assert await content.evaluate(
        "el => [...el.querySelectorAll('*')].every(e => [...e.attributes].filter(a => ['href','src','xlink:href'].includes(a.name)).every(a => ['http:','https:','mailto:','tel:'].includes(new URL(a.value, location.href).protocol)))"
    )
    for label in ("script", "vb", "data"):
        link = content.get_by_text(label, exact=True)
        if await link.count():
            await link.first.click()
    assert await page.evaluate("window.auditMarker || 0") == 0


async def test_rendered_and_raw_views_reject_xss(browser_page, ui_server):
    page, errors = browser_page
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/first')")
    await assert_safe_render(page, "#rendered-content")
    await page.locator("#raw-btn").click()
    raw = page.locator("#raw-content")
    assert "<script>window.auditMarker=8</script>" in await raw.inner_text()
    assert await raw.locator("span.token").count() > 0
    assert await page.evaluate("window.auditMarker || 0") == 0
    assert errors == []


@pytest.mark.parametrize("view", ["/", "/browser"])
async def test_api_key_in_the_address_reaches_no_cookie_or_other_url(browser_page, ui_server, view):
    page, errors = browser_page
    base, state = ui_server
    key = "mdwb_" + "a" * 32
    sent = []
    page.on("request", lambda request: sent.append((request.url, request.headers)))
    await page.goto(f"{base}{view}?api_key={key}")
    if view == "/":
        await assert_safe_render(page, '[data-sse-field="rendered"]')
        assert any(url == f"{base}/jobs/demo/stream" for url, _ in sent)
    else:
        await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/first')")
        await assert_safe_render(page, "#rendered-content")
        assert state["requests"][-1]["url"] == "https://example.com/first"
    assert any(headers.get("x-api-key") == key for _, headers in sent)
    assert [url for url, _ in sent if key in url] == [f"{base}{view}?api_key={key}"]
    assert key not in await page.evaluate("document.cookie")
    assert errors == []


@pytest.mark.parametrize("view", ["/", "/browser"])
async def test_offline_markdown_parser_output_is_sanitized(browser_page, ui_server, view):
    """The dashboard shows results with it; the browser page does when marked is missing."""
    page, errors = browser_page
    base, state = ui_server
    # The inner link ends the image's alt text early and turns its URL into attributes.
    state["markdown"] = "![foo [bar](bad-image)zzz](http://b/onerror=window.auditMarker=9//)"
    state["demo_event"] = "rendered"
    await page.route("**/marked.min.js*", lambda route: route.abort())
    await page.goto(base + view)
    if view == "/browser":
        await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/first')")
    image = page.locator('[data-sse-field="rendered"] img, #rendered-content img')
    await image.wait_for(state="attached")
    assert set(await image.evaluate("image => image.getAttributeNames()")) <= {"src", "alt", "rel"}
    assert await page.evaluate("window.auditMarker || 0") == 0
    assert errors == []


async def test_navigation_cache_refresh_retry_and_keyboard(browser_page, ui_server):
    page, errors = browser_page
    _, state = ui_server
    url_input = page.locator("#url-input")
    await url_input.fill("example.com/first")
    await url_input.press("Enter")
    await page.wait_for_function(
        "window.mdwbBrowser.state.currentJobId === '1' && document.querySelector('#status-text').textContent.includes('Successfully')"
    )
    assert state["requests"] == [{"url": "https://example.com/first", "reuse_cache": True}]
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/second')")
    await page.keyboard.press("Alt+ArrowLeft")
    assert await url_input.input_value() == "https://example.com/first"
    assert await page.evaluate("window.mdwbBrowser.state.currentJobId") == "1"
    await page.keyboard.press("Alt+ArrowRight")
    assert await url_input.input_value() == "https://example.com/second"
    assert len(state["requests"]) == 2
    await page.locator("#refresh-btn").click()
    await page.wait_for_function(
        "document.querySelector('#rendered-content').textContent.includes('Job: 3')"
    )
    assert state["requests"][-1] == {"url": "https://example.com/second", "reuse_cache": False}
    await page.keyboard.press("Control+r")
    await page.wait_for_function(
        "document.querySelector('#rendered-content').textContent.includes('Job: 4')"
    )
    assert state["requests"][-1]["reuse_cache"] is False
    state["fail_next"] = True
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/failure')")
    assert await page.locator("#error-message").inner_text() == '{"detail":"fixture failure"}'
    await page.locator("#retry-btn").click()
    await page.wait_for_function(
        "document.querySelector('#rendered-content').textContent.includes('Job: 5')"
    )
    assert state["requests"][-1] == state["requests"][-2]
    assert state["idempotency_keys"][-1] == state["idempotency_keys"][-2]
    assert len(state["jobs"]) == 5
    assert len(set(state["idempotency_keys"][:4])) == 4
    assert all(state["idempotency_keys"])
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/saved-copy')")
    assert "saved copy, up to 24 hours old" in await page.locator("#status-text").inner_text()
    assert await page.locator("#loading-spinner").is_hidden()
    assert errors == []


async def test_capture_mode_isolated_cache_history_and_retry(browser_page, ui_server):
    page, errors = browser_page
    _, state = ui_server
    mode = page.locator("#capture-mode")
    url = "https://example.com/report.pdf"
    await page.evaluate("url => window.mdwbBrowser.loadUrl(url)", url)
    await mode.select_option("auto")
    await page.evaluate("url => window.mdwbBrowser.loadUrl(url)", url)
    assert state["requests"] == [
        {"url": url, "reuse_cache": True},
        {"url": url, "reuse_cache": True, "capture_mode": "auto"},
    ]
    await page.keyboard.press("Alt+ArrowLeft")
    await expect(mode).to_have_value("screenshot")
    assert await page.evaluate("window.mdwbBrowser.state.currentJobId") == "1"
    await page.keyboard.press("Alt+ArrowRight")
    await expect(mode).to_have_value("auto")
    assert await page.evaluate("window.mdwbBrowser.state.currentJobId") == "2"
    assert len(state["requests"]) == 2
    await mode.select_option("pdf")
    state["fail_next"] = True
    await page.evaluate("url => window.mdwbBrowser.loadUrl(url)", url)
    await mode.select_option("screenshot")
    await page.locator("#retry-btn").click()
    await expect(mode).to_have_value("pdf")
    await expect(page.locator("#rendered-content")).to_contain_text("Job: 3")
    assert state["requests"][-1]["capture_mode"] == "pdf"
    assert state["idempotency_keys"][-1] == state["idempotency_keys"][-2]
    assert errors == []


async def test_ocr_policy_isolated_cache_history_and_retry(browser_page, ui_server):
    page, errors = browser_page
    _, state = ui_server
    policy = page.get_by_role("combobox", name="OCR policy")
    url = "https://example.com/document.pdf"
    await page.locator("#capture-mode").select_option("pdf")
    for value in ("", "tesseract", "focr", "tesseract"):
        await policy.select_option(value)
        await page.evaluate("url => window.mdwbBrowser.loadUrl(url)", url)
    assert [item.get("ocr_policy") for item in state["requests"]] == [None, "tesseract", "focr"]
    await expect(page.locator("#rendered-content")).to_contain_text("Job: 2")
    await page.keyboard.press("Alt+ArrowLeft")
    await expect(policy).to_have_value("focr")
    await expect(page.locator("#rendered-content")).to_contain_text("Job: 3")
    state["fail_next"] = True
    await page.locator("#refresh-btn").click()
    await expect(page.locator("#error-message")).to_contain_text("fixture failure")
    await policy.select_option("")
    await page.locator("#retry-btn").click()
    await expect(policy).to_have_value("focr")
    await expect(page.locator("#rendered-content")).to_contain_text("Job: 4")
    assert (
        state["requests"][-1]
        == state["requests"][-2]
        == {
            "url": url,
            "reuse_cache": False,
            "capture_mode": "pdf",
            "ocr_policy": "focr",
        }
    )
    assert state["idempotency_keys"][-1] == state["idempotency_keys"][-2]
    assert errors == []


async def test_browser_reprocess_recovers_lost_receipt_without_live_recapture(
    browser_page, ui_server
):
    page, errors = browser_page
    _, state = ui_server
    url = "https://example.com/report.pdf"
    await page.locator("#capture-mode").select_option("pdf")
    await page.evaluate("url => window.mdwbBrowser.loadUrl(url)", url)
    calls = []

    async def reprocess(route):
        calls.append((route.request.headers.get("idempotency-key"), route.request.post_data_json))
        state["jobs"]["second"] = url
        if len(calls) == 1:
            return await route.fulfill(status=503, json={"detail": "Lost response"})
        await route.fulfill(
            status=202,
            json={
                "original_job_id": "1",
                "new_job_id": "second",
                "url": url,
                "state": "QUEUED",
                "source_checkpoint_sha256": "3" * 64,
            },
        )

    await page.route("**/jobs/1/reprocess", reprocess)
    await page.locator("#reprocess-btn").click()
    await page.locator("#reprocess-cancel").click()
    assert not calls
    await page.locator("#reprocess-btn").click()
    await page.locator("#reprocess-policy").select_option("tesseract")
    await page.get_by_role("button", name="Read saved images").click()
    await expect(page.locator("#error-message")).to_contain_text("Lost response")
    await page.locator("#ocr-policy").select_option("luna")
    await page.locator("#retry-btn").click()
    content = page.locator("#rendered-content")
    await expect(content).to_contain_text("Job: second")
    assert calls[0] == calls[1] and calls[0][0] and calls[0][1] == {"ocr_policy": "tesseract"}
    await expect(page.locator("#ocr-policy")).to_have_value("tesseract")
    await page.locator("#back-btn").click()
    await expect(content).to_contain_text("Job: 1")
    await page.locator("#forward-btn").click()
    await expect(content).to_contain_text("Job: second")
    assert len(calls) == 2 and len(state["requests"]) == 1
    assert errors == []


async def test_saved_versions_preserve_job_and_policy_until_refresh(browser_page, ui_server):
    page, errors = browser_page
    _, state = ui_server
    url = "https://example.com/report.pdf"
    jobs = [{"id": f"old-{i}", "url": url, "state": "DONE"} for i in range(11)]
    state["jobs"].update({job["id"]: url for job in jobs})
    seen = []

    async def versions(route):
        params = parse_qs(urlparse(route.request.url).query)
        seen.append(params)
        offset = int(params["offset"][0])
        await route.fulfill(json={"items": jobs[offset : offset + 10], "total": len(jobs)})

    await page.route("**/jobs?*", versions)
    await page.route(
        "**/jobs/old-0/manifest.json", lambda route: route.fulfill(json={"backend_id": "focr"})
    )
    await page.route(
        "**/jobs/old-10/manifest.json",
        lambda route: route.fulfill(
            json={"request_options": {"capture_mode": "pdf", "ocr_policy": "Tesseract"}}
        ),
    )
    await page.evaluate("url => window.mdwbBrowser.loadUrl(url)", url)
    await page.locator("#saved-btn").click()
    await page.locator("#saved-results .saved-open").first.click()
    content = page.locator("#rendered-content")
    await expect(content).to_contain_text("Job: old-0")
    await page.locator("#saved-btn").click()
    await page.get_by_label("URL contains").fill("example.com/report")
    await page.get_by_label("Exact tag").fill("work & notes")
    async with page.expect_response("**/jobs?*tag=*"):
        await page.get_by_role("button", name="Search", exact=True).click()
    await page.locator("#saved-next").click()
    await expect(page.locator("#saved-status")).to_have_text("11–11 of 11")
    assert seen[-1] == {
        "state": ["DONE"],
        "offset": ["10"],
        "limit": ["10"],
        "url_contains": ["example.com/report"],
        "tag": ["work & notes"],
    }
    await page.route("**/jobs/old-10/result.md", lambda route: route.fulfill(status=404), times=1)
    await page.locator("#saved-results .saved-open").click()
    await expect(page.locator("#error-title")).to_contain_text("Could not open saved capture")
    await expect(page.locator("#download-md-btn")).to_be_disabled()
    await page.locator("#retry-btn").click()
    await expect(content).to_contain_text("Job: old-10")
    await page.keyboard.press("Alt+ArrowLeft")
    await expect(content).to_contain_text("Job: old-0")
    await expect(page.locator("#ocr-policy")).to_have_value("focr")
    await page.keyboard.press("Alt+ArrowRight")
    await expect(content).to_contain_text("Job: old-10")
    await expect(page.locator("#capture-mode")).to_have_value("pdf")
    await expect(page.locator("#ocr-policy")).to_have_value("tesseract")
    assert len(state["requests"]) == 1
    await page.locator("#refresh-btn").click()
    await expect(content).to_contain_text("Job: 13")
    assert state["requests"][-1] == {
        "url": url,
        "reuse_cache": False,
        "capture_mode": "pdf",
        "ocr_policy": "tesseract",
    }
    assert errors == []


async def test_dashboard_forwards_explicit_pdf_mode(browser_page, ui_server):
    page, errors = browser_page
    base, state = ui_server
    await page.goto(base + "/")
    await page.locator("#capture-mode").select_option("pdf")
    await page.locator("#job-url").fill("https://example.com/download")
    await page.locator("#run-job").click()
    await expect(page.locator("[data-run-status]")).to_contain_text("submitted")
    assert state["requests"][-1]["capture_mode"] == "pdf"
    assert errors == []


def _profile_upload(secret="profile-secret-7319"):
    state = {
        "cookies": [
            {
                "name": "session",
                "value": secret,
                "domain": ".example.com",
                "path": "/",
                "expires": -1,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [
            {
                "origin": "https://example.com",
                "localStorage": [{"name": "token", "value": secret}],
            }
        ],
    }
    return state, {
        "name": "login.json",
        "mimeType": "application/json",
        "buffer": json.dumps(state).encode(),
    }


@pytest.mark.parametrize("view", ["/", "/browser"])
async def test_saved_login_import_named_default_reaches_capture_without_secret_echo(
    browser_page, ui_server, view
):
    """Authored storage state and API responses; this asserts native UI behavior only."""
    page, errors = browser_page
    base, state = ui_server
    await page.goto(base + view)
    profile = page.locator("#profile")
    await expect(profile).to_be_enabled()
    await page.locator("summary").filter(has_text="Import saved login").click()
    await page.get_by_label("Profile name", exact=True).fill("default")
    storage, upload = _profile_upload()
    await page.get_by_label("Storage-state file", exact=True).set_input_files(upload)
    await page.get_by_role("button", name="Import login", exact=True).click()
    await expect(profile).to_have_value("default")
    await expect(page.locator(".profile-message")).to_have_text("Saved login default imported.")
    assert state["profile_requests"] == [
        {
            "id": "default",
            "owner": "alice",
            "storage_state": storage,
            "expected_revision": None,
        }
    ]
    assert (
        await page.get_by_label("Storage-state file", exact=True).evaluate("el => el.files.length")
        == 0
    )
    assert "profile-secret-7319" not in await page.content()
    assert not await page.evaluate(
        "Object.values(localStorage).concat(Object.values(sessionStorage)).some(value => value.includes('profile-secret-7319'))"
    )
    if view == "/browser":
        await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/profile')")
        await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/profile')")
        assert len(state["requests"]) == 2, (
            "Profile captures must let the server check the saved revision"
        )
        assert all(request["profile_id"] == "default" for request in state["requests"])
        await page.locator("#export-preview-frame").evaluate(
            "el => el.srcdoc = '<p>Old export</p>'"
        )
        await profile.select_option("")
        assert await page.evaluate("window.mdwbBrowser.state.cache.size") == 0
        assert await page.evaluate("window.mdwbBrowser.state.currentJobId") is None
        assert await page.evaluate("window.mdwbBrowser.state.currentMarkdown") is None
        await expect(page.locator("#rendered-content")).to_have_text("")
        await expect(page.locator("#raw-content")).to_have_text("")
        assert await page.locator("#export-preview-frame").evaluate("el => el.srcdoc") == ""
        await expect(page.locator("#preview-html-btn")).to_be_disabled()
        await expect(page.locator("#export-pdf-btn")).to_be_disabled()
    else:
        await page.locator("#job-url").fill("https://example.com/profile")
        await page.locator("#run-job").click()
        await expect(page.locator("[data-run-status]")).to_contain_text("submitted")
        assert state["requests"][-1]["profile_id"] == "default"
    assert errors == []


async def test_saved_login_replacement_requires_reviewed_revision(browser_page, ui_server):
    page, errors = browser_page
    _, state = ui_server
    metadata = {"id": "research", "revision": "a" * 64, "cookie_count": 1, "origin_count": 1}
    state["profiles"]["alice"]["research"] = metadata
    await page.get_by_role("button", name="Refresh profiles", exact=True).click()
    await expect(page.locator("#profile option[value=research]")).to_have_count(1)
    await page.locator("#profile").select_option("research")
    await page.locator("summary").filter(has_text="Import saved login").click()
    _, upload = _profile_upload()
    await page.get_by_label("Storage-state file", exact=True).set_input_files(upload)
    state["profiles"]["alice"]["research"] = {**metadata, "revision": "b" * 64}
    await page.get_by_role("button", name="Import login", exact=True).click()
    await expect(page.locator(".profile-message")).to_contain_text("This profile changed")
    assert len(state["profile_requests"]) == 1
    assert state["profile_requests"][0]["expected_revision"] == "a" * 64
    assert state["profiles"]["alice"]["research"]["revision"] == "b" * 64
    assert (
        await page.get_by_label("Storage-state file", exact=True).evaluate("el => el.files.length")
        == 1
    )
    await page.get_by_role("button", name="Refresh profiles", exact=True).click()
    await expect(page.locator(".profile-message")).to_have_text("1 saved login.")
    await page.get_by_role("button", name="Import login", exact=True).click()
    await expect(page.locator(".profile-message")).to_have_text("Saved login research imported.")
    assert len(state["profile_requests"]) == 2
    assert state["profile_requests"][1]["expected_revision"] == "b" * 64
    assert errors == []


async def test_refreshing_changed_saved_login_clears_previous_result(browser_page, ui_server):
    page, errors = browser_page
    _, state = ui_server
    metadata = {"id": "shared", "revision": "a" * 64, "cookie_count": 1, "origin_count": 1}
    state["profiles"]["alice"]["shared"] = metadata
    await page.get_by_role("button", name="Refresh profiles", exact=True).click()
    await expect(page.locator("#profile option[value=shared]")).to_have_count(1)
    await page.locator("#profile").select_option("shared")
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/shared')")
    assert await page.evaluate("window.mdwbBrowser.state.cache.size") == 1
    state["profiles"]["alice"]["shared"] = {**metadata, "revision": "b" * 64}
    await page.get_by_role("button", name="Refresh profiles", exact=True).click()
    await expect(page.locator("#profile")).to_be_enabled()
    await expect(page.locator("#profile")).to_have_value("shared")
    await expect(page.locator("#rendered-content")).to_have_text("")
    assert await page.evaluate("window.mdwbBrowser.state.cache.size") == 0
    assert await page.evaluate("window.mdwbBrowser.state.currentJobId") is None
    await expect(page.locator("#preview-html-btn")).to_be_disabled()
    assert errors == []


async def test_account_change_clears_profile_form_and_rejects_late_list(browser_page, ui_server):
    page, errors = browser_page
    base, state = ui_server
    state["auth_required"] = True
    state["profiles"]["alice"]["alice-login"] = {
        "id": "alice-login",
        "revision": "a" * 64,
        "cookie_count": 1,
        "origin_count": 1,
    }
    await page.goto(base + "/browser")
    await expect(page.locator("#profile option[value=alice-login]")).to_have_count(1)
    await page.locator("#profile").select_option("alice-login")
    await page.locator("summary").filter(has_text="Import saved login").click()
    _, upload = _profile_upload()
    await page.get_by_label("Storage-state file", exact=True).set_input_files(upload)
    ready, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def delay_old_account_list(route):
        if ready.is_set():
            await route.continue_()
            return
        response = await route.fetch()
        assert (await response.json())["profiles"][0]["id"] == "alice-login"
        ready.set()
        await release.wait()
        try:
            await route.fulfill(response=response)
        finally:
            delivered.set()

    await page.route("**/profiles", delay_old_account_list)
    try:
        await page.get_by_role("button", name="Refresh profiles", exact=True).click()
        await asyncio.wait_for(ready.wait(), 5)
        await page.get_by_role("textbox", name="API key").fill("bob-key")
        await page.get_by_role("button", name="Sign in", exact=True).click()
        await expect(page.locator(".profile-message")).to_have_text("No saved logins yet.")
        await expect(page.get_by_label("Profile name", exact=True)).to_have_value("")
        assert (
            await page.get_by_label("Storage-state file", exact=True).evaluate(
                "el => el.files.length"
            )
            == 0
        )
        release.set()
        await asyncio.wait_for(delivered.wait(), 5)
        await page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        await expect(page.locator("#profile")).to_have_value("")
        await expect(page.locator("#profile option")).to_have_count(1)
        await expect(page.locator(".profile-message")).to_have_text("No saved logins yet.")
        assert state["profile_requests"] == []
        assert errors == []
    finally:
        release.set()
        await page.unroute("**/profiles", delay_old_account_list)


async def test_account_switch_in_another_tab_clears_private_navigation(browser_page, ui_server):
    page, errors = browser_page
    base, state = ui_server
    state["auth_required"] = True
    await page.goto(base + "/browser")
    await page.get_by_role("button", name="Sign in", exact=True).wait_for()
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/private-success')")
    state["fail_next"] = True
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/private-error')")
    await expect(page.locator("#back-btn")).to_be_enabled()
    await expect(page.locator("#error-message")).to_contain_text("fixture failure")
    await page.route(
        "**/jobs?*",
        lambda route: route.fulfill(
            json={
                "items": [{"id": "1", "url": "https://example.com/private-success"}],
                "total": 1,
            }
        ),
    )
    await page.locator("#saved-btn").click()
    await expect(page.locator("#saved-results")).to_contain_text("private-success")
    await page.get_by_label("Exact tag").fill("private-tag")

    peer = await page.context.new_page()
    try:
        await peer.goto(base + "/browser")
        await peer.get_by_role("textbox", name="API key").fill("bob-key")
        await peer.get_by_role("button", name="Sign in", exact=True).click()
        await expect(page.locator("#status-text")).to_contain_text("Access changed")
        await expect(page.locator("#url-input")).to_have_value("")
        await expect(page.locator("#back-btn")).to_be_disabled()
        await expect(page.locator("#forward-btn")).to_be_disabled()
        await expect(page.locator("#error-message")).to_have_text("")
        await expect(page.locator("#saved-captures")).to_be_hidden()
        await expect(page.locator("#saved-results")).to_have_text("")
        await expect(page.locator("#saved-search input[name=tag]")).to_have_value("")
        await expect(page.locator("#rendered-content")).to_have_text("")
        await expect(page.locator("#raw-content")).to_have_text("")
        assert await page.evaluate("""() => {
            const {currentUrl, history, cache} = window.mdwbBrowser.state;
            return currentUrl === null && history.length === 0 && cache.size === 0;
        }""")
        await page.keyboard.press("Alt+ArrowLeft")
        await page.keyboard.press("Control+r")
        await expect(page.locator("#url-input")).to_have_value("")
        assert len(state["requests"]) == 2
        assert errors == []
    finally:
        await peer.close()


async def test_superseded_navigation_cannot_overwrite_current_page(browser_page, ui_server):
    page, errors = browser_page
    _, state = ui_server
    await page.evaluate("void window.mdwbBrowser.loadUrl('https://example.com/slow')")
    await page.wait_for_function("window.mdwbBrowser.state.currentJobId === '1'")
    assert await asyncio.to_thread(state["slow_started"].wait, 5)
    await page.evaluate("window.mdwbBrowser.loadUrl('https://example.com/current')")
    state["release_slow"].set()
    await page.wait_for_function(
        "document.querySelector('#rendered-content').textContent.includes('URL: https://example.com/current')"
    )
    assert await page.locator("#url-input").input_value() == "https://example.com/current"
    assert (
        "URL: https://example.com/slow" not in await page.locator("#rendered-content").inner_text()
    )
    assert await page.evaluate("window.mdwbBrowser.state.currentJobId") == "2"
    assert await page.locator("#loading-spinner").is_hidden()
    assert errors == []


async def _start_pending_browser_capture(page, control, url):
    """Expose real browser polling while keeping OCR timing deterministic."""

    async def snapshot(route):
        await route.fulfill(
            json={
                "id": "1",
                "state": control["state"],
                "progress": {"done": 1, "total": 2},
                "error": "Cancelled by user" if control["state"] == "CANCELLED" else None,
            }
        )

    async def preview(route):
        await route.fulfill(
            json={
                "job_id": "1",
                "generation": "pending-capture",
                "sequence": 2 if control["state"] == "CANCELLED" else 1,
                "markdown": "# Partial capture\n\nRetained provisional text.",
                "completed_tiles": 1,
                "total_tiles": 2,
                "state": control["state"],
                "truncated": False,
            }
        )

    await page.route("**/jobs/1", snapshot)
    await page.route("**/jobs/1/preview?*", preview)
    await page.evaluate("url => { void window.mdwbBrowser.loadUrl(url); }", url)
    await expect(page.locator("#stop-capture-btn")).to_be_visible()
    await expect(page.locator("#stop-capture-btn")).to_be_enabled()
    await expect(page.locator("#rendered-content")).to_contain_text("Retained provisional text.")


async def test_stop_capture_waits_for_terminal_state_and_preserves_incomplete_preview(
    browser_page, ui_server
):
    page, errors = browser_page
    control = {"state": "OCR_WAITING"}
    cancellations = []
    url = "https://example.com/pending-capture"

    async def acknowledge_cancel(route):
        cancellations.append((route.request.method, urlparse(route.request.url).path))
        await route.fulfill(json={"id": "1", "state": "OCR_WAITING"})

    await page.route("**/jobs/1/cancel", acknowledge_cancel)
    await _start_pending_browser_capture(page, control, url)
    await expect(page.locator("#preview-html-btn")).to_be_disabled()
    async with page.expect_response(lambda response: response.url.endswith("/jobs/1/cancel")):
        await page.locator("#stop-capture-btn").click()
    await expect(page.locator("#capture-control-status")).to_contain_text(
        "Waiting for capture work to stop"
    )
    await expect(page.locator("#stop-capture-btn")).to_be_disabled()
    await expect(page.locator("#stop-capture-btn")).to_have_text("Stopping…")
    assert await page.evaluate("window.mdwbBrowser.state.captureActive") is True
    assert await page.evaluate("window.mdwbBrowser.state.currentMarkdown") is None

    control["state"] = "CANCELLED"
    await expect(page.locator("#status-text")).to_contain_text("Capture stopped:")
    await expect(page.locator("#stop-capture-btn")).to_be_hidden()
    await expect(page.locator("#loading-spinner")).to_be_hidden()
    await expect(page.locator(".capture-preview-notice")).to_have_text(
        "Incomplete capture. This provisional OCR text was not finalized."
    )
    await expect(page.locator("#rendered-content")).to_contain_text("Retained provisional text.")
    await page.locator("#raw-btn").click()
    await expect(page.locator("#raw-content")).to_contain_text("Incomplete capture.")
    await expect(page.locator("#raw-content")).to_contain_text("Retained provisional text.")
    assert await page.evaluate("window.mdwbBrowser.state.currentMarkdown") is None
    assert await page.evaluate("url => window.mdwbBrowser.state.getCached(url)", url) is None
    await expect(page.locator("#preview-html-btn")).to_be_disabled()
    await expect(page.locator("#export-pdf-btn")).to_be_disabled()
    assert cancellations == [("POST", "/jobs/1/cancel")]
    assert errors == []


async def test_stop_capture_failure_retries_and_completion_wins_the_race(browser_page, ui_server):
    page, errors = browser_page
    control = {"state": "OCR_WAITING"}
    cancellations = []
    url = "https://example.com/completing-capture"

    async def cancel_with_retry(route):
        cancellations.append(route.request.method)
        if len(cancellations) == 1:
            await route.fulfill(status=503, json={"detail": "Temporary cancellation failure"})
        else:
            control["state"] = "DONE"
            await route.fulfill(json={"id": "1", "state": "DONE"})

    await page.route("**/jobs/1/cancel", cancel_with_retry)
    await _start_pending_browser_capture(page, control, url)
    async with page.expect_response(lambda response: response.url.endswith("/jobs/1/cancel")):
        await page.locator("#stop-capture-btn").click()
    await expect(page.locator("#capture-control-status")).to_contain_text(
        "Could not stop capture: Temporary cancellation failure. You can retry."
    )
    await expect(page.locator("#stop-capture-btn")).to_be_enabled()
    assert await page.evaluate("window.mdwbBrowser.state.cancelRequested") is False
    await page.locator("#stop-capture-btn").click()
    await expect(page.locator("#status-text")).to_contain_text("Successfully loaded:")
    await expect(page.locator("#rendered-content")).to_contain_text(f"URL: {url}")
    await expect(page.locator("#rendered-content")).to_contain_text("Job: 1")
    await expect(page.locator(".capture-preview-notice")).to_have_count(0)
    await expect(page.locator("#stop-capture-btn")).to_be_hidden()
    await expect(page.locator("#preview-html-btn")).to_be_enabled()
    await expect(page.locator("#export-pdf-btn")).to_be_enabled()
    assert await page.evaluate("window.mdwbBrowser.state.currentPreview") is None
    cached = await page.evaluate("url => window.mdwbBrowser.state.getCached(url)", url)
    assert cached["jobId"] == "1"
    assert f"URL: {url}" in cached["markdown"]
    assert cancellations == ["POST", "POST"]
    assert errors == []


async def test_dashboard_discards_previous_account_responses(browser_page, ui_server):
    page, errors = browser_page
    base, state = ui_server
    state["auth_required"] = True
    # A public response has already arrived, but its decoded body reaches the
    # UI after the account changes. This also exercises clients that ignore abort.
    await page.add_init_script("""(() => {
        const request = window.fetch.bind(window);
        const pending = new Map();
        window.finishAccountReads = () => {
            for (const resolve of pending.values()) resolve();
        };
        window.waitingAccountReads = pending;
        window.fetch = async (url, options) => {
            const response = await request(url, options);
            const path = new URL(url, location.href).pathname;
            if (!['/jobs/1/manifest.json', '/jobs/1/links.json', '/jobs/1/artifacts', '/jobs'].includes(path))
                return response;
            const data = await response.json();
            if (path === '/jobs' && data.id !== '2') return {ok: true, json: async () => data};
            return {
                ok: true, status: 200,
                json: async () => {
                    await new Promise(resolve => pending.set(path, resolve));
                    if (path.endsWith('manifest.json')) return {url: 'old-account-manifest'};
                    if (path.endsWith('links.json')) return [{href:'https://old-account-link.test/'}];
                    if (path.endsWith('artifacts')) return [{id:'old-account-artifact'}];
                    return data;
                }
            };
        };
    })();""")
    await page.goto(base)
    await page.locator("#job-url").fill("https://example.com/alice-first")
    await page.locator("#run-job").click()
    await page.wait_for_function("window.waitingAccountReads.size === 3")
    await page.locator("#job-url").fill("https://example.com/alice-second")
    await page.locator("#run-job").click()
    await page.wait_for_function("window.waitingAccountReads.size === 4")
    await page.get_by_role("textbox", name="API key").fill("bob-key")
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.locator("#job-id")).to_have_value("demo")
    await page.evaluate("window.finishAccountReads()")
    await page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    await expect(page.locator("#job-url")).to_have_value("")
    await expect(page.locator("#job-id")).to_have_value("demo")
    await expect(page.locator("#run-job")).to_be_enabled()
    await expect(page.locator("[data-run-status]")).to_have_text("")
    for field in ("links", "manifest", "artifacts"):
        await expect(page.locator(f'[data-sse-field="{field}"]')).not_to_contain_text("old-account")
    assert errors == []


async def test_dashboard_sse_uses_the_same_safe_renderer(browser_page, ui_server):
    page, errors = browser_page
    base, _ = ui_server
    await page.goto(base + "/")
    await assert_safe_render(page, '[data-sse-field="rendered"]')
    assert (
        "<script>window.auditMarker=8</script>"
        in await page.locator('[data-sse-field="raw"]').inner_text()
    )
    assert errors == []


async def test_dashboard_events_resume_by_sequence_and_recover_both_gap_forms(
    browser_page, ui_server
):
    page, errors = browser_page
    base, state = ui_server

    # Identical timestamps distinguish sequence replay from the old timestamp
    # filter. A heartbeat's later timestamp must never become a replay cursor.
    def entry(sequence):
        return {
            "event": "snapshot",
            "sequence": sequence,
            "timestamp": "2026-10-13T00:00:00Z",
            "snapshot": {"state": "OCR_WAITING", "progress": {"done": sequence, "total": 20}},
        }

    state["event_responses"] = [
        (200, [entry(0), entry(1), {"event": "heartbeat", "timestamp": "2099-01-01T00:00:00Z"}]),
        (409, []),
        (200, [entry(10), entry(11), {"event": "gap", "code": "event-history-gap"}]),
        (200, [entry(12)]),
        (200, [entry(12), entry(13)]),
    ]
    await page.goto(base + "/")
    await page.locator("#job-url").fill("")
    await page.locator("#job-id").fill("events-reconnect")
    await page.locator("#run-job").click()
    await page.wait_for_function(
        "[...document.querySelectorAll('[data-events-log] .event-feed__meta')].some(node => node.textContent.includes('#13'))",
        timeout=20000,
    )
    await page.get_by_role("tab", name="Events", exact=True).click()
    await page.locator("[data-events-pause]").click()
    assert [parse_qs(urlparse(path).query) for path in state["event_requests"][:5]] == [
        {},
        {"after": ["1"]},
        {},
        {},
        {"after": ["12"]},
    ]
    rows = await page.locator("[data-events-log] .event-feed__meta").all_text_contents()
    sequences = [int(row.rsplit("#", 1)[1]) for row in rows]
    assert sequences == [13, 12, 11, 10, 1, 0]
    assert errors == []


async def test_xss_negative_control_confirms_browser_oracle(browser_page):
    page, _ = browser_page
    # The viewer guards both the global parser's tokens and clicks on its
    # output. Use a fresh instance of the shipped parser for this control.
    await page.evaluate(
        "document.body.appendChild(document.createElement('div')).innerHTML = new marked.Marked().parse('[unsafe](javascript:window.auditMarker=9)')"
    )
    await page.get_by_text("unsafe", exact=True).click()
    # Chromium schedules the control's navigation after click dispatch.
    await page.wait_for_function("window.auditMarker === 9", timeout=3000)
    assert await page.evaluate("window.auditMarker") == 9


def _fixture_tile(text: str) -> TileSlice:
    png = io.BytesIO()
    image = Image.new("RGB", (320, 160), "white")
    ImageDraw.Draw(image).text((8, 40), text, fill="black")
    image.save(png, "PNG")
    return TileSlice(
        index=0,
        png_bytes=png.getvalue(),
        sha256=hashlib.sha256(png.getvalue()).hexdigest(),
        width=320,
        height=160,
        scale=1.0,
        source_y_offset=0,
        viewport_y_offset=0,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )


async def test_authenticated_browser_uses_real_api_cookie_and_private_cache(tmp_path, monkeypatch):
    """Actual TCP API, SQLite and browser; cached fixture text, no hosted OCR claim."""
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    settings = replace(
        main.settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-Research-Key",
        telemetry=replace(main.settings.telemetry, prometheus_port=0),
    )
    manager = JobManager(store=store)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    target_url = "https://example.com/private-ui"
    token = AUTH_CONTEXT.set(authenticate(alice, store, settings))
    try:
        request = JobCreateRequest(url=target_url)
        config = jobs._build_capture_config(request, jobs.global_settings)
        cache_key = jobs._build_cache_key(config=config, settings=jobs.global_settings)
        claim_resource(store, "job:cached-source")
        store.allocate_run(
            job_id="cached-source",
            url=target_url,
            started_at=datetime.now(timezone.utc),
            cache_key=cache_key,
        )
        store.write_tiles(job_id="cached-source", tiles=[_fixture_tile("Invoice")])
        store.write_manifest(
            job_id="cached-source",
            manifest={"url": target_url, "tiles_total": 1, "cache_key": cache_key},
        )
        store.write_markdown(job_id="cached-source", content=PAYLOAD)
        store.write_links(job_id="cached-source", links=[])
        store.update_status(
            job_id="cached-source", status="DONE", finished_at=datetime.now(timezone.utc)
        )
    finally:
        AUTH_CONTEXT.reset(token)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(main.app, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert server.started, "actual API server failed to start"
        base = f"http://127.0.0.1:{port}"
        async with async_playwright() as playwright:
            browser = await _launch_ui_browser(playwright)
            context = await browser.new_context()
            page = await context.new_page()

            async def local_only(route):
                if route.request.url.startswith(base):
                    await route.continue_()
                else:
                    await route.abort()

            await page.route("**/*", local_only)
            try:
                await page.goto(base + "/browser")
                key_input = page.get_by_role("textbox", name="API key")
                await key_input.wait_for()
                assert await page.evaluate("fetch('/jobs').then(r => r.status)") == 401
                await key_input.fill("mdwb_" + "z" * 32)
                await page.get_by_role("button", name="Sign in", exact=True).click()
                await page.get_by_role("status").filter(has_text="Sign-in failed").wait_for()
                assert await key_input.input_value() == ""
                assert not await context.cookies()
                await key_input.fill(alice)
                await page.get_by_role("button", name="Sign in", exact=True).click()
                await page.get_by_role("status").filter(has_text="Signed in").wait_for()
                cookie = next(c for c in await context.cookies() if c["name"] == "mdwb_session")
                assert cookie["httpOnly"] and cookie["sameSite"] == "Strict"
                assert "mdwb_session" not in await page.evaluate("document.cookie")
                assert await key_input.input_value() == ""
                await page.evaluate("""() => {
                    window.mdwbGlobalProbe = [];
                    window.mdwbGlobalSource = new EventSource('/jobs/stream');
                    window.mdwbGlobalSource.onmessage = event => {
                        window.mdwbGlobalProbe.push({id: event.lastEventId, entry: JSON.parse(event.data)});
                    };
                }""")
                await page.wait_for_function(
                    "window.mdwbGlobalProbe.some(item => item.entry.event === 'subscribed')"
                )
                await page.evaluate("url => window.mdwbBrowser.loadUrl(url)", target_url)
                await assert_safe_render(page, "#rendered-content")
                job_id = await page.evaluate("window.mdwbBrowser.state.currentJobId")
                assert isinstance(job_id, str) and job_id != "cached-source"
                assert manager._tasks == {}, "cached path must not admit capture/OCR"
                await page.wait_for_function(
                    "id => window.mdwbGlobalProbe.some(item => item.entry.job_id === id && item.entry.snapshot?.state === 'DONE')",
                    arg=job_id,
                )
                feeds = await page.evaluate(
                    """async id => {
                    const read = (url) => new Promise((resolve, reject) => {
                        const entries = [];
                        let raw = null;
                        const source = new EventSource(url);
                        const timer = setTimeout(() => { source.close(); reject(new Error('SSE did not reach DONE')); }, 5000);
                        source.addEventListener('raw', event => { raw = event.data; });
                        source.addEventListener('job-event', event => {
                            const entry = JSON.parse(event.data);
                            entries.push(entry);
                            if (entry.snapshot?.state === 'DONE') {
                                source.close(); clearTimeout(timer); resolve({entries, raw});
                            }
                        });
                    });
                    const url = `/jobs/${id}/stream?after=-1`;
                    const [first, second, historyResponse] = await Promise.all([
                        read(url), read(url), fetch(`/jobs/${id}/events.json`)
                    ]);
                    const history = (await historyResponse.json()).events;
                    const global = window.mdwbGlobalProbe.filter(item => item.entry.job_id === id);
                    window.mdwbGlobalSource.close();
                    return {first, second, history, global};
                }""",
                    job_id,
                )
                assert feeds["first"]["entries"] == feeds["second"]["entries"] == feeds["history"]
                assert feeds["first"]["raw"] == feeds["second"]["raw"] == PAYLOAD
                assert [item["entry"] for item in feeds["global"]] == feeds["history"]
                assert [item["id"] for item in feeds["global"]] == [
                    entry["cursor"] for entry in feeds["history"]
                ]
                assert [entry["sequence"] for entry in feeds["history"]] == list(
                    range(len(feeds["history"]))
                )
                assert (
                    await page.evaluate("fetch('/jobs').then(r => r.json()).then(p => p.total)")
                    == 2
                )
                assert alice not in await page.content()
                assert (
                    await page.evaluate(
                        "Object.keys(localStorage).length + Object.keys(sessionStorage).length"
                    )
                    == 0
                )
                other = await browser.new_context(
                    extra_http_headers={settings.API_KEY_HEADER: bob},
                )
                try:
                    response = await other.request.get(base + f"/jobs/{job_id}/result.md")
                    assert response.status == 404
                    response = await other.request.get(base + "/jobs")
                    assert response.status == 200 and (await response.json())["total"] == 0
                    cursor = feeds["global"][-1]["id"]
                    response = await other.request.get(
                        base + "/jobs/stream", params={"after": cursor}
                    )
                    assert response.status == 409
                    assert (await response.json())["detail"]["first_available"] is None
                finally:
                    await other.close()
                await page.get_by_role("button", name="Sign out", exact=True).click()
                await page.get_by_role("status").filter(has_text="Signed out").wait_for()
                assert await page.evaluate("fetch('/jobs').then(r => r.status)") == 401
                assert "Invoice" not in await page.locator("#rendered-content").inner_text()
                assert not await context.cookies()
            finally:
                await context.close()
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 5)
        listener.close()
        store.engine.dispose()
        assert not thread.is_alive(), "actual API server did not shut down"


@dataclass
class SearchBrowser:
    page: Page
    store: Store
    markdown: dict[str, str]
    keys: dict[str, str]
    requests: list[tuple[str, str, object]]
    errors: list[str]
    tile: TileSlice


@pytest.fixture
def crawl_workspace_api(tmp_path, monkeypatch):
    """Real durable crawler/API; only source capture and robots are authored.

    No Chrome or OCR service is contacted. The separate native browser case
    covers rendering; the Node case exercises shipped modules and HTTP state.
    """
    from tests.test_job_manager import _fake_runner

    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    settings = replace(
        main.settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-API-Key",
        storage=replace(main.settings.storage, profiles_root=tmp_path / "profiles"),
        telemetry=replace(main.settings.telemetry, prometheus_port=0),
        embedders=replace(main.settings.embedders, default_model="hash-bucket-v1"),
    )
    monkeypatch.setattr(jobs, "global_settings", settings)
    keys = {}
    with store.session() as session:
        for owner in ("alice", "bob"):
            keys[owner], _ = create_api_key(session, owner, owner=owner, rate_limit=10000)
    import_profile(
        settings.storage.profiles_root,
        "research",
        {"cookies": [], "origins": []},
        expected_revision=None,
        owner=authenticate(keys["alice"], store, settings).owner_key,
    )
    journal = CrawlStore(store)
    for owner, count in (("alice", 11), ("bob", 1)):
        owner_key = authenticate(keys[owner], store, settings).owner_key
        for index in range(count):
            crawl_id = f"{owner}-saved-{index}"
            journal.create(
                crawl_id=crawl_id,
                owner=owner_key,
                config=asdict(CrawlConfig(seed_url=f"https://example.org/{crawl_id}")),
                options={},
                limit=20,
            )
            journal.request_cancel(crawl_id, owner=owner_key)
            journal.finish_if_idle(crawl_id, owner=owner_key)
    captured = []

    async def robots_allow(self, url):
        return True

    async def capture(*, job_id, url, store, config=None, request=None):
        captured.append({"url": url, "request": request})
        if url.endswith("/continue/1-retry") and sum(item["url"] == url for item in captured) == 1:
            raise RuntimeError("Authored transient page failure")
        if url.endswith("/slow"):
            await asyncio.Event().wait()
        if url.endswith("/27"):
            raise RuntimeError("Authored page failed <script>fixtureMarker=1</script>")
        result, artifacts = await _fake_runner(
            job_id=job_id,
            url=url,
            store=store,
            config=config,
            request=request,
        )
        article = f"# Captured page\n\n🧾 The invoice for {url} is ready."
        links = (
            [f"https://example.org/workspace/{index}" for index in range(1, 28)]
            if url.endswith("/workspace/")
            else []
        )
        if url.endswith("/continue/"):
            links = ["https://example.org/continue/1-retry", "https://example.org/continue/2-later"]
        article += "\n\n" + "\n".join(f"[Page {index}]({link})" for index, link in enumerate(links))
        store.write_markdown(
            job_id=job_id,
            content=stitch_markdown([article], result.tiles, job_id=job_id).markdown,
            index_sections=False,
        )
        store.write_links(job_id=job_id, links=[{"href": link, "text": "Page"} for link in links])
        # Publish the authored capture through the same hash contract as the
        # production pipeline, after its final Markdown and navigation writes.
        result.manifest.artifact_sha256 = store.capture_file_hashes(job_id)
        store.write_manifest(job_id=job_id, manifest=result.manifest)
        return result, artifacts

    monkeypatch.setattr(RobotsChecker, "can_fetch", robots_allow)
    manager = JobManager(store=store, runner=capture)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "_crawler", CrawlOrchestrator(job_manager=manager))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(main.app, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "actual crawl API server failed to start"
        yield {"base": base, "keys": keys, "store": store, "captured": captured}
    finally:
        server.should_exit = True
        thread.join(5)
        listener.close()
        store.engine.dispose()
        assert not thread.is_alive(), "actual crawl API server did not shut down"


_BROWSER_MODULE_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');
const [root, base, alice, bob] = process.argv.slice(1);
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(predicate, label) {
  const end = Date.now() + 45000;
  while (!predicate()) {
    assert.ok(Date.now() < end, `${label}: ${el('crawl-status').textContent}; ${el('crawl-start-status').textContent}; ${profileHost.textContent}; ${el('error-message').textContent}; ${el('source-status').textContent}; ${el('data-status').textContent}; ${el('data-export-status').textContent}`);
    await delay(20);
  }
}
const nodes = new Map();
const htmlAssignments = [];
const downloads = [], objectUrls = new Map();
const createObjectURL = URL.createObjectURL.bind(URL);
URL.createObjectURL = blob => {
  const url = createObjectURL(blob);
  objectUrls.set(url, blob);
  return url;
};
const markup = fs.readFileSync(`${root}/browser.html`, 'utf8');
const nodeSpecs = new Map(Array.from(markup.matchAll(/<([a-z][a-z0-9-]*)\b([^>]*\bid="([^"]+)"[^>]*)>/gi), match =>
  [match[3], { tag: match[1], attributes: match[2] }]));
let document;
function make(tag = 'div') {
  const listeners = new Map(), attributes = new Map();
  let ownText = '';
  return {
    tagName: tag.toUpperCase(), children: [], dataset: {}, value: '', hidden: false,
    disabled: false, checked: false, open: false,
    style: { setProperty() {} }, classList: { add() {}, remove() {}, toggle() {} },
    get textContent() { return ownText + this.children.map(child => child.textContent ?? String(child)).join(''); },
    set textContent(value) { ownText = String(value); this.children = []; },
    set innerHTML(_value) {
      assert.fail('Captured text reaches the page as text or through the sanitizer');
    },
    get options() { return this.children; },
    append(...children) { this.children.push(...children); },
    appendChild(child) { this.append(child); return child; },
    prepend(...children) { this.children.unshift(...children); },
    replaceChildren(...children) { ownText = ''; this.children = children; },
    setAttribute(name, value) { attributes.set(name, String(value)); },
    getAttribute(name) { return attributes.get(name) ?? null; },
    hasAttribute(name) { return attributes.has(name); },
    removeAttribute(name) { attributes.delete(name); },
    addEventListener(type, callback) { (listeners.get(type) || listeners.set(type, []).get(type)).push(callback); },
    async emit(type) {
      const event = { preventDefault() {}, target: this };
      for (const callback of listeners.get(type) || []) await callback(event);
      if (this['on' + type]) await this['on' + type](event);
    },
    focus() { document.activeElement = this; }, select() {}, scrollIntoView() {},
    querySelectorAll() { return []; }, querySelector() { return null; }, contains() { return false; },
    showModal() { this.open = true; },
    close() { if (this.open) { this.open = false; this.emit('close'); } },
    click() {
      if (this.tagName === 'A' && this.download) downloads.push({ name: this.download, blob: objectUrls.get(this.href) });
      return this.emit('click');
    },
    reset() {}, remove() {}, async decode() {}, naturalHeight: 100,
  };
}
function el(id) {
  if (!nodes.has(id)) {
    const spec = nodeSpecs.get(id);
    assert.ok(spec, `Missing shipped HTML element ${id}`);
    const node = make(spec.tag);
    node.id = id;
    for (const flag of ['hidden', 'disabled', 'checked']) node[flag] = new RegExp(`\\s${flag}(?:\\s|$|=)`).test(spec.attributes);
    node.value = spec.attributes.match(/\bvalue="([^"]*)"/)?.[1] || '';
    nodes.set(id, node);
  }
  return nodes.get(id);
}
const profileHost = make();
document = {
  readyState: 'complete', body: make('body'), cookie: '', activeElement: null,
  getElementById: el, createElement: make,
  createTextNode: value => ({ textContent: String(value) }),
  querySelector: selector => selector === '[data-profile-manager]' ? profileHost : null,
  querySelectorAll: () => [], addEventListener() {},
};
for (const [id, value] of Object.entries({
  'capture-mode': 'screenshot', 'ocr-policy': '', 'crawl-limit': '10',
  'crawl-depth': '1', 'crawl-parallel': '1',
  'data-kind': 'tables', 'data-table-index': '1',
})) el(id).value = value;
el('crawl-same-site').checked = true;
const storage = new Map();
const window = {
  location: new URL(`${base}/browser?api_key=${encodeURIComponent(alice)}`), crypto: webcrypto,
  addEventListener() {}, getSelection: () => null,
  history: { state: null, replaceState(_state, _title, url) { window.location = new URL(url); } },
  // Records what the sanitizer is given; native tests qualify the sanitizer itself.
  DOMPurify: { isSupported: true, sanitize: html => {
    htmlAssignments.push(html);
    return { textContent: html, querySelectorAll: () => [] };
  } },
};
const requests = [];
let cookie = '', loseAdmission = false, delayedSearch = null, damagedMarkdown = false;
let damagedCrawlExport = false;
let responseObserver = null, delayedResponse = null;
async function fetchLocal(path, options = {}) {
  const url = new URL(path, base);
  assert.equal(url.origin, base, 'no external request or credential forwarding');
  const headers = new Headers(options.headers || {});
  headers.set('User-Agent', 'markdown_web_browser-agent (+https://github.com/Dicklesworthstone/markdown_web_browser)');
  // Browsers attach Origin to these same-origin mutations; Node fetch does not.
  if (!['GET', 'HEAD'].includes(options.method || 'GET')) headers.set('Origin', base);
  if (cookie) headers.set('Cookie', cookie);
  const record = { path: url.pathname, query: url.searchParams, method: options.method || 'GET', body: options.body,
    key: headers.get('Idempotency-Key'), auth: headers.get('X-API-Key'), signal: options.signal };
  requests.push(record);
  const response = await fetch(url, { ...options, headers });
  const session = response.headers.get('set-cookie');
  if (session) cookie = session.split(';')[0];
  if (loseAdmission && url.pathname === '/jobs/crawl') {
    loseAdmission = false;
    assert.equal(response.status, 202, await response.clone().text());
    await response.arrayBuffer();
    throw new TypeError('Response lost after durable acceptance');
  }
  if (delayedSearch && url.pathname === '/jobs/search') {
    const pending = delayedSearch;
    delayedSearch = null;
    pending.started = true;
    await pending.gate;
  }
  if (damagedMarkdown && url.pathname.endsWith('/result.md')) {
    damagedMarkdown = false;
    return new Response((await response.text()) + '\nChanged after search', { status: 200 });
  }
  if (damagedCrawlExport && url.pathname.endsWith('/export.jsonl')) {
    damagedCrawlExport = false;
    return new Response((await response.text()).replace('invoice', 'receipt'), {
      status: response.status, headers: response.headers,
    });
  }
  if (responseObserver) await responseObserver(record, response);
  if (delayedResponse?.match(record)) {
    const pending = delayedResponse;
    delayedResponse = null;
    pending.started = true;
    await pending.gate;
  }
  return response;
}
const context = vm.createContext({
  window, document, console, URL, URLSearchParams, Headers, Blob, TextEncoder, TextDecoder,
  AbortController, crypto: webcrypto, fetch: fetchLocal, setTimeout, clearTimeout,
  Prism: { languages: { markdown: {} }, highlight: text => text },
  localStorage: { getItem: key => storage.get(key) || null,
    setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
});
const client = new vm.SourceTextModule(fs.readFileSync(`${root}/client.js`, 'utf8'), { context });
const browser = new vm.SourceTextModule(fs.readFileSync(`${root}/browser.js`, 'utf8'), { context });
function click(id) { return el(id).emit('click'); }
function submit(id) { return el(id).emit('submit'); }
function chooseCrawl(seed) {
  const row = el('crawl-list').children.find(item => item.children[0].textContent.startsWith(seed));
  assert.ok(row, `Missing crawl ${seed}`);
  return row.children[0].emit('click');
}
"""


def test_crawl_continuation_modules_recover_receipt_and_reuse_real_capture_sources(
    crawl_workspace_api,
):
    """Run shipped controls against real admission, capture persistence and export."""
    node = shutil.which("node")
    assert node, "Node is required for browser protocol checks"
    script = (
        _BROWSER_MODULE_HARNESS
        + r"""
(async () => {
  await client.link(() => { throw new Error('Unexpected client import'); });
  await client.evaluate();
  await browser.link(() => client);
  await browser.evaluate();
  await until(() => document.body.children.length && el('profile').options.length === 2, 'initialization');
  el('profile').value = 'research';
  await el('profile').emit('change');
  el('capture-mode').value = 'auto';
  el('ocr-policy').value = 'tesseract';
  await click('crawl-btn');
  el('crawl-url').value = 'https://example.org/continue/';
  el('crawl-limit').value = '2';
  el('crawl-depth').value = '1';
  await submit('crawl-create');
  await until(() => el('crawl-status').textContent === 'completed', 'partial source');
  assert.equal(el('crawl-counts').textContent, '1 completed · 1 failed · 0 active · 1 queued');
  assert.equal(el('crawl-resume').disabled, false);
  assert.equal(el('crawl-resume-limit').value, '2');
  await click('crawl-export');
  assert.equal(downloads.length, 1);
  const original = await downloads[0].blob.text();
  const originalRows = original.trimEnd().split('\n').map(line => JSON.parse(line));
  const sourceId = originalRows[0].crawl_id;
  const completed = originalRows.find(row => row.status === 'success');

  el('crawl-resume-limit').value = '1';
  const beforeResume = requests.filter(item => item.path.endsWith('/resume')).length;
  await submit('crawl-resume-form');
  assert.match(el('crawl-resume-status').textContent, /total page limit/);
  assert.equal(requests.filter(item => item.path.endsWith('/resume')).length, beforeResume);
  el('crawl-resume-limit').value = '3';
  let loseResume = true;
  responseObserver = async (record, response) => {
    if (record.path.endsWith('/resume') && loseResume) {
      loseResume = false;
      assert.equal(response.status, 202, await response.clone().text());
      await response.arrayBuffer();
      throw new TypeError('Continuation receipt lost after admission');
    }
  };
  await submit('crawl-resume-form');
  assert.match(el('crawl-resume-status').textContent, /Could not confirm continuation/);
  assert.equal(el('crawl-resume').textContent, 'Recover continuation');
  assert.equal(el('crawl-resume-limit').disabled, true);
  const first = requests.filter(item => item.path.endsWith('/resume'))[0];
  assert.equal(first.path, `/crawl/${sourceId}/resume`);
  assert.deepEqual(JSON.parse(first.body), { max_pages: 3 });
  await click('crawl-close');
  el('capture-mode').value = 'pdf';
  el('ocr-policy').value = '';
  el('profile').value = '';
  await click('crawl-btn');
  await submit('crawl-resume-form');
  const second = requests.filter(item => item.path.endsWith('/resume'))[1];
  assert.equal(second.body, first.body);
  assert.equal(second.key, first.key);
  await until(() => el('crawl-counts').textContent === '3 completed · 0 failed · 0 active · 0 queued' &&
    el('crawl-status').textContent === 'completed', 'continued corpus');
  assert.match(el('crawl-identity').textContent, new RegExp(`continued from ${sourceId}.*1 reused pages`));
  assert.equal(el('crawl-resume').disabled, true);
  await click('crawl-export');
  assert.equal(downloads.length, 2);
  const corpus = (await downloads[1].blob.text()).trimEnd().split('\n').map(line => JSON.parse(line));
  assert.notEqual(corpus[0].crawl_id, sourceId);
  assert.equal(corpus[0].source_crawl_id, sourceId);
  assert.equal(corpus[0].reused_pages, 1);
  assert.equal(corpus[0].capture_count, 3);
  const kept = corpus.find(row => row.job_id === completed.job_id);
  assert.equal(kept.markdown, completed.markdown);
  assert.equal(kept.markdown_sha256, completed.markdown_sha256);
  assert.equal(corpus.at(-1).counts.failed, 0);
  assert.equal(corpus.at(-1).counts.pending, 0);
  const sourceAgain = await fetchLocal(`/crawl/${sourceId}/export.jsonl`, { headers: { 'X-API-Key': alice } });
  assert.equal(await sourceAgain.text(), original);

  // A late accepted continuation must not restore the previous owner's view.
  await click('crawl-list-next');
  await until(() => el('crawl-list').children.some(item => item.children[0].textContent.startsWith('https://example.org/alice-saved-0')), 'saved cancelled source');
  await chooseCrawl('https://example.org/alice-saved-0');
  let release;
  const pending = { started: false, match: record => record.path.endsWith('/resume'),
    gate: new Promise(resolve => { release = resolve; }) };
  delayedResponse = pending;
  const submitting = submit('crawl-resume-form');
  await until(() => pending.started, 'late continuation receipt');
  const accessForm = document.body.children[0];
  await accessForm.children[2].emit('click');
  assert.equal(el('crawl-workspace').open, false);
  assert.equal(el('crawl-resume-status').textContent, '');
  assert.equal(el('crawl-identity').textContent, '');
  release();
  await submitting;
  assert.equal(el('crawl-resume-status').textContent, '');
  assert.equal(el('crawl-identity').textContent, '');
  accessForm.children[0].children[0].value = bob;
  await accessForm.emit('submit');
  await click('crawl-btn');
  await until(() => el('crawl-list').children.length === 1, 'new owner catalog');
  assert.match(el('crawl-list').textContent, /bob-saved-0/);
  assert.equal(el('crawl-resume').disabled, true);
  await click('crawl-close');
  console.log(JSON.stringify({ reused: true, recovered: true, isolated: true }));
})().catch(error => { console.error(error.stack); process.exit(1); });
"""
    )
    result = subprocess.run(
        [
            node,
            "--experimental-vm-modules",
            "-e",
            script,
            str(WEB_ROOT),
            crawl_workspace_api["base"],
            crawl_workspace_api["keys"]["alice"],
            crawl_workspace_api["keys"]["bob"],
        ],
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-8000:] + result.stdout[-2000:]
    assert json.loads(result.stdout.splitlines()[-1])["reused"]
    captured = [item for item in crawl_workspace_api["captured"] if "/continue/" in item["url"]]
    assert len(captured) == 4
    assert len([item for item in captured if item["url"].endswith("/continue/")]) == 1
    assert all(
        item["request"].profile_id == "research"
        and item["request"].capture_mode == "auto"
        and item["request"].ocr_policy == "tesseract"
        for item in captured
    )


def test_crawl_workspace_modules_use_real_durable_api(crawl_workspace_api):
    """No endpoint stubs: test DOM events, real auth/crawl/search and bad transport."""
    node = shutil.which("node")
    assert node, "Node is required for browser protocol checks"
    script = (
        _BROWSER_MODULE_HARNESS
        + r"""
(async () => {
  await client.link(() => { throw new Error('Unexpected client import'); });
  await client.evaluate();
  await browser.link(() => client);
  await browser.evaluate();
  await until(() => document.body.children.length && el('profile').options.length === 2, 'auth/profile initialization');
  el('profile').value = 'research';
  await el('profile').emit('change');
  el('capture-mode').value = 'auto';
  el('ocr-policy').value = 'tesseract';
  await click('crawl-btn');
  await until(() => el('crawl-list').children.length === 10, 'first catalog page');
  assert.match(el('crawl-list-status').textContent, /1–10 of 11/);
  assert.ok(!el('crawl-list').textContent.includes('bob-saved'));
  await click('crawl-list-next');
  assert.match(el('crawl-list-status').textContent, /11–11 of 11/);
  await click('crawl-list-previous');
  assert.equal(el('crawl-list').children.length, 10);

  el('crawl-url').value = 'https://example.org/workspace/';
  el('crawl-limit').value = '28';
  el('crawl-parallel').value = '3';
  loseAdmission = true;
  await submit('crawl-create');
  assert.match(el('crawl-start-status').textContent, /Could not confirm submission/);
  assert.equal(el('crawl-recover').hidden, false);
  assert.equal(el('crawl-options').disabled, true);
  const initial = requests.find(item => item.path === '/jobs/crawl');
  assert.ok(initial.key && initial.key.length >= 32);
  assert.deepEqual(JSON.parse(initial.body), {
    url: 'https://example.org/workspace/', max_pages: 28, max_depth: 1, max_concurrency: 3,
    domain_allowlist: ['example.org'], respect_robots_txt: true, crawl_delay_ms: 500,
    reuse_cache: true, capture_mode: 'auto', ocr_policy: 'tesseract', profile_id: 'research',
  });
  await click('crawl-close');
  el('capture-mode').value = 'pdf';
  el('ocr-policy').value = '';
  await click('crawl-btn');
  await click('crawl-recover');
  const recovered = requests.filter(item => item.path === '/jobs/crawl')[1];
  assert.equal(recovered.body, initial.body);
  assert.equal(recovered.key, initial.key);
  await until(() => el('crawl-list-status').textContent.includes('of 12'), 'one durable admission');
  await until(() => el('crawl-status').textContent === 'completed', 'completed crawl');
  assert.equal(el('crawl-counts').textContent, '27 completed · 1 failed · 0 active · 0 queued');
  assert.equal(el('crawl-pages').children.length, 25);
  const pageRows = [...el('crawl-pages').children];
  await click('crawl-pages-next');
  assert.match(el('crawl-pages-status').textContent, /26–28 of 28/);
  assert.equal(el('crawl-pages').children.length, 3);
  pageRows.push(...el('crawl-pages').children);
  assert.equal(new Set(pageRows.map(row => row.children[0].textContent)).size, 28);
  const failedRows = pageRows.filter(row => row.children.some(child =>
    child.tagName === 'SMALL' && child.textContent.startsWith('failed ·')));
  assert.equal(failedRows.length, 1);
  assert.match(failedRows[0].textContent, /Authored page failed <script>/);
  const errorParagraph = failedRows[0].children.find(child =>
    child.tagName === 'P' && child.textContent.includes('Authored page failed <script>'));
  assert.ok(errorParagraph);
  assert.equal(errorParagraph.children.length, 0, 'failure markup remains literal text');
  assert.equal(htmlAssignments.length, 0, 'crawl outcomes never enter the HTML renderer');
  assert.equal(failedRows[0].children.some(child => child.tagName === 'BUTTON'), false);
  assert.equal(pageRows.filter(row => row.children.some(child =>
    child.tagName === 'BUTTON' && child.textContent === 'Open capture')).length, 27);
  await click('crawl-pages-previous');

  assert.equal(el('crawl-export').disabled, false);
  await click('crawl-export');
  assert.match(el('crawl-export-status').textContent, /Verified crawl downloaded.*capture warnings or pages left incomplete/);
  assert.equal(downloads.length, 1);
  assert.match(downloads[0].name, /^mdwb-crawl_.*\.jsonl$/);
  const corpus = (await downloads[0].blob.text()).trimEnd().split('\n').map(line => JSON.parse(line));
  assert.equal(corpus[0].schema, 'mdwb.crawl-export.v1');
  assert.equal(corpus[0].capture_count, 27);
  assert.equal(corpus[0].page_count, 28);
  assert.equal(corpus.at(-1).counts.failed, 1);
  assert.equal(corpus.at(-1).partial, true);
  assert.equal(corpus.filter(row => row.type === 'page' && row.status === 'success').length, 27);
  assert.ok(corpus.filter(row => row.type === 'page' && row.status === 'success').every(row =>
    row.markdown.includes('invoice') && row.artifact_sha256['out.md'] === row.markdown_sha256));
  damagedCrawlExport = true;
  await click('crawl-export');
  assert.match(el('crawl-export-status').textContent, /Could not export crawl/);
  assert.equal(downloads.length, 1, 'altered download never produces a corpus');
  let releaseExport;
  const blockedExport = { started: false, match: record => record.path.endsWith('/export.jsonl'),
    gate: new Promise(resolve => { releaseExport = resolve; }) };
  delayedResponse = blockedExport;
  const exporting = click('crawl-export');
  await until(() => blockedExport.started, 'in-flight corpus download');
  await click('crawl-export-cancel');
  releaseExport();
  await exporting;
  assert.equal(downloads.length, 1, 'cancelled download never saves a late response');
  assert.match(el('crawl-export-status').textContent, /Download cancelled/);
  assert.equal(el('crawl-export').disabled, false);

  el('crawl-query').value = 'invoice';
  await submit('crawl-search');
  await until(() => el('crawl-search-results').children.length === 10, 'crawl search first page');
  const firstResults = el('crawl-search-results').textContent;
  await click('crawl-search-next');
  assert.match(el('crawl-search-status').textContent, /Matches 11–20/);
  assert.notEqual(el('crawl-search-results').textContent, firstResults);
  await click('crawl-search-next');
  assert.match(el('crawl-search-status').textContent, /Matches 21–27/);
  assert.equal(el('crawl-search-next').disabled, true);
  await click('crawl-search-previous');
  await click('crawl-search-previous');
  assert.equal(el('crawl-search-results').textContent, firstResults);
  const searches = requests.filter(item => item.path === '/jobs/search').map(item => JSON.parse(item.body));
  const expected = { ...searches[0] };
  for (const request of searches) {
    const { cursor, ...fields } = request;
    assert.deepEqual(fields, expected);
    assert.equal(fields.state, 'DONE');
    assert.equal(fields.mode, 'lexical');
  }
  const capturePosts = requests.filter(item => item.path === '/jobs' && item.method === 'POST').length;
  await el('crawl-search-results').children[0].children[0].emit('click');
  await until(() => el('status-text').textContent.includes('Verified match'), 'source-bound reader match');
  assert.ok(htmlAssignments.some(html => html.includes('<h1>Captured page</h1>')));
  assert.ok(!htmlAssignments.some(html => html.includes('Authored page failed')));
  assert.equal(el('crawl-workspace').open, false);
  assert.ok(el('raw-content').children.some(child => child.tagName === 'MARK'));
  await click('cite-selection');
  await until(() => el('source-content').children.some(child => child.tagName === 'FIGURE'), 'verified source screenshot');
  assert.ok(requests.some(item => item.path.endsWith('/cite')));
  assert.ok(requests.some(item => item.path.endsWith('/artifact/artifact/tiles/tile_0000.png')));
  assert.match(el('source-status').textContent, /Verified screenshot/);
  await click('source-close');
  assert.equal(requests.filter(item => item.path === '/jobs' && item.method === 'POST').length, capturePosts);

  await click('crawl-btn');
  await until(() => el('crawl-status').textContent === 'completed', 'reopened completed crawl');
  el('crawl-query').value = 'invoice';
  await submit('crawl-search');
  await until(() => el('crawl-search-results').children.length === 10, 'reopened search');
  const previousText = el('raw-content').textContent;
  damagedMarkdown = true;
  await el('crawl-search-results').children[0].children[0].emit('click');
  await until(() => el('error-message').textContent.includes('changed'), 'refused changed source');
  assert.equal(el('raw-view').style.display, 'none');
  assert.equal(el('rendered-view').style.display, 'none');
  assert.equal(el('error-view').style.display, 'flex');
  assert.equal(el('raw-content').textContent, previousText, 'unverified response never replaces reader text');

  await click('crawl-btn');
  await until(() => el('crawl-status').textContent === 'completed', 'return to workspace');
  el('crawl-url').value = 'https://example.org/slow';
  el('capture-mode').value = 'screenshot';
  el('crawl-limit').value = '1';
  el('crawl-depth').value = '0';
  await submit('crawl-create');
  await until(() => el('crawl-counts').textContent.includes('1 active'), 'active child');
  assert.equal(el('crawl-export').disabled, true, 'active frontiers cannot be exported');
  const beforeClose = requests.filter(item => item.path.endsWith('/cancel')).length;
  await click('crawl-close');
  await delay(2200);
  assert.equal(requests.filter(item => item.path.endsWith('/cancel')).length, beforeClose);
  await click('crawl-btn');
  await until(() => !el('crawl-cancel').disabled, 'reopened running crawl');
  await click('crawl-cancel');
  await until(() => el('crawl-status').textContent === 'cancelled', 'cancelled crawl after drain');
  assert.equal(el('crawl-cancel').disabled, true);
  assert.equal(requests.filter(item => item.path.endsWith('/cancel')).length, beforeClose + 1);

  await until(() => el('crawl-list').children.some(item =>
    item.children[0].textContent.startsWith('https://example.org/workspace/')), 'refreshed crawl catalog');
  await chooseCrawl('https://example.org/workspace/');
  let release;
  const pending = { started: false, gate: new Promise(resolve => { release = resolve; }) };
  delayedSearch = pending;
  el('crawl-query').value = 'invoice';
  await submit('crawl-search');
  await until(() => pending.started, 'delayed private search');
  const accessForm = document.body.children[0];
  await accessForm.children[2].emit('click');
  const afterLogout = requests.length;
  assert.equal(el('crawl-workspace').open, false);
  assert.equal(el('crawl-url').value, '');
  assert.equal(el('crawl-query').value, '');
  assert.equal(el('crawl-list').children.length, 0);
  assert.equal(el('crawl-pages').children.length, 0);
  assert.equal(el('crawl-search-results').children.length, 0);
  assert.equal(el('crawl-identity').textContent, '');
  release();
  await delay(100);
  assert.equal(el('crawl-search-results').children.length, 0, 'late private response stays cleared');
  accessForm.children[0].children[0].value = bob;
  await accessForm.emit('submit');
  await click('crawl-btn');
  await until(() => el('crawl-list').children.length === 1, 'new owner catalog');
  assert.match(el('crawl-list').textContent, /bob-saved-0/);
  assert.ok(!el('crawl-list').textContent.includes('workspace'));
  assert.ok(!requests.slice(afterLogout).some(item => item.auth === alice));
  await click('crawl-close');
  console.log(JSON.stringify({ captures: 28, searches: searches.length, cancelled: true, isolated: true }));
})().catch(error => { console.error(error.stack); process.exit(1); });
"""
    )
    result = subprocess.run(
        [
            node,
            "--experimental-vm-modules",
            "-e",
            script,
            str(WEB_ROOT),
            crawl_workspace_api["base"],
            crawl_workspace_api["keys"]["alice"],
            crawl_workspace_api["keys"]["bob"],
        ],
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-8000:] + result.stdout[-2000:]
    assert json.loads(result.stdout.splitlines()[-1])["isolated"]
    captured = crawl_workspace_api["captured"]
    assert len([item for item in captured if "/workspace/" in item["url"]]) == 28
    assert all(
        item["request"].profile_id == "research"
        and item["request"].ocr_policy == "tesseract"
        and item["request"].capture_mode == "auto"
        for item in captured
        if "/workspace/" in item["url"]
    )


async def test_crawl_workspace_native_controls_search_and_owner_reset(crawl_workspace_api):
    """Use the shipped HTML/CSS and real service, with native keyboard actions."""
    base, keys = crawl_workspace_api["base"], crawl_workspace_api["keys"]
    async with async_playwright() as playwright:
        browser = await _launch_ui_browser(playwright)
        context = await browser.new_context(viewport={"width": 390, "height": 844})
        page = await context.new_page()
        errors, captures = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "request",
            lambda request: (
                captures.append(request.url)
                if (request.method == "POST" and urlparse(request.url).path == "/jobs")
                else None
            ),
        )

        async def local_only(route):
            if route.request.url.startswith(base + "/"):
                await route.continue_()
            else:
                await route.abort()

        await page.route("**/*", local_only)
        try:
            await page.goto(base + "/browser")
            await page.get_by_role("textbox", name="API key").fill(keys["alice"])
            await page.get_by_role("button", name="Sign in", exact=True).click()
            await page.get_by_role("status").filter(has_text="Signed in").wait_for()
            await page.get_by_role("button", name="Site crawls", exact=True).click()
            await expect(page.locator("#crawl-list > li")).to_have_count(10)
            await page.locator("#crawl-list-next").click()
            await expect(page.locator("#crawl-list-status")).to_have_text("Crawls 11–11 of 11")
            await page.locator("#crawl-url").fill("https://example.org/workspace/")
            await page.locator("#crawl-limit").fill("2")
            await page.locator("#crawl-start").click()
            await expect(page.locator("#crawl-status")).to_have_text("completed", timeout=20000)
            await expect(page.locator("#crawl-counts")).to_contain_text("2 completed")
            async with page.expect_download() as transfer:
                await page.locator("#crawl-export").click()
            download = await transfer.value
            exported_path = await download.path()
            assert exported_path is not None
            corpus = [json.loads(line) for line in Path(exported_path).read_text().splitlines()]
            assert corpus[0]["schema"] == "mdwb.crawl-export.v1"
            assert corpus[0]["capture_count"] == 2
            assert corpus[-1]["counts"]["pending"] == 26
            assert corpus[-1]["partial"] is True
            assert all(
                "invoice" in row["markdown"] for row in corpus if row.get("status") == "success"
            )
            await expect(page.locator("#crawl-export-status")).to_contain_text(
                "Verified crawl downloaded"
            )
            # Page limits leave queued URLs; terminal state must still stop polling.
            await expect(page.locator("#crawl-cancel")).to_be_disabled()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.locator("#crawl-query").fill("invoice")
            await page.locator("#crawl-query").press("Enter")
            await expect(page.locator("#crawl-search-results > li")).to_have_count(2)
            await page.locator("#crawl-search-results button").first.click()
            await expect(page.locator("#raw-content mark")).to_contain_text("invoice")
            await page.get_by_role("button", name="Verify match", exact=True).click()
            await expect(page.locator("#source-content img")).to_be_visible()
            await page.locator("#source-close").click()
            await page.get_by_role("button", name="Site crawls", exact=True).click()
            await page.keyboard.press("Escape")
            await expect(page.locator("#crawl-workspace")).not_to_be_visible()
            await page.get_by_role("button", name="Sign out", exact=True).click()
            await expect(page.locator("#raw-content")).to_be_empty()
            await expect(page.locator("#crawl-list")).to_be_empty()
            await page.get_by_role("textbox", name="API key").fill(keys["bob"])
            await page.get_by_role("button", name="Sign in", exact=True).click()
            await page.get_by_role("status").filter(has_text="Signed in").wait_for()
            await page.get_by_role("button", name="Site crawls", exact=True).click()
            await expect(page.locator("#crawl-list > li")).to_have_count(1)
            await expect(page.locator("#crawl-list")).to_contain_text("bob-saved-0")
            assert captures == []
            assert errors == []
        finally:
            await context.close()
            await browser.close()


@pytest.fixture
def data_inspector_api(crawl_workspace_api):
    """Authored stored data with real ownership, extraction and screenshot evidence."""
    api = crawl_workspace_api
    store = api["store"]
    formula = '=HYPERLINK("https://example.org","open")'
    rows = [f"| {formula} | $42 | | [net](https://example.org/hidden/456) \\| **gross** |"]
    rows.append("| Repeated | $42 | | " + "x" * 8200 + " |")
    rows.extend("| Repeated | $42 | | plain |" for _ in range(227))
    rows.append("| Last row | $42 | | literal &lt;script&gt;example()&lt;/script&gt; |")
    body = (
        "# Captured data 🧾\n\nEarlier text\u2028More text.\n\n| Name | Amount | Empty | Note |\n|---|---|---|---|\n"
        + "\n".join(rows)
    )
    body += "\n\n" + "\n\n".join("Entry 🧾 $19.50 due on 2026-12-14." for _ in range(215))
    body += "\n\n[Reference](https://example.org/12345)\n\n```text\n$9999 on 2099-01-01\n```\n\n"
    body += "| Label | Value |\n|---|---|\n| Additional table | Tail |\n\n" * 50
    body += "| Label | Value |\n|---|---|\n| Final table | Final value |\n"
    tile = _fixture_tile("Receipt $42")
    paths = {}
    for job_id, owner, article in (
        ("alice-data", "alice", body),
        ("alice-empty", "alice", "# Empty\n\nNo tabular or numeric data."),
        ("bob-data", "bob", "# Private\n\nBob's private amount is $7391."),
    ):
        token = AUTH_CONTEXT.set(authenticate(api["keys"][owner], store, main.settings))
        try:
            claim_resource(store, f"job:{job_id}")
            url = f"https://example.org/{job_id}"
            run_paths = store.allocate_run(
                job_id=job_id, url=url, started_at=datetime.now(timezone.utc)
            )
            store.write_tiles(job_id=job_id, tiles=[tile])
            store.write_manifest(
                job_id=job_id,
                manifest={
                    "url": url,
                    "tiles_total": 1,
                    "sweep_stats": {"truncated_by_max_steps": job_id == "alice-data"},
                },
            )
            store.write_markdown(
                job_id=job_id,
                content=stitch_markdown([article], [tile], job_id=job_id).markdown,
                index_sections=False,
            )
            store.write_links(job_id=job_id, links=[])
            store.update_status(
                job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc)
            )
            _publish_source_fixture(store, job_id)
            paths[job_id] = str(run_paths.markdown_path)
        finally:
            AUTH_CONTEXT.reset(token)
    return {**api, "paths": paths, "formula": formula}


def test_data_inspector_modules_page_verify_export_and_clear_with_real_api(data_inspector_api):
    """Shipped JS, actual authenticated routes and SQLite; no extraction stubs.

    The DOM adapter handles event/state boundaries and captures download blobs.
    Native parsing, focus, geometry and CSS remain a separate browser test.
    """
    node = shutil.which("node")
    assert node, "Node is required for browser protocol checks"
    script = (
        _BROWSER_MODULE_HARNESS
        + r"""
const fixture = JSON.parse(process.argv[5]);
const source = fs.readFileSync(fixture.path, 'utf8');
function descendants(node) {
  return [node, ...(node.children || []).flatMap(child => typeof child === 'object' ? descendants(child) : [])];
}
function rows() {
  return el('data-content').children[0].children.find(node => node.tagName === 'TBODY').children;
}
function action(node, label) {
  const button = descendants(node).find(child => child.tagName === 'BUTTON' && child.textContent === label);
  assert.ok(button, `Missing action ${label}`);
  return button.emit('click');
}
async function chooseData(kind) {
  el('data-kind').value = kind;
  await el('data-kind').emit('change');
  await until(() => !el('data-json').disabled, `${kind} data loaded`);
  assert.ok(!el('data-json').disabled, el('data-status').textContent);
}
async function openSaved(id) {
  await window.mdwbBrowser.loadUrl(`https://example.org/${id}`, { savedJobId: id });
  assert.ok(!el('data-open').disabled, el('error-message').textContent);
}
function holdResponse(match) {
  let release;
  const pending = { match, started: false, gate: new Promise(resolve => { release = resolve; }), release: () => release() };
  delayedResponse = pending;
  return pending;
}
(async () => {
  await client.link(() => { throw new Error('Unexpected client import'); });
  await client.evaluate();
  await browser.link(() => client);
  await browser.evaluate();
  await until(() => document.body.children.length && el('profile').options.length === 2, 'auth/profile initialization');
  assert.equal(el('data-open').disabled, true);
  await openSaved('alice-data');
  const historyCount = window.mdwbBrowser.state.history.length;
  const renderCount = htmlAssignments.length;
  await click('data-open');
  assert.equal(el('data-inspector').open, true);
  assert.equal(el('data-table-total').textContent, '52');
  assert.equal(el('data-table-index').max, '52');
  assert.match(el('data-status').textContent, /Table 1 of 52 · Rows 1–25 of 230/);
  assert.match(el('data-warnings').textContent, /capture may be incomplete/i);
  assert.equal(rows().length, 25);
  assert.ok(el('data-content').textContent.includes(fixture.formula));
  assert.equal(rows()[0].children[3].getAttribute('aria-label'), 'Empty cell');
  const visited = [];
  while (true) {
    visited.push(...rows().map(row => Number(row.children[0].textContent)));
    if (el('data-next').disabled) break;
    await click('data-next');
  }
  assert.deepEqual(visited, Array.from({ length: 230 }, (_, index) => index + 1));
  assert.match(el('data-content').textContent, /Last row/);
  assert.match(el('data-content').textContent, /example\(\)/);
  assert.equal(htmlAssignments.length, renderCount, 'extracted cell text never enters the HTML renderer');
  await click('data-json');
  assert.equal(downloads.length, 1, el('data-export-status').textContent);
  const table = JSON.parse(await downloads[0].blob.text());
  assert.equal(table.complete, true);
  assert.equal(table.capture_partial, true);
  assert.match(table.warnings.join(' '), /viewport-sweep limit/);
  assert.equal(table.total_rows, 230);
  assert.equal(table.rows.length, 230);
  assert.equal(table.table_index, 0);
  assert.equal(table.rows[0][0].text, fixture.formula);
  assert.equal(table.rows[0][2].text, '');
  assert.equal(table.rows[0][3].text, 'net | gross');
  assert.equal(table.headers.length, 4);
  assert.ok(table.rows[0][3].spans.length > 1, 'hidden link destination splits source quotations');
  assert.deepEqual(table.rows[1][3].spans.map(span => Array.from(span.quote).length), [8192, 8]);
  assert.equal(table.rows[229][0].text, 'Last row');
  const digest = Buffer.from(await webcrypto.subtle.digest('SHA-256', new TextEncoder().encode(source))).toString('hex');
  assert.equal(table.markdown_sha256, digest);
  const sourceChars = Array.from(source);
  for (const cell of [...table.headers, ...table.rows.flat()]) {
    for (const span of cell.spans) assert.equal(sourceChars.slice(span.start_char, span.end_char).join(''), span.quote);
  }
  await click('data-csv');
  assert.equal(downloads.length, 2, el('data-export-status').textContent);
  const tableCsv = await downloads[1].blob.text();
  assert.match(tableCsv, /'=HYPERLINK\(""https:\/\/example.org"",""open""\)/);
  assert.match(downloads[1].name, /alice-data-table-1\.csv$/);

  el('data-table-index').value = '52';
  await submit('data-table-controls');
  await until(() => !el('data-json').disabled, 'table 52 loaded');
  assert.match(el('data-status').textContent, /Table 52 of 52 · Rows 1–1 of 1/);
  assert.match(el('data-content').textContent, /Final table/);
  assert.equal(el('data-table-next').disabled, true);
  await click('data-table-previous');
  await until(() => !el('data-json').disabled, 'table 51 loaded');
  assert.match(el('data-status').textContent, /Table 51 of 52/);
  await chooseData('number');
  assert.match(el('data-status').textContent, /Values 1–25 of 445/);
  assert.ok(!el('data-content').textContent.includes('$9999'));
  await click('data-next');
  assert.match(el('data-status').textContent, /Values 26–50 of 445/);
  await chooseData('date');
  assert.match(el('data-status').textContent, /Values 1–25 of 215/);
  await click('data-json');
  assert.equal(downloads.length, 3, el('data-export-status').textContent);
  const dates = JSON.parse(await downloads[2].blob.text());
  assert.equal(dates.kind, 'date');
  assert.equal(dates.total_values, 215);
  assert.equal(dates.values.length, 215);
  assert.ok(dates.values.every(value => value.kind === 'date' && value.text === '2026-12-14'));
  assert.equal(new Set(dates.values.map(value => value.start_char)).size, 215);
  for (const value of dates.values) assert.equal(sourceChars.slice(value.start_char, value.end_char).join(''), value.text);
  await click('data-csv');
  assert.equal(downloads.length, 4, el('data-export-status').textContent);
  const valuesCsv = await downloads[3].blob.text();

  await click('data-next');
  await action(rows()[0], 'Verify screenshot');
  await until(() => el('source-status').textContent.includes('Verified screenshot'), 'source screenshot verification');
  const cite = requests.filter(record => record.path.endsWith('/cite')).at(-1);
  assert.deepEqual(JSON.parse(cite.body), {
    span: '2026-12-14', start_char: dates.values[25].start_char, markdown_sha256: digest,
  });
  assert.ok(descendants(el('source-content')).some(node => node.tagName === 'IMG' && node.src.startsWith('blob:')));
  await click('source-close');
  await action(rows()[0], 'Show source text');
  assert.equal(el('data-inspector').open, false);
  const mark = el('raw-content').children.find(node => node.tagName === 'MARK');
  assert.equal(mark.textContent, '2026-12-14');
  assert.equal(el('raw-content').textContent, source, 'source highlighting preserves original Markdown');
  assert.equal(Array.from(el('raw-content').children[0]).length, dates.values[25].start_char);
  assert.equal(window.mdwbBrowser.state.history.length, historyCount);
  assert.equal(el('profile').value, '');

  await click('data-open');
  let mutated = false;
  responseObserver = async (record, response) => {
    if (record.path.endsWith('/tables/0') && record.query.get('limit') === '200' && record.query.get('offset') === '0') {
      assert.equal(response.status, 200);
      await response.clone().arrayBuffer();
      fs.writeFileSync(fixture.path, source + '\nRevised after the first export page.');
      mutated = true;
      responseObserver = null;
    }
  };
  try {
    await click('data-json');
    assert.equal(mutated, true);
    assert.equal(downloads.length, 4, 'a stale second page must not produce a partial file');
    assert.match(el('data-export-status').textContent, /No file was saved.*changed/);
  } finally { fs.writeFileSync(fixture.path, source); responseObserver = null; }

  const heldExport = holdResponse(record => record.path.endsWith('/tables/0') && record.query.get('limit') === '200');
  const exporting = click('data-json');
  await until(() => heldExport.started, 'held export response');
  assert.equal(el('data-export-cancel').hidden, false);
  await click('data-export-cancel');
  heldExport.release();
  await exporting;
  assert.match(el('data-export-status').textContent, /Export cancelled. No file was saved/);
  assert.equal(downloads.length, 4);

  const heldNavigation = holdResponse(record => record.path.endsWith('/tables/0') && record.query.get('offset') === '25');
  const navigating = click('data-next');
  await until(() => heldNavigation.started, 'data response before navigation');
  await openSaved('alice-empty');
  heldNavigation.release();
  await navigating;
  assert.equal(el('data-inspector').open, false);
  assert.equal(el('data-content').textContent, '');
  assert.equal(el('data-identity').textContent, '');
  await click('data-open');
  assert.match(el('data-status').textContent, /No Markdown tables/);
  assert.equal(el('data-json').disabled, true);
  await chooseData('values');
  assert.match(el('data-status').textContent, /No values/);
  await click('data-json');
  const empty = JSON.parse(await downloads.at(-1).blob.text());
  assert.equal(empty.total_values, 0);
  assert.deepEqual(empty.values, []);
  assert.equal(empty.complete, true);

  await openSaved('alice-data');
  await click('data-open');
  const heldProfile = holdResponse(record => record.path.endsWith('/tables/0') && record.query.get('limit') === '200');
  const profileExport = click('data-json');
  await until(() => heldProfile.started, 'data response before profile reset');
  el('profile').value = 'research';
  await el('profile').emit('change');
  heldProfile.release();
  await profileExport;
  assert.equal(el('data-inspector').open, false);
  assert.equal(el('data-content').textContent, '');
  assert.equal(el('data-identity').textContent, '');
  assert.equal(el('data-export-status').textContent, '');
  assert.equal(downloads.length, 5, 'profile change cancels private exports');
  assert.equal(el('data-open').disabled, true);

  await openSaved('alice-data');
  await click('data-open');
  const heldLogout = holdResponse(record => record.path.endsWith('/tables/0') && record.query.get('offset') === '25');
  const signingOut = click('data-next');
  await until(() => heldLogout.started, 'private response before logout');
  const accessForm = document.body.children[0];
  await accessForm.children[2].emit('click');
  const afterLogout = requests.length;
  heldLogout.release();
  await signingOut;
  assert.equal(el('data-inspector').open, false);
  assert.equal(el('data-content').textContent, '');
  assert.equal(el('data-identity').textContent, '');
  assert.equal(el('data-kind').value, 'tables');
  assert.equal(el('data-export-status').textContent, '');
  assert.equal(el('data-open').disabled, true);
  accessForm.children[0].children[0].value = bob;
  await accessForm.emit('submit');
  await openSaved('bob-data');
  await click('data-open');
  await chooseData('number');
  assert.match(el('data-content').textContent, /\$7391/);
  assert.ok(!el('data-content').textContent.includes('$42'));
  assert.ok(!requests.slice(afterLogout).some(record => record.auth === alice));
  await openSaved('alice-data').then(() => assert.fail('cross-owner data must not open'), () => {});
  assert.equal(el('data-open').disabled, true);
  assert.match(el('error-title').textContent, /Could not open saved capture/);
  assert.equal(el('data-content').textContent, '');
  assert.ok(!requests.some(record => record.method === 'POST' && record.path === '/jobs'), 'data inspection never recaptures');
  const pages = requests.filter(record => /\/(?:tables\/\d+|values)$/.test(record.path));
  assert.ok(pages.length > 20);
  assert.ok(pages.every(record => record.query.get('markdown_sha256')?.length === 64));
  assert.ok(pages.some(record => record.path.endsWith('/tables/51')));
  assert.ok(pages.some(record => record.path.endsWith('/tables/0') && record.query.get('offset') === '200' && record.query.get('limit') === '200'));
  console.log(JSON.stringify({ table_csv: tableCsv, values_csv: valuesCsv, digest, isolated: true, downloads: downloads.length }));
})().catch(error => { console.error(error.stack); process.exit(1); });
"""
    )
    result = subprocess.run(
        [
            node,
            "--experimental-vm-modules",
            "-e",
            script,
            str(WEB_ROOT),
            data_inspector_api["base"],
            data_inspector_api["keys"]["alice"],
            data_inspector_api["keys"]["bob"],
            json.dumps(
                {
                    "path": data_inspector_api["paths"]["alice-data"],
                    "formula": data_inspector_api["formula"],
                }
            ),
        ],
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-8000:] + result.stdout[-2000:]
    output = json.loads(result.stdout.splitlines()[-1])
    assert output["isolated"] and output["downloads"] == 5
    table = list(csv.reader(io.StringIO(output["table_csv"])))
    assert len(table) == 231
    assert table[0][-4:] == ["Name", "Amount", "Empty", "Note"]
    assert table[1][-4:] == ["'" + data_inspector_api["formula"], "$42", "", "net | gross"]
    assert table[-1][-4] == "Last row"
    assert [int(row[6]) for row in table[1:]] == list(range(230))
    assert all(
        row[0] == "alice-data" and row[2] == output["digest"] and row[3] == "true"
        for row in table[1:]
    )
    values = list(csv.DictReader(io.StringIO(output["values_csv"])))
    assert len(values) == 215
    assert all(row["kind"] == "date" and row["text"] == "2026-12-14" for row in values)
    assert len({row["start_char"] for row in values}) == 215
    assert data_inspector_api["captured"] == []


async def test_data_inspector_native_table_export_source_and_empty_capture(data_inspector_api):
    """Actual mobile browser rendering, dialog focus, safe cells and downloads."""
    base, keys = data_inspector_api["base"], data_inspector_api["keys"]
    async with async_playwright() as playwright:
        browser = await _launch_ui_browser(playwright)
        context = await browser.new_context(
            viewport={"width": 390, "height": 844}, accept_downloads=True
        )
        page = await context.new_page()
        errors, captures = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "request",
            lambda request: (
                captures.append(request.url)
                if (request.method == "POST" and urlparse(request.url).path == "/jobs")
                else None
            ),
        )

        async def local_only(route):
            if route.request.url.startswith(base + "/"):
                await route.continue_()
            else:
                await route.abort()

        await page.route("**/*", local_only)
        try:
            await page.goto(base + "/browser")
            await page.get_by_role("textbox", name="API key").fill(keys["alice"])
            await page.get_by_role("button", name="Sign in", exact=True).click()
            await page.get_by_role("status").filter(has_text="Signed in").wait_for()
            await page.locator("#saved-btn").click()
            await page.locator(".saved-open").filter(has_text="alice-data").click()
            await page.get_by_role("button", name="Captured data", exact=True).click()
            await expect(page.locator("#data-close")).to_be_focused()
            await expect(page.locator("#data-status")).to_have_text(
                "Table 1 of 52 · Rows 1–25 of 230"
            )
            await expect(page.locator("#data-content tbody tr")).to_have_count(25)
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.locator("#data-table-index").fill("52")
            await page.locator("#data-table-index").press("Enter")
            await expect(page.locator("#data-content")).to_contain_text("Final table")
            await page.locator("#data-table-index").fill("1")
            await page.locator("#data-table-index").press("Enter")
            await expect(page.locator("#data-status")).to_contain_text("Table 1 of 52")
            async with page.expect_download() as download_event:
                await page.locator("#data-json").click()
            download = await download_event.value
            path = await download.path()
            assert path is not None
            exported = json.loads(Path(path).read_text())
            assert exported["complete"] and len(exported["rows"]) == 230
            await page.locator("#data-kind").select_option("date")
            await expect(page.locator("#data-status")).to_contain_text("Values 1–25 of 215")
            await page.locator("#data-next").click()
            await expect(page.locator("#data-status")).to_contain_text("Values 26–50 of 215")
            first = page.locator("#data-content tbody tr").first
            await first.locator("summary").click()
            await first.get_by_role("button", name="Verify screenshot").click()
            await expect(page.locator("#source-content img")).to_be_visible()
            await page.locator("#source-close").click()
            await first.get_by_role("button", name="Show source text").click()
            await expect(page.locator("#data-inspector")).not_to_be_visible()
            await expect(page.locator("#raw-content mark")).to_have_text("2026-12-14")
            await page.locator("#data-open").click()
            await page.keyboard.press("Escape")
            await expect(page.locator("#data-inspector")).not_to_be_visible()
            await expect(page.locator("#data-open")).to_be_focused()
            await page.locator("#saved-btn").click()
            await page.locator(".saved-open").filter(has_text="alice-empty").click()
            await page.locator("#data-open").click()
            await expect(page.locator("#data-status")).to_contain_text("No Markdown tables")
            await page.locator("#data-kind").select_option("values")
            await expect(page.locator("#data-status")).to_contain_text("No values")
            assert captures == []
            assert errors == []
        finally:
            await context.close()
            await browser.close()


def _persist_search_captures(store: Store, settings):
    """Authored OCR text and PNG evidence, without pretending to qualify OCR."""
    keys = {}
    with store.session() as session:
        for owner in ("alice", "bob"):
            keys[owner], _ = create_api_key(session, owner, owner=owner, rate_limit=1000)
    quote = "The monthly invoice costs $19."
    tile = _fixture_tile(quote)
    authored = {
        "alice-pricing": (
            "alice",
            "# Plans\n\n"
            + quote
            + '\n\n## Examples\n\n```html\n<img src=x onerror="window.searchMarker=7319">\n```',
        ),
        "alice-guide": ("alice", "# Guide\n\nAn invoice records paid purchases."),
        "bob-private": ("bob", "# Private\n\nPrivate invoice secret 7391."),
    }
    markdown = {}
    for job_id, (owner, body) in authored.items():
        token = AUTH_CONTEXT.set(authenticate(keys[owner], store, settings))
        try:
            claim_resource(store, f"job:{job_id}")
            url = f"https://example.org/{job_id}"
            paths = store.allocate_run(
                job_id=job_id,
                url=url,
                started_at=datetime.now(timezone.utc),
            )
            store.write_tiles(job_id=job_id, tiles=[tile])
            store.write_manifest(job_id=job_id, manifest={"url": url, "tiles_total": 1})
            # Deliberately unindexed, so the explicit UI indexing action must
            # create its real source bindings before vector search can use them.
            markdown[job_id] = stitch_markdown([body], [tile], job_id=job_id).markdown
            paths.markdown_path.write_text(markdown[job_id], encoding="utf-8")
            store.write_links(job_id=job_id, links=[])
            store.write_dom_overlay(
                job_id=job_id,
                overlay=[
                    {
                        "text": quote,
                        "viewport_y_offset": 0,
                        "css_box": {"x": 8, "y": 40, "width": 250, "height": 20},
                    }
                ]
                if job_id == "alice-pricing"
                else [],
            )
            store.update_status(
                job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc)
            )
            _publish_source_fixture(store, job_id)
        finally:
            AUTH_CONTEXT.reset(token)
    return keys, markdown, tile


@pytest.fixture
async def search_browser(tmp_path, monkeypatch):
    """Actual authenticated HTTP/SQLite/search/citation with a native browser."""
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    settings = replace(
        main.settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-Research-Key",
        telemetry=replace(main.settings.telemetry, prometheus_port=0),
        embedders=replace(main.settings.embedders, default_model="hash-bucket-v1"),
    )
    manager = JobManager(store=store)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(main, "_crawler", CrawlOrchestrator(job_manager=manager))
    keys, markdown, tile = _persist_search_captures(store, settings)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(main.app, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert server.started, "actual search API server failed to start"
        async with async_playwright() as playwright:
            browser = await _launch_ui_browser(playwright)
            context = await browser.new_context()
            page = await context.new_page()
            requests, errors = [], []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on(
                "request",
                lambda request: requests.append(
                    (
                        request.method,
                        urlparse(request.url).path,
                        request.post_data_json if request.post_data else None,
                    )
                ),
            )

            async def local_only(route):
                if route.request.url.startswith(base + "/"):
                    await route.continue_()
                else:
                    await route.abort()

            await page.route("**/*", local_only)
            try:
                await page.goto(base + "/")
                await page.get_by_role("textbox", name="API key").fill(keys["alice"])
                await page.get_by_role("button", name="Sign in", exact=True).click()
                await page.get_by_role("status").filter(has_text="Signed in").wait_for()
                await page.locator('[data-tab-target="search"]').click()
                await page.locator('[data-search-model] option[value="hash-bucket-v1"]').wait_for(
                    state="attached"
                )
                yield SearchBrowser(page, store, markdown, keys, requests, errors, tile)
            finally:
                await context.close()
                await browser.close()
    finally:
        server.should_exit = True
        await asyncio.to_thread(thread.join, 5)
        listener.close()
        store.engine.dispose()
        assert not thread.is_alive(), "actual search API server did not shut down"


async def test_saved_browser_opens_owned_markdown_and_exports_without_recapture(
    search_browser, monkeypatch
):
    page = search_browser.page
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings, rendering=replace(main.settings.rendering, executable="missing-fmd")
        ),
    )
    await page.goto(urljoin(page.url, "/browser"))
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.locator("#saved-btn").click()
    await expect(page.locator("#saved-results button")).to_have_count(2)
    assert "bob-private" not in await page.content()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await page.get_by_label("URL contains").fill("pricing")
    await page.get_by_label("URL contains").press("Enter")
    await expect(page.locator("#saved-results button")).to_have_count(1)
    await page.locator("#saved-results button").click()
    await expect(page.locator("#rendered-content")).to_contain_text(
        "The monthly invoice costs $19."
    )
    await expect(page.locator("#url-input")).to_have_value("https://example.org/alice-pricing")
    async with page.expect_download() as saving:
        await page.locator("#download-md-btn").click()
    download = await saving.value
    assert download.suggested_filename == "mdwb-alice-pricing.md"
    markdown = search_browser.markdown["alice-pricing"].encode()
    assert (await download.path()).read_bytes() == markdown
    await page.locator("#preview-html-btn").click()
    await expect(page.locator("#status-text")).to_contain_text("Install fmd")
    assert (
        "POST",
        "/jobs/alice-pricing/exports",
        {
            "format": "html",
            "markdown_sha256": hashlib.sha256(markdown).hexdigest(),
        },
    ) in search_browser.requests
    assert not any(
        method == "POST" and path == "/jobs" for method, path, _ in search_browser.requests
    )
    assert search_browser.errors == []


async def test_reader_cites_verified_search_match_and_selected_occurrence(search_browser):
    from app.citations import SpanCitation

    page, store = search_browser.page, search_browser.store
    await page.goto(urljoin(page.url, "/browser"))
    await page.locator("#saved-btn").click()
    query = page.get_by_label("Captured text", exact=True)
    await query.fill("monthly")
    await query.press("Enter")
    await page.locator(".saved-excerpt").click()
    await page.get_by_role("button", name="Verify match").click()
    await expect(page.locator("#source-content img")).to_be_visible()
    await page.locator("#source-close").click()
    await page.locator("#rendered-btn").click()
    await (
        page.locator("#rendered-content p")
        .filter(has_text="monthly")
        .evaluate("node => { const sel = window.getSelection(); sel.selectAllChildren(node); }")
    )
    await page.get_by_role("button", name="Verify selection").click()
    await expect(page.locator("#source-content img")).to_be_visible()
    async with page.expect_download() as saved:
        await page.locator("#citation-download").click()
    artifact = await saved.value
    receipt = SpanCitation.model_validate_json((await artifact.path()).read_bytes())
    assert receipt.span == "The monthly invoice costs $19."
    assert receipt.job_id == "alice-pricing" and receipt.tile_sha256 == search_browser.tile.sha256
    source = search_browser.markdown[receipt.job_id]
    assert source[receipt.start_char : receipt.end_char] == receipt.span
    assert hashlib.sha256(source.encode()).hexdigest() == receipt.markdown_sha256
    await page.locator("#source-close").click()

    # The same literal on two tiles requires an exact raw selection.
    first = replace(search_browser.tile, index=0)
    second = replace(search_browser.tile, index=1)
    job_id = "alice-guide"
    store.write_tiles(job_id=job_id, tiles=[first, second])
    text = stitch_markdown(
        ["# Page one 🧭\n\nShared line", "Shared line"],
        [first, second],
        job_id=job_id,
        deduplicate_overlaps=False,
    ).markdown
    store.write_manifest(
        job_id=job_id, manifest={"url": "https://example.org/alice-guide", "tiles_total": 2}
    )
    store.resolve_artifact(job_id, "out.md").write_text(text, encoding="utf-8")
    _publish_source_fixture(store, job_id)
    await page.locator("#saved-btn").click()
    await page.locator(".saved-open").filter(has_text=job_id).click()
    await expect(page.locator("#rendered-content")).to_contain_text("Shared line")
    await (
        page.locator("#rendered-content p")
        .filter(has_text="Shared line")
        .last.evaluate("node => window.getSelection().selectAllChildren(node)")
    )
    await page.get_by_role("button", name="Verify selection").click()
    await expect(page.locator("#status-text")).to_contain_text("repeated")
    await page.locator("#raw-btn").click()
    await page.locator("#raw-content").evaluate("""root => {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        let node, last;
        while ((node = walker.nextNode())) if (node.data.includes('Shared line')) last = node;
        const start = last.data.lastIndexOf('Shared line');
        window.getSelection().setBaseAndExtent(last, start, last, start + 'Shared line'.length);
    }""")
    await page.get_by_role("button", name="Verify selection").click()
    await expect(page.locator("#source-status")).to_contain_text("Tile 1")
    assert (
        "POST",
        f"/jobs/{job_id}/cite",
        {
            "span": "Shared line",
            "start_char": text.rindex("Shared line"),
            "markdown_sha256": hashlib.sha256(text.encode()).hexdigest(),
        },
    ) in search_browser.requests
    assert not search_browser.errors


async def test_reader_find_pages_unicode_occurrences_and_verifies_selected_match(search_browser):
    page, store = search_browser.page, search_browser.store
    job_id = "alice-guide"
    body = (
        "# Guide 🧭\n\n"
        + "\n\n".join(f"Needle invoice {index:02d}." for index in range(28))
        + (
            '\n\n```html\n<img src=x onerror="window.findMarker=1"> Needle\n```\n\n'
            "[visible label](https://example.org/hidden-find-token)\n\n"
            "<!-- hidden-find-token -->\n"
        )
    )
    markdown = stitch_markdown([body], [search_browser.tile], job_id=job_id).markdown
    store.resolve_artifact(job_id, "out.md").write_text(markdown, encoding="utf-8")
    _publish_source_fixture(store, job_id)
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    await page.goto(urljoin(page.url, "/browser"))
    await expect(page.locator("#reader-find")).to_be_disabled()
    await page.locator("#saved-btn").click()
    await page.locator(".saved-open").filter(has_text=job_id).click()
    await expect(page.locator("#reader-find")).to_be_enabled()
    await page.keyboard.press("Control+f")
    field = page.get_by_label("Find captured text", exact=True)
    await expect(field).to_be_focused()
    await field.fill("needle")
    async with page.expect_response(
        lambda response: response.url.endswith(f"/{job_id}/find")
    ) as found:
        await field.press("Enter")
    first = await (await found.value).json()
    assert first["markdown_sha256"] == digest
    assert len(first["matches"]) == 25
    await expect(page.locator(".reader-match")).to_have_count(25)
    await expect(page.locator("#reader-status")).to_contain_text("More results available")
    await expect(page.locator("#reader-previous")).to_be_disabled()
    async with page.expect_response(
        lambda response: response.url.endswith(f"/{job_id}/find")
    ) as found:
        await page.locator("#reader-next").click()
    last = await (await found.value).json()
    assert last["start_char"] == first["next_start_char"] and last["next_start_char"] is None
    await expect(page.locator(".reader-match")).to_have_count(4)
    await expect(page.locator("#reader-status")).to_contain_text("Matches 26–29")
    await expect(page.locator("#reader-next")).to_be_disabled()
    assert await page.locator("#reader-results img, #reader-results script").count() == 0
    assert await page.evaluate("window.findMarker || 0") == 0
    await page.locator(".reader-match").first.click()
    await expect(page.locator("#raw-content mark")).to_have_text("Needle")
    assert await page.locator("#raw-content").text_content() == markdown
    match = last["matches"][0]
    assert (
        await page.locator("#raw-content mark").evaluate("node => node.previousSibling.textContent")
        == markdown[: match["start_char"]]
    )
    await page.get_by_role("button", name="Verify match", exact=True).click()
    await expect(page.locator("#source-content img")).to_be_visible()
    assert (
        "POST",
        f"/jobs/{job_id}/cite",
        {
            "span": "Needle",
            "start_char": match["start_char"],
            "markdown_sha256": digest,
        },
    ) in search_browser.requests
    await page.locator("#source-close").click()
    await page.locator("#reader-previous").click()
    await expect(page.locator(".reader-match")).to_have_count(25)
    await expect(page.locator("#reader-status")).to_contain_text("Matches 1–25")
    await page.get_by_label("Match case", exact=True).check()
    await field.fill("NEEDLE")
    await field.press("Enter")
    await expect(page.locator("#reader-status")).to_contain_text("No matching visible text")
    await page.get_by_label("Match case", exact=True).uncheck()
    await field.fill("hidden-find-token")
    await field.press("Enter")
    await expect(page.locator("#reader-status")).to_contain_text("No matching visible text")
    await expect(page.locator(".reader-match")).to_have_count(0)
    await page.keyboard.press("Escape")
    await expect(page.locator("#reader-panel")).to_be_hidden()
    await expect(page.locator("#reader-find")).to_be_focused()
    assert not any(
        method == "POST" and path == "/jobs" for method, path, _ in search_browser.requests
    )
    assert search_browser.errors == []


async def test_reader_contents_pages_duplicate_headings_and_refuses_changed_source(search_browser):
    page, store = search_browser.page, search_browser.store
    job_id = "alice-guide"
    body = (
        (
            "# Guide 🧭\n\n## Repeat\n\nFirst section.\n\n## Repeat\n\nSecond section.\n\n"
            "```markdown\n# Code heading\n```\n\n> # Quoted heading\n\n"
        )
        + "\n\n".join(f"## Part {index:02d}\n\nBody {index}." for index in range(51))
        + ("\n\nSetext **title**\n---\n\nFinal body.\n")
    )
    markdown = stitch_markdown([body], [search_browser.tile], job_id=job_id).markdown
    path = store.resolve_artifact(job_id, "out.md")
    path.write_text(markdown, encoding="utf-8")
    _publish_source_fixture(store, job_id)
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    await page.goto(urljoin(page.url, "/browser"))
    await page.locator("#saved-btn").click()
    await page.locator(".saved-open").filter(has_text=job_id).click()
    await page.locator("#reader-toc").click()
    await expect(page.locator(".reader-section")).to_have_count(50)
    await expect(page.locator("#reader-status")).to_contain_text("Headings 1–50 of 55")
    assert "Code heading" not in await page.locator("#reader-results").inner_text()
    assert "Quoted heading" not in await page.locator("#reader-results").inner_text()
    async with page.expect_response(
        lambda response: "/headings/Repeat?" in response.url
    ) as heading:
        await page.locator(".reader-section").filter(has_text="Occurrence 2").click()
    response = await heading.value
    assert parse_qs(urlparse(response.url).query) == {
        "occurrence": ["1"],
        "markdown_sha256": [digest],
    }
    await expect(page.locator("#rendered-content .reader-target")).to_have_text("Repeat")
    assert (
        await page.locator("#rendered-content .reader-target").evaluate(
            "node => [...node.parentElement.children].filter(el => el.tagName === 'H2').indexOf(node)"
        )
        == 1
    )
    await expect(page.locator("#rendered-view")).to_be_visible()
    await page.locator("#reader-next").click()
    await expect(page.locator(".reader-section")).to_have_count(5)
    await expect(page.locator("#reader-status")).to_contain_text("Headings 51–55 of 55")
    await expect(page.locator("#reader-next")).to_be_disabled()
    await page.locator(".reader-section").filter(has_text="Setext title").click()
    await expect(page.locator("#rendered-content .reader-target")).to_have_text("Setext title")
    await page.locator("#raw-btn").click()
    await page.locator("#reader-previous").click()
    await page.locator(".reader-section").first.click()
    await expect(page.locator("#raw-content mark")).to_contain_text("# Guide 🧭")
    assert await page.locator("#raw-content").text_content() == markdown
    path.write_text(markdown + "\nChanged after the contents were read.\n", encoding="utf-8")
    await page.locator(".reader-section").filter(has_text="Occurrence 2").click()
    await expect(page.locator("#reader-status")).to_contain_text("capture changed")
    await page.locator("#reader-toc").click()
    await expect(page.locator("#reader-status")).to_contain_text("capture changed")
    await expect(page.locator(".reader-section")).to_have_count(0)
    assert not any(
        method == "POST" and path == "/jobs" for method, path, _ in search_browser.requests
    )
    assert search_browser.errors == []


async def test_reader_discards_find_results_after_query_navigation_and_account_changes(
    search_browser,
):
    page = search_browser.page
    await page.goto(urljoin(page.url, "/browser"))
    await page.locator("#saved-btn").click()
    await page.locator(".saved-open").filter(has_text="alice-pricing").click()
    for change in ("query", "navigation", "account"):
        ready, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def delay_find(route):
            response = await route.fetch()
            assert response.status == 200
            ready.set()
            await release.wait()
            try:
                await route.fulfill(response=response)
            finally:
                delivered.set()

        await page.route("**/jobs/*/find", delay_find)
        try:
            await page.locator("#reader-find").click()
            field = page.get_by_label("Find captured text", exact=True)
            await field.fill("invoice")
            await field.press("Enter")
            await asyncio.wait_for(ready.wait(), 5)
            if change == "query":
                await field.fill("replacement")
            elif change == "navigation":
                await page.locator("#saved-btn").click()
                await page.locator(".saved-open").filter(has_text="alice-guide").click()
            else:
                await page.get_by_role("textbox", name="API key").fill(search_browser.keys["bob"])
                await page.get_by_role("button", name="Sign in", exact=True).click()
                await expect(page.locator("#reader-query")).to_have_value("")
                await expect(page.locator("#reader-find")).to_be_disabled()
            release.set()
            await asyncio.wait_for(delivered.wait(), 5)
            await page.evaluate(
                "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            )
            await expect(page.locator(".reader-match")).to_have_count(0)
            if change != "query":
                await expect(page.locator("#reader-panel")).to_be_hidden()
        finally:
            release.set()
            await page.unroute("**/jobs/*/find", delay_find)
    assert search_browser.errors == []


async def test_source_gallery_verifies_one_private_page_at_a_time(search_browser):
    page, store = search_browser.page, search_browser.store
    job_id = "alice-pricing"
    second = replace(_fixture_tile("Another page."), index=1)
    store.write_tiles(job_id=job_id, tiles=[search_browser.tile, second])
    manifest = {
        **store.read_manifest(job_id),
        "tiles_total": 2,
        "browser_transport": "pdfium",
        "artifact_sha256": store.capture_file_hashes(job_id),
    }
    store.write_manifest(job_id=job_id, manifest=manifest)
    await page.goto(urljoin(page.url, "/browser"))
    await expect(page.locator("#source-open")).to_be_hidden()
    await page.locator("#saved-btn").click()
    await page.locator(".saved-open").filter(has_text=job_id).click()
    await page.locator("#source-open").click()
    status = page.locator("#source-status")
    await expect(status).to_contain_text("PDF page 1 · Verified")
    await expect(page.locator("#source-prev")).to_be_disabled()
    await expect(page.locator("#source-count")).to_have_text("2")
    images = [path for _, path, _ in search_browser.requests if path.endswith(".png")]
    assert images == ["/jobs/alice-pricing/artifact/artifact/tiles/tile_0000.png"]
    await page.locator("#source-next").click()
    await expect(status).to_contain_text("PDF page 2 · Verified")
    await expect(page.locator("#source-next")).to_be_disabled()
    async with page.expect_download() as saving:
        await page.locator("#source-download").click()
    download = await saving.value
    assert (await download.path()).read_bytes() == second.png_bytes

    # A changed screenshot must neither render nor remain downloadable.
    await page.route(
        "**/tiles/tile_0000.png",
        lambda route: route.fulfill(
            content_type="image/png",
            body=second.png_bytes,
        ),
        times=1,
    )
    await page.locator("#source-position").fill("1")
    await page.locator("#source-position").press("Enter")
    await expect(status).to_contain_text("changed after source verification")
    await expect(page.locator("#source-content img")).to_have_count(0)
    await expect(page.locator("#source-download")).to_be_disabled()
    await page.keyboard.press("Escape")
    await expect(page.locator("#source-controls")).to_be_hidden()

    # Even a correctly hashed PNG cannot replace the published tile index.
    store.write_tiles(job_id=job_id, tiles=[replace(second, index=0), second])
    await page.locator("#source-open").click()
    await expect(status).to_contain_text("screenshot index differs")
    await expect(page.locator("#source-content img")).to_have_count(0)
    assert not any(
        method == "POST" and path == "/jobs" for method, path, _ in search_browser.requests
    )
    assert search_browser.errors == []


async def test_saved_comparison_pins_both_revisions_and_verifies_the_source(search_browser):
    page, store = search_browser.page, search_browser.store
    token = AUTH_CONTEXT.set(authenticate(search_browser.keys["alice"], store, main.settings))
    try:
        url = "https://example.org/alice-pricing"
        claim_resource(store, "job:alice-old")
        paths = store.allocate_run(
            job_id="alice-old", url=url, started_at=datetime.now(timezone.utc)
        )
        old_quote = "The monthly invoice costs $9."
        old_tile = _fixture_tile(old_quote)
        store.write_tiles(job_id="alice-old", tiles=[old_tile])
        store.write_manifest(job_id="alice-old", manifest={"url": url, "tiles_total": 1})
        store.write_links(job_id="alice-old", links=[{"href": "https://example.org/retired"}])
        body = f"# Plans\n\n{old_quote}\n" + "".join(
            f"\n## Archived {i}\n\nPrevious offer {i}.\n" for i in range(12)
        )
        old_text = stitch_markdown([body], [old_tile], job_id="alice-old").markdown
        paths.markdown_path.write_text(old_text, encoding="utf-8")
        store.update_status(
            job_id="alice-old", status="DONE", finished_at=datetime.now(timezone.utc)
        )
        _publish_source_fixture(store, "alice-old")
    finally:
        AUTH_CONTEXT.reset(token)

    await page.goto(urljoin(page.url, "/browser"))
    await page.locator("#saved-btn").click()
    await page.locator(".saved-open").filter(has_text="· alice-pricing").click()
    await expect(page.locator("#rendered-content")).to_contain_text("$19.")
    await page.locator("#saved-btn").click()
    await page.get_by_role("button", name="Compare alice-old with the open capture").click()
    content = page.locator("#compare-content")
    await expect(content).to_contain_text("1 changed")
    await expect(content).to_contain_text(old_quote)
    await expect(content).to_contain_text("The monthly invoice costs $19.")
    await content.get_by_text("Removed links (1)").click()
    await expect(content).to_contain_text("https://example.org/retired")
    proof = content.locator(".compare-pair > div").filter(has_text="$19.").get_by_role("button")
    await proof.click()
    await expect(page.locator("#source-content img")).to_be_visible()
    await expect(
        page.locator("#source-content [aria-label='Matching DOM element band']")
    ).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(page.locator("#source-content img")).to_have_count(0)
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.locator("#compare-next").click()
    await expect(content).to_contain_text("Archived 11")
    assert await content.locator("img, script").count() == 0
    assert await page.evaluate("window.searchMarker || 0") == 0
    assert await content.evaluate("el => el.scrollWidth <= el.clientWidth")
    comparisons = [
        data
        for method, path, data in search_browser.requests
        if method == "POST" and path == "/jobs/alice-old/diff"
    ]
    assert len(comparisons) == 2
    digest = hashlib.sha256(search_browser.markdown["alice-pricing"].encode()).hexdigest()
    assert comparisons[0]["b_markdown_sha256"] == comparisons[1]["b_markdown_sha256"] == digest
    assert comparisons[1]["a_markdown_sha256"] == hashlib.sha256(old_text.encode()).hexdigest()
    paths.markdown_path.write_text(old_text + "\nUpdated after comparison.", encoding="utf-8")
    await page.locator("#compare-previous").click()
    await expect(page.locator("#compare-status")).to_contain_text("changed")
    await expect(content).to_have_text("")
    await page.locator("#compare-close").click()
    await page.locator("#saved-close").click()
    await expect(page.locator("#rendered-content")).to_contain_text("$19.")
    assert not any(
        method == "POST" and path == "/jobs" for method, path, _ in search_browser.requests
    )
    assert search_browser.errors == []


async def test_saved_search_paginates_and_opens_exact_unicode_match(search_browser):
    page, store = search_browser.page, search_browser.store
    token = AUTH_CONTEXT.set(authenticate(search_browser.keys["alice"], store, main.settings))
    try:
        records = {}
        for i in range(11):
            job_id = f"ledger-{i}"
            url = f"https://example.org/{job_id}"
            claim_resource(store, f"job:{job_id}")
            paths = store.allocate_run(
                job_id=job_id, url=url, started_at=datetime.now(timezone.utc)
            )
            body = f"# Ledger 🏦 {i}\n\nUnpaid invoice {i} for February."
            paths.markdown_path.write_text(body, encoding="utf-8")
            records[url] = (paths.markdown_path, body)
            store.write_manifest(job_id=job_id, manifest={"url": url})
            store.update_status(
                job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc)
            )
    finally:
        AUTH_CONTEXT.reset(token)
    await page.goto(urljoin(page.url, "/browser"))
    await page.locator("#saved-btn").click()
    field = page.get_by_label("Captured text", exact=True)
    await field.fill("invoice")
    await field.press("Enter")
    await expect(page.locator("#saved-status")).to_contain_text("13 scanned")
    await expect(page.locator("#saved-results")).not_to_contain_text("7391")
    await page.get_by_label("URL contains").fill("ledger")
    await field.fill('"Unpaid invoice"')
    await field.press("Enter")
    await expect(page.locator("#saved-status")).to_contain_text("11 scanned")
    await field.fill("edited but not submitted")
    await page.locator("#saved-next").click()
    await expect(page.locator("#saved-status")).to_contain_text("Matches 11–11")
    await page.locator("#saved-previous").click()
    await expect(page.locator("#saved-status")).to_contain_text("Matches 1–10")
    await page.locator("#saved-next").click()
    await expect(page.locator(".saved-excerpt")).to_have_count(1)
    excerpt = await page.locator(".saved-excerpt").inner_text()
    await page.locator(".saved-open").click()
    await expect(page.locator("#raw-content mark")).to_have_text(excerpt)
    path, body = records[await page.locator("#url-input").input_value()]
    assert await page.locator("#raw-content").text_content() == body
    await page.locator("#saved-btn").click()
    await page.get_by_label("URL contains").fill(await page.locator("#url-input").input_value())
    await field.fill("unpaid")
    await field.press("Enter")
    await expect(page.locator(".saved-excerpt")).to_have_count(1)
    path.write_text(body + "\nRevised.", encoding="utf-8")
    await page.locator(".saved-open").click()
    await expect(page.locator("#error-message")).to_contain_text("capture changed")
    assert not any(
        method == "POST" and path == "/jobs" for method, path, _ in search_browser.requests
    )
    assert search_browser.errors == []


async def _search_captures(page, query, *, mode="lexical", scope="all"):
    await page.locator('[data-tab-target="search"]').click()
    await page.locator("[data-search-query]").fill(query)
    await page.locator("[data-search-scope]").select_option(scope)
    await page.locator("[data-search-mode]").select_option(mode)
    if mode != "lexical":
        await page.locator("[data-search-model]").select_option("hash-bucket-v1")
    async with page.expect_response(
        lambda response: (
            urlparse(response.url).path == "/jobs/search" and response.request.method == "POST"
        )
    ) as received:
        await page.locator("[data-search-run]").click()
    response = await received.value
    assert response.status == 200, await response.text()
    result = await response.json()
    await expect(page.locator("[data-search-result]")).to_have_count(len(result["matches"]))
    await expect(page.locator("[data-search-run]")).to_be_enabled()
    for hit in result["matches"]:
        await expect(page.locator("[data-search-results]")).to_contain_text(hit["quote"])
    return result


async def _attach_search_capture(page, job_id):
    await page.locator("#job-url").fill("")
    await page.locator("#job-id").fill(job_id)
    await page.locator("#run-job").click()
    await page.locator('[data-tab-target="search"]').click()
    await expect(page.locator("[data-search-current]")).to_contain_text(job_id)
    await expect(page.locator("[data-search-index]")).to_be_enabled()


async def test_search_owned_captures_and_verify_revision_bound_source(search_browser):
    fixture = search_browser
    page = fixture.page
    token = AUTH_CONTEXT.set(authenticate(fixture.keys["alice"], fixture.store, main.settings))
    try:
        source_run = fixture.store.fetch_run("alice-pricing")
        assert source_run is not None
        claim_resource(fixture.store, "job:alice-pricing-copy")
        fixture.store.register_cached_run(job_id="alice-pricing-copy", source=source_run)
    finally:
        AUTH_CONTEXT.reset(token)
    result = await _search_captures(page, "invoice")
    assert {hit["job_id"] for hit in result["matches"]} == {"alice-pricing", "alice-guide"}
    assert result["total_scanned"] == result["total_matched"] == 3
    assert result["returned"] == 2
    await expect(page.locator("[data-search-status]")).to_contain_text("Identical revisions")
    assert "bob-private" not in await page.locator("[data-search-results]").inner_text()
    for hit in result["matches"]:
        original = fixture.markdown[hit["job_id"]]
        assert original[hit["match_start"] : hit["match_end"]] == hit["quote"]
        assert hit["markdown_sha256"] == hashlib.sha256(original.encode()).hexdigest()

    card = page.locator("[data-search-result]").filter(has_text="https://example.org/alice-pricing")
    await card.locator("[data-search-open]").click()
    await expect(page.locator("#job-id")).to_have_value("alice-pricing")
    await expect(page.locator('[data-sse-field="rendered"]')).to_contain_text("monthly invoice")
    assert not any(method == "POST" and path == "/jobs" for method, path, _ in fixture.requests)
    await page.locator('[data-tab-target="search"]').click()
    current = await _search_captures(page, "invoice", scope="current")
    assert [hit["job_id"] for hit in current["matches"]] == ["alice-pricing"]
    assert current["total_scanned"] == 1
    hit = current["matches"][0]
    async with page.expect_response(
        lambda response: response.url.endswith("/alice-pricing/cite")
    ) as received:
        await page.locator("[data-search-cite]").click()
    citation_response = await received.value
    assert citation_response.status == 200
    citation = await citation_response.json()
    assert citation["support"] == "dom_element"
    assert (citation["y0_px"], citation["y1_px"]) == (40, 60)
    request_body = [body for _, path, body in fixture.requests if path.endswith("/cite")][-1]
    assert request_body == {
        "span": hit["quote"],
        "start_char": hit["match_start"],
        "markdown_sha256": hit["markdown_sha256"],
    }
    source = page.locator("[data-search-source-image]")
    await expect(source).to_be_visible()
    await page.wait_for_function(
        "document.querySelector('[data-search-source-image]')?.naturalWidth === 320"
    )
    assert (await source.get_attribute("src")).startswith("blob:")
    digest = await source.evaluate("""async image => {
        const bytes = await (await fetch(image.src)).arrayBuffer();
        return [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))]
            .map(value => value.toString(16).padStart(2, '0')).join('');
    }""")
    assert digest == fixture.tile.sha256
    await expect(page.locator("[data-search-source-band]")).to_be_visible()

    # A valid citation cannot authorize different bytes returned afterward.
    # Keep the stored screenshot intact so the real /cite check still succeeds.
    altered = io.BytesIO()
    Image.new("RGB", (320, 160), "red").save(altered, format="PNG")
    altered_png = altered.getvalue()
    assert hashlib.sha256(altered_png).hexdigest() != fixture.tile.sha256
    intercepted = []

    async def corrupt_screenshot_response(route):
        response = await route.fetch()
        assert response.status == 200
        assert hashlib.sha256(await response.body()).hexdigest() == fixture.tile.sha256
        intercepted.append(route.request.url)
        await route.fulfill(status=200, content_type="image/png", body=altered_png)

    artifact = "**/jobs/alice-pricing/artifact/artifact/tiles/tile_0000.png"
    await page.route(artifact, corrupt_screenshot_response)
    try:
        async with page.expect_response(
            lambda response: response.url.endswith("/alice-pricing/cite")
        ) as received:
            await page.locator("[data-search-cite]").click()
        assert (await received.value).status == 200
        await expect(page.locator("[data-search-source-status]")).to_contain_text(
            "The screenshot changed after source verification"
        )
        await expect(page.locator("[data-search-source-image]")).to_have_count(0)
        await expect(page.locator("[data-search-source-band]")).to_have_count(0)
        assert len(intercepted) == 1
    finally:
        await page.unroute(artifact, corrupt_screenshot_response)

    # A result cannot silently cite a later revision, even when its text still appears.
    fixture.store.resolve_artifact("alice-pricing", "out.md").write_text(
        fixture.markdown["alice-pricing"] + "\nChanged after the search.\n", encoding="utf-8"
    )
    _publish_source_fixture(fixture.store, "alice-pricing")
    async with page.expect_response(
        lambda response: response.url.endswith("/alice-pricing/cite")
    ) as received:
        await page.locator("[data-search-cite]").click()
    stale = await received.value
    assert stale.status == 409
    assert (await stale.json())["detail"]["code"] == "stale_capture"
    await expect(page.locator("[data-search-source-status]")).to_contain_text("changed")
    await expect(page.locator("[data-search-source-image]")).to_have_count(0)
    assert fixture.errors == []


@pytest.fixture
def portable_bundle_api(crawl_workspace_api, tmp_path):
    """Produce a full published capture in an independent store, then restore elsewhere."""
    source_store = Store(
        StorageConfig(tmp_path / "portable-source", tmp_path / "portable-source.db")
    )
    job_id = "portable-original"
    url = "https://example.org/portable-invoice"
    tile = _fixture_tile("Portable invoice $42")
    article = "# Portable invoice 🧾\n\nThe portable amount is $42.\n\n| Item | Amount |\n| --- | --- |\n| Saved invoice | $42 |\n"
    markdown = "\ufeff" + stitch_markdown([article], [tile], job_id=job_id).markdown.replace(
        "\n", "\r\n"
    )
    source_store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
    source_store.write_tiles(job_id=job_id, tiles=[tile])
    source_store.write_markdown(job_id=job_id, content=markdown, index_sections=False)
    source_store.write_links(job_id=job_id, links=[])
    source_store.write_manifest(
        job_id=job_id,
        manifest={
            "job_id": job_id,
            "url": url,
            "tiles_total": 1,
            "artifact_sha256": source_store.capture_file_hashes(job_id),
        },
    )
    source_store.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))
    bundle = source_store.build_bundle(job_id=job_id, include_tiles=True)
    source_store.engine.dispose()
    return {
        **crawl_workspace_api,
        "bundle": str(bundle),
        "original_id": job_id,
        "markdown": markdown,
        "url": url,
    }


def test_bundle_import_modules_restore_verified_capture_and_isolate_late_receipts(
    portable_bundle_api,
):
    """Shipped client modules against actual import, receipts, search and citations."""
    node = shutil.which("node")
    assert node, "Node is required for browser protocol checks"
    script = (
        _BROWSER_MODULE_HARNESS
        + r"""
const fixture = JSON.parse(process.argv[5]);
const archive = new Blob([fs.readFileSync(fixture.bundle)], { type: 'application/zstd' });
const archiveHash = require('node:crypto').createHash('sha256').update(fs.readFileSync(fixture.bundle)).digest('hex');
let filters = {};
context.FormData = class extends Map { constructor() { super(Object.entries(filters)); } };
function holdImport() {
  let release;
  const pending = { started: false, match: record => record.path === '/jobs/import',
    gate: new Promise(resolve => { release = resolve; }), release: () => release() };
  delayedResponse = pending;
  return pending;
}
function chooseArchive(file = archive) { el('bundle-import-file').files = [file]; }
function importCalls() { return requests.filter(record => record.path === '/jobs/import'); }
(async () => {
  await client.link(() => { throw new Error('Unexpected client import'); });
  await client.evaluate();
  await browser.link(() => client);
  await browser.evaluate();
  await until(() => document.body.children.length && el('profile').options.length === 2, 'initialization');
  await click('saved-btn');
  await until(() => el('saved-status').textContent.includes('No completed'), 'empty destination library');
  chooseArchive({ size: 128 * 1024 * 1024 + 1, arrayBuffer() { assert.fail('Oversized input must not be read'); } });
  await submit('bundle-import');
  assert.match(el('bundle-import-status').textContent, /at most 128 MiB/);
  assert.equal(importCalls().length, 0);
  chooseArchive();
  let originalReceipt;
  responseObserver = async (record, response) => {
    if (record.path !== '/jobs/import') return;
    assert.equal(response.status, 201, await response.clone().text());
    originalReceipt = await response.clone().json();
    responseObserver = null;
    throw new TypeError('Receipt lost after the durable import committed');
  };
  await submit('bundle-import');
  assert.match(el('bundle-import-status').textContent, /Retry/);
  assert.equal(el('bundle-import-file').disabled, true);
  assert.equal(window.mdwbBrowser.state.currentJobId, null);
  assert.equal(originalReceipt.bundle_sha256, archiveHash);
  assert.notEqual(originalReceipt.job_id, fixture.original_id);
  // A replacement in the picker cannot mutate an uncertain operation.
  chooseArchive(new Blob(['wrong file']));
  await submit('bundle-import');
  assert.equal(importCalls().length, 2);
  assert.equal(importCalls()[0].key, importCalls()[1].key);
  assert.equal(importCalls()[0].body, importCalls()[1].body);
  assert.equal(window.mdwbBrowser.state.currentJobId, originalReceipt.job_id);
  assert.equal(window.mdwbBrowser.state.currentMarkdown, fixture.markdown);
  assert.equal(el('saved-captures').open, false);
  assert.equal(el('reprocess-btn').hidden, true, 'Imported archives have no reprocessing checkpoint');
  assert.match(el('status-text').textContent, /Recovered saved capture/);
  await click('download-md-btn');
  assert.deepEqual(Buffer.from(await downloads.at(-1).blob.arrayBuffer()), Buffer.from(fixture.markdown, 'utf8'));

  // The restored library is searchable and the exact hit verifies its PNG.
  filters = { query: 'portable' };
  await click('saved-btn');
  await until(() => el('saved-results').children.length > 0, 'imported capture search');
  assert.ok(el('saved-results').textContent.includes(fixture.url));
  await el('saved-results').children[0].children[0].emit('click');
  await until(() => el('status-text').textContent.includes('Verified match'), 'saved search match');
  await click('cite-selection');
  await until(() => el('source-status').textContent.includes('Verified screenshot'), 'restored screenshot citation');
  assert.ok(requests.some(record => record.path === `/jobs/${originalReceipt.job_id}/cite`));
  await click('source-close');

  // Closing the dialog isolates a receipt that was already committed remotely.
  filters = {};
  await click('saved-btn');
  chooseArchive();
  const closed = holdImport();
  const closing = submit('bundle-import');
  await until(() => closed.started, 'receipt held before close');
  await click('saved-close');
  closed.release();
  await closing;
  assert.equal(window.mdwbBrowser.state.currentJobId, originalReceipt.job_id);
  assert.equal(el('bundle-import-status').textContent, '');
  assert.equal(el('saved-captures').open, false);

  // Logout discards a pending owner's file/key and ignores its late response.
  await click('saved-btn');
  chooseArchive();
  const loggedOut = holdImport();
  const submitting = submit('bundle-import');
  await until(() => loggedOut.started, 'receipt held before logout');
  const previousKey = importCalls().at(-1).key;
  const accessForm = document.body.children[0];
  await accessForm.children[2].emit('click');
  loggedOut.release();
  await submitting;
  assert.equal(window.mdwbBrowser.state.currentJobId, null);
  assert.equal(el('rendered-content').textContent, '');
  assert.equal(el('bundle-import-status').textContent, '');
  assert.equal(el('saved-captures').open, false);
  accessForm.children[0].children[0].value = bob;
  await accessForm.emit('submit');
  await click('saved-btn');
  await until(() => el('saved-status').textContent.includes('No completed'), 'separate owner library');
  chooseArchive();
  await submit('bundle-import');
  assert.notEqual(importCalls().at(-1).key, previousKey);
  assert.notEqual(window.mdwbBrowser.state.currentJobId, originalReceipt.job_id);
  assert.equal(window.mdwbBrowser.state.currentMarkdown, fixture.markdown,
    `${el('bundle-import-status').textContent}; ${el('error-message').textContent}; ${el('status-text').textContent}`);
  assert.equal(requests.filter(record => record.method === 'POST' && record.path === '/jobs').length, 0);
  assert.equal(requests.filter(record => /\/(?:replay|reprocess)$/.test(record.path)).length, 0);
  console.log(JSON.stringify({ restored: true, recovered: true, cited: true, isolated: true }));
})().catch(error => { console.error(error.stack); process.exit(1); });
"""
    )
    fixture = {
        key: portable_bundle_api[key] for key in ("bundle", "markdown", "url", "original_id")
    }
    result = subprocess.run(
        [
            node,
            "--experimental-vm-modules",
            "-e",
            script,
            str(WEB_ROOT),
            portable_bundle_api["base"],
            portable_bundle_api["keys"]["alice"],
            portable_bundle_api["keys"]["bob"],
            json.dumps(fixture),
        ],
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-8000:] + result.stdout[-2000:]
    assert json.loads(result.stdout.splitlines()[-1]) == {
        "restored": True,
        "recovered": True,
        "cited": True,
        "isolated": True,
    }
    assert portable_bundle_api["captured"] == [], (
        "Import must never visit the archived URL or invoke OCR"
    )


def test_bundle_import_modules_refuse_changed_receipt_or_markdown_and_stop_waiting(
    portable_bundle_api,
):
    """Do not display a successful HTTP response unless both archive and article match."""
    node = shutil.which("node")
    assert node, "Node is required for browser protocol checks"
    script = (
        _BROWSER_MODULE_HARNESS
        + r"""
const fixture = JSON.parse(process.argv[5]);
const archive = new Blob([fs.readFileSync(fixture.bundle)], { type: 'application/zstd' });
context.FormData = class extends Map { constructor() { super(); } };
(async () => {
  await client.link(() => { throw new Error('Unexpected client import'); });
  await client.evaluate();
  await browser.link(() => client);
  await browser.evaluate();
  await until(() => document.body.children.length && el('profile').options.length === 2, 'initialization');
  await click('saved-btn');
  el('bundle-import-file').files = [archive];
  let receipt;
  responseObserver = async (record, response) => {
    if (record.path !== '/jobs/import') return;
    assert.equal(response.status, 201, await response.clone().text());
    receipt = await response.clone().json();
    response.json = async () => ({ ...receipt, bundle_sha256: 'f'.repeat(64) });
    responseObserver = null;
  };
  await submit('bundle-import');
  assert.equal(window.mdwbBrowser.state.currentJobId, null);
  assert.equal(el('rendered-content').textContent, '');
  assert.match(el('bundle-import-status').textContent, /invalid import receipt/);
  const first = requests.find(record => record.path === '/jobs/import');
  damagedMarkdown = true;
  await submit('bundle-import');
  const second = requests.filter(record => record.path === '/jobs/import').at(-1);
  assert.equal(first.key, second.key);
  assert.equal(first.body, second.body);
  assert.equal(window.mdwbBrowser.state.currentJobId, null);
  assert.equal(window.mdwbBrowser.state.currentMarkdown, null);
  assert.match(el('error-message').textContent, /does not match the import receipt/);
  assert.equal(htmlAssignments.length, 0, 'Changed source bytes were never rendered');
  await click('retry-btn');
  assert.equal(window.mdwbBrowser.state.currentJobId, receipt.job_id);
  assert.equal(window.mdwbBrowser.state.currentMarkdown, fixture.markdown);

  // Stop waiting is local; an accepted import remains in the server's library.
  await click('saved-btn');
  el('bundle-import-file').files = [archive];
  let release;
  const pending = { started: false, match: record => record.path === '/jobs/import',
    gate: new Promise(resolve => { release = resolve; }) };
  delayedResponse = pending;
  const importing = submit('bundle-import');
  await until(() => pending.started, 'accepted import before stop');
  await click('bundle-import-reset');
  assert.equal(el('bundle-import-file').disabled, false);
  assert.equal(el('bundle-import-file').value, '');
  assert.equal(el('bundle-import-submit').textContent, 'Import bundle');
  assert.match(el('bundle-import-status').textContent, /Any completed import remains/);
  release();
  await importing;
  assert.equal(window.mdwbBrowser.state.currentJobId, receipt.job_id);
  assert.match(el('bundle-import-status').textContent, /Any completed import remains/);
  await click('saved-close');
  console.log(JSON.stringify({ receiptChecked: true, markdownChecked: true, stopped: true }));
})().catch(error => { console.error(error.stack); process.exit(1); });
"""
    )
    fixture = {key: portable_bundle_api[key] for key in ("bundle", "markdown")}
    result = subprocess.run(
        [
            node,
            "--experimental-vm-modules",
            "-e",
            script,
            str(WEB_ROOT),
            portable_bundle_api["base"],
            portable_bundle_api["keys"]["alice"],
            portable_bundle_api["keys"]["bob"],
            json.dumps(fixture),
        ],
        capture_output=True,
        text=True,
        timeout=100,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-8000:] + result.stdout[-2000:]
    assert json.loads(result.stdout.splitlines()[-1]) == {
        "receiptChecked": True,
        "markdownChecked": True,
        "stopped": True,
    }
    assert portable_bundle_api["captured"] == []


def test_bundle_import_cli_restores_actual_api_and_follows_verified_read_action(
    portable_bundle_api, monkeypatch
):
    import shlex

    from typer.testing import CliRunner
    from scripts import mdwb_cli

    fixture = portable_bundle_api
    monkeypatch.setenv("MDWB_API_KEY", fixture["keys"]["alice"])
    monkeypatch.setenv("NO_PROXY", "*")  # This proof connects only to the fixture's loopback API.
    monkeypatch.setenv("no_proxy", "*")
    runner = CliRunner()
    command = ["agent", "import-bundle", fixture["bundle"], "--api-base", fixture["base"]]
    restored = runner.invoke(mdwb_cli.cli, command)
    assert restored.exit_code == 0, restored.output
    envelope = json.loads(restored.stdout)
    receipt = envelope["data"]
    assert receipt["state"] == "DONE" and not receipt["reused"]
    assert receipt["source_job_id"] == fixture["original_id"]
    assert receipt["markdown_sha256"] == hashlib.sha256(fixture["markdown"].encode()).hexdigest()
    read = runner.invoke(mdwb_cli.cli, shlex.split(envelope["next_actions"][0])[1:])
    assert read.exit_code == 0, read.output
    page = json.loads(read.stdout)
    assert page["ok"] and page["verb"] == "read"
    assert page["data"]["job_id"] == receipt["job_id"]
    assert page["data"]["markdown_sha256"] == receipt["markdown_sha256"]
    again = runner.invoke(
        mdwb_cli.cli,
        [
            "jobs",
            "import-bundle",
            fixture["bundle"],
            "--api-base",
            fixture["base"],
            "--json",
        ],
    )
    assert again.exit_code == 0, again.output
    repeated = json.loads(again.stdout)
    assert repeated["job_id"] == receipt["job_id"] and repeated["reused"]
    assert repeated["idempotency_key"] == receipt["idempotency_key"]
    assert fixture["captured"] == []


async def test_search_explicit_indexing_hybrid_results_and_literal_excerpts(search_browser):
    fixture = search_browser
    page = fixture.page
    await _attach_search_capture(page, "alice-pricing")
    missing = await _search_captures(page, "billing", mode="hybrid", scope="current")
    assert missing["unindexed"] == 1 and missing["partial"]
    assert missing["matches"] == []
    await expect(page.locator("[data-search-warnings]")).to_contain_text("index")
    assert not any(path.endswith("/embeddings/store") for _, path, _ in fixture.requests)
    async with page.expect_response(
        lambda response: response.url.endswith("/alice-pricing/embeddings/store")
    ) as received:
        await page.locator("[data-search-index]").click()
    indexed = await received.value
    assert indexed.status == 200
    assert (await indexed.json())["stored"] >= 2
    assert [body for _, path, body in fixture.requests if path.endswith("/embeddings/store")] == [
        {"model": "hash-bucket-v1", "replace": True}
    ]
    await expect(page.locator("[data-search-index]")).to_be_enabled()
    result = await _search_captures(page, "billing", mode="hybrid", scope="current")
    assert result["unindexed"] == 0 and not result["partial"]
    assert result["matches"][0]["quote"] == "The monthly invoice costs $19."
    assert result["matches"][0]["vector_rank"] == 1
    assert result["matches"][0]["lexical_rank"] is None
    assert result["matches"][0]["tile_start"] == 0

    # A literal code example is legitimate captured text, never executable HTML.
    unsafe = await _search_captures(page, "searchMarker", scope="current")
    assert unsafe["matches"][0]["quote"] == '<img src=x onerror="window.searchMarker=7319">'
    results = page.locator("[data-search-results]")
    assert await results.locator("img,script,iframe").count() == 0
    assert await results.locator("[onerror],[onclick]").count() == 0
    assert await page.evaluate("window.searchMarker || 0") == 0
    assert fixture.errors == []


async def test_search_discards_responses_after_query_job_and_account_change(search_browser):
    fixture = search_browser
    page = fixture.page
    for change in ("query", "job", "account"):
        ready, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def delay_owned_response(route):
            response = await route.fetch()
            body = await response.json()
            assert response.status == 200
            assert {hit["job_id"] for hit in body["matches"]} == {"alice-pricing", "alice-guide"}
            ready.set()
            await release.wait()
            try:
                await route.fulfill(response=response)
            finally:
                delivered.set()

        await page.route("**/jobs/search", delay_owned_response)
        try:
            await page.locator('[data-tab-target="search"]').click()
            await page.locator("[data-search-scope]").select_option("all")
            await page.locator("[data-search-query]").fill("invoice")
            await page.locator("[data-search-run]").click()
            await asyncio.wait_for(ready.wait(), 5)
            if change == "query":
                await page.locator("[data-search-query]").fill("unmatched replacement")
            elif change == "job":
                await _attach_search_capture(page, "alice-guide")
            else:
                await page.get_by_role("textbox", name="API key").fill(fixture.keys["bob"])
                async with page.expect_response(
                    lambda response: response.url.endswith("/auth/session")
                ):
                    await page.get_by_role("button", name="Sign in", exact=True).click()
                await expect(page.locator("[data-search-query]")).to_have_value("")
            release.set()
            await asyncio.wait_for(delivered.wait(), 5)
            # Let the fulfilled response and its queued browser callbacks run.
            await page.evaluate(
                "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            )
            await expect(page.locator("[data-search-result]")).to_have_count(0)
            await expect(page.locator("[data-search-source-image]")).to_have_count(0)
        finally:
            release.set()
            await page.unroute("**/jobs/search", delay_owned_response)
    bob = await _search_captures(page, "invoice")
    assert [hit["job_id"] for hit in bob["matches"]] == ["bob-private"]
    assert "alice-" not in await page.locator("[data-search-results]").inner_text()
    assert fixture.errors == []
