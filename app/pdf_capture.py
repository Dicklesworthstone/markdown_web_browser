"""Fetch HTTP PDFs through the same destination policy as browser captures."""

from __future__ import annotations

import asyncio
import hashlib
from http import cookiejar
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
import ipaddress
import logging
import time
from importlib.metadata import version
import re
from typing import TYPE_CHECKING, Protocol, cast
from urllib.request import Request

import httpcore
import httpx

from app.egress import (
    PAGE_UNREACHABLE,
    EgressDenied,
    NetworkPolicy,
    PinnedNetworkBackend,
    network_policy,
    validate_network_url,
)
from app.profiles import ProfileError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.capture import CaptureConfig, CaptureResult
    from app.pdf_raster import PdfCell, PdfLine, PdfTable
    from app.profiles import ProfileSnapshot
    from app.settings import Settings

LOGGER = logging.getLogger(__name__)

USER_AGENT = "markdown_web_browser (+https://github.com/Dicklesworthstone/markdown_web_browser)"
MAX_REDIRECTS = 5
AUTO_DETECT_TIMEOUT_SECONDS = 5.0
AUTO_DETECT_VERSION = "http-pdf-signature-v1"
MAX_PDF_COOKIES = 4096
MAX_COOKIE_HEADER_BYTES = 64 * 1024
_COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")


type _CookieTuple = tuple[str | None, str | None, dict[str, object], dict[str, str | None]]


class _CookieExtensions(Protocol):
    _rest: dict[str, str | None]


class _CookieTupleParser(Protocol):
    def _cookie_from_cookie_tuple(self, tup: _CookieTuple, request: Request) -> Cookie | None: ...


class _CookiePathCodec(Protocol):
    def escape_path(self, path: str) -> str: ...


def _cookie_attributes(cookie: Cookie) -> dict[str, str | None]:
    # These pinned Python 3.13 internals are deliberately isolated from the
    # public Cookie/CookieJar stubs, which omit extension enumeration/parsing.
    return {key.casefold(): value for key, value in cast(_CookieExtensions, cookie)._rest.items()}


def _cookie_domain_matches(cookie: Cookie, host: str) -> bool:
    domain = cookie.domain.removeprefix(".")
    if host == domain:
        return True
    if not cookie.domain_specified:
        return False
    for value in (host, domain):
        try:
            ipaddress.ip_address(value)
        except ValueError:
            continue
        return False
    return host.endswith("." + domain)


def _safe_cookie(cookie: Cookie) -> bool:
    """A version-zero cookie is emitted verbatim, so validate before HTTPX sees it."""
    if not _COOKIE_NAME.fullmatch(cookie.name or "") or cookie.value is None:
        return False
    if any(ord(char) < 32 or ord(char) >= 127 or char == ";" for char in cookie.value):
        return False
    # CookieJar preserves the original case of extension attributes. It does
    # not enforce browser-only attributes or cookie-name prefixes itself.
    attributes = _cookie_attributes(cookie)
    if "partitioned" in attributes:
        return False
    if str(attributes.get("samesite", "Lax")).casefold() == "none" and not cookie.secure:
        return False
    if cookie.name.startswith(("__Secure-", "__Host-", "__Http-")) and not cookie.secure:
        return False
    if cookie.name.startswith("__Host-") and (cookie.domain_specified or cookie.path != "/"):
        return False
    if cookie.name.startswith(("__Http-", "__Host-Http-")) and "httponly" not in attributes:
        return False
    return True


