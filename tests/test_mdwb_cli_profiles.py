"""Saved login commands expose receipts and revisions, never imported secrets."""

import json

import httpx
import pytest
from typer.testing import CliRunner

from scripts import mdwb_cli

runner = CliRunner()
METADATA = {
    "id": "research",
    "revision": "a" * 64,
    "updated_at": "2026-01-01T00:00:00+00:00",
    "cookie_count": 1,
    "origin_count": 0,
}


@pytest.fixture
def profile_cli(monkeypatch):
    requests = []
    response = {"status": 200, "json": METADATA}

    def handler(request):
        requests.append(request)
        status = response["status"]
        assert isinstance(status, int)
        return httpx.Response(status, json=response["json"])

    client = httpx.Client(base_url="https://api.example", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(mdwb_cli, "_client", lambda *args, **kwargs: client)
    return requests, response, client


def test_profile_import_sends_state_and_returns_only_metadata(profile_cli, tmp_path):
    requests, response, client = profile_cli
    state = {"cookies": [{"value": "private-input-secret"}], "origins": []}
    source = tmp_path / "login.json"
    source.write_text(json.dumps(state))
    response["json"] = {**METADATA, "storage_state": state}
    result = runner.invoke(
        mdwb_cli.cli,
        [
            "profiles",
            "import",
            "research",
            str(source),
            "--expected-revision",
            "b" * 64,
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == METADATA
    assert "private-input-secret" not in result.output
    assert len(requests) == 1 and requests[0].method == "PUT"
    assert requests[0].url.path == "/profiles/research"
    assert json.loads(requests[0].content) == {
        "storage_state": state,
        "expected_revision": "b" * 64,
    }
    assert client.is_closed


def test_profile_list_returns_owner_metadata(profile_cli):
    requests, response, client = profile_cli
    response["json"] = {"profiles": [METADATA]}
    result = runner.invoke(mdwb_cli.cli, ["profiles", "list", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"profiles": [METADATA]}
    assert requests[0].url.path == "/profiles"
    assert client.is_closed


@pytest.mark.parametrize("bad_id", [None, 9, ["private-input-secret"]])
def test_profile_malformed_metadata_is_redacted(profile_cli, bad_id):
    _, response, client = profile_cli
    response["json"] = {**METADATA, "id": bad_id, "storage_state": "private-input-secret"}
    result = runner.invoke(mdwb_cli.cli, ["profiles", "show", "research", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "invalid_response"
    assert "private-input-secret" not in result.output
    assert client.is_closed


@pytest.mark.parametrize("status", [401, 404, 409, 413, 422, 503])
def test_profile_http_errors_have_one_safe_json_result(profile_cli, status):
    _, response, client = profile_cli
    response.update(status=status, json={"detail": "private-input-secret"})
    result = runner.invoke(mdwb_cli.cli, ["profiles", "show", "research", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == f"http_{status}"
    assert "private-input-secret" not in result.output
    assert client.is_closed


@pytest.mark.parametrize(
    "encoded,code",
    [
        (b'{"value":"private-input-secret"', "invalid_input"),
        (b'"private-input-secret"', "invalid_input"),
        (b"x" * (2 * 1024 * 1024 + 1), "too_large"),
    ],
)
def test_profile_import_rejects_bad_local_files_without_requests(
    profile_cli, tmp_path, encoded, code
):
    requests, *_ = profile_cli
    source = tmp_path / "login.json"
    source.write_bytes(encoded)
    result = runner.invoke(mdwb_cli.cli, ["profiles", "import", "research", str(source), "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == code
    assert "private-input-secret" not in result.output and requests == []
