"""Browse durable capture links and resolve exact selections without fetching targets."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import socket

from fastapi.testclient import TestClient
import pytest

from app import main
from app.auth import claim_resource, create_api_key, queued_owner
from app.schemas import AgentEnvelope, LinkPage
from app.store import StorageConfig, Store


REQUESTED = "https://example.org/old/landing"
DOCUMENT = "https://docs.example.org/guide/start?lang=en"
ENDPOINT = "/jobs/article/navigation"


@pytest.fixture
def navigation(tmp_path, monkeypatch):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    monkeypatch.setattr(main, "store", store)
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
        bob, _ = create_api_key(session, "other", owner="bob", rate_limit=1000)
    client = TestClient(main.app)
    try:
        yield store, client, alice, bob
    finally:
        client.close()
        asyncio.run(store.aclose())


def _capture(store, links, *, job_id="article", done=True, manifest=None):
    with queued_owner("owner:alice"):
        claim_resource(store, f"job:{job_id}")
        paths = store.allocate_run(
            job_id=job_id,
            url=REQUESTED,
            started_at=datetime.now(timezone.utc),
        )
        store.write_links(job_id=job_id, links=links)
        store.write_manifest(
            job_id=job_id,
            manifest=manifest
            or {
                "url": REQUESTED,
                "navigation": {"document_url": DOCUMENT},
            },
        )
        if done:
            store.update_status(job_id=job_id, status="DONE")
    return paths


def _page(client, **params):
    response = client.get(ENDPOINT, params=params)
    assert response.status_code == 200, response.text
    return LinkPage.model_validate(response.json())


def test_completed_owned_links_keep_absolute_ordinals_across_filters_and_pages(
    navigation,
    monkeypatch,
):
    store, client, alice, bob = navigation
    rows = [
        {"href": f"topic/{index}", "text": f"Topic {index}", "source": "DOM"}
        for index in range(225)
    ]
    for index, source in ((2, "DOM+OCR"), (105, "hybrid"), (222, "both")):
        rows[index] = {"href": "/same-target", "text": "Straße", "source": source}
    rows[5]["text"] = "Next page"
    _capture(store, rows, done=False)
    assert client.get(ENDPOINT).status_code == 401
    assert client.get(ENDPOINT, headers={"X-API-Key": bob}).status_code == 404
    client.headers["X-API-Key"] = alice
    unfinished = client.get(ENDPOINT)
    assert (
        unfinished.status_code == 409
        and unfinished.json()["detail"]["code"] == "capture_incomplete"
    )
    store.update_status(job_id="article", status="DONE")

    def no_network(*args, **kwargs):
        pytest.fail("Link discovery must not perform DNS or admit a capture")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(main.JOB_MANAGER, "create_job", no_network)
    first = _page(client)
    assert first.url == REQUESTED and first.total == 225
    assert first.offset == 0 and first.limit == first.next_offset == 25
    assert not first.partial and first.warnings == []
    assert first.links[0].target_url == "https://docs.example.org/guide/topic/0"
    digest = first.links_sha256
    matches = _page(client, source="both", q="  STRASSE  ", limit=2)
    assert matches.total == 3 and matches.next_offset == 2
    assert [link.index for link in matches.links] == [2, 105]
    assert matches.links_sha256 == digest
    last = _page(client, source="both", q="STRASSE", limit=2, offset=2, links_sha256=digest.upper())
    assert last.next_offset is None and [link.index for link in last.links] == [222]
    by_href = _page(client, source="both", q="SAME-TARGET")
    assert by_href.links == [*matches.links, *last.links]
    assert by_href.links_sha256 == digest
    for link in by_href.links:
        selected = _page(client, offset=link.index, limit=1, links_sha256=digest)
        assert selected.links == [link]
        assert selected.links[0].target_url == "https://docs.example.org/same-target"
    assert _page(client, offset=225, links_sha256=digest).links == []
    assert _page(client, q="no such target").total == 0
    assert _page(client, source="dom").total == 222
    assert _page(client, source="ocr").links == []
    assert client.get("/jobs/article/links/page").json()["matches"][0]["text"] == "Next page"


@pytest.mark.parametrize("shape", ["list", "anchors", "links"])
def test_link_navigation_preserves_nonnavigable_positions_and_refuses_unsafe_targets(
    navigation,
    shape,
):
    store, client, alice, _ = navigation
    client.headers["X-API-Key"] = alice
    rows = [
        {"href": "../guide/new?q=1#intro", "source": "OCR"},
        {"href": "//other.example.org/help", "source": "unclassified"},
        {"href": "#/settings", "source": "DOM"},
        {"href": "#!search", "source": " both "},
        {"href": "#heading"},
        {"href": DOCUMENT + "#heading"},
        {"href": "javascript:alert(1)"},
        {"href": "mailto:hello@example.org"},
        {"href": "tel:555"},
        {"href": "https://alice:secret@example.org", "text": "https://alice:secret@example.org"},
        {"href": "//alice:secret@example.org"},
        {"href": "http://bad:99999/"},
        {"href": "https://example.org/submit", "kind": "form"},
        {"href": "data:text/html,example"},
        {"href": "https://[broken"},
        {"href": "bad\nurl"},
        {"href": ""},
        {"text": "missing link"},
    ]
    _capture(store, rows if shape == "list" else {shape: rows})
    response = client.get(ENDPOINT)
    assert response.status_code == 200 and "secret" not in response.text
    assert response.json()["next_offset"] is None
    page = LinkPage.model_validate(response.json())
    assert page.total == len(rows) and [link.index for link in page.links] == list(range(len(rows)))
    assert [link.source for link in page.links[:4]] == ["ocr", "other", "dom", "both"]
    assert [link.target_url for link in page.links[:4]] == [
        "https://docs.example.org/guide/new?q=1#intro",
        "https://other.example.org/help",
        DOCUMENT + "#/settings",
        DOCUMENT + "#!search",
    ]
    assert all(link.target_url is None for link in page.links[4:])
    assert _page(client, q="secret").total == 0


def test_link_digest_covers_other_rows_job_identity_and_redirect_base(navigation):
    store, client, alice, _ = navigation
    client.headers["X-API-Key"] = alice
    rows = [
        {"href": "/first", "source": "DOM"},
        {"href": "/other", "source": "OCR"},
    ]
    _capture(store, rows)
    original = _page(client, source="dom", limit=1)
    params = {"source": "dom", "limit": 1, "links_sha256": original.links_sha256}
    store.write_links(job_id="article", links=[rows[0], {**rows[1], "href": "/changed"}])
    stale = client.get(ENDPOINT, params=params)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_links"
    store.write_links(job_id="article", links=rows)
    store.write_manifest(
        job_id="article",
        manifest={
            "url": REQUESTED,
            "navigation": {"document_url": "https://new.example.org/"},
        },
    )
    stale = client.get(ENDPOINT, params=params)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_links"
    assert _page(client).links[0].target_url == "https://new.example.org/first"
    _capture(store, rows, job_id="other")
    wrong_job = client.get("/jobs/other/navigation", params=params)
    assert wrong_job.status_code == 409 and wrong_job.json()["detail"]["code"] == "stale_links"


def test_link_pages_validate_limits_pins_partial_captures_and_bad_artifacts(navigation):
    store, client, alice, _ = navigation
    client.headers["X-API-Key"] = alice
    paths = _capture(
        store,
        [],
        manifest={
            "sweep_stats": {"truncated_by_max_steps": True},
            "validation_failures": ["missing tile"],
        },
    )
    page = _page(client)
    assert page.total == 0 and page.links == [] and page.next_offset is None
    assert page.partial and len(page.warnings) == 2
    for params in (
        {"offset": -1},
        {"limit": 0},
        {"limit": 101},
        {"q": "  "},
        {"q": "x" * 513},
        {"source": "invalid"},
        {"links_sha256": "invalid"},
        {"offset": 1},
    ):
        assert client.get(ENDPOINT, params=params).status_code == 422
    paths.links_path.write_text('{"anchors":[null]}', encoding="utf-8")
    invalid = client.get(ENDPOINT)
    assert invalid.status_code == 422 and invalid.json()["detail"]["code"] == "invalid_links"
    assert str(paths.root) not in invalid.text
    discovery = client.get("/schema").json()
    assert "GET /jobs/{id}/navigation" in discovery["endpoints"]["artifacts"]
    verbs = AgentEnvelope.model_json_schema()["properties"]["verb"]["enum"]
    for verb in ("links", "follow"):
        assert verb in verbs and any(
            key.startswith(f"mdwb agent {verb} ") for key in discovery["cli"]
        )
