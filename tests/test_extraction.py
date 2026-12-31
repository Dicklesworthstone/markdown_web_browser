"""Structured extraction against verbatim Markdown and generated capture metadata."""

import hashlib
from typing import Literal

import pytest

from app.citations import _source_evidence, strip_markdown_comments
from app.extraction import (
    extract_code_page,
    extract_markdown,
    extract_source_todos,
    summarize_source,
)


def extract(markdown):
    return extract_markdown(markdown, job_id="sample", url="https://example.org", links=[])


def test_visible_numeric_and_date_spans_preserve_unicode_offsets_and_crlf():
    markdown = (
        "<!-- source: tile_0001, y=120, height=600 -->\r\n"
        "😀 On 29 February 2024 receipts rose 12.5% to €1,234.50.\r\n"
        "[Feb 28, 2023](https://example.org/path/99) and 2023-03-02.\r\n"
        "1. Ignore `count = 500`; decline −4.5%. <!-- 8\r\n"
        "22 --> Estimate +1.2e-3 after 2025-02-29.\r\n"
        "## Links Appendix\r\n<!-- links-appendix: 1 -->\r\n[1] More 901"
    )
    result = extract(markdown)
    assert [(v.kind, v.text, v.source_line) for v in result.values] == [
        ("date", "29 February 2024", 2),
        ("number", "12.5%", 2),
        ("number", "€1,234.50", 2),
        ("date", "Feb 28, 2023", 3),
        ("date", "2023-03-02", 3),
        ("number", "−4.5%", 4),
        ("number", "+1.2e-3", 5),
    ]
    for value in result.values:
        assert markdown[value.start_char : value.end_char] == value.text
    assert result.markdown_sha256 == hashlib.sha256(markdown.encode()).hexdigest()


@pytest.mark.parametrize("suffix", ["", "\n", "\n\nNext paragraph."])
def test_table_rows_at_eof_and_fenced_code(suffix):
    result = extract(
        "~~~~language option\n"
        "| Hidden | Columns |\n|---|---|\n|x|900|\n~~~\n"
        "~~~~\n"
        "    | Indented | Code | 234\n"
        "| not | a table |\n| just | pipe text |\n\n"
        "Metric | Value\n:---|---:\nNet \\| gross | $20\nRate | 12%" + suffix
    )
    (table,) = result.tables
    assert table.source_line == 11
    assert table.headers == ["Metric", "Value"]
    assert table.rows == [["Net | gross", "$20"], ["Rate", "12%"]]
    (code,) = result.code_blocks
    assert code.language == "language" and code.source_line == 1
    assert code.content.endswith("900|\n~~~\n")
    assert [v.text for v in result.values] == ["$20", "12%"]


@pytest.mark.parametrize("count", [50, 51])
def test_code_blocks_are_counted_and_pages_have_every_whole_one(count):
    codes = [f"step({number})\n" for number in range(count - 1)] + ["x = 1\n" * 400]
    markdown = "\n".join(f"```py\n{code}```\n" for code in codes)
    overview = extract(markdown)
    assert overview.total_code_blocks == count and len(overview.code_blocks) == 50
    if count == 50:
        last = overview.code_blocks[-1]
        assert (
            last.content == codes[-1][:2000] and last.total_chars == 2400 and last.content_truncated
        )
    found, offset = [], 0
    while offset is not None:
        page = extract_code_page(
            markdown, job_id="sample", url="https://example.org", offset=offset, limit=20
        )
        found += [block.content for block in page.code_blocks]
        offset = page.next_offset
    assert found == codes


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_code_in_lists_and_quotations_comes_without_their_indentation(newline):
    markdown = (
        "- Outer\n\n  10. Inner\n\n      ```sh\n      if true; then\n        ls\n\n      fi\n      ```\n\n"
        "> ```\n> quoted\n>   more\n> ```\n\n1. ```js\n   go()\n   ```\n\n"
        "Indented:\n\n    ```\n    literal\n    ```\n\nReceipts $42.\n"
    ).replace("\n", newline)
    result = extract(markdown)
    assert [(code.language, code.content) for code in result.code_blocks] == [
        ("sh", "if true; then\n  ls\n\nfi\n".replace("\n", newline)),
        (None, "quoted\n  more\n".replace("\n", newline)),
        ("js", "go()\n".replace("\n", newline)),
    ]
    assert [code.source_line for code in result.code_blocks] == [5, 12, 17]
    assert [value.text for value in result.values] == ["$42"]


