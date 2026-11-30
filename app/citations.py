"""Resolve literal Markdown spans against the captured tile and its DOM evidence."""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Literal
from urllib.parse import quote, urlencode

from PIL import Image
from pydantic import BaseModel

from app.store import Store


class SpanCitation(BaseModel):
    job_id: str
    url: str
    markdown_sha256: str
    span: str
    start_char: int
    end_char: int
    tile_index: int
    tile_sha256: str
    source_y_offset: float | None
    path: str
    support: Literal["tile", "dom_element"]
    y0_px: int | None = None
    y1_px: int | None = None
    highlight: str | None = None


class CitationError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


_SOURCE = re.compile(r"<!-- source: tile_(\d{1,10}),")
_SOURCE_HASH = re.compile(r", sha256=([a-f0-9]{64})(?=,| )")
_SOURCE_COMMENT = re.compile(r"<!-- source:[\s\S]*?-->")
_LINK_DESTINATION = re.compile(r"\]\(([^)\n]*)\)")
_MARKDOWN_CONTROL = re.compile(
    r"(?P<appendix>^## Links Appendix\r?\n<!-- links-appendix:)"
    r"|(?P<fence>^ {0,3}(?P<run>`{3,}|~{3,})(?P<info>[^\r\n]*)(?:\r?\n|\Z))"
    r"|(?P<indented>^(?: {4}|\t)[^\r\n]*(?:\r?\n|\Z))"
    r"|(?P<inline>`+)"
    r"|(?P<comment><!--[\s\S]*?(?:-->|\Z))",
    re.MULTILINE,
)


def _citation_regions(markdown: str) -> tuple[list[tuple[int, int, str, int]], list[tuple[int, int]]]:
    """Keep exact offsets while distinguishing source metadata from visible code.

    Source comments split evidence regions. Fenced/indented code and inline code
    remain visible, but their example comments and appendix headings are literal
    text. Unclosed fences protect the remainder of the document the same way.
    """
    regions: list[tuple[int, int, str, int]] = []
    code: list[tuple[int, int]] = []
    cursor = visible_start = 0
    marker = ""
    marker_start = 0
    document_end = len(markdown)
    while match := _MARKDOWN_CONTROL.search(markdown, cursor):
        cursor = match.end()
        if match["appendix"] is not None:
            document_end = match.start()
            break
        if match["fence"] is not None:
            run = match["run"]
            if run[0] == "`" and "`" in match["info"]:
                # Backticks in an opener's info string make it an inline run.
                opening = match.start("run")
                cursor = match.end("run")
            else:
                closing = re.compile(
                    rf"^ {{0,3}}{re.escape(run[0])}{{{len(run)},}}[ \t]*(?:\r?\n|\Z)",
                    re.MULTILINE,
                ).search(markdown, cursor)
                cursor = closing.end() if closing else len(markdown)
                code.append((match.start(), cursor))
                continue
        elif match["inline"] is not None:
            run, opening = match["inline"], match.start()
        elif match["indented"] is not None:
            code.append((match.start(), cursor))
            continue
        else:
            regions.append((visible_start, match.start(), marker, marker_start))
            comment = match["comment"]
            if comment.startswith("<!-- source:"):
                marker = comment
                marker_start = match.start()
            visible_start = cursor
            continue
        closing = re.compile(rf"(?<!`){re.escape(run)}(?!`)").search(markdown, cursor)
        if closing:
            cursor = closing.end()
            code.append((opening, cursor))
    regions.append((visible_start, document_end, marker, marker_start))
    return regions, code


