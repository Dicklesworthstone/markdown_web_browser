"""Stitch OCR chunks into Markdown with provenance + DOM assist markers."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
import difflib
import math
import re
from typing import Iterator, Sequence
from urllib.parse import quote_plus

from app.dedup import (
    DeduplicationResult,
    _tiles_share_overlap as _dedup_tiles_share_overlap,
    deduplicate_tile_overlap,
)
from app.dom_links import DomHeading, DomTextOverlay, normalize_heading_text
from app.settings import get_settings
from app.tiler import TileSlice

_HEADING_RE = re.compile(r"^(#{1,6})(\s+.+)")
_HEADING_PREFIX_RE = re.compile(r"^\s*(?:>+\s*)*(?:#{1,6}\s+)")
_ORDERED_LIST_PREFIX_RE = re.compile(r"^\s*(?:>+\s*)*(?:\d+\.\s+)")
_UNORDERED_LIST_PREFIX_RE = re.compile(r"^\s*(?:>+\s*)*(?:[-+*]\s+)")
_BLOCKQUOTE_PREFIX_RE = re.compile(r"^\s*>+\s*")
_LEADING_WS_RE = re.compile(r"^\s+")
_SPACED_LETTERS_RE = re.compile(r"(?:[A-Za-z]\s+){3,}[A-Za-z]")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DISPLAY_MATH_RE = re.compile(r"^ {0,3}(\$\$(?!\$)|\\\[)")
_BACKTICK_RUN_RE = re.compile(r"`+")

_OLMOCR_FRONTMATTER_KEYS = frozenset(
    {
        "primary_language",
        "is_rotation_valid",
        "rotation_correction",
        "is_table",
        "is_diagram",
        "natural_text",
    }
)
_YAML_KEY_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")
_BLANK_TILE_PROSE_RE = re.compile(
    r"^(?:"
    r"(?:this|the)\s+(?:image|page|tile|screenshot|document)\s+"
    r"(?:appears\s+to\s+be\s+|is\s+|seems\s+to\s+be\s+)?"
    r"(?:completely\s+|entirely\s+)?(?:blank|empty|white|void)"
    r"(?:\s+with\s+no\s+visible\s+(?:text|content))?\.?"
    r"|(?:there\s+is\s+)?no\s+(?:visible\s+)?(?:text|content)\s+"
    r"(?:is\s+visible\s+|found\s+|present\s+)?in\s+this\s+(?:image|page|tile|screenshot)\.?"
    r")$",
    re.IGNORECASE,
)
_DELEET_TABLE = str.maketrans(
    {
        "0": "o",
        "1": "l",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "8": "b",
    }
)


def _deleet_text(text: str) -> str:
    """Normalize common OCR digit-for-letter substitutions inside words."""
    tokens: list[str] = []
    for tok in text.split():
        if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok):
            tokens.append(tok.translate(_DELEET_TABLE))
        else:
            tokens.append(tok)
    return " ".join(tokens)


def clean_ocr_chunk(chunk: str) -> str:
    """Strip olmOCR YAML front-matter scaffolding and blank-tile refusal prose.

    Preserves legitimate user YAML front-matter (any block containing keys outside
    the olmOCR metadata schema), fenced code blocks, and Markdown horizontal rules.
    """
    if not chunk or not chunk.strip():
        return ""

    text = chunk.strip("\r\n")
    lines = text.splitlines()

    # Check if the entire chunk is wrapped in an outer ```markdown / ```yaml fence
    # whose inner content starts with olmOCR YAML front-matter.
    if (
        len(lines) >= 4
        and lines[0].strip().lower() in ("```markdown", "```md", "```yaml", "```")
        and lines[-1].strip() == "```"
    ):
        inner_lines = lines[1:-1]
        if inner_lines and inner_lines[0].strip() == "---":
            cleaned_inner = clean_ocr_chunk("\n".join(inner_lines))
            if cleaned_inner != "\n".join(inner_lines):
                return cleaned_inner

    # Strip leading olmOCR YAML front-matter if present
    start_idx = 0
    while start_idx < len(lines) and not lines[start_idx].strip():
        start_idx += 1

    if start_idx < len(lines) and lines[start_idx].strip() == "---":
        end_idx: int | None = None
        keys_seen: list[str] = []
        all_olmocr_keys = True
        in_multiline_natural = False
        natural_lines: list[str] = []

        for i in range(start_idx + 1, len(lines)):
            raw_line = lines[i]
            stripped = raw_line.strip()
            if stripped == "---":
                end_idx = i
                break
            if not stripped:
                if in_multiline_natural:
                    natural_lines.append("")
                continue
            if in_multiline_natural and (raw_line.startswith(" ") or raw_line.startswith("\t")):
                natural_lines.append(raw_line.lstrip())
                continue
            in_multiline_natural = False
            match = _YAML_KEY_LINE_RE.match(stripped)
            if not match:
                all_olmocr_keys = False
                break
            key, val = match.group(1), match.group(2).strip()
            if key not in _OLMOCR_FRONTMATTER_KEYS:
                all_olmocr_keys = False
                break
            keys_seen.append(key)
            if key == "natural_text":
                if val in ("|", ">", "|-", ">-"):
                    in_multiline_natural = True
                elif val and val.lower() not in ("null", "none", "~", '""', "''"):
                    unquoted = val.strip("\"'")
                    if unquoted:
                        natural_lines.append(unquoted)

        if end_idx is not None and all_olmocr_keys and keys_seen:
            remaining = "\n".join(lines[end_idx + 1 :]).strip()
            if remaining:
                text = remaining
            elif natural_lines:
                text = "\n".join(natural_lines).strip()
            else:
                text = ""
        elif end_idx is None and all_olmocr_keys and keys_seen and set(keys_seen) <= _OLMOCR_FRONTMATTER_KEYS:
            # Unclosed olmOCR YAML header with no body (e.g. truncated after natural_text: null)
            if len(keys_seen) >= 2:
                text = "\n".join(natural_lines).strip() if natural_lines else ""

    stripped_body = text.strip()
    if not stripped_body:
        return ""
    if stripped_body.lower() in ("null", "none"):
        return ""
    if "\n" not in stripped_body and _BLANK_TILE_PROSE_RE.match(stripped_body):
        return ""

    return text


@dataclass(slots=True)
class DomAssistEntry:
    tile_index: int
    line: int
    reason: str
    dom_text: str
    original_text: str


@dataclass(slots=True)
class SeamMarkerEvent:
    prev_tile_index: int
    curr_tile_index: int
    seam_hash: str | None
    prev_overlap_hash: str | None
    curr_overlap_hash: str | None


@dataclass(slots=True)
class StitchResult:
    markdown: str
    dom_assists: list[DomAssistEntry]
    seam_marker_events: list[SeamMarkerEvent]
    dedup_events: list[DeduplicationResult] = field(default_factory=list)


class HeadingGuide:
    """DOM-aware helper that aligns OCR headings with the source outline."""

    def __init__(self, headings: Sequence[DomHeading]) -> None:
        self._headings = list(headings)
        self._cursor = 0

    def target_level(self, heading_text: str) -> int | None:
        normalized = normalize_heading_text(heading_text)
        if not normalized:
            return None
        for idx in range(self._cursor, len(self._headings)):
            candidate = self._headings[idx]
            if candidate.normalized == normalized:
                self._cursor = idx + 1
                return candidate.level
        return None


class _TesseractHeadings:
    """Use captured heading boxes to add structure without replacing OCR text."""

    def __init__(self, overlays: Sequence[DomTextOverlay] | None) -> None:
        from app.tesseract import _literal_markdown

        self._seen: set[int] = set()
        self._boxes: dict[str, list[DomTextOverlay]] = {}
        by_text: dict[str, list[DomTextOverlay]] = {}
        for box in overlays or ():
            # The viewport collector truncates at 500 JavaScript string units.
            # A truncated title could falsely match the start of a longer one.
            if re.search(r"[\x00\ud800-\udfff]", box.text) or len(box.text.encode("utf-16-le")) >= 1000:
                continue
            by_text.setdefault(" ".join(box.text.split()), []).append(box)
        for text, boxes in by_text.items():
            if text and any(re.fullmatch("h[1-6]", box.source) for box in boxes):
                # Compare escaped text exactly, including punctuation and case.
                # HeadingGuide's lossy normalization is unsuitable for granting
                # heading status to a line of otherwise ordinary prose.
                key = _literal_markdown(text.encode("utf-8"))
                self._boxes.setdefault(key, []).extend(boxes)

    def match(
        self, lines: list[str], tile: TileSlice | None, protected: set[int],
    ) -> dict[str, int]:
        if not self._boxes or tile is None or tile.coordinate_space.startswith("PDF page "):
            return {}
        unique: dict[str, int] = {}
        for index, line in enumerate(lines):
            key = " ".join(line.split())
            if key in self._boxes:
                unique[key] = -1 if key in unique else index

        matches: dict[str, int] = {}
        for key, index in unique.items():
            # A title can run directly into its first body line in Tesseract,
            # but a line inside a paragraph may simply be wrapped prose.
            if index < 0 or index in protected or (index and lines[index - 1].strip()):
                continue
            visible = [box for box in self._boxes[key] if _overlay_matches_tile_bounds(box, tile)]
            # Require a single occurrence in both sources. A second matching
            # paragraph, caption or navigation link makes this indeterminate.
            if len(visible) != 1:
                continue
            box = visible[0]
            if id(box) in self._seen or not re.fullmatch("h[1-6]", box.source):
                continue
            if not _heading_inside_tile(box, tile):
                continue
            line = lines[index]
            if re.search(r"\s#+$", line):  # ATX closing hashes would hide visible text.
                continue
            matches[line] = int(box.source[1])
            self._seen.add(id(box))
        return matches


def _heading_inside_tile(box: DomTextOverlay, tile: TileSlice) -> bool:
    """Require the complete captured rectangle, including horizontal bounds."""
    if box.x is None or box.y is None or box.width is None or box.height is None:
        return False
    dpr = tile.device_scale_factor
    factor = dpr if box.coordinate_space == "screenshot_document" else 1
    x, y = box.x / factor, box.y / factor
    width, height = box.width / factor, box.height / factor
    left, top = tile.source_crop_x / dpr, tile.source_y_offset
    pixels_per_css = (tile.scale_x or tile.scale) * dpr
    if not math.isfinite(pixels_per_css) or pixels_per_css <= 0:
        return False
    right = left + tile.width / pixels_per_css
    bottom = top + tile.height / ((tile.scale_y or tile.scale) * dpr)
    return math.isfinite(right) and left <= x < x + width <= right and top <= y < y + height <= bottom


def _overlay_matches_tile_bounds(overlay: DomTextOverlay, tile: TileSlice | None) -> bool:
    """Require positive intersection in the same CSS document coordinate space."""
    if tile is None:
        return True
    if overlay.y is None or overlay.height is None:
        return False
    ov_y0 = float(overlay.y)
    ov_height = float(overlay.height)
    dpr = float(tile.device_scale_factor)
    pixels_per_css = float(tile.scale_y or tile.scale) * dpr
    tile_y0 = float(tile.source_y_offset)
    if not all(math.isfinite(value) for value in (ov_y0, ov_height, dpr, pixels_per_css, tile_y0)):
        return False
    if ov_height <= 0 or dpr <= 0 or pixels_per_css <= 0 or tile.height <= 0:
        return False
    if overlay.coordinate_space == "screenshot_document":
        ov_y0 /= dpr
        ov_height /= dpr
    elif overlay.coordinate_space != "css_document":
        return False
    ov_y1 = ov_y0 + ov_height
    tile_y1 = tile_y0 + tile.height / pixels_per_css
    if not math.isfinite(ov_y1) or not math.isfinite(tile_y1):
        return False
    # Screenshot overlap is already included in the tile's actual rectangle.
    # Adding a margin would admit text that was never visible in this tile.
    return ov_y1 > tile_y0 and ov_y0 < tile_y1


class DomOverlayIndex:
    def __init__(self, overlays: Sequence[DomTextOverlay] | None) -> None:
        self._map: dict[str, deque[DomTextOverlay]] = {}
        if overlays:
            for entry in overlays:
                if not entry.normalized:
                    continue
                queue = self._map.setdefault(entry.normalized, deque())
                queue.append(entry)

    def _pop_matching_from_queue(
        self,
        key: str,
        queue: deque[DomTextOverlay],
        tile: TileSlice | None,
    ) -> DomTextOverlay | None:
        for idx, candidate in enumerate(queue):
            if _overlay_matches_tile_bounds(candidate, tile):
                del queue[idx]
                if not queue:
                    self._map.pop(key, None)
                return candidate
        return None

    def lookup(
        self,
        normalized: str,
        *,
        tile: TileSlice | None = None,
        allow_fuzzy: bool = False,
    ) -> DomTextOverlay | None:
        if not normalized:
            return None
        queue = self._map.get(normalized)
        if queue:
            hit = self._pop_matching_from_queue(normalized, queue, tile)
            if hit is not None:
                return hit

        if not allow_fuzzy:
            return None

        deleet_target = _deleet_text(normalized)
        if deleet_target != normalized:
            d_queue = self._map.get(deleet_target)
            if d_queue:
                hit = self._pop_matching_from_queue(deleet_target, d_queue, tile)
                if hit is not None:
                    return hit

        target_words = deleet_target.split()
        best_key: str | None = None
        best_ratio = 0.0
        for cand_key, cand_queue in list(self._map.items()):
            if not cand_queue:
                continue
            if not any(_overlay_matches_tile_bounds(c, tile) for c in cand_queue):
                continue
            cand_words = cand_key.split()
            if len(cand_words) != len(target_words):
                continue
            if abs(len(cand_key) - len(deleet_target)) > 3:
                continue
            ratio = difflib.SequenceMatcher(None, deleet_target, cand_key).ratio()
            if ratio >= 0.84 and ratio > best_ratio:
                best_ratio = ratio
                best_key = cand_key

        if best_key is not None:
            return self._pop_matching_from_queue(best_key, self._map[best_key], tile)
        return None


@dataclass(frozen=True, slots=True)
class _Fence:
    opener: str
    delimiter: str


def _is_escaped(text: str, index: int) -> bool:
    start = index
    while start and text[start - 1] == "\\":
        start -= 1
    return (index - start) % 2 == 1


def _math_delimiters(text: str, delimiter: str, start: int = 0) -> Iterator[int]:
    """Find exact, unescaped delimiter runs, without treating currency as a block."""
    while (index := text.find(delimiter, start)) >= 0:
        start = index + len(delimiter)
        if _is_escaped(text, index):
            continue
        if delimiter.startswith("$") and (
            (index and text[index - 1] == "$")
            or (start < len(text) and text[start] == "$")
        ):
            continue
        yield index


def _has_inline_literal(line: str) -> bool:
    # CommonMark code spans require equal-length runs. A backslash can escape
    # an opener, but cannot escape a closing run inside an existing code span.
    opening_lengths: set[int] = set()
    for run in _BACKTICK_RUN_RE.finditer(line):
        size = run.end() - run.start()
        if size in opening_lengths:
            return True
        if not _is_escaped(line, run.start()):
            opening_lengths.add(size)

    for opener, closer in ((r"\(", r"\)"), ("$$", "$$")):
        start = next(_math_delimiters(line, opener), None)
        if start is not None and next(
            _math_delimiters(line, closer, start + len(opener)), None,
        ) is not None:
            return True

    # Inline math must close on this line. Whitespace-delimited or unmatched
    # dollars and prices such as "$20 or $30" must not protect later prose.
    opened: int | None = None
    for index in _math_delimiters(line, "$"):
        if (
            opened is not None and index > opened + 1
            and not line[index - 1].isspace()
            and (index + 1 == len(line) or not line[index + 1].isdigit())
        ):
            return True
        if opened is None and index + 1 < len(line) and not line[index + 1].isspace():
            opened = index
    return False


def _literal_lines(
    lines: list[str], fence: _Fence | None, math_delimiter: str | None,
) -> tuple[set[int], set[int], _Fence | None, str | None]:
    """Track block literals across tiles and protect inline expressions locally.

    Block literals cannot be heading-normalized. Any line containing literal
    content also cannot be replaced by DOM text or approximately deduplicated:
    one changed operator can change a formula or a program's meaning.
    """
    blocks: set[int] = set()
    protected: set[int] = set()
    for index, line in enumerate(lines):
        if math_delimiter is not None:
            blocks.add(index)
            protected.add(index)
            if next(_math_delimiters(line, math_delimiter), None) is not None:
                math_delimiter = None
            continue
        marker = _FENCE_RE.match(line)
        if fence is not None:
            blocks.add(index)
            if marker and marker[1].startswith(fence.delimiter) and not marker[2].strip():
                fence = None
        elif marker and (marker[1][0] != "`" or "`" not in marker[2]):
            blocks.add(index)
            fence = _Fence(line, marker[1])
        elif line.startswith(("    ", "\t")):
            blocks.add(index)
        elif display := _DISPLAY_MATH_RE.match(line):
            blocks.add(index)
            closer = "$$" if display[1] == "$$" else r"\]"
            if next(_math_delimiters(line, closer, display.end()), None) is None:
                math_delimiter = closer
        if index in blocks or _has_inline_literal(line):
            protected.add(index)
    return blocks, protected, fence, math_delimiter


def stitch_markdown(
    chunks: Sequence[str],
    tiles: Sequence[TileSlice] | None = None,
    *,
    dom_headings: Sequence[DomHeading] | None = None,
    dom_overlays: Sequence[DomTextOverlay] | None = None,
    job_id: str | None = None,
    deduplicate_overlaps: bool | None = None,
    tesseract_text: bool = False,
) -> StitchResult:
    """Join OCR-derived Markdown segments with provenance + DOM assists."""

    if not chunks:
        return StitchResult(markdown="", dom_assists=[], seam_marker_events=[])

    # Get deduplication settings
    settings = get_settings()
    dedup_enabled = (
        deduplicate_overlaps if deduplicate_overlaps is not None else settings.deduplication.enabled
    )

    processed: list[str] = []
    last_heading_level = 0
    last_table_signature: str | None = None
    previous_tile: TileSlice | None = None
    previous_lines: list[str] = []
    previous_literal: set[int] = set()
    fence: _Fence | None = None
    math_delimiter: str | None = None
    captured_headings = _TesseractHeadings(dom_overlays) if tesseract_text else None
    heading_guide = HeadingGuide(dom_headings) if dom_headings and not tesseract_text else None
    overlay_index = DomOverlayIndex(dom_overlays) if dom_overlays and not tesseract_text else None
    dom_assists: list[DomAssistEntry] = []
    seam_events: list[SeamMarkerEvent] = []
    dedup_events: list[DeduplicationResult] = []

    for idx, raw_chunk in enumerate(chunks):
        # A continuation may consist entirely of literal content such as "null".
        chunk = (
            raw_chunk if tesseract_text or fence is not None or math_delimiter is not None
            else clean_ocr_chunk(raw_chunk)
        )
        lines = _split_lines(chunk)
        tile = tiles[idx] if tiles and idx < len(tiles) else None

        raw_lines = lines
        incoming_fence = fence
        incoming_math = math_delimiter
        literal, raw_protected, fence, math_delimiter = _literal_lines(
            lines, incoming_fence, incoming_math,
        )
        titles = captured_headings.match(lines, tile, raw_protected) if captured_headings else {}
        if titles:
            # Only exact overlap can remove a witnessed heading. Leave the raw
            # lines unprefixed so the following tile can still match the seam.
            raw_protected.update(i for i, line in enumerate(lines) if line in titles)
        protected = raw_protected
        markers: list[str] = []
        # A repeated table header is structure. Comparing the entire table as
        # prose can discard distinct cells along with its repeated header.
        leading_table = _extract_table_header_signature(lines)
        if leading_table and leading_table[1] in literal:
            leading_table = None

        overlap_match, used_seam_marker = _tiles_share_overlap(previous_tile, tile)
        continuation = bool(
            leading_table and last_table_signature and overlap_match
            and _same_table_columns(leading_table[0], last_table_signature)
        )
        if (
            dedup_enabled and tile and previous_tile and previous_lines
            and (leading_table is None or continuation)
        ):
            # Compare data rows to data rows. Repeated headers cannot vouch
            # for any following row, even when its OCR text looks similar.
            data_start = leading_table[1] + 2 if leading_table else 0
            remaining, dedup_result = deduplicate_tile_overlap(
                prev_lines=previous_lines,
                curr_lines=lines[data_start:],
                prev_tile=previous_tile,
                curr_tile=tile,
                enabled=True,
                min_overlap_lines=settings.deduplication.min_overlap_lines,
                sequence_similarity_threshold=settings.deduplication.sequence_similarity_threshold,
                fuzzy_line_threshold=settings.deduplication.fuzzy_line_threshold,
                max_search_window=settings.deduplication.max_search_window,
            )

            removed = dedup_result.lines_removed
            changed_literal = removed and (
                any(index >= len(previous_lines) - removed for index in previous_literal)
                or any(data_start <= index < data_start + removed for index in protected)
            ) and previous_lines[-removed:] != lines[data_start:data_start + removed]
            changed_context = removed and _literal_lines(
                lines[:data_start + removed], incoming_fence, incoming_math,
            )[2:] != (incoming_fence, incoming_math)
            if changed_literal or changed_context:
                # Exact interior lines can be duplicates. A changed expression
                # or an unmatched opening/closing delimiter cannot be discarded.
                remaining = lines[data_start:]
                dedup_result = replace(
                    dedup_result, lines_removed=0, method="no_match", similarity=None,
                )

            if data_start and not remaining and dedup_result.lines_removed:
                # Fully duplicated continuation needs no empty second table.
                lines = lines[:data_start - 2]
            else:
                lines = lines[:data_start] + remaining

            if dedup_result.lines_removed:
                literal, protected, fence, math_delimiter = _literal_lines(
                    lines, incoming_fence, incoming_math,
                )

            # Track all overlap deduplication attempts on overlapping tile pairs
            if dedup_result.method not in ("disabled", "no_overlap"):
                dedup_events.append(dedup_result)
            if dedup_result.lines_removed > 0 and settings.deduplication.log_events:
                markers.append(_format_dedup_comment(dedup_result))

        heading_changes: list[str] = []
        if titles and tile:
            lines = lines.copy()
            for index, line in enumerate(lines):
                if level := titles.get(line):
                    lines[index] = f"{'#' * level} {line}"
                    reason = f"heading-h{level}"
                    dom_assists.append(DomAssistEntry(tile.index, index, reason, line, line))
                    markers.append(
                        f"<!-- dom-assist: tile={tile.index}, line={index}, reason={reason} -->"
                    )
        elif not tesseract_text:
            lines, last_heading_level, heading_changes = _normalize_headings(
                lines, last_heading_level, heading_guide, literal
            )

        if overlay_index:
            lines, assists = _apply_dom_overlays(
                lines,
                overlay_index,
                literal=protected,
                tile_index=tile.index if tile else idx,
                tile=tile,
            )
            if assists:
                dom_assists.extend(assists)
                for assist in assists:
                    markers.append(_format_dom_assist_comment(assist))

        if tile and previous_tile and overlap_match:
            if used_seam_marker:
                seam_events.append(
                    SeamMarkerEvent(
                        prev_tile_index=previous_tile.index,
                        curr_tile_index=tile.index,
                        seam_hash=previous_tile.seam_bottom_hash or tile.seam_top_hash,
                        prev_overlap_hash=previous_tile.bottom_overlap_sha256,
                        curr_overlap_hash=tile.top_overlap_sha256,
                    )
                )
            markers.append(_format_seam_marker(previous_tile, tile))
        if tile:
            markers.append(_format_provenance(tile, job_id=job_id))
        for original in heading_changes:
            markers.append(f"<!-- normalized-heading: {original} -->")
        # A pipe table ends at a blank line or standalone HTML comment. Embed
        # the next tile's metadata in its first continued cell, before the text
        # it describes, so both Markdown renderers and citations see one table.
        table = _extract_table_header_signature(lines)
        joined = False
        if table and not incoming_fence:
            signature, start = table
            rows = lines[start + 2:]
            if (
                continuation and rows and _is_table_row(rows[0])
                and last_table_signature and _same_table_columns(signature, last_table_signature)
            ):
                reason = "identical" if signature == last_table_signature else "similar"
                prefix = [line.strip() for line in lines[:start] if line.strip()]
                boundary = [*markers, *prefix, f"<!-- table-header-trimmed reason={reason} -->"]
                # A pipe in a comment is still a Markdown cell separator.
                if all("|" not in part and "\n" not in part for part in boundary):
                    first = rows[0].lstrip()
                    rows[0] = "|" + "".join(boundary) + first.removeprefix("|")
                    processed.append("\n" + "\n".join(rows).rstrip("\n"))
                    joined = True

        if not joined:
            # HTML comments inside fenced code render as visible code and cannot
            # identify its source. Close and reopen the block around tile metadata,
            # preserving the language, indent, and delimiter length.
            separator = "\n\n" if processed else ""
            if incoming_fence and not markers:
                separator = "\n"
            if incoming_fence and markers:
                processed.append("\n" + incoming_fence.delimiter)
                lines = [incoming_fence.opener, *lines]
            body = "\n".join(lines).strip("\n")
            if body.strip():
                markers.append(body)
            if markers:
                processed.append(separator + "\n\n".join(markers))
        last_table_signature = None if fence or math_delimiter else _ending_table_signature(lines)
        previous_tile = tile
        previous_lines = raw_lines
        previous_literal = raw_protected

    if fence:
        # The capture pipeline may append generated content after stitching.
        processed.append("\n" + fence.delimiter)

    return StitchResult(
        markdown="".join(processed),
        dom_assists=dom_assists,
        seam_marker_events=seam_events,
        dedup_events=dedup_events,
    )


def _split_lines(chunk: str) -> list[str]:
    if not chunk:
        return []
    return chunk.splitlines()


def _normalize_headings(
    lines: list[str],
    last_level: int,
    guide: HeadingGuide | None,
    literal: set[int],
) -> tuple[list[str], int, list[str]]:
    """Clamp heading jumps to ±1 level and record the original line."""

    normalized: list[str] = []
    changed_headings: list[str] = []
    for index, line in enumerate(lines):
        match = None if index in literal else _HEADING_RE.match(line.strip())
        if not match:
            normalized.append(line)
            continue
        level = len(match.group(1))
        heading_text = match.group(2).strip()
        dom_level = guide.target_level(heading_text) if guide else None
        target_level = dom_level or level
        if dom_level is None:
            if last_level:
                target_level = min(level, last_level + 1)
            else:
                target_level = min(level, 2)
        if target_level != level:
            hashes = "#" * target_level
            remainder = match.group(2)
            normalized.append(f"{hashes}{remainder}")
            changed_headings.append(line.strip())
            last_level = target_level
        else:
            normalized.append(line)
            last_level = level
    return normalized, last_level, changed_headings


def _is_table_row(line: str) -> bool:
    return (
        "|" in line and not line.startswith(("    ", "\t")) and not line.lstrip().startswith("<!--")
    )


def _ending_table_signature(lines: list[str]) -> str | None:
    """Find the header for a table reaching the bottom of this tile."""
    start = len(lines)
    while start and _is_table_row(lines[start - 1]):
        start -= 1
    if len(lines) - start < 2:
        return None
    table = _extract_table_header_signature(lines[start:])
    if not table:
        return None
    return table[0]


def _same_table_columns(first: str, second: str) -> bool:
    # Formatting whitespace may vary. Similar-looking labels can denote
    # different fields (e.g. Amount 2025 and Amount 2026).
    return tuple(cell.strip() for cell in first.split("|")) == tuple(
        cell.strip() for cell in second.split("|")
    )


def _extract_table_header_signature(lines: list[str]) -> tuple[str, int] | None:
    start = _locate_table_header_start(lines)
    if start is None or start + 1 >= len(lines):
        return None
    header = lines[start].strip()
    separator = lines[start + 1].strip()
    if "|" not in header or "|" not in separator:
        return None
    if not all(re.fullmatch(r":?-+:?", cell.strip()) for cell in separator.strip("|").split("|")):
        return None
    signature = f"{header}\n{separator}"
    return signature, start


def _locate_table_header_start(lines: list[str]) -> int | None:
    idx = 0
    limit = len(lines) - 1
    while idx < limit:
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        if _is_inline_comment(stripped):
            idx += 1
            continue
        next_line = lines[idx + 1].strip()
        if "|" in stripped and "|" in next_line and "---" in next_line:
            return idx
        return None
    return None


def _is_inline_comment(line: str) -> bool:
    return line.startswith("<!--") and line.endswith("-->")


def _tiles_share_overlap(prev_tile: TileSlice | None, tile: TileSlice | None) -> tuple[bool, bool]:
    return _dedup_tiles_share_overlap(prev_tile, tile)


def _format_seam_marker(prev_tile: TileSlice, tile: TileSlice) -> str:
    overlap_hash = prev_tile.bottom_overlap_sha256 or tile.top_overlap_sha256 or "unknown"
    parts = [
        "<!-- seam-marker:",
        f"prev=tile_{prev_tile.index:04d}",
        f"curr=tile_{tile.index:04d}",
        f"overlap_hash={overlap_hash}",
    ]
    if prev_tile.seam_bottom_hash and tile.seam_top_hash:
        parts.append(f"seam_hash={prev_tile.seam_bottom_hash}")
    parts.append("-->")
    return " ".join(parts)


def _format_provenance(tile: TileSlice, *, job_id: str | None = None) -> str:
    path = f"artifact/tiles/tile_{tile.index:04d}.png"
    pdf = tile.coordinate_space.startswith("PDF page ")
    parts = [
        f"tile_{tile.index:04d}",
        f"y={tile.source_y_offset}",
        f"height={tile.height}",
        "height_coordinate_space=tile_pixels",
        f"page_number={tile.index + 1}" if pdf else
        f"height_css={tile.height / ((tile.scale_y or tile.scale) * tile.device_scale_factor):.8g}",
        f"sha256={tile.sha256}",
        f"scale={tile.scale:.2f}",
        f"scale_x={tile.scale_x or tile.scale:.8g}",
        f"scale_y={tile.scale_y or tile.scale:.8g}",
        f"dpr={tile.device_scale_factor}",
        "coordinates=pdf_raster" if pdf else "coordinates=css_document",
        f"source_rect={tile.source_rect}",
        f"viewport_y={tile.viewport_y_offset}",
        "page_y=0" if pdf else f"css_y={tile.css_y_offset}",
        f"dpr={tile.device_scale_factor:g}",
        f"crop={tile.source_crop_x},{tile.source_crop_y},{tile.source_crop_width},{tile.source_crop_height}",
        f"overlap_px={tile.overlap_px}",
        f"path={path}",
    ]
    if job_id:
        highlight = _build_highlight_url(job_id=job_id, tile_path=path, start=0, end=tile.height)
        parts.append(f"highlight={highlight}")
    return f"<!-- source: {', '.join(parts)} -->"


def _build_highlight_url(*, job_id: str, tile_path: str, start: int, end: int) -> str:
    start = max(0, start)
    end = max(start + 1, end)
    query = f"tile={quote_plus(tile_path)}&y0={start}&y1={end}"
    return f"/jobs/{job_id}/artifact/highlight?{query}"


_BENIGN_ALNUM_TOKEN_RE = re.compile(
    r"^(?:"
    r"\d+(?:[.,:/-]\d+)*(?:st|nd|rd|th|px|ms|ns|us|s|m|h|d|w|y|yr|yrs|k|b|t|kb|mb|gb|tb|pb|hz|khz|mhz|ghz|fps|dpi|ppi|pt|pc|em|rem|vh|vw|vmin|vmax|deg|rad|x|p|c|f|v|a|mah|wh|kwh|bit|bits|byte|bytes|am|pm)?"
    r"|(?:v|ver|version|q|h|p|s|sec|step|part|ch|fig|tab|col|row|tier|level|lvl|phase|stage|sha|md|utf|iso|rfc|http|ipv|tls|oauth|web|fp|int|uint|bf|float|mp|ec|s3|k8s|i18n|l10n|a11y|x86|arm|b|rc|alpha|beta)\d+(?:[._-]\d+)*"
    r"|0x[0-9a-f]+"
    r"|[0-9a-f]{7,64}"
    r"|[a-z]{1,4}-\d+(?:[._-]\d+)*"
    r")$",
    re.IGNORECASE,
)


def _has_mixed_numeric_token(text: str) -> bool:
    """Return True only when an alphabetic word contains OCR-corrupted inline digits."""
    # Strip inline code spans and markdown links before checking tokens
    cleaned = re.sub(r"`[^`]*`", " ", text)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    for raw_tok in cleaned.split():
        tok = raw_tok.strip(".,;:!?'\"()[]{}*_~<>|/#+-=$%^&")
        if len(tok) < 3:
            continue
        if not (any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok)):
            continue
        if _BENIGN_ALNUM_TOKEN_RE.match(tok):
            continue
        return True
    return False


def _apply_dom_overlays(
    lines: list[str],
    overlay_index: DomOverlayIndex,
    *,
    literal: set[int],
    tile_index: int,
    tile: TileSlice | None = None,
) -> tuple[list[str], list[DomAssistEntry]]:
    updated: list[str] = []
    assists: list[DomAssistEntry] = []
    skip_next = False
    for line_idx, line in enumerate(lines):
        if skip_next:
            skip_next = False
            continue
        # A whole-line DOM replacement loses cell boundaries and may substitute
        # a neighboring cell's number for the screenshot transcription.
        if line_idx in literal or _is_table_row(line):
            updated.append(line)
            continue
        next_line = lines[line_idx + 1] if line_idx + 1 < len(lines) else None
        if line_idx + 1 in literal:
            next_line = None
        reason = _line_issue(line, next_line)
        if reason:
            stripped = line.lstrip("# ").strip()
            normalized = ""
            consume_next = False
            original_text = line.strip()
            if stripped:
                if reason == "hyphen-break" and next_line:
                    suffix = next_line.lstrip()
                    combined = f"{stripped.rstrip('-')} {suffix}".strip()
                    normalized = normalize_heading_text(combined)
                    consume_next = bool(suffix)
                    original_tail = next_line.strip()
                    if original_tail:
                        original_text = f"{original_text} {original_tail}".strip()
                else:
                    if reason == "spaced-letters":
                        stripped_candidate = re.sub(r"\s+", "", stripped)
                        normalized = normalize_heading_text(stripped_candidate)
                    else:
                        normalized = normalize_heading_text(stripped)
            if normalized:
                allow_fuzzy = reason in ("mixed-numeric", "replacement-char", "low-alpha")
                overlay = overlay_index.lookup(
                    normalized,
                    tile=tile,
                    allow_fuzzy=allow_fuzzy,
                )
                if overlay:
                    replacement = _merge_overlay(line, overlay.text)
                    if not consume_next and replacement == line:
                        updated.append(line)
                        continue
                    updated.append(replacement)
                    assists.append(
                        DomAssistEntry(
                            tile_index=tile_index,
                            line=line_idx,
                            reason=reason,
                            dom_text=overlay.text,
                            original_text=original_text,
                        )
                    )
                    if consume_next:
                        skip_next = True
                    continue
        updated.append(line)
    return updated, assists


def _line_issue(line: str, next_line: str | None) -> str | None:
    stripped = line.strip()
    if not stripped:
        return None
    if "\ufffd" in stripped:
        return "replacement-char"
    if _SPACED_LETTERS_RE.search(stripped):
        return "spaced-letters"
    noisy = sum(1 for char in stripped if char in "!?…")
    if noisy >= 3:
        return "punctuation"
    if _has_mixed_numeric_token(stripped):
        return "mixed-numeric"
    alpha = sum(1 for char in stripped if char.isalpha())
    ratio = alpha / max(1, len(stripped))
    if ratio < 0.45 and len(stripped) >= 6:
        return "low-alpha"
    if stripped.endswith("-") and next_line:
        next_token = next_line.lstrip()[:1]
        if next_token.islower():
            return "hyphen-break"
    return None


def _merge_overlay(line: str, dom_text: str) -> str:
    prefix = _extract_markdown_prefix(line)
    return f"{prefix}{dom_text}"


def _extract_markdown_prefix(line: str) -> str:
    for pattern in (
        _HEADING_PREFIX_RE,
        _ORDERED_LIST_PREFIX_RE,
        _UNORDERED_LIST_PREFIX_RE,
        _BLOCKQUOTE_PREFIX_RE,
    ):
        match = pattern.match(line)
        if match:
            return match.group(0)
    whitespace = _LEADING_WS_RE.match(line)
    return whitespace.group(0) if whitespace else ""


def _format_dom_assist_comment(entry: DomAssistEntry) -> str:
    return (
        f"<!-- dom-assist: tile={entry.tile_index}, line={entry.line}, reason={entry.reason}, "
        f"replacement={entry.dom_text!r} -->"
    )


def _format_dedup_comment(result: DeduplicationResult) -> str:
    """Format deduplication event as HTML comment."""
    parts = [
        "overlap-dedup:",
        f"prev=tile_{result.prev_tile_index:04d}",
        f"curr=tile_{result.curr_tile_index:04d}",
        f"removed={result.lines_removed}",
        f"method={result.method}",
    ]
    if result.similarity is not None:
        parts.append(f"similarity={result.similarity:.3f}")
    if result.overlap_hash:
        parts.append(f"hash={result.overlap_hash[:8]}")
    return f"<!-- {' '.join(parts)} -->"
