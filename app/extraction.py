"""Extract line-oriented structures and verbatim values from stitched Markdown."""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterator, Sequence

from mistune import InlineParser, InlineState

from app.citations import CitationError, _source_evidence
from app.schemas import (
    ExtractedCodeBlock,
    ExtractedLink,
    ExtractedSourceSpan,
    ExtractedTable,
    ExtractedValue,
    ExtractResponse,
    GroundedText,
    TableCell,
    TablePage,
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
_HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_LIST_PREFIX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_QUOTE_PREFIX = re.compile(r"^ {0,3}(?:>\s*)+")
_TASK_PREFIX = re.compile(r"^(?:todo|to-do|task|next|action(?: item)?):\s*", re.I)
_SENTENCE_END = re.compile(r"[.!?][\"'”’)\]*_~`]*(?=\s|$)")
_MAX_EXCERPT_CHARS = 8192


@dataclass
class TextExtraction:
    """Shared deterministic result used by API endpoints and starter scripts."""

    markdown_sha256: str
    sources: list[GroundedText] = field(default_factory=list)
    partial: bool = False
    warnings: list[str] = field(default_factory=list)
    section_count: int = 0
    char_count: int = 0

    @property
    def texts(self) -> list[str]:
        return [source.text for source in self.sources]


def _plain_text(text: str) -> str:
    """Render inline text without changing its separately retained source spans."""
    state = InlineState({})
    state.src = text
    InlineParser().parse(state)

    def render(tokens: list[dict[str, Any]]) -> str:
        pieces: list[str] = []
        for token in tokens:
            if "children" in token:
                pieces.append(render(token["children"]))
            elif token["type"] in {"text", "codespan"}:
                pieces.append(token["raw"])
            elif token["type"] in {"softbreak", "linebreak"}:
                pieces.append(" ")
        return "".join(pieces)

    plain = " ".join(render(state.tokens).split())
    return re.sub(r"\s+([,.;:!?])", r"\1", plain)


class _ArticleSource:
    """One canonical revision with the same visibility rules as span citations."""

    def __init__(self, markdown: str) -> None:
        self.markdown = markdown
        self.evidence = _source_evidence(markdown)
        self.line_starts = [0, *(match.end() for match in re.finditer(r"\n", markdown))]
        mask = [char if char in "\r\n" else " " for char in markdown]
        for start, end in self.evidence.visible:
            mask[start:end] = markdown[start:end]

        def erase(start: int, end: int) -> None:
            for index in range(start, min(end, len(mask))):
                if mask[index] not in "\r\n":
                    mask[index] = " "

        for start, end in self.evidence.block_code:
            erase(start, end)
        # Destinations/titles are already hidden. Remove paired label delimiters
        # only from display text; exact quotations still use the original source.
        for start, _ in self.evidence.hidden_links:
            close = start - 1
            if close < 0 or markdown[close] != "]":
                continue
            depth = 1
            for index in range(close - 1, -1, -1):
                if index and markdown[index - 1] == "\\":
                    continue
                if markdown[index] == "]":
                    depth += 1
                elif markdown[index] == "[":
                    depth -= 1
                    if not depth:
                        erase(index, index + 1)
                        erase(close, close + 1)
                        if index and markdown[index - 1] == "!":
                            erase(index - 1, index)
                        break
        self.visible = "".join(mask)
        # Inline code remains article text, but literal control syntax inside it
        # cannot declare a heading, a sentence boundary, or a task.
        for start, end in self.evidence.code:
            erase(start, end)
        self.control = "".join(mask)

    def lines(self) -> Iterator[tuple[int, int, int, str]]:
        offset = 0
        for raw in self.visible.splitlines(keepends=True):
            end = offset + len(raw.rstrip("\r\n"))
            prefix = _QUOTE_PREFIX.match(self.control[offset:end])
            start = offset + (prefix.end() if prefix else 0)
            yield offset, start, end, self.control[start:end]
            offset += len(raw)

    def item(self, start: int, end: int, *, task: bool = False) -> GroundedText | None:
        text = _plain_text(self.visible[start:end])
        if task:
            text = text.rstrip(".").strip()
        if not text or not any(char.isalnum() for char in text):
            return None
        spans: list[ExtractedSourceSpan] = []
        for left, right in self.evidence.visible:
            left, right = max(left, start), min(right, end)
            if right <= left:
                continue
            while left < right and self.markdown[left].isspace():
                left += 1
            while right > left and self.markdown[right - 1].isspace():
                right -= 1
            quotation = self.markdown[left:right]
            if any(char.isalnum() for char in quotation):
                spans.append(ExtractedSourceSpan(
                    quote=quotation, start_char=left, end_char=right,
                    source_line=bisect_right(self.line_starts, left),
                ))
        return GroundedText(text=text, spans=spans) if spans else None

    def result(self) -> TextExtraction:
        return TextExtraction(
            markdown_sha256=hashlib.sha256(self.markdown.encode()).hexdigest(),
            section_count=sum(bool(_HEADING.match(line)) for _, _, _, line in self.lines()),
            char_count=len(_plain_text(self.visible)),
        )


def summarize_source(markdown: str, *, sentences: int = 5) -> TextExtraction:
    """Select first article sentences with exact, independently citeable spans.

    This is extractive selection, not language-model interpretation. Headings,
    tables, code blocks and generated metadata do not stand in for article prose.
    """
    source = _ArticleSource(markdown)
    result = source.result()
    if sentences <= 0:
        return result
    blocks: list[tuple[int, int]] = []
    paragraph_start: int | None = None
    paragraph_end = 0
    lines = list(source.lines())

    def flush() -> None:
        nonlocal paragraph_start
        if paragraph_start is not None:
            blocks.append((paragraph_start, paragraph_end))
            paragraph_start = None

    for index, (_, start, end, control) in enumerate(lines):
        setext = (
            index + 1 < len(lines)
            and re.fullmatch(r" {0,3}(?:=+|-+)\s*", lines[index + 1][3]) is not None
        )
        if (
            not control.strip()
            or _HEADING.match(control)
            or setext
            or re.fullmatch(r"\s*[-=_*]{3,}\s*", control)
            or "|" in control
        ):
            flush()
            continue
        bullet = _LIST_PREFIX.match(control)
        if bullet:
            flush()
            start += bullet.end()
            checkbox = re.match(r"\[[ xX]\]\s*", source.control[start:end])
            if checkbox:
                start += checkbox.end()
        if paragraph_start is None:
            paragraph_start = start
        paragraph_end = end
        if bullet:
            flush()
    flush()
    for start, end in blocks:
        cursor = start
        boundaries = [start + match.end() for match in _SENTENCE_END.finditer(source.control[start:end])]
        if not boundaries or boundaries[-1] != end:
            boundaries.append(end)
        for boundary in boundaries:
            left = cursor
            cursor = boundary
            while left < boundary and source.visible[left].isspace():
                left += 1
            clipped = min(boundary, left + _MAX_EXCERPT_CHARS)
            item = source.item(left, clipped)
            if item is None:
                continue
            result.sources.append(item)
            if clipped < boundary:
                result.partial = True
                result.warnings.append("A source sentence exceeded the quotation limit and was shortened.")
            if len(result.sources) >= sentences:
                return result
    if not result.sources:
        result.partial = True
        result.warnings.append("No visible article prose was available for an extractive summary.")
    return result


def extract_source_todos(
    markdown: str, *, max_tasks: int = 8, heading_keywords: Sequence[str] | None = None,
) -> TextExtraction:
    """Extract explicit unfinished tasks or list items in a task/action section.

    Ordinary prose beneath a task heading does not become an invented action.
    Completed checkboxes and literal fenced/indented code are always excluded.
    """
    source = _ArticleSource(markdown)
    result = source.result()
    if max_tasks <= 0:
        return result
    keywords = tuple(heading_keywords or ("todo", "to-do", "task", "next", "action", "action-item"))
    headings: list[tuple[int, bool]] = []
    candidates: list[tuple[int, int]] = []
    pending: tuple[int, int] | None = None

    def flush() -> None:
        nonlocal pending
        if pending is not None:
            candidates.append(pending)
            pending = None

    for offset, start, end, control in source.lines():
        heading = _HEADING.match(control)
        if heading:
            flush()
            depth = len(heading[1])
            while headings and headings[-1][0] >= depth:
                headings.pop()
            actionable = any(
                re.search(rf"(?<!\w){re.escape(keyword)}s?(?!\w)", heading[2], re.I)
                for keyword in keywords if keyword
            )
            headings.append((depth, actionable))
            continue
        bullet = _LIST_PREFIX.match(control)
        body_start = start + (bullet.end() if bullet else len(control) - len(control.lstrip()))
        body = source.control[body_start:end]
        checkbox = re.match(r"\[([ xX])\]\s*", body)
        keyword = _TASK_PREFIX.match(body)
        candidate = False
        if checkbox:
            flush()
            candidate = checkbox[1] == " "
            body_start += checkbox.end()
        elif keyword:
            flush()
            candidate = True
            body_start += keyword.end()
        elif bullet:
            flush()
            candidate = any(actionable for _, actionable in headings) and bool(body.strip())
        elif pending and not source.visible[offset:start].strip() and control[:1].isspace() and body.strip():
            pending = (pending[0], end)
            continue
        else:
            flush()
        if candidate:
            pending = (body_start, end)
    flush()
    seen: set[str] = set()
    for start, end in candidates:
        clipped = min(end, start + _MAX_EXCERPT_CHARS)
        item = source.item(start, clipped, task=True)
        if item is None or item.text in seen:
            continue
        seen.add(item.text)
        if len(result.sources) >= max_tasks:
            result.partial = True
            result.warnings.append("More source tasks are available; increase limit to retrieve them.")
            break
        result.sources.append(item)
        if clipped < end:
            result.partial = True
            result.warnings.append("A source task exceeded the quotation limit and was shortened.")
    return result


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


@dataclass
class _TableRow:
    line_no: int
    offset: int
    line: str
    cells: list[tuple[int, int]]
    header: bool = False

    def texts(self) -> list[str]:
        return [self.line[left:right].strip().replace(r"\|", "|") for left, right in self.cells]


def _table_cells(line: str) -> list[tuple[int, int]]:
    """Split at unescaped pipes, retaining column positions and source coordinates."""
    if "|" not in line:
        return []
    pipes = [m.start() for m in re.finditer(r"\\.|\|", line) if m[0] == "|"]
    if not pipes:
        return []
    starts, ends = [0, *(p + 1 for p in pipes)], [*pipes, len(line)]
    first = 0 if line[:pipes[0]].strip() else 1
    last = len(starts) if line[pipes[-1] + 1:].strip() else len(starts) - 1
    return list(zip(starts[first:last], ends[first:last], strict=True))


def _extraction_parts(markdown: str) -> Iterator[ExtractedCodeBlock | _TableRow | tuple[int, int, str]]:
    """Identify articles, tables and fenced blocks once, in original document order."""
    offset = 0
    in_comment = False
    possible_header: _TableRow | None = None
    in_table = False
    fence_marker = ""
    fence_start = 0
    fence_line = 0
    language: str | None = None
    previous_heading = False

    def code_block(end: int) -> ExtractedCodeBlock:
        return ExtractedCodeBlock(
            language=language, content=markdown[fence_start:min(end, fence_start + 2000)],
            source_line=fence_line,
        )

    for line_no, raw in enumerate(markdown.splitlines(keepends=True), 1):
        start = offset
        offset += len(raw)
        line = raw.rstrip("\r\n")
        fence = _FENCE.match(line)
        if fence_marker:
            if fence and fence[1].startswith(fence_marker) and not fence[2].strip():
                yield code_block(start)
                fence_marker = ""
            continue
        if fence and not in_comment:
            fence_marker, fence_line, fence_start = fence[1], line_no, offset
            info = fence[2].strip().split(maxsplit=1)
            language = info[0] if info else None
            possible_header, in_table, previous_heading = None, False, False
            continue
        if previous_heading and line.startswith("<!-- links-appendix:"):
            break
        indented = not in_comment and line.startswith(("    ", "\t"))
        line, in_comment = _hide_comments(line, in_comment)
        previous_heading = line == "## Links Appendix"
        if indented:
            possible_header, in_table = None, False
            continue
        cells = _table_cells(line)
        row = _TableRow(line_no, start, line, cells)
        if in_table and cells:
            yield row
        elif (
            cells and possible_header and len(cells) == len(possible_header.cells)
            and all(_TABLE_DELIMITER.fullmatch(value) for value in row.texts())
        ):
            possible_header.header = True
            yield possible_header
            in_table = True
        else:
            in_table = False
        possible_header = row if cells else None
        yield line_no, start, line
    if fence_marker:
        yield code_block(len(markdown))


def extract_markdown(
    markdown: str, *, job_id: str, url: str, links: list[ExtractedLink],
    table_preview_rows: int | None = None,
) -> ExtractResponse:
    """Read document order once, keeping offsets in the original UTF-8-decoded artifact."""
    result = ExtractResponse(
        job_id=job_id, url=url, links=links, table_preview_rows=table_preview_rows,
        markdown_sha256=hashlib.sha256(markdown.encode()).hexdigest(),
    )
    for part in _extraction_parts(markdown):
        if isinstance(part, ExtractedCodeBlock):
            if len(result.code_blocks) < 50:
                result.code_blocks.append(part)
            continue
        if isinstance(part, _TableRow):
            if part.header:
                result.total_tables += 1
                if result.total_tables <= 50:
                    result.tables.append(ExtractedTable(headers=part.texts(), source_line=part.line_no))
            elif result.total_tables <= 50:
                table = result.tables[-1]
                table.total_rows += 1
                if table_preview_rows is None or len(table.rows) < table_preview_rows:
                    table.rows.append(part.texts())
            continue
        line_no, start, line = part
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
    return result


def _ground_table_cells(source: _ArticleSource, row: _TableRow) -> list[TableCell]:
    cells = []
    regions = source.evidence.visible
    for begin, end in row.cells:
        left, right = row.offset + begin, row.offset + end
        text = _plain_text(source.visible[left:right])
        spans = []
        pos = bisect_right(regions, left, key=lambda region: region[1])
        while pos < len(regions) and regions[pos][0] < right:
            a, b = max(left, regions[pos][0]), min(right, regions[pos][1])
            # A link destination or source comment can split a single displayed cell.
            # Bound each resulting quotation to the cite endpoint's input size.
            while a < b:
                while a < b and source.visible[a].isspace():
                    a += 1
                stop = min(a + _MAX_EXCERPT_CHARS, b)
                quote_end = stop
                while quote_end > a and source.visible[quote_end - 1].isspace():
                    quote_end -= 1
                if quote_end > a:
                    spans.append(ExtractedSourceSpan(
                        quote=source.markdown[a:quote_end], start_char=a, end_char=quote_end,
                        source_line=row.line_no,
                    ))
                a = stop
            pos += 1
        cells.append(TableCell(text=text, spans=spans))
    return cells


def extract_table_page(
    markdown: str, *, job_id: str, url: str, table_index: int, offset: int, limit: int,
    markdown_sha256: str | None,
) -> TablePage:
    """Page through captured rows without retaining skipped cell payloads."""
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    if markdown_sha256 is not None and digest != markdown_sha256.lower():
        raise CitationError(409, "stale_capture", "Captured Markdown changed since table extraction")
    index = -1
    page = None
    for part in _extraction_parts(markdown):
        if not isinstance(part, _TableRow):
            continue
        if part.header:
            index += 1
            if index > table_index:
                break
            if index == table_index:
                source = _ArticleSource(markdown)
                page = TablePage(
                    job_id=job_id, url=url, markdown_sha256=digest, table_index=index,
                    source_line=part.line_no, headers=_ground_table_cells(source, part),
                    offset=offset, total_rows=0,
                )
        elif page is not None:
            if offset <= page.total_rows < offset + limit:
                page.rows.append(_ground_table_cells(source, part))
            page.total_rows += 1
    if page is None:
        raise CitationError(404, "table_not_found", "No table at this zero-based index")
    if offset + len(page.rows) < page.total_rows:
        page.next_offset = offset + len(page.rows)
    return page