def _locate_span(
    markdown: str,
    span: str,
    *,
    start_char: int | None = None,
    known_sources: set[tuple[int, str]] | None = None,
) -> tuple[int, int, str, str]:
    """Resolve an exact occurrence, refusing ambiguity when no offset is supplied."""
    if start_char is not None:
        if type(start_char) is not int or start_char < 0:
            raise CitationError(422, "invalid_offset", "Character offset must be a nonnegative integer")
        if markdown[start_char : start_char + len(span)] != span:
            raise CitationError(409, "span_mismatch", "Span does not match the requested character offset")
    regions, code = _citation_regions(markdown)
    position: int | None = None
    region_start = 0
    source = ""
    for start, end, marker, marker_start in regions:
        if start_char is not None:
            hit = start_char if start <= start_char and start_char + len(span) <= end else -1
        else:
            hit = markdown.find(span, start, end)
        if hit != -1:
            if start_char is None and (
                position is not None or markdown.find(span, hit + 1, end) != -1
            ):
                raise CitationError(409, "ambiguous_span", "Span appears more than once")
            position, source, region_start = hit, marker, marker_start
    if position is None:
        if start_char is not None:
            raise CitationError(409, "source_unavailable", "Selected span crosses or contains generated metadata")
        raise CitationError(404, "span_not_found", "Span absent from captured Markdown")
    if any(
        match.start(1) < position + len(span) and match.end(1) > position
        and not any(start <= match.start() < end for start, end in code)
        for match in _LINK_DESTINATION.finditer(markdown)
    ):
        # Destinations may have been resolved or replaced using the DOM.
        raise CitationError(409, "source_unavailable", "Link destinations are not visual evidence")
    index = _SOURCE.match(source)
    digest = _SOURCE_HASH.search(source)
    if not index or not digest:
        raise CitationError(409, "source_unavailable", "Span has no verifiable tile marker")
    if known_sources:
        # Stitching can insert a real tile boundary inside an OCR chunk's
        # unclosed fence/code span. Do not mistake that boundary for a literal
        # example and silently attribute later text to the preceding tile.
        for code_start, code_end in code:
            if code_end <= region_start or code_start >= position + len(span):
                continue
            for hidden in _SOURCE_COMMENT.finditer(markdown, max(code_start, region_start), code_end):
                hidden_index = _SOURCE.match(hidden[0])
                hidden_digest = _SOURCE_HASH.search(hidden[0])
                if not hidden_index or not hidden_digest or hidden.start() >= position + len(span):
                    continue
                identity = (int(hidden_index[1]), hidden_digest[1])
                if identity in known_sources and (
                    identity != (int(index[1]), digest[1]) or hidden.end() > position
                ):
                    raise CitationError(
                        409, "source_unavailable",
                        "Code contains a captured tile boundary; source attribution is uncertain",
                    )
    return position, int(index[1]), digest[1], source


def _coordinate(value: object) -> float:
    """Read a JSON number in floating-point geometry space; invalid values become NaN."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return float(value)
        except OverflowError:
            pass
    return math.nan


def _check_source_geometry(marker: str, tile: dict[str, Any]) -> None:
    """Cross-check the geometry recorded at stitch time before projecting DOM boxes."""
    fields = {
        "y": "source_y_offset",
        "height": "height",
        "scale_x": "scale_x",
        "scale_y": "scale_y",
        "dpr": "device_scale_factor",
        "viewport_y": "viewport_y_offset",
    }
    for key, value in re.findall(r", (y|height|scale_x|scale_y|dpr|viewport_y)=([^, ]+)", marker):
        stored = _coordinate(tile.get(fields[key]))
        try:
            recorded = float(value)
        except ValueError:
            recorded = math.nan
        # Effective scales are serialized with eight significant digits.
        if not math.isfinite(stored) or not math.isclose(
            stored, recorded, rel_tol=1e-7, abs_tol=1e-8
        ):
            raise CitationError(
                409, "source_mismatch", "Tile geometry disagrees with source marker"
            )


def _element_band(
    span: str, tile: dict[str, Any], overlays: list[dict[str, Any]]
) -> tuple[int, int] | None:
    """Map a fully visible, unique DOM element band into this tile's pixel space."""
    top, height, scale, dpr, viewport, width, scale_x = (
        _coordinate(tile.get(key))
        for key in (
            "source_y_offset",
            "height",
            "scale_y",
            "device_scale_factor",
            "viewport_y_offset",
            "width",
            "scale_x",
        )
    )
    if not all(math.isfinite(v) for v in (top, height, scale, dpr, viewport, width, scale_x)):
        return None
    if min(height, scale, dpr, width, scale_x) <= 0:
        return None
    normalized = " ".join(span.split())
    band = None
    for overlay in overlays:
        if _coordinate(overlay.get("viewport_y_offset")) != viewport:
            continue
        text, box = overlay.get("text"), overlay.get("css_box")
        if not isinstance(text, str) or normalized not in text or not isinstance(box, dict):
            continue
        y, h = _coordinate(box.get("y")), _coordinate(box.get("height"))
        if not math.isfinite(y) or not math.isfinite(h) or h <= 0:
            return None
        start, end = (y - top) * dpr * scale, (y + h - top) * dpr * scale
        if end <= 0 or start >= height:
            continue
        x, w = _coordinate(box.get("x")), _coordinate(box.get("width"))
        if not math.isfinite(x) or not math.isfinite(w) or w <= 0:
            return None
        left, right = x * dpr * scale_x, (x + w) * dpr * scale_x
        if right <= 0 or left >= width:
            continue
        if not (0 <= left < right <= width and 0 <= start < end <= height):
            return None
        candidate = (math.floor(start), math.ceil(end))
        if band is not None and band != candidate:
            return None
        band = candidate
    return band


