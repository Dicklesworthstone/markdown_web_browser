"""Find the tables of a PDF's page from its ruled lines and the places of its words.

A PDF has no tables, only letters and lines. Those of one table are as wide as each other and one
below the other. Its columns are where no cell of several rows has anything. Everything unclear
stays what it was, lines of text, since a value in the wrong column is worse than none.

Nothing here reads a file: `app.pdf_raster` collects what is on a page.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import NamedTuple

PAGE_SIDE = 2560  # All distances here are for a page whose longer side has so many pixels.


class Word(NamedTuple):
    left: float
    top: float
    right: float
    bottom: float
    text: str


class Rule(NamedTuple):
    """A straight line across the page, at a height from left to right, or one down the page."""

    at: float
    start: float
    end: float


@dataclass
class Drawn:
    """What is on a page, in pixels from its upper left corner."""

    words: list[Word]
    sideways: list[Word]  # These run from the bottom to the top.
    across: list[Rule]  # from the top to the bottom of the page
    down: list[Rule]
    colored: list[Rule]  # upper and lower ends of colored rows, in the same order
    curves: list[tuple[float, float]]  # points of what tables don't have, such as slanted lines


type Cell = list[Word]
type Row = list[Cell]


class Table(NamedTuple):
    left: float
    top: float
    right: float
    bottom: float
    rows: list[Row]  # The first one has the names of the columns.


class _Band(NamedTuple):
    """What is between two lines across a table."""

    top: float
    bottom: float
    lines: list[list[Word]]
    number: int  # Bands with the same number have a cell in common, which no line crosses.


_CAPTION = re.compile(
    r"(?i)(?:fig(?:ure|\.)?|table|abb(?:ildung|\.)?|tab(?:elle|\.)?|[图表図])\s*[\dA-Z]"
)
_PART = re.compile(
    r"\([a-z]\)\s"
)  # "(b) Number of frames" is the caption of one of several tables.
_SECTION = re.compile(r"\d+(?:\.\d+)+\s")
_VALUE = re.compile(
    r"[-–—−+±~<>≤≥$€£(\[]*\d[\d.,:/%×^\-–−±)\]]*[*†‡]*|[-–—−]|N/A|n/a"  # "−1.5*", "(3.2)"
)
_WITH_UNIT = re.compile(r"[\d.,]+[A-Za-zµ]{1,2}")  # "128k"
_YEAR = re.compile(r"(?:19|20)\d\d")
_BULLETS = "•◦▪▫■□●○‣⁃∙·➢➤✓✔❖"
_ITEM = re.compile(rf"[{_BULLETS}]|\(?(?:\d{{1,3}}|[a-zA-Z]|[ivx]{{1,4}})[.)]|\[\d{{1,3}}\]")


def _lines(words: Iterable[Word]) -> list[list[Word]]:
    """Words in lines from the top to the bottom. A raised word belongs to the line it touches."""
    lines: list[list[Word]] = []
    for word in sorted(words, key=lambda word: (word.top + word.bottom, word.left)):
        for line in reversed(lines[-3:]):
            tall = max(line, key=lambda other: other.bottom - other.top)
            height = min(word.bottom - word.top, tall.bottom - tall.top)
            if min(word.bottom, tall.bottom) - max(word.top, tall.top) > 0.55 * height:
                line.append(word)
                break
        else:
            lines.append([word])
    return [sorted(line, key=lambda word: word.left) for line in lines]


def text_of(cell: Cell) -> str:
    """The text of a cell. A word divided at the end of a line is still in two parts."""
    return " ".join(word.text for line in _lines(cell) for word in line)


def _ends(cell: Sequence[Word]) -> tuple[float, float]:
    return cell[0].left, max(word.right for word in cell)


def _middle(word: Word) -> float:
    return (word.top + word.bottom) / 2


def _inside(words: Iterable[Word], top: float, bottom: float, left: float, right: float) -> Cell:
    return [
        word
        for word in words
        if top < _middle(word) <= bottom and left - 12 < (word.left + word.right) / 2 < right + 12
    ]


def _is_value(word: Word) -> bool:
    return bool(_VALUE.fullmatch(word.text))


def _only_values(cell: Cell) -> bool:
    return any(_is_value(word) or _WITH_UNIT.fullmatch(word.text) for word in cell) and all(
        _is_value(word)
        or word.text in "·×*=±%✓✗"
        or re.fullmatch(r"[\d.,]*[A-Za-zµ]{1,2}", word.text)
        for word in cell
    )


def _cells(line: list[Word], em: float, down: Sequence[Rule] = (), widest: float = 0.8) -> Row:
    """Parts of a line with a wide space or a ruled line between them."""
    middle = (line[0].top + line[0].bottom) / 2
    result = [[line[0]]]
    for before, word in pairwise(line):
        right = _ends(result[-1])[1]
        least = widest
        # Values often stand close together, but "2.3 · 10^19" and "1.5 (0.2)" are one.
        together = before.text in "·×*=±" or before.text[-1] in ",(" or word.text[0] in "(["
        if _is_value(word) and not together:
            least = 0.6
        wide = word.left - right > least * em and word.text[0] != "±"
        if before.text in "•▪■□➢➤‣⁃" and word.text[0].isalpha():
            wide = False
        if wide or any(
            right - 3 <= rule.at <= word.left + 3 and rule.start <= middle <= rule.end
            for rule in down
        ):
            result.append([])
        result[-1].append(word)
    return result


def _with_signs(page: Drawn) -> list[Word]:
    """The words of a page. Signs at the other end of a column than their values are part of them."""

    def apart(number: int, line: list[Word]) -> bool:
        """Whether this is a sign that stands alone in front of a value."""
        sign, value = line[number : number + 2]
        em = value.bottom - value.top

        def ruled(left: float, right: float) -> bool:
            return any(
                left - 3 <= rule.at <= right + 3 and rule.start < _middle(value) < rule.end
                for rule in page.down
            )

        return (
            sign.text in "$€£¥+-–−"
            and _is_value(value)
            and value.text[-1] not in "-–−"
            and 0.6 * em < value.left - sign.right < 8 * em
            and not ruled(sign.right, value.left)
            and (
                not number
                or sign.left - (before := line[number - 1].right) > 0.6 * em
                or ruled(before, sign.left)
            )
        )

    lines = _lines(page.words)
    found = {
        (at, number)
        for at, line in enumerate(lines)
        for number in range(len(line) - 1)
        if apart(number, line)
    }
    # A hyphen alone can also mean that there is no value.
    if sum(lines[at][number].text == "+" for at, number in found) < 2:
        found = {(at, number) for at, number in found if lines[at][number].text not in "-–−"}
    result: list[Word] = []
    for at, line in enumerate(lines):
        for number, word in enumerate(line):
            if (at, number - 1) in found:
                sign = result.pop()
                word = word._replace(left=sign.left, text=sign.text + word.text)
            result.append(word)
    return result


def find_tables(page: Drawn) -> list[Table]:
    page = replace(page, words=_with_signs(page))
    found: list[Table] = []
    drawings: list[tuple[float, float, float, float]] = []
    for left, right, lines in _frames(page):
        found += _tables(page, left, right, lines, drawings)
    # Some columns of a table that isn't clear are worse than none.
    found = [
        table
        for table in found
        if not any(
            top < table.bottom
            and table.top < bottom
            and table.right - table.left < right - left - 24
            and (abs(table.left - left) < 12 or abs(table.right - right) < 12)
            for left, top, right, bottom in drawings
        )
    ]
    # Lines that cross only some columns can look like a table of their own.
    result: list[Table] = []
    for table in sorted(found, key=lambda table: table.left - table.right):
        if not any(
            table.top < other.bottom - 9
            and other.top < table.bottom - 9
            and table.left < other.right - 9
            and other.left < table.right - 9
            for other in result
        ):
            result.append(table)
    return sorted(result, key=lambda table: (table.top, table.left))


def _alike(rules: list[Rule]) -> list[tuple[float, float, list[float]]]:
    """Left and right end of lines that are equally wide, and the height of each."""
    result: list[tuple[float, float, list[float]]] = []
    for rule in rules:
        for left, right, lines in result:
            if abs(left - rule.start) <= 12 and abs(right - rule.end) <= 12:
                lines.append(rule.at)
                break
        else:
            result.append((rule.start, rule.end, [rule.at]))
    return result


def _frames(page: Drawn) -> list[tuple[float, float, list[float]]]:
    """Where there can be tables: left and right end, and the height of each line across."""
    frames = _alike(page.across)
    for left, right, lines in _alike(page.colored):
        beside = max(12, 0.02 * (right - left))
        # Color can also mark a part of a table that has lines, or two lines of a program.
        if len(lines) > 3 and not any(
            len(others) > 1
            and a < left + beside
            and right - beside < b
            and others[0] < lines[0] + 12
            and lines[-1] - 12 < others[-1]
            for a, b, others in frames
        ):
            near = (lines[-1] - lines[0]) / 3
            lines += [
                rule.at
                for rule in page.across
                if abs(rule.start - left) < 12
                and abs(rule.end - right) < 12
                and lines[0] - near < rule.at < lines[-1] + near
            ]
            lines.sort()
            frames.append((left, right, lines))
    for left, right, lines in frames:
        wide = right - left
        # Lines can leave out the first column, which has a name for several rows.
        first = lines[0] if len(lines) > 1 else lines[0] - wide
        short = [
            rule
            for rule in page.across
            if first < rule.at < lines[-1]
            and abs(rule.end - right) < 12
            and left + 12 < rule.start < right - 0.3 * wide
        ]
        starts = [
            rule.start
            for rule in short
            if not any(
                abs(side.at - rule.start) < 9
                and side.start < rule.at + 9
                and side.end > rule.at - 9
                for side in page.down
            )
        ]
        alike = {at: sum(abs(at - other) < 9 for other in starts) for at in starts}
        place = max(alike, key=alike.__getitem__, default=0.0)
        if starts and alike[place] > (len(lines) > 1):
            lines += [rule.at for rule in short if abs(rule.start - place) < 9]
            lines.sort()
        # The line below the names of the columns can have gaps between them.
        if len(lines) > 1:
            parts: dict[float, list[Rule]] = {}
            row = lines[1] - lines[0]  # It can also be above the first line.
            for rule in page.across:
                if (
                    lines[0] - 1.2 * row < rule.at < lines[1] - 9
                    and abs(rule.at - lines[0]) > 9
                    and left - 12 < rule.start
                    and rule.end < right + 12
                ):
                    key = next((at for at in parts if abs(at - rule.at) < 12), rule.at)
                    parts.setdefault(key, []).append(rule)
            whole = [
                max(rule.at for rule in rules)
                for rules in parts.values()
                if len(rules) > 1
                and abs(min(rule.start for rule in rules) - left) < 12
                and abs(max(rule.end for rule in rules) - right) < 12
                and sum(rule.end - rule.start for rule in rules) > 0.8 * wide
            ]
            if whole:
                lines.append(max(whole))
                lines.sort()
        # A line between two columns can reach over the first and the last line across.
        inner = [rule for rule in page.down if left + 12 < rule.at < right - 12]
        above = [r.start for r in inner if r.start < lines[0] - 12 and r.end > lines[0] + 12]
        below = [r.end for r in inner if r.start < lines[-1] - 12 and r.end > lines[-1] + 12]
        lines[:] = [*([min(above)] if above else []), *lines, *([max(below)] if below else [])]
        if end := _end_without_line(page.words, lines[-1], left, right):
            lines.append(end)
    return frames


def _end_without_line(words: list[Word], top: float, left: float, right: float) -> float | None:
    """Where a table ends that has rows below its last line, None if it hasn't."""
    end, space = top, 0.0
    inside = _inside(words, top, top + 3 * (right - left), left, right)
    for line in _lines(inside)[:60]:
        em = statistics.median(word.bottom - word.top for word in line)
        cells, text = _cells(line, em), text_of(line)
        above = min(word.top for word in line) - end
        if end > top and not space:
            space = min(above, 1.6 * em)  # between the first two rows
        if (
            above > max(0.8 * em, space + 0.2 * em)
            or len(cells) < 2
            # Columns of text are wide, and so can be the last of a table with several.
            or sum(b - a > 14 * em for a, b in map(_ends, cells)) > (len(cells) > 2)
            or _CAPTION.match(text)
            or _PART.match(text)
        ):
            break
        end = max(word.bottom for word in line)
    return end + 1 if end > top else None