class _PDFCookiePolicy(DefaultCookiePolicy):
    """Preserve browser host-only cookies and constrain authenticated redirects."""

    def __init__(self) -> None:
        super().__init__(
            strict_domain=True,
            strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain,
            secure_protocols=("https",),
        )
        self.origins: list[tuple[str, str]] = []
        self.domain_scopes: set[str] = set()
        self.jar: CookieJar | None = None

    def visit(self, url: httpx.URL) -> None:
        self.origins.append((url.scheme, url.raw_host.decode("ascii")))

    def set_ok(self, cookie: Cookie, request: Request) -> bool:
        host = httpx.URL(request.full_url).raw_host.decode("ascii")
        if not cookie.domain_specified:
            # CookieJar invents .local suffixes for single-label hosts and IPv6.
            # Retain the actual response host, never a synthetic alias.
            cookie.domain = host
        elif (
            cookie.domain.removeprefix(".") != host
            and cookie.domain.removeprefix(".") not in self.domain_scopes
        ):
            # CookieJar has no public-suffix list. A response may retain an
            # imported domain-cookie scope, but cannot create a wider parent
            # scope such as github.io from a tenant.github.io response.
            return False
        if not _safe_cookie(cookie) or not _cookie_domain_matches(cookie, host):
            return False
        if request.type != "https":
            if cookie.secure:
                return False
            # Insecure responses cannot replace or expire an existing secure
            # credential, including one scoped to a parent domain.
            for saved in self.jar or ():
                old, new = saved.domain.lstrip("."), cookie.domain.lstrip(".")
                if (
                    saved.secure
                    and saved.name == cookie.name
                    and (old == new or old.endswith("." + new) or new.endswith("." + old))
                ):
                    return False
        return super().set_ok(cookie, request)

    def return_ok_domain(self, cookie: Cookie, request: Request) -> bool:
        return _cookie_domain_matches(cookie, httpx.URL(request.full_url).raw_host.decode("ascii"))

    def domain_return_ok(self, domain: str, request: Request) -> bool:
        # CookieJar's coarse domain prefilter uses bracketed IPv6 and .local
        # aliases. Match raw hosts here; return_ok_domain then enforces scope.
        if self.is_blocked(domain) or self.is_not_allowed(domain):
            return False
        host = httpx.URL(request.full_url).raw_host.decode("ascii")
        domain = domain.removeprefix(".")
        return host == domain or host.endswith("." + domain)

    def return_ok(self, cookie: Cookie, request: Request) -> bool:
        if not _safe_cookie(cookie) or not super().return_ok(cookie, request):
            return False
        attributes = _cookie_attributes(cookie)
        if str(attributes.get("samesite", "Lax")).casefold() == "strict":
            # Without a browser's public-suffix/site context, conservatively
            # require every hop to remain in this cookie's initial domain and
            # scheme. A cross-site bounce cannot restore Strict credentials.
            return all(
                scheme == self.origins[0][0] and _cookie_domain_matches(cookie, host)
                for scheme, host in self.origins
            )
        return True  # These are top-level safe GETs, including for Lax cookies.


class _PDFCookieJar(CookieJar):
    _now: int  # Initialized by CookieJar.make_cookies before tuple parsing.

    def _cookie_from_cookie_tuple(self, tup: _CookieTuple, request: Request) -> Cookie | None:
        # Python 3.13's parser otherwise clears expired cookies *before* the
        # domain/security policy runs. Construct the expired value first, so a
        # refused foreign-domain Set-Cookie cannot delete an imported login.
        expires = tup[2].get("expires")
        parser = cast(_CookieTupleParser, super())
        if isinstance(expires, int) and expires <= self._now:
            adjusted = (tup[0], tup[1], {**tup[2], "expires": self._now + 1}, tup[3])
            cookie = parser._cookie_from_cookie_tuple(adjusted, request)
            if cookie is not None:
                cookie.expires = expires
            return cookie
        return parser._cookie_from_cookie_tuple(tup, request)


