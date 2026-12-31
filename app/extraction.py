"""Extract line-oriented structures and verbatim values from stitched Markdown."""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterator, Literal, Sequence

from mistune import InlineParser, InlineState

from app.citations import CitationError, FencedCode, _source_evidence, fenced_code
from app.schemas import (
    CodePage,
    ExtractedCodeBlock,
    ExtractedLink,
    ExtractedSourceSpan,
    ExtractedTable,
    ExtractedValue,
    ExtractResponse,
    GroundedText,
    TableCell,
    TablePage,
    ValuePage,
)

_TABLE_DELIMITER = re.compile(r":?-+:?")
# Link metadata and code are masked by the shared Markdown evidence parser.
# Visible URLs, HTML tags and ordered-list markers are not article quantities.
_NON_VALUE_SYNTAX = re.compile(
    r"<[^<>\n]*>|https?://[^\s<>]+|^\s{0,3}\d+[.)](?=\s)",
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
_SENTENCE_END = re.compile(r"(?<!\.)[.!?][\"'”’)\]*_~`]*(?=\s|$)|[。！？][」』”’）]*")
_ABBREVIATION = re.compile(r"(?<!\w)(?:(?:[A-Z]\.)*[A-Z]|e\.g|i\.e|Dr|Mrs?|Ms|Prof|St|vs|cf|al)$")
_NUMBERED = re.compile(r"(?<!\w)(?:No|Fig|Vol|Sec|Ch|pp?)$", re.I)
_WORD = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]|\w+")
# Headings that announce tasks. Many others only mention them: "GitHub Actions",
# "Task tracking", "Next article", "Build a todo app".
_TASK_HEADING = re.compile(
    r"(?<!\w)(?:to-?dos?(?!\w)(?! (?:app|application|api|component|example|mvc)s?(?!\w))"
    r"|next (?:steps?|actions?|tasks?)(?!\w)|action (?:items?|points?)(?!\w)"
    r"|(?:open|remaining|outstanding|pending|upcoming|unfinished|follow-?up|required|recommended|immediate)"
    r" (?:tasks?|actions?)(?!\w))"
    r"|^[\W\d_]*(?:next|what(?:['’]?s| is) next(?: for .+)?"
    r"|(?:(?:our|my|your|the|team|current|today['’]s) )?(?:tasks?|actions?|task list|action plan)"
    r"(?: (?:for|from|by|before|until|this|left|required|needed|to) .+| (?:left|required|needed))?)\W*$",
    re.I,
)
_MAX_EXCERPT_CHARS = 8192
_CODE_PREVIEW_CHARS = 2000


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

    def __init__(self, markdown: str, *, known_sources: set[tuple[int, str]] | None = None) -> None:
        self.markdown = markdown
        fenced: list[tuple[int, int]] = []
        self.evidence = _source_evidence(markdown, known_sources=known_sources, fenced=fenced)
        self.fenced_code = fenced_code(markdown, fenced)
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
                spans.append(
                    ExtractedSourceSpan(
                        quote=quotation,
                        start_char=left,
                        end_char=right,
                        source_line=bisect_right(self.line_starts, left),
                    )
                )
        return GroundedText(text=text, spans=spans) if spans else None

    def result(self) -> TextExtraction:
        return TextExtraction(
            markdown_sha256=hashlib.sha256(self.markdown.encode()).hexdigest(),
            section_count=sum(bool(_HEADING.match(line)) for _, _, _, line in self.lines()),
            char_count=len(_plain_text(self.visible)),
        )


def _sentence_ends(source: _ArticleSource, start: int, end: int) -> list[int]:
    ends = []
    for match in _SENTENCE_END.finditer(source.control, start, end):
        before = source.visible[max(start, match.start() - 12) : match.start()]
        after = source.visible[match.end() : min(end, match.end() + 80)].lstrip()[:1]
        if after.islower() or (
            after
            and match[0] == "."
            and (_ABBREVIATION.search(before) or (after.isdigit() and _NUMBERED.search(before)))
        ):
            continue
        ends.append(match.end())
    return ends


