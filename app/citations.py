"""Resolve literal Markdown spans against the captured tile and its DOM evidence."""

from __future__ import annotations

import hashlib
import math
import re
from itertools import chain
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


_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_SOURCE = re.compile(r"<!-- source: tile_(\d{1,10}),")
_SOURCE_HASH = re.compile(r", sha256=([a-f0-9]{64})(?=,| )")
_APPENDIX = re.compile(r"^## Links Appendix\r?\n<!-- links-appendix:", re.MULTILINE)
_LINK_DESTINATION = re.compile(r"\]\(([^)\n]*)\)")


def _locate_span(markdown: str, span: str) -> tuple[int, int, str, str]:
    """Find one occurrence outside metadata and retain its active source marker."""
    appendix = _APPENDIX.search(markdown)
    if appendix:
        markdown = markdown[: appendix.start()]
    cursor = 0
    marker = ""
    position: int | None = None
    source = ""
    for comment in chain(_COMMENT.finditer(markdown), (None,)):
        # Splitting at each comment keeps matches out of metadata and prevents
        # accidentally stitching a citation across two tiles.
        end = comment.start() if comment else len(markdown)
        hit = markdown.find(span, cursor, end)
        if hit != -1:
            if position is not None or markdown.find(span, hit + 1, end) != -1:
                raise CitationError(409, "ambiguous_span", "Span appears more than once")
            position, source = hit, marker
        if comment is None:
            break
        if comment.group().startswith("<!-- source:"):
            marker = comment.group()
        cursor = comment.end()
    if position is None:
        raise CitationError(404, "span_not_found", "Span absent from captured Markdown")
    if any(
        match.start(1) < position + len(span) and match.end(1) > position
        for match in _LINK_DESTINATION.finditer(markdown)
    ):
        # Destinations may have been resolved or replaced using the DOM.
        raise CitationError(409, "source_unavailable", "Link destinations are not visual evidence")
    index = _SOURCE.match(source)
    digest = _SOURCE_HASH.search(source)
    if not index or not digest:
        raise CitationError(409, "source_unavailable", "Span has no verifiable tile marker")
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


def cite_span(store: Store, job_id: str, span: str) -> SpanCitation:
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
    position, index, digest, marker = _locate_span(markdown_bytes.decode("utf-8"), span)
    path = f"artifact/tiles/tile_{index:04d}.png"
    artifacts = store.read_artifacts(job_id)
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
        markdown_sha256=hashlib.sha256(markdown_bytes).hexdigest(),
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
