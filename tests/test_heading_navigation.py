"""Drill down from a persisted TOC without guessing a heading, revision, or link."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import hashlib

from fastapi.testclient import TestClient
import pytest

from app import main
from app.auth import claim_resource, create_api_key, queued_owner
from app.jobs import _parse_markdown_sections
from app.store import StorageConfig, Store
from tests.test_agent_surfaces import _publish_source_fixture


ARTICLE = """🎵 [Preamble](https://example.org/outside)
<!-- source: tile_0003, y=0 -->
  # **Plans** ###
[Manual][docs] and [tips](tips) or [tips again](tips)
![image](image.jpg) [here](#plans) [mail](mailto:test@example.org)
[unsafe](https://user:pass@example.org/admin)

~~~markdown
# Plans
[example](https://example.org/code)
~~~

## Child
Child [other](/other)

<!-- source: tile_0007, y=210 -->
PLANS
=====
More [sections][docs] and [details](#/-/details).

[docs]: ../docs

## Links Appendix
<!-- links-appendix: generated -->
- [Generated link](https://example.com/generated)
""".replace("\n", "\r\n")
REVISION = hashlib.sha256(ARTICLE.encode()).hexdigest()
HEADING = "/jobs/guide/headings/Plans"


@pytest.fixture
def guide(tmp_path, monkeypatch):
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
        bob, _ = create_api_key(session, "other", owner="bob", rate_limit=1000)
    with queued_owner("owner:alice"):
        claim_resource(store, "job:guide")
        store.allocate_run(
            job_id="guide",
            url="https://example.org/start",
            started_at=datetime.now(timezone.utc),
        )
        store.write_manifest(
            job_id="guide",
            manifest={
                "url": "https://example.org/start",
                "navigation": {"document_url": "https://docs.example.org/a/b"},
            },
        )
        store.write_markdown(job_id="guide", content=ARTICLE)
        store.write_links(job_id="guide", links=[{"href": "https://example.org/unplaced"}])
        store.update_status(job_id="guide", status="DONE")
        _publish_source_fixture(store, "guide")
    client = TestClient(main.app, headers={"X-API-Key": alice})
    try:
        yield store, client, bob
    finally:
        client.close()
        asyncio.run(store.aclose())


def test_heading_lookup_uses_the_same_locations_as_the_toc_and_only_direct_links(guide):
    _, client, _ = guide
    index = client.get("/jobs/guide/sections").json()
    toc = client.get("/jobs/guide/toc").json()
    result = client.get("/jobs/guide/result.json").json()
    assert (
        index["markdown_sha256"] == toc["markdown_sha256"] == result["markdown_sha256"] == REVISION
    )
    assert toc["sections"] == index["sections"]
    batch = client.post("/jobs/guide/queries", json={"queries": ["headings", "toc"]}).json()[
        "results"
    ]
    assert batch["sections"] == batch["toc"]["sections"] == index["sections"]
    assert batch["markdown_sha256"] == batch["toc"]["markdown_sha256"] == REVISION
    assert toc["outbound_links"] == ["https://example.org/unplaced"]
    first, child, second = index["sections"]
    assert [s["anchor"] for s in index["sections"]] == ["plans", "child", "plans-2"]
    assert first["occurrence"] == 0 and second["occurrence"] == 1
    assert first["tile_indices"] == [3] and second["tile_indices"] == [7]
    assert first["start_char"] == ARTICLE.index("  #")
    assert first["end_char"] == child["start_char"] == ARTICLE.index("## Child")
    assert ARTICLE[second["start_char"] : second["body_start_char"]] == "PLANS\r\n=====\r\n"
    assert second["end_char"] == ARTICLE.index("## Links Appendix")
    default = client.get(HEADING).json()
    assert default["subsections"] == [child] and default["match_count"] == 2
    assert default["outbound_links"] == [
        "https://docs.example.org/docs",
        "https://docs.example.org/a/tips",
    ]
    assert "Child" not in default["body"] and "~~~markdown" in default["body"]
    assert result["sections"][0]["outbound_links"] == default["outbound_links"]
    selected = client.get(
        HEADING,
        params={
            "occurrence": second["occurrence"],
            "markdown_sha256": REVISION.upper(),
        },
    ).json()
    assert {key: selected[key] for key in second} == second
    assert selected["markdown_sha256"] == REVISION and selected["subsections"] == []
    assert selected["outbound_links"] == [
        "https://docs.example.org/docs",
        "https://docs.example.org/a/b#/-/details",
    ]
    assert selected["body"].startswith("More ") and "generated" not in selected["body"]


def test_missing_stale_and_foreign_selections_never_silently_fall_back(guide):
    store, client, bob = guide
    assert client.get(HEADING, headers={"X-API-Key": bob}).status_code == 404
    assert client.get(HEADING, params={"occurrence": 2}).status_code == 404
    assert client.get(HEADING, params={"occurrence": -1}).status_code == 422
    assert client.get(HEADING, params={"markdown_sha256": "bad"}).status_code == 422
    store.write_markdown(job_id="guide", content="# Replaced\nNew text")
    stale = client.get(HEADING, params={"occurrence": 1, "markdown_sha256": REVISION})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_capture"
    assert client.get(HEADING).status_code == 404


def test_a_heading_is_found_without_its_number(guide):
    store, client, _ = guide
    titles = [
        "3 Results",
        "Conclusion",
        "5.2. RESULTS",
        "7 Conclusion",
        "§ 107. Fair use",
        "Appendix A: Setup",
        "Part IV – Duties",
        "B.1 Data",
        "Results of 2024",
        "1999",
    ]
    store.write_markdown(
        job_id="guide", content="\n\n".join(f"# {title}\n\nAbout {title}." for title in titles)
    )

    def read(text, occurrence=0):
        reply = client.get(f"/jobs/guide/headings/{text}", params={"occurrence": occurrence})
        if reply.status_code == 404:
            return None
        found = reply.json()
        assert found["occurrence"] == occurrence and found["heading"] in found["body"]
        return found["heading"], found["match_count"]

    assert read("results") == ("3 Results", 2) and read("Results", 1) == ("5.2. RESULTS", 2)
    assert read("Results", 2) is None
    # Another heading has exactly this text.
    assert read("Conclusion") == ("Conclusion", 1) and read("Conclusion", 1) is None
    assert read("7 conclusion") == ("7 Conclusion", 1)
    assert read("Fair use") == ("§ 107. Fair use", 1) and read("setup") == ("Appendix A: Setup", 1)
    assert read("Duties") == ("Part IV – Duties", 1) and read("Data") == ("B.1 Data", 1)
    # Neither another number nor a part of the words.
    assert read("8 Conclusion") is None and read("2024") is None and read("Fair") is None


def test_plain_text_sections_get_the_links_seen_on_the_page(guide):
    store, client, _ = guide
    store.write_markdown(
        job_id="guide",
        content=(
            "# One\n\nRead the manual\\_v2 and more.\n\n# Two\n\nRead more or\nask us. Manuals are here.\n\n"
            "# Three\n\nSold out. Sold out.\n\n## Links Appendix\n<!-- links-appendix: total=1 -->\n- [more](/x)\n"
        ),
    )

    def box(text, href, y, x=0, resolved=None):
        return {
            "tag": "a",
            "source": "a",
            "text": text,
            "href": href,
            "css_box": {"x": x, "y": y, "width": 9, "height": 9},
            "resolved_href": resolved or f"https://docs.example.org{href}",
        }

    store.write_dom_overlay(
        job_id="guide",
        overlay=[
            box("more", "/second", 200),
            box("more", "/first", 100, 50),
            box("manual_v2", "/manual", 100),
            box("ask us", "/ask", 220),
            box("ask us", "/ask-again", 220, 90),
            box("here", "/anywhere", 230),
            box("here", "/elsewhere", 900),  # one section, so both belong to it
            box("Sold", "/sold", 300),  # one section, too
            box("Read", "/ambiguous", 100),  # twice in the text, once on the page
            box("Manual", "/part-of-a-word", 240),
            box("•", "/sign", 100),
            box("One", "#one", 20, resolved="https://example.org/start#one"),
            box("out", "javascript:void(0)", 300, resolved="javascript:void(0)"),
        ],
    )
    links = {
        s["heading"]: s["outbound_links"]
        for s in client.get("/jobs/guide/result.json").json()["sections"]
    }
    site = "https://docs.example.org"
    assert links["One"] == [f"{site}/first", f"{site}/manual"]
    assert links["Two"] == [
        f"{site}/second",
        f"{site}/ask",
        f"{site}/ask-again",
        f"{site}/anywhere",
        f"{site}/elsewhere",
    ]
    assert links["Three"] == [f"{site}/sold"]


def test_unicode_casefold_and_collision_free_anchors_for_repeated_and_multiline_titles():
    md = "# Straße\n# STRASSE\n# Test-2\n# Test\n# Test\n\n[Next](next)\nsteps\n---"
    sections = _parse_markdown_sections(md, navigation_base="https://example.org/")
    assert [section["occurrence"] for section in sections] == [0, 1, 0, 0, 1, 0]
    assert len({section["anchor"] for section in sections}) == len(sections)
    last = sections[-1]
    assert last["heading"] == "Next steps"
    assert last["outbound_links"] == ["https://example.org/next"]
    assert last["body_start_char"] == last["end_char"] == len(md)
    assert last["body"] == ""


@pytest.mark.parametrize(
    "example",
    [
        "`multiline\n# ignored\n[literal](/fake)\n`",
        '[link](/target "title\n# ignored\n[literal](/fake)\n")',
        "<!--\n# ignored\n[literal](/fake)\n-->",
    ],
)
def test_cross_block_examples_cannot_smuggle_headings_or_links(example):
    md = "# Start\n\n" + example + "\n\n`Literal`\n=======\n<https://example.org/real>"
    first, second = _parse_markdown_sections(md, navigation_base="https://example.org/")
    assert first["heading"] == "Start" and first["outbound_links"] == []
    assert second["heading"] == "Literal" and second["outbound_links"] == [
        "https://example.org/real"
    ]