def test_code_from_two_screenshots_is_one_block_again():
    markdown = (
        "1. Run:\n\n   ```py\n   if a:\n       b()\n   ```\n\nOn this page\n\n<!-- source: tile_0001, y=1 -->\n\n"
        "<!-- code-continued -->\n\n```py\n\n    c()\n```\n\nMenu\n\n<!-- code-continued -->\n\n```py\nd()\n```\n\n"
        "```py\nother()\n```\n\nThe end.\n"
    )
    code = "if a:\n    b()\n\n    c()\nd()\n"
    assert [block.content for block in extract(markdown).code_blocks] == [code, "other()\n"]
    text = strip_markdown_comments(markdown)
    assert text.startswith(
        "1. Run:\n\n   ```py\n   if a:\n       b()\n\n       c()\n   d()\n   ```\n\nOn this page\n"
    )
    assert [line for line in text.splitlines() if line and line[0] not in " 1"] == [
        "On this page",
        "Menu",
        "```py",
        "other()",
        "```",
        "The end.",
    ]
    assert [block.content for block in extract(text).code_blocks] == [code, "other()\n"]

    # The same words in a program are its text, and a mark without any code before it says nothing.
    literal = "```html\n<!-- code-continued -->\n```\n\n```\nb\n```\n"
    assert strip_markdown_comments(literal) == literal
    assert strip_markdown_comments("<!-- code-continued -->\n```\na\n```\n") == "```\na\n```\n"


@pytest.mark.parametrize("count,truncated", [(200, False), (201, True)])
def test_reports_an_exceeded_value_limit(count, truncated):
    result = extract(" ".join(str(n) for n in range(count)))
    assert len(result.values) == 200 and result.values_truncated is truncated


@pytest.mark.parametrize("kind", [None, "number", "date"])
def test_value_pages_reach_every_filtered_occurrence_beyond_the_overview_limit(kind):
    from app.citations import _locate_span
    from app.extraction import extract_value_page

    tile_hash = "a" * 64
    markdown = (
        f"<!-- source: tile_0000, y=0, sha256={tile_hash} -->\r\n"
        '[Hidden][ref]\r\n\r\n[ref]: https://example.org/999\r\n "Omit 888 on 2040-01-01"\r\n\r\n'
        + "😀 Receipts $42 on 2024-02-29.\r\n" * 225
        + "## Links Appendix\r\n<!-- links-appendix: 1 -->\r\n- [Generated 777](https://example.org)"
    )
    expected = [("number", "$42"), ("date", "2024-02-29")] * 225
    if kind is not None:
        expected = [item for item in expected if item[0] == kind]
    overview = extract(markdown)
    assert len(overview.values) == 200 and overview.values_truncated
    values = []
    offset = 0
    while True:
        page = extract_value_page(
            markdown,
            job_id="sample",
            url="https://example.org",
            offset=offset,
            limit=73,
            kind=kind,
            markdown_sha256=overview.markdown_sha256,
        )
        assert page.total_values == len(expected)
        assert page.offset == offset and page.limit == 73 and page.kind == kind
        assert page.markdown_sha256 == overview.markdown_sha256
        assert not page.partial and page.warnings == []
        assert 0 < len(page.values) <= 73
        for value in page.values:
            assert markdown[value.start_char : value.end_char] == value.text
            assert value.source_line == markdown.count("\n", 0, value.start_char) + 1
        for value in (page.values[0], page.values[-1]):
            position, tile, digest, _ = _locate_span(
                markdown, value.text, start_char=value.start_char
            )
            assert (position, tile, digest) == (value.start_char, 0, tile_hash)
        values.extend(page.values)
        assert page.model_dump()["next_offset"] == page.next_offset
        if page.next_offset is None:
            break
        assert page.next_offset == offset + len(page.values)
        offset = page.next_offset
    assert [(value.kind, value.text) for value in values] == expected
    assert len({value.start_char for value in values}) == len(expected)
    assert [value.start_char for value in values] == sorted(value.start_char for value in values)
    if kind is None:
        assert values[:200] == overview.values


def test_value_page_empty_filtered_and_past_end_slices_and_revision_checks():
    from app.citations import CitationError
    from app.extraction import extract_value_page

    markdown = "Receipts $42."
    digest = hashlib.sha256(markdown.encode()).hexdigest()

    def page(
        *,
        offset: int = 0,
        kind: Literal["number", "date"] | None = None,
        markdown_sha256: str | None = None,
    ):
        return extract_value_page(
            markdown,
            job_id="sample",
            url="https://example.org",
            offset=offset,
            limit=1,
            kind=kind,
            markdown_sha256=markdown_sha256,
        )

    only = page(markdown_sha256=digest.upper())
    assert only.total_values == 1 and only.next_offset is None
    assert [value.text for value in only.values] == ["$42"]
    for offset in (1, 200, 10_000):
        empty = page(offset=offset)
        assert empty.total_values == 1 and empty.values == [] and empty.next_offset is None
    filtered = page(kind="date")
    assert filtered.total_values == 0 and filtered.values == [] and filtered.next_offset is None
    blank = extract_value_page("", job_id="sample", url="u", offset=0, limit=200)
    assert blank.total_values == 0 and blank.values == [] and blank.next_offset is None
    with pytest.raises(CitationError, match="changed") as stale:
        page(markdown_sha256="0" * 64)
    assert stale.value.status == 409 and stale.value.code == "stale_capture"


