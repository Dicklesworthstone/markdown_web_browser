"""Stitch OCR chunks into Markdown with provenance + DOM assist markers."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, deque
from dataclasses import dataclass, field, replace
import difflib
from functools import lru_cache, reduce
from heapq import heapify, heappop, heappush
from itertools import accumulate, chain, pairwise
import math
import re
from typing import Any, Iterable, Iterator, Sequence, cast
import unicodedata
from urllib.parse import quote_plus

from app.citations import CODE_CONTINUED
from app.dedup import (
    DeduplicationResult,
    _tiles_share_overlap as _dedup_tiles_share_overlap,
    deduplicate_tile_overlap,
)
from app.dom_links import DomHeading, DomTextOverlay, normalize_heading_text
from app.settings import get_settings
from app.tiler import TileSlice, _require_pyvips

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
# One letter to be seen, the way recognized text is escaped.
_LETTER_RE = re.compile(r"\\\S|&(?:amp|lt|gt|#46|#58|#64);|\S")
_TICKS = frozenset("`'‘’´\"“”*°")  # what backticks are read as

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
        elif (
            end_idx is None
            and all_olmocr_keys
            and keys_seen
            and set(keys_seen) <= _OLMOCR_FRONTMATTER_KEYS
        ):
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
            # The viewport collector truncates at 2000 JavaScript string units.
            # A truncated title could falsely match the start of a longer one.
            if (
                re.search(r"[\x00\ud800-\udfff]", box.text)
                or len(box.text.encode("utf-16-le")) >= 4000
            ):
                continue
            if box.source == "icon":
                continue  # Its text describes the picture and isn't shown.
            by_text.setdefault(" ".join(box.text.split()), []).append(box)
        for text, boxes in by_text.items():
            if text and any(re.fullmatch("h[1-6]", box.source) for box in boxes):
                # Compare escaped text exactly, including punctuation and case.
                # HeadingGuide's lossy normalization is unsuitable for granting
                # heading status to a line of otherwise ordinary prose.
                key = _literal_markdown(text.encode("utf-8"))
                self._boxes.setdefault(key, []).extend(boxes)

    def match(
        self,
        lines: list[str],
        tile: TileSlice | None,
        protected: set[int],
    ) -> dict[int, int]:
        """Return the level of each line that is a heading, by line number."""
        if not self._boxes or tile is None or tile.coordinate_space.startswith("PDF page "):
            return {}
        unique: dict[str, int] = {}
        for index, line in enumerate(lines):
            key = " ".join(line.split())
            if key in self._boxes:
                unique[key] = -1 if key in unique else index

        matches: dict[int, int] = {}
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
            if re.search(r"\s#+$", lines[index]):  # ATX closing hashes would hide visible text.
                continue
            matches[index] = int(box.source[1])
            self._seen.add(id(box))
        return matches


_Rect = tuple[float, float, float, float]  # left, top, right, bottom in tile pixels


@dataclass(frozen=True, slots=True)
class _Mark:
    """A link or code among words, from one letter to another. Spaces don't count."""

    start: int
    end: int
    box: DomTextOverlay
    read: str = ""
    text: str = ""  # of code or a raised link like [9], what the page has if it was misread

    @property
    def reason(self) -> str:
        return "inline-code" if self.box.source == "code" else "note-mark"

    def moved(self, by: int) -> _Mark:
        return replace(self, start=self.start + by, end=self.end + by)


# A mark in a line of Markdown: the number of the line, and where it begins and ends there.
_Marked = tuple[int, int, int, _Mark]


@dataclass(slots=True)
class _Piece:
    """Words of a recognized line that belong to one part of the page."""

    line: int  # numbers of its first and last recognized line
    last: int
    words: list[str]
    spans: list[tuple[float, float]]  # left and right end of each word in tile pixels
    top: float
    bottom: float
    block: DomTextOverlay | None = None
    place: DomTextOverlay | None = None  # a link or something else around it, if it has no block
    item: DomTextOverlay | None = None
    mark: str = ""  # the bullet or number of a list item, as it was read
    level: int = 0  # of a heading
    rows: list[str] | None = None  # of a table
    continued: bool = False  # the table or code began in an earlier tile
    beside: bool = False  # another block was read in the same line
    kept: bool = False  # an earlier tile left these words to this one
    code: str = ""  # a line of code with its indentation
    marks: list[_Mark] = field(default_factory=list)  # links and code in its text
    marked: list[_Marked] = field(default_factory=list)  # the same in the rows of a table
    corrected: list[tuple[str, str]] = field(
        default_factory=list
    )  # words from the page, and what was read

    @property
    def text(self) -> str:
        return " ".join(self.words)

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass(frozen=True, slots=True)
class _Place:
    """A recognized line in CSS pixels of the page."""

    top: float
    bottom: float
    spans: list[tuple[float, float]]
    words: list[str]


@dataclass(slots=True)
class _CodeLine:
    """A line of code of the page that a tile shows whole, and what was read at its place."""

    key: tuple[int, int]  # the element and the number of the line in it
    place: _Rect
    text: str
    read: str  # see ``_plain``
    page: str


def _layout_lines(layout: dict[str, Any]) -> list[_Piece]:
    lines = []
    for number, row in enumerate(layout["lines"]):
        spans = row.get("words")
        lines.append(
            _Piece(
                number,
                number,
                row["text"].split() if spans else [row["text"]],
                [
                    (left, left + width)
                    for left, width, *_ in spans or [[row["left"], row["width"]]]
                ],
                row["top"],
                row["top"] + row["height"],
            )
        )
    return lines


def _page_place(line: _Piece, tile: TileSlice) -> _Place:
    dpr = tile.device_scale_factor
    x, scale_x = tile.source_crop_x / dpr, (tile.scale_x or tile.scale) * dpr
    y, scale_y = tile.source_y_offset, _scale_y(tile)
    return _Place(
        y + line.top / scale_y,
        y + line.bottom / scale_y,
        [(x + left / scale_x, x + right / scale_x) for left, right in line.spans],
        list(line.words),
    )


