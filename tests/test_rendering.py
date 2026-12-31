"""Export contracts use real child processes, SQLite, API and CLI boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import unicodedata
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from decouple import config
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from app import rendering
from app.dom_links import LinkRecord, append_links_appendix
from app.rendering import ExportError, ExportRequest, export_job, read_export
from app.settings import RenderingSettings
from app.store import StorageConfig, Store


@pytest.fixture
def stored_job(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    paths = store.allocate_run(
        job_id="capture", url="https://example.com/article", started_at=datetime.now(timezone.utc)
    )
    paths.markdown_path.write_text("# Captured report\n\nRevenue grew 12%.\n", encoding="utf-8")
    paths.manifest_path.write_text('{"tiles_total": 0}', encoding="utf-8")
    paths.links_path.write_text("[]", encoding="utf-8")
    paths.artifacts_manifest_path.write_text("[]", encoding="utf-8")
    store.update_status(job_id="capture", status="DONE")
    yield store, paths
    store.engine.dispose()


@pytest.fixture
def fake_fmd(tmp_path):
    counter = 0

    def create(mode="normal", marker=None):
        nonlocal counter
        counter += 1
        path = tmp_path / f"fmd-{counter}"
        path.write_text(
            f"#!{sys.executable}\n"
            + "import html, json, os, signal, sys, time\n"
            + "from pathlib import Path\n"
            + f"mode = {mode!r}\nmarker = {str(marker) if marker else None!r}\n"
            + f"version = {'0.9.0' if mode == 'version' else rendering.FMD_VERSION!r}\n"
            + """if sys.argv[1:] == ["--version"]:
    print("fmd " + version)
    sys.exit(0)
assert sys.argv[1:4] == ["--no-config", "render", "-"]
assert "--no-remote-images" in sys.argv and "--max-input-bytes" in sys.argv
assert sys.argv[sys.argv.index("--out") + 1] == "-"
assert os.environ["SOURCE_DATE_EPOCH"] == "0"
assert not any(key in os.environ for key in ("OPENAI_API_KEY", "HOME", "HTTP_PROXY", "PYTHONPATH"))
source = sys.stdin.read()
if marker:
    Path(marker).write_text(str(os.getpid()))
if mode == "hang":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(90)
if mode == "failure":
    print("source-secret /operator/private/path", file=sys.stderr)
    sys.exit(70)
if mode == "invalid":
    print("not a document")
elif mode == "overflow":
    sys.stdout.write("x" * 65536)
elif sys.argv[sys.argv.index("--to") + 1] == "html":
    print("<!DOCTYPE html><html><head></head><body><pre>" + html.escape(source) + "</pre></body></html>")
else:
    sys.stdout.buffer.write(b"%PDF-1.7\\n" + source.encode() + b"\\n%%EOF\\n")