def _tables(
    page: Drawn,
    left: float,
    right: float,
    lines: list[float],
    drawings: list[tuple[float, float, float, float]],
) -> list[Table]:
    """The tables between lines that are equally wide, which can be those of several.

    What is a chart or a figure goes to the drawings instead.
    """
    between = [(a, b, _inside(page.words, a, b, left, right)) for a, b in pairwise(lines)]
    heights = [word.bottom - word.top for *_, words in between for word in words]
    if not heights or right - left < 6 * (em := statistics.median(heights)):
        return []
    sides: list[Rule] = []
    for rule in sorted(rule for rule in page.down if left + 12 < rule.at < right - 12):
        # Two lines beside each other, or the borders of two cells.
        if sides and rule.at - sides[-1].at <= 3 and rule.start - sides[-1].end < 0.8 * em:
            last = sides[-1]
            sides[-1] = Rule(last.at, min(rule.start, last.start), max(rule.end, last.end))
        else:
            sides.append(rule)
    bands = [
        band
        for number, (top, bottom, words) in enumerate(between)
        if words or bottom - top > 0.8 * em
        for band in (
            _apart(page, top, bottom, left, right, words, sides, number)
            if number
            else [_Band(top, bottom, _lines(words), number)]
        )
    ]
    result = []
    for run in _runs(bands, left, right, em, sides):
        top, bottom = run[0].top, run[-1].bottom
        if _is_drawing(page, lines, len(bands), left, right, top, bottom, em):
            drawings.append((left, top, right, bottom))
        elif (
            not _runs_through(page.words, top, bottom, left, em)
            and not _runs_through(page.words, top, bottom, right, em)
            and (rows := _rows(page, run, left, right, em, sides))
        ):
            result.append(Table(left, top, right, bottom, rows))
    return result


