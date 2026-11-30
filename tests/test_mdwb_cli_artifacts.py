from __future__ import annotations

from pathlib import Path
from typing import Any

from contextlib import contextmanager
import hashlib
import io
import json
import tarfile

import httpx
import pytest
import zstandard
from typer.testing import CliRunner

from scripts import mdwb_cli

runner = CliRunner()


class StubClient:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses

    def get(self, path: str):  # noqa: ANN001
        return self.responses[path]

    def post(self, path: str, json=None):  # noqa: ANN001
        return self.responses[path]

    def close(self) -> None:  # pragma: no cover - simple stub
        return None


class StubResponse:
    def __init__(self, status_code: int, text: str = "", payload=None) -> None:
        self.status_code = status_code
        if not text and payload is not None:
            text = mdwb_cli.json.dumps(payload)
        self.text = text
        self._payload = payload
        self.content: bytes | None = None

    def json(self):  # noqa: ANN001
        if self._payload is not None:
            return self._payload
        return mdwb_cli.json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(self.text or f"HTTP {self.status_code}")


def _fake_settings():
    return mdwb_cli.APISettings(
        base_url="http://localhost", api_key=None, warning_log_path=Path("ops/warnings.jsonl")
    )


def _patch_client_ctx(monkeypatch, stub):
    @contextmanager
    def fake_ctx(settings, http2=True):  # noqa: ANN001
        yield stub

    monkeypatch.setattr(mdwb_cli, "_client_ctx", fake_ctx)


def test_jobs_manifest_writes_pretty_json(monkeypatch, tmp_path: Path):
    response = StubResponse(200, payload={"cft_version": "chrome-130"})
    stub = StubClient({"/jobs/job123/manifest.json": response})
    _patch_client_ctx(monkeypatch, stub)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())
    out_path = tmp_path / "manifest.json"

    result = runner.invoke(
        mdwb_cli.cli, ["jobs", "artifacts", "manifest", "job123", "--out", str(out_path)]
    )

    assert result.exit_code == 0
    assert out_path.read_text().strip() == mdwb_cli.json.dumps(
        {"cft_version": "chrome-130"}, indent=2
    )


def test_jobs_markdown_prints_to_stdout(monkeypatch):
    response = StubResponse(200, text="# Hello")
    stub = StubClient({"/jobs/job321/result.md": response})
    _patch_client_ctx(monkeypatch, stub)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(mdwb_cli.cli, ["jobs", "artifacts", "markdown", "job321"])

    assert result.exit_code == 0
    assert "# Hello" in result.output


def test_jobs_links_handles_not_found(monkeypatch):
    response = StubResponse(404, text="not found")
    stub = StubClient({"/jobs/missing/links.json": response})
    _patch_client_ctx(monkeypatch, stub)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(mdwb_cli.cli, ["jobs", "artifacts", "links", "missing"])

    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_jobs_replay_manifest(monkeypatch, tmp_path: Path):
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(mdwb_cli.json.dumps({"url": "https://example.com"}), encoding="utf-8")
    response = StubResponse(200, payload={"job_id": "replay-1"})
    stub = StubClient({"/replay": response})
    monkeypatch.setattr(mdwb_cli, "_client", lambda settings, **_: stub)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())

    result = runner.invoke(mdwb_cli.cli, ["jobs", "replay", "manifest", str(manifest_path)])

    assert result.exit_code == 0
    assert "Replay submitted" in result.output


def _capture_bundle(*, missing_tile=False, corrupt_tile=False):
    tile = b"fixture tile bytes"
    path = "artifact/tiles/tile_0000.png"
    files = {
        "manifest.json": b'{"tiles_total":1}',
        "out.md": b"# Fixture",
        "artifact/artifacts.json": json.dumps(
            [{"path": path, "sha256": hashlib.sha256(tile).hexdigest()}]
        ).encode(),
    }
    if not missing_tile:
        files[path] = b"changed" if corrupt_tile else tile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo("run/" + name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return zstandard.ZstdCompressor().compress(buf.getvalue())


def _bundle_client(monkeypatch, job_id, chunks):
    def serve(request):
        assert request.url.path == f"/jobs/{job_id}/artifact/bundle.tar.zst"
        return httpx.Response(200, content=chunks())

    def client(settings, **kwargs):
        return httpx.Client(base_url=settings.base_url, transport=httpx.MockTransport(serve))

    monkeypatch.setattr(mdwb_cli, "_client", client)
    monkeypatch.setattr(mdwb_cli, "_resolve_settings", lambda base: _fake_settings())


def test_jobs_bundle_writes_file(monkeypatch, tmp_path: Path):
    data = _capture_bundle()
    _bundle_client(monkeypatch, "job789", lambda: iter([data[:7], data[7:]]))
    out_path = tmp_path / "bundle.tar.zst"

    result = runner.invoke(
        mdwb_cli.cli,
        ["jobs", "artifacts", "bundle", "job789", "--out", str(out_path)],
    )

    assert result.exit_code == 0
    assert out_path.read_bytes() == data


def test_jobs_bundle_alias_defaults_output_path(monkeypatch, tmp_path: Path):
    data = _capture_bundle()
    _bundle_client(monkeypatch, "job000", lambda: iter([data]))

    with runner.isolated_filesystem(temp_dir=tmp_path):
        result = runner.invoke(mdwb_cli.cli, ["jobs", "bundle", "job000"])

        assert result.exit_code == 0
        assert Path("job000-bundle.tar.zst").read_bytes() == data


@pytest.mark.parametrize("failure", ["missing", "corrupt", "disconnect"])
def test_bundle_download_failure_preserves_existing_file(monkeypatch, tmp_path, failure):
    target = tmp_path / "saved.tar.zst"
    target.write_bytes(b"previous download")

    def chunks():
        if failure == "disconnect":
            yield b"partial"
            raise httpx.ReadError("connection interrupted")
        yield _capture_bundle(missing_tile=failure == "missing", corrupt_tile=failure == "corrupt")

    _bundle_client(monkeypatch, "job789", chunks)
    result = runner.invoke(mdwb_cli.cli, ["jobs", "bundle", "job789", "--out", str(target)])
    assert result.exit_code == 1
    assert {"missing": "Missing declared", "corrupt": "SHA256 mismatch", "disconnect": "interrupted"}[
        failure
    ] in result.output
    assert target.read_bytes() == b"previous download"
