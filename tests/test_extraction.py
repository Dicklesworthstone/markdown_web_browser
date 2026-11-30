"""Structured extraction against verbatim Markdown and generated capture metadata."""

import hashlib

import pytest

from app.extraction import extract_markdown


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
