"""Extract line-oriented structures and verbatim values from stitched Markdown."""

from __future__ import annotations

import hashlib
import re
from datetime import date

from app.schemas import (
    ExtractedCodeBlock,
    ExtractedLink,
    ExtractedTable,
    ExtractedValue,
    ExtractResponse,
)

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TABLE_DELIMITER = re.compile(r":?-+:?")
# Exclude syntax whose digits describe a destination, markup or code instead of article text.
_INLINE_SYNTAX = re.compile(
    r"`+[^\n`]*`+|\]\((?:[^()\n]|\([^()\n]*\))*\)|<[^<>\n]*>|https?://[^\s<>]+"
    r"|^\s{0,3}\d+[.)](?=\s)|^\s{0,3}\[[^\]]*\]:.*$",
    re.IGNORECASE,
)
_MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_VALUE = re.compile(
    rf"(?<![\w.])(?:(?P<date>\d{{4}}-\d{{2}}-\d{{2}}|{_MONTH} \d{{1,2}}, \d{{4}}|\d{{1,2}} {_MONTH} \d{{4}})"
    r"|(?P<number>[-+−]?[$£€¥]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?%?))"
    r"(?!\w|\.\d)",
    re.IGNORECASE,
)
_MAX_VALUES = 200


def _valid_date(text: str) -> bool:
    if text[0].isdigit() and len(text) == 10 and text[4] == "-":
        try:
            date.fromisoformat(text)
            return True
        except ValueError:
            return False
    # Match English month names without depending on the locale of the API worker.
    words = text.replace(",", "").split()
    day, month = (words[0], words[1]) if words[0].isdigit() else (words[1], words[0])
    months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    try:
        date(int(words[2]), months.index(month[:3].lower()) + 1, int(day))
        return True
    except ValueError:
        return False


def _hide_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    """Mask comment text in place so original character offsets remain valid."""
    pieces: list[str] = []
    pos = 0
    while pos < len(line):
        if in_comment:
            end = line.find("-->", pos)
            if end < 0:
                pieces.append(" " * (len(line) - pos))
                return "".join(pieces), True
            pieces.append(" " * (end + 3 - pos))
            pos, in_comment = end + 3, False
        else:
            start = line.find("<!--", pos)
            if start < 0:
                pieces.append(line[pos:])
                break
            pieces.append(line[pos:start])
            pos, in_comment = start, True
    return "".join(pieces), in_comment


def _cells(line: str) -> list[str]:
    stripped = line.strip()
    if "|" not in stripped:
        return []
    parts = re.split(r"(?<!\\)\|", stripped)
    if len(parts) < 2:
        return []
    start = 1 if parts[0] == "" else 0
    end = len(parts) - 1 if parts[-1] == "" else len(parts)
    return [part.strip().replace(r"\|", "|") for part in parts[start:end]]


def extract_markdown(
    markdown: str, *, job_id: str, url: str, links: list[ExtractedLink]
) -> ExtractResponse:
    """Read document order once, keeping offsets in the original UTF-8-decoded artifact."""
    result = ExtractResponse(
        job_id=job_id,
        url=url,
        links=links,
        markdown_sha256=hashlib.sha256(markdown.encode()).hexdigest(),
    )
    offset = 0
    in_comment = False
    possible_header: list[str] = []
    active_table: ExtractedTable | None = None
    fence_marker = ""
    fence_start = 0
    fence_line = 0
    language: str | None = None
    previous_heading = False

    def end_code(end: int) -> None:
        if len(result.code_blocks) < 50:
            result.code_blocks.append(
                ExtractedCodeBlock(
                    language=language,
                    content=markdown[fence_start : min(end, fence_start + 2000)],
                    source_line=fence_line,
                )
            )

    for line_no, raw in enumerate(markdown.splitlines(keepends=True), 1):
        start = offset
        offset += len(raw)
        line = raw.rstrip("\r\n")
        fence = _FENCE.match(line)
        if fence_marker:
            if fence and fence[1].startswith(fence_marker) and not fence[2].strip():
                end_code(start)
                fence_marker = ""
            continue
        if fence and not in_comment:
            fence_marker, fence_line, fence_start = fence[1], line_no, offset
            info = fence[2].strip().split(maxsplit=1)
            language = info[0] if info else None
            possible_header, active_table, previous_heading = [], None, False
            continue
        if previous_heading and line.startswith("<!-- links-appendix:"):
            break
        indented = not in_comment and line.startswith(("    ", "\t"))
        line, in_comment = _hide_comments(line, in_comment)
        previous_heading = line == "## Links Appendix"
        if indented:
            possible_header, active_table = [], None
            continue
        cells = _cells(line)
        if active_table and cells:
            active_table.rows.append(cells)
        elif (
            cells
            and len(cells) == len(possible_header)
            and all(_TABLE_DELIMITER.fullmatch(c) for c in cells)
        ):
            if len(result.tables) < 50:
                active_table = ExtractedTable(headers=possible_header, source_line=line_no - 1)
                result.tables.append(active_table)
        else:
            active_table = None
        possible_header = cells
        if result.values_truncated:
            continue
        visible = _INLINE_SYNTAX.sub(lambda m: " " * len(m[0]), line)
        for match in _VALUE.finditer(visible):
            is_date = match["date"] is not None
            if is_date and not _valid_date(match[0]):
                continue
            if len(result.values) >= _MAX_VALUES:
                result.values_truncated = True
                break
            result.values.append(
                ExtractedValue(
                    kind="date" if is_date else "number",
                    text=match[0],
                    source_line=line_no,
                    start_char=start + match.start(),
                    end_char=start + match.end(),
                )
            )
    if fence_marker:
        end_code(len(markdown))
    return result