def _article_blocks(
    source: _ArticleSource,
    blocks: list[tuple[int, int]],
    titles: list[int],
) -> list[tuple[int, int, list[int]]]:
    """Select the paragraphs that hold whole sentences, and where these end.

    A captured page begins with menus, buttons and banners. If its only top heading
    has most of the prose below it, what stands above isn't part of the article.
    Neither are short notices before the first full paragraph. Without any prose,
    every line counts.
    """
    everything = [(start, end, _sentence_ends(source, start, end)) for start, end in blocks]
    prose = [
        # Two words with a full stop are a sentence. Without one at the end it takes more.
        (start, end, ends)
        for start, end, ends in everything
        if ends
        and (
            len(_WORD.findall(source.visible, start, end))
            >= (2 * len(ends) if ends[-1] == end else max(5, 3 * len(ends)))
        )
    ]
    if len(titles) == 1:
        below = [block for block in prose if block[0] > titles[0]]
        if 2 * sum(end - start for start, end, _ in below) >= sum(
            end - start for start, end, _ in prose
        ):
            prose = below
    # "For other uses, see …", a byline or a news banner often comes before the first full paragraph.
    sizes = [len(_WORD.findall(source.visible, start, end)) for start, end, _ in prose]
    lead = next((index for index, size in enumerate(sizes) if size >= 20), 0)
    prose = [block for index, block in enumerate(prose) if index >= lead or sizes[index] >= 8]
    return prose or everything