@pytest.mark.parametrize(
    "offset,limit,kind",
    [
        (-1, 25, None),
        (0, 0, None),
        (0, 201, None),
        (0, 25, "amount"),
    ],
)
def test_value_page_rejects_invalid_direct_requests(offset, limit, kind):
    from app.extraction import extract_value_page

    with pytest.raises(ValueError):
        extract_value_page(
            "Receipts $42.",
            job_id="sample",
            url="https://example.org",
            offset=offset,
            limit=limit,
            kind=kind,
        )


def test_value_page_counts_omitted_occurrences_without_constructing_their_payloads(monkeypatch):
    import app.extraction as extraction

    original = extraction.ExtractedValue
    calls = []

    def record(**fields):
        calls.append(fields["source_line"])
        return original(**fields)

    monkeypatch.setattr(extraction, "ExtractedValue", record)
    markdown = "Receipts $42 on 2024-02-29.\n" * 2500
    page = extraction.extract_value_page(
        markdown,
        job_id="sample",
        url="u",
        offset=2490,
        limit=3,
        kind="number",
    )
    assert page.total_values == 2500 and page.next_offset == 2493
    assert [value.text for value in page.values] == ["$42"] * 3
    assert calls == [2491, 2492, 2493]


def test_value_kind_filters_keep_dates_whole_and_numeric_syntax_verbatim():
    from app.extraction import extract_value_page

    markdown = (
        "On 29 February 2024 and Feb 29, 2024 receipts were €1,234.50; "
        "2024-02-29 changed by −4.5% with +1.2e-3 error. "
        "Ignore invalid dates 2025-02-29 and Feb 30, 2024."
    )
    expected: dict[Literal["number", "date"], list[str]] = {
        "date": ["29 February 2024", "Feb 29, 2024", "2024-02-29"],
        "number": ["€1,234.50", "−4.5%", "+1.2e-3"],
    }
    overview = extract(markdown)
    for kind, texts in expected.items():
        page = extract_value_page(
            markdown, job_id="sample", url="u", offset=0, limit=200, kind=kind
        )
        assert [value.text for value in page.values] == texts
        assert page.total_values == len(texts) and page.next_offset is None
        assert page.values == [value for value in overview.values if value.kind == kind]


def test_value_page_preserves_long_literals_without_losing_later_values():
    from app.extraction import extract_value_page

    huge = "8" * 9001
    markdown = f"Exact identifier: {huge}.\nFinal amount $42."
    first = extract_value_page(markdown, job_id="sample", url="u", offset=0, limit=1)
    assert first.total_values == 2 and first.next_offset == 1
    (value,) = first.values
    assert value.text == huge and value.end_char - value.start_char == len(huge)
    assert markdown[value.start_char : value.end_char] == huge
    second = extract_value_page(
        markdown,
        job_id="sample",
        url="u",
        offset=1,
        limit=1,
        markdown_sha256=first.markdown_sha256,
    )
    assert second.total_values == 2 and second.next_offset is None
    assert second.values[0].text == "$42" and second.values[0].start_char == markdown.index("$42")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_structured_values_follow_citation_visibility_in_multiline_link_metadata(newline):
    from app.citations import _locate_span

    digest = "a" * 64
    markdown = (
        f"<!-- source: tile_0000, y=0, sha256={digest} -->\n"
        '# Résultats 😀\n\nRevenue 12%. [Report](https://example.org/a(b(c))/777 "Hidden metadata").\n'
        "[Records][ref]\n\n[ref]: https://example.org/888\n"
        ' "Hidden 81% on 2027-11-21\n| Fake | Value |\n|---|---|\n| Ghost | $999 |\n"\n\n'
        "Visible total $50 on 2026-12-10.\n"
    ).replace("\n", newline)
    result = extract(markdown)
    assert [value.text for value in result.values] == ["12%", "$50", "2026-12-10"]
    assert result.tables == [] and result.code_blocks == []
    for value in result.values:
        assert markdown[value.start_char : value.end_char] == value.text
        assert value.source_line == markdown.count("\n", 0, value.start_char) + 1
        position, tile, tile_hash, _ = _locate_span(
            markdown, value.text, start_char=value.start_char
        )
        assert (position, tile, tile_hash) == (value.start_char, 0, digest)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_literal_comments_and_nested_code_do_not_hide_article_facts_or_forge_tables(newline):
    markdown = (
        "The literal `<!--` does not hide revenue $42.\n\n"
        "An inline example: `| Example | Value |\n|---|---|\n| No claim | 777 |`.\n\n"
        "> ```markdown\n> | Nested | Code |\n> |---|---|\n> | Example | 888 |\n> ```\n\n"
        "- An example:\n\n      | Indented | Code |\n      |---|---|\n      | No claim | 999 |\n\n"
        "Reported on 2026-12-10.\n\n"
        "[This is not a reference]: invalid destination with a visible 24%.\n"
    ).replace("\n", newline)
    result = extract(markdown)
    assert [value.text for value in result.values] == ["$42", "2026-12-10", "24%"]
    assert result.tables == []
    for value in result.values:
        assert markdown[value.start_char : value.end_char] == value.text