class _PDFCookies:
    """One ephemeral session; neither response cookies nor browser state are saved."""

    def __init__(self, snapshot: ProfileSnapshot) -> None:
        self.policy = _PDFCookiePolicy()
        self.jar = _PDFCookieJar(policy=self.policy)
        self.policy.jar = self.jar
        self.cookies = httpx.Cookies(self.jar)
        state = snapshot.storage_state or {}
        for item in state.get("cookies", []):
            if "partitionKey" in item or item.get("_crHasCrossSiteAncestor"):
                continue
            domain = item["domain"]
            try:
                raw_host = httpx.URL(scheme="https", host=domain.removeprefix(".")).raw_host.decode(
                    "ascii"
                )
                if not raw_host or raw_host.endswith("."):
                    raise ValueError("Invalid cookie host")
                domain = ("." if domain.startswith(".") else "") + raw_host
                rest = {"SameSite": item["sameSite"]}
                if item["httpOnly"]:
                    rest["HttpOnly"] = ""
                cookie = Cookie(
                    version=0,
                    name=item["name"],
                    value=item["value"],
                    port=None,
                    port_specified=False,
                    domain=domain,
                    domain_specified=domain.startswith("."),
                    domain_initial_dot=domain.startswith("."),
                    path=cast(_CookiePathCodec, cookiejar).escape_path(item["path"]),
                    path_specified=True,
                    secure=item["secure"],
                    expires=None if item["expires"] == -1 else int(item["expires"]),
                    discard=item["expires"] == -1,
                    comment=None,
                    comment_url=None,
                    rest=rest,
                )
            except (ValueError, TypeError, UnicodeError, httpx.InvalidURL):
                raise ProfileError(
                    "invalid_state", "Profile cookies cannot be used for direct PDF capture"
                ) from None
            if not _safe_cookie(cookie):
                raise ProfileError(
                    "invalid_state", "Profile cookies cannot be used for direct PDF capture"
                )
            if not cookie.is_expired():
                self.jar.set_cookie(cookie)
                if cookie.domain_specified:
                    self.policy.domain_scopes.add(cookie.domain.removeprefix("."))
        if not self.jar:
            raise ProfileError(
                "unsupported_auth",
                "Direct PDF capture requires saved, unexpired, unpartitioned cookies; "
                "JavaScript, local storage and IndexedDB logins are not supported",
            )

    def prepare(self, request: httpx.Request) -> None:
        self.policy.visit(request.url)
        self.cookies.set_cookie_header(request)
        if len(request.headers.get("cookie", "").encode("ascii")) > MAX_COOKIE_HEADER_BYTES:
            raise ProfileError("too_large", "PDF request cookies exceed the 64 KiB header limit")

    def receive(self, request: httpx.Request, status: int, headers: httpx.Headers) -> None:
        self.cookies.extract_cookies(httpx.Response(status, headers=headers, request=request))
        if len(self.jar) > MAX_PDF_COOKIES:
            raise ProfileError("too_large", "PDF response cookies exceed the supported entry limit")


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
    url: str,
    policy: NetworkPolicy,
    *,
    auto_detect: bool = False,
    profile: ProfileSnapshot | None = None,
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
    cookies = _PDFCookies(profile) if profile is not None else None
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
                        if auto_detect
                        else "application/pdf"
                    ),
                    "Accept-Encoding": "identity",
                }
                request = httpx.Request("GET", target, headers=headers)
                if cookies is not None:
                    cookies.prepare(request)
                async with client.stream(
                    "GET", str(target), headers=request.headers.raw
                ) as response:
                    fields = httpx.Headers(response.headers)
                    if cookies is not None:
                        cookies.receive(request, response.status, fields)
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
                            signature = data + chunk[: 5 - len(data)]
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
    except (
        EgressDenied,
        httpcore.NetworkError,
        httpcore.ProtocolError,
        httpcore.TimeoutException,
        OSError,
    ) as exc:
        refused = isinstance(exc, EgressDenied)
        if refused and not pinned.denials:
            raise  # an invalid URL or redirect, refused before any connection
        if auto_detect and not pdf_response and not refused:
            return None
        if pinned.denials:
            LOGGER.warning("PDF not opened. Connections refused or failed: %s", pinned.denials)
            raise EgressDenied(PAGE_UNREACHABLE) from exc
        outcome = "timed out" if isinstance(exc, TimeoutError) else "failed"
        raise ValueError(f"PDF download {outcome}") from exc
    raise ValueError("Too many PDF redirects")


