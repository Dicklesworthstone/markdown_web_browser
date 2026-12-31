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

    monkeypatch.chdir(tmp_path)
    result = runner.invoke(mdwb_cli.cli, ["jobs", "bundle", "job000"])

    assert result.exit_code == 0
    assert (tmp_path / "job000-bundle.tar.zst").read_bytes() == data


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
    assert {
        "missing": "Missing declared",
        "corrupt": "SHA256 mismatch",
        "disconnect": "interrupted",
    }[failure] in result.output
    assert target.read_bytes() == b"previous download"


def _import_receipt(data, **overrides):
    return {
        "schema": "mdwb.bundle-import.v1",
        "job_id": "restored-capture",
        "url": "https://example.org/archived",
        "state": "DONE",
        "bundle_sha256": hashlib.sha256(data).hexdigest(),
        "source_manifest_sha256": "a" * 64,
        "markdown_sha256": "b" * 64,
        "source_job_id": "original-job",
        "imported_at": "2026-12-14T12:00:00Z",
        "restored_files": 8,
        "tiles_verified": 1,
        "reused": False,
        "partial": False,
        "warnings": [],
        **overrides,
    }


def _install_import_client(monkeypatch, handler):
    clients = []
    options = []

    def factory(settings, **kwargs):
        client = httpx.Client(base_url=settings.base_url, transport=httpx.MockTransport(handler))
        clients.append(client)
        options.append(kwargs)
        return client

    monkeypatch.setattr(mdwb_cli, "_client", factory)
    monkeypatch.setattr(
        mdwb_cli,
        "_resolve_settings",
        lambda base: mdwb_cli.APISettings(
            base_url=base or "https://api.example/prefix",
            api_key=None,
            warning_log_path=Path("warnings"),
        ),
    )
    monkeypatch.setattr(mdwb_cli.time, "sleep", lambda _: None)
    return clients, options