def test_hidden_titles_cannot_consume_value_limit_or_start_code_blocks():
    markdown = (
        '[Report][ref]\n\n[ref]: https://example.org/report\n  "Hidden figures\n'
        + " ".join(str(number) for number in range(201))
        + '\n```python\nnot_visible = 999\n```\n"\n\nReported total $42.\n'
    )
    result = extract(markdown)
    assert [value.text for value in result.values] == ["$42"]
    assert not result.values_truncated
    assert result.code_blocks == []


def test_table_structure_ignores_hidden_pipes_but_retains_visible_cell_content():
    from app.extraction import extract_table_page

    markdown = (
        "| Metric | Evidence |\n| --- | --- |\n"
        '| Revenue $50 | [Report 12%](https://example.org/a|b "Hidden | 777") |\n'
        "| Literal | `count = 888` |\n"
    )
    overview = extract(markdown)
    assert [value.text for value in overview.values] == ["$50", "12%"]
    (table,) = overview.tables
    assert table.headers == ["Metric", "Evidence"]
    assert len(table.rows) == 2 and all(len(row) == 2 for row in table.rows)
    assert "777" not in str(table.rows) and "example.org" not in str(table.rows)
    page = extract_table_page(
        markdown,
        job_id="sample",
        url="https://example.org",
        table_index=0,
        offset=0,
        limit=25,
        markdown_sha256=overview.markdown_sha256,
    )
    assert [[cell.text for cell in row] for row in page.rows] == [
        ["Revenue $50", "Report 12%"],
        ["Literal", "count = 888"],
    ]
    for row in page.rows:
        for cell in row:
            for span in cell.spans:
                assert markdown[span.start_char : span.end_char] == span.quote
                assert "777" not in span.quote and "example.org" not in span.quote


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_literal_comments_and_appendix_markers_remain_inside_fenced_code(newline):
    content = "<!-- open comment\n## Links Appendix\n<!-- links-appendix: literal -->\n<p>Example 777</p>\n"
    markdown = (f"```html\n{content}```\n\nReceipts $42.\n").replace("\n", newline)
    result = extract(markdown)
    assert [value.text for value in result.values] == ["$42"]
    (block,) = result.code_blocks
    assert block.language == "html" and block.source_line == 1
    assert block.content == content.replace("\n", newline)


def test_summaries_bind_visible_sentences_around_hidden_metadata_and_literal_code():
    from app.citations import _locate_span

    digest = "b" * 64
    markdown = (
        f"<!-- source: tile_0002, y=0, sha256={digest} -->\r\n"
        "# Quarterly Résultats\r\n"
        '😀 Revenue grew **12%**. The [report](https://hidden.invalid/a(b) "Hidden claim.") confirms improvement.\r\n'
        "\r\n```markdown\r\n<!-- an unclosed literal comment\r\n"
        "## Links Appendix\r\n<!-- links-appendix: example -->\r\n"
        "TODO: Ignore this code example.\r\n```\r\n"
        "The `<!-- source: literal -->` notation is shown literally.\r\n"
        "## Links Appendix\r\n<!-- links-appendix: total=1 -->\r\n"
        "TODO: Ignore this generated link.\r\n"
    )
    result = summarize_source(markdown, sentences=3)
    assert result.texts == [
        "😀 Revenue grew 12%.",
        "The report confirms improvement.",
        "The <!-- source: literal --> notation is shown literally.",
    ]
    assert result.markdown_sha256 == hashlib.sha256(markdown.encode()).hexdigest()
    assert not result.partial
    assert len(result.sources[1].spans) == 2
    for item in result.sources:
        for span in item.spans:
            assert markdown[span.start_char : span.end_char] == span.quote
            assert span.source_line == markdown.count("\n", 0, span.start_char) + 1
            position, tile, tile_hash, _ = _locate_span(
                markdown, span.quote, start_char=span.start_char
            )
            assert (position, tile, tile_hash) == (span.start_char, 2, digest)
            assert "hidden.invalid" not in span.quote and "Hidden claim" not in span.quote