def cite_span(
    store: Store,
    job_id: str,
    span: str,
    *,
    start_char: int | None = None,
    markdown_sha256: str | None = None,
) -> SpanCitation:
    if not span.strip():
        raise CitationError(422, "empty_span", "Span must contain text")
    record = store.fetch_run(job_id)
    if record is None:
        raise CitationError(404, "job_not_found", "Job not found")
    if record.status != "DONE":
        raise CitationError(409, "capture_incomplete", "Citations require a completed capture")
    try:
        markdown_bytes = store.resolve_artifact(job_id, "out.md").read_bytes()
    except FileNotFoundError as exc:
        raise CitationError(404, "markdown_unavailable", "Markdown not available") from exc
    document_digest = hashlib.sha256(markdown_bytes).hexdigest()
    if markdown_sha256 is not None:
        if not isinstance(markdown_sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", markdown_sha256):
            raise CitationError(422, "invalid_revision", "Expected a 64-character hexadecimal Markdown digest")
        if document_digest != markdown_sha256.lower():
            raise CitationError(409, "stale_capture", "Captured Markdown changed; repeat the search or extraction before citing")
    artifacts = store.read_artifacts(job_id)
    known_sources = {
        (tile["index"], tile["sha256"])
        for tile in artifacts
        if isinstance(tile, dict) and type(tile.get("index")) is int
        and isinstance(tile.get("sha256"), str)
    }
    position, index, digest, marker = _locate_span(
        markdown_bytes.decode("utf-8"), span, start_char=start_char, known_sources=known_sources,
    )
    path = f"artifact/tiles/tile_{index:04d}.png"
    tiles = [t for t in artifacts if isinstance(t, dict) and t.get("index") == index]
    if len(tiles) != 1 or tiles[0].get("sha256") != digest or tiles[0].get("path") != path:
        raise CitationError(409, "source_mismatch", "Tile manifest does not match source marker")
    tile = tiles[0]
    _check_source_geometry(marker, tile)
    try:
        with store.resolve_artifact(job_id, path).open("rb") as image:
            if hashlib.file_digest(image, "sha256").hexdigest() != digest:
                raise CitationError(409, "source_mismatch", "Stored tile does not match source marker")
            image.seek(0)
            with Image.open(image, formats=["PNG"]) as png:
                if png.size != (tile.get("width"), tile.get("height")):
                    raise CitationError(409, "source_mismatch", "PNG dimensions disagree with the tile manifest")
    except FileNotFoundError as exc:
        raise CitationError(409, "tile_unavailable", "Source tile is missing") from exc
    except (OSError, Image.DecompressionBombError) as exc:
        raise CitationError(409, "source_mismatch", "Source tile is not a readable PNG") from exc
    band = _element_band(span, tile, store.read_dom_overlay(job_id))
    if band is None:
        try:
            manifest = store.read_manifest(job_id)
        except (FileNotFoundError, ValueError) as exc:
            raise CitationError(409, "source_unavailable", "Capture manifest unavailable") from exc
        semantic = manifest.get("semantic_post_summary") or {}
        if semantic.get("applied"):
            raise CitationError(
                409,
                "source_unavailable",
                "Post-processed text needs independent DOM support on the cited tile",
            )
    start, end = band or (None, None)
    highlight = None
    if band:
        query = urlencode({"tile": path, "y0": band[0], "y1": band[1]})
        highlight = f"/jobs/{quote(job_id, safe='')}/artifact/highlight?{query}"
    source_y = _coordinate(tile.get("source_y_offset"))
    return SpanCitation(
        job_id=job_id,
        url=record.url,
        markdown_sha256=document_digest,
        span=span,
        start_char=position,
        end_char=position + len(span),
        tile_index=index,
        tile_sha256=digest,
        source_y_offset=source_y if math.isfinite(source_y) else None,
        path=path,
        support="dom_element" if band else "tile",
        y0_px=start,
        y1_px=end,
        highlight=highlight,
    )