def summarize_source(
    markdown: str,
    *,
    sentences: int = 5,
    known_sources: set[tuple[int, str]] | None = None,
) -> TextExtraction:
    """Select first article sentences with exact, independently citeable spans.

    This is extractive selection, not language-model interpretation. Headings,
    tables, code blocks and generated metadata do not stand in for article prose.
    """
    source = _ArticleSource(markdown, known_sources=known_sources)
    result = source.result()
    if sentences <= 0:
        return result
    blocks: list[tuple[int, int]] = []
    titles: list[int] = []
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
        heading = _HEADING.match(control)
        if (heading and heading[1] == "#") or (
            setext and control.strip() and "=" in lines[index + 1][3]
        ):
            titles.append(start)
        if (
            not control.strip()
            or heading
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
    for start, end, boundaries in _article_blocks(source, blocks, titles):
        cursor = start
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
                result.warnings.append(
                    "A source sentence exceeded the quotation limit and was shortened."
                )
            if len(result.sources) >= sentences:
                return result
    if not result.sources:
        result.partial = True
        result.warnings.append("No visible article prose was available for an extractive summary.")
    return result


def extract_source_todos(
    markdown: str,
    *,
    max_tasks: int = 8,
    heading_keywords: Sequence[str] | None = None,
    known_sources: set[tuple[int, str]] | None = None,
) -> TextExtraction:
    """Extract explicit unfinished tasks or list items in a task/action section.

    Ordinary prose beneath a task heading does not become an invented action.
    Completed checkboxes and literal fenced/indented code are always excluded.
    """
    source = _ArticleSource(markdown, known_sources=known_sources)
    result = source.result()
    if max_tasks <= 0:
        return result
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
            actionable = (
                any(
                    re.search(rf"(?<!\w){re.escape(keyword)}s?(?!\w)", heading[2], re.I)
                    for keyword in heading_keywords
                    if keyword
                )
                if heading_keywords
                else bool(_TASK_HEADING.search(_plain_text(heading[2])))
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
        elif (
            pending
            and not source.visible[offset:start].strip()
            and control[:1].isspace()
            and body.strip()
        ):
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
            result.warnings.append(
                "More source tasks are available; increase limit to retrieve them."
            )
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


def _value_matches(line: str) -> Iterator[tuple[Literal["number", "date"], re.Match[str]]]:
    """Yield literal values from a visibility-masked line without building payloads."""
    visible = _NON_VALUE_SYNTAX.sub(lambda match: " " * len(match[0]), line)
    for match in _VALUE.finditer(visible):
        if match["date"] is not None:
            if _valid_date(match[0]):
                yield "date", match
        else:
            yield "number", match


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
    first = 0 if line[: pipes[0]].strip() else 1
    last = len(starts) if line[pipes[-1] + 1 :].strip() else len(starts) - 1
    return list(zip(starts[first:last], ends[first:last], strict=True))


def _extraction_parts(
    source: _ArticleSource,
) -> Iterator[FencedCode | _TableRow | tuple[int, int, str]]:
    """Read structures from parsed article visibility, retaining canonical offsets.

    Hidden link titles can span lines and contain apparent tables or fences.
    Literal code can contain apparent comments or generated appendix markers.
    The same parser used by citations decides these boundaries before this
    line-oriented structure pass sees any content.
    """
    markdown = source.markdown
    offset = 0
    possible_header: _TableRow | None = None
    in_table = False
    blocks = iter(source.fenced_code)
    block = next(blocks, None)
    document_end = source.evidence.regions[-1][1]

    for line_no, raw in enumerate(markdown.splitlines(keepends=True), 1):
        start = offset
        if start >= document_end:
            break
        offset += len(raw)
        line = raw.rstrip("\r\n")
        while block and block.end <= start:
            block = next(blocks, None)
        if block and block.start <= start:
            if block.start == start:
                yield block
                possible_header, in_table = None, False
            continue
        end = start + len(line)
        line = source.visible[start:end]
        control = source.control[start:end]
        # Hidden destinations/titles cannot define columns, and a literal code
        # example cannot declare a table. Keep visible cell content intact.
        cells = _table_cells(line) if "|" in control else []
        row = _TableRow(line_no, start, line, cells)
        if in_table and cells:
            yield row
        elif (
            cells
            and possible_header
            and len(cells) == len(possible_header.cells)
            and all(_TABLE_DELIMITER.fullmatch(value) for value in row.texts())
        ):
            possible_header.header = True
            yield possible_header
            in_table = True
        else:
            in_table = False
        possible_header = row if cells else None
        yield line_no, start, control


def _add_code(
    source: _ArticleSource,
    block: FencedCode,
    kept: list[ExtractedCodeBlock],
    total: int,
    wanted: range,
) -> int:
    """Count a block of code and keep the wanted ones. The rest of a block from the next screenshot joins it."""
    more = block.continues is not None and total > 0
    total += not more
    if total - 1 in wanted:
        code = block.lines(source.markdown)
        if more:
            kept[-1].content += code
            kept[-1].total_chars += len(code)
        else:
            language = block.info.split(maxsplit=1)
            kept.append(
                ExtractedCodeBlock(
                    language=language[0] if language else None,
                    content=code,
                    source_line=bisect_right(source.line_starts, block.start),
                )
            )
    return total


def extract_code_page(
    markdown: str,
    *,
    job_id: str,
    url: str,
    offset: int,
    limit: int,
    markdown_sha256: str | None = None,
    known_sources: set[tuple[int, str]] | None = None,
) -> CodePage:
    """Return whole code blocks from a zero-based block on."""
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    if markdown_sha256 is not None and digest != markdown_sha256.lower():
        raise CitationError(409, "stale_capture", "Captured Markdown changed since code extraction")
    source = _ArticleSource(markdown, known_sources=known_sources)
    kept: list[ExtractedCodeBlock] = []
    total = 0
    for part in _extraction_parts(source):
        if isinstance(part, FencedCode):
            total = _add_code(source, part, kept, total, range(offset, offset + limit))
    return CodePage(
        job_id=job_id,
        url=url,
        markdown_sha256=digest,
        offset=offset,
        limit=limit,
        total_code_blocks=total,
        code_blocks=kept,
    )


def extract_markdown(
    markdown: str,
    *,
    job_id: str,
    url: str,
    links: list[ExtractedLink],
    table_preview_rows: int | None = None,
    known_sources: set[tuple[int, str]] | None = None,
) -> ExtractResponse:
    """Read document order once, keeping offsets in the original UTF-8-decoded artifact."""
    result = ExtractResponse(
        job_id=job_id,
        url=url,
        links=links,
        table_preview_rows=table_preview_rows,
        markdown_sha256=hashlib.sha256(markdown.encode()).hexdigest(),
    )
    source = _ArticleSource(markdown, known_sources=known_sources)
    for part in _extraction_parts(source):
        if isinstance(part, FencedCode):
            result.total_code_blocks = _add_code(
                source,
                part,
                result.code_blocks,
                result.total_code_blocks,
                range(50),
            )
            continue
        if isinstance(part, _TableRow):
            if part.header:
                result.total_tables += 1
                if result.total_tables <= 50:
                    result.tables.append(
                        ExtractedTable(headers=part.texts(), source_line=part.line_no)
                    )
            elif result.total_tables <= 50:
                table = result.tables[-1]
                table.total_rows += 1
                if table_preview_rows is None or len(table.rows) < table_preview_rows:
                    table.rows.append(part.texts())
            continue
        line_no, start, line = part
        if result.values_truncated:
            continue
        for kind, match in _value_matches(line):
            if len(result.values) >= _MAX_VALUES:
                result.values_truncated = True
                break
            result.values.append(
                ExtractedValue(
                    kind=kind,
                    text=match[0],
                    source_line=line_no,
                    start_char=start + match.start(),
                    end_char=start + match.end(),
                )
            )
    for code in result.code_blocks:
        code.content = code.content[:_CODE_PREVIEW_CHARS]
    return result


def extract_value_page(
    markdown: str,
    *,
    job_id: str,
    url: str,
    offset: int,
    limit: int,
    kind: Literal["number", "date"] | None = None,
    markdown_sha256: str | None = None,
    known_sources: set[tuple[int, str]] | None = None,
) -> ValuePage:
    """Page through visible occurrences, building payloads only for the requested slice.

    Offsets and totals refer to the filtered occurrence stream, in source order.
    Reading all matches makes the count exact without retaining omitted values.
    """
    if offset < 0:
        raise ValueError("Value offset must be non-negative")
    if not 1 <= limit <= _MAX_VALUES:
        raise ValueError(f"Value limit must be between 1 and {_MAX_VALUES}")
    if kind not in (None, "number", "date"):
        raise ValueError("Value kind must be number or date")
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    if markdown_sha256 is not None and digest != markdown_sha256.lower():
        raise CitationError(
            409, "stale_capture", "Captured Markdown changed since value extraction"
        )
    values = []
    total_values = 0
    source = _ArticleSource(markdown, known_sources=known_sources)
    for part in _extraction_parts(source):
        if not isinstance(part, tuple):
            continue
        line_no, start, line = part
        for value_kind, match in _value_matches(line):
            if kind is not None and value_kind != kind:
                continue
            if offset <= total_values < offset + limit:
                values.append(
                    ExtractedValue(
                        kind=value_kind,
                        text=match[0],
                        source_line=line_no,
                        start_char=start + match.start(),
                        end_char=start + match.end(),
                    )
                )
            total_values += 1
    return ValuePage(
        job_id=job_id,
        url=url,
        markdown_sha256=digest,
        kind=kind,
        offset=offset,
        limit=limit,
        total_values=total_values,
        values=values,
    )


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
                    spans.append(
                        ExtractedSourceSpan(
                            quote=source.markdown[a:quote_end],
                            start_char=a,
                            end_char=quote_end,
                            source_line=row.line_no,
                        )
                    )
                a = stop
            pos += 1
        cells.append(TableCell(text=text, spans=spans))
    return cells


def extract_table_page(
    markdown: str,
    *,
    job_id: str,
    url: str,
    table_index: int,
    offset: int,
    limit: int,
    markdown_sha256: str | None,
    known_sources: set[tuple[int, str]] | None = None,
) -> TablePage:
    """Page through captured rows without retaining skipped cell payloads."""
    digest = hashlib.sha256(markdown.encode()).hexdigest()
    if markdown_sha256 is not None and digest != markdown_sha256.lower():
        raise CitationError(
            409, "stale_capture", "Captured Markdown changed since table extraction"
        )
    source = _ArticleSource(markdown, known_sources=known_sources)
    index = -1
    page = None
    for part in _extraction_parts(source):
        if not isinstance(part, _TableRow):
            continue
        if part.header:
            index += 1
            if index > table_index:
                break
            if index == table_index:
                page = TablePage(
                    job_id=job_id,
                    url=url,
                    markdown_sha256=digest,
                    table_index=index,
                    source_line=part.line_no,
                    headers=_ground_table_cells(source, part),
                    offset=offset,
                    total_rows=0,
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