def test_todos_require_explicit_source_tasks_preserve_wrapping_and_report_limits():
    markdown = (
        "## Tasks\nThis paragraph explains the project, without assigning work.\n"
        "- [x] Finished work.\n- Contact the reviewer\n  with the original report.\n"
        '### Evidence\n1. Attach [the report](https://secret.invalid "TODO: hidden").\n'
        "## Background\n- Ordinary navigation.\n\n"
        "`TODO: A literal example.`\n"
        "TODO: Confirm the deadline.\n\n"
        "    TODO: Indented code is not a task.\n\n"
        "> ```markdown\n> ## Next Steps\n> - [ ] Nested code example.\n> ```\n"
        "\n- [ ] Verify `make test` succeeds.\n"
    )
    result = extract_source_todos(markdown)
    assert result.texts == [
        "Contact the reviewer with the original report",
        "Attach the report",
        "Confirm the deadline",
        "Verify make test succeeds",
    ]
    assert not result.partial
    for item in result.sources:
        for span in item.spans:
            assert markdown[span.start_char : span.end_char] == span.quote
            assert "secret.invalid" not in span.quote
    limited = extract_source_todos(markdown, max_tasks=2)
    assert limited.texts == result.texts[:2]
    assert limited.partial and "increase limit" in limited.warnings[0]
    assert not extract_source_todos("# TODO\nAn ordinary explanatory paragraph.").sources


def test_summaries_of_web_pages_begin_with_the_article():
    menu = "Search\nDonate Create account\n\n- Main page\n- Random article\n\nOur site has a new look. Tell us what you think.\n\n"
    article = (
        "From the free encyclopedia\n\nA ferry carries passengers, e.g. across a river. Dr. P. G. Wood built "
        "No. 5 in the U.S. It still runs!\n\n- Read more\n\n"
    )
    more = "Many towns depend on their boats, and most of these leave every hour until midnight.\n"
    sentences = [
        "A ferry carries passengers, e.g. across a river.",
        "Dr. P. G. Wood built No. 5 in the U.S. It still runs!",
        "Many towns depend on their boats, and most of these leave every hour until midnight.",
    ]
    for title in ("# Ferry\n\n", "Ferry\n=====\n\n"):
        result = summarize_source(menu + title + article + more)
        assert result.texts == sentences and not result.partial
    # Without one title above most of the text, the whole page counts.
    banner = ["Our site has a new look.", "Tell us what you think."]
    assert summarize_source(menu + article + more).texts == banner + sentences
    assert summarize_source(
        menu + article + more + "# Newsletter\n\nWe send you our news once a week."
    ).texts == [*banner, *sentences]
    assert (
        summarize_source(menu + "# One\n\n" + article + "# Two\n\n" + more).texts
        == banner + sentences
    )
    # A page without sentences still says what is on it.
    assert summarize_source("# Prices\n\nAdult 13\n\n- Bicycle 4").texts == [
        "Adult 13",
        "Bicycle 4",
    ]
    assert summarize_source("登录\n\n渡轮把乘客送到对岸。它每小时开一次。\n").texts == [
        "渡轮把乘客送到对岸。",
        "它每小时开一次。",
    ]


@pytest.mark.parametrize(
    "heading,announces",
    [
        ("Next steps", True),
        ("Conclusion and Next Steps:", True),
        ("What’s next?", True),
        ("Next", True),
        ("5. Tasks", True),
        ("Open tasks", True),
        ("Tasks for Monday", True),
        ("TODO (before release)", True),
        ("To-dos", True),
        ("Actions required", True),
        ("Action items", True),
        ("Our action plan", True),
        ("GitHub Actions", False),
        ("Next.js", False),
        ("Next topic", False),
        ("Communication & task tracking", False),
        ("Links tab (domain grouping + actions)", False),
        ("Build a todo app", False),
        ("Background tasks", False),
        ("Transaction history", False),
        ("Task list syntax", False),
        ("Read next", False),
    ],
)
def test_only_headings_that_announce_tasks_make_their_lists_tasks(heading, announces):
    found = extract_source_todos(
        f"# Boat\n\n## {heading}\n\n- Paint the hull\n\n## Crew\n\n- Anna\n"
    ).texts
    assert found == (["Paint the hull"] if announces else [])


