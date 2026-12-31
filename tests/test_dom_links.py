from __future__ import annotations

import pytest

from app.dom_links import (
    LinkRecord,
    blend_dom_with_ocr,
    extract_dom_text_overlays,
    extract_headings_from_html,
    extract_links_from_dom_boxes,
    extract_links_from_markdown,
    overlays_from_dom_boxes,
    serialize_links,
)


def test_observed_links_keep_their_original_targets_and_anchor_metadata() -> None:
    first = {
        "tag": "a",
        "text": "Read more",
        "href": "article",
        "resolved_href": "https://example.com/first/article",
        "document_url": "https://example.com/feed",
        "rel": "NoFollow noopener",
        "target": "_blank",
    }
    links = extract_links_from_dom_boxes(
        [
            first,
            {**first, "resolved_href": "https://example.com/second/article"},
            first,  # Overlapping sweeps see the same anchor again.
            {"tag": "a", "text": "", "href": "/cover", "document_url": "https://example.com/feed"},
            {"tag": "a", "text": "x" * 600, "href": "/long-label"},
            {"tag": "p", "text": "https://example.com/guessed", "href": "/guessed"},
            {"tag": "a", "text": "No target"},
        ],
        base_url="https://later.example/changed-base/",
    )

    assert [link.href for link in links] == [
        "https://example.com/first/article",
        "https://example.com/second/article",
        "https://example.com/cover",
        "https://later.example/long-label",
    ]
    assert links[0].text == links[1].text == "Read more"
    assert links[0].rel == ("nofollow", "noopener")
    assert links[0].target == "_blank"
    assert links[0].domain == "example.com"
    assert links[2].text == ""  # A visible image-only anchor is still navigable.
    assert len(links[3].text) == 500


def test_observed_fragments_use_the_document_url_at_observation_time() -> None:
    links = extract_links_from_dom_boxes(
        [
            {
                "tag": "a",
                "text": "Local",
                "href": "#local",
                "document_url": "https://example.com/earlier#top",
                "resolved_href": "https://example.com/earlier#local",
            },
            {
                "tag": "a",
                "text": "Another document via base",
                "href": "#remote",
                "document_url": "https://example.com/earlier",
                "resolved_href": "https://example.com/other#remote",
            },
            {"tag": "a", "text": "Legacy fragment", "href": "#legacy"},
            {"tag": "a", "text": "Email", "href": "mailto:help@example.com"},
            {"tag": "a", "text": "Phone", "href": "tel:+15551234"},
        ],
        base_url="https://example.com/other",
    )

    assert [link.href for link in links] == [
        "#local",
        "https://example.com/other#remote",
        "#legacy",
        "mailto:help@example.com",
        "tel:+15551234",
    ]


def test_hash_routes_keep_their_observed_document_and_html_base() -> None:
    from app.dom_links import extract_links_from_dom

    document = "https://example.com/start#/home"
    links = extract_links_from_dom(
        '<base href="/manual/"><a href="#/intro">Intro</a><a href="#section">Section</a>',
        base_url=document,
    )
    assert [link.href for link in links] == ["https://example.com/manual/#/intro", "#section"]
    observed = extract_links_from_dom_boxes(
        [
            {
                "tag": "a",
                "href": "#!article",
                "document_url": document,
                "resolved_href": "https://example.com/start#!article",
            },
            {"tag": "a", "href": "#/older", "document_url": "https://example.com/old"},
        ],
        base_url="https://example.com/current",
    )
    assert [link.href for link in observed] == [
        "https://example.com/start#!article",
        "https://example.com/old#/older",
    ]


def test_incomplete_http_links_do_not_discard_valid_anchors_and_forms() -> None:
    from app.dom_links import extract_links_from_dom

    links = extract_links_from_dom(
        '<a href="/first">First</a><a href="https://">Unfinished</a>'
        '<form action="https://example.com:99999"></form>'
        '<form action="/search"></form><a href="/last">Last</a>',
        base_url="https://example.com/",
    )
    assert {item.href for item in links} == {
        "https://example.com/first",
        "https://example.com/search",
        "https://example.com/last",
    }


@pytest.mark.parametrize(
    "resolved",
    [
        None,
        "",
        "relative",
        "javascript:alert(1)",
        "data:text/plain,hello",
        "vbscript:run()",
        "https://",
        "https://[",
        "https://example.com/a\nb",
        "https://example.com/" + "a" * 16_384,
    ],
)
def test_observed_invalid_targets_cannot_fall_back_to_an_invented_link(resolved) -> None:
    assert (
        extract_links_from_dom_boxes(
            [{"tag": "a", "text": "Looks valid", "href": "/valid", "resolved_href": resolved}],
            base_url="https://example.com/",
        )
        == []
    )