def _apart(
    page: Drawn,
    top: float,
    bottom: float,
    left: float,
    right: float,
    words: list[Word],
    sides: list[Rule],
    number: int,
) -> list[_Band]:
    """Split what is between two lines where others cross only some of the columns.

    A cell that they leave out belongs to the first of its rows.
    """
    high = 0.9 * (bottom - top)
    edges = [left, *(r.at for r in sides if min(r.end, bottom) - max(r.start, top) > high), right]
    inner = [
        rule
        for rule in page.across
        if top + 9 < rule.at < bottom - 9
        and rule.end - rule.start < right - left - 12
        and any(abs(rule.start - edge) < 9 for edge in edges)
        and any(abs(rule.end - edge) < 9 for edge in edges)
    ]
    if len(edges) < 3 or not inner:
        return [_Band(top, bottom, _lines(words), number)]
    levels = [top]
    for rule in inner:
        if rule.at - levels[-1] > 9:
            levels.append(rule.at)
    parts: list[list[Word]] = [[] for _ in levels]
    for word in words:
        x = (word.left + word.right) / 2
        above = max(
            (rule.at for rule in inner if rule.at < _middle(word) and rule.start < x < rule.end),
            default=top,
        )
        parts[max(n for n, level in enumerate(levels) if level <= above + 9)].append(word)
    return [
        _Band(a, b, _lines(part), number)
        for a, b, part in zip(levels, [*levels[1:], bottom], parts, strict=True)
        if part
    ]


