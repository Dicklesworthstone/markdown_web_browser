"""Fetch HTTP PDFs through the same destination policy as browser captures."""

from __future__ import annotations

import asyncio
import hashlib
import time
from importlib.metadata import version
from typing import TYPE_CHECKING

import httpcore
import httpx

from app.egress import EgressDenied, NetworkPolicy, PinnedNetworkBackend, network_policy, validate_network_url

if TYPE_CHECKING:
    from app.capture import CaptureConfig, CaptureResult
    from app.settings import Settings

USER_AGENT = "markdown_web_browser (+https://github.com/Dicklesworthstone/markdown_web_browser)"
MAX_REDIRECTS = 5
AUTO_DETECT_TIMEOUT_SECONDS = 5.0
AUTO_DETECT_VERSION = "http-pdf-signature-v1"


def renderer_version() -> str:
    return version("pypdfium2")


def _pdf_targets(links: list[tuple[int, str]], document_url: str) -> dict[str, list[int]]:
    """Keep only navigable URI annotations, resolved against the final download."""
    from app.dom_links import _http_source_url
    from app.pdf_raster import MAX_PDF_LINK_BYTES, MAX_PDF_URI_BYTES

    targets: dict[str, list[int]] = {}
    remaining = MAX_PDF_LINK_BYTES
    for page, raw in links:
        if raw.startswith(("#", "///")) or raw.strip() != raw:
            continue
        href = _http_source_url(raw, document_url)
        if not href or href.partition("#")[0] == document_url.partition("#")[0]:
            continue
        try:
            validate_network_url(href)
        except ValueError:
            continue
        if href not in targets:
            # Relative references can share a long base absent from the input budget.
            length = len(href.encode("utf-8"))
            if length > min(remaining, MAX_PDF_URI_BYTES):
                continue
            remaining -= length
            targets[href] = []
        pages = targets[href]
        if not pages or pages[-1] != page:
            pages.append(page)
    return targets


def _target(url: str, base: httpx.URL | None = None) -> httpx.URL:
    if not url or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise EgressDenied("invalid-pdf-url")
    try:
        target = base.join(url) if base else httpx.URL(url)
        if target.scheme not in {"http", "https"}:
            raise EgressDenied("invalid-pdf-scheme")
        validate_network_url(str(target))
    except (ValueError, httpx.InvalidURL) as exc:
        raise EgressDenied("invalid-pdf-url") from exc
    if base and base.scheme == "https" and target.scheme != "https":
        raise EgressDenied("insecure-pdf-redirect")
    return target.copy_with(fragment=None)


async def fetch_pdf(
    url: str, policy: NetworkPolicy, *, auto_detect: bool = False,
) -> tuple[bytes, str, dict[str, object], int] | None:
    """Stream one bounded PDF. Resolve and pin connections even after redirects.

    Automatic detection examines the response signature, including for opaque
    download URLs and incorrectly labeled PDFs. A non-PDF response closes after
    its first distinguishing bytes; the caller can then use Chromium. Once a
    response declares or starts with a PDF signature, download failures must
    stay failures instead of silently producing a browser's PDF viewer image.
    """
    from app.pdf_raster import MAX_PDF_BYTES

    target = _target(url)
    pinned = PinnedNetworkBackend(policy)
    backend = httpcore.AsyncConnectionPool(network_backend=pinned, http2=True)
    visited: set[str] = set()
    pdf_response = not auto_detect
    started = asyncio.get_running_loop().time()
    timeout = AUTO_DETECT_TIMEOUT_SECONDS if auto_detect else 30
    try:
        async with asyncio.timeout(timeout) as deadline, backend as client:
            for redirects in range(MAX_REDIRECTS + 1):
                if str(target) in visited:
                    raise ValueError("PDF redirect loop")
                visited.add(str(target))
                headers = {
                    "Host": target.netloc.decode("ascii"),
                    "User-Agent": USER_AGENT,
                    "Accept": (
                        "application/pdf, text/html;q=0.9, */*;q=0.8"
                        if auto_detect else "application/pdf"
                    ),
                    "Accept-Encoding": "identity",
                }
                async with client.stream("GET", str(target), headers=list(headers.items())) as response:
                    fields = httpx.Headers(response.headers)
                    if response.status in (301, 302, 303, 307, 308):
                        locations = fields.get_list("location")
                        if len(locations) != 1:
                            raise ValueError("Expected a single PDF redirect location")
                        target = _target(locations[0], target)
                        continue
                    content_type = fields.get("content-type", "").partition(";")[0].strip().lower()
                    if content_type == "application/pdf":
                        pdf_response = True
                        deadline.reschedule(started + 30)
                    if response.status != 200:
                        if auto_detect and not pdf_response:
                            return None
                        raise ValueError(f"PDF request returned HTTP {response.status}")
                    if fields.get("content-encoding", "identity").lower() != "identity":
                        if auto_detect and not pdf_response:
                            return None
                        raise ValueError("Unsupported PDF content encoding")
                    size = fields.get("content-length")
                    excessive_size = bool(
                        size and (not size.isdecimal() or int(size) > MAX_PDF_BYTES)
                    )
                    if pdf_response and excessive_size:
                        raise ValueError("Invalid or excessive PDF content length")
                    data = bytearray()
                    async for chunk in response.aiter_stream():
                        if len(data) < 5:
                            signature = data + chunk[:5 - len(data)]
                            if not b"%PDF-".startswith(signature):
                                if auto_detect and not pdf_response:
                                    return None
                                raise ValueError("Response is not a PDF document")
                            if len(signature) == 5:
                                pdf_response = True
                                deadline.reschedule(started + 30)
                                if excessive_size:
                                    raise ValueError("Invalid or excessive PDF content length")
                        if len(data) + len(chunk) > MAX_PDF_BYTES:
                            raise ValueError("PDF exceeds the download limit")
                        data.extend(chunk)
                    if not data.startswith(b"%PDF-"):
                        if auto_detect and not pdf_response:
                            return None
                        raise ValueError("Response is not a PDF document")
                    return bytes(data), str(target), pinned.summary(), redirects
    except TimeoutError as exc:
        if auto_detect and not pdf_response:
            return None
        raise ValueError("PDF download timed out") from exc
    except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.TimeoutException, OSError) as exc:
        if auto_detect and not pdf_response:
            return None
        raise ValueError("PDF download failed") from exc
    raise ValueError("Too many PDF redirects")