@pytest.mark.parametrize("raw", ["#a\nb", "#" + "a" * 16_384])
def test_invalid_raw_fragment_cannot_replace_a_valid_resolved_target(raw: str) -> None:
    assert (
        extract_links_from_dom_boxes(
            [
                {
                    "tag": "a",
                    "href": raw,
                    "resolved_href": "https://example.com/#safe",
                    "document_url": "https://example.com/",
                }
            ]
        )
        == []
    )


def test_extract_links_from_markdown_parses_basic_links() -> None:
    markdown = (
        "Welcome to [Docs](https://example.com/docs)!\n"
        "Need help? Try [Support](https://example.com/support).\n"
    )
    records = extract_links_from_markdown(markdown)

    assert len(records) == 2
    assert records[0].href == "https://example.com/docs"
    assert records[0].source == "OCR"
    assert records[0].delta == "OCR only"
    assert records[0].domain == "example.com"
    assert records[0].kind == "markdown"


def test_blend_dom_with_ocr_marks_deltas() -> None:
    dom_links = [
        LinkRecord(
            text="Docs",
            href="https://example.com/docs",
            source="DOM",
            delta="✓",
            rel=("noopener",),
            target="_blank",
            domain="example.com",
        ),
    ]
    ocr_links = [
        LinkRecord(
            text="Docs - Updated", href="https://example.com/docs", source="OCR", delta="OCR only"
        ),
        LinkRecord(text="Extra", href="https://example.com/extra", source="OCR", delta="OCR only"),
    ]

    blended = blend_dom_with_ocr(dom_links=dom_links, ocr_links=ocr_links)

    assert any(
        link.source == "DOM+OCR" and link.delta in {"✓", "text mismatch"} for link in blended
    )
    assert any(link.source == "OCR" and link.delta == "OCR only" for link in blended)
    dom_hybrid = next(link for link in blended if link.source == "DOM+OCR")
    assert dom_hybrid.target == "_blank"
    assert dom_hybrid.rel == ("noopener",)


def test_extract_headings_from_html_returns_outline() -> None:
    html = """
    <html>
      <body>
        <h1>Intro</h1>
        <section>
          <h4> Deep Dive </h4>
          <h2>Summary &amp; Next Steps</h2>
        </section>
      </body>
    </html>
    """

    headings = extract_headings_from_html(html)

    assert [h.level for h in headings] == [1, 4, 2]
    assert headings[1].normalized == "deep dive"
    assert headings[2].normalized == "summary next steps"


def test_extract_dom_text_overlays_includes_captions() -> None:
    html = """
    <main>
      <h2> Chart Title </h2>
      <figure>
        <img src="chart.png" />
        <figcaption> Revenue Q4 </figcaption>
      </figure>
    </main>
    """

    overlays = extract_dom_text_overlays(html)

    assert any(entry.normalized == "chart title" for entry in overlays)
    assert any(entry.normalized == "revenue q4" for entry in overlays)


def test_dom_overlay_coordinates_preserve_the_recorded_space() -> None:
    boxes = [
        {
            "text": "CSS coordinates",
            "css_box": {"x": 12, "y": 650, "width": 100, "height": 40},
            "screenshot_box": {"x": 24, "y": 1300, "width": 200, "height": 80},
        },
        {
            "text": "Physical coordinates only",
            "screenshot_box": {"x": 24, "y": 1300, "width": 200, "height": 80},
        },
    ]

    css, physical = overlays_from_dom_boxes(boxes)

    assert (css.y, css.height, css.x, css.width, css.coordinate_space) == (
        650,
        40,
        12,
        100,
        "css_document",
    )
    assert (physical.y, physical.height, physical.x, physical.width, physical.coordinate_space) == (
        1300,
        80,
        24,
        200,
        "screenshot_document",
    )


def test_dom_snapshot_never_mixes_css_positions_with_physical_heights() -> None:
    overlays = extract_dom_text_overlays(
        '<h2 data-mdwb-css-y="650" data-mdwb-src-y="1300" data-mdwb-src-h="80">'
        "Incomplete CSS box</h2>"
    )

    assert len(overlays) == 1
    assert overlays[0].coordinate_space == "css_document"
    assert overlays[0].y == 650
    assert overlays[0].height is None