@pytest.mark.parametrize("group", ["jobs", "agent"])
@pytest.mark.parametrize("reused", [False, True])
def test_import_bundle_uploads_exact_bytes_and_verifies_receipt(
    monkeypatch, tmp_path, group, reused
):
    data = b"A full archive stream\n\x00\xff"
    source = tmp_path / "archive bundle.tar.zst"
    source.write_bytes(data)
    calls = []

    def serve(request):
        calls.append(request)
        assert request.url == "https://api.example/prefix/jobs/import"
        assert request.method == "POST"
        assert request.headers["Content-Type"] == "application/zstd"
        assert request.headers["Content-Length"] == str(len(data))
        assert request.content == data
        assert (
            request.headers["Idempotency-Key"]
            == "bundle-import-" + hashlib.sha256(data).hexdigest()
        )
        return httpx.Response(200 if reused else 201, json=_import_receipt(data, reused=reused))

    clients, options = _install_import_client(monkeypatch, serve)
    result = runner.invoke(
        mdwb_cli.cli, [group, "import-bundle", str(source), "--json", "--no-http2"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    receipt = payload["data"] if group == "agent" else payload
    assert receipt == {
        **_import_receipt(data, reused=reused),
        "idempotency_key": calls[0].headers["Idempotency-Key"],
    }
    assert source.read_bytes() == data and len(calls) == 1
    assert result.stderr == "" and all(client.is_closed for client in clients)
    assert options == [{"http2": False, "timeout": 120.0}]
    if group == "agent":
        assert payload["schema"] == "mdwb.agent.v1" and payload["verb"] == "import-bundle"
        assert payload["ok"] and payload["status"] == "complete"
        assert any("--markdown-sha256 " + "b" * 64 in action for action in payload["next_actions"])
        assert any("extract" in action for action in payload["next_actions"])


@pytest.mark.parametrize("group", ["jobs", "agent"])
def test_import_bundle_retries_frozen_bytes_after_lost_response(monkeypatch, tmp_path, group):
    original = b"immutable upload"
    source = tmp_path / "archive.tar.zst"
    source.write_bytes(original)
    calls = []

    def serve(request):
        calls.append(request)
        assert request.content == original
        assert request.headers["Idempotency-Key"] == "requested-recovery"
        if len(calls) == 1:
            source.write_bytes(b"a different local archive appeared")
            raise httpx.ReadError(
                "Lost receipt with https://secret:password@api.example", request=request
            )
        return httpx.Response(200, json=_import_receipt(original, reused=True))

    clients, _ = _install_import_client(monkeypatch, serve)
    result = runner.invoke(
        mdwb_cli.cli,
        [
            group,
            "import-bundle",
            str(source),
            "--idempotency-key",
            "requested-recovery",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(calls) == 2 and all(client.is_closed for client in clients)
    assert "secret" not in result.output
    data = json.loads(result.stdout)
    assert (data["data"] if group == "agent" else data)["reused"]


@pytest.mark.parametrize("group", ["jobs", "agent"])
def test_import_bundle_uncertain_receipt_retains_safe_recovery_identity(
    monkeypatch, tmp_path, group
):
    source = tmp_path / "archive with spaces.tar.zst"
    source.write_bytes(b"archive")
    calls = []

    def serve(request):
        calls.append(request)
        raise httpx.ReadError("private-token", request=request)

    clients, _ = _install_import_client(monkeypatch, serve)
    result = runner.invoke(
        mdwb_cli.cli,
        [
            group,
            "import-bundle",
            str(source),
            "--json",
            "--idempotency-key",
            "safe-key",
            "--api-base",
            "https://user:secret@api.example/prefix?token=private#hidden",
        ],
    )
    assert result.exit_code == 1 and len(calls) == 3
    data = json.loads(result.stdout)
    assert (data["data"] if group == "agent" else data)["idempotency_key"] == "safe-key"
    assert "private" not in result.output and "secret" not in result.output
    assert len(data["next_actions"]) == 1
    import shlex

    action = shlex.split(data["next_actions"][0])
    assert action[:3] == ["mdwb", group, "import-bundle"]
    assert action[action.index("--idempotency-key") + 1] == "safe-key"
    assert action[action.index("--api-base") + 1] == "https://api.example/prefix"
    assert action[-2:] == ["--", str(source)]
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("group", ["jobs", "agent"])
@pytest.mark.parametrize("status_code", [400, 401, 409, 410, 413, 429, 503])
def test_import_bundle_reports_api_refusals_without_retry(
    monkeypatch, tmp_path, group, status_code
):
    source = tmp_path / "archive.tar.zst"
    source.write_bytes(b"archive")
    calls = []

    def serve(request):
        calls.append(request)
        return httpx.Response(
            status_code,
            json={"detail": {"code": "bundle_refused", "message": "Cannot import this archive"}},
        )

    clients, _ = _install_import_client(monkeypatch, serve)
    result = runner.invoke(mdwb_cli.cli, [group, "import-bundle", str(source), "--json"])
    assert result.exit_code == 1 and len(calls) == 1
    data = json.loads(result.stdout)
    error = data["diagnostics"]["error"] if group == "agent" else data["error"]
    assert error == {
        "code": "bundle_refused",
        "message": "Cannot import this archive",
        "http_status": status_code,
    }
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize(
    "overrides",
    [
        {"bundle_sha256": "f" * 64},
        {"state": "QUEUED"},
        {"reused": True},
        {"tiles_verified": True},
        {"restored_files": -1},
        {"markdown_sha256": "missing"},
        {"partial": "false"},
        {"imported_at": "yesterday"},
        {"schema": "other"},
    ],
)
def test_import_bundle_refuses_mismatched_receipts(monkeypatch, tmp_path, overrides):
    source = tmp_path / "archive.tar.zst"
    source.write_bytes(b"archive")
    _install_import_client(
        monkeypatch, lambda _: httpx.Response(201, json=_import_receipt(b"archive", **overrides))
    )
    result = runner.invoke(mdwb_cli.cli, ["jobs", "import-bundle", str(source), "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["error"]["code"] == "invalid_response"
    assert data["next_actions"] and "job_id" not in data


@pytest.mark.parametrize("case", ["missing", "empty", "too_large", "directory", "bad_key"])
def test_import_bundle_rejects_invalid_local_inputs_before_http(monkeypatch, tmp_path, case):
    source = tmp_path / "archive.tar.zst"
    if case == "directory":
        source.mkdir()
    elif case != "missing":
        source.write_bytes(b"" if case == "empty" else b"archive")
    if case == "too_large":
        from app import bundle_replay

        monkeypatch.setattr(bundle_replay, "MAX_BUNDLE_IMPORT_BYTES", 3)
    _install_import_client(monkeypatch, lambda _: pytest.fail("Invalid input must not be uploaded"))
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "jobs",
            "import-bundle",
            str(source),
            "--json",
            *(["--idempotency-key", "key with spaces"] if case == "bad_key" else []),
        ],
    )
    assert result.exit_code == 1, result.output
    assert "error" in json.loads(result.stdout)


@pytest.mark.parametrize("group", ["jobs", "agent"])
def test_import_bundle_preserves_partial_capture_warning_and_exit(monkeypatch, tmp_path, group):
    source = tmp_path / "archive.tar.zst"
    source.write_bytes(b"archive")
    _install_import_client(
        monkeypatch,
        lambda _: httpx.Response(
            201,
            json=_import_receipt(
                b"archive",
                partial=True,
                warnings=["Original capture stopped at the page limit."],
            ),
        ),
    )
    result = runner.invoke(mdwb_cli.cli, [group, "import-bundle", str(source), "--json"])
    assert result.exit_code == 2
    data = json.loads(result.stdout)
    assert data["warnings"] == ["Original capture stopped at the page limit."]
    if group == "agent":
        assert (
            data["ok"]
            and data["status"] == "partial"
            and data["data"]["job_id"] == "restored-capture"
        )
