"""Structured extraction against verbatim Markdown and generated capture metadata."""

import hashlib

import pytest

from app.extraction import extract_markdown, extract_source_todos, summarize_source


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


@pytest.mark.parametrize("count,truncated", [(200, False), (201, True)])
def test_reports_an_exceeded_value_limit(count, truncated):
    result = extract(" ".join(str(n) for n in range(count)))
    assert len(result.values) == 200 and result.values_truncated is truncated


def test_summaries_bind_visible_sentences_around_hidden_metadata_and_literal_code():
    from app.citations import _locate_span

    digest = "b" * 64
    markdown = (
        f"<!-- source: tile_0002, y=0, sha256={digest} -->\r\n"
        "# Quarterly Résultats\r\n"
        "😀 Revenue grew **12%**. The [report](https://hidden.invalid/a(b) \"Hidden claim.\") confirms improvement.\r\n"
        "\r\n```markdown\r\n<!-- an unclosed literal comment\r\n"
        "## Links Appendix\r\n<!-- links-appendix: example -->\r\n"
        "TODO: Ignore this code example.\r\n```\r\n"
        "The `<!-- source: literal -->` notation is shown literally.\r\n"
        "## Links Appendix\r\n<!-- links-appendix: total=1 -->\r\n"
        "TODO: Ignore this generated link.\r\n"
    )
    result = summarize_source(markdown, sentences=3)
    assert result.texts == [
        "😀 Revenue grew 12%.", "The report confirms improvement.",
        "The <!-- source: literal --> notation is shown literally.",
    ]
    assert result.markdown_sha256 == hashlib.sha256(markdown.encode()).hexdigest()
    assert not result.partial
    assert len(result.sources[1].spans) == 2
    for item in result.sources:
        for span in item.spans:
            assert markdown[span.start_char:span.end_char] == span.quote
            assert span.source_line == markdown.count("\n", 0, span.start_char) + 1
            position, tile, tile_hash, _ = _locate_span(markdown, span.quote, start_char=span.start_char)
            assert (position, tile, tile_hash) == (span.start_char, 2, digest)
            assert "hidden.invalid" not in span.quote and "Hidden claim" not in span.quote


def test_todos_require_explicit_source_tasks_preserve_wrapping_and_report_limits():
    markdown = (
        "## Tasks\nThis paragraph explains the project, without assigning work.\n"
        "- [x] Finished work.\n- Contact the reviewer\n  with the original report.\n"
        "### Evidence\n1. Attach [the report](https://secret.invalid \"TODO: hidden\").\n"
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
        "Attach the report", "Confirm the deadline", "Verify make test succeeds",
    ]
    assert not result.partial
    for item in result.sources:
        for span in item.spans:
            assert markdown[span.start_char:span.end_char] == span.quote
            assert "secret.invalid" not in span.quote
    limited = extract_source_todos(markdown, max_tasks=2)
    assert limited.texts == result.texts[:2]
    assert limited.partial and "increase limit" in limited.warnings[0]
    assert not extract_source_todos("# TODO\nAn ordinary explanatory paragraph.").sources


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

    store = build_store(StorageConfig(cache_root=tmp_path / "cache", db_path=tmp_path / "runs.db"))
    settings = replace(main.settings, REQUIRE_API_KEY=True, webhook_secret=secrets.token_urlsafe(32))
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
        store.allocate_run(job_id=job_id, url="https://example.org/report", started_at=datetime.now(timezone.utc))
    finally:
        AUTH_CONTEXT.reset(token)
    png = io.BytesIO()
    Image.new("RGB", (160, 200), "white").save(png, "PNG")
    tile = TileSlice(
        index=0, png_bytes=png.getvalue(), sha256=hashlib.sha256(png.getvalue()).hexdigest(),
        width=160, height=200, scale=1, scale_y=1, device_scale_factor=1,
        viewport_y_offset=0, source_y_offset=0, overlap_px=0,
        top_overlap_sha256=None, bottom_overlap_sha256=None,
    )
    body = (
        "# Résultats\n\nRevenue grew 12%. The [report](https://hidden.invalid \"Hidden statement.\") confirms this.\n"
        "\n## Next Steps\nThis paragraph provides context.\n- [ ] Verify the report.\n"
        "- [x] Finished task.\nTODO: Contact the reviewer."
    )
    markdown = stitch_markdown([body], [tile], job_id=job_id).markdown.replace("\n", "\r\n")
    store.write_tiles(job_id=job_id, tiles=[tile])
    store.write_markdown(job_id=job_id, content=markdown)
    store.write_manifest(job_id=job_id, manifest={"url": "https://example.org/report"})
    client = TestClient(main.app)
    for endpoint in ("summary", "todos"):
        path = f"/jobs/{job_id}/{endpoint}"
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-API-Key": other_key}).status_code == 404
        pending = client.get(path, headers={"X-API-Key": owner_key})
        assert pending.status_code == 409 and pending.json()["detail"]["code"] == "capture_incomplete"
    client.headers["X-API-Key"] = owner_key
    store.update_status(job_id=job_id, status="DONE")
    calls = []
    read_markdown = store.read_markdown

    def counted_read(requested_id):
        calls.append(requested_id)
        return read_markdown(requested_id)

    monkeypatch.setattr(store, "read_markdown", counted_read)
    summarized = client.get(f"/jobs/{job_id}/summary", params={"sentences": 2})
    assert summarized.status_code == 200
    assert calls == [job_id]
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
                assert markdown[span["start_char"]:span["end_char"]] == span["quote"]
                response = client.post(f"/jobs/{job_id}/cite", json={
                    "span": span["quote"], "start_char": span["start_char"],
                    "markdown_sha256": payload["markdown_sha256"],
                })
                assert response.status_code == 200, response.text
                assert response.json()["tile_sha256"] == tile.sha256
    assert client.get(f"/jobs/{job_id}/summary?sentences=0").status_code == 422
    assert client.get(f"/jobs/{job_id}/todos?limit=201").status_code == 422
    limited = client.get(f"/jobs/{job_id}/todos?limit=1").json()
    assert limited["partial"] and limited["todos"] == todo["todos"][:1]
    batch = client.post(f"/jobs/{job_id}/queries", json={"queries": ["summary"]}).json()
    assert batch["results"]["summary"]["summary"].startswith(summary["summary"])
    assert batch["results"]["summary"]["markdown_sha256"] == summary["markdown_sha256"]
    store.write_manifest(job_id=job_id, manifest={"sweep_stats": {"truncated_by_max_steps": True}})
    for endpoint in ("summary", "todos"):
        partial = client.get(f"/jobs/{job_id}/{endpoint}").json()
        assert partial["partial"] and "sweep limit" in partial["warnings"][0]
    first_span = summary["sources"][0]["spans"][0]
    store.write_markdown(job_id=job_id, content=markdown + "\r\nChanged revision.")
    stale = client.post(f"/jobs/{job_id}/cite", json={
        "span": first_span["quote"], "start_char": first_span["start_char"],
        "markdown_sha256": summary["markdown_sha256"],
    })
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
        return extract_table_page(markdown, job_id="job", url="https://example.org", table_index=index,
                                  offset=offset, limit=1, markdown_sha256=digest)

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
                assert markdown[span.start_char:span.end_char] == span.quote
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
    page = extract_table_page(markdown, job_id="j", url="u", table_index=50, offset=0,
                              limit=1, markdown_sha256=None)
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
    table, = result.tables
    assert table.total_rows == 5001 and table.rows == [["retained"]]
    assert table.next_offset == 1 and table.rows_truncated
    assert calls == [3]