def _runs(
    bands: list[_Band], left: float, right: float, em: float, sides: list[Rule]
) -> list[list[_Band]]:
    """Bands below each other that look like parts of one table, not like text between two."""

    def split(band: _Band) -> bool:
        high = 0.7 * (band.bottom - band.top)
        return any(min(rule.end, band.bottom) - max(rule.start, band.top) > high for rule in sides)

    def rows(band: _Band) -> int:
        """How many lines have several cells, 0 if more of them are running text."""
        count = running = 0
        for line in band.lines:
            a, b = _ends(line)
            several = len(_cells(line, em, sides)) > 1
            count += several
            running += not several and a < left + 2 * em and b > left + 0.6 * (right - left)
        return 0 if running > count else count

    def captioned(band: _Band) -> bool:
        return bool(_CAPTION.match(text_of([word for line in band.lines[:2] for word in line])))

    result: list[list[_Band]] = []
    run: list[_Band] = []
    for band in bands:
        table = bool(band.lines) and not captioned(band)
        # A single line can be the title of the rows below it.
        title = len(band.lines) == 1 and band.bottom - band.top < 3 * em
        near = bool(run) and abs(run[-1].bottom - band.top) < 0.8 * em
        if table and near and (split(band) or rows(band) or title):
            run.append(band)
        elif table and (split(band) or 2 * rows(band) >= len(band.lines)):
            result.append(run := [band])
        else:
            run = []
    for run in result:
        while run and not (split(run[-1]) or rows(run[-1])):
            run.pop()
    return [run for run in result if run]


def _is_drawing(
    page: Drawn,
    lines: list[float],
    bands: int,
    left: float,
    right: float,
    top: float,
    bottom: float,
    em: float,
) -> bool:
    """Whether curves or slanted lines are around: then it is a chart or a figure."""
    # Its frame can reach over neighbouring strips of the same kind.
    near = 3 * max(bottom - top, 2 * em)
    for line in reversed([line for line in lines if line < top - 3]):
        if top - line > near:
            break
        top = line
    for line in [line for line in lines if line > bottom + 3]:
        if line - bottom > near:
            break
        bottom = line
    high, wide = (bottom - top, right - left) if bands < 2 else (0, 0)
    points = sum(
        left - wide < x < right + wide and top - high < y < bottom + high for x, y in page.curves
    )
    return points > (20 if high else 4)


def _runs_through(words: list[Word], top: float, bottom: float, edge: float, em: float) -> bool:
    """Whether sentences run across this edge, as they do in a form."""
    near = [
        word
        for word in words
        if top < _middle(word) < bottom
        and edge - 40 * em < word.left
        and word.right < edge + 40 * em
    ]
    lines = _lines(near)
    through = sum(
        any(
            one.right <= edge + 12 and edge - 12 <= other.left < one.right + 0.5 * em
            for one, other in pairwise(line)
        )
        or any(word.left < edge - 12 and edge + 12 < word.right for word in line)
        for line in lines
    )
    return through > 0.2 * len(lines)


def _names_above(page: Drawn, top: float, left: float, right: float, em: float) -> list[list[Word]]:
    """Lines right above a table that can be the names of its columns."""
    result: list[list[Word]] = []
    below = top
    near = [word for word in _inside(page.words, 0, top, left, right) if word.top > top - 6 * em]
    for line in reversed(_lines(near)):
        text, low = text_of(line), max(word.bottom for word in line)
        # There can be a line between names of several columns and those of each.
        between = any(
            low - 0.3 * em < rule.at < below
            and rule.start < right
            and rule.end > left
            and rule.end - rule.start < right - left - 12
            for rule in page.across
        )
        if (
            below - low > (1.4 if between else 0.8) * em
            or _CAPTION.match(text)
            or _PART.match(text)
            or _SECTION.match(text)
        ):
            break
        result.insert(0, line)
        below = min(word.top for word in line)
    return result


def _gaps(body: list[Row], em: float, left: float, right: float) -> list[tuple[float, float]]:
    """Where the columns are apart: where no cell is, other than those over several columns."""
    lines = [list(map(_ends, line)) for line in body]
    several = [line for line in lines if len(line) > 1]
    if len(several) > 2:
        # A title of the rows below is in the middle or at the start of its line.
        cells = [cell for line in several for cell in line]
        lines = [
            line
            for line in lines
            if len(line) > 1
            or line[0][0] > left + 2 * em
            and abs(sum(line[0]) - left - right) > 3 * em
            or not any(min(line[0][1], b) > max(line[0][0], a) for a, b in cells)
        ]

    def shared(one: tuple[float, float], other: tuple[float, float]) -> float:
        return min(one[1], other[1]) - max(one[0], other[0])

    single = []
    for number, line in enumerate(lines):
        for cell in line:
            over = alike = 0  # lines where the cell is over several others, or just as one
            for other, others in enumerate(lines):
                if other == number:
                    continue
                touched = [
                    c for c in others if shared(cell, c) > min(0.2 * em, 0.5 * (c[1] - c[0]))
                ]
                if len(touched) > 1:
                    over += 1
                elif touched:
                    widest = max(cell[1] - cell[0], touched[0][1] - touched[0][0])
                    alike += shared(cell, touched[0]) > 0.7 * widest
            if not over or over < alike:
                single.append((cell[0] + 0.2 * em, cell[1] - 0.2 * em))
    result = []
    end = math.inf
    for a, b in sorted(single):
        if a - end > 0.6 * em:
            result.append((end, a))
        end = b if end == math.inf else max(end, b)
    return result