async def capture_pdf(
    config: CaptureConfig,
    settings: Settings,
    *,
    auto_detect: bool = False,
    url: str | None = None,
) -> CaptureResult | None:
    """Render PDF pages without Chromium, or return None for auto-detected HTML.

    With url, the document is there: a browser opened the page and was sent on to it.
    """
    from app.auth import current_owner
    from app.capture import (
        CaptureManifest,
        CaptureResult,
        ScrollPolicy,
        SweepStats,
        bind_profile_snapshot,
    )
    from app.pdf_raster import PdfText, render_pdf
    from app.tesseract import scripts_of

    start = time.perf_counter()
    snapshot = await asyncio.to_thread(
        bind_profile_snapshot, config, settings.storage.profiles_root
    )
    config.report_stage("NAVIGATING")
    owner = config.owner if config.owner is not None else current_owner()
    downloaded = await fetch_pdf(
        url or config.url,
        network_policy(settings, owner=owner),
        auto_detect=auto_detect,
        profile=snapshot,
    )
    if downloaded is None:
        return None
    data, document_url, policy, redirects = downloaded
    config.report_stage("CAPTURING")
    long_side_px = config.long_side_px or settings.browser.long_side_px
    links: list[tuple[int, str]] = []
    text = PdfText()
    tiles = await render_pdf(
        data,
        long_side_px=long_side_px,
        links=links,
        text=text,
        progress=lambda done, total: config.report_stage("TILING", done, total),
    )
    model = config.ocr_model or settings.ocr.model
    manifest = CaptureManifest(
        url=config.url,
        cft_label="not-applicable",
        cft_version="not-applicable",
        playwright_channel="none",
        playwright_version="not-applicable",
        browser_transport="pdfium",
        screenshot_style_hash="not-applicable",
        viewport_width=max(tile.width for tile in tiles),
        viewport_height=max(tile.height for tile in tiles),
        device_scale_factor=1,
        long_side_px=long_side_px,
        capture_ms=int((time.perf_counter() - start) * 1000),
        tiles_total=len(tiles),
        scroll_policy=ScrollPolicy(
            settle_ms=0,
            max_steps=len(tiles),
            viewport_overlap_px=0,
            viewport_step_px=0,
        ),
        sweep_stats=SweepStats(
            sweep_count=0,
            total_scroll_height=sum(tile.height for tile in tiles),
            shrink_events=0,
            retry_attempts=0,
            overlap_pairs=0,
            overlap_match_ratio=0.0,
        ),
        user_agent=USER_AGENT,
        shrink_retry_limit=0,
        blocklist_version="not-applicable",
        blocklist_hits={},
        warnings=[],
        overlap_match_ratio=None,
        validation_failures=[],
        profile_id=config.profile_id,
        profile_state_sha256=snapshot.revision if snapshot is not None else None,
        profile_state_status="read_only" if snapshot is not None else None,
        cache_seed=config.cache_seed,
        cache_key=config.cache_key,
        requested_ocr_policy=config.ocr_policy,
        selected_ocr_policy=config.ocr_policy or model,
        ocr_model=model,
        ocr_use_fp8=config.ocr_use_fp8 if config.ocr_use_fp8 is not None else settings.ocr.use_fp8,
        ocr_max_tiles_in_flight=config.ocr_max_tiles_in_flight,
        network_policy=policy,
        navigation={
            "document_url": document_url,
            "status": 200,
            "content_type": "application/pdf",
            "redirect_count": redirects,
            "pdf_sha256": hashlib.sha256(data).hexdigest(),
            "pdf_bytes": len(data),
            "pdf_pages": len(tiles),
            # Checkpoint serialization sorts object keys. Preserve link ordinals
            # in a sequence so frozen replay keeps the same page and target order.
            "pdf_links": list(_pdf_targets(links, document_url).items()),
            # None for a scan without a text layer, or if that one isn't in a known language.
            "pdf_scripts": [
                (script, round(share, 2), language)
                for script, share, language in scripts_of(text.sample(), text.language)
            ],
            # Only this part of the text corrects what was misread.
            "pdf_visible_text": round(text.visible(), 2),
            "renderer": "pdfium",
            "pypdfium2_version": renderer_version(),
        },
    )
    if auto_detect:
        manifest.navigation["pdf_detection"] = AUTO_DETECT_VERSION
    return CaptureResult(
        tiles=tiles,
        manifest=manifest,
        document_url=document_url,
        # As the elements of a web page, so that they correct what was misread.
        dom_overlay=[
            {
                **element,
                "href": None,
                "css_box": {
                    "x": part.left,
                    "y": tile.source_y_offset + part.top,
                    "width": part.right - part.left,
                    "height": part.bottom - part.top,
                },
                "viewport_y_offset": tile.source_y_offset,
            }
            for tile, lines, tables in zip(tiles, text.pages, text.tables, strict=True)
            for part, element in _elements(lines, tables)
        ],
    )


def _elements(
    lines: list[PdfLine], tables: list[PdfTable]
) -> Iterator[tuple[PdfLine | PdfTable | PdfCell, dict[str, object]]]:
    """The lines of a page that can be seen, and its tables with their cells."""
    for line in lines:
        if line.drawn and not line.sideways:
            yield (
                line,
                {
                    "tag": "line",
                    "text": line.text,
                    "font_size": line.size,
                    "bold": line.bold,
                    "heading": line.heading,
                    "continued": line.continued,
                },
            )
    for table in tables:
        yield table, {"tag": "table", "text": "table"}
        for number, row in enumerate(table.rows):
            for column, cell in enumerate(row):
                if cell:
                    tag = "td" if number else "th"
                    yield cell, {"tag": tag, "text": cell.text, "cell": [number, column, 1, 1]}
