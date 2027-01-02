"""Exercise public PDF admission, network policy, persisted pages and frozen OCR replay."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace

import httpx
import pytest

from app import capture, jobs, main, pdf_capture, pdf_raster
from app.auth import create_api_key
from app.egress import EgressDenied, NetworkPolicy
from app.ocr_client import OCRQuotaStatus, SubmitTilesResult
from app.pdf_capture import fetch_pdf
from app.profiles import ProfileError, import_profile, read_profile
from app.schemas import JobCreateRequest, uses_pdf_capture
from app.store import StorageConfig, Store
from tests.test_pdf_raster import _document

LOCAL = NetworkPolicy(("127.0.0.1/32",))


def _cookie(name="session", value="profile-secret", **overrides):
    return {
        "name": name,
        "value": value,
        "domain": "example.org",
        "path": "/",
        "expires": -1,
        "httpOnly": True,
        "secure": False,
        "sameSite": "Lax",
        **overrides,
    }


def _profile(root, cookies, *, origins=None):
    import_profile(
        root,
        "work",
        {"cookies": cookies, "origins": origins or []},
        expected_revision=None,
    )
    return read_profile(root, "work")


def _request(session, url):
    request = httpx.Request("GET", url)
    session.prepare(request)
    return request


def _cookie_values(request):
    # SimpleCookie parses Set-Cookie attributes and would hide legal request
    # cookie names such as "domain" and "secure". These fixture values contain
    # no semicolons, so inspect the actual name=value request fields directly.
    return dict(
        field.strip().split("=", 1)
        for field in request.headers.get("cookie", "").split(";")
        if field.strip()
    )


def test_profile_cookie_scope_expiry_secure_and_path_boundaries(tmp_path):
    session = pdf_capture._PDFCookies(
        _profile(
            tmp_path,
            [
                _cookie("host", domain="files.example.org", path="/private"),
                _cookie("domain", domain=".example.org"),
                _cookie("secure", domain="files.example.org", secure=True),
                _cookie("wrong-path", domain="files.example.org", path="/private-only"),
                _cookie("expired", domain="files.example.org", expires=0),
                _cookie("other", domain="other.test"),
                _cookie(
                    "partitioned", domain="files.example.org", partitionKey="https://example.org"
                ),
            ],
        )
    )
    assert set(
        _cookie_values(_request(session, "https://files.example.org/private/report.pdf"))
    ) == {
        "host",
        "domain",
        "secure",
    }
    assert set(
        _cookie_values(_request(session, "http://files.example.org/private/report.pdf"))
    ) == {
        "host",
        "domain",
    }
    assert set(
        _cookie_values(_request(session, "https://files.example.org/private2/report.pdf"))
    ) == {
        "domain",
        "secure",
    }
    assert set(
        _cookie_values(_request(session, "https://sub.files.example.org/private/report.pdf"))
    ) == {"domain"}
    assert not _cookie_values(_request(session, "https://example.org.attacker.test/report.pdf"))


def test_imported_cookie_paths_use_the_same_encoded_boundaries_as_response_cookies(tmp_path):
    session = pdf_capture._PDFCookies(_profile(tmp_path, [_cookie(path="/private%2freports/é")]))
    request = _request(session, "https://example.org/private%2Freports/%C3%A9/first.pdf")
    assert _cookie_values(request) == {"session": "profile-secret"}
    session.receive(
        request,
        302,
        httpx.Headers({"set-cookie": "redirect=nonce; Path=/private%2freports/%c3%a9"}),
    )
    assert _cookie_values(
        _request(session, "https://example.org/private%2Freports/%C3%A9/next.pdf")
    ) == {
        "session": "profile-secret",
        "redirect": "nonce",
    }
    assert not _cookie_values(
        _request(session, "https://example.org/private/reports/%C3%A9/next.pdf")
    )
    assert not _cookie_values(
        _request(session, "https://example.org/private%2Freports/%C3%A9x/next.pdf")
    )


@pytest.mark.parametrize(
    ("domain", "matching", "outside"),
    [
        ("localhost", "http://localhost/report.pdf", "http://localhost.local/report.pdf"),
        ("::1", "http://[::1]/report.pdf", "http://[::2]/report.pdf"),
        ("[::1]", "http://[::1]/report.pdf", "http://[::2]/report.pdf"),
        (".127.0.0.1", "http://127.0.0.1/report.pdf", "http://sub.127.0.0.1/report.pdf"),
        (
            "bücher.example",
            "https://xn--bcher-kva.example/report.pdf",
            "https://sub.xn--bcher-kva.example/report.pdf",
        ),
    ],
)
def test_profile_cookie_host_normalization_has_no_synthetic_aliases(
    tmp_path, domain, matching, outside
):
    session = pdf_capture._PDFCookies(_profile(tmp_path, [_cookie(domain=domain)]))
    request = _request(session, matching)
    assert _cookie_values(request) == {"session": "profile-secret"}
    session.receive(request, 302, httpx.Headers({"set-cookie": "redirect=nonce; Path=/"}))
    assert _cookie_values(_request(session, matching)) == {
        "session": "profile-secret",
        "redirect": "nonce",
    }
    assert not _cookie_values(_request(session, outside))


def test_response_cookie_expiry_requires_domain_and_secure_authority(tmp_path):
    session = pdf_capture._PDFCookies(
        _profile(
            tmp_path,
            [
                _cookie("local", domain="a.example.org"),
                _cookie("foreign", domain=".other.test"),
                _cookie("secure", domain="a.example.org", secure=True),
            ],
        )
    )
    request = _request(session, "http://a.example.org/private/start")
    session.receive(
        request,
        302,
        httpx.Headers(
            [
                ("set-cookie", "local=; Max-Age=0; Path=/"),
                ("set-cookie", "foreign=; Domain=.other.test; Max-Age=0; Path=/"),
                ("set-cookie", "secure=; Max-Age=0; Path=/"),
                ("set-cookie", "new=next-hop; Path=/private"),
                ("set-cookie", "partition=blocked; Partitioned; Secure; Path=/"),
            ]
        ),
    )
    assert _cookie_values(_request(session, "http://a.example.org/private/finish")) == {
        "new": "next-hop"
    }
    assert _cookie_values(_request(session, "https://a.example.org/private/finish")) == {
        "new": "next-hop",
        "secure": "profile-secret",
    }
    assert _cookie_values(_request(session, "https://other.test/report.pdf")) == {
        "foreign": "profile-secret"
    }


def test_response_cookies_keep_imported_domain_scopes_and_reject_new_public_suffix_scope(tmp_path):
    session = pdf_capture._PDFCookies(
        _profile(
            tmp_path,
            [
                _cookie("known-domain", domain=".example.org"),
                _cookie("tenant-only", domain="tenant.github.io"),
            ],
        )
    )
    request = _request(session, "https://a.example.org/auth/start")
    session.receive(
        request,
        302,
        httpx.Headers(
            [
                ("set-cookie", "nonce=allowed; Domain=.example.org; Path=/auth"),
                ("set-cookie", "too-wide=blocked; Domain=org; Path=/"),
            ]
        ),
    )
    assert _cookie_values(_request(session, "https://b.example.org/auth/finish")) == {
        "known-domain": "profile-secret",
        "nonce": "allowed",
    }
    request = _request(session, "https://tenant.github.io/report.pdf")
    session.receive(
        request,
        302,
        httpx.Headers(
            [
                ("set-cookie", "suffix=blocked; Domain=github.io; Path=/"),
                ("set-cookie", "host=allowed; Domain=tenant.github.io; Path=/"),
            ]
        ),
    )
    assert not _cookie_values(_request(session, "https://other.github.io/report.pdf"))
    assert _cookie_values(_request(session, "https://tenant.github.io/report.pdf")) == {
        "tenant-only": "profile-secret",
        "host": "allowed",
    }


def test_strict_cookies_are_not_restored_after_cross_site_redirect(tmp_path):
    session = pdf_capture._PDFCookies(
        _profile(
            tmp_path,
            [
                _cookie("strict", domain=".example.org", sameSite="Strict", secure=True),
                _cookie("lax", domain=".example.org", sameSite="Lax", secure=True),
            ],
        )
    )
    assert set(_cookie_values(_request(session, "https://a.example.org/start"))) == {
        "strict",
        "lax",
    }
    assert set(_cookie_values(_request(session, "https://b.example.org/report.pdf"))) == {
        "strict",
        "lax",
    }
    assert not _cookie_values(_request(session, "https://other.test/redirect"))
    assert set(_cookie_values(_request(session, "https://a.example.org/report.pdf"))) == {"lax"}


def test_response_cookies_cannot_replace_prefixed_credentials_with_weaker_scope(tmp_path):
    session = pdf_capture._PDFCookies(
        _profile(
            tmp_path,
            [
                _cookie("__Host-session", secure=True),
                _cookie("__Secure-session", secure=True),
            ],
        )
    )
    request = _request(session, "https://example.org/start")
    session.receive(
        request,
        302,
        httpx.Headers(
            [
                ("set-cookie", "__Host-session=weaker; Secure; Domain=example.org; Path=/"),
                ("set-cookie", "__Secure-session=weaker; Path=/"),
                ("set-cookie", "partitioned=weaker; Secure; pArTiTiOnEd; Path=/"),
            ]
        ),
    )
    assert _cookie_values(_request(session, "https://example.org/report.pdf")) == {
        "__Host-session": "profile-secret",
        "__Secure-session": "profile-secret",
    }


def test_pdf_cookie_header_and_response_entry_limits_are_bounded(tmp_path, monkeypatch):
    session = pdf_capture._PDFCookies(_profile(tmp_path, [_cookie(value="s" * 65536)]))
    with pytest.raises(ProfileError, match="64 KiB"):
        _request(session, "https://example.org/report.pdf")
    monkeypatch.setattr(pdf_capture, "MAX_PDF_COOKIES", 1)
    request = httpx.Request("GET", "https://example.org/report.pdf")
    with pytest.raises(ProfileError, match="entry limit"):
        session.receive(request, 302, httpx.Headers({"set-cookie": "second=secret; Path=/"}))


@pytest.mark.parametrize(
    "cookie",
    [
        _cookie(name="bad;name"),
        _cookie(value="secret\r\nX-Injected: yes"),
        _cookie(value="secret; injected=yes"),
        _cookie(value="secret\u0085"),
        _cookie(domain="invalid-secret:host"),
        _cookie(name="__Secure-session", secure=False),
        _cookie(name="__Host-session", domain=".example.org", secure=True),
        _cookie(name="__Host-session", path="/private", secure=True),
        _cookie(name="__Http-session", secure=True, httpOnly=False),
        _cookie(sameSite="None", secure=False),
    ],
)
def test_unsafe_profile_cookies_refuse_without_credential_echo(tmp_path, cookie):
    snapshot = _profile(tmp_path, [cookie])
    with pytest.raises(ProfileError) as error:
        pdf_capture._PDFCookies(snapshot)
    assert error.value.code == "invalid_state"
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "cookies",
    [
        [],
        [_cookie(expires=0)],
        [_cookie(partitionKey="https://example.org")],
    ],
)
def test_pdf_profiles_require_usable_cookies_not_javascript_storage(tmp_path, cookies):
    snapshot = _profile(
        tmp_path,
        cookies,
        origins=[
            {
                "origin": "https://example.org",
                "localStorage": [{"name": "token", "value": "secret"}],
            }
        ],
    )
    with pytest.raises(ProfileError, match="local storage") as error:
        pdf_capture._PDFCookies(snapshot)
    assert error.value.code == "unsupported_auth" and "secret" not in str(error.value)


@pytest.fixture
async def origin():
    pdf = _document(
        links=[
            (1, "https://example.org/guide"),
            (1, "https://example.org/guide"),
            (1, "javascript:alert(1)"),
            (1, "https://alice:secret@example.org/"),
            (2, "https://example.org/guide"),
            (2, "more.pdf"),
            (2, "#page=1"),
        ]
    )
    requests = []

    async def handle(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            path = headers.split(b" ")[1].decode()
            requests.append((path, headers.lower()))
            responses = {
                "/report.PDF?token=x": b"302 Found\r\nLocation: /download#page=1\r\nSet-Cookie: a=b\r\n\r\n",
                "/download": b"200 OK\r\nContent-Type: application/octet-stream\r\n\r\n" + pdf,
                "/typed": b"200 OK\r\nContent-Type: application/pdf; charset=binary\r\n\r\n" + pdf,
                "/attached": b"200 OK\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment\r\n\r\n"
                + pdf,
                "/script": b"200 OK\r\nContent-Type: text/html\r\n\r\n<script>location = '/typed'</script>",
                "/favicon.ico": b"404 Not Found\r\nContent-Length: 0\r\n\r\n",
                "/wrong-type": b"200 OK\r\nContent-Type: text/html\r\n\r\n" + pdf,
                "/opaque-redirect": b"302 Found\r\nLocation: /download\r\n\r\n",
                "/html": b"200 OK\r\nContent-Type: text/html\r\n\r\n<html>Article</html>",
                "/fake-opaque?token=secret": b"200 OK\r\nContent-Type: application/octet-stream\r\n\r\n<html>Article</html>",
                "/fake-opaque": b"200 OK\r\nContent-Type: application/octet-stream\r\n\r\n<html>Article</html>",
                "/not-found": b"404 Not Found\r\nContent-Type: text/html\r\n\r\n<html>Missing</html>",
                "/encoded-html": b"200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\n\r\n",
                "/empty": b"200 OK\r\nContent-Length: 0\r\n\r\n",
                "/loop": b"301 Moved\r\nLocation: /loop\r\n\r\n",
                "/bad": b"307 Temporary\r\nLocation: file:///unsafe\r\n\r\n",
                "/auth": b"308 Permanent\r\nLocation: http://u:p@example.org/file\r\n\r\n",
                "/deny": b"303 See Other\r\nLocation: http://127.0.0.2/blocked\r\n\r\n",
                "/two": b"302 Found\r\nLocation: /download\r\nLocation: /deny\r\n\r\n",
                "/fake": b"200 OK\r\nContent-Type: application/pdf\r\n\r\n<html>oops</html>",
                "/large": b"200 OK\r\nContent-Length: 999999999\r\n\r\n",
                "/encoded": b"200 OK\r\nContent-Encoding: gzip\r\n\r\n" + pdf,
                "/partial": b"206 Partial\r\n\r\n" + pdf,
                "/partial-pdf": b"206 Partial\r\nContent-Type: application/pdf\r\n\r\n" + pdf,
                "/short": b"200 OK\r\nContent-Length: 2000\r\n\r\n%PDF-",
            }
            if path == "/private.PDF":
                responses[path] = (
                    b"302 Found\r\nLocation: /private/download\r\n"
                    b"Set-Cookie: flow=redirect-private-nonce; Path=/private; HttpOnly; SameSite=Lax\r\n\r\n"
                    if b"session=" in headers.lower()
                    else b"401 Unauthorized\r\nContent-Type: text/html\r\n\r\nLogin required"
                )
            elif path == "/private/download":
                responses[path] = (
                    b"200 OK\r\nContent-Type: application/pdf\r\n\r\n" + pdf
                    if b"session=" in headers.lower()
                    and b"flow=redirect-private-nonce" in headers.lower()
                    else b"403 Forbidden\r\nContent-Type: text/html\r\n\r\nSession required"
                )
            writer.write(b"HTTP/1.1 " + responses[path])
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}", pdf, requests


@pytest.mark.parametrize("auto_detect", [False, True])
@pytest.mark.parametrize("profiled", [False, True])
async def test_policy_applies_before_requests_and_after_redirects(
    origin, tmp_path, monkeypatch, auto_detect, profiled
):
    url, _, requests = origin
    profile = _profile(tmp_path, [_cookie(domain="127.0.0.1")]) if profiled else None
    with pytest.raises(EgressDenied) as refused:
        await fetch_pdf(
            url + "/download", NetworkPolicy(), auto_detect=auto_detect, profile=profile
        )
    assert requests == []
    # A tenant must not learn from the answer which private names exist.
    with pytest.raises(EgressDenied) as missing:
        await fetch_pdf("http://no-such-host.invalid/download", NetworkPolicy(), profile=profile)
    assert str(refused.value) == str(missing.value)
    for path in ("/deny", "/auth", "/bad"):
        with pytest.raises(EgressDenied):
            await fetch_pdf(url + path, LOCAL, auto_detect=auto_detect, profile=profile)
    assert [p for p, _ in requests] == ["/deny", "/auth", "/bad"]
    monkeypatch.setattr(pdf_raster, "MAX_PDF_BYTES", 100)
    with pytest.raises(ValueError, match="download limit"):
        await fetch_pdf(url + "/download", LOCAL, auto_detect=auto_detect, profile=profile)


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("/loop", "redirect loop"),
        ("/two", "single PDF redirect"),
        ("/partial", "HTTP 206"),
        ("/large", "content length"),
        ("/fake", "not a PDF"),
        ("/encoded", "encoding"),
        ("/short", "download failed"),
    ],
)
async def test_reject_incomplete_or_misleading_responses(origin, path, message):
    with pytest.raises(ValueError, match=message):
        await fetch_pdf(origin[0] + path, LOCAL)


@pytest.mark.parametrize("path", ["/download", "/typed", "/wrong-type", "/opaque-redirect"])
async def test_auto_detects_opaque_pdf_from_actual_bytes(origin, path):
    url, pdf, requests = origin
    result = await fetch_pdf(url + path, LOCAL, auto_detect=True)
    assert result is not None
    data, document_url, policy, redirects = result
    assert data == pdf
    assert document_url == url + ("/download" if path == "/opaque-redirect" else path)
    assert policy["mode"] == "public-plus-server-grants"
    assert redirects == int(path == "/opaque-redirect")
    # A detected PDF continues the same stream instead of downloading it again.
    assert [p for p, _ in requests] == (["/opaque-redirect", "/download"] if redirects else [path])


@pytest.mark.parametrize("path", ["/html", "/fake-opaque", "/not-found", "/encoded-html", "/empty"])
async def test_auto_returns_non_pdf_responses_to_browser(origin, path):
    assert await fetch_pdf(origin[0] + path, LOCAL, auto_detect=True) is None


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("/fake", "not a PDF"),
        ("/partial-pdf", "HTTP 206"),
        ("/short", "download failed"),
    ],
)
async def test_auto_does_not_hide_detected_pdf_failures(origin, path, message):
    with pytest.raises(ValueError, match=message):
        await fetch_pdf(origin[0] + path, LOCAL, auto_detect=True)


async def test_auto_closes_html_stream_without_reading_full_body():
    closed = asyncio.Event()

    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                b"Content-Length: 999999999\r\n\r\n<html>"
            )
            await writer.drain()
            assert await reader.read() == b""
            closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/article"
        async with asyncio.timeout(2):
            assert await fetch_pdf(url, LOCAL, auto_detect=True) is None
            await closed.wait()


async def test_auto_cancellation_closes_partial_pdf_stream():
    receiving = asyncio.Event()
    closed = asyncio.Event()

    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n\r\n%PDF-")
            await writer.drain()
            receiving.set()
            assert await reader.read() == b""
            closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/document"
        async with asyncio.timeout(2):
            task = asyncio.create_task(fetch_pdf(url, LOCAL, auto_detect=True))
            await receiving.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await closed.wait()


@pytest.mark.parametrize(
    ("mode", "profile_id", "expected_requests"),
    [
        ("auto", None, ["/html"]),
        ("auto", "personal", []),
        ("screenshot", None, []),
    ],
)
async def test_html_auto_fallback_and_profile_bypass(
    origin,
    operator_network_settings,
    monkeypatch,
    mode,
    profile_id,
    expected_requests,
):
    class BrowserSelected(Exception):
        pass

    def browser_selected():
        raise BrowserSelected

    monkeypatch.setattr(capture, "async_playwright", browser_selected)
    config = capture.CaptureConfig(
        url=origin[0] + "/html",
        capture_mode=mode,
        profile_id=profile_id,
    )
    with pytest.raises(BrowserSelected):
        await capture._capture_tiles(config, operator_network_settings)
    assert [path for path, _ in origin[2]] == expected_requests


@pytest.mark.parametrize(
    ("path", "fetched"),
    [
        ("/typed", ["/typed"]),
        ("/download", ["/download"]),  # the browser doesn't show this type but saves the file
        ("/attached", ["/attached"]),
        ("/report.PDF?token=x", ["/report.PDF?token=x", "/download"]),
        ("/script", ["/typed"]),
        ("/private.PDF", ["/private.PDF", "/private/download"]),
    ],
)
async def test_browser_mode_reads_a_pdf_instead_of_its_viewer(
    origin, operator_network_settings, tmp_path, path, fetched
):
    url, pdf, requests = origin
    settings = replace(
        operator_network_settings,
        storage=replace(operator_network_settings.storage, profiles_root=tmp_path),
    )
    config = capture.CaptureConfig(url=url + path, long_side_px=320)
    if "private" in path:
        _profile(tmp_path, [_cookie(domain="127.0.0.1")])
        config.profile_id = "work"
        capture.bind_profile_snapshot(config, tmp_path)
    result = await capture._capture_tiles(config, settings)
    manifest = result.manifest
    assert manifest.url == url + path and manifest.browser_transport == "pdfium"
    assert manifest.navigation["pdf_sha256"] == hashlib.sha256(pdf).hexdigest()
    assert manifest.navigation["document_url"] == url + fetched[-1]
    assert [max(tile.width, tile.height) for tile in result.tiles] == [320, 320]
    assert [asked for asked, _ in requests if asked != "/favicon.ico"][-len(fetched) :] == fetched
    if "private" in path:
        assert b"session=profile-secret" in requests[-1][1]
        assert manifest.profile_state_status == "saved"


async def test_browser_mode_names_a_download_that_is_no_pdf(origin, operator_network_settings):
    config = capture.CaptureConfig(url=origin[0] + "/fake-opaque?token=secret")
    with pytest.raises(RuntimeError, match="it is a download that isn't a PDF") as failure:
        await capture._capture_tiles(config, operator_network_settings)
    assert "secret" not in str(failure.value)


def test_cache_identity_tracks_both_renderers(monkeypatch):
    request = JobCreateRequest(url="https://example.org/document", capture_mode="auto")
    config = jobs._build_capture_config(request, main.settings)
    baseline = jobs._build_cache_seed(config=config, settings=main.settings)
    screenshot = replace(config, capture_mode="screenshot")
    screenshot_seed = jobs._build_cache_seed(config=screenshot, settings=main.settings)
    monkeypatch.setattr(pdf_capture, "renderer_version", lambda: "different-pdfium")
    assert jobs._build_cache_seed(config=config, settings=main.settings) != baseline
    # The browser may find a PDF behind any address.
    assert jobs._build_cache_seed(config=screenshot, settings=main.settings) != screenshot_seed
    monkeypatch.setattr(pdf_capture, "renderer_version", lambda: pdf_capture.version("pypdfium2"))
    browser = replace(main.settings.browser, cft_version="chrome-131.0.0.0")
    assert (
        jobs._build_cache_seed(config=config, settings=replace(main.settings, browser=browser))
        != baseline
    )


def test_mode_and_request_identity():
    url = "https://example.org/paper%2EPdF?q=x#p=1"
    assert uses_pdf_capture(url, "auto")
    assert not uses_pdf_capture("https://example.org/?path=x.pdf", "auto")
    assert not uses_pdf_capture(url, "screenshot")
    assert uses_pdf_capture("https://example.org/download", "pdf")
    assert "capture_mode" not in JobCreateRequest(url=url).model_dump()
    keys = set()
    for mode in ("auto", "screenshot", "pdf"):
        request = JobCreateRequest.model_validate({"url": url, "capture_mode": mode})
        config = jobs._build_capture_config(request, main.settings)
        keys.add(jobs._build_cache_seed(config=config, settings=main.settings))
    assert len(keys) == 3
    private = JobCreateRequest(url=url, capture_mode="auto", profile_id="personal")
    assert jobs._build_capture_config(private, main.settings).profile_id == "personal"


async def _done(client, job_id):
    async with asyncio.timeout(60):
        while True:
            response = await client.get(f"/jobs/{job_id}")
            assert response.status_code == 200, response.text
            result = response.json()
            if result["state"] == "DONE":
                return result
            assert result["state"] not in {"FAILED", "CANCELLED"}, result.get("error")
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("mode", ["pdf", "auto"])
async def test_profile_pdf_capture_uses_admitted_cookies_and_keeps_owner_revision_identity(
    origin,
    tmp_path,
    monkeypatch,
    mode,
):
    """Real HTTP/PDFium/Store flow with explicit fixture OCR; no external provider."""
    url, _, requests = origin
    profiles = tmp_path / "profiles"
    settings = replace(
        main.settings,
        REQUIRE_API_KEY=True,
        API_KEY_HEADER="X-API-Key",
        NETWORK_PRIVATE_CIDRS=LOCAL.private_cidrs,
        NETWORK_TRUSTED_OWNERS=("owner:alice", "owner:bob"),
        storage=replace(main.settings.storage, profiles_root=profiles),
        ocr=replace(
            main.settings.ocr,
            backend="auto",
            model="olmOCR-2-7B-1025-FP8",
            local_url=None,
            local_autostart=False,
            remote_provider=None,
        ),
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setenv("REQUIRE_API_KEY", "true")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(capture, "get_settings", lambda: settings)
    monkeypatch.setattr(
        capture, "async_playwright", lambda: pytest.fail("Profile PDF started a browser")
    )
    manager = jobs.JobManager(store=store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    with store.session() as session:
        alice, _ = create_api_key(session, "alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "bob", owner="bob", rate_limit=1000)
    submissions = []

    async def submit(*, requests, on_progress, **kwargs):
        submissions.append([hashlib.sha256(request.tile_bytes).hexdigest() for request in requests])
        on_progress(2, 2)
        return SubmitTilesResult(
            markdown_chunks=["First private page", "Second private page"],
            batches=[],
            quota=OCRQuotaStatus(limit=None, used=2, threshold_ratio=0.7, warning_triggered=False),
        )

    original_state = {
        "cookies": [_cookie(value="alice-original-secret", domain="127.0.0.1")],
        "origins": [
            {"origin": url, "localStorage": [{"name": "token", "value": "browser-only-secret"}]}
        ],
    }
    refreshed_state = {
        **original_state,
        "cookies": [_cookie(value="alice-refreshed-secret", domain="127.0.0.1")],
    }
    first_snapshot = None
    actual_fetch = pdf_capture.fetch_pdf

    async def fetch_with_concurrent_import(target, policy, **kwargs):
        nonlocal first_snapshot
        snapshot = kwargs["profile"]
        assert snapshot is not None
        if first_snapshot is None:
            first_snapshot = snapshot
            # A browser/import can rotate login state after this job is admitted.
            # The real HTTP fetch must still use its immutable input snapshot.
            import_profile(
                profiles,
                "work",
                refreshed_state,
                expected_revision=snapshot.revision,
                owner=snapshot.owner,
            )
        return await actual_fetch(target, policy, **kwargs)

    monkeypatch.setattr(jobs, "submit_tiles", submit)
    monkeypatch.setattr(pdf_capture, "fetch_pdf", fetch_with_concurrent_import)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://test",
            headers={"X-API-Key": alice},
        ) as client:
            imported = await client.put(
                "/profiles/work", json={"storage_state": original_state, "expected_revision": None}
            )
            assert imported.is_success, imported.text
            revision = imported.json()["revision"]
            body = {
                "url": url + "/private.PDF",
                "capture_mode": mode,
                "profile_id": "work",
                "long_side_px": 320,
            }
            admitted = await client.post(
                "/jobs", json=body, headers={"Idempotency-Key": "private-pdf"}
            )
            assert admitted.is_success, admitted.text
            job_id = admitted.json()["id"]
            result = await _done(client, job_id)
            manifest = result["manifest"]
            assert manifest["profile_id"] == "work" and manifest["profile_state_sha256"] == revision
            assert manifest["profile_state_status"] == "read_only"
            assert manifest["browser_transport"] == "pdfium"
            assert [path for path, _ in requests] == ["/private.PDF", "/private/download"]
            assert all(b"session=alice-original-secret" in headers for _, headers in requests)
            assert b"flow=redirect-private-nonce" in requests[1][1]
            saved = read_profile(profiles, "work", owner="owner:alice")
            assert saved.storage_state == refreshed_state and saved.revision != revision
            citation = await client.post(
                f"/jobs/{job_id}/cite", json={"span": "Second private page"}
            )
            assert citation.is_success and citation.json()["page_number"] == 2
            journal = store.read_job_events(job_id=job_id, owner="owner:alice")
            public = json.dumps([result, journal, citation.json()])
            for secret in (
                "alice-original-secret",
                "alice-refreshed-secret",
                "redirect-private-nonce",
                "browser-only-secret",
            ):
                assert secret not in public
            assert first_snapshot is not None and first_snapshot.revision == revision

            await manager.wait_for_job_cleanup(job_id)
            retried = await client.post(
                "/jobs", json=body, headers={"Idempotency-Key": "private-pdf"}
            )
            assert retried.json()["id"] == job_id and len(requests) == 2
            refreshed = await client.post("/jobs", json=body)
            assert refreshed.is_success, refreshed.text
            refreshed_id = refreshed.json()["id"]
            current = await _done(client, refreshed_id)
            assert current["manifest"]["profile_state_sha256"] == saved.revision
            assert current["manifest"]["cache_seed"] != manifest["cache_seed"]
            assert not current["cache_hit"] and len(requests) == 4
            assert all(b"session=alice-refreshed-secret" in headers for _, headers in requests[2:])
            await manager.wait_for_job_cleanup(refreshed_id)
            cached = await client.post("/jobs", json=body)
            alias = await _done(client, cached.json()["id"])
            assert alias["cache_hit"] and alias["cache_source_job_id"] == refreshed_id
            assert len(requests) == 4 and len(submissions) == 2
            assert (
                read_profile(profiles, "work", owner="owner:alice").storage_state == refreshed_state
            )

            client.headers["X-API-Key"] = bob
            assert (await client.get(f"/jobs/{job_id}")).status_code == 404
            assert (await client.get("/profiles/work")).status_code == 404
            bob_state = {
                "cookies": [_cookie(value="bob-private-secret", domain="127.0.0.1")],
                "origins": [],
            }
            imported = await client.put(
                "/profiles/work", json={"storage_state": bob_state, "expected_revision": None}
            )
            assert imported.is_success, imported.text
            bob_job = await client.post("/jobs", json=body)
            assert bob_job.is_success, bob_job.text
            bob_result = await _done(client, bob_job.json()["id"])
            assert not bob_result["cache_hit"]
            assert bob_result["manifest"]["profile_state_sha256"] == imported.json()["revision"]
            assert all(b"session=bob-private-secret" in headers for _, headers in requests[4:])
            assert len(requests) == 6 and len(submissions) == 3
            assert read_profile(profiles, "work", owner="owner:bob").storage_state == bob_state
    finally:
        await manager.shutdown()
        await store.aclose()


@pytest.mark.parametrize(
    ("path", "expected_requests"),
    [
        ("/report.PDF?token=x", ["/report.PDF?token=x", "/download"]),
        ("/download", ["/download"]),
        ("/opaque-redirect", ["/opaque-redirect", "/download"]),
    ],
)
async def test_capture_page_citation_and_reprocess_without_refetch(
    origin,
    tmp_path,
    monkeypatch,
    path,
    expected_requests,
):
    url, pdf, requests = origin
    settings = replace(
        main.settings,
        REQUIRE_API_KEY=False,
        NETWORK_TRUST_LOCAL_OPERATOR=True,
        NETWORK_PRIVATE_CIDRS=LOCAL.private_cidrs,
        ocr=replace(
            main.settings.ocr,
            backend="auto",
            model="olmOCR-2-7B-1025-FP8",
            local_url=None,
            local_autostart=False,
            remote_provider=None,
        ),
    )
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    manager = jobs.JobManager(store=store)
    submissions = []

    async def submit(*, requests, on_progress, **kwargs):
        submissions.append([hashlib.sha256(r.tile_bytes).hexdigest() for r in requests])
        on_progress(2, 2)
        return SubmitTilesResult(
            markdown_chunks=[
                "# First\n\nFirst page text\n\n[Guide](https://example.org/guide)\n\nRepeated footer",
                "Repeated footer\n\n# Second\n\nSecond page text",
            ],
            batches=[],
            quota=OCRQuotaStatus(
                limit=None,
                used=2,
                threshold_ratio=0.7,
                warning_triggered=False,
            ),
        )

    monkeypatch.setenv("REQUIRE_API_KEY", "false")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", manager)
    monkeypatch.setattr(jobs, "global_settings", settings)
    monkeypatch.setattr(capture, "get_settings", lambda: settings)
    monkeypatch.setattr(capture, "async_playwright", lambda: pytest.fail("PDF started a browser"))
    monkeypatch.setattr(jobs, "submit_tiles", submit)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://test",
        ) as client:
            body = {"url": url + path, "capture_mode": "auto", "long_side_px": 320}
            headers = {"Idempotency-Key": "pdf-retry"}
            response = await client.post("/jobs", json=body, headers=headers)
            assert response.is_success, response.text
            job_id = response.json()["id"]
            await _done(client, job_id)
            assert [p for p, _ in requests] == expected_requests
            assert all(b"cookie:" not in headers for _, headers in requests)
            assert all(b"accept-encoding: identity" in headers for _, headers in requests)
            prefix = f"/jobs/{job_id}"
            result = (await client.get(prefix + "/result.json")).json()
            source = result["source_metadata"]
            assert source["pdf_pages"] == 2
            assert source["pdf_sha256"] == hashlib.sha256(pdf).hexdigest()
            assert source["document_url"] == url + "/download"
            links = (await client.get(prefix + "/navigation?source=pdf")).json()
            assert [(item["target_url"], item["pdf_pages"]) for item in links["links"]] == [
                ("https://example.org/guide", [1, 2]),
                (url + "/more.pdf", [2]),
            ]
            assert [item["source"] for item in result["links"]] == ["PDF+OCR", "PDF"]
            assert result["links"][0]["pdf_pages"] == [1, 2]
            assert (await client.get(prefix + "/links")).json()["counts"]["pdf"] == 2
            md = (await client.get(prefix + "/result.md")).text
            assert "javascript:" not in md and "secret" not in md
            assert url + "/more.pdf" in md
            assert md.count("Repeated footer") == 2
            assert md.count("coordinates=pdf_raster") == 2
            assert "page_number=2" in md
            assert md.index("First page text") < md.index("Second page text")
            tiles = await client.get(prefix + "/artifact/tiles.manifest.jsonl")
            assert tiles.headers["content-type"].startswith("application/x-ndjson")
            rows = [json.loads(line) for line in tiles.text.splitlines()]
            assert [row["sha256"] for row in rows] == submissions[0]
            citation = await client.post(prefix + "/cite", json={"span": "Second page text"})
            assert citation.is_success, citation.text
            assert citation.json()["page_number"] == 2
            assert citation.json()["tile_index"] == 1
            assert citation.json()["tile_sha256"] == rows[1]["sha256"]
            await manager.wait_for_job_cleanup(job_id)
            cached = await client.post("/jobs", json=body)
            assert cached.is_success, cached.text
            alias = cached.json()["id"]
            saved = await _done(client, alias)
            assert saved["cache_hit"] and saved["cache_source_job_id"] == job_id
            alias_cite = await client.post(f"/jobs/{alias}/cite", json={"span": "Second page text"})
            assert alias_cite.json()["page_number"] == 2
            assert len(requests) == len(expected_requests) and len(submissions) == 1
            conflict = await client.post(
                "/jobs", json={**body, "capture_mode": "screenshot"}, headers=headers
            )
            assert conflict.status_code == 409
            reprocess = await client.post(prefix + "/reprocess", json={})
            assert reprocess.is_success, reprocess.text
            child = reprocess.json()["new_job_id"]
            assert child != job_id
            await _done(client, child)
            replay = (await client.get(f"/jobs/{child}/result.json")).json()
            assert replay["source_metadata"] == source
            assert replay["links"] == result["links"]
            assert len(submissions) == 2 and submissions[0] == submissions[1]
            assert len(requests) == len(expected_requests)
    finally:
        await manager.shutdown()
        await store.aclose()