@pytest.mark.parametrize(
    "opening,kept",
    [
        ("For other uses, see Boat (disambiguation).", False),
        ("November 19, 2026: Boat 19 released!", False),
        ("Boat is a small library for crossing wide rivers.", True),
    ],
)
def test_short_notices_before_the_first_full_paragraph_are_no_summary(opening, kept):
    full = "A boat is a watercraft of a large range of types and sizes, but generally smaller than a ship, which can carry boats."
    first = [
        item.text
        for item in summarize_source(f"# Boat\n\n{opening}\n\n{full}\n\nBoats float.\n").sources
    ]
    assert first == ([opening] if kept else []) + [full, "Boats float."]
    # Without a full paragraph the short ones are all there is.
    assert summarize_source(f"# Boat\n\n{opening}\n\nBoats float.\n").texts == [
        opening,
        "Boats float.",
    ]


@pytest.mark.parametrize(
    "before,tasks",
    [
        ("- [ ] Ask for a mooring\n\n", ["Ask for a mooring"]),
        ("- [ ] Ask for a mooring\n", ["Ask for a mooring"]),
        ("> TODO: Ask for a mooring\n", ["Ask for a mooring"]),
        (
            "- Run this:\n\n  ```\n  row()\n  ```\n- [ ] Ask for a mooring\n\n",
            ["Ask for a mooring"],
        ),
        ("1. Open\n2. Close\n\n", []),
    ],
)
def test_a_list_or_quotation_before_code_is_no_code(before, tasks):
    text = f"{before}```python\nsail()\n```\n"
    assert extract_source_todos(text).texts == tasks
    assert extract(text).code_blocks[-1].content.strip() == "sail()"
    # The stored index is only used if these are in order and don't overlap.
    code = _source_evidence(text).block_code
    assert all(left[1] <= right[0] for left, right in zip(code, code[1:]))
    assert [text[start:end].count("```") for start, end in code] == [2] * len(code)


def test_summary_limits_and_empty_sources_are_explicit():
    markdown = "A " + "long " * 2000 + "sentence. Another sentence."
    result = summarize_source(markdown, sentences=1)
    assert result.partial and result.warnings
    assert result.sources[0].spans[0].quote == markdown[:8192].rstrip()
    assert len(result.sources[0].spans[0].quote) <= 8192
    empty = summarize_source("# Headings only\n```\nexample\n```\n<!-- metadata -->")
    assert empty.texts == [] and empty.partial and empty.warnings
    assert not extract_source_todos("# Headings only").partial