class _Columns:
    """The columns of a table, and which of them a cell is in."""

    def __init__(self, places: list[float], body: list[Row], em: float, sides: list[Rule]) -> None:
        self.spans = list(pairwise([-math.inf, *places, math.inf]))
        self.em, self.sides = em, sides
        # Left and right ends of the cells that are in only one column.
        self.single: list[list[tuple[float, float]]] = [[] for _ in self.spans]
        self._add(self.single, body)
        self.extents = self.extents_with([])

    def __len__(self) -> int:
        return len(self.spans)

    def _add(self, single: list[list[tuple[float, float]]], lines: list[Row]) -> None:
        for cell in (cell for line in lines for cell in line):
            first, *more = self.of(cell)
            if not more:
                single[first].append(_ends(cell))

    def extents_with(self, names: list[Row]) -> list[tuple[float, float] | None]:
        """From where to where the cells of each column are."""
        single = [list(ends) for ends in self.single]
        self._add(single, names)
        return [
            (min(a for a, _ in ends), max(b for _, b in ends)) if ends else None for ends in single
        ]

    def of(self, cell: Cell) -> list[int]:
        """The columns that a cell is over, at least one."""
        a, b = _ends(cell)
        least = min(0.3 * (b - a), 0.5 * self.em)
        shares = [min(b, right) - max(a, left) for left, right in self.spans]
        most = max(shares)
        return [number for number, share in enumerate(shares) if share > least or share == most]

    def nearest(self, cell: Cell) -> int:
        """The column that a name is over."""
        a, b = _ends(cell)
        away = {}
        for number, extent in enumerate(self.extents):
            if extent:
                left, right = extent
                beside = max(0, a - right, left - b)
                away[number] = beside + min(
                    abs(a - left), abs(b - right), abs(a + b - left - right) / 2
                )
        return min(away, key=away.__getitem__) if away else self.of(cell)[0]

    def row(self, line: list[Word]) -> Row:
        result: Row = [[] for _ in self.spans]
        cells = _cells(line, self.em, self.sides)
        for cell in cells:
            where = self.of(cell)
            if len(cells) == 1 and len(where) > 1:
                result[0] = cell  # a title of the rows below
                break
            parts = self._parts(cell) if len(where) > 1 else None
            for number, words in (parts or {where[0]: cell}).items():
                result[number].extend(words)
        return result

    def _parts(self, cell: Cell) -> dict[int, Cell] | None:
        """The words of a cell by column, if each part is where the cells of its column are."""
        parts: dict[int, Cell] = {}
        for word in cell:
            most = max(
                range(len(self)),
                key=lambda n: min(word.right, self.spans[n][1]) - max(word.left, self.spans[n][0]),
            )
            parts.setdefault(most, []).append(word)
        first = min(parts)
        if len(parts) > 1 and all(
            self._aligned(words, number) for number, words in parts.items() if number > first
        ):
            return parts
        return None

    def _aligned(self, words: Cell, number: int) -> bool:
        """Whether words begin, end or have their middle where most cells of a column do."""
        others, (a, b) = self.single[number], _ends(words)
        return any(
            2 * sum(abs(away) < 0.25 * self.em for away in distances) > len(others)
            for distances in (
                [a - c for c, _ in others],
                [b - d for _, d in others],
                [(a + b - c - d) / 2 for c, d in others],
            )
        )