async def capture_pdf(
    config: CaptureConfig, settings: Settings, *, auto_detect: bool = False,
) -> CaptureResult | None:
    """Render PDF pages without Chromium, or return None for auto-detected HTML."""
    from app.auth import current_owner
    from app.capture import CaptureManifest, CaptureResult, ScrollPolicy, SweepStats
    from app.pdf_raster import render_pdf

    if config.profile_id or config.profile_snapshot:
        raise ValueError("PDF capture does not accept browser profiles")
    start = time.perf_counter()
    config.report_stage("NAVIGATING")
    owner = config.owner if config.owner is not None else current_owner()
    downloaded = await fetch_pdf(
        config.url, network_policy(settings, owner=owner), auto_detect=auto_detect,
    )
    if downloaded is None:
        return None
    data, document_url, policy, redirects = downloaded
    config.report_stage("CAPTURING")
    long_side_px = config.long_side_px or settings.browser.long_side_px
    links: list[tuple[int, str]] = []
    tiles = await render_pdf(
        data, long_side_px=long_side_px, links=links,
        progress=lambda done, total: config.report_stage("TILING", done, total),
    )
    model = config.ocr_model or settings.ocr.model
    manifest = CaptureManifest(
        url=config.url,
        cft_label="not-applicable", cft_version="not-applicable",
        playwright_channel="none", playwright_version="not-applicable",
        browser_transport="pdfium", screenshot_style_hash="not-applicable",
        viewport_width=max(tile.width for tile in tiles),
        viewport_height=max(tile.height for tile in tiles),
        device_scale_factor=1, long_side_px=long_side_px,
        capture_ms=int((time.perf_counter() - start) * 1000), tiles_total=len(tiles),
        scroll_policy=ScrollPolicy(
            settle_ms=0, max_steps=len(tiles), viewport_overlap_px=0, viewport_step_px=0,
        ),
        sweep_stats=SweepStats(
            sweep_count=0, total_scroll_height=sum(tile.height for tile in tiles),
            shrink_events=0, retry_attempts=0, overlap_pairs=0, overlap_match_ratio=0.0,
        ),
        user_agent=USER_AGENT, shrink_retry_limit=0, blocklist_version="not-applicable",
        blocklist_hits={}, warnings=[], overlap_match_ratio=None, validation_failures=[],
        profile_id=None, cache_seed=config.cache_seed, cache_key=config.cache_key,
        requested_ocr_policy=config.ocr_policy, selected_ocr_policy=config.ocr_policy or model,
        ocr_model=model,
        ocr_use_fp8=config.ocr_use_fp8 if config.ocr_use_fp8 is not None else settings.ocr.use_fp8,
        ocr_max_tiles_in_flight=config.ocr_max_tiles_in_flight,
        network_policy=policy,
        navigation={
            "document_url": document_url, "status": 200, "content_type": "application/pdf",
            "redirect_count": redirects, "pdf_sha256": hashlib.sha256(data).hexdigest(),
            "pdf_bytes": len(data), "pdf_pages": len(tiles),
            # Checkpoint serialization sorts object keys. Preserve link ordinals
            # in a sequence so frozen replay keeps the same page and target order.
            "pdf_links": list(_pdf_targets(links, document_url).items()),
            "renderer": "pdfium", "pypdfium2_version": renderer_version(),
        },
    )
    if auto_detect:
        manifest.navigation["pdf_detection"] = AUTO_DETECT_VERSION
    return CaptureResult(tiles=tiles, manifest=manifest, document_url=document_url)