def test_serialize_links_includes_metadata() -> None:
    record = LinkRecord(
        text="Docs",
        href="https://example.com/docs",
        source="DOM",
        delta="✓",
        rel=("noopener", "nofollow"),
        target="_blank",
        kind="anchor",
        domain="example.com",
    )

    payload = serialize_links([record])

    assert payload[0]["rel"] == ["noopener", "nofollow"]
    assert payload[0]["target"] == "_blank"
    assert payload[0]["domain"] == "example.com"
    assert payload[0]["markdown"] == "[Docs](https://example.com/docs)"


def test_extract_links_from_dom_resolves_relative_urls_and_appends_links_appendix() -> None:
    from app.dom_links import (
        append_links_appendix,
        extract_links_from_dom,
        resolve_markdown_links,
    )

    html = """
    <html>
      <body>
        <a href="/docs/getting-started">Getting Started</a>
        <a href="pricing.html">Pricing</a>
      </body>
    </html>
    """
    dom_links = extract_links_from_dom(html, base_url="https://example.com/guide/index.html")
    assert [link.href for link in dom_links] == [
        "https://example.com/docs/getting-started",
        "https://example.com/guide/pricing.html",
    ]

    # OCR emitted placeholder [Getting Started](Getting Started) and relative [Pricing](pricing.html)
    raw_md = (
        "# Welcome\n\nRead [Getting Started](Getting-Started) or check [Pricing](pricing.html)."
    )
    resolved_md = resolve_markdown_links(
        raw_md,
        base_url="https://example.com/guide/index.html",
        dom_links=dom_links,
    )
    assert "[Getting Started](https://example.com/docs/getting-started)" in resolved_md
    assert "[Pricing](https://example.com/guide/pricing.html)" in resolved_md

    ocr_links = extract_links_from_markdown(
        resolved_md,
        base_url="https://example.com/guide/index.html",
        dom_links=dom_links,
    )
    blended = blend_dom_with_ocr(dom_links=dom_links, ocr_links=ocr_links)
    final_md = append_links_appendix(resolved_md, blended)

    assert "## Links Appendix" in final_md
    assert (
        "<!-- links-appendix: total=2, matched=2, mismatched=0, dom_only=0, ocr_only=0 -->"
        in final_md
    )
    assert (
        "- [Getting Started](https://example.com/docs/getting-started) — source: DOM+OCR (✓)"
        in final_md
    )


def test_capture_only_rewrites_actual_link_destinations_and_preserves_bytes() -> None:
    from app.dom_links import resolve_and_extract_markdown_links

    document = "\r\n".join(
        [
            "See [**Report**](<annual (final).pdf> 'source title') and [units](data_(v2).csv).",
            "",
            "``[`code`](inert.csv)`` and \\[escaped](ignored.csv).",
            "",
            "    [indented](no.md)",
            "",
            "> ~~~~md",
            "> [fenced](none.md)",
            "> ~~~",
            "> [still fenced](none-2.md)",
            "> ~~~~",
            "",
            "<!-- [comment](ghost.md) -->",
            "",
            "<div>",
            "[HTML block](hidden.md)",
            "</div>",
            "",
            "![image](cover.png)",
            "",
        ]
    )
    expected = document.replace(
        "<annual (final).pdf>", "<https://site.example/annual%20(final).pdf>"
    ).replace(
        "(data_(v2).csv)",
        r"(https://site.example/data_\(v2\).csv)",
    )
    resolved, records = resolve_and_extract_markdown_links(
        document, base_url="https://site.example/"
    )
    assert resolved == expected
    assert [(record.text, record.href) for record in records] == [
        ("Report", "https://site.example/annual%20(final).pdf"),
        ("units", "https://site.example/data_(v2).csv"),
    ]


def test_same_label_anchors_resolve_by_observed_href_and_refuse_ambiguous_placeholders() -> None:
    from app.dom_links import extract_links_from_dom, resolve_and_extract_markdown_links

    base = "https://site.example/manual/"
    dom = extract_links_from_dom(
        '<base href="/catalog/"><a href="apple">Read more</a><a href="pear">Read more</a>',
        base_url=base,
    )
    source = "[Read more](pear), [Read more](apple), [Read more](./plum), [Read more](Read-more)"
    markdown, records = resolve_and_extract_markdown_links(source, dom_links=dom, base_url=base)
    assert [record.href for record in records] == [
        "https://site.example/catalog/pear",
        "https://site.example/catalog/apple",
        "https://site.example/manual/plum",
    ]
    assert markdown.endswith("[Read more](Read-more)")
    assert "catalog/apple" in markdown and markdown.index("catalog/pear") < markdown.index(
        "catalog/apple"
    )