def _rows(
    page: Drawn, run: list[_Band], left: float, right: float, em: float, sides: list[Rule]
) -> list[Row] | None:
    """Put the words of a table into rows and columns. None if it isn't clear where they belong."""
    top, bottom = run[0].top, run[-1].bottom
    above = _names_above(page, top, left, right, em)
    start = run[1].top if len(run) > 1 else top
    high = 0.8 * (bottom - start)
    ruled: list[float] = []
    for at in sorted(r.at for r in sides if min(r.end, bottom) - max(r.start, start) > high):
        if not ruled or at - ruled[-1] > 0.5 * em:
            ruled.append(at)
    bands = [band.lines for band in run]
    alone = len(bands) < 2  # There is no line below the names, if it has names at all.
    if alone:
        if not ruled and (not above or len(bands[0]) < 2):
            return None
        bands = [bands[0][:1], bands[0][1:]]
    lines = [line for part in bands[0 if alone and not ruled else 1 :] for line in part]
    if not lines:
        return None
    body = [_cells(line, em, sides) for line in lines]
    gaps = [(a - 8, b + 8) for a, b in _gaps(body, em, left, right)]
    # The gap that each line is in. A narrow cell can be right beside it, with another gap.
    lined = {max(gaps, key=lambda gap: min(at - gap[0], gap[1] - at)) for at in ruled if gaps}
    places = list(ruled)
    for a, b in gaps:
        if (a, b) not in lined or not any(a <= at <= b for at in ruled):
            # Lines between the names tell better than the middle where a column ends.
            between = [r.at for r in sides if r.start < start and a + 8 <= r.at <= b - 8]
            places.append(between[0] if len(between) == 1 else (a + b) / 2)
    places.sort()
    gaps += [(at - 9, at + 9) for at in ruled]
    others = sum(
        top < rule.start and rule.end < bottom and not any(a < rule.at < b for a, b in gaps)
        for rule in sides
    )
    if not places or others > 2:
        return None  # The fields of a form are ruled differently in every row.
    columns = _Columns(places, body, em, sides)

    first = [columns.row(line) for line in bands[0]]
    if above and any(
        2 * sum(bool(cell) and _only_values(cell) for cell in row[1:]) >= len(columns) - 1
        for row in first
    ):
        named = {columns.nearest(cell) for line in above for cell in _cells(line, em, widest=0.45)}
        if 2 * len(named) >= len(columns):
            if alone:
                bands = [[*bands[0], *bands[1]]]
                alone = False
            highest = min(word.top for word in above[0]) - 2
            bands.insert(0, above)
            run = [_Band(highest, run[0].top, above, -1), *run]
            top = highest
            first = [columns.row(line) for line in above]
    if alone and not ruled:
        return None
    head = _names(page, run, bands, first, columns, left, right, top)
    rows = _body(run, bands[1:] if head else bands, columns)
    if head is None:
        head = [_sideways(page, columns, n, left, right, top, top) for n in range(len(columns))]
    return [head, *(row for row, _ in rows)] if _is_sound(head, rows, run, em) else None


def _sideways(
    page: Drawn,
    columns: _Columns,
    number: int,
    left: float,
    right: float,
    top: float,
    lowest: float,
) -> Cell:
    """The name of a column that is written from the bottom to the top."""
    (start, end), em = columns.spans[number], columns.em
    lines: list[list[Word]] = []
    inside = [
        word
        for word in page.sideways
        if max(start, left) < (word.left + word.right) / 2 < min(end, right)
        and top - 20 * em < word.top
        and word.bottom < lowest + 0.5 * em
    ]
    for word in sorted(inside, key=lambda word: word.left):
        for line in lines:
            wide = min(word.right - word.left, line[0].right - line[0].left)
            if min(word.right, line[0].right) - max(word.left, line[0].left) > 0.5 * wide:
                line.append(word)
                break
        else:
            lines.append([word])
    result = []
    for line in lines:
        text, end = "", -math.inf
        for word in sorted(line, key=lambda word: -word.bottom):
            text += ("" if end - word.bottom < 0.15 * em else " ") + word.text
            end = word.top
        # As if it was upright, right above the table.
        result.append(Word(line[0].left, top - em, line[0].right, top, text))
    return result


def _listed(cells: list[Cell], em: float) -> int:
    """Whether the lines of a column are entries of their own, 2 if that is certain, 0 for one text."""
    cut = any(cell[-1].text.endswith((",", ";")) for cell in cells[:-1])
    if all(map(_only_values, cells)) and not cut:
        return 2
    limit = max(_ends(cell)[1] for cell in cells)
    return int(any(_fits(upper, lower, limit, em) for upper, lower in pairwise(cells)))


def _fits(upper: Cell, lower: Cell, limit: float, em: float) -> bool:
    """Whether the first word of the lower line would have had place in the upper one."""
    free = limit - _ends(_lines(upper)[-1])[1]
    return free > lower[0].right - lower[0].left + 0.3 * em


def _is_outdented(upper: Cell, lower: Cell, em: float) -> bool:
    """Whether a line begins left of the one above it, and doesn't have its middle below that."""
    (a, b), (c, d) = _ends(_lines(upper)[-1]), _ends(lower)
    return a - c > 0.5 * em and abs(a + b - c - d) > em