class _TesseractLayout:
    """Recover headings, lists, tables, code and paragraphs from where the recognized words are.

    A word belongs to the smallest captured element around it. The words stay as they
    were read, except those Tesseract wasn't sure of, see ``_correct_words``. A list's
    bullet, for which it returns some similar sign, is replaced, a table row cut by the
    edge of a tile is left to the tile that shows all of it, or put together from two
    tiles, and a menu that stays on screen is written once.
    """

    def __init__(
        self,
        overlays: Sequence[DomTextOverlay] | None,
        *,
        once: bool,
        job_id: str | None = None,
    ) -> None:
        self._once = once  # whether lines two tiles share are written once
        self._job_id = job_id  # for the comments that tell where text is from
        boxes = [box for box in overlays or () if _page_rect(box)]
        self._order = {
            id(box): number if box.order is None else box.order for number, box in enumerate(boxes)
        }
        self._icons = [box for box in boxes if box.source == "icon"]
        elements = [box for box in boxes if box.source != "icon"]
        self._blocks = [
            box
            for box in elements
            if re.fullmatch(r"h[1-6]|p|li|pre|caption|figcaption|block", box.source)
        ]
        known = set(map(id, self._blocks))
        self._others = [box for box in elements if id(box) not in known]
        self._inline = [
            box
            for box in self._others
            if box.lines and (box.source == "code" or box.source == "a" and box.destination)
        ]
        self._linked: dict[int, int | None] = {}  # link: the element in which it is written
        self._tables = _data_tables(elements)
        self._headings: set[int] = set()
        # What is written of a table: its last row, its header with its marks and the columns without any text.
        self._written: dict[int, tuple[int, list[str], list[_Marked], set[int]]] = {}
        self._owed: dict[int, float] = {}  # table: where the rows left to the next tile begin
        self._joined: dict[
            int, list[DomTextOverlay]
        ] = {}  # table: cells written with the words of two tiles
        self._plain: set[int] = set()  # tables that stay as they were read
        self._read: Counter[tuple[str, str]] = Counter()  # element: how many of its words were read
        self._code: tuple[DomTextOverlay, float] | None = (
            None  # the code written last and where it ended
        )
        self._confirmed: dict[int, bool] = {}  # code: whether what was read agrees with the page
        self._from_page: set[int] = set()  # code with lines from the page in this tile
        self._beside_code: list[
            str
        ] = []  # words in this tile that are in the box of code, but not in the code
        self._unsure: tuple[set[_Span], set[_Span]] = (
            set(),
            set(),
        )  # see _unsure_words: in this tile and in the next
        self._shown_code: set[tuple[int, int]] = set()  # lines of code that earlier tiles have
        self._last: list[_Place] = []  # where the lines are that the last tile showed whole
        self._left = False  # whether the last tile left lines to this one
        self._unfinished: DomTextOverlay | None = None  # the element the last tile showed in part
        self.shared = 0  # number of lines left out of this tile because the last one has them
        self.placed = False  # whether positions told which lines two tiles share

    def plan(
        self,
        texts: list[str],
        layout: dict[str, Any],
        tile: TileSlice,
        before: TileSlice | None,
        after: TileSlice | None,
        following: dict[str, Any] | None = None,
    ) -> tuple[list[_Piece], str] | None:
        """Divide the recognized lines of one tile among the elements of the page.

        ``following`` is the layout of the next tile. Also returns the text left out
        because it stays on screen and an earlier screenshot already had it.
        """
        self.shared, self.placed = 0, False
        self._from_page.clear()
        self._beside_code.clear()
        rows = layout["lines"]
        if not rows or [row["text"] for row in rows] != texts:
            return None
        lines = _layout_lines(layout)
        self._unsure = _unsure_words(layout), _unsure_words(following)
        usual = sorted(row["height"] for row in rows)[len(rows) // 2]
        blocks = self._blocks_in(tile)
        self._drop_icons(lines, blocks, tile)
        self._drop_line_numbers(lines, blocks, tile)
        repeated = self._drop_repeated(lines, blocks, usual)
        self.placed, self._left = self._left, False
        shown = self._read_code(lines, blocks, tile, after, following)
        places = [_page_place(line, tile) for line in lines]
        tables, whole = self._read_tables(lines, blocks, tile, before, after, following)
        self._drop_shared(lines, places, blocks, tile, after, following)
        if self._once:
            self._shown_code.update(key for key, line in shown if line.words)
        areas = [rect for table, _ in self._tables if (rect := _tile_rect(table, tile))]
        pieces: list[_Piece] = []
        for line in lines:
            if table := tables.pop(line.line, None):
                pieces.append(table)
            if line.words:
                pieces.extend(
                    [line] if line.line in whole else _split_line(line, blocks, usual, areas)
                )
        pieces = _attach_marks(pieces, blocks, usual)
        if any(piece.block is None for piece in pieces):
            others = self._blocks_in(tile, self._others)
            for piece in pieces:
                if piece.block is None:
                    x = (piece.spans[0][0] + piece.spans[-1][1]) / 2
                    piece.place = next(
                        (box for rect, box in others if _contains(rect, x, piece.middle)), None
                    )
                    if piece.place and piece.place.cell:
                        piece.block = piece.place  # of a table that only arranges the page
        inline = self._inline_places(tile)
        for piece in pieces:
            if piece.block and piece.block.source != "pre" and piece.rows is None:
                piece.words, piece.corrected = _correct_words(
                    piece.words, piece.spans, piece.block, self._unsure[0]
                )
            if piece.rows is None and not (piece.block and piece.block.source == "pre"):
                piece.marks = _find_marks(piece.words, piece.spans, piece.middle, inline)
            if piece.block and piece.block.source != "pre" and piece.rows is None:
                piece.words = _spaced(
                    piece.words, piece.spans, piece.block, piece.bottom - piece.top
                )
        unfinished = self._goes_on(pieces, tile, after, following)
        pieces = self._join_headings(self._in_page_order(pieces, unfinished), tile)
        rects = {id(box): rect for rect, box in blocks}
        for piece in pieces:
            if piece.block and piece.block.source == "pre" and piece.rows is None:
                piece.code = _code_line(piece, piece.block, rects[id(piece.block)], tile)
        return pieces, repeated

    def _blocks_in(
        self,
        tile: TileSlice,
        among: list[DomTextOverlay] | None = None,
    ) -> list[tuple[_Rect, DomTextOverlay]]:
        """The elements a tile shows, the smallest first and of two with the same size the inner one."""
        blocks = [
            (rect, box)
            for box in (self._blocks if among is None else among)
            if (rect := _tile_rect(box, tile))
            and rect[3] > 0
            and rect[1] < tile.height
            # A menu that stays on screen is elsewhere in every screenshot.
            and (box.seen is None or box.seen[0] <= tile.viewport_y_offset <= box.seen[1])
        ]
        return sorted(
            blocks,
            key=lambda entry: (
                (entry[0][2] - entry[0][0]) * (entry[0][3] - entry[0][1]),
                -self._order[id(entry[1])],
            ),
        )

    def _inline_places(self, tile: TileSlice) -> list[tuple[_Rect, DomTextOverlay, str]]:
        """Where each line of a link or of code in text is in a tile, and its text on the page."""
        return [
            (_code_rect(box, number, rect, tile), box, text)
            for rect, box in self._blocks_in(tile, self._inline)
            for number, (*_, text) in enumerate(box.lines)
        ]

    def _later_lines(
        self,
        tile: TileSlice,
        after: TileSlice | None,
        following: dict[str, Any] | None,
    ) -> list[tuple[_Piece, _Place]]:
        """The lines the next tile shows whole, if it begins before this one ends."""
        if (
            not after
            or not following
            or after.source_y_offset >= tile.source_y_offset + tile.height / _scale_y(tile)
        ):
            return []
        covered = [rect for rect, box in self._blocks_in(after) if box.repeated]
        return [
            (line, _page_place(line, after))
            for line in _layout_lines(following)
            if line.top > 2
            and not any(_contains(rect, line.spans[0][0], line.middle) for rect in covered)
        ]

    def _drop_shared(
        self,
        lines: list[_Piece],
        places: list[_Place],
        blocks: list[tuple[_Rect, DomTextOverlay]],
        tile: TileSlice,
        after: TileSlice | None,
        following: dict[str, Any] | None,
    ) -> None:
        """Write the lines two tiles share once, from the tile that shows them whole."""
        if not self._once:
            return
        end = tile.source_y_offset + tile.height / _scale_y(tile)
        later = [place for _, place in self._later_lines(tile, after, following)]
        titles: list[_Rect] = []
        if after and later:
            titles = [
                rect
                for rect, box in blocks
                if box.source[0] == "h"
                and rect[3] > tile.height
                and _heading_inside_tile(box, after)
            ]
        last, self._last = self._last, []
        for line, place in zip(lines, places, strict=True):
            left, right = (
                place.spans[0][0] if place.spans else 0,
                place.spans[-1][1] if place.spans else 0,
            )
            cut = line.bottom >= tile.height - 2
            title = any(
                _contains(rect, sum(line.spans[0]) / 2, line.middle)
                for rect in titles
                if line.spans
            )
            if (cut or title) and any(
                other.top < place.bottom
                and other.bottom > (place.top if title else end)
                and 2 * (min(other.spans[-1][1], right) - max(other.spans[0][0], left))
                >= right - left
                for other in later
            ):
                self._left = True
                line.words, line.spans = [], []
                continue
            self._last.append(place)
            if not line.words or line.kept:
                continue
            centers = [(start + stop) / 2 for start, stop in _page_place(line, tile).spans]
            for other in last:
                overlap = min(other.bottom, place.bottom) - max(other.top, place.top)
                if not other.words or 2 * overlap < min(
                    other.bottom - other.top, place.bottom - place.top
                ):
                    continue
                if line.top <= 2:  # Only the lower half of the letters is left of it.
                    same = {
                        n
                        for n, x in enumerate(centers)
                        if other.spans[0][0] - 2 <= x <= other.spans[-1][1] + 2
                    }
                else:
                    pairs = {
                        n: next(
                            (
                                k
                                for k, span in enumerate(other.spans)
                                if span[0] - 2 <= x <= span[1] + 2
                            ),
                            None,
                        )
                        for n, x in enumerate(centers)
                    }
                    same = {n for n, k in pairs.items() if k is not None}
                    known = dict.fromkeys(k for k in pairs.values() if k is not None)
                    if not same or not _agree(
                        " ".join(line.words[n] for n in sorted(same)),
                        " ".join(other.words[k] for k in known),
                        0.6,
                    ):
                        continue
                line.words = [word for n, word in enumerate(line.words) if n not in same]
                line.spans = [span for n, span in enumerate(line.spans) if n not in same]
                centers = [x for n, x in enumerate(centers) if n not in same]
                self.placed = True
            self.shared += not line.words

    def _drop_icons(
        self,
        lines: list[_Piece],
        blocks: list[tuple[_Rect, DomTextOverlay]],
        tile: TileSlice,
    ) -> None:
        """Take out the signs that Tesseract returns for small pictures, such as "&" or "fe"."""
        from app.tesseract import recognized_text

        icons = self._blocks_in(tile, self._icons)
        for line in lines if icons else ():
            kept = []
            for index, (word, (left, right)) in enumerate(zip(line.words, line.spans, strict=True)):
                x = (left + right) / 2
                icon = next(
                    (
                        entry
                        for entry in icons
                        if _contains(entry[0], x, line.middle)
                        and right - left <= 1.5 * (entry[0][2] - entry[0][0])
                    ),
                    None,
                )
                if icon and len(recognized_text(word)) <= 3:
                    owner = next(
                        (box for rect, box in blocks if _contains(rect, x, line.middle)), None
                    )
                    if (
                        word
                        not in _literal(f"{icon[1].text} {owner.text if owner else ''}").split()
                    ):
                        continue
                kept.append(index)
            if len(kept) < len(line.words):
                line.words, line.spans = (
                    [line.words[n] for n in kept],
                    [line.spans[n] for n in kept],
                )

    def _drop_line_numbers(
        self,
        lines: list[_Piece],
        blocks: list[tuple[_Rect, DomTextOverlay]],
        tile: TileSlice,
    ) -> None:
        """Take the numbers of the lines out of code, also misread ones. Marks of a comparison stay."""
        from app.tesseract import recognized_text

        scale = (tile.scale_x or tile.scale) * tile.device_scale_factor
        for rect, box in blocks:
            if not box.numbers_until:
                continue
            beside = rect[0], rect[1], rect[0] + box.numbers_until * scale, rect[3]
            for line in lines:
                kept = [
                    index
                    for index, (word, span) in enumerate(zip(line.words, line.spans, strict=True))
                    if not _contains(beside, sum(span) / 2, line.middle)
                    or recognized_text(word) in {"+", "-", "−", "–"}
                ]
                if len(kept) < len(line.words):
                    line.words, line.spans = (
                        [line.words[n] for n in kept],
                        [line.spans[n] for n in kept],
                    )

    def _read_code(
        self,
        lines: list[_Piece],
        blocks: list[tuple[_Rect, DomTextOverlay]],
        tile: TileSlice,
        after: TileSlice | None,
        following: dict[str, Any] | None,
    ) -> list[tuple[tuple[int, int], _Piece]]:
        """Take lines of code from the page if what was read confirms that the picture shows them.

        Tesseract misreads single characters, and it overlooks pale comments and lone brackets.
        Lines that were read as something else stay as they were read. Return the lines this
        tile shows whole, each with a piece that has words of it.
        """
        from app.tesseract import recognized_text

        tables = [rect for table, _ in self._tables if (rect := _tile_rect(table, tile))]
        below = (
            {id(box): rect for rect, box in self._blocks_in(after)}
            if self._once and after and following
            else {}
        )
        below_lines = _layout_lines(following) if below and following else []
        pictures: list[Any] = []

        def is_written(code: _CodeLine, box: DomTextOverlay) -> bool:
            if not pictures:
                pictures.append(_require_pyvips().Image.new_from_buffer(tile.png_bytes, ""))
            return _is_written(pictures[0], code, box, tile)

        shown: list[tuple[tuple[int, int], _Piece]] = []
        for rect, box in blocks:
            if (
                not box.lines
                or box.repeated
                or any(_center_inside(rect, table) for table in tables)
            ):
                continue
            inside = [line for line in lines if rect[1] <= line.middle <= rect[3]]
            rows = [_code_rect(box, number, rect, tile) for number in range(len(box.lines))]
            _settle(inside, rect, rows, [_plain(text) for *_, text in box.lines])
            whole: list[_CodeLine] = []
            for number, (place, (*_, text)) in enumerate(zip(rows, box.lines, strict=True)):
                key = id(box), number
                if place[3] <= 0 or place[1] >= tile.height:
                    continue
                words = _words_at(inside, place)
                read, page = (
                    _plain_words(line.words[n] for line, found in words for n in found),
                    _plain(text),
                )
                if key in self._shown_code:
                    if words:
                        self.shared, self.placed = self.shared + 1, True
                        _take_out(words)
                elif place[1] > 2 and place[3] < tile.height - 2 or read and read == page:
                    whole.append(_CodeLine(key, place, text, read, page))
                elif words and after and (area := below.get(id(box))):
                    there = _code_rect(box, number, area, after)
                    if (
                        there[1] > 2
                        and there[3] < after.height - 2
                        and _words_at(below_lines, there)
                    ):
                        self._left = True
                        _take_out(words)

            # Letters of other scripts are read as any others, so they tell nothing.
            told = [
                (code, _same(code.read, code.page))
                for code in whole
                if code.read
                and not any(letter.isalpha() and not letter.isascii() for letter in code.text)
            ]
            if told:
                total = sum(
                    len(code.read) + min(len(code.read), len(code.page)) for code, _ in told
                )
                self._confirmed[id(box)] = 2 * sum(same for _, same in told) >= 0.7 * total
            elif not any(map(str.isalnum, "".join(text for *_, text in box.lines))):
                self._confirmed[id(box)] = True  # There are only signs.
            others = {
                code.key
                for code, same in told
                if len(code.read) >= 8
                and code.page
                and 2 * same < min(len(code.read), len(code.page))
                or _is_other(code.read, code.page)
            }
            for line in inside if self._confirmed.get(id(box)) else ():
                # Short lines that were read as one, such as brackets, are taken from the page.
                rows_in = [
                    code
                    for code in whole
                    if line.top < (code.place[1] + code.place[3]) / 2 < line.bottom
                ]
                scraps = [
                    n for n, span in enumerate(line.spans) if rect[0] <= sum(span) / 2 <= rect[2]
                ]
                if len(rows_in) > 1 and len(_plain_words(line.words[n] for n in scraps)) < 8:
                    _take_out([(line, scraps)])
            for code in whole:
                place, words = code.place, _words_at(inside, code.place)
                if (
                    not self._confirmed.get(id(box))
                    or code.key in others
                    or not code.text
                    or (
                        # Something of it isn't to be seen, or was overlooked.
                        words and len(code.page) > len(code.read) + 2 and not is_written(code, box)
                    )
                ):
                    shown += [(code.key, line) for line, _ in words]
                    continue
                if words:
                    line = words[0][0]
                    _take_out(words)
                    if not line.words:
                        line.top, line.bottom = place[1], place[3]
                else:
                    middle = (place[1] + place[3]) / 2
                    if any(
                        (place[1] < line.middle < place[3] or line.top < middle < line.bottom)
                        and start < place[2]
                        and end > place[0]
                        for line in lines
                        for start, end in line.spans
                    ) or not is_written(code, box):
                        continue
                    # It goes with the line above it, because it has none of its own.
                    near = min(
                        inside or lines,
                        key=lambda line: (line.middle > place[1], abs(line.middle - place[1])),
                    )
                    line = _Piece(near.line, near.last, [], [], place[1], place[3])
                    lines.append(line)
                index = sum(left < place[0] for left, _ in line.spans)
                line.words.insert(index, _literal_code(code.text))
                line.spans.insert(index, (place[0], place[2]))
                self._from_page.add(id(box))
                shown.append((code.key, line))
            if not self._confirmed.get(id(box), True):
                continue
            # What is on none of its lines isn't part of the code, such as the name of the language,
            # the picture of a button or a bar beside the lines. A line can have a prompt in front.
            for line in inside:
                at = [row for row in rows if row[1] <= line.middle <= row[3]]
                stray = [
                    n
                    for n, span in enumerate(line.spans)
                    if (x := sum(span) / 2)
                    and _contains(rect, x, line.middle)
                    and next(
                        (other for area, other in blocks if _contains(area, x, line.middle)), None
                    )
                    is box
                    and not any(row[0] <= x <= row[2] for row in at)
                ]
                before = [
                    n for n in stray if at and sum(line.spans[n]) / 2 < min(row[0] for row in at)
                ]
                if before and re.search(r"[$#%>❯➜»]$", recognized_text(line.words[before[-1]])):
                    stray = stray[len(before) :]
                self._beside_code += [line.words[n] for n in stray]
                _take_out([(line, stray)])
        return shown

    def _drop_repeated(
        self,
        lines: list[_Piece],
        blocks: list[tuple[_Rect, DomTextOverlay]],
        usual: float,
    ) -> str:
        """Take out what stays on screen and was read in an earlier screenshot. Return its text."""
        found: dict[int, tuple[_Rect, DomTextOverlay, list[tuple[_Piece, int]]]] = {}
        for line in lines:
            around = [entry for entry in blocks if entry[0][1] <= line.middle <= entry[0][3]]
            for index, (left, right) in enumerate(line.spans):
                owner = next(
                    (entry for entry in around if entry[0][0] <= (left + right) / 2 <= entry[0][2]),
                    None,
                )
                if owner:
                    found.setdefault(id(owner[1]), (*owner, []))[2].append((line, index))
        dropped: list[str] = []
        gone: dict[int, set[int]] = {}
        for rect, box, places in found.values():
            words = [line.words[index] for line, index in places]
            key = (box.source, box.text)
            if not box.repeated:
                self._read[key] += len(words)
                continue
            read, shown = " ".join(words), _literal(box.text)
            size = min(len(read), len(shown))
            if 2 * self._read[key] < len(words) or not _agree(read[:size], shown[:size], 0.6):
                continue
            dropped.append(read)
            for line, index in places:
                gone.setdefault(line.line, set()).add(index)
                # The sign in front of a list item goes with it.
                if (
                    index
                    and box.marker not in (None, "none")
                    and _is_mark(line.words[index - 1])
                    and rect[0] - 4 * usual <= line.spans[index - 1][0]
                    and line.spans[index - 1][1] <= rect[0] + 2
                ):
                    gone[line.line].add(index - 1)
        for line in lines:
            if places_gone := gone.get(line.line):
                line.words = [
                    word for index, word in enumerate(line.words) if index not in places_gone
                ]
                line.spans = [
                    span for index, span in enumerate(line.spans) if index not in places_gone
                ]
        return " ".join(dropped)

    def _goes_on(
        self,
        pieces: list[_Piece],
        tile: TileSlice,
        after: TileSlice | None,
        following: dict[str, Any] | None,
    ) -> list[DomTextOverlay]:
        """The elements of which this tile shows one part and the next tile another."""
        if not after or not following:
            return []
        ends: dict[int, float] = {}
        tables: list[tuple[_Rect, DomTextOverlay]] = []
        for piece in pieces:
            if box := piece.block:
                end = tile.source_y_offset + piece.bottom / _scale_y(tile)
                ends[id(box)] = max(end, ends.get(id(box), end))
                if box.source == "table" and (rect := _tile_rect(box, after)):
                    tables.append((rect, box))
        blocks = tables + self._blocks_in(after)
        found: list[DomTextOverlay] = []
        for line in _layout_lines(following):
            middle = after.source_y_offset + line.middle / _scale_y(after)
            for span in line.spans:
                owner = next(
                    (box for rect, box in blocks if _contains(rect, sum(span) / 2, line.middle)),
                    None,
                )
                if owner and middle > ends.get(id(owner), math.inf):
                    found.append(owner)
        return found

    def _in_page_order(
        self, pieces: list[_Piece], unfinished: list[DomTextOverlay]
    ) -> list[_Piece]:
        """Write what stands above in the same column first, and columns in the order of the page.

        Tesseract reads across columns, or puts one of them behind everything else. The widest
        element that goes on in the next tile comes last and is the first one there, so that no
        sidebar stands between its two parts.
        """
        ranks: list[tuple[float, int]] = []
        for number, piece in enumerate(pieces):
            # Text outside of all elements stays behind what was read before it.
            box = piece.block or piece.place
            ranks.append((self._order.get(id(box), ranks[-1][0] if ranks else 0), number))
        lower: list[list[int]] = [[] for _ in pieces]
        above = [0] * len(pieces)
        for index, piece in enumerate(pieces):
            left, right = piece.spans[0][0], piece.spans[-1][1]
            code = piece.block if piece.block and piece.block.source == "pre" else None
            for number, other in enumerate(pieces):
                if (
                    piece.middle < other.top
                    and piece.bottom < other.middle
                    # Code has one column, although its closing brackets stand left of other lines.
                    and (
                        left < other.spans[-1][1]
                        and other.spans[0][0] < right
                        or code
                        and other.block is code
                    )
                ):
                    lower[index].append(number)
                    above[number] += 1
        # A frame with words of its own surrounds other text. It isn't what the edge cuts.
        frames = {
            id(piece.block)
            for index, piece in enumerate(pieces)
            if any(pieces[number].block is not piece.block for number in lower[index])
        }
        first, self._unfinished = (
            self._unfinished,
            max(
                (box for box in unfinished if id(box) not in frames),
                key=lambda box: box.width or 0,
                default=None,
            ),
        )
        for index, piece in enumerate(pieces):
            if piece.block and piece.block is first:
                ranks[index] = -math.inf, index
            elif piece.block and piece.block is self._unfinished:
                ranks[index] = math.inf, index
        # What stands above something comes before it, wherever it is in the page.
        for index in sorted(range(len(pieces)), key=lambda number: -pieces[number].middle):
            ranks[index] = (
                min([ranks[index][0], *(ranks[number][0] for number in lower[index])]),
                index,
            )
        ready = [rank for rank in ranks if not above[rank[1]]]
        heapify(ready)
        result: list[_Piece] = []
        while ready:
            _, index = heappop(ready)
            result.append(pieces[index])
            for number in lower[index]:
                above[number] -= 1
                if not above[number]:
                    heappush(ready, ranks[number])
        return result

    def _join_headings(self, pieces: list[_Piece], tile: TileSlice) -> list[_Piece]:
        result: list[_Piece] = []
        index = 0
        while index < len(pieces):
            piece, box = pieces[index], pieces[index].block
            index += 1
            if (
                box
                and box.source[0] == "h"
                and id(box) not in self._headings
                and _heading_inside_tile(box, tile)
            ):
                end = index
                while end < len(pieces) and pieces[end].block is box:
                    end += 1
                text = reduce(
                    lambda written, part: _next_line(written, part.text, box.text),
                    pieces[index:end],
                    piece.text,
                )
                # ATX closing hashes would hide visible text.
                if _agree(text, _literal(box.text)) and not re.search(r"\s#+$", text):
                    self._headings.add(id(box))
                    marks: list[_Mark] = []
                    letters = 0
                    for part in pieces[index - 1 : end]:
                        marks += [mark.moved(letters) for mark in part.marks]
                        letters += _letters(part.text)
                    piece = replace(
                        piece,
                        last=pieces[end - 1].last,
                        words=[text],
                        level=int(box.source[1]),
                        marks=marks,
                        corrected=[
                            entry for part in pieces[index - 1 : end] for entry in part.corrected
                        ],
                    )
                    index = end
            result.append(piece)
        return result

    def _read_tables(
        self,
        lines: list[_Piece],
        blocks: list[tuple[_Rect, DomTextOverlay]],
        tile: TileSlice,
        before: TileSlice | None,
        after: TileSlice | None,
        following: dict[str, Any] | None,
    ) -> tuple[dict[int, _Piece], set[int]]:
        """Take the words of tables out of the lines. Return the tables by the line they
        begin in, and the lines of tables that can't be read and stay as they are."""
        result: dict[int, _Piece] = {}
        unread: set[int] = set()
        for table, grid in self._tables:
            area = _tile_rect(table, tile)
            if area is None or area[3] <= 0 or area[1] >= tile.height:
                continue
            # An earlier tile already wrote what this one shows of these cells.
            done = [
                rect for box in self._joined.get(id(table), ()) if (rect := _tile_rect(box, tile))
            ]
            for line in lines if done else ():
                new = [
                    n
                    for n, (left, right) in enumerate(line.spans)
                    if not any(_contains(rect, (left + right) / 2, line.middle) for rect in done)
                ]
                line.words, line.spans = [line.words[n] for n in new], [line.spans[n] for n in new]
            captions = [
                rect
                for rect, box in blocks
                if box.source == "caption" and _center_inside(rect, area)
            ]
            inside: list[tuple[_Piece, list[bool]]] = []
            for line in lines:
                hits = [
                    _contains(area, (left + right) / 2, line.middle)
                    and not any(
                        _contains(rect, (left + right) / 2, line.middle) for rect in captions
                    )
                    for left, right in line.spans
                ]
                if any(hits):
                    inside.append((line, hits))
            if not inside:
                continue
            owed = self._owed.pop(id(table), None)
            piece = None
            if id(table) not in self._plain and inside[0][0].line not in result:
                piece = self._read_table(
                    table,
                    grid,
                    [
                        replace(
                            line,
                            words=[word for word, hit in zip(line.words, hits, strict=True) if hit],
                            spans=[span for span, hit in zip(line.spans, hits, strict=True) if hit],
                        )
                        for line, hits in inside
                    ],
                    tile,
                    before,
                    after,
                    following,
                )
                # Its frame can begin above the first row.
                rows = [
                    rect[1]
                    for _, row in grid
                    for box in row
                    if box and (rect := _tile_rect(box, tile))
                ]
                top = min(rows, default=area[1]) / _scale_y(tile) + tile.source_y_offset
                if (
                    piece is None
                    and owed is None
                    and id(table) not in self._written
                    and after
                    and after.source_y_offset <= top + 1
                ):
                    # Letters cut in half are misread. The next tile shows all of what this one does.
                    self._owed[id(table)] = top
                    piece = replace(
                        inside[0][0],
                        last=inside[-1][0].line,
                        block=table,
                        bottom=inside[-1][0].bottom,
                        spans=[(area[0], area[2])],
                        rows=[],
                    )
            if piece:
                result[piece.line] = piece
                for line, hits in inside:
                    line.words = [
                        word for word, hit in zip(line.words, hits, strict=True) if not hit
                    ]
                    line.spans = [
                        span for span, hit in zip(line.spans, hits, strict=True) if not hit
                    ]
                continue
            self._plain.add(id(table))
            self._owed.pop(id(table), None)
            for line, hits in inside:
                line.kept = (
                    owed is not None and line.middle / _scale_y(tile) + tile.source_y_offset >= owed
                )
                if all(hits):
                    unread.add(line.line)
        return result, unread

    def _two_parts(
        self,
        lines: list[_Piece],
        later: list[tuple[_Piece, _Place]],
        tile: TileSlice,
    ) -> tuple[list[_Piece], list[_Piece]]:
        """Divide what this tile and the next one read, so that each word is in one of them.

        A line cut by the edge of this tile is left to the next one.
        """

        def covers(place: _Place, span: tuple[float, float]) -> bool:
            return any(left - 2 <= sum(span) / 2 <= right + 2 for left, right in place.spans)

        def without(line: _Piece, place: _Place, others: list[_Place]) -> _Piece:
            rest = [
                n
                for n, span in enumerate(place.spans)
                if not any(covers(other, span) for other in others)
            ]
            return replace(
                line, words=[line.words[n] for n in rest], spans=[line.spans[n] for n in rest]
            )

        end = tile.source_y_offset + tile.height / _scale_y(tile)
        own: list[_Piece] = []
        for line in lines:
            place = _page_place(line, tile)
            own.append(
                without(
                    line,
                    place,
                    [other for _, other in later if other.top < place.bottom and other.bottom > end]
                    if line.bottom >= tile.height - 2
                    else [],
                )
            )
        known = [_page_place(line, tile) for line in own]
        return own, [
            without(
                line,
                place,
                [
                    other
                    for other in known
                    if 2 * (min(other.bottom, place.bottom) - max(other.top, place.top))
                    >= min(other.bottom - other.top, place.bottom - place.top)
                ],
            )
            for line, place in later
        ]

    def _read_table(
        self,
        table: DomTextOverlay,
        grid: list[tuple[int, list[DomTextOverlay | None]]],
        lines: list[_Piece],
        tile: TileSlice,
        before: TileSlice | None,
        after: TileSlice | None,
        following: dict[str, Any] | None,
    ) -> _Piece | None:
        """Put each word into the cell around it, or return None if the table can't be read."""
        rects = {
            id(box): rect
            for _, row in grid
            for box in row
            if box and (rect := _tile_rect(box, tile))
        }

        def shows(other: TileSlice | None, rect: _Rect) -> bool:
            if other is None:
                return False
            top, bottom = (
                value / _scale_y(tile) + tile.source_y_offset for value in (rect[1], rect[3])
            )
            return (
                other.source_y_offset <= top + 1
                and bottom - 1 <= other.source_y_offset + other.height / _scale_y(other)
            )

        # Cells that begin in this tile and end in the next one, which doesn't show all of them.
        own, below = lines, []
        joined: dict[int, tuple[DomTextOverlay, _Rect]] = {}
        if after and self._once and (later := self._later_lines(tile, after, following)):
            joined = {
                id(box): (box, rect)
                for _, row in grid
                for box in row
                if box
                and (here := rects.get(id(box)))
                and -1 <= here[1] < tile.height < here[3] - 1
                and not shows(after, here)
                and (rect := _tile_rect(box, after))
                and rect[3] <= after.height + 1
            }
            if joined:
                own, below = self._two_parts(lines, later, tile)
        visible = {
            key: rect for key, rect in rects.items() if rect[3] > 0 and rect[1] < tile.height
        }
        usual = sorted(line.bottom - line.top for line in lines)[len(lines) // 2]
        boxes_by_key = {id(box): box for _, row in grid for box in row if box}

        marks: dict[tuple[int, int], list[_Mark]] = {}  # by tile and cell
        corrected: list[tuple[str, str]] = []

        def by_cell(
            lines: list[_Piece],
            places: dict[int, _Rect],
            source: TileSlice,
        ) -> tuple[dict[int, list[str]], bool]:
            """The words of each cell, and whether all words are in one."""
            found: dict[int, tuple[list[str], list[tuple[float, float]]]] = {}
            everything = True
            inline = self._inline_places(source) if lines else []
            unsure = self._unsure[source is not tile]
            # Tesseract can return the lower line of a cell first, and a line in two parts.
            ordered: list[list[_Piece]] = []
            for line in sorted(lines, key=lambda line: line.middle):
                if ordered and 2 * (line.middle - ordered[-1][0].middle) < line.bottom - line.top:
                    ordered[-1].append(line)
                else:
                    ordered.append([line])
            for line in (
                line for row in ordered for line in sorted(row, key=lambda line: line.spans[:1])
            ):
                edge = (line.bottom - line.top) / 2
                here: dict[int, tuple[list[str], list[tuple[float, float]]]] = {}
                for word, (left, right) in zip(line.words, line.spans, strict=True):
                    key = next(
                        (
                            key
                            for key, rect in places.items()
                            if _contains(rect, (left + right) / 2, line.middle)
                        ),
                        None,
                    )
                    if key is None:
                        everything = False
                    elif (
                        word != r"\|" or min(left - places[key][0], places[key][2] - right) >= edge
                    ):
                        # Otherwise it is the line between two cells.
                        words, spans = here.setdefault(key, ([], []))
                        words.append(word)
                        spans.append((left, right))
                for key, (words, spans) in here.items():
                    words, changed = _correct_words(words, spans, boxes_by_key[key], unsure)
                    corrected.extend(changed)
                    read_words, read_spans = found.setdefault(key, ([], []))
                    letters = _letters("".join(read_words))
                    marks.setdefault((source.index, key), []).extend(
                        mark.moved(letters)
                        for mark in _find_marks(words, spans, line.middle, inline)
                    )
                    read_words += words
                    read_spans += spans
            return {
                key: _spaced(*entry, boxes_by_key[key], usual) for key, entry in found.items()
            }, everything

        read, complete = by_cell(own, visible, tile)
        if not complete:
            return None
        rest, _ = by_cell(below, {key: rect for key, (_, rect) in joined.items()}, after or tile)
        words = Counter(
            word.replace("\\", "")
            for part in (read, rest)
            for cell in part.values()
            for word in cell
        )
        shown = Counter(
            word.replace("\\", "")
            for key, box in boxes_by_key.items()
            if key in read or key in rest
            for word in _literal(box.text).split()
        )
        if 2 * (words & shown).total() < words.total():
            return None  # The page moved between its picture and its text.

        columns = range(len(grid[0][1]))
        written, header, titles, empty = self._written.get(
            id(table),
            (
                -1,
                [],
                [],
                {
                    column
                    for column in columns
                    if not any(
                        box and (box.text or id(box) in read)
                        for _, row in grid
                        for box in (row[column],)
                    )
                },
            ),
        )
        if len(columns) - len(empty) < 2 or any(
            box and id(box) in read
            for _, row in grid
            for column, box in enumerate(row)
            if column in empty
        ):
            return None
        continued = bool(header)
        result: list[str] = []
        marked: list[_Marked] = []
        done: list[DomTextOverlay] = []
        owed: float | None = None
        for number, row in grid:
            boxes = [(box, rects[id(box)]) for box in row if box and id(box) in rects]
            single = [rect for box, rect in boxes if box.cell and box.cell[3] == 1] or [
                rect for _, rect in boxes
            ]
            if not single or not any(id(box) in read or id(box) in rest for box, _ in boxes):
                continue
            band = (0, min(rect[1] for rect in single), 0, max(rect[3] for rect in single))
            if number <= written or band[1] < -1 - _scale_y(tile):
                # The last tile has these words, unless a tall cell only ends here.
                if any(id(box) in read and not shows(before, rect) for box, rect in boxes):
                    return None
                continue
            both = [box for box, _ in boxes if id(box) in joined]
            if band[3] > tile.height + 1 and not both:
                if not shows(after, band):
                    return None
                if owed is None:
                    owed = band[1] / _scale_y(tile) + tile.source_y_offset
                continue
            width = len(columns) - len(empty)
            values = "|"
            inside: list[tuple[int, int, _Mark]] = []
            source = tile
            for box in (box for column, box in enumerate(row) if column not in empty):
                for other, found in ((tile, read), (after, rest)):
                    if box and other and id(box) in found:
                        # Each word stays with the picture that shows it.
                        values += " " + (
                            ""
                            if other is source
                            else _format_provenance(other, job_id=self._job_id)
                        )
                        text, places = _place_marks(
                            " ".join(found[id(box)]), marks[other.index, id(box)]
                        )
                        inside += [
                            (len(values) + start, len(values) + end, mark)
                            for start, end, mark in places
                        ]
                        values += text
                        source = other
                values += " |" if values[-1] != "|" else "  |"
            if source is not tile:
                values = (
                    values.removesuffix(" |") + _format_provenance(tile, job_id=self._job_id) + " |"
                )
            written = number
            done += both
            if not header:
                titled = number == grid[0][0] and all(
                    box is None or box.source == "th" for box in row
                )
                if titled and both:
                    return None  # The next tile repeats the header without any marks.
                header = [values if titled else "|" + "  |" * width, "|" + " --- |" * width]
                if titled:
                    titles = [(0, *place) for place in inside]
                    continue
            marked += [(len(header) + len(result), *place) for place in inside]
            result.append(values)
        if not result and not continued and owed is None:
            return None  # a title without any rows
        if owed is not None:
            self._owed[id(table)] = owed
        if header:
            self._written[id(table)] = (written, header, titles, empty)
        self._joined.setdefault(id(table), []).extend(done)
        new = bool(result) or (bool(header) and not continued)
        return replace(
            lines[0],
            last=lines[-1].line,
            block=table,
            bottom=max(line.bottom for line in lines),
            spans=[
                (min(line.spans[0][0] for line in lines), max(line.spans[-1][1] for line in lines))
            ],
            rows=[*header, *result] if new else [],
            continued=continued,
            kept=new,
            marked=[*titles, *marked] if new else [],
            corrected=corrected if new else [],
        )

    def _join_code(self, pieces: list[_Piece], tile: TileSlice) -> list[_Piece]:
        """Make one fenced block of the lines of the same code.

        Code that goes on below other text, mostly in the next tile, gets a block of its own there.
        It is marked as continued if it belongs to the block of code written last.
        """
        scale_y = _scale_y(tile)
        result: list[_Piece] = []
        index = 0
        while index < len(pieces):
            piece = pieces[index]
            box = piece.block
            index += 1
            if not piece.code or box is None:
                result.append(piece)
                continue
            lines = [piece]
            while index < len(pieces) and pieces[index].block is box and pieces[index].code:
                lines.append(pieces[index])
                index += 1
            rows: list[str] = []
            continued = self._code is not None and self._code[0] is box
            for line in lines:
                y = tile.source_y_offset + line.middle / scale_y
                # The browser can have broken it into several where its box ends.
                rest = max(0.0, (line.bottom - line.top) / scale_y - box.line_height) / 2
                if self._code and self._code[0] is box and box.line_height > 0:
                    rows += [""] * min(
                        3, max(0, round((y - rest - self._code[1]) / box.line_height) - 1)
                    )
                rows.append(line.code)
                self._code = box, y + rest
            longest = max((len(run) for row in rows for run in re.findall("`+", row)), default=0)
            fence = "`" * max(3, longest + 1)
            result.append(
                replace(
                    piece,
                    last=lines[-1].last,
                    rows=[fence + box.language, *rows, fence],
                    continued=continued,
                )
            )
        return result

    def render(
        self,
        pieces: list[_Piece],
        numbers: list[int],
        removed: int,
        tile: TileSlice,
        repeated: str = "",
    ) -> tuple[list[str], list[DomAssistEntry], bool, list[_Marked]]:
        """Write the pieces as Markdown without the first ``removed`` lines, which the last tile has.

        ``numbers`` tells where each recognized line is in the raw text with its blank lines,
        and ``repeated`` is the text an earlier screenshot already had. Also returns whether a
        table goes on here, and where links and code are.
        """
        from app.tesseract import escape_line_starts

        output: list[str] = []
        assists: list[DomAssistEntry] = []
        indents: dict[int, int] = {}  # list item: where its text begins
        items: list[DomTextOverlay] = []
        previous: _Piece | None = None
        continued = False
        marked: list[_Marked] = []

        def write(lines: list[str], *, blank: bool, reason: str = "") -> None:
            if blank and output:
                output.append("")
            if reason:
                assists.append(
                    DomAssistEntry(tile.index, len(output), reason, lines[0], piece.text)
                )
            output.extend(lines)

        rest = [piece for piece in pieces if piece.kept or numbers[piece.last] >= removed]
        # A link around several paragraphs is written once, at the heading if there is one.
        titles = {
            id(mark.box): id(piece.block) for piece in rest if piece.level for mark in piece.marks
        }

        def is_written_here(mark: _Mark) -> bool:
            if mark.box.source != "a":
                return True
            if piece.level and mark.box.before is None and (mark.box.href or "").startswith("#"):
                return False  # Headings often lead to themselves.
            here = id(piece.block) if piece.block else None
            return self._linked.setdefault(id(mark.box), titles.get(id(mark.box), here)) == here

        for piece in self._join_code(rest, tile):
            item, in_list = piece.item, bool(items)
            step = numbers[piece.line] - numbers[previous.last] if previous else 1
            gap = (
                bool(previous)
                and _breaks_between(previous, piece, tile) == 2
                or (not 0 <= step <= 1 and not (previous and _same_paragraph(previous, piece)))
            )
            entry = _list_item(piece) if item and id(item) not in indents else None
            if piece.code and piece.rows:
                if item and entry:
                    indents[id(item)] = max(
                        (indents[id(box)] for box in items if _surrounds(box, item)), default=0
                    )
                    items.append(item)
                elif not item or id(item) not in indents:
                    indents, items = {}, []
                indent = indents.get(id(item), 0)
                rows = [" " * indent + row if row else "" for row in piece.rows]
                if item and entry:
                    rows = [
                        rows[0][:indent] + entry[0] + rows[0][indent:],
                        *(" " * len(entry[0]) + row if row else "" for row in rows[1:]),
                    ]
                    indents[id(item)] += len(entry[0].partition("[")[0])
                if piece.continued:
                    write([CODE_CONTINUED], blank=True)
                write(
                    rows,
                    blank=True,
                    reason="code-text" if id(piece.block) in self._from_page else "code",
                )
            elif piece.rows is not None or piece.level:
                if piece.rows:
                    continued = continued or (piece.continued and not output)
                    write(piece.rows, blank=True, reason="table")
                    first = len(output) - len(piece.rows)
                    marked += [
                        (first + row, start, end, mark)
                        for row, start, end, mark in piece.marked
                        if is_written_here(mark)
                    ]
                    assists += [
                        DomAssistEntry(tile.index, first + row, mark.reason, mark.text, mark.read)
                        for row, _, _, mark in piece.marked
                        if mark.text
                    ]
                elif piece.level:
                    write(
                        [f"{'#' * piece.level} {piece.text}"],
                        blank=True,
                        reason=f"heading-h{piece.level}",
                    )
                indents, items = {}, []
            elif item and entry:
                indent = max(
                    (indents[id(box)] for box in items if _surrounds(box, item)), default=0
                )
                write(
                    [" " * indent + entry[0] + escape_line_starts(entry[1])],
                    blank=not in_list,
                    reason="" if in_list else "list",
                )
                indents[id(item)] = indent + len(
                    entry[0].partition("[")[0]
                )  # a checkbox is already content
                items.append(item)
            elif (
                previous
                and output
                and previous.rows is None
                and not previous.level
                and (joined := _continue_line(output[-1], previous, piece, tile))
            ):
                if not joined.startswith(output[-1]):
                    # The hyphen at the end of the line is gone.
                    marked = [
                        (
                            line,
                            start,
                            min(end, len(output[-1]) - 1) if line == len(output) - 1 else end,
                            mark,
                        )
                        for line, start, end, mark in marked
                    ]
                output[-1] = joined
            else:
                text = escape_line_starts(f"{piece.mark} {piece.text}".strip())
                same = previous is not None and previous.block is piece.block
                if item and id(item) in indents:
                    write(
                        [" " * indents[id(item)] + text],
                        blank=gap
                        or bool(previous and (previous.item is not item or previous.rows)),
                    )
                else:
                    blocks = {
                        box.source
                        for box in (piece.block, previous.block if previous else None)
                        if box
                    }
                    beside = piece.beside or bool(previous and previous.beside)
                    write(
                        [text],
                        blank=bool(
                            in_list
                            or gap
                            or (previous and (previous.level or previous.rows))
                            or (
                                not same
                                and (
                                    beside
                                    or (len(blocks) > 1 or blocks == {"p"})
                                    and piece.block
                                    and previous
                                    and previous.block
                                )
                            )
                        ),
                    )
                    indents, items = {}, []
            assists += [
                DomAssistEntry(tile.index, max(0, len(output) - 1), "word", page, read)
                for page, read in piece.corrected
            ]
            if piece.marks and piece.rows is None:
                output[-1], places = _place_marks(
                    output[-1],
                    list(filter(is_written_here, piece.marks)),
                    # Only the end of the line is this piece. A list item can have its number in it.
                    _letters(piece.text),
                    _letters(entry[1]) if item and entry else None,
                )
                marked += [(len(output) - 1, *place) for place in places]
                assists += [
                    DomAssistEntry(tile.index, len(output) - 1, mark.reason, mark.text, mark.read)
                    for _, _, mark in places
                    if mark.text
                ]
            previous = piece
        if any(piece.beside for piece in pieces):
            assists.append(
                DomAssistEntry(tile.index, 0, "columns", output[0] if output else "", "")
            )
        if repeated:
            assists.append(
                DomAssistEntry(tile.index, 0, "repeated", repeated[:500], repeated[:500])
            )
        if beside := " ".join(self._beside_code)[:500]:
            assists.append(DomAssistEntry(tile.index, 0, "beside-code", "", beside))
        return output, assists, continued, marked


def _letters(text: str) -> int:
    return sum(not letter.isspace() for letter in text)


def _find_marks(
    words: list[str],
    spans: list[tuple[float, float]],
    middle: float,
    places: list[tuple[_Rect, DomTextOverlay, str]],
) -> list[_Mark]:
    """The links and the code of the page that the words of a line belong to.

    Nothing is marked where other words were read than the page has there. Misread code is
    taken from the page under the same conditions as lines of code.
    """
    from app.tesseract import recognized_text

    marks = _find_notes(
        words, spans, middle, [entry for entry in places if entry[1].before is not None]
    )
    for (left, top, right, bottom), box, text in places:
        # A line can be read together with something taller, but its neighbors are farther away.
        if abs(2 * middle - top - bottom) > 1.5 * (bottom - top) or box.before is not None:
            continue
        whole, page = " ".join(text.split()), "".join(text.split())
        shared = [min(end, right) - max(start, left) for start, end in spans]
        hits = [
            n
            for n, (start, end) in enumerate(spans)
            if 2 * shared[n] >= min(end - start, right - left) > 0
        ]
        if not hits or box.source == "a" and not any(map(str.isalnum, page)):
            continue
        # The end of it can be in the same word as what follows.
        around = [n for n, width in enumerate(shared) if width > 5 or n in hits]
        if around != hits and page in recognized_text("".join(words[around[0] : around[-1] + 1])):
            hits = around
        letters = _LETTER_RE.findall("".join(words[hits[0] : hits[-1] + 1]))
        read = "".join(map(recognized_text, letters))
        found = [match.start() for match in re.finditer(f"(?={re.escape(page)})", read)]
        if found:
            # A short name can also be part of the word before it.
            area = spans[hits[0]][0], spans[hits[-1]][1]
            share = (left - area[0]) / max(1.0, area[1] - area[0]) * len(read)
            first = min(found, key=lambda start: abs(start - share))
            last = first + len(page)
        else:
            same = [
                block
                for block in difflib.SequenceMatcher(
                    None, read, page, autojunk=False
                ).get_matching_blocks()
                if block.size
            ]
            if not same:
                continue
            first = max(0, same[0].a - same[0].b)
            last = min(len(read), same[-1].a + len(page) - same[-1].b)
        code, plain = box.source == "code", _plain(page)
        # Other scripts and signs have no plain letters.
        a, b = (
            (_plain(read[first:last]), plain)
            if plain
            else (read[first:last].casefold(), page.casefold())
        )
        agreeing = sum(
            block.size
            for block in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks()
        )
        # A wide space can divide the line into two.
        here = recognized_text(" ".join(words[hits[0] : hits[-1] + 1]))
        part = here != whole and f" {here} " in f" {whole} "
        if part:
            first, last = 0, len(read)
        elif agreeing < 0.6 * max(len(a), len(b)):
            continue
        other = ""
        nearby = recognized_text("".join(words[max(0, hits[0] - 1) : hits[-1] + 2]))
        if (
            code
            and plain
            and not part
            and hits == around
            and page not in nearby
            and (agreeing >= 0.7 * len(a) and len(b) <= len(a) + 2 and not _is_other(a, b))
        ):
            other = whole
        if box.ticks and first and last < len(read) and {read[first - 1], read[last]} <= _TICKS:
            inside = (
                whole if read[first:last] == page else read[first:last] if len(hits) == 1 else ""
            )
            if other := other or inside:
                first, last = first - 1, last + 1
        before = sum(map(_letters, words[: hits[0]]))
        start, end = (before + sum(map(len, letters[:n])) for n in (first, last))
        marks.append(_Mark(start, end, box, read[first:last], other))
    return marks


def _find_notes(
    words: list[str],
    spans: list[tuple[float, float]],
    middle: float,
    places: list[tuple[_Rect, DomTextOverlay, str]],
) -> list[_Mark]:
    """Small raised links like [9] in a line. Tesseract returns some signs for them, mostly in one word with the text.

    The word before tells which signs these are. They are replaced by the marks of the page.
    """
    from app.tesseract import recognized_text

    marks: list[_Mark] = []
    runs: list[list[tuple[_Rect, DomTextOverlay, str]]] = []
    for entry in sorted(places, key=lambda entry: entry[0][0]):
        (left, top, right, bottom), _, _ = entry
        if abs(2 * middle - top - bottom) > 2 * (bottom - top):
            continue
        if runs and abs(left - runs[-1][-1][0][2]) <= 5:
            runs[-1].append(entry)
        else:
            runs.append([entry])
    for run in runs:
        (left, top, _, bottom), box, _ = run[0]
        right = run[-1][0][2]
        hits = [n for n, (start, end) in enumerate(spans) if min(end, right) - max(start, left) > 5]
        if not hits:
            continue
        letters = _LETTER_RE.findall("".join(words[hits[0] : hits[-1] + 1]))
        read = "".join(map(recognized_text, letters))
        # A word that begins a few pixels before the mark is still the mark alone.
        lead = (box.before or "") if spans[hits[0]][0] < left - (bottom - top) / 3 else ""
        first, last = 0, len(read)
        if lead:
            begin = (
                [letter.lower() for letter in read[: len(lead) + 2]],
                [letter.lower() for letter in lead],
            )
            same = [
                block
                for block in difflib.SequenceMatcher(
                    None, *begin, autojunk=False
                ).get_matching_blocks()
                if block.size
            ]
            if sum(block.size for block in same) < 0.7 * len(lead):
                continue
            first = same[-1].a + len(lead) - same[-1].b
        texts = ["".join(text.split()) for *_, text in run]
        exact = read.startswith("".join(texts), first)
        if not exact and (beyond := spans[hits[-1]][1] - right) > 5:
            if beyond > bottom - top or read[-1] not in ".,;:)":
                continue
            last -= 1
        if exact:
            edges = list(accumulate(map(len, texts), initial=first))
        elif len(run) <= last - first <= 2 * sum(map(len, texts)) + 2:
            edges = [first + (last - first) * n // len(run) for n in range(len(run) + 1)]
        else:
            continue
        before = sum(map(_letters, words[: hits[0]]))
        for (_, box, text), begin, end in zip(run, edges, edges[1:]):
            marks.append(
                _Mark(
                    before + sum(map(len, letters[:begin])),
                    before + sum(map(len, letters[:end])),
                    box,
                    read[begin:end],
                    "" if exact else " ".join(text.split()),
                )
            )
    return marks


def _place_marks(
    line: str,
    marks: list[_Mark],
    letters: int | None = None,
    shown: int | None = None,
) -> tuple[str, list[tuple[int, int, _Mark]]]:
    """Find marks in a line that ends with their text of ``letters`` letters.

    Only the last ``shown`` of these are in it. Misread code is replaced.
    """
    places = [number for number, letter in enumerate(line) if not letter.isspace()]
    before = len(places) - letters if letters is not None else 0
    least = max(before, 0) if shown is None else max(0, len(places) - shown)
    result: list[tuple[int, int, _Mark]] = []
    moved = replaced = 0
    # What surrounds something else comes first, a link before code of the same length.
    for mark in sorted(marks, key=lambda mark: (mark.start, -mark.end, mark.box.source)):
        first, last = max(least, before + mark.start), min(len(places), before + mark.end)
        if first >= last or first < replaced:
            continue
        start, end = places[first] + moved, places[last - 1] + 1 + moved
        if mark.text:
            text = _literal(mark.text)
            line = line[:start] + text + line[end:]
            by = len(text) - (end - start)
            # A link around the code grows with it.
            result = [
                (left, right + by if right >= end else right, other)
                for left, right, other in result
            ]
            moved, replaced, end = moved + by, last, end + by
        result.append((start, end, mark))
    return line, result


def _format_inline(lines: list[str], marked: list[_Marked], begins: dict[int, int]) -> str:
    """Tell where links and code are in the text, counted from the end of this comment.

    They aren't written into the text itself, where a sentence with a link could no longer be
    found or quoted whole. ``write_inline`` does that for readers. ``begins`` tells where the
    lines begin.
    """
    Span = tuple[int, int]  # from the end of the comment
    spans: dict[int, list[Span]] = {}
    boxes: dict[int, DomTextOverlay] = {}
    for number, start, end, mark in sorted(marked, key=lambda entry: entry[:3]):
        if number not in begins or start >= end:
            continue
        boxes[id(mark.box)] = mark.box
        found, begin = spans.setdefault(id(mark.box), []), begins[number]
        last = found[-1][1] - begin if found else -1
        if last >= 0 and re.fullmatch(r"-?\s*", lines[number][last:start]):
            found[-1] = (
                found[-1][0],
                begin + max(last, end),
            )  # It went on in the next line of the picture.
        else:
            found.append((begin + start, begin + end))

    def apart(source: str) -> dict[Span, str]:
        result: dict[Span, str] = {}
        behind = 0
        for (start, end), box in sorted(
            (span, key) for key, found in spans.items() for span in found
        ):
            if boxes[box].source == source and start >= behind:
                result[start, end] = boxes[box].destination if source == "a" else "code"
                behind = end
        return result

    def around(outer: Span, inner: Span) -> bool:
        return outer[0] <= inner[0] and inner[1] <= outer[1]

    links, codes = apart("a"), apart("code")
    # Markdown can have code within a link, but no link within code.
    links = {
        link: to
        for link, to in links.items()
        if not any(around(code, link) and code != link for code in codes)
    }
    codes = {
        code: to
        for code, to in codes.items()
        if all(around(link, code) or code[1] <= link[0] or link[1] <= code[0] for link in links)
    }
    entries = sorted(
        [*links.items(), *codes.items()],
        key=lambda entry: (entry[0][0], -entry[0][1], entry[1] == "code"),
    )
    return (
        f"<!-- inline: {' '.join(f'{start}+{end - start}={to}' for (start, end), to in entries)} -->"
        if entries
        else ""
    )


def _letters_in_latin(text: str) -> int:
    """About how long a text would be in Latin letters. Chinese says the same with a third of them."""
    from app.tesseract import _HANGUL, _WIDE

    return len(text) + 2 * len(_WIDE.findall(text)) + len(_HANGUL.findall(text))


def _split_line(
    line: _Piece,
    blocks: list[tuple[_Rect, DomTextOverlay]],
    usual: float,
    tables: Sequence[_Rect] = (),
) -> list[_Piece]:
    """Divide a recognized line where another block of the page begins."""
    size = max(usual, line.bottom - line.top)
    around = [entry for entry in blocks if entry[0][1] <= line.middle <= entry[0][3]]
    Owner = tuple[_Rect, DomTextOverlay] | None
    centers = [(left + right) / 2 for left, right in line.spans]
    # The box of a paragraph also covers a table that floats beside its lines.
    floating = [
        next((area for area in tables if _contains(area, x, line.middle)), None) for x in centers
    ]
    owners: list[Owner] = [
        next(
            (
                e
                for e in around
                if e[0][0] <= x <= e[0][2] and (area is None or _center_inside(e[0], area))
            ),
            None,
        )
        for x, area in zip(centers, floating, strict=True)
    ]
    items: list[Owner] = [
        next((e for e in around if e[1].source == "li" and e[0][0] <= x <= e[0][2]), None)
        for x in centers
    ]

    def separate(first: Owner, second: Owner, gap: float) -> bool:
        if first is second or (first and second and first[1] is second[1]):
            return False
        if any(owner and owner[1].source[0] == "h" for owner in (first, second)):
            return True
        if second is None and first and first[1].source == "pre":
            return False  # A long line of code can leave its box.
        if any(owner and owner[1].source == "pre" for owner in (first, second)):
            return True
        if (
            not first
            or not second
            or (first[0][2] > second[0][0] + 2 and second[0][2] > first[0][0] + 2)
        ):
            return False
        # Short entries of a menu, a row of facts or a footnote and its number read well in
        # one line. Two paragraphs don't, nor does a menu beside an article: these are far
        # apart in the page as well.
        apart = abs((first[1].order or 0) - (second[1].order or 0))
        shorter, longer = sorted(
            (_letters_in_latin(first[1].text), _letters_in_latin(second[1].text))
        )
        return (
            max(first[0][3] - first[0][1], second[0][3] - second[0][1]) > 2.8 * size
            or shorter > 60
            or (longer > 60 and apart > 4)
            or (gap > 3 * usual and apart > 40)
        )

    pieces: list[_Piece] = []
    owner: Owner = None
    mark = ""
    for index, word in enumerate(line.words):
        item = items[index + 1] if index + 1 < len(items) else None
        if (
            item
            and item[1].marker not in (None, "none")
            and _is_mark(word)
            and item[0][0] - 4 * size <= centers[index] < item[0][0]
        ):
            mark = word
            continue
        if (
            not pieces
            or mark
            or floating[index] is not floating[index - 1]
            or separate(
                owner,
                owners[index],
                line.spans[index][0] - (pieces[-1].spans or line.spans[:1])[-1][1],
            )
        ):
            pieces.append(replace(line, words=[], spans=[], mark=mark))
            mark, owner = "", None
        piece = pieces[-1]
        piece.words.append(word)
        piece.spans.append(line.spans[index])
        if owner is None and owners[index]:
            owner = owners[index]
            piece.block = owner[1] if owner else None
        if piece.item is None and (entry := items[index]):
            piece.item = entry[1]
    others = {id(piece.block): piece.block for piece in pieces if piece.block and not piece.mark}
    # Several marked items in a line are one list, but an item next to an article isn't part of it.
    beside = len(others) > 1 or (
        any(piece.mark for piece in pieces)
        and any(block.source != "li" for block in others.values())
    )
    for piece in pieces:
        piece.beside = beside
    return pieces


def _attach_marks(
    pieces: list[_Piece],
    blocks: list[tuple[_Rect, DomTextOverlay]],
    usual: float,
) -> list[_Piece]:
    """Give numbers and bullets that were read as lines of their own to their list items."""
    rects = {id(box): rect for rect, box in blocks}
    first: dict[int, _Piece] = {}
    for piece in pieces:
        if (
            piece.item
            and piece.item.marker not in (None, "none")
            and not (len(piece.words) == 1 and _is_mark(piece.text))
        ):
            first.setdefault(id(piece.item), piece)
    result = []
    for piece in pieces:
        if (
            piece.rows is None
            and sum(
                piece.top <= rect[1] + usual / 2 <= piece.bottom
                and rect[0] - 4 * usual <= piece.spans[0][0]
                and piece.spans[-1][1] <= rect[0] + 2
                for rect, box in blocks
                if id(box) in first
            )
            > 1
        ):
            continue  # the numbers of several items, read as one tall word
        if piece.rows is None and len(piece.words) == 1 and _is_mark(piece.text) and not piece.mark:
            target = next(
                (
                    other
                    for key, other in first.items()
                    if not other.mark
                    and abs(other.middle - piece.middle) < usual / 2
                    and rects[key][0] - 4 * usual <= piece.spans[0][0]
                    and piece.spans[0][1] <= rects[key][0] + 2
                ),
                None,
            )
            if target:
                target.mark = piece.text
                continue
        result.append(piece)
    return result


def _is_mark(word: str) -> bool:
    plain = word.replace("\\", "")
    return len(plain) <= 3 or bool(re.fullmatch(r"\(?\w{1,9}[.)]", plain))


def _page_rect(box: DomTextOverlay) -> _Rect | None:
    if box.x is None or box.y is None or box.width is None or box.height is None:
        return None
    return box.x, box.y, box.x + box.width, box.y + box.height


def _contains(rect: _Rect, x: float, y: float) -> bool:
    return rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]


def _is_drawn(picture: Any, place: _Rect) -> bool:
    """Whether anything in a place of a picture stands out from its ground."""
    left, top, right, bottom = (
        max(0, int(place[0])),
        max(0, int(place[1])),
        math.ceil(place[2]),
        math.ceil(place[3]),
    )
    right, bottom = min(picture.width, right), min(picture.height, bottom)
    if right <= left or bottom <= top:
        return False
    colors = picture.crop(
        left, top, right - left, bottom - top
    ).stats()  # one row for each, after one for all
    return any(colors(1, row)[0] - colors(0, row)[0] > 40 for row in range(1, colors.height))


def _is_written(picture: Any, code: _CodeLine, box: DomTextOverlay, tile: TileSlice) -> bool:
    """Whether something is drawn where each word of a line of code should be.

    That isn't known for a wrapped line, or if the line has another width than its letters.
    """
    letter = box.letter_width * (tile.scale_x or tile.scale) * tile.device_scale_factor
    left, top, right, bottom = code.place
    if not letter > 0 or bottom - top > 1.5 * box.line_height * _scale_y(tile):
        return False
    # An emoji takes two columns, for example.
    text = "".join(sign + "\0" * (unicodedata.east_asian_width(sign) in "WF") for sign in code.text)
    for tab in (8, 4, 2, 3) if "\t" in text else (8,):
        words = [word.span() for word in re.finditer(r"\S+", text.expandtabs(tab))]
        places = [
            (left + (start - words[0][0]) * letter, left + (end - words[0][0]) * letter)
            for start, end in words
        ]
        if places[-1][1] > right - 1.5 * letter and all(
            _is_drawn(picture, (start, top, min(end, right), bottom))
            for start, end in places
            if start + letter <= right + 1  # A long line can be visible in part.
        ):
            return True
    return False


def _plain(text: str) -> str:
    """Only the letters and digits of a text, because signs are often misread. Some of these look alike."""
    return re.sub(r"[^a-z0-9]", "", text.lower()).translate(str.maketrans("il0", "11o"))


def _plain_words(words: Iterable[str]) -> str:
    """The same for words that were read. They are written as Markdown."""
    from app.tesseract import recognized_text

    return _plain(recognized_text(" ".join(words)))


def _same(read: str, page: str) -> int:
    """How many letters were read as they are on the page. A long line can be visible in part."""
    found = difflib.SequenceMatcher(None, read, page[: len(read)], autojunk=False)
    return sum(block.size for block in found.get_matching_blocks())


def _is_other(read: str, page: str) -> bool:
    """Whether another word was read than the page's text has. Misread letters seldom follow each other."""
    page = page[: len(read)]
    last_read = last_page = 0
    for block in difflib.SequenceMatcher(None, read, page, autojunk=False).get_matching_blocks():
        if block.size == 1:
            continue  # Two words can have the same letter by chance.
        if block.a - last_read >= 4 and block.b - last_page >= 4:
            return True
        last_read, last_page = block.a + block.size, block.b + block.size
    return False


def _settle(lines: list[_Piece], rect: _Rect, rows: list[_Rect], texts: list[str]) -> None:
    """Put lines of code that were read too tall, such as two in one, where their words are."""
    for line in lines:
        over = [
            n
            for n, row in enumerate(rows)
            if line.top < (row[1] + row[3]) / 2 < line.bottom
            and line.bottom - line.top > 1.3 * (row[3] - row[1])
        ]
        read = (
            _plain_words(
                word
                for word, span in zip(line.words, line.spans, strict=True)
                if rect[0] <= sum(span) / 2 <= rect[2]
            )
            if over
            else ""
        )
        if read:
            same, best = max(
                (_same(read, texts[n]) / max(len(read), min(len(read), len(texts[n]))), -n)
                for n in over
            )
            if same >= 0.7:
                line.top, line.bottom = rows[-best][1], rows[-best][3]


def _code_rect(box: DomTextOverlay, number: int, rect: _Rect, tile: TileSlice) -> _Rect:
    """Where a line of code is in a tile that shows its box at ``rect``."""
    x, y, width, height, _ = box.lines[number]
    scale_x, scale_y = (tile.scale_x or tile.scale) * tile.device_scale_factor, _scale_y(tile)
    left, top = rect[0] + x * scale_x, rect[1] + y * scale_y
    return left, top, left + width * scale_x, top + height * scale_y


def _words_at(lines: list[_Piece], place: _Rect) -> list[tuple[_Piece, list[int]]]:
    """The recognized words whose middle is in one place, by line."""
    found: list[tuple[_Piece, list[int]]] = []
    for line in lines:
        if words := [
            n for n, span in enumerate(line.spans) if _contains(place, sum(span) / 2, line.middle)
        ]:
            found.append((line, words))
    # They are lines below each other, or parts of one line in any order.
    middles = [line.middle for line, _ in found]
    if found and max(middles) - min(middles) > min(line.bottom - line.top for line, _ in found) / 2:
        return sorted(found, key=lambda entry: entry[0].middle)
    return sorted(found, key=lambda entry: entry[0].spans[entry[1][0]][0])


def _take_out(words: list[tuple[_Piece, list[int]]]) -> None:
    for line, gone in words:
        line.words = [word for n, word in enumerate(line.words) if n not in gone]
        line.spans = [span for n, span in enumerate(line.spans) if n not in gone]


def _scale_y(tile: TileSlice) -> float:
    return (tile.scale_y or tile.scale) * tile.device_scale_factor


def _tile_rect(box: DomTextOverlay, tile: TileSlice) -> _Rect | None:
    """Where a captured element is in the pixels of one tile."""
    if box.x is None or box.y is None or box.width is None or box.height is None:
        return None
    dpr = tile.device_scale_factor
    factor = dpr if box.coordinate_space == "screenshot_document" else 1
    scale_x, scale_y = (tile.scale_x or tile.scale) * dpr, _scale_y(tile)
    left = (box.x / factor - tile.source_crop_x / dpr) * scale_x
    top = (box.y / factor - tile.source_y_offset) * scale_y
    rect = (left, top, left + box.width / factor * scale_x, top + box.height / factor * scale_y)
    return (
        rect if all(map(math.isfinite, rect)) and rect[2] > rect[0] and rect[3] > rect[1] else None
    )


def _center_inside(inner: _Rect, outer: _Rect) -> bool:
    return _contains(outer, (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2)


def _surrounds(outer: DomTextOverlay, inner: DomTextOverlay) -> bool:
    a, b = _page_rect(outer), _page_rect(inner)
    return (
        bool(a and b)
        and a[0] <= b[0] + 1
        and a[1] <= b[1] + 1
        and b[2] <= a[2] + 1
        and b[3] <= a[3] + 1
    )


def _literal(text: str) -> str:
    """Page text the way recognized text is escaped."""
    from app.tesseract import _literal_markdown

    return " ".join(
        _literal_markdown(text.encode("utf-8", errors="replace").replace(b"\0", b"")).split()
    )


def _literal_code(line: str) -> str:
    """The same for a line of code, which keeps its spaces."""
    from app.tesseract import _literal_markdown

    text = line.lstrip()
    return line[: len(line) - len(text)] + _literal_markdown(text.encode("utf-8", errors="replace"))


def _agree(read: str, shown: str, least: float = 0.8) -> bool:
    """Whether two texts are the same but for a few misread characters."""
    return difflib.SequenceMatcher(None, read, shown, autojunk=False).ratio() >= least


_Span = tuple[float, float]
# Quotation marks and dashes that look alike.
_ALIKE = str.maketrans("‘’‚“”„–—−", "'''\"\"\"---")


def _unsure_words(layout: dict[str, Any] | None) -> set[_Span]:
    """Where the words are, by their left and right end, that Tesseract wasn't sure of.

    That is so for 95 of 100 words with misread letters, and for 11 of 100 others.
    """
    return {
        (word[0], word[0] + word[1])
        for line in (layout or {}).get("lines", ())
        for word in line.get("words", ())
        if len(word) > 2 and word[2] < 93
    }


def _look(text: str) -> str:
    """A text without the differences between capital and small letters, accents and similar signs."""
    letters = unicodedata.normalize("NFKD", text.translate(_ALIKE).casefold())
    return "".join(letter for letter in letters if not unicodedata.combining(letter))


@lru_cache(maxsize=256)  # The lines of a text come one after another.
def _shown_words(text: str) -> tuple[list[str], list[str]]:
    """The words of a text on the page and how they look."""
    words = text.split()
    return words, list(map(_look, words))


def _is_misread(read: str, page: str, *, sure: bool, first: bool, last: bool, least: float) -> bool:
    """Whether a word that was read is this word of the page.

    The first and the last word in a line can be a part of one, and the picture can show
    more than the page's text has, such as the number of a list or a quotation mark.
    """
    from app.tesseract import runs_on

    def scripts(text: str) -> set[str]:
        return {
            unicodedata.name(letter, "").partition(" ")[0] for letter in text if letter.isalpha()
        }

    # Letters of another script can look the same without being meant, others can't be seen at all.
    if not scripts(page) <= scripts(read) or any(
        unicodedata.category(letter)[0] == "C" for letter in page
    ):
        return False
    if page.count("[") > page.count("]") and "[" not in read:
        return False  # the first half of a footnote mark such as [note 1]
    if sum(runs_on(letter, letter) is True for letter in page) > 3:
        return False  # A sentence without spaces, where _correct_letters looks at each character.
    a, b = _look(read), _look(page)
    if sure:
        # A letter that the language doesn't have is read as another one without any doubt.
        return a == b and any(letter.isalpha() and not letter.isascii() for letter in page)
    if a == b:
        return True
    if b in a or a in b and any(map(str.isalnum, b.replace(a, "", 1))):
        return False
    if len(a) != len(b) and (
        abs(len(a) - len(b)) > 2 or first and a[:1] != b[:1] or last and a[-1:] != b[-1:]
    ):
        return False
    return _agree(a, b, least)


@lru_cache(maxsize=256)
def _shown_letters(text: str) -> tuple[str, dict[str, list[int]]]:
    """A text on the page without its spaces, and where each two characters stand in it."""
    letters = "".join(text.split())
    pairs: dict[str, list[int]] = {}
    for start in range(len(letters) - 1):
        pairs.setdefault(letters[start : start + 2], []).append(start)
    return letters, pairs


def _correct_letters(
    words: list[str], spans: list[_Span], text: str, unsure: set[_Span]
) -> tuple[list[str], list[tuple[str, str]]]:
    """Take single characters from the page in scripts whose words are whole sentences.

    As for words, those beside them have to agree and Tesseract wasn't sure. Chinese, Japanese and
    Thai have no spaces between words, and Korean words are often read together.
    """
    from app.tesseract import is_unspaced, recognized_text

    read_words = list(map(recognized_text, words))
    read = "".join(read_words)
    if sum(map(is_unspaced, read)) < 4:
        return words, []
    page, pairs = _shown_letters(text)
    # The line begins where most of its pairs of characters say.
    starts = Counter(
        start - index
        for index in range(len(read) - 1)
        for start in pairs.get(read[index : index + 2], ())
    )
    if read in page or not starts:
        return words, []
    start = max(starts, key=lambda start: sum(starts[start + near] for near in range(-3, 4)))
    shown = page[max(0, start - 4) : max(0, start + len(read) + 4)]
    steps = difflib.SequenceMatcher(None, read, shown, autojunk=False).get_opcodes()
    if 2 * sum(step[2] - step[1] for step in steps if step[0] == "equal") < len(read):
        return words, []

    owners = [
        (number, index) for number, word in enumerate(read_words) for index in range(len(word))
    ]
    letters, corrected = list(map(list, read_words)), []
    for step, (kind, first, end, begin, stop) in enumerate(steps):
        beside = [
            other[2] - other[1]
            for other in steps[max(0, step - 1) : step + 2]
            if other[0] == "equal"
        ]
        # "The oldest" and "the southernmost" differ in two characters of five.
        if kind != "replace" or end - first > min(beside, default=0):
            continue
        old, new = read[first:end], shown[begin:stop]
        if first == 0 and len(old) == 1:
            new = new[-1]  # The others are in the line before.
        uneven = len(old) != len(new)
        if uneven and (
            # After the text, a line can show an icon or the edge of a picture.
            first == 0
            or end == len(read)
            or abs(len(old) - len(new)) > 2
            or owners[first][0] != owners[end - 1][0]
        ):
            continue
        if _look(old) != _look(new) and (
            any(spans[number] not in unsure for number, _ in owners[first:end])
            # Words in Latin letters are for _correct_words.
            or not all(is_unspaced(letter) or not letter.isalpha() for letter in new)
            or any(unicodedata.category(letter)[0] == "C" for letter in new)
        ):
            continue
        for offset, (number, index) in enumerate(owners[first:end]):
            letters[number][index] = new[offset] if not uneven else new if offset == 0 else ""
        corrected.append((new, old))
    return [
        word
        if (now := "".join(changed)) == old
        else _literal(f"x {now}")[2:]
        if number
        else _literal(now)
        for number, (word, old, changed) in enumerate(zip(words, read_words, letters, strict=True))
    ], corrected


def _correct_words(
    words: list[str],
    spans: list[_Span],
    box: DomTextOverlay,
    unsure: set[_Span],
) -> tuple[list[str], list[tuple[str, str]]]:
    """Take words from the page where Tesseract wasn't sure, if the words beside them agree.

    It takes letters for others that look alike, and it doesn't know those of other
    languages than its own. No word is added or left out. Also returns the words that were
    taken, each with what was read.
    """
    from app.tesseract import recognized_text

    words, corrected = _correct_letters(words, spans, box.text, unsure)
    shown, looks = _shown_words(box.text)
    read_words = list(map(recognized_text, words))
    if set(shown).issuperset(read_words):
        return words, corrected
    result = list(words)
    read_looks = list(map(_look, read_words))
    steps = difflib.SequenceMatcher(None, read_looks, looks, autojunk=False).get_opcodes()
    for number, (kind, start, end, begin, stop) in enumerate(steps):
        places, page_words = range(start, end), shown[begin:stop]
        beside = sum(
            step[2] - step[1]
            for step in steps[max(0, number - 1) : number + 2]
            if step[0] == "equal"
        )
        uneven = len(places) != len(page_words)
        if kind == "equal":
            if len(places) == 1 and len(read_looks[start]) < 4:
                continue  # A single short word such as "a" can be another one of the text.
        elif kind != "replace":
            continue
        elif uneven:
            # The text goes on where the line ends, and the line can go on with something else,
            # such as the caption of a picture. So start beside the words that agree.
            if start == 0 and end < len(words):
                places, page_words = places[::-1], page_words[::-1]
            elif start == 0 or end < len(words):
                continue
        for index, page in zip(places, page_words):
            read, look = read_words[index], _look(page)
            if read == page:
                continue
            # "None)" that was read as "None" and ")" is for _spaced to join.
            split = len(page) > len(read) and (
                index > start
                and look.startswith(read_looks[index - 1])
                or index + 1 < end
                and look.endswith(read_looks[index + 1])
            )
            if not split and _is_misread(
                read,
                page,
                sure=spans[index] not in unsure,
                first=index == 0,
                last=index == len(words) - 1,
                least=0.7 if uneven or beside < 2 else 0.5,
            ):
                # A number or a sign at the start of a line would begin a list.
                result[index] = _literal(page) if index == 0 else _literal(f"x {page}")[2:]
                corrected.append((page, read))
            elif uneven:
                break
    return result, corrected


def _spaced(
    words: list[str], spans: list[tuple[float, float]], box: DomTextOverlay, height: float
) -> list[str]:
    """Put spaces between words where the page has them, if the letters are exactly the same.

    Tesseract reads "a citizen" as "acitizen" and "HTML" as "HT ML".
    """
    shown = _literal(box.text).split()
    known = set(shown)
    if known.issuperset(words):
        return words
    letters, page = "".join(shown), " ".join(box.text.split())
    begins = {
        offset: number for number, offset in enumerate(accumulate(map(len, shown), initial=0))
    }

    def as_shown(text: str) -> list[str]:
        start = letters.find(text)
        while start >= 0:
            first, last = begins.get(start), begins.get(start + len(text))
            if first is not None and last is not None:
                return shown[first:last]
            start = letters.find(text, start + 1)
        return []

    def joined(left: int) -> bool:
        """Two things beside each other, like the keys "Ctrl" and "K", can be one word in the page's text."""
        first, second = words[left][-1], words[left + 1][0]
        gap = spans[left + 1][0] - spans[left][1]
        if first.isalnum() and second.isalnum():
            return gap < 0.5 * height and not (first.islower() and second.isupper())
        return gap < height

    result: list[str] = []
    index = 0
    while index < len(words):
        found, count = words[index : index + 1], 1
        for number in range(1, min(3, len(words) - index) + 1):
            part = words[index : index + number]
            if known.issuperset(part) or not (same := as_shown("".join(part))):
                continue
            if len(same) >= number or all(map(joined, range(index, index + number - 1))):
                found, count = same, number
                break
        # The page's words are whole sentences in scripts without spaces.
        if result and _unspaced(result[-1], found[0], page)[1]:
            result[-1] += found.pop(0)
        result += found
        index += count
    return result


# PDFium can have the letters of these words in another order than they are written: those of
# Arabic and similar scripts, India, Tibet, Myanmar and Cambodia.
_JUMBLED = re.compile("[\u0600-\u0dff\u0f00-\u109f\u1780-\u17ff]")


def _pdf_order(words: list[str]) -> str:
    """Words of a PDF, with a sign that nothing looks like for those that can be in a wrong order."""
    # Hebrew letters are in order, but not the signs and numbers beside them.
    hebrew = any(unicodedata.bidirectional(letter) == "R" for word in words for letter in word)
    return " ".join(
        "\ufffd" if hebrew and not word.isalpha() or _JUMBLED.search(word) else word
        for word in words
    )


def _pdf_text(row: _Piece) -> str | None:
    """The text of the PDF for a line, None if it isn't the one that was read."""
    from app.tesseract import recognized_text

    if not row.block:
        return None
    read, own = recognized_text(row.text), _pdf_order(row.block.text.split())
    first = read.partition(" ")[0]
    # The number in front of a line can be a text of its own.
    if "\ufffd" in own or _is_label(first) and first[:1] != own[:1]:
        return None
    # A bookmark has already told what the line says.
    least = 0.6 if row.block.heading else 0.8
    return own if _agree(*(_look(text.replace(" ", "")) for text in (read, own)), least) else None


_BULLETS = "•◦▪▫■□●○‣⁃∙·➢➤✓✔❖"
# What a line begins with if it is an item of its own. A dash or a [3] can also be in the text.
_ITEM = re.compile(rf"[{_BULLETS}]|\(?(?:\d{{1,3}}|[a-zA-Z]|[ivx]{{1,4}})[.)]$")
_MAYBE_ITEM = re.compile(r"(?:[*–—-]|\[\d{1,3}\]|\d{1,3}(?:\.\d{1,3})+\.?)$")


def _is_label(text: str) -> bool:
    return bool(_ITEM.match(text) or _MAYBE_ITEM.match(text))


def _bullet(row: _Piece) -> int | None:
    """How many words of a line stand for its bullet, None if it has no bullet.

    Tesseract takes a bullet for a letter or a sign, or leaves it out. The PDF's text has it.
    """
    from app.tesseract import recognized_text

    first, *more = map(recognized_text, row.words[:2])
    if first in _BULLETS:
        return 1
    if not row.block or row.block.text[:1] not in _BULLETS:
        return None
    text = row.block.text[1:].split()
    return int(bool(more and text) and len(first) == 1 and first != text[0])


def _labelled(numbers: list[int], rows: list[_Piece]) -> tuple[list[int], list[_Piece]]:
    """Put numbers and bullets back in front of their texts.

    Tesseract reads those of a long list as a column of their own.
    """
    from app.tesseract import recognized_text

    texts = [recognized_text(row.text) for row in rows]
    labels = {index for index, text in enumerate(texts) if _is_label(text)}
    result = list(rows)
    for index in labels:
        label = rows[index]
        found = []
        for other, row in enumerate(rows):
            height = row.bottom - row.top
            if other in labels or abs(row.middle - label.middle) > 0.5 * height:
                continue
            left, right = min(span[0] for span in row.spans), max(span[1] for span in row.spans)
            turned = unicodedata.bidirectional(texts[other][:1]) in {"R", "AL"}
            space = label.spans[0][0] - right if turned else left - label.spans[0][1]
            if 0 < space <= 4 * height:
                found.append(other)
        if len(found) == 1:
            row = rows[found[0]]
            result[found[0]] = replace(
                row, words=label.words + row.words, spans=label.spans + row.spans
            )
            result[index] = replace(label, words=[])
    return (
        [number for number, row in zip(numbers, result, strict=True) if row.words],
        [row for row in result if row.words],
    )


def _line_height(row: _Piece) -> float:
    """The font size of a PDF's line, or of what was read if the PDF has no text there."""
    return (row.block.font_size if row.block else 0) or row.bottom - row.top


def _is_row(row: _Piece, numbered: bool) -> bool:
    """Whether a line has gaps like a table, other than one whose ends are aligned.

    The space after a number in front of it can be wide.
    """
    from app.tesseract import recognized_text, runs_on

    ends = sorted(row.spans[1:] if numbered else row.spans)
    gaps = sorted(after[0] - before[1] for before, after in pairwise(ends))
    if not gaps:
        return False
    text, usual = recognized_text(row.text), gaps[len(gaps) // 2]
    unspaced = runs_on(text[:1], text[-1:]) is not False
    limit = (2.5 if unspaced else 1.6) * _line_height(row)
    return gaps[-1] > max(limit, 3 * usual) or usual > 0.6 * limit


def _goes_on(rows: list[_Piece]) -> list[bool]:
    """Whether each line of a PDF's page goes on with the paragraph of the line before it.

    It does if that line is full, so that the next word wouldn't have fit, and if both are as
    large, as close and as far to the left as the lines of one paragraph are. The rows of tables
    and the lines of lists, code, formulas and addresses stay apart.
    """
    from app.tesseract import recognized_text, runs_on

    texts = [recognized_text(row.text) for row in rows]
    starts = [recognized_text(row.words[0]) for row in rows]
    sides = Counter(map(unicodedata.bidirectional, "".join(texts)))
    turned = sides["R"] + sides["AL"] > sides["L"]  # Its lines begin at the right.
    places, heights = [], list(map(_line_height, rows))
    for row in rows:
        left, right = min(span[0] for span in row.spans), max(span[1] for span in row.spans)
        places.append((-right, -left) if turned else (left, right))
    in_table = [_is_row(row, _is_label(start)) for start, row in zip(starts, rows, strict=True)]
    usual_height = sorted(heights)[len(heights) // 2] if heights else 0

    def below(upper: int, lower: int) -> bool:
        """Whether a line is under another one in the same column."""
        (a, b), (c, d) = places[upper], places[lower]
        return (
            min(b, d) - max(a, c) >= 0.3 * min(b - a, d - c)
            and 0 < rows[lower].middle - rows[upper].middle <= 6 * usual_height
        )

    def alike(one: int, other: int) -> bool:
        known = all(block and block.font_size for block in (rows[one].block, rows[other].block))
        low, high = sorted((heights[one], heights[other]))
        # Tesseract's box of a line without tall letters is lower than others.
        return high <= (1.1 if known else 1.7) * low

    def full(block: list[int], right: float) -> bool:
        """Whether the first word of each next line wouldn't have fit in the line before it."""
        for last, index in pairwise(block):
            height = max(heights[last], heights[index])
            word = rows[index].spans[0][1] - rows[index].spans[0][0]
            if runs_on(texts[last][-1:], texts[index][:1]) is not False:
                # These scripts end a line anywhere, but not before a full stop.
                word = min(word, 1.3 * (rows[last].bottom - rows[last].top))
            if places[last][1] + 0.35 * height + word <= right - 0.25 * height:
                return False
        return True

    def end_of(lines: list[int]) -> float:
        """Where the widest line ends. Nothing is full in a column too narrow for sentences."""
        right = max(places[line][1] for line in lines)
        narrow = right - min(places[line][0] for line in lines) < 12 * heights[lines[0]]
        return math.inf if narrow else right

    result = [False] * len(rows)
    for index in range(1, len(rows)):
        last, height = index - 1, max(heights[index - 1], heights[index])
        if not below(last, index) or not alike(last, index) or any(in_table[last : index + 1]):
            continue
        # The lines of this column around the two.
        first, end = last, index
        while first > 0 and last - first < 8 and below(first - 1, first):
            first -= 1
        while end + 1 < len(rows) and end - index < 8 and below(end, end + 1):
            end += 1
        near = [
            other
            for other in range(first, end + 1)
            # Signs that were read in a drawing say nothing about the lines of the text.
            if alike(other, index) and (rows[other].block or not rows[index].block)
        ]
        pitches = {
            other: space
            for one, other in pairwise(near)
            if other == one + 1
            and 0.5 * height < (space := rows[other].middle - rows[one].middle) < 4 * height
        }
        usual = sorted(pitches.values())
        most = 1.3 * usual[len(usual) // 4] if len(usual) > 1 else 1.8 * height
        if pitches.get(index, math.inf) > most:
            continue
        if not full([last, index], end_of(near)):
            # A narrow paragraph beside or near wider lines. All of its lines have to be full.
            first, end = last, index
            while pitches.get(first, math.inf) <= most:
                first -= 1
            while pitches.get(end + 1, math.inf) <= most:
                end += 1
            block = list(range(first, end + 1))
            few = len(block) < 3 and not texts[index][:1].islower()
            if few or not full(block, end_of(block)):
                continue
        if _ITEM.match(starts[index]) or _bullet(rows[index]) is not None:
            continue
        indent = places[index][0] - places[last][0]
        centered = abs(sum(places[index]) - sum(places[last])) < 0.7 * height
        if indent > 0.6 * height and not centered:
            # Only its first line is indented, or all but that one.
            hanging = index + 1 <= end and abs(places[index + 1][0] - places[index][0]) < (
                0.6 * height
            )
            if not hanging and not _is_label(starts[last]) and _bullet(rows[last]) is None:
                continue
        elif indent < -0.6 * height and not centered:
            if result[last] or _MAYBE_ITEM.match(starts[index]):
                continue
        elif _MAYBE_ITEM.match(starts[index]) and _MAYBE_ITEM.match(starts[last]):
            continue
        result[index] = True
    return result


def _undivided(before: str, after: str, known: Counter[str]) -> str | None:
    """A word that a line of a PDF ends in the middle of, None if the two parts are words.

    The hyphen can also belong to the word. The rest of the document tells.
    """
    first, second = re.search(r"([^\W_]+(?:-\w+)*)[-‐]$", before), re.match(r"[^\W_]+", after)
    if not first or not second or second[0] in {"and", "or", "und", "oder", "et", "ou", "y", "o"}:
        return None
    start, end = first[1].casefold(), second[0].casefold()
    compound, whole = known[f"{start}-{end}"], known[start + end]
    if compound == whole:
        # "self-" and "attention" are words, "transduc-" and "tion" aren't, "in-" can be both.
        # Nothing is divided after its first letter, and "33b-" belongs to a name.
        part = start.rpartition("-")[2]
        keep = (
            not second[0][0].islower()
            or len(part) == 1
            or any(map(str.isdigit, part))
            or bool(len(part) > 2 and known[part] and known[end])
        )
    else:
        keep = compound > whole
    return before if keep else before[:-1]


# "3.2 Attention", "A.1 Setup", "§ 107. Fair use", "IV. Results"
_NUMBERED = re.compile(
    r"(?:§\s*)?(\d{1,3}(?:\.\d{1,3})*|[A-Z](?:\.\d{1,3})*|[IVXL]{2,6}(?=[.)]))[.):]?\s+[^\W\d_]"
)
_CAPTION = re.compile(
    r"(?i)(?:fig(?:ure|\.)?|table|abb(?:ildung|\.)?|tab(?:elle|\.)?|[図表图])\s*\d"
)


def _pdf_headings(pages: list[list[_Piece]], on: list[list[bool]]) -> list[list[int]]:
    """The level of each line of a PDF that is a heading, 0 for the others.

    The document's bookmarks name its headings. For what they leave out, and without them, the
    fonts tell: a heading is short, in bold, large or capital letters, and has text below it. Its
    number or the size of its letters tells the level. Nothing tells the headings of a scan.

    `on` says which lines go on with the one before, and is corrected for the headings.
    """
    from app.tesseract import recognized_text

    def style(row: _Piece) -> tuple[int, int]:
        """Font size and 2 for bold, 1 for capital letters. (0, 0) if the PDF has no text there."""
        if not (line := row.block):
            return 0, 0
        capitals = line.text.isupper() and sum(map(str.isalpha, line.text)) >= 4
        return round(line.font_size), 2 if line.bold else int(capitals)

    texts = [[recognized_text(row.text) for row in rows] for rows in pages]
    letters: Counter[tuple[int, int]] = Counter()
    for rows, written in zip(pages, texts, strict=True):
        for row, text in zip(rows, written, strict=True):
            letters[style(row)] += len(text)
    del letters[0, 0]
    levels = [[0] * len(rows) for rows in pages]
    if not letters:
        return levels
    body = letters.most_common(1)[0][0]

    def stands_out(kind: tuple[int, int]) -> bool:
        # Headings are short, but one line can be a large part of a single page.
        large = kind[0] >= 1.15 * body[0] and letters[kind] <= max(80, 0.05 * letters.total())
        # Most letters of a heading in small capitals are smaller than the text.
        return large or kind[1] > body[1] and kind[0] >= (0.85 if kind[1] == 2 else 0.75) * body[0]

    places: dict[str, list[tuple[int, float]]] = {}
    for page, rows in enumerate(pages):
        for index, row in enumerate(rows):
            if stands_out(style(row)) or row.block and row.block.heading:
                texts[page][index] = _pdf_text(row) or texts[page][index]
            for text in {texts[page][index], re.sub(r"\d+", "#", texts[page][index])}:
                places.setdefault(text, []).append((page, row.middle))

    def running(text: str, row: _Piece) -> bool:
        """Whether a text is at the same height of other pages too, but for its page number."""
        for known, least in ((text, 2), (re.sub(r"\d+", "#", text), max(3, 0.3 * len(pages)))):
            height = row.bottom - row.top
            alike = {page for page, middle in places[known] if abs(middle - row.middle) < height}
            if len(alike) >= least:
                return True
        return False

    def edges(row: _Piece) -> tuple[float, float]:
        return min(span[0] for span in row.spans), max(span[1] for span in row.spans)

    def near(rows: list[_Piece], upper: int, lower: int, most: float) -> bool:
        (a, b), (c, d) = edges(rows[upper]), edges(rows[lower])
        distance = rows[lower].middle - rows[upper].middle
        return min(b, d) > max(a, c) and 0 < distance <= most * style(rows[upper])[0]

    highest = 100  # of the numbered headings, only the differences between the levels count
    marked = 0
    for page, rows in enumerate(pages):
        for index, row in enumerate(rows):
            if row.block and row.block.heading:
                levels[page][index] = highest + row.block.heading - 1
                on[page][index] = bool(index and row.block.continued and levels[page][index - 1])
                marked += not on[page][index]
            elif index and levels[page][index - 1]:
                on[page][index] = False
            elif on[page][index] and stands_out(style(rows[index - 1])) > stands_out(style(row)):
                # A heading can be as wide as the paragraph below it, but has more space there.
                space, pitch = (
                    rows[other].middle - rows[other - 1].middle
                    if other < len(rows) and on[page][other]
                    else 0
                    for other in (index, index + 1)
                )
                if pitch and space > 1.15 * pitch:
                    on[page][index] = False

    # The paragraphs of each page: their first and last lines. The lines of a heading that
    # don't look like those of a paragraph, as in a narrow column, belong together too.
    parts: list[list[tuple[int, int]]] = []
    for page, rows in enumerate(pages):
        parts.append([])
        for index, row in enumerate(rows):
            if on[page][index] or (
                index
                and style(row) == style(rows[index - 1])
                and stands_out(style(row))
                and not levels[page][index]
                and not levels[page][index - 1]
                and not _NUMBERED.match(texts[page][index])
                and near(rows, index - 1, index, 1.7)
            ):
                parts[page][-1] = (parts[page][-1][0], index)
            else:
                parts[page].append((index, index))

    def title(page: int, part: tuple[int, int]) -> bool:
        """Whether a part looks like a heading, apart from what is around it."""
        first, last = part
        rows, text = pages[page][first : last + 1], " ".join(texts[page][first : last + 1])
        return (
            len(rows) <= 4
            and len(text) <= 200
            and bool(re.search(r"[^\W\d_]{2}", text))
            and len(set(map(style, rows))) == 1
            and stands_out(style(rows[0]))
            and not text[0].islower()
            and not text.endswith((",", ";", ":"))
            and not (text.endswith((".", "。")) and not _NUMBERED.match(text))
            # Lines of a table of contents, names of sources, authors with a mark, and addresses.
            and not re.search(r"(?:\. ?){4}|…|^\[.*\]$|[*∗†‡@]|\w[§¶]|://", text)
            and not _CAPTION.match(text)
            and not any(
                _is_row(row, row is rows[0] and bool(_NUMBERED.match(text))) for row in rows
            )
            and _bullet(rows[0]) is None
        )

    def mark(page: int, part: tuple[int, int], level: int) -> None:
        first, last = part
        for index in range(first, last + 1):
            levels[page][index] = level
            on[page][index] = index > first
        if last + 1 < len(on[page]):
            on[page][last + 1] = False

    def in_table(page: int, part: tuple[int, int]) -> bool:
        """Whether a part is a cell, with others next to it or the row of a table right at it."""
        rows, (first, last) = pages[page], part
        size = style(rows[first])[0]
        for upper, lower in ((first - 1, first), (last, last + 1)):
            if 0 <= upper and lower < len(rows) and near(rows, upper, lower, 1.7):
                if _is_row(rows[upper if lower == first else lower], False):
                    return True
        turned = unicodedata.bidirectional(texts[page][first][0]) in {"R", "AL"}
        for index in range(first, last + 1):
            (a, b), height = edges(rows[index]), rows[index].bottom - rows[index].top
            for other, row in enumerate(rows):
                if first <= other <= last or abs(row.middle - rows[index].middle) > height:
                    continue
                c, d = edges(row)
                # The other columns of a page are farther away, and can also end in front of it.
                if 0 < (a - d if turned else c - b) < (12 if stands_out(style(row)) else 4) * size:
                    return True
        return False

    def followed(page: int, last: int) -> tuple[bool, bool]:
        """Whether there is a paragraph below a line, and whether there is any text or heading."""
        rows, below = pages[page], last + 1
        if below >= len(rows) or not near(rows, last, below, 6):
            return False, False
        kind = style(rows[below])
        if stands_out(kind):
            return False, kind < style(rows[last]) or bool(_NUMBERED.match(texts[page][below]))
        paragraph = below + 1 < len(rows) and on[page][below + 1]
        return paragraph, paragraph or kind == body or levels[page][below] > 0

    # The title is the largest text in the upper part of the first page.
    lowest = max((row.bottom for row in pages[0]), default=0)
    large = [
        (style(pages[0][part[0]])[0], -part[0], part)
        for part in parts[0]
        if title(0, part) and pages[0][part[0]].middle < 0.6 * lowest
    ]
    heading = max(large)[2] if large and max(large)[0] >= 1.25 * body[0] else None
    if heading:
        mark(0, heading, 0)

    known: dict[tuple[int, int], Counter[int]] = {}
    found: list[tuple[int, tuple[int, int]]] = []
    for page, rows in enumerate(pages):
        for part in parts[page]:
            first, last = part
            kind, text = style(rows[first]), texts[page][first]
            if level := levels[page][first]:
                known.setdefault(kind, Counter())[level] += 1
                continue
            if not title(page, part) or running(text, rows[first]):
                continue
            if not page and heading and kind == style(rows[heading[0]]):
                if abs(rows[first].middle - rows[heading[1]].middle) < 2 * kind[0]:
                    continue  # Another line of the title, which has something beside it.
            # The number can be a line of its own.
            number = _NUMBERED.match(" ".join(texts[page][first : last + 1]))
            if marked < 3 and number and (kind[1] == 2 or kind[1] and followed(page, last)[1]):
                mark(page, part, level := highest + number[1].count("."))
                known.setdefault(kind, Counter())[level] += 1
            elif number or not in_table(page, part):
                found.append((page, part))
    if marked >= 3:
        # Only what looks like most of the headings that the bookmarks name.
        others = Counter(style(pages[page][part[0]]) for page, part in found)
        known = {
            kind: count for kind, count in known.items() if count.total() >= max(3, others[kind])
        }
    usual = {kind: count.most_common(1)[0][0] for kind, count in known.items()}
    start = min(
        (
            (page, row)
            for page, about in enumerate(levels)
            for row, level in enumerate(about)
            if level
        ),
        default=(0, 0),
    )
    # What is in front of the first section can look like a heading, as the names of the authors do.
    later = Counter(style(pages[page][part[0]]) for page, part in found if (page, part[0]) > start)
    least_size = 1.15 * style(pages[start[0]][start[1]])[0] if levels[start[0]] else 0
    more = []
    for page, part in reversed(found):
        kind, below = style(pages[page][part[0]]), part[1] + 1
        paragraph, something = followed(page, part[1])
        # A larger line right above the first section can be that of a chapter.
        chapter = kind[0] >= least_size and any(levels[page][below : below + 1])
        in_front = (page, part[0]) < start and later[kind] < 3 and not chapter
        if (in_front or kind[1] == 1) and not paragraph:
            continue
        if kind not in usual and (marked >= 3 or not something):
            continue
        mark(page, part, highest)
        more.append((page, part, kind))
    new = sorted({kind for *_, kind in more} - usual.keys())
    top = max(usual, default=(0, 0))
    for kind in [kind for kind in new if kind > top]:
        above = bool(usual) and kind[0] >= 1.15 * max(usual)[0]
        usual[kind] = min(usual.values(), default=highest) - above
    for kind in reversed([kind for kind in new if kind < top]):
        usual[kind] = max(level for other, level in usual.items() if other > kind) + 1
    for page, part, kind in more:
        mark(page, part, usual[kind])
    least = min((level for page in levels for level in page if level), default=2)
    levels = [[level and min(level - least + 2, 6) for level in page] for page in levels]
    if heading:
        for index in range(heading[0], heading[1] + 1):
            levels[0][index] = 1
    return levels


@dataclass
class _PdfTable:
    """A table of a PDF, with the number that the first of its lines has in the written text."""

    number: int
    rows: list[list[list[str]]]  # the words of each cell
    # For a row that was read differently: the number of its first line, and what was read.
    misread: dict[int, tuple[int, str]]


@dataclass
class _PdfPage:
    """What was read on a page of a PDF: its lines, and the numbers they have in the written text."""

    numbers: list[int] = field(default_factory=list)
    rows: list[_Piece] = field(default_factory=list)  # without the lines in tables
    tables: list[_PdfTable] = field(default_factory=list)


def _pdf_tables(
    page: _PdfPage, shown: list[tuple[_Rect, DomTextOverlay]], tables: list[_Rect]
) -> None:
    """Take the words that were read in tables from the lines of a page.

    As for a line, the PDF's text only counts if it is mostly what was read.
    """
    from app.tesseract import recognized_text

    for rect in tables:
        cells = {
            box.cell[:2]: (place, _pdf_order(box.text.split()).split())
            for place, box in shown
            if box.cell and _center_inside(place, rect)
        }
        inside: dict[int, set[int]] = {}  # which words of which lines are in the table
        for index, row in enumerate(page.rows):
            edge = (row.bottom - row.top) / 2
            words = {
                number
                for number, (left, right) in enumerate(row.spans)
                if rect[0] - edge < (left + right) / 2 < rect[2] + edge
            }
            if words and rect[1] < row.middle < rect[3]:
                inside[index] = words
        places = [
            (sum(row.spans[number]) / 2, row.middle, recognized_text(row.words[number]))
            for row, words in ((page.rows[index], words) for index, words in inside.items())
            for number in sorted(words)
        ]
        read = {word for *_, word in places}
        for _, words in cells.values():
            # A PDF can have a line instead of this sign.
            for number in range(len(words) - 1, 0, -1):
                whole = f"{words[number - 1]}_{words[number]}"
                if whole in read and re.search(r"[^\W\d_]", whole):
                    words[number - 1 : number + 1] = [whole]
        if (
            any("\ufffd" in word for _, words in cells.values() for word in words)
            or _table_likeness(places, list(cells.values())) < 0.6
        ):
            continue
        width = 1 + max(column for _, column in cells)
        table = _PdfTable(page.numbers[min(inside)], [], {})
        for number in range(1 + max(line for line, _ in cells)):
            own_row = [cells.get((number, column), (rect, [])) for column in range(width)]
            if any(word not in read for _, words in own_row for word in words):
                filled = [place for place, words in own_row if words]
                top, bottom = min(place[1] for place in filled), max(place[3] for place in filled)
                lines = [index for index in inside if top <= page.rows[index].middle <= bottom]
                table.misread[number] = (
                    page.numbers[min(lines or inside)],
                    "\n".join(page.rows[index].text for index in lines),
                )
            table.rows.append([words for _, words in own_row])
        page.tables.append(table)
        for index, words in inside.items():
            row = page.rows[index]
            row.spans = [span for number, span in enumerate(row.spans) if number not in words]
            row.words = [word for number, word in enumerate(row.words) if number not in words]
        page.numbers = [
            number for number, row in zip(page.numbers, page.rows, strict=True) if row.words
        ]
        page.rows = [row for row in page.rows if row.words]
    page.tables.sort(key=lambda table: table.number)


def _pdf_table(table: _PdfTable, known: Counter[str]) -> list[str]:
    """Write a table in Markdown, with divided words whole."""
    result: list[str] = []
    for row in table.rows:
        line = "|"
        for cell in row:
            words: list[str] = []
            for word in cell:
                whole = _undivided(words[-1], word, known) if words else None
                words[-1:] = [*words[-1:], word] if whole is None else [whole + word]
            line += f" {_literal(' '.join(words))} |" if words else "  |"
        result.append(line)
    return [result[0], "|" + " --- |" * len(table.rows[0]), *result[1:]]


def _table_likeness(
    read: list[tuple[float, float, str]], cells: Sequence[tuple[_Rect, list[str]]]
) -> float:
    """How much of what was read at each place of a table is what the PDF has in that cell, 0 to 1."""
    near = [""] * len(cells)
    same = total = 0
    for x, y, word in read:
        look = _look(word)
        beside = [
            (max(left - x, x - right, 0), number)
            for number, ((left, top, right, bottom), _) in enumerate(cells)
            if top <= y <= bottom
        ]
        if beside:
            near[min(beside)[1]] += look
        else:
            total += len(look)
    for text, (_, words) in zip(near, cells, strict=True):
        own = "".join(map(_look, words))
        matcher = difflib.SequenceMatcher(None, text, own, autojunk=False)
        same += 2 * sum(block.size for block in matcher.get_matching_blocks())
        total += len(text) + len(own)
    return same / total if total else 0.0


def _pdf_page(page: _PdfPage, on: list[bool], levels: list[int], known: Counter[str]) -> str:
    """Write a page with its paragraphs as lines, and divided words whole."""
    from app.tesseract import recognized_text

    numbers, rows, tables = page.numbers, page.rows, deque(page.tables)
    result: list[str] = []
    many = False  # the last paragraph has several lines
    item, heading = False, 0
    for index, row in enumerate(rows):
        while tables and tables[0].number < numbers[index]:
            result += ["", *_pdf_table(tables.popleft(), known), ""]
        if not on[index]:
            before_item, before_heading, heading = item, heading, levels[index]
            bullet = None if heading else _bullet(row)
            item = bullet is not None
            text = " ".join(row.words[bullet or 0 :])
            goes_on = index + 1 < len(rows) and on[index + 1]
            if "".join(result[-1:]) and (
                before_item != item
                or heading
                or before_heading
                or not item
                and (many or goes_on or numbers[index] - numbers[index - 1] > 1)
            ):
                result.append("")
            mark = "- " if item else f"{'#' * heading} " if heading else ""
            result.append(f"{mark}{text}".rstrip())
            many = False
            continue
        many = True
        text = row.text
        before, after = rows[index - 1].words[-1], row.words[0]
        joined = _undivided(recognized_text(before), recognized_text(after), known)
        if joined is None:
            result[-1] = _next_line(result[-1], text, "")
        else:
            dropped = len(recognized_text(before)) - len(joined)
            result[-1] = result[-1][: len(result[-1]) - dropped] + text
    for table in tables:
        result += ["", *_pdf_table(table, known), ""]
    return "\n".join(result).strip("\n")


def read_pdf_text(
    chunks: Sequence[str],
    tiles: Sequence[TileSlice],
    layouts: Sequence[dict[str, Any] | None],
    lines: Sequence[DomTextOverlay],
) -> tuple[list[str], list[DomAssistEntry]]:
    """Correct the words of a PDF from its own text, join its paragraphs and write its tables.

    That text can be gibberish, belong to something else on the page or have its letters in
    another order, so it counts only for a line that mostly agrees with it. Scans have none.
    """
    from app.tesseract import _literal_markdown, recognized_text

    def letters(words: Iterable[str]) -> str:
        return "".join(map(_look, words))

    by_page: dict[float, list[DomTextOverlay]] = {}
    for line in lines:
        if line.seen:
            by_page.setdefault(line.seen[0], []).append(line)
    assists: list[DomAssistEntry] = []
    pages: list[_PdfPage] = []
    for chunk, tile, layout in zip(chunks, tiles, layouts, strict=True):
        written = _split_lines(chunk)
        numbers = [number for number, line in enumerate(written) if line.strip()]
        if not layout or [written[number] for number in numbers] != [
            row["text"] for row in layout["lines"]
        ]:
            pages.append(_PdfPage())
            continue
        shown = [
            (rect, line)
            for line in by_page.get(tile.viewport_y_offset, ())
            if (rect := _tile_rect(line, tile))
        ]
        pages.append(page := _PdfPage(numbers, _layout_lines(layout)))
        _pdf_tables(page, shown, [rect for rect, box in shown if box.source == "table"])
        shown = [(rect, line) for rect, line in shown if line.source == "line"]
        unsure = _unsure_words(layout)
        for number, row in zip(page.numbers, page.rows, strict=True):
            # Words written from right to left begin at the right.
            left, right = min(span[0] for span in row.spans), max(span[1] for span in row.spans)
            # Parts of a line that are far apart are lines of their own.
            beside = sorted(
                (
                    (rect[0], line, away)
                    for rect, line in shown
                    if (away := abs(2 * row.middle - rect[1] - rect[3]))
                    <= 1.4 * (rect[3] - rect[1])
                    and 2 * (min(right, rect[2]) - max(left, rect[0]))
                    >= min(right - left, rect[2] - rect[0])
                ),
                key=lambda entry: entry[0],
            )
            if not beside:
                continue
            words = " ".join(line.text for _, line, _ in beside).split()
            named = [line for _, line, _ in beside if line.heading]
            nearest = min(away for *_, away in beside) + 0.3 * (row.bottom - row.top)
            row.block = replace(
                max(
                    (line for _, line, away in beside if away <= nearest),
                    key=lambda line: len(line.text),
                ),
                text=" ".join(words),
                heading=named[0].heading if named else 0,
                continued=all(line.continued for line in named),
            )
            read = list(map(recognized_text, row.words))
            if words == read or not _agree(letters(read), letters(words), 0.6):
                continue
            box = DomTextOverlay(_pdf_order(words), "", "line")
            now, corrected = _correct_words(row.words, row.spans, box, unsure)
            # The first word keeps its place if _spaced puts words together.
            row.words = _spaced(now, row.spans, box, row.bottom - row.top)
            assists += [
                DomAssistEntry(tile.index, number, "word", page, old) for page, old in corrected
            ]

    known: Counter[str] = Counter()
    for page in pages:
        divided = False
        for row in page.rows:
            text = recognized_text(row.text).casefold()
            words = re.findall(r"\w+(?:-\w+)*", text)
            # The two parts of a divided word aren't words.
            cut = bool(re.search(r"\w[-‐]$", text))
            known.update(words[divided : len(words) - cut])
            divided = cut
        for table in page.tables:
            for cell in chain.from_iterable(table.rows):
                text = re.sub(r"\S*\w[-‐] \S+", " ", " ".join(cell).casefold())
                known.update(re.findall(r"\w+(?:-\w+)*", text))
    on: list[list[bool]] = []
    for page in pages:
        page.numbers, page.rows = _labelled(page.numbers, page.rows)
        on.append(_goes_on(page.rows))
        for table in page.tables:
            if (below := bisect_right(page.numbers, table.number)) < len(page.rows):
                on[-1][below] = False
    levels = _pdf_headings([page.rows for page in pages], on) if pages else []
    for tile, page, about in zip(tiles, pages, levels, strict=True):
        for table in page.tables:
            now = _pdf_table(table, known)
            assists += [
                DomAssistEntry(tile.index, number, "table", now[row + (row > 0)], read)
                for row, (number, read) in table.misread.items()
            ]
        for number, row, level in zip(page.numbers, page.rows, about, strict=True):
            # A heading is cited and looked up by its exact words, so its signs count too.
            if level and (own := _pdf_text(row)):
                now = _literal_markdown(own.encode())
                if now != row.text:
                    assists.append(DomAssistEntry(tile.index, number, "heading", now, row.text))
                    row.words = now.split()
    return [
        _pdf_page(page, joined, about, known) if page.rows or page.tables else chunk
        for chunk, page, joined, about in zip(chunks, pages, on, levels, strict=True)
    ], assists


def _code_line(piece: _Piece, box: DomTextOverlay, rect: _Rect, tile: TileSlice) -> str:
    """Return a line of code with its indentation and the spaces inside."""
    from app.tesseract import recognized_text

    words = [recognized_text(word) for word in piece.words]
    scale = (tile.scale_x or tile.scale) * tile.device_scale_factor
    letter = box.letter_width * scale
    if not letter > 0:
        return " ".join(words)

    # The picture of a letter is narrower than its place, so spaces look a little wider.
    left = piece.spans[0][0] - rect[0] - box.code_left * scale
    text = words[0]
    if not text[:1].isspace():  # A line from the page can have its own.
        text = " " * min(200, max(0, round(left / letter - 0.15))) + text
    for word, (_, end), (start, _) in zip(words[1:], piece.spans, piece.spans[1:], strict=False):
        text += " " * min(200, max(1, round((start - end) / letter - 0.35))) + word
    return text


def _list_item(piece: _Piece) -> tuple[str, str] | None:
    """Return the Markdown marker and the text if a list item begins with this piece."""
    kind = piece.item.marker if piece.item else None
    if piece.item is None or kind is None or kind == "none":
        return None
    shown = _literal(piece.item.text).replace("\\", "")

    def likeness(text: str) -> float:
        text = text.replace("\\", "")
        return (
            difflib.SequenceMatcher(None, text, shown[: len(text)], autojunk=False).ratio()
            if text
            else 0
        )

    mark, text = piece.mark, piece.text
    first, _, rest = text.partition(" ")
    if not mark and _is_mark(first) and likeness(rest) > likeness(text):
        mark, text = first, rest
    if likeness(text) < (0.5 if piece.mark else 0.8):
        return None
    if re.fullmatch(r"\d{1,9}\.", kind):
        return f"{kind} ", text
    if kind in {"[ ]", "[x]"}:
        return f"- {kind} ", text
    if kind in {"disc", "circle", "square", "image"} or not re.fullmatch(r"[a-z-]+", kind):
        return "- ", text
    # Markdown has no letters or Roman numerals, so those stay part of the text.
    return ("- ", f"{mark} {text}") if mark else None


def _same_paragraph(first: _Piece, second: _Piece) -> bool:
    """Whether two neighboring lines are one wrapped paragraph on the page."""
    if (
        first.block is None
        or first.block is not second.block
        or first.block.source
        not in {
            "p",
            "li",
            "figcaption",
            "caption",
            "td",
            "th",
            "block",
        }
    ):
        return False
    # Two line breaks look like two paragraphs, and a list item can hold several blocks.
    height = max(first.bottom - first.top, second.bottom - second.top)
    return second.top - first.bottom <= (1 if first.block.source == "li" else 1.6) * height


def _breaks_between(first: _Piece, second: _Piece, tile: TileSlice) -> int | None:
    """How often the page itself ends a line between two lines of one element, at most twice.

    Twice makes a blank line. None means that the page didn't tell.
    """
    box, pitch = first.block, second.middle - first.middle
    if (
        box is None
        or box is not second.block
        or box.breaks is None
        or pitch <= 0
        or not (rect := _tile_rect(box, tile))
    ):
        return None
    ends = [
        y
        for y in (rect[1] + value * _scale_y(tile) for value in box.breaks)
        if first.middle - pitch / 2 < y < first.middle + 0.75 * pitch
    ]
    blank = any(first.top <= y <= first.bottom for y in ends) and any(
        first.bottom < y < second.top for y in ends
    )
    return 2 if blank else min(1, len(ends))


def _unspaced(written: str, text: str, page: str) -> tuple[bool | None, bool | None]:
    """Whether a text goes on without a space: by its script, and as the page has it.

    Chinese, Japanese and Thai have no spaces between words, and Korean lines also end inside words.
    """
    from app.tesseract import recognized_text, runs_on

    before, after = recognized_text(written[-12:])[-3:], recognized_text(text[:12])[:3]
    usual = runs_on(before[-1:], after[:1])
    if usual is False:
        return False, None
    apart, together = (f"{before}{space}{after}" in page for space in (" ", ""))
    return usual, None if apart == together else together


def _next_line(written: str, text: str, page: str) -> str:
    """Add a wrapped line."""
    usual, shown = _unspaced(written, text, " ".join(page.split()))
    return written + text if (usual if shown is None else shown) else f"{written} {text}"


def _continue_line(written: str, first: _Piece, second: _Piece, tile: TileSlice) -> str | None:
    """Add a line that only began because the last one was full, also inside of a word.

    Return None if the second line isn't the rest of the first one.
    """
    box, text = first.block, second.text
    # An element without text of its own shows pictures.
    if (
        box is None
        or not box.text
        or second.mark
        or first.item is not second.item
        or not _same_paragraph(first, second)
    ):
        return None
    rect, height = _tile_rect(box, tile), max(first.bottom - first.top, second.bottom - second.top)
    if 2 * abs(second.middle - first.middle) < min(
        first.bottom - first.top, second.bottom - second.top
    ):
        # Tesseract took two parts of a line for two lines.
        return f"{written} {text}" if first.spans[-1][1] <= second.spans[0][0] else None
    if (
        rect is None
        or _breaks_between(first, second, tile) != 0
        or any(
            piece.spans[0][0] < rect[0] - height or piece.spans[-1][1] > rect[2] + height
            for piece in (first, second)
        )
    ):
        return None  # It was read together with what stands beside the box.
    start, end = re.search(r"(\w+)-$", written), re.match(r"\w+", text)
    if not start or not end or f"{start[1]}- {end[0]}" in box.text:
        return _next_line(written, text, box.text)
    whole = f"{start[1]}-{end[0]}"
    if box.hyphenated is None or whole in box.text or any(whole in word for word in box.hyphenated):
        return written + text
    return written[:-1] + text  # The browser put this hyphen there.


def _data_tables(
    elements: list[DomTextOverlay],
) -> list[tuple[DomTextOverlay, list[tuple[int, list[DomTextOverlay | None]]]]]:
    """Find the tables with data, and their rows."""
    placed = [
        (cast(_Rect, _page_rect(box)), box) for box in elements if box.source == "table" or box.cell
    ]
    tables = [(rect, box) for rect, box in placed if box.source == "table"]
    result = []
    for rect, table in tables:
        if any(
            other[3] - other[1] < rect[3] - rect[1] and _center_inside(other, rect)
            for other, _ in tables
        ):
            continue  # A table around other tables only arranges the page.
        grid = _table_grid([box for cell, box in placed if box.cell and _center_inside(cell, rect)])
        if grid:
            result.append((table, grid))
    return result


def _table_grid(
    found: list[DomTextOverlay],
) -> list[tuple[int, list[DomTextOverlay | None]]] | None:
    """Arrange the cells of a table with data in rows, or return None for any other table."""
    rows: dict[int, dict[int, DomTextOverlay]] = {}
    places = 0
    for box in found:
        row, number, across, down = cast(tuple[int, int, int, int], box.cell)
        places += across * down
        if places > 100_000:
            return None  # A page can declare any number of columns and rows.
        if rows.setdefault(row, {}).setdefault(number, box) is not box:
            return None  # The same cell in two places moved while the page was read.
    used = [row for row in rows.values() if any(box.text for box in row.values())]
    filled = {number for row in used for number, box in row.items() if box.text}
    if not any(box.source == "th" for box in found) and (
        len({len(row) for row in used}) != 1
        or any(box.cell and box.cell[2:] != (1, 1) or len(box.text) > 200 for box in found)
        or any(not box.text for row in used for number, box in row.items() if number in filled)
    ):
        return None  # Without header cells it may only arrange the page.
    taken: set[tuple[int, int]] = set()
    placed: dict[int, dict[int, DomTextOverlay]] = {}
    for row, cells in sorted(rows.items()):
        column = position = 0
        for number, box in sorted(cells.items()):
            while position < number or (row, column) in taken:  # Hidden cells aren't collected.
                position += (row, column) not in taken
                column += 1
            _, _, across, down = cast(tuple[int, int, int, int], box.cell)
            placed.setdefault(row, {})[column] = box
            taken.update((row + r, column + c) for r in range(down) for c in range(across))
            column += across
            position += 1
    width = max((column for _, column in taken), default=0) + 1
    if not 2 <= width <= 40 or len(placed) < 2:
        return None
    return [
        (row, [cells.get(column) for column in range(width)])
        for row, cells in sorted(placed.items())
    ]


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
    return (
        math.isfinite(right) and left <= x < x + width <= right and top <= y < y + height <= bottom
    )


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
                if not entry.normalized or entry.source in ("block", "icon"):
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
            (index and text[index - 1] == "$") or (start < len(text) and text[start] == "$")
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
        if (
            start is not None
            and next(
                _math_delimiters(line, closer, start + len(opener)),
                None,
            )
            is not None
        ):
            return True

    # Inline math must close on this line. Whitespace-delimited or unmatched
    # dollars and prices such as "$20 or $30" must not protect later prose.
    opened: int | None = None
    for index in _math_delimiters(line, "$"):
        if (
            opened is not None
            and index > opened + 1
            and not line[index - 1].isspace()
            and (index + 1 == len(line) or not line[index + 1].isdigit())
        ):
            return True
        if opened is None and index + 1 < len(line) and not line[index + 1].isspace():
            opened = index
    return False


def _literal_lines(
    lines: list[str],
    fence: _Fence | None,
    math_delimiter: str | None,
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
    ocr_layouts: Sequence[dict[str, Any] | None] | None = None,
) -> StitchResult:
    """Join OCR-derived Markdown segments with provenance + DOM assists.

    ``ocr_layouts`` has the line positions Tesseract returned for each chunk.
    """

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
    captured_layout = None
    if tesseract_text and dom_overlays and ocr_layouts:
        captured_layout = _TesseractLayout(dom_overlays, once=dedup_enabled, job_id=job_id)
    heading_guide = HeadingGuide(dom_headings) if dom_headings and not tesseract_text else None
    overlay_index = DomOverlayIndex(dom_overlays) if dom_overlays and not tesseract_text else None
    dom_assists: list[DomAssistEntry] = []
    seam_events: list[SeamMarkerEvent] = []
    dedup_events: list[DeduplicationResult] = []

    for idx, raw_chunk in enumerate(chunks):
        # A continuation may consist entirely of literal content such as "null".
        chunk = (
            raw_chunk
            if tesseract_text or fence is not None or math_delimiter is not None
            else clean_ocr_chunk(raw_chunk)
        )
        lines = _split_lines(chunk)
        tile = tiles[idx] if tiles and idx < len(tiles) else None

        raw_lines = lines
        incoming_fence = fence
        incoming_math = math_delimiter
        literal, raw_protected, fence, math_delimiter = _literal_lines(
            lines,
            incoming_fence,
            incoming_math,
        )
        layout = ocr_layouts[idx] if ocr_layouts and idx < len(ocr_layouts) else None
        numbers = [number for number, line in enumerate(lines) if line.strip()]
        planned = None
        titles: dict[int, int] = {}
        if captured_layout and layout and tile and tiles:
            planned = captured_layout.plan(
                [lines[number] for number in numbers],
                layout,
                tile,
                previous_tile,
                tiles[idx + 1] if idx + 1 < len(tiles) else None,
                ocr_layouts[idx + 1] if ocr_layouts and idx + 1 < len(ocr_layouts) else None,
            )
        pieces, repeated = planned or (None, "")
        if pieces is not None:
            titles = {
                numbers[line]: piece.level
                for piece in pieces
                if piece.level
                for line in range(piece.line, piece.last + 1)
            }
        elif captured_headings:
            titles = captured_headings.match(lines, tile, raw_protected)
        # Only exact overlap can remove a witnessed heading. Leave the raw
        # lines unprefixed so the following tile can still match the seam.
        raw_protected.update(titles)
        protected = raw_protected
        markers: list[str] = []
        # A repeated table header is structure. Comparing the entire table as
        # prose can discard distinct cells along with its repeated header.
        leading_table = _extract_table_header_signature(lines)
        if leading_table and leading_table[1] in literal:
            leading_table = None

        overlap_match, used_seam_marker = _tiles_share_overlap(previous_tile, tile)
        continuation = bool(
            leading_table
            and last_table_signature
            and overlap_match
            and _same_table_columns(leading_table[0], last_table_signature)
        )
        if dedup_enabled and tile and previous_tile and captured_layout and captured_layout.placed:
            if captured_layout.shared:
                dedup_events.append(
                    DeduplicationResult(
                        captured_layout.shared,
                        "position",
                        None,
                        previous_tile.index,
                        tile.index,
                        previous_tile.bottom_overlap_sha256 or tile.top_overlap_sha256,
                    )
                )
                if settings.deduplication.log_events:
                    markers.append(_format_dedup_comment(dedup_events[-1]))
        elif (
            dedup_enabled
            and tile
            and previous_tile
            and previous_lines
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
            changed_literal = (
                removed
                and (
                    any(index >= len(previous_lines) - removed for index in previous_literal)
                    or any(data_start <= index < data_start + removed for index in protected)
                )
                and previous_lines[-removed:] != lines[data_start : data_start + removed]
            )
            changed_context = removed and _literal_lines(
                lines[: data_start + removed],
                incoming_fence,
                incoming_math,
            )[2:] != (incoming_fence, incoming_math)
            if changed_literal or changed_context:
                # Exact interior lines can be duplicates. A changed expression
                # or an unmatched opening/closing delimiter cannot be discarded.
                remaining = lines[data_start:]
                dedup_result = replace(
                    dedup_result,
                    lines_removed=0,
                    method="no_match",
                    similarity=None,
                )

            if data_start and not remaining and dedup_result.lines_removed:
                # Fully duplicated continuation needs no empty second table.
                lines = lines[: data_start - 2]
            else:
                lines = lines[:data_start] + remaining

            if dedup_result.lines_removed:
                literal, protected, fence, math_delimiter = _literal_lines(
                    lines,
                    incoming_fence,
                    incoming_math,
                )

            # Track all overlap deduplication attempts on overlapping tile pairs
            if dedup_result.method not in ("disabled", "no_overlap"):
                dedup_events.append(dedup_result)
            if dedup_result.lines_removed > 0 and settings.deduplication.log_events:
                markers.append(_format_dedup_comment(dedup_result))

        heading_changes: list[str] = []
        assists: list[DomAssistEntry] = []
        removed = len(raw_lines) - len(lines)
        marked: list[_Marked] = []
        if pieces is not None and tile and captured_layout:
            lines, assists, continues, marked = captured_layout.render(
                pieces, numbers, removed, tile, repeated
            )
            continuation = continuation or continues
        elif titles and tile:
            lines = lines.copy()
            for number, level in titles.items():
                if number >= removed:
                    line = lines[number - removed]
                    lines[number - removed] = f"{'#' * level} {line}"
                    assists.append(
                        DomAssistEntry(
                            tile.index, number - removed, f"heading-h{level}", line, line
                        )
                    )
        elif not tesseract_text:
            lines, last_heading_level, heading_changes = _normalize_headings(
                lines, last_heading_level, heading_guide, literal
            )

        dom_assists.extend(assists)
        # One comment for all corrected words of a paragraph.
        markers.extend(
            dict.fromkeys(
                f"<!-- dom-assist: tile={assist.tile_index}, line={assist.line}, reason={assist.reason} -->"
                for assist in assists
            )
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
            rows = lines[start + 2 :]
            if (
                continuation
                and rows
                and _is_table_row(rows[0])
                and last_table_signature
                and _same_table_columns(signature, last_table_signature)
            ):
                reason = "identical" if signature == last_table_signature else "similar"
                prefix = [line.strip() for line in lines[:start] if line.strip()]
                between = [*prefix, f"<!-- table-header-trimmed reason={reason} -->"]
                # Its first cell begins where the first sign of the row was.
                offsets = accumulate(
                    (len(row) + 1 for row in rows), initial=sum(map(len, between)) - 1
                )
                inline = _format_inline(lines, marked, dict(enumerate(offsets, start + 2)))
                boundary = [*markers, *([inline] if inline else []), *between]
                # A pipe in a comment is still a Markdown cell separator.
                if all("|" not in part and "\n" not in part for part in boundary):
                    first = rows[0].lstrip()
                    rows[0] = "|" + "".join(boundary) + first.removeprefix("|")
                    processed.append("\n" + "\n".join(rows).rstrip("\n"))
                    joined = True

        if not joined:
            # HTML comments inside fenced code render as visible code and cannot
            # identify its source. Close and reopen the block around tile metadata,
            # preserving the language, indent, and delimiter length. A comment tells
            # readers of the text without our comments to join the two parts again.
            separator = "\n\n" if processed else ""
            if incoming_fence and not markers:
                separator = "\n"
            if incoming_fence and markers:
                processed.append("\n" + incoming_fence.delimiter)
                markers.append(CODE_CONTINUED)
                lines = [incoming_fence.opener, *lines]
            body = "\n".join(lines).strip("\n")
            # Two line breaks stand between the comment and the text.
            if inline := _format_inline(
                lines,
                marked,
                dict(enumerate(accumulate((len(line) + 1 for line in lines), initial=2))),
            ):
                markers.append(inline)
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
        f"page_number={tile.index + 1}"
        if pdf
        else f"height_css={tile.height / ((tile.scale_y or tile.scale) * tile.device_scale_factor):.8g}",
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