def test_observed_href_preserves_spaces_and_query_delimiters() -> None:
    from app.dom_links import resolve_and_extract_markdown_links

    href = "annual report?kind=A&fee=$5"
    target = "https://site.example/catalog/annual%20report?kind=A&fee=$5"
    observed = extract_links_from_dom_boxes(
        [
            {
                "tag": "a",
                "text": "Download",
                "href": href,
                "resolved_href": target,
            }
        ]
    )
    markdown, records = resolve_and_extract_markdown_links(
        f'[Download](<{href}> "CSV")',
        dom_links=observed,
        base_url="https://site.example/manual/",
    )
    assert markdown == f'[Download](<{target}> "CSV")'
    assert [record.href for record in records] == [target]


def test_literal_appendix_does_not_suppress_real_appendix_or_reharvest_it() -> None:
    from app.dom_links import append_links_appendix

    article = "~~~md\n## Links Appendix\n<!-- links-appendix: example -->\n~~~\n\n[Article](https://site.example/)"
    records = extract_links_from_markdown(article)
    saved = append_links_appendix(article, records)
    assert saved.startswith(article + "\n\n## Links Appendix\n")
    assert append_links_appendix(saved, records) == saved
    assert [record.href for record in extract_links_from_markdown(saved)] == [
        "https://site.example/"
    ]


def test_crawl_only_follows_links_rendered_inside_one_markdown_block() -> None:
    from app.dom_links import resolve_and_extract_markdown_links

    source = (
        "[broken\n\nlabel](false-paragraph)\n\n"
        "[broken\n# heading](false-heading)\n\n"
        "- [broken\n- item](false-list)\n\n"
        "an unmatched backtick `\n\n# [Real](heading) `\n\n"
        "> [valid\n> quote](quoted)\n\n"
        "- [valid\n  item](listed)\n\n"
        "[soft\nwrap](wrapped)\n---\n"
    )
    resolved, records = resolve_and_extract_markdown_links(source, base_url="https://example.org/")
    expected = source
    targets = [
        ("Real", "heading"),
        ("valid quote", "quoted"),
        ("valid item", "listed"),
        ("soft wrap", "wrapped"),
    ]
    for _, href in targets:
        expected = expected.replace(f"({href})", f"(https://example.org/{href})")
    assert resolved == expected
    assert [(record.text, record.href) for record in records] == [
        (label, f"https://example.org/{href}") for label, href in targets
    ]


def test_used_reference_definitions_rewrite_once_and_keep_source_order_and_titles() -> None:
    from app.dom_links import resolve_and_extract_markdown_links

    source = "\r\n".join(
        [
            "[before]: ../first",
            "",
            "[**First**][BEFORE], [Named][], [Named], and [second use][named].",
            "An [ordinary](inline) link and [Nested][inside] follow.",
            "",
            '> [inside]: files/v2_(final).pdf "keep me"',
            "",
            '[named]: <annual report.pdf> "original title"',
            "",
            "[named]: ignored-duplicate",
            "[unused]: unused",
            "[image]: only-image.png",
            "",
            "![image][] and `[literal][unused]` and [undefined].",
            "",
            "## Links Appendix",
            "<!-- links-appendix: total=1 -->",
            "- [generated][unused]",
            "",
        ]
    )
    base = "https://site.example/docs/"
    expected = source
    for raw, resolved in [
        (": ../first", ": https://site.example/first"),
        ("<annual report.pdf>", "<https://site.example/docs/annual%20report.pdf>"),
        ("(inline)", "(https://site.example/docs/inline)"),
        (": files/v2_(final).pdf", r": https://site.example/docs/files/v2_\(final\).pdf"),
    ]:
        expected = expected.replace(raw, resolved)
    markdown, records = resolve_and_extract_markdown_links(source, base_url=base)
    assert markdown == expected
    assert [(link.text, link.href) for link in records] == [
        ("First", "https://site.example/first"),
        ("Named", "https://site.example/docs/annual%20report.pdf"),
        ("Named", "https://site.example/docs/annual%20report.pdf"),
        ("second use", "https://site.example/docs/annual%20report.pdf"),
        ("ordinary", "https://site.example/docs/inline"),
        ("Nested", "https://site.example/docs/files/v2_(final).pdf"),
    ]


def test_reference_only_article_respects_shared_definition_and_observed_base() -> None:
    from app.dom_links import resolve_and_extract_markdown_links

    dom = extract_links_from_dom_boxes(
        [
            {
                "tag": "a",
                "text": "News",
                "href": "article",
                "resolved_href": "https://site.example/new/article",
            }
        ]
    )
    source = "[News][ref] and [Morning news][ref].\n\n[ref]: article"
    markdown, records = resolve_and_extract_markdown_links(
        source, base_url="https://site.example/old/", dom_links=dom
    )
    assert markdown == source.replace(": article", ": https://site.example/new/article")
    assert [(link.text, link.href) for link in records] == [
        ("News", "https://site.example/new/article"),
        ("Morning news", "https://site.example/new/article"),
    ]