def _names(
    page: Drawn,
    run: list[_Band],
    bands: list[list[list[Word]]],
    first: list[Row],
    columns: _Columns,
    left: float,
    right: float,
    top: float,
) -> Row | None:
    """The names of the columns, None if the first band has rows with values instead.

    Markdown has one row for them, so a title over several columns is part of each of their names.
    """
    em, sides, count = columns.em, columns.sides, len(columns)
    entries = [[row[n] for row in first if row[n]] for n in range(count)]
    lists = sum(len(cells) > 1 and _listed(cells, em) == 2 for cells in entries)
    if len(first) > 1 and 2 * lists >= count - 1:
        return None
    if all(len(cells) == 1 and _only_values(cells[0]) for cells in entries[1:]):
        turned = [_sideways(page, columns, n, left, right, top, top) for n in range(count)]
        if 2 * sum(map(bool, turned)) >= count:
            return None
    heads = [_cells(line, em, sides, 0.45) for line in bands[0]]
    end = run[0].bottom
    # There can be a line between titles of several columns and the names of each.
    if len(bands) > 2 and len(bands[1]) < 3:
        below = [_cells(line, em, sides, 0.45) for line in bands[1]]
        names = [cell for line in below for cell in line]
        titled = {n for line in heads for cell in line for n in columns.of(cell)}
        if (
            (2 * sum(map(len, heads)) < count or run[0].number == run[1].number)
            and len(names) > 0.6 * count
            and len(titled) < count
            and not any(_only_values(cell) and not _YEAR.fullmatch(cell[0].text) for cell in names)
        ):
            bands[:2] = [[*bands[0], *bands[1]]]
            heads += below
            end = run[1].bottom
            run[:2] = [_Band(run[0].top, end, bands[0], run[0].number)]
    filled = [{n for cell in cells for n in columns.of(cell)} for cells in heads]
    extents = columns.extents_with(heads)

    def titles(number: int) -> list[range | None]:
        """The columns below each of these cells, if together they stand over all the names."""
        cells = heads[number]
        names = set().union(*filled[number + 1 :])
        last = max(names, default=0)
        for start in range(columns.of(cells[0])[0] + 1):
            result: list[range | None] = []
            begin, widest = start, 0
            for cell in cells:
                a, b = _ends(cell)
                over = next(
                    (
                        range(begun, n + 1)
                        for begun in (begin, begin + 1)  # One column can have no title.
                        for n in range(begun, last + 1)
                        if (lower := extents[begun])
                        and (upper := extents[n])
                        and (away := abs(lower[0] + upper[1] - a - b)) < 2 * em
                        and not any(
                            lower[1] < rule.at < upper[0]
                            and rule.start < _middle(cell[0]) < rule.end
                            for rule in sides
                        )
                        and (
                            begun == begin
                            and away < 1.2 * em
                            or n > begun
                            and 2 * (b - a) > upper[1] - lower[0]
                        )
                    ),
                    None,
                )
                if over is None:
                    break
                result.append(over)
                begin, widest = over.stop, max(widest, len(over))
            if (
                len(result) == len(cells)
                and begin == last + 1
                and names.issuperset(range(start, last + 1))
                and widest > 1
            ):
                return result
        return [None] * len(cells)

    def between(number: int, cell: Cell) -> range | None:
        """The columns between the lines down beside a title, if it is the only one there."""
        (a, b), middle = _ends(cell), _middle(cell[0])
        ends = [left, *(rule.at for rule in sides if rule.start < middle < rule.end), right]
        start = max((at for at in ends if at < a + 3), default=left)
        stop = min((at for at in ends if at > b - 3), default=right)
        over = [n for n, (c, d) in enumerate(columns.spans) if start < min(d, right) - em < stop]
        alone = sum(start < sum(_ends(other)) / 2 < stop for other in heads[number]) == 1
        low = max(word.bottom for word in cell)
        if not (
            len(ends) > 2
            and len(over) > 1
            and alone
            and abs(a + b - start - stop) < 0.2 * (stop - start)
            and set().union(*filled[number + 1 :]).issuperset(over)
        ):
            return None
        result = range(over[0], over[-1] + 1)
        # Without a line below it, it can be the first line of the name in the middle.
        lined = len(over) % 2 == 0 or any(
            rule.start < a + 3 and rule.end > b - 3 and -0.3 * em <= rule.at - low < em
            for rule in page.across
        )
        more = heads[number + 1] if number + 1 < len(heads) else []
        return result if lined or any(between(number + 1, c) == result for c in more) else None

    head: Row = [[] for _ in range(count)]
    for number, cells in enumerate(heads):
        for cell, below in zip(cells, titles(number), strict=True):
            (a, b), low = _ends(cell), max(word.bottom for word in cell)
            # A line below it that is wider tells which columns it is the title of.
            under = next(
                (
                    rule
                    for rule in page.across
                    if top + 4 < rule.at < end - 4
                    and -0.3 * em <= rule.at - low < em
                    and (
                        rule.start - 6 <= a
                        and b <= rule.end + 6
                        or abs(a + b - rule.start - rule.end) < em
                        and b - a < 1.5 * (rule.end - rule.start)
                    )
                    # It tells nothing if it is below another title as well.
                    and not any(
                        d - c > em and rule.start < c and d < rule.end
                        for (_, c), (d, _) in pairwise(map(_ends, cells))
                    )
                ),
                None,
            )
            inside = between(number, cell)
            where: Iterable[int] = inside or below or [columns.nearest(cell)]
            if under and not inside:
                # The line can end a little beside what is in its last column.
                where = [
                    n
                    for n, span in enumerate(columns.spans)
                    for c, d in [extents[n] or span]
                    if min(under.end, d) - max(under.start, c) > min(em, 0.5 * (d - c))
                ]
            for n in where:
                head[n].extend(cell)
    return [
        cell or _sideways(page, columns, n, left, right, top, end) for n, cell in enumerate(head)
    ]