print(json.dumps({"event": "warning", "warning": "unresolved_image", "detail": "source-secret /operator/private/path"}), file=sys.stderr)
""",
            encoding="utf-8",
        )
        path.chmod(0o700)
        return RenderingSettings(executable=str(path), timeout_seconds=5)

    return create


@pytest.mark.parametrize("format", ["html", "pdf"])
async def test_export_records_verified_artifacts_and_reuses_without_renderer(
    stored_job, fake_fmd, format, monkeypatch
):
    store, paths = stored_job
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-renderer")
    settings = fake_fmd()
    result = await export_job(store, "capture", ExportRequest(format=format), settings)
    assert result.reused is False
    assert result.source_sha256 == hashlib.sha256(paths.markdown_path.read_bytes()).hexdigest()
    content, receipt = read_export(store, "capture", format, result.source_sha256)
    assert result.sha256 == hashlib.sha256(content).hexdigest()
    assert result.size_bytes == len(content)
    assert result.warnings == ["unresolved_image"]
    assert "source-secret" not in receipt.model_dump_json()
    assert (paths.root / result.artifact_path).read_bytes() == content
    if format == "html":
        assert b'http-equiv="Content-Security-Policy"' in content
        assert b"script-src &#x27;none&#x27;" in content
        assert b"Revenue grew 12%." in content
        assert result.preview_url
    else:
        assert result.preview_url is None
    again = await export_job(
        store, "capture", ExportRequest(format=format), RenderingSettings("missing-fmd")
    )
    assert again.reused and again.sha256 == result.sha256
    inventory = store.inventory_artifacts("capture")
    assert result.artifact_path in {item["path"] for item in inventory["files"]}
    bundled = Store.load_bundle(store.build_bundle(job_id="capture"))
    assert bundled["markdown"] == paths.markdown_path.read_text()


async def test_export_joins_code_that_two_screenshots_share(stored_job, fake_fmd):
    store, paths = stored_job
    paths.markdown_path.write_text(
        "```py\na\n```\n\nMenu\n\n<!-- code-continued -->\n\n```py\nb\n```\n"
    )
    result = await export_job(store, "capture", ExportRequest(format="html"), fake_fmd())
    content, _ = read_export(store, "capture", "html", result.source_sha256)
    assert result.source_sha256 == hashlib.sha256(paths.markdown_path.read_bytes()).hexdigest()
    assert b"<pre>```py\na\nb\n```\n\nMenu\n" in content


async def test_export_makes_one_paragraph_of_the_list_of_links(stored_job, fake_fmd):
    store, paths = stored_job
    links = [
        LinkRecord(text=text, href=href, source="DOM", delta="DOM only")
        for text, href in (
            ("Skip", "#main"),
            ("a `tick", "https://example.com/a_(b)"),
            ("costs $5 — [new]", "https://example.com/c"),
            ("another ` one", "https://example.com/d"),
        )
    ]
    paths.markdown_path.write_text(append_links_appendix("# Page\n\nText\n", links))
    result = await export_job(store, "capture", ExportRequest(format="pdf"), fake_fmd())
    content, _ = read_export(store, "capture", "pdf", result.source_sha256)
    assert content.decode() == (
        "%PDF-1.7\n# Page\n\nText\n\n## Links Appendix\n\n"
        r"[a \`tick](https://example.com/a_\(b\)) · [costs \$5 — \[new\]](https://example.com/c)"
        " · [another \\` one](https://example.com/d)\n\n%%EOF\n"
    )
    # An ordinary section of that name, and a page with links to itself only.
    for text, expected in (
        ("## Links Appendix\n\n- [a](https://example.com/) — source: me\n", None),
        (append_links_appendix("Text", links[:1]), "Text\n\n"),
    ):
        assert rendering._readable(text) == (expected or text)


async def test_pdf_names_right_to_left_text_and_html_shows_it(stored_job, fake_fmd):
    store, paths = stored_job
    text = "- [العربية](https://ar.example/) — link\n- עברית חדשה\u200f, `می\u200cخواهم`\n"
    paths.markdown_path.write_text(text, encoding="utf-8")
    result = await export_job(store, "capture", ExportRequest(format="pdf"), fake_fmd())
    content, _ = read_export(store, "capture", "pdf", result.source_sha256)
    named = (
        "- [(Arabic script)](https://ar.example/) — link\n- (Hebrew script), `(Arabic script)`\n"
    )
    assert named in content.decode()
    assert result.warnings == ["right_to_left_text", "unresolved_image"]
    result = await export_job(store, "capture", ExportRequest(format="html"), fake_fmd())
    content, _ = read_export(store, "capture", "html", result.source_sha256)
    assert text in content.decode() and result.warnings == ["unresolved_image"]


async def test_exports_prefer_the_installed_copy_beside_python(fake_fmd, tmp_path, monkeypatch):
    for folder, program in (("venv", fake_fmd()), ("elsewhere", fake_fmd("version"))):
        (tmp_path / folder).mkdir()
        shutil.copy(program.executable, tmp_path / folder / "fmd")
    monkeypatch.setenv("PATH", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bare" / "python"))
    with pytest.raises(ExportError, match="require the verified"):
        await rendering._renderer(RenderingSettings())
    monkeypatch.setattr(sys, "executable", str(tmp_path / "venv" / "python"))
    assert await rendering._renderer(RenderingSettings()) == str(
        (tmp_path / "venv" / "fmd").resolve()
    )


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("version", "renderer_version"),
        ("failure", "render_failed"),
        ("invalid", "invalid_render"),
        ("overflow", "render_limit"),
    ],
)
async def test_renderer_failure_never_publishes_partial_documents(
    stored_job, fake_fmd, monkeypatch, mode, code
):
    store, paths = stored_job
    if mode == "overflow":
        monkeypatch.setattr(rendering, "MAX_OUTPUT_BYTES", 1024)
    with pytest.raises(ExportError) as raised:
        await export_job(store, "capture", ExportRequest(), fake_fmd(mode))
    assert raised.value.code == code
    assert "source-secret" not in str(raised.value)
    assert not (paths.root / "exports").exists()


async def test_missing_renderer_source_changes_and_tampering_are_explicit(stored_job, fake_fmd):
    store, paths = stored_job
    with pytest.raises(ExportError, match="Install fmd"):
        await export_job(store, "capture", ExportRequest(), RenderingSettings("missing-fmd"))
    with pytest.raises(ExportError) as changed:
        await export_job(store, "capture", ExportRequest(markdown_sha256="0" * 64), fake_fmd())
    assert changed.value.code == "source_changed"
    result = await export_job(store, "capture", ExportRequest(), fake_fmd())
    output = paths.root / result.artifact_path
    output.write_bytes(b"tampered")
    with pytest.raises(ExportError) as damaged:
        read_export(store, "capture", "html", result.source_sha256)
    assert damaged.value.code == "export_invalid"
    paths.markdown_path.write_text("changed revision", encoding="utf-8")
    with pytest.raises(ExportError) as stale:
        read_export(store, "capture", "html", result.source_sha256)
    assert stale.value.code == "source_changed"


async def test_unfinished_missing_and_oversized_captures_fail_before_render(
    stored_job, fake_fmd, monkeypatch
):
    store, paths = stored_job
    with pytest.raises(ExportError) as missing:
        await export_job(store, "absent", ExportRequest(), fake_fmd())
    assert missing.value.status == 404
    # DONE is final, so an unfinished capture has to be one of its own.
    store.allocate_run(
        job_id="running", url="https://example.com/running", started_at=datetime.now(timezone.utc)
    )
    store.update_status(job_id="running", status="OCR")
    with pytest.raises(ExportError) as running:
        await export_job(store, "running", ExportRequest(), fake_fmd())
    assert running.value.code == "capture_not_complete"
    monkeypatch.setattr(rendering, "MAX_INPUT_BYTES", 8)
    with pytest.raises(ExportError) as oversized:
        await export_job(store, "capture", ExportRequest(), fake_fmd())
    assert oversized.value.status == 413
    assert not (paths.root / "exports").exists()


async def test_export_directory_symlink_cannot_escape_capture(stored_job, fake_fmd, tmp_path):
    store, paths = stored_job
    outside = tmp_path / "outside"
    outside.mkdir()
    (paths.root / "exports").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ExportError) as raised:
        await export_job(store, "capture", ExportRequest(), fake_fmd())
    assert raised.value.code == "export_path_invalid"
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_renderer_cancellation_and_deadline_reap_process(
    stored_job, fake_fmd, tmp_path, stop
):
    store, paths = stored_job
    marker = tmp_path / "pid"
    settings = fake_fmd("hang", marker)
    if stop == "timeout":
        settings = replace(settings, timeout_seconds=1)
    task = asyncio.create_task(export_job(store, "capture", ExportRequest(), settings))
    async with asyncio.timeout(5):
        while not marker.exists():
            if task.done():
                await task
            await asyncio.sleep(0.01)
    pid = int(marker.read_text())
    if stop == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    else:
        with pytest.raises(ExportError) as raised:
            await asyncio.wait_for(task, 5)
        assert raised.value.code == "render_timeout"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not (paths.root / "exports").exists()
    # A stopped request must relinquish its bounded admission slot.
    assert (await export_job(store, "capture", ExportRequest(), fake_fmd())).size_bytes > 0


def test_api_export_owner_isolation_preview_and_download(stored_job, fake_fmd, monkeypatch):
    from app import main
    from app.auth import AUTH_CONTEXT, authenticate, claim_resource, create_api_key, current_owner
    from app.store import RunRecord

    store, _ = stored_job
    settings = replace(main.settings, REQUIRE_API_KEY=True, rendering=fake_fmd())
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", settings)
    with store.session() as session:
        alice, _ = create_api_key(session, "Alice", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "Bob", owner="bob", rate_limit=1000)
    token = AUTH_CONTEXT.set(authenticate(alice, store, settings))
    try:
        with store.session() as session:
            record = session.get(RunRecord, "capture")
            record.owner_key = current_owner()
            session.add(record)
            session.commit()
        claim_resource(store, "job:capture")
    finally:
        AUTH_CONTEXT.reset(token)
    client = TestClient(main.app)
    assert client.post("/jobs/capture/exports", json={}).status_code == 401
    bob_headers = {settings.API_KEY_HEADER: bob}
    assert client.post("/jobs/capture/exports", json={}, headers=bob_headers).status_code == 404
    headers = {settings.API_KEY_HEADER: alice}
    response = client.post("/jobs/capture/exports", json={"format": "html"}, headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    preview = client.get(result["preview_url"], headers=headers)
    assert preview.status_code == 200
    assert preview.headers["content-type"].startswith("text/html")
    assert "sandbox;" in preview.headers["content-security-policy"]
    assert "script-src 'none'" in preview.headers["content-security-policy"]
    assert "font-src data:" in preview.headers["content-security-policy"]
    assert preview.headers["x-mdwb-source-sha256"] == result["source_sha256"]
    downloaded = client.get(result["artifact_url"], headers=headers)
    assert downloaded.content == preview.content
    assert "attachment" in downloaded.headers["content-disposition"]
    for path in (result["preview_url"], result["artifact_url"], result["receipt_url"]):
        assert client.get(path, headers=bob_headers).status_code == 404
    assert (
        client.post("/jobs/capture/exports", json={"format": "epub"}, headers=headers).status_code
        == 422
    )


@pytest.mark.parametrize("corrupt", [False, True, "revision"])
def test_cli_download_checks_receipt_and_preserves_existing_file(
    stored_job, fake_fmd, monkeypatch, tmp_path, corrupt
):
    from scripts import mdwb_cli

    store, _ = stored_job
    result = asyncio.run(export_job(store, "capture", ExportRequest(format="pdf"), fake_fmd()))
    content, _ = read_export(store, "capture", "pdf", result.source_sha256)
    target = tmp_path / "saved.pdf"
    target.write_bytes(b"existing document")

    def serve(request):
        if request.method == "POST":
            assert request.url.path == "/jobs/capture/exports"
            assert json.loads(request.content)["format"] == "pdf"
            return httpx.Response(200, json=result.model_dump())
        assert request.url.path == "/jobs/capture/exports/pdf"
        assert request.url.params["markdown_sha256"] == result.source_sha256
        return httpx.Response(200, content=b"wrong content" if corrupt else content)

    monkeypatch.setattr(
        mdwb_cli,
        "_client",
        lambda settings, **kwargs: httpx.Client(
            base_url="http://test", transport=httpx.MockTransport(serve)
        ),
    )
    invocation = CliRunner().invoke(
        mdwb_cli.cli,
        [
            "export",
            "capture",
            "--format",
            "pdf",
            "--out",
            str(target),
            "--json",
        ]
        + (["--markdown-sha256", "0" * 64] if corrupt == "revision" else []),
    )
    assert invocation.exit_code == (1 if corrupt else 0), invocation.output
    assert target.read_bytes() == (b"existing document" if corrupt else content)
    if not corrupt:
        assert json.loads(invocation.stdout)["sha256"] == result.sha256


@pytest.mark.parametrize("lane", ["render", "download"])
async def test_cancelled_disk_reads_keep_capacity_until_drained(
    stored_job, fake_fmd, monkeypatch, lane
):
    store, _ = stored_job
    settings = fake_fmd()
    if lane == "download":
        await export_job(store, "capture", ExportRequest(), settings)
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(
        rendering, "_EXPORT_SLOTS" if lane == "render" else "_DOWNLOAD_SLOTS", slots
    )
    operation = "_source" if lane == "render" else "read_export"
    original = getattr(rendering, operation)
    entered, release = threading.Event(), threading.Event()

    def blocked(*args):
        entered.set()
        assert release.wait(5), "test must release the admitted read"
        return original(*args)

    monkeypatch.setattr(rendering, operation, blocked)

    async def request():
        if lane == "render":
            return await export_job(store, "capture", ExportRequest(), settings)
        return await rendering.download_export(store, "capture", "html", None)

    task = asyncio.create_task(request())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(ExportError) as busy:
            await request()
        assert busy.value.status == 429
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    assert slots.acquire(blocking=False)
    slots.release()


async def test_download_capacity_survives_blocked_send_and_disconnect(
    stored_job, fake_fmd, monkeypatch
):
    from app.main import ExportDocumentResponse

    store, paths = stored_job
    paths.markdown_path.write_text(
        "# Large export\n\n" + "verified content " * 10000, encoding="utf-8"
    )
    await export_job(store, "capture", ExportRequest(), fake_fmd())
    monkeypatch.setattr(rendering, "_DOWNLOAD_SLOTS", threading.BoundedSemaphore(4))
    leases = [await rendering.download_export(store, "capture", "html", None) for _ in range(4)]
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def receive():
        await blocked.wait()
        return {"type": "http.disconnect"}

    async def slow_send(message):
        entered.set()
        await blocked.wait()

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    response = ExportDocumentResponse(leases[0], media_type="text/html", headers={})
    sending = asyncio.create_task(response(scope, receive, slow_send))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(ExportError) as busy:
            await rendering.download_export(store, "capture", "html", None)
        assert busy.value.status == 429
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
        assert leases[0].released and leases[0].content == b""
        replacement = await rendering.download_export(store, "capture", "html", None)
        leases.append(replacement)
        chunks = []

        async def send(message):
            if message["type"] == "http.response.body":
                chunks.append(message["body"])

        response = ExportDocumentResponse(replacement, media_type="text/html", headers={})
        await response(scope, receive, send)
        assert max(map(len, chunks)) == 64 * 1024
        assert hashlib.sha256(b"".join(chunks)).hexdigest() == replacement.receipt.sha256
        assert replacement.released and replacement.content == b""
    finally:
        blocked.set()
        if not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        for lease in leases:
            lease.release()


async def test_pipe_failure_drains_siblings_and_reaps_child(monkeypatch):
    stopped = asyncio.Event()
    completed = set()

    class Input:
        def write(self, payload):
            pass

        async def drain(self):
            await asyncio.sleep(0)

        def close(self):
            completed.add("stdin")

    class Output:
        async def read(self, size):
            raise OSError("injected pipe failure")

    class Diagnostics:
        async def read(self, size):
            await stopped.wait()
            await asyncio.sleep(0)
            completed.add("stderr")
            return b""

    async def reap():
        await stopped.wait()
        await asyncio.sleep(0)
        completed.add("reaped")
        return -9

    process = SimpleNamespace(stdin=Input(), stdout=Output(), stderr=Diagnostics(), wait=reap)

    async def spawn(*args, **kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(rendering, "_kill", lambda process: stopped.set())
    with pytest.raises(OSError, match="injected pipe"):
        await rendering._command("unused", [], b"source", 1024)
    assert completed == {"stdin", "stderr", "reaped"}


async def test_concurrent_publishers_reuse_one_complete_document_receipt(stored_job):
    store, _ = stored_job
    source = rendering._source(store, "capture", None)
    documents = [
        b"<!doctype html><head></head><p>first</p>",
        b"<!doctype html><head></head><p>second</p>",
    ]
    receipts = [
        rendering.ExportReceipt(
            format="html",
            source_sha256=source.sha256,
            source_bytes=len(source.markdown),
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
        )
        for content in documents
    ]
    results = await asyncio.gather(
        *[
            asyncio.to_thread(rendering._publish, store, "capture", source, content, receipt)
            for content, receipt in zip(documents, receipts, strict=True)
        ]
    )
    assert sorted(reused for _, reused in results) == [False, True]
    assert results[0][0].sha256 == results[1][0].sha256
    content, receipt = read_export(store, "capture", "html", source.sha256)
    assert receipt.sha256 == hashlib.sha256(content).hexdigest() == results[0][0].sha256


@pytest.fixture
async def real_fmd():
    settings = RenderingSettings(config("MDWB_TEST_FMD_BINARY", default="fmd"), 30)
    try:
        await rendering._renderer(settings)
    except ExportError as exc:
        if exc.code != "renderer_unavailable":
            raise
        pytest.skip(str(exc))
    return settings


async def test_real_fmd_prints_pages_with_every_right_to_left_letter(stored_job, real_fmd):
    store, paths = stored_job
    letters = [
        char
        for char in map(chr, range(0x110000))
        if unicodedata.bidirectional(char)
        in {
            "R",
            "AL",
            "AN",
            "LRE",
            "RLE",
            "LRO",
            "RLO",
            "PDF",
            "LRI",
            "RLI",
            "FSI",
            "PDI",
        }
        or "\u0590" <= char <= "\u08ff"
    ]
    assert len(letters) > 2000
    paths.markdown_path.write_text(
        "# Languages\n\n"
        + "\n".join(f"- [{char}](https://example.com/) — link" for char in letters)
        + "\n\n| עברית |\n| --- |\n| فارسی |\n\n```\nاردو\n```\n",
        encoding="utf-8",
    )
    result = await export_job(store, "capture", ExportRequest(format="pdf"), real_fmd)
    assert "right_to_left_text" in result.warnings


async def test_real_fmd_does_not_fetch_images_or_read_local_includes(
    stored_job, real_fmd, tmp_path
):
    store, paths = stored_job
    connections = []

    async def received(reader, writer):
        connections.append(True)
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(received, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        paths.markdown_path.write_text(
            f"# Offline\n\n![remote](http://127.0.0.1:{port}/secret-image)", encoding="utf-8"
        )
        result = await export_job(store, "capture", ExportRequest(format="pdf"), real_fmd)
        assert "unresolved_image" in result.warnings
        assert connections == []
    finally:
        server.close()
        await server.wait_closed()
    secret = tmp_path / "private-source.md"
    secret.write_text("private-contents-must-never-be-rendered", encoding="utf-8")
    paths.markdown_path.write_text("{{#include " + str(secret) + "}}", encoding="utf-8")
    with pytest.raises(ExportError) as included:
        await export_job(store, "capture", ExportRequest(), real_fmd)
    assert included.value.code == "render_failed"


async def test_real_fmd_html_pdf_content_and_determinism(stored_job, real_fmd, tmp_path):
    store, paths = stored_job
    markdown = (
        "# Native export\n\nRevenue grew 12%.\n\n"
        "| Period | Revenue |\n| --- | --- |\n| Q4 | 42000 |\n\n"
        "```python\nprint('hello')\n```\n\n"
        "<script>window.parent.compromised = true</script>\n\n"
        "[unsafe](javascript:alert(1))\n\n"
        "[local-file](file:///etc/passwd)\n\n[safe](https://example.com)\n\n"
        "![tracking](http://127.0.0.1:9/private-image)\n\n![local](/etc/passwd)\n"
    )
    paths.markdown_path.write_text(markdown, encoding="utf-8")
    second = store.allocate_run(
        job_id="second", url="https://example.com/second", started_at=datetime.now(timezone.utc)
    )
    second.markdown_path.write_text(markdown, encoding="utf-8")
    store.update_status(job_id="second", status="DONE")
    for format in ("html", "pdf"):
        first = await export_job(store, "capture", ExportRequest(format=format), real_fmd)
        repeat = await export_job(store, "second", ExportRequest(format=format), real_fmd)
        content, _ = read_export(store, "capture", format, first.source_sha256)
        assert first.sha256 == repeat.sha256
        assert not first.reused and not repeat.reused
        if format == "html":
            from bs4 import BeautifulSoup

            document = BeautifulSoup(content, "html.parser")
            assert document.find("h1").get_text() == "Native export"
            assert document.find("table") and document.find("code")
            assert not document.find("script")
            assert not document.select('[href^="javascript:"], [onerror], [onload]')
            policy = document.find("meta", attrs={"http-equiv": "Content-Security-Policy"})[
                "content"
            ]
            assert "img-src data:" in policy and "script-src 'none'" in policy
        else:
            assert content.startswith(b"%PDF-")
            assert b"/URI (https://example.com)" in content
            assert b"/uri (javascript:" not in content.lower()
            assert b"/uri (file:" not in content.lower()
            if shutil.which("pdftotext"):
                pdf_path = tmp_path / "actual.pdf"
                pdf_path.write_bytes(content)
                extracted = subprocess.run(
                    ["pdftotext", str(pdf_path), "-"], check=True, capture_output=True, text=True
                ).stdout
                assert "Native export" in extracted and "Revenue grew 12%." in extracted
                assert "42000" in extracted and "print('hello')" in extracted
            assert "unresolved_image" in first.warnings