def test_explicit_autolinks_only_contribute_rendered_article_anchors() -> None:
    from app.dom_links import resolve_and_extract_markdown_links

    source = (
        "Visit <https://example.org/search?q=A&B> and contact <ops+faq@example.org>.\n\n"
        "A code example `<https://code.example/>` and an unsupported <ftp://files.example/>.\n\n"
        "![alt <https://alt.example/>](image.png) and "
        "[quoted <https://nested.example/>](https://actual.example/).\n\n"
        "<div>\n<https://html.example/>\n</div>\n\n"
        "<!-- <https://comment.example/> -->\n\n"
        "## Links Appendix\n<!-- links-appendix: total=1 -->\n<https://appendix.example/>"
    )
    markdown, records = resolve_and_extract_markdown_links(source)
    assert markdown == source
    assert [(link.text, link.href) for link in records] == [
        ("https://example.org/search?q=A&B", "https://example.org/search?q=A&B"),
        ("ops+faq@example.org", "mailto:ops+faq@example.org"),
        ("quoted <https://nested.example/>", "https://actual.example/"),
    ]


def test_metadata_rejects_unsupported_canonical_and_unrelated_publication_claims():
    from app.dom_links import parse_dom_snapshot, retained_source_metadata, source_identity

    identity = source_identity(
        "https://start.example/a", {"navigation": {"document_url": "https://news.example/final"}}
    )
    dom = b"""<html lang="not a language"><head><link rel="canonical" href="ftp://mirror.example/issue">
      <meta property="og:title" content="Fallback title"><meta property="article:published_time" content="2025-02-29">
      <meta property="article:modified_time" content="2025-03-22">
      <script type="application/ld+json">{"@context":"https://schema.org","@graph":[
        {"@type":"Article","url":"https://other.example/story","@id":"#other","datePublished":"2001-01-01"},
        {"@type":"Article","@id":"#unrelated","datePublished":"2003-01-01"}
      ]}</script></head><body><time datetime="1990-01-01">Comment</time></body></html>"""
    source = retained_source_metadata(parse_dom_snapshot(dom), dom, identity)
    assert source["title"] == "Fallback title"
    assert source["declarations"] == {"title": 'meta[property="og:title"]'}
    assert {"canonical_url", "language", "published_at"}.isdisjoint(source)
    authoritative = dom.replace(b"https://other.example/story", b"https://news.example/final")
    source = retained_source_metadata(parse_dom_snapshot(authoritative), authoritative, identity)
    assert source["published_at"] == "2001-01-01"
    assert source["declarations"]["published_at"] == "JSON-LD datePublished"

    old = source_identity(
        "https://start.example/a", {"navigation": {"response_url": "https://intermediate.example/"}}
    )
    assert old == {"requested_url": "https://start.example/a"}
    relative = b'<html><head><link rel="canonical" href="relative"></head></html>'
    assert "canonical_url" not in retained_source_metadata(
        parse_dom_snapshot(relative), relative, old
    )
    unsupported = relative.replace(b"<head>", b'<head><base href="ftp://archive.example/">')
    assert "canonical_url" not in retained_source_metadata(
        parse_dom_snapshot(unsupported), unsupported, identity
    )


def test_large_publisher_declarations_stay_in_the_dom_and_out_of_manifests():
    import hashlib
    import json
    from app.dom_links import parse_dom_snapshot, retained_source_metadata, source_identity

    url = "https://news.example/article"
    oversized = "x" * (1024 * 1024)
    document = (
        "<html><head><title>"
        + oversized
        + '</title><link rel="canonical" href="'
        + url
        + oversized
        + '">'
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "Article",
                "url": url,
                "datePublished": "2024-12-29",
                "articleBody": oversized,
            }
        )
        + "</script></head><body></body></html>"
    ).encode()
    identity = source_identity(url, {"navigation": {"document_url": url}})
    result = retained_source_metadata(parse_dom_snapshot(document), document, identity)
    assert result == {
        **identity,
        "dom_artifact": "artifact/dom.html",
        "dom_sha256": hashlib.sha256(document).hexdigest(),
    }
    assert len(json.dumps(result)) < 512 and document.count(oversized.encode()) == 3
    assert "document_url" not in source_identity(
        url, {"navigation": {"document_url": url + oversized}}
    )