def _body(
    run: list[_Band], bands: list[list[list[Word]]], columns: _Columns
) -> list[tuple[Row, int]]:
    """The rows below the names, and the number of the band that each is in."""
    em, count = columns.em, len(columns)
    numbers = [band.number for band in run][-len(bands) :] if len(run) > 1 else [0] * len(bands)
    parts_of = [[columns.row(line) for line in lines] for lines in bands]
    every = [row for parts in parts_of for row in parts]
    limits = [max((_ends(row[n])[1] for row in every if row[n]), default=0) for n in range(count)]
    starts = [row[0][0].text for row in every if row[0]]
    items = sum(bool(_ITEM.fullmatch(text)) for text in starts) >= max(3, 0.3 * len(starts))
    # There can be a line below every row.
    ruled = len(bands) >= (2 if columns.sides else 3)
    result: list[tuple[Row, int]] = []
    for number, lines, parts in zip(numbers, bands, parts_of, strict=True):
        entries = [[row[n] for row in parts if row[n]] for n in range(count)]
        most = max(map(len, entries))
        kinds = [(len(cells), _listed(cells, em)) for cells in entries if len(cells) > 1]
        several = sum(kind for size, kind in kinds if size == most or kind == 2)
        short = (
            count > 2
            and all(sum(map(bool, row)) >= 0.8 * count for row in parts)
            and 2 * sum(all(len(cell) < 3 for cell in cells) for cells in entries) >= count
        )
        if most > 1 and ruled and several < 2 and not short:
            whole = [[word for row in parts for word in row[n]] for n in range(count)]
            result.append((whole, number))
            continue
        rows: list[Row] = []
        for row in _centered(lines, parts, em):
            filled = [n for n, cell in enumerate(row) if cell]
            before = rows[-1] if rows else []
            if before and filled == [0] and not before[0] and not rows[0][0]:
                # The name of several rows is between them.
                (rows[0] if ruled else before)[0] = row[0]
            elif (
                before
                and all(before[n] and not _only_values(row[n]) for n in filled)
                and not (row[0] and _is_outdented(before[0], row[0], em))
                and (
                    items
                    and row[0]
                    and not _ITEM.fullmatch(row[0][0].text)
                    or len(filled) < sum(map(bool, before))
                    and not any(
                        _only_values(before[n]) or _fits(before[n], row[n], limits[n], em)
                        for n in filled
                    )
                )
            ):  # The line before was too full for its next word.
                for n in filled:
                    before[n] = before[n] + row[n]
            else:
                rows.append(row)
        names = [row for row in rows if row[0]]
        if ruled and len(rows) > 2 and len(names) == 1 and names[0] is not rows[0]:
            rows[0][0], names[0][0] = names[0][0], []
        result += [(row, number) for row in rows]
    return result


def _centered(lines: list[list[Word]], parts: list[Row], em: float) -> list[Row]:
    """Put lines together that are half a line above and below the one line of other cells."""
    places = [statistics.median(map(_middle, line)) for line in lines]
    used = [{n for n, cell in enumerate(row) if cell} for row in parts]
    result: list[Row] = []
    done = 0
    for first in range(len(parts)):
        if first < done:
            continue
        for center in range(first + 1, min(first + 5, (len(parts) - 1 + first) // 2 + 1)):
            last = 2 * center - first
            around = set().union(*(used[n] for n in range(first, last + 1) if n != center))
            if (
                places[center + 1] - places[center - 1] < 1.9 * em
                and not around & used[center]
                and len(around) < len(used[center])
                and max(b - a for a, b in pairwise(places[first : last + 1])) < 1.5 * em
                and abs(places[center] * 2 - places[first] - places[last]) < 0.5 * em
            ):
                group = parts[first : last + 1]
                result.append([[w for row in group for w in row[n]] for n in range(len(group[0]))])
                done = last + 1
                break
        else:
            result.append(parts[first])
    return result


def _is_sound(head: Row, rows: list[tuple[Row, int]], run: list[_Band], em: float) -> bool:
    """Whether this looks like a table, and not like a chart, a form or columns of text."""
    count = len(head)
    cells = [cell for row, _ in rows for cell in row if cell]
    wide = [b - a > 18 * em for cell in cells for a, b in map(_ends, _lines(cell))]
    values = [cell for cell in cells if any(map(_is_value, cell))]
    crowded = sum(
        len(cell) > 1
        and all(map(_is_value, cell))
        and not any(word.text[0] in "±([" or word.text[-1] in ",;" for word in cell)
        and not all(re.fullmatch(r"\d{3}%?", word.text) for word in cell[1:])  # "12 345"
        for cell in values
    )
    numbers = [band.number for band in run]
    # A cell beside several rows counts in each of them.
    filled = [
        sum(
            any(
                other[n]
                for other, place in rows
                if other is row or place == number and numbers.count(number) > 1
            )
            for n in range(count)
        )
        for row, number in rows
    ]
    text = "".join(word.text for cell in cells for word in cell)
    unknown = sum(letter == "\ufffd" or "\ue000" <= letter <= "\uf8ff" for letter in text)
    full, named = sum(filled) / (len(rows) * count or 1), sum(map(bool, head))
    # The lines of a program have numbers, and "Input:" or nothing above them.
    firsts = [row[0][0].text.rstrip(".:") for row, _ in rows if len(row[0]) == 1]
    steps = [int(text) for text in firsts if re.fullmatch(r"[0-9]{1,3}", text)]
    program = (
        count == 2
        and sum(after - before == 1 for before, after in pairwise(steps)) > 3
        and (not head[0] or head[0][-1].text.endswith(":"))
    )
    return bool(rows) and not (
        program
        or 2 * sum(wide) > len(wide)
        or crowded > max(1, 0.15 * len(values))
        or not named
        and full < 0.7
        or 0 < 2 * named < count
        and full < 0.8
        or 2 * sum(size > 1 for size in filled) < len(rows)
        or len(rows) < 2
        and (len(run) < 2 or named < count)
        or unknown > 0.02 * len(text)
    )