def test_grounded_api_enforces_ownership_and_citations_resolve_same_revision(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timezone
    import io
    import secrets

    from fastapi.testclient import TestClient
    from PIL import Image

    from app import main
    from app.auth import AUTH_CONTEXT, authenticate, claim_resource, create_api_key
    from app.jobs import JobManager
    from app.stitch import stitch_markdown
    from app.store import StorageConfig, build_store
    from app.tiler import TileSlice
    from tests.test_agent_surfaces import _publish_source_fixture

    store = build_store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    settings = replace(
        main.settings, REQUIRE_API_KEY=True, webhook_secret=secrets.token_urlsafe(32)
    )
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "JOB_MANAGER", JobManager(store=store))
    with store.session() as session:
        owner_key, _ = create_api_key(session, "author", owner="alice", rate_limit=1000)
        other_key, _ = create_api_key(session, "reader", owner="bob", rate_limit=1000)
    job_id = "grounded-article"
    owner = authenticate(owner_key, store, settings)
    token = AUTH_CONTEXT.set(owner)
    try:
        claim_resource(store, f"job:{job_id}")
        store.allocate_run(
            job_id=job_id, url="https://example.org/report", started_at=datetime.now(timezone.utc)
        )
    finally:
        AUTH_CONTEXT.reset(token)
    png = io.BytesIO()
    Image.new("RGB", (160, 200), "white").save(png, "PNG")
    tile = TileSlice(
        index=0,
        png_bytes=png.getvalue(),
        sha256=hashlib.sha256(png.getvalue()).hexdigest(),
        width=160,
        height=200,
        scale=1,
        scale_y=1,
        device_scale_factor=1,
        viewport_y_offset=0,
        source_y_offset=0,
        overlap_px=0,
        top_overlap_sha256=None,
        bottom_overlap_sha256=None,
    )
    body = (
        '# Résultats\n\nRevenue grew 12%. The [report](https://hidden.invalid/a(b(c))/777 "Hidden statement.") confirms this.\n'
        "\n## Next Steps\nThis paragraph provides context.\n- [ ] Verify the report.\n"
        "- [x] Finished task.\nTODO: Contact the reviewer.\n\n"
        '[Records][ref]\n\n[ref]: https://hidden.invalid/888\n "Hidden 81% on 2027-11-21\n'
        '| Fake | Value |\n|---|---|\n| Ghost | $999 |\n"\n\n'
        "| Metric | Value |\n|---|---|\n| Revenue | $50 |\n\nReported on 2026-12-10."
    )
    markdown = stitch_markdown([body], [tile], job_id=job_id).markdown.replace("\n", "\r\n")
    store.write_tiles(job_id=job_id, tiles=[tile])
    store.write_markdown(job_id=job_id, content=markdown)
    store.write_manifest(job_id=job_id, manifest={"url": "https://example.org/report"})
    _publish_source_fixture(store, job_id)
    client = TestClient(main.app)
    for endpoint in ("summary", "todos"):
        path = f"/jobs/{job_id}/{endpoint}"
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-API-Key": other_key}).status_code == 404
        pending = client.get(path, headers={"X-API-Key": owner_key})
        assert (
            pending.status_code == 409 and pending.json()["detail"]["code"] == "capture_incomplete"
        )
    client.headers["X-API-Key"] = owner_key
    store.update_status(job_id=job_id, status="DONE")

    def refuse_unbounded_read(requested_id):
        pytest.fail(f"Grounded article extraction used the raw Markdown reader for {requested_id}")

    monkeypatch.setattr(store, "read_markdown", refuse_unbounded_read)
    summarized = client.get(f"/jobs/{job_id}/summary", params={"sentences": 2})
    assert summarized.status_code == 200
    summary = summarized.json()
    assert summary["summary"] == "Revenue grew 12%. The report confirms this."
    assert summary["method"] == "extractive-first-sentences" and not summary["partial"]
    todo = client.get(f"/jobs/{job_id}/todos").json()
    assert todo["todos"] == ["Verify the report", "Contact the reviewer"]
    assert not todo["partial"]
    for payload in (summary, todo):
        assert payload["markdown_sha256"] == hashlib.sha256(markdown.encode()).hexdigest()
        for item in payload["sources"]:
            for span in item["spans"]:
                assert markdown[span["start_char"] : span["end_char"]] == span["quote"]
                response = client.post(
                    f"/jobs/{job_id}/cite",
                    json={
                        "span": span["quote"],
                        "start_char": span["start_char"],
                        "markdown_sha256": payload["markdown_sha256"],
                    },
                )
                assert response.status_code == 200, response.text
                assert response.json()["tile_sha256"] == tile.sha256
    extracted = client.get(f"/jobs/{job_id}/extract").json()
    assert [value["text"] for value in extracted["values"]] == ["12%", "$50", "2026-12-10"]
    assert extracted["markdown_sha256"] == summary["markdown_sha256"]
    assert (
        client.get(f"/jobs/{job_id}/extract", headers={"X-API-Key": other_key}).status_code == 404
    )
    for value in extracted["values"]:
        assert markdown[value["start_char"] : value["end_char"]] == value["text"]
        cited = client.post(
            f"/jobs/{job_id}/cite",
            json={
                "span": value["text"],
                "start_char": value["start_char"],
                "markdown_sha256": extracted["markdown_sha256"],
            },
        )
        assert cited.status_code == 200, cited.text
        assert cited.json()["tile_sha256"] == tile.sha256
    for hidden in ("777", "81%", "2027-11-21", "$999"):
        refused = client.post(
            f"/jobs/{job_id}/cite",
            json={
                "span": hidden,
                "start_char": markdown.index(hidden),
                "markdown_sha256": extracted["markdown_sha256"],
            },
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["code"] == "source_unavailable"
    table = client.get(f"/jobs/{job_id}/tables/0").json()
    assert [[cell["text"] for cell in row] for row in table["rows"]] == [["Revenue", "$50"]]
    assert client.get(f"/jobs/{job_id}/tables/1").status_code == 404
    assert (
        client.get(f"/jobs/{job_id}/tables/0", headers={"X-API-Key": other_key}).status_code == 404
    )
    assert client.get(f"/jobs/{job_id}/summary?sentences=0").status_code == 422
    assert client.get(f"/jobs/{job_id}/todos?limit=201").status_code == 422
    limited = client.get(f"/jobs/{job_id}/todos?limit=1").json()
    assert limited["partial"] and limited["todos"] == todo["todos"][:1]
    batch = client.post(f"/jobs/{job_id}/queries", json={"queries": ["summary"]}).json()
    assert batch["results"]["summary"]["summary"].startswith(summary["summary"])
    assert batch["results"]["summary"]["markdown_sha256"] == summary["markdown_sha256"]
    store.write_manifest(job_id=job_id, manifest={"sweep_stats": {"truncated_by_max_steps": True}})
    _publish_source_fixture(store, job_id)
    for endpoint in ("summary", "todos"):
        partial = client.get(f"/jobs/{job_id}/{endpoint}").json()
        assert partial["partial"] and "sweep limit" in partial["warnings"][0]
    first_span = summary["sources"][0]["spans"][0]
    store.write_markdown(job_id=job_id, content=markdown + "\r\nChanged revision.")
    _publish_source_fixture(store, job_id)
    stale = client.post(
        f"/jobs/{job_id}/cite",
        json={
            "span": first_span["quote"],
            "start_char": first_span["start_char"],
            "markdown_sha256": summary["markdown_sha256"],
        },
    )
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_capture"


def test_table_pages_retain_cell_offsets_and_ignore_non_article_tables():
    from app.citations import CitationError
    from app.extraction import extract_table_page

    markdown = (
        "😀 report\r\n\r\n"
        "```\r\n| fake | values |\r\n|---|---|\r\n```\r\n\r\n"
        "| Region | Amount | Note |\r\n|---|---|---|\r\n"
        "| 東京 | €20 | [Review](https://example.org/private/7391) |\r\n"
        "| Net \\| gross | €20 | |\r\n\r\n"
        "| H |\r\n|---|\r\n\r\n"
        "## Links Appendix\r\n<!-- links-appendix: 1 -->\r\n| Fake |\r\n|---|\r\n"
    )
    summary = extract(markdown)
    assert summary.total_tables == 2
    assert summary.tables[0].rows[1] == ["Net | gross", "€20", ""]

    def page(index=0, offset=0, digest=None):
        return extract_table_page(
            markdown,
            job_id="job",
            url="https://example.org",
            table_index=index,
            offset=offset,
            limit=1,
            markdown_sha256=digest,
        )

    first = page()
    assert first.markdown_sha256 == hashlib.sha256(markdown.encode()).hexdigest()
    assert [cell.text for cell in first.headers] == ["Region", "Amount", "Note"]
    assert [cell.text for cell in first.rows[0]] == ["東京", "€20", "Review"]
    assert first.total_rows == 2 and first.next_offset == 1
    second = page(offset=first.next_offset, digest=first.markdown_sha256)
    assert second.total_rows == 2 and second.next_offset is None
    assert [cell.text for cell in second.rows[0]] == ["Net | gross", "€20", ""]
    assert second.rows[0][0].spans[0].quote == r"Net \| gross"
    assert second.rows[0][2].spans == []
    assert second.rows[0][1].spans[0].start_char == markdown.rindex("€20")
    for row in (first.headers, *first.rows, *second.rows):
        for cell in row:
            for span in cell.spans:
                assert markdown[span.start_char : span.end_char] == span.quote
                assert "7391" not in span.quote
    assert page(index=1).rows == [] and page(index=1).total_rows == 0
    assert page(offset=10).rows == []
    with pytest.raises(CitationError, match="No table"):
        page(index=2)
    with pytest.raises(CitationError, match="changed"):
        page(digest="0" * 64)


def test_table_pages_beyond_preview_and_long_cell_quotations():
    from app.extraction import extract_table_page

    block = "| H |\n|---|\n| " + "x" * 8200 + " |\n\n"
    markdown = ("| A |\n|---|\n| b |\n\n" * 50) + block
    summary = extract(markdown)
    assert len(summary.tables) == 50 and summary.total_tables == 51
    page = extract_table_page(
        markdown, job_id="j", url="u", table_index=50, offset=0, limit=1, markdown_sha256=None
    )
    assert [len(span.quote) for span in page.rows[0][0].spans] == [8192, 8]


def test_overview_counts_skipped_rows_without_materializing_cells(monkeypatch):
    from app.extraction import _TableRow

    calls = []
    original = _TableRow.texts

    def record(row):
        if row.line.startswith("| retained ") or row.line.startswith("| omitted "):
            calls.append(row.line_no)
        return original(row)

    monkeypatch.setattr(_TableRow, "texts", record)
    source = "| Row |\n|---|\n| retained |\n" + "| omitted |\n" * 5000
    result = extract_markdown(source, job_id="j", url="u", links=[], table_preview_rows=1)
    (table,) = result.tables
    assert table.total_rows == 5001 and table.rows == [["retained"]]
    assert table.next_offset == 1 and table.rows_truncated
    assert calls == [3]
