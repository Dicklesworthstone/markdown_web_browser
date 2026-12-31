"""Follow saved revision comparisons through pagination, read and tile verification."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app import main
from app.auth import claim_resource, create_api_key, queued_owner
from app.stitch import stitch_markdown
from app.store import StorageConfig, Store
from app.tiler import TileSlice


PATH = "/jobs/a/diff"
REQUEST = {
    "other_job_id": "b",
    "include_links": False,
    "changes_only": True,
    "max_chars_per_section": 24,
}
PIN_NAMES = ("a_markdown_sha256", "b_markdown_sha256")


@pytest.fixture
def captures(tmp_path, monkeypatch):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main.JOB_MANAGER, "store", store)
    monkeypatch.setattr(main.JOB_MANAGER, "_snapshots", {})
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            REQUIRE_API_KEY=True,
            API_KEY_HEADER="X-API-Key",
        ),
    )
    with store.session() as session:
        alice, _ = create_api_key(session, "author", owner="alice", rate_limit=1000)
        bob, _ = create_api_key(session, "reader", owner="bob", rate_limit=1000)

    def save(job_id, text, *, owner="alice", tiled=True, **manifest):
        url = "https://example.org/pricing"
        with queued_owner(f"owner:{owner}"):
            claim_resource(store, f"job:{job_id}")
            store.allocate_run(job_id=job_id, url=url, started_at=datetime.now(timezone.utc))
        if tiled:
            png = io.BytesIO()
            Image.new("RGB", (80, 100), "white" if job_id == "a" else "blue").save(png, "PNG")
            tile = TileSlice(
                index=0,
                png_bytes=png.getvalue(),
                sha256=hashlib.sha256(png.getvalue()).hexdigest(),
                width=80,
                height=100,
                scale=1,
                viewport_y_offset=0,
                source_y_offset=0,
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
            )
            store.write_tiles(job_id=job_id, tiles=[tile])
            text = stitch_markdown([text], [tile], job_id=job_id).markdown
        text = text.replace("\n", "\r\n")
        store.write_markdown(job_id=job_id, content=text, index_sections=False)
        store.write_links(
            job_id=job_id, links={"anchors": [{"href": f"https://example.org/{job_id}"}]}
        )
        store.write_manifest(
            job_id=job_id,
            manifest={
                "url": url,
                "artifact_sha256": store.capture_file_hashes(job_id),
                **manifest,
            },
        )
        store.update_status(job_id=job_id, status="DONE")
        return text

    client = TestClient(main.app, headers={"X-API-Key": alice})
    try:
        yield store, client, save, bob
    finally:
        client.close()
        asyncio.run(store.aclose())


def test_compare_late_change_on_repeated_heading_and_cite_each_revision(captures):
    _, client, save, _ = captures
    common = "🎵 Guide\n# Fee\nBasic plan\n# Fee\n" + "long line " * 2000 + "é" * 300
    a = save("a", common + "€20 monthly\n# Gone\nOld plan")
    b = save(
        "b", common + "€70 monthly\n# New\nNew plan", sweep_stats={"truncated_by_max_steps": True}
    )
    response = client.post(PATH, json={**REQUEST, "limit": 1})
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["partial"] and first["warnings"][0].startswith("b:")
    assert first["counts"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 2}
    assert first["total"] == 3 and first["next_offset"] == 1
    (change,) = first["sections"]
    assert change["occurrence"] == 1 and change["anchor"] == "fee-2"
    for job, text, price in (("a", a, "€20"), ("b", b, "€70")):
        source = change[f"{job}_source"]
        digest = hashlib.sha256(text.encode()).hexdigest()
        assert first[f"{job}_markdown_sha256"] == digest
        quote = source["quote"]
        assert price in quote and len(quote) <= 24 and change[f"{job}_excerpt"] == quote
        start = source["start_char"]
        assert text[start : source["end_char"]] == quote
        assert source["source_line"] == 1 + text.count("\n", 0, start)
        pin = {"start_char": start, "markdown_sha256": digest}
        read = client.post(f"/jobs/{job}/read", json={**pin, "max_chars": len(quote)})
        assert read.json()["spans"] == [source]
        citation = client.post(f"/jobs/{job}/cite", json={**pin, "span": quote})
        assert citation.status_code == 200, citation.text
        assert citation.json()["tile_index"] == source["tile_index"] == 0
    pins = {key: first[key].upper() for key in PIN_NAMES}
    last = client.post(PATH, json={**REQUEST, **pins, "offset": 1, "limit": 2}).json()
    assert last["next_offset"] is None and last["counts"] == first["counts"]
    added, removed = last["sections"]
    assert added["a_source"] is None and added["b_source"]["quote"] == "New plan"
    assert removed["a_source"]["quote"] == "Old plan" and removed["b_source"] is None


def test_diff_validates_both_revisions_ownership_and_published_hashes(captures):
    store, client, save, bob = captures
    save("a", "old")
    save("b", "new")
    save("private", "secret", owner="bob")
    assert client.post(PATH, json=REQUEST, headers={"X-API-Key": bob}).status_code == 404
    assert client.post(PATH, json={**REQUEST, "other_job_id": "private"}).status_code == 404
    first = client.post(PATH, json=REQUEST).json()
    (preamble,) = first["sections"]
    assert preamble["heading"] == "" and preamble["a_source"]["quote"] == "old"
    assert first["limit"] == 25
    assert client.post(PATH, json={**REQUEST, "limit": 101}).status_code == 422
    assert client.post(PATH, json={**REQUEST, "offset": 1}).status_code == 422
    for key in PIN_NAMES:
        response = client.post(PATH, json={**REQUEST, key: "f" * 64})
        assert response.status_code == 409 and response.json()["detail"]["code"] == "stale_capture"
    links = client.post(PATH, json={"other_job_id": "b"}).json()
    assert links["links_b_only"] == ["https://example.org/b"]
    store.write_links(job_id="b", links=[])
    assert client.post(PATH, json={"other_job_id": "b"}).status_code == 409
    assert client.post(PATH, json=REQUEST).status_code == 200
    store.write_markdown(job_id="a", content="tampered", index_sections=False)
    response = client.post(
        PATH, json={**REQUEST, **{key: first[key] for key in PIN_NAMES}, "offset": 1}
    )
    assert response.status_code == 409 and response.json()["detail"]["code"] == "stale_capture"
    response = client.post(PATH, json=REQUEST)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "source_mismatch"


def test_diff_ignores_provenance_and_generated_appendix_but_keeps_code(captures):
    _, client, save, _ = captures
    code = "# Example\n```markdown\n<!-- source: example -->\n# Literal\n```\n# Last\nStable"
    save("a", code)
    save("b", code + "\n\n## Links Appendix\n<!-- links-appendix: generated -->\n- Only in B")
    result = client.post(PATH, json=REQUEST).json()
    assert result["total"] == 0 and result["sections"] == []
    assert result["counts"]["unchanged"] == 2
    save("c", code.replace("example -->", "changed -->"))
    (change,) = client.post(PATH, json={**REQUEST, "other_job_id": "c"}).json()["sections"]
    assert change["heading"] == "Example" and "changed" in change["b_source"]["quote"]


def test_diff_does_not_present_hidden_destinations_or_unknown_tiles_as_evidence(captures):
    _, client, save, _ = captures
    for job in ("a", "b"):
        save(
            job,
            f"<!-- source: tile_0009, y=0 -->\n# URL\n[label](https://example.org/{job})\n"
            f"# Visible\nRevision {job}",
            tiled=False,
        )
    result = client.post(PATH, json=REQUEST)
    assert result.status_code == 200 and "https://example.org/b" not in result.text
    hidden, visible = result.json()["sections"]
    assert (
        hidden["state"] == "changed" and hidden["a_source"] is None and hidden["b_source"] is None
    )
    assert (
        visible["a_source"]["tile_index"] is None and visible["b_source"]["quote"] == "Revision b"
    )
    no_quotes = client.post(PATH, json={**REQUEST, "max_chars_per_section": 0}).json()
    assert all(s["a_source"] is None and not s["b_excerpt"] for s in no_quotes["sections"])
