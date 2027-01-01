"""DOM + OCR link harvesting and hybrid text recovery helpers."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, List, Literal, Mapping, Sequence
from urllib.parse import quote, unquote, urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup
from pydantic import AnyHttpUrl

from app.citations import _source_evidence, inline_markdown_links


@dataclass(slots=True)
class LinkRecord:
    """Structured representation of an extracted anchor or form."""

    text: str
    href: str
    source: str  # "DOM" | "OCR" | "DOM+OCR" | "PDF" | "PDF+OCR"
    delta: str
    rel: tuple[str, ...] = ()
    target: str | None = None
    kind: str = "anchor"
    domain: str = ""
    original_href: str | None = None
    pdf_pages: tuple[int, ...] = ()


@dataclass(slots=True)
class DomHeading:
    """Heading extracted from the DOM snapshot with a normalized key."""

    text: str
    level: int
    normalized: str


@dataclass(slots=True)
class DomTextOverlay:
    """DOM fragments with document bounds for localized OCR repairs.

    Coordinates describe either CSS document pixels or physical screenshot
    document pixels. They must never be compared without an explicit conversion.
    """

    text: str
    normalized: str
    source: str
    y: float | None = None
    height: float | None = None
    x: float | None = None
    width: float | None = None
    href: str | None = None
    coordinate_space: Literal["css_document", "screenshot_document"] = "css_document"
    # The number ("3."), checkbox ("[ ]", "[x]") or list-style-type of a list item, "none"
    # when no sign is drawn; and row, column, colspan and rowspan of a table cell.
    marker: str | None = None
    cell: tuple[int, int, int, int] | None = None
    # Its number among all elements of the page.
    order: int | None = None
    # Scroll positions of the first and last screenshot that showed it at this place.
    seen: tuple[float, float] | None = None
    # It stays on screen, and an earlier screenshot showed all of it.
    repeated: bool = False
    # Of code: where its lines begin inside the box, its spaces and lines in CSS pixels, its language.
    code_left: float = 0
    letter_width: float = 0
    line_height: float = 0
    language: str = ""
    numbers_until: float = 0  # the numbers of its lines are left of this, 0 if it shows none
    # Its lines as the page has them: left, top, width and height inside the box, and the text,
    # which is empty if it can't be compared with the picture. Also of links and of code in text.
    lines: tuple[tuple[float, float, float, float, str], ...] = ()
    # Of a link: where it leads, the way Markdown has it. Empty if that isn't a page or a mail address.
    destination: str = ""
    before: str | None = None  # of a small raised link like [9]: the word that it follows
    ticks: bool = False  # of code: the page draws the signs around it that Markdown has too
    # Of text: where the page itself ends lines, in CSS pixels from the top, None if unknown;
    # and if the browser hyphenates its words, those that have a hyphen of their own.
    breaks: tuple[float, ...] | None = None
    hyphenated: tuple[str, ...] | None = None
    # Of a line of a PDF: the size of its font in the pixels of the page's picture, 0 if unknown.
    font_size: float = 0
    bold: bool = False
    heading: int = 0  # the level of the bookmark for it, 0 if it has none
    continued: bool = False  # goes on with the heading of the line before it


def extract_headings_from_html(html: bytes | str) -> Sequence[DomHeading]:
    """Parse a DOM snapshot and return a sequential heading outline."""

    if not html:
        return []
    markup = html.decode("utf-8", errors="ignore") if isinstance(html, bytes) else html
    soup = BeautifulSoup(markup, "html.parser")
    headings: List[DomHeading] = []
    for tag in soup.find_all(re.compile(r"^h[1-6]$", re.IGNORECASE)):
        text = tag.get_text(strip=True)
        if not text:
            continue
        try:
            level = int(tag.name[1])
        except (ValueError, TypeError, IndexError):
            continue
        normalized = normalize_heading_text(text)
        if not normalized:
            continue
        headings.append(DomHeading(text=text, level=level, normalized=normalized))
    return headings


def _parse_float_attr(element: Any, *attr_names: str) -> float | None:
    for name in attr_names:
        raw = element.get(name)
        if raw is None:
            continue
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if raw is None:
            continue
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return None


def extract_dom_text_overlays(html: bytes | str) -> Sequence[DomTextOverlay]:
    """Collect DOM fragments (headings, captions, role-based labels)."""

    if not html:
        return []
    markup = html.decode("utf-8", errors="ignore") if isinstance(html, bytes) else html
    soup = BeautifulSoup(markup, "html.parser")
    overlays: List[DomTextOverlay] = []
    selectors = [
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "figcaption",
        "caption",
        "[role='heading']",
    ]
    for selector in selectors:
        for element in soup.select(selector):
            text = element.get_text(" ", strip=True)
            if not text:
                continue
            normalized = normalize_heading_text(text)
            if not normalized:
                continue
            # Keep a complete coordinate family together: CSS y with physical
            # height (or vice versa) cannot establish an observed text region.
            css_coordinates = element.has_attr("data-mdwb-css-y")
            prefix = "data-mdwb-css" if css_coordinates else "data-mdwb-src"
            y_val = _parse_float_attr(element, f"{prefix}-y")
            h_val = _parse_float_attr(element, f"{prefix}-h")
            x_val = _parse_float_attr(element, f"{prefix}-x")
            w_val = _parse_float_attr(element, f"{prefix}-w")
            overlays.append(
                DomTextOverlay(
                    text=text,
                    normalized=normalized,
                    source=selector,
                    y=y_val,
                    height=h_val,
                    x=x_val,
                    width=w_val,
                    coordinate_space="css_document" if css_coordinates else "screenshot_document",
                )
            )
    return overlays


def code_lines(value: Any) -> tuple[tuple[float, float, float, float, str], ...]:
    """Read the lines of captured code, see ``DomTextOverlay.lines``."""
    return tuple(
        (float(line[0]), float(line[1]), float(line[2]), float(line[3]), line[4])
        for line in (value if isinstance(value, list) else ())
        if isinstance(line, list)
        and len(line) == 5
        and isinstance(line[4], str)
        and len(line[4].splitlines()) <= 1
        and "\0" not in line[4]
        and all(type(number) in (int, float) and math.isfinite(number) for number in line[:4])
    )


def overlays_from_dom_boxes(boxes: Sequence[Mapping[str, Any]]) -> list[DomTextOverlay]:
    """Convert viewport-harvested DOM bounding boxes into DomTextOverlay items."""

    result: list[DomTextOverlay] = []
    for item in boxes:
        text = str(item.get("text") or "").strip()
        normalized = normalize_heading_text(text)  # empty for other scripts than Latin
        source = str(item.get("source") or item.get("tag") or "dom")
        if not text and not item.get("cell") and source != "icon":
            continue  # An empty cell still holds its place in a table.
        src_box = item.get("screenshot_box")
        css_box = item.get("css_box")
        css_coordinates = isinstance(css_box, Mapping)
        box = css_box if css_coordinates else src_box if isinstance(src_box, Mapping) else {}
        y_val = box.get("y")
        h_val = box.get("height")
        x_val = box.get("x")
        w_val = box.get("width")
        href_raw = item.get("href")
        marker, cell = item.get("marker"), item.get("cell")
        first = item.get("viewport_y_offset")
        last = item.get("last_viewport_y_offset", first)
        left, letter, height, language = (
            item.get(name) for name in ("code_left", "letter_width", "line_height", "language")
        )
        order, breaks, hyphenated = item.get("order"), item.get("breaks"), item.get("hyphenated")
        numbers, target, before, size, heading = (
            item.get(name)
            for name in ("numbers_until", "resolved_href", "before", "font_size", "heading")
        )
        result.append(
            DomTextOverlay(
                text=text,
                normalized=normalized,
                source=source,
                y=float(y_val) if isinstance(y_val, (int, float)) else None,
                height=float(h_val) if isinstance(h_val, (int, float)) else None,
                x=float(x_val) if isinstance(x_val, (int, float)) else None,
                width=float(w_val) if isinstance(w_val, (int, float)) else None,
                href=str(href_raw) if isinstance(href_raw, str) and href_raw else None,
                coordinate_space="css_document" if css_coordinates else "screenshot_document",
                marker=marker if isinstance(marker, str) else None,
                cell=(cell[0], cell[1], cell[2], cell[3])
                if isinstance(cell, list)
                and len(cell) == 4
                and all(type(value) is int and value >= 0 for value in cell)
                else None,
                order=order if type(order) is int else None,
                seen=(float(first), float(last))
                if isinstance(first, (int, float)) and isinstance(last, (int, float))
                else None,
                repeated=item.get("repeated") is True,
                code_left=float(left) if isinstance(left, (int, float)) else 0,
                letter_width=float(letter) if isinstance(letter, (int, float)) else 0,
                line_height=float(height) if isinstance(height, (int, float)) else 0,
                language=language
                if isinstance(language, str) and re.fullmatch(r"[a-z0-9+#]{1,20}", language)
                else "",
                numbers_until=float(numbers) if isinstance(numbers, (int, float)) else 0,
                lines=code_lines(item.get("lines")),
                destination=_markdown_destination(target, angled=True)
                if isinstance(target, str) and re.match(r"(?i)https?://.|mailto:.", target)
                else "",
                before=before if isinstance(before, str) else None,
                ticks=item.get("ticks") is True,
                breaks=tuple(map(float, breaks))
                if isinstance(breaks, list)
                and all(isinstance(value, (int, float)) for value in breaks)
                else None,
                hyphenated=tuple(map(str, hyphenated)) if isinstance(hyphenated, list) else None,
                font_size=float(size) if isinstance(size, (int, float)) else 0,
                bold=item.get("bold") is True,
                heading=heading if type(heading) is int else 0,
                continued=item.get("continued") is True,
            )
        )
    return result


def is_hash_route(href: str) -> bool:
    """Recognize path-style and hashbang navigation while leaving document anchors alone."""
    fragment = href.partition("#")[2]
    return fragment.startswith("/") or (fragment.startswith("!") and len(fragment) > 1)


def _resolve_href(href: str, base_url: str | None) -> str:
    cleaned = href.strip()
    if not cleaned or not base_url:
        return cleaned
    lowered = cleaned.lower()
    if cleaned.startswith("#"):
        return base_url.partition("#")[0] + cleaned if is_hash_route(cleaned) else cleaned
    if lowered.startswith(("http://", "https://", "mailto:", "tel:", "javascript:", "data:")):
        return cleaned
    try:
        return urljoin(base_url, cleaned)
    except Exception:
        return cleaned


def parse_dom_snapshot(dom_snapshot: Path | bytes | str) -> BeautifulSoup:
    if isinstance(dom_snapshot, Path):
        dom_snapshot = dom_snapshot.read_bytes()
    html = (
        dom_snapshot.decode("utf-8", errors="replace")
        if isinstance(dom_snapshot, bytes)
        else dom_snapshot
    )
    return BeautifulSoup(html, "html.parser")


# Metadata travels through manifests, job snapshots and agent results. The DOM remains complete.
_MAX_SOURCE_URL_CHARS = 8192
_MAX_TITLE_CHARS = 1024
_MAX_JSON_LD_CHARS = 512 * 1024


def _source_title(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > _MAX_TITLE_CHARS * 4:
        return None
    title = " ".join(value.split())
    return title if title and len(title) <= _MAX_TITLE_CHARS else None


def _http_source_url(value: object, base: str | None = None) -> str | None:
    if not isinstance(value, str) or len(value) > _MAX_SOURCE_URL_CHARS or not value.strip():
        return None
    raw = value.strip()
    if re.search(r"[\s\x00-\x1f\x7f\\]", raw):
        return None
    try:
        original = urlparse(raw)
        if original.scheme and not original.netloc:
            return None
        resolved = urljoin(base or "", raw)
        if len(resolved) > _MAX_SOURCE_URL_CHARS:
            return None
        parsed = AnyHttpUrl(resolved)
        if (
            not parsed.host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
        ):
            return None
        return resolved
    except (ValueError, UnicodeError):
        return None


def _declared_date(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    text = value.strip()
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?", text
    ):
        return None
    try:
        if len(text) == 10:
            date.fromisoformat(text)
        else:
            datetime.fromisoformat(text)
    except ValueError:
        return None
    return text


def source_identity(requested_url: str, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Use recorded identity only; a navigation response can precede a client redirect."""
    saved = manifest.get("source_metadata")
    identity = dict(saved) if isinstance(saved, dict) else {}
    if original := _http_source_url(manifest.get("url") or requested_url):
        identity.setdefault("requested_url", original)
    navigation = manifest.get("navigation")
    if isinstance(navigation, dict) and (
        document_url := _http_source_url(navigation.get("document_url"))
    ):
        identity.setdefault("document_url", document_url)
    if isinstance(navigation, dict) and navigation.get("renderer") == "pdfium":
        for name in ("pdf_sha256", "pdf_pages", "pdf_bytes", "renderer", "pypdfium2_version"):
            if name in navigation:
                identity[name] = navigation[name]
    return identity


def retained_source_metadata(
    soup: BeautifulSoup,
    dom: bytes,
    identity: Mapping[str, Any],
) -> dict[str, Any]:
    """Read publisher declarations from the retained serialization without following links."""
    data = {
        **identity,
        "dom_artifact": "artifact/dom.html",
        "dom_sha256": hashlib.sha256(dom).hexdigest(),
    }
    declarations: dict[str, str] = {}
    head = soup.head
    base = _http_source_url(data.get("document_url"))
    if head is not None:
        title = head.find("title")
        title_text = _source_title(title.get_text()) if title else None
        if title_text:
            data["title"], declarations["title"] = title_text, "head title"
        else:
            tag = head.select_one('meta[property="og:title" i][content]')
            if tag and (text := _source_title(tag.get("content"))):
                data["title"], declarations["title"] = text, 'meta[property="og:title"]'
        base_tag = head.find("base", href=True)
        if base_tag is not None and base_tag.get("href"):
            # A non-HTTP base cannot turn a relative publisher declaration into an HTTP source.
            base = _http_source_url(base_tag.get("href"), base)
        for tag in head.find_all("link", href=True):
            if "canonical" in _normalize_rel(tag.get("rel")):
                canonical = _http_source_url(tag.get("href"), base)
                if canonical:
                    data["canonical_url"], declarations["canonical_url"] = (
                        canonical,
                        'link[rel~="canonical"]',
                    )
                    break
        for selector in (
            'meta[property="article:published_time" i]',
            'meta[itemprop~="datePublished" i]',
            'meta[name="citation_publication_date" i]',
        ):
            published = next(
                (
                    stamp
                    for tag in head.select(selector)
                    if (stamp := _declared_date(tag.get("content")))
                ),
                None,
            )
            if published:
                data["published_at"], declarations["published_at"] = published, selector
                break
    language = soup.html.get("lang") if soup.html else None
    if (
        isinstance(language, str)
        and len(language) <= 255
        and re.fullmatch(
            r"(?:[a-z]{2,8}(?:-[a-z]{3}){0,3}(?:-[a-z]{4})?(?:-[a-z]{2}|-\d{3})?"
            r"(?:-[a-z0-9]{5,8}|-\d[a-z0-9]{3})*(?:-[0-9a-wy-z](?:-[a-z0-9]{2,8})+)*"
            r"(?:-x(?:-[a-z0-9]{1,8})+)?|x(?:-[a-z0-9]{1,8})+)",
            language.strip(),
            re.I | re.ASCII,
        )
    ):
        data["language"], declarations["language"] = language.strip(), "html[lang]"
    if "published_at" not in data:
        published = _linked_publication_date(soup, data, base)
        if published:
            data["published_at"], declarations["published_at"] = published, "JSON-LD datePublished"
    if declarations:
        data["declarations"] = declarations
    return data


def _linked_publication_date(
    soup: BeautifulSoup,
    identity: Mapping[str, Any],
    base: str | None,
) -> str | None:
    """Consider JSON-LD page/article nodes that explicitly identify this document."""
    targets = {
        url
        for key in ("document_url", "canonical_url")
        if isinstance(url := identity.get(key), str)
    }
    targets.update(urldefrag(url).url for url in tuple(targets))
    dates: set[str] = set()
    remaining = _MAX_JSON_LD_CHARS
    for script in soup.select('script[type="application/ld+json" i]'):
        raw = script.string or ""
        remaining -= len(raw)
        if remaining < 0:
            return None
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for root in nodes:
            if not isinstance(root, dict):
                continue
            context = root.get("@context")
            contexts = context if isinstance(context, list) else [context]
            if not any(
                isinstance(item, str)
                and item.rstrip("/") in ("http://schema.org", "https://schema.org")
                for item in contexts
            ):
                continue
            graph = root.get("@graph")
            for node in [root, *(graph if isinstance(graph, list) else [])]:
                if not isinstance(node, dict) or not (
                    stamp := _declared_date(node.get("datePublished"))
                ):
                    continue
                types = node.get("@type")
                types = types if isinstance(types, list) else [types]
                if not any(
                    t in ("WebPage", "Article", "NewsArticle", "BlogPosting", "ScholarlyArticle")
                    for t in types
                ):
                    continue
                # A local #fragment can name anything embedded in the page, including
                # a related article. Require an explicit page URL or unfragmented ID.
                references = [node[key] for key in ("url", "mainEntityOfPage") if key in node]
                node_id = node.get("@id")
                if not references and isinstance(node_id, str) and "#" not in node_id:
                    references.append(node_id)
                for ref in references:
                    if isinstance(ref, dict):
                        ref = ref.get("@id")
                    url = _http_source_url(ref, base)
                    if url in targets:
                        dates.add(stamp)
                        break
    return next(iter(dates)) if len(dates) == 1 else None


def extract_links_from_dom(
    dom_snapshot: Path | bytes | str | BeautifulSoup,
    *,
    base_url: str | None = None,
) -> Sequence[LinkRecord]:
    """Parse the DOM snapshot and return structured link records."""

    soup = (
        dom_snapshot
        if isinstance(dom_snapshot, BeautifulSoup)
        else parse_dom_snapshot(dom_snapshot)
    )
    effective_base = base_url
    base_tag = soup.find("base", href=True)
    if base_tag is not None:
        base_href_attr = base_tag.get("href")
        base_href = base_href_attr[0] if isinstance(base_href_attr, list) else base_href_attr
        if isinstance(base_href, str) and base_href.strip():
            try:
                effective_base = (
                    urljoin(base_url, base_href.strip()) if base_url else base_href.strip()
                )
            except ValueError:
                pass
    records: list[LinkRecord] = []

    for anchor in soup.find_all("a"):
        href_attr = anchor.get("href")
        if not href_attr:
            continue
        # BeautifulSoup can return list for multi-value attrs; take first if list
        raw_href = href_attr[0] if isinstance(href_attr, list) else href_attr
        href = _resolve_href(str(raw_href), effective_base)
        domain = _derive_domain(href)
        if domain is None:
            continue
        text = anchor.get_text(strip=True)
        rel = _normalize_rel(anchor.get("rel"))
        target_attr = anchor.get("target")
        target = target_attr[0] if isinstance(target_attr, list) else target_attr
        records.append(
            LinkRecord(
                text=text,
                href=href,
                source="DOM",
                delta="✓",
                rel=rel,
                target=target,
                kind="anchor",
                domain=domain,
                original_href=str(raw_href),
            )
        )

    for form in soup.find_all("form"):
        action_attr = form.get("action") or ""
        if not action_attr:
            continue
        # BeautifulSoup can return list for multi-value attrs; take first if list
        raw_action = action_attr[0] if isinstance(action_attr, list) else action_attr
        action = _resolve_href(str(raw_action), effective_base)
        domain = _derive_domain(action)
        if domain is None:
            continue
        label_attr = form.get("aria-label") or form.get("name") or "[form]"
        label = label_attr[0] if isinstance(label_attr, list) else label_attr
        rel = _normalize_rel(form.get("rel"))
        target_attr = form.get("target")
        target = target_attr[0] if isinstance(target_attr, list) else target_attr
        records.append(
            LinkRecord(
                text=label,
                href=action,
                source="DOM",
                delta="✓",
                rel=rel,
                target=target,
                kind="form",
                domain=domain,
            )
        )

    return records


def extract_links_from_dom_boxes(
    boxes: Sequence[Mapping[str, Any]],
    *,
    base_url: str | None = None,
) -> list[LinkRecord]:
    """Retain actual links observed in earlier viewports of a changing DOM.

    The browser-resolved target belongs to that observation: a later redirect
    or change to ``<base>`` must not reinterpret it. Older boxes without that
    field use their recorded document URL, or the caller's document URL.
    """
    records: dict[str, LinkRecord] = {}
    for item in boxes:
        if item.get("tag") != "a":
            continue
        raw = item.get("href")
        if not isinstance(raw, str) or not raw.strip():
            continue
        raw = raw.strip()
        if len(raw) > 16_384 or any(ord(char) < 32 or ord(char) == 127 for char in raw):
            continue
        observed_url = item.get("document_url")
        document_url = observed_url if isinstance(observed_url, str) else base_url
        resolved = item.get("resolved_href")
        if isinstance(resolved, str):
            target = resolved.strip()
        elif "resolved_href" in item:
            # An explicitly missing resolution is not permission to guess one.
            continue
        else:
            target = _resolve_href(raw, document_url)
        if (
            not target
            or len(target) > 16_384
            or any(ord(char) < 32 or ord(char) == 127 for char in target)
        ):
            continue
        try:
            parsed = urlparse(target)
            if not target.startswith("#"):
                if parsed.scheme.lower() not in {"http", "https", "mailto", "tel"}:
                    continue
                if parsed.scheme.lower() in {"http", "https"} and not parsed.hostname:
                    continue
            if (
                raw.startswith("#")
                and not is_hash_route(raw)
                and document_url
                and urldefrag(target).url == urldefrag(document_url).url
            ):
                target = raw
            domain = _derive_domain(target)
        except ValueError:
            continue
        if domain is None or target in records:
            continue
        text = item.get("text")
        target_window = item.get("target")
        records[target] = LinkRecord(
            text=text[:500].strip() if isinstance(text, str) else "",
            href=target,
            source="DOM",
            delta="✓",
            rel=_normalize_rel(item.get("rel")),
            target=target_window if isinstance(target_window, str) else None,
            kind="anchor",
            domain=domain,
            original_href=raw,
        )
    return list(records.values())


def _markdown_destination(href: str, *, angled: bool = False) -> str:
    value = quote(href, safe=":/?#[]@!$&'()*+,;=%")
    return value if angled else value.replace("(", r"\(").replace(")", r"\)")


def _format_link(label: str, href: str) -> str:
    label = re.sub(r"([\\\[\]])", r"\\\1", " ".join(label.splitlines()))
    return f"[{label}]({_markdown_destination(href)})"


class _ObservedTargets:
    """Resolve against the actual href first; only placeholders can match by label alone."""

    def __init__(self, records: Sequence[LinkRecord]) -> None:
        self.by_href: dict[str, set[str]] = {}
        self.by_label: dict[str, set[str]] = {}
        for record in records:
            if record.kind != "anchor" or not record.href:
                continue
            if record.original_href:
                key = quote(record.original_href.strip(), safe=":/?#@!$&()*+,;=%")
                self.by_href.setdefault(key, set()).add(record.href)
            if record.text:
                key = " ".join(record.text.casefold().split())
                self.by_label.setdefault(key, set()).add(record.href)

    def resolve(self, label: str, href: str, base_url: str | None) -> str | None:
        if href.startswith("#") or urlparse(href).scheme:
            return href
        labels = self.by_label.get(" ".join(label.casefold().split()), set())
        exact = self.by_href.get(href)
        if exact:
            candidates = exact & labels or exact
            return next(iter(candidates)) if len(candidates) == 1 else None

        # A label-shaped OCR placeholder such as [Getting Started](Getting-Started)
        # can be repaired from a unique observed label. A concrete relative
        # target still belongs to its own path, regardless of shared link text.
        decoded = unquote(href)
        if re.fullmatch(r"[\w\s-]+", decoded):
            key = re.sub(r"[-_\s]+", "", decoded.casefold())
            if key == re.sub(r"[-_\s]+", "", label.casefold()) and labels:
                return next(iter(labels)) if len(labels) == 1 else None
        return urljoin(base_url, href) if base_url else None


def resolve_and_extract_markdown_links(
    markdown: str,
    *,
    base_url: str | None = None,
    dom_links: Sequence[LinkRecord] | None = None,
) -> tuple[str, list[LinkRecord]]:
    """Resolve actual inline anchors without reserializing the rest of the document."""
    # Stitched source comments are common even in articles without hyperlinks.
    if (
        "](" not in markdown
        and "]:" not in markdown
        and not re.search(r"<(?!!--)[^<>\s]", markdown)
    ):
        return markdown, []
    observed = _ObservedTargets(dom_links or ())
    records: list[LinkRecord] = []
    edits: dict[tuple[int, int], str] = {}
    for link in inline_markdown_links(markdown):
        try:
            # One reference definition can serve several different anchor labels
            # (and images). Resolve its concrete URL identically for every use.
            label = link.label if link.reference_use is None else ""
            target = observed.resolve(label, link.href, base_url)
            if not target:
                continue
            parsed = urlparse(target)
            if not target.startswith("#") and parsed.scheme.lower() not in {
                "http",
                "https",
                "mailto",
                "tel",
            }:
                continue
            domain = _derive_domain(target)
        except ValueError:
            # A malformed destination cannot invalidate the other anchors.
            continue
        if domain is None:
            continue
        if target != link.href:
            edits[link.start, link.end] = _markdown_destination(target, angled=link.angled)
        records.append(
            LinkRecord(
                text=link.label,
                href=target,
                source="OCR",
                delta="OCR only",
                kind="markdown",
                domain=domain,
            )
        )
    if edits:
        # Reference uses and their definitions can occur in either order.
        pieces: list[str] = []
        cursor = 0
        for (start, end), replacement in sorted(edits.items()):
            pieces.extend((markdown[cursor:start], replacement))
            cursor = end
        pieces.append(markdown[cursor:])
        markdown = "".join(pieces)
    return markdown, records


def resolve_markdown_links(
    markdown: str,
    *,
    base_url: str | None = None,
    dom_links: Sequence[LinkRecord] | None = None,
) -> str:
    if not base_url and not dom_links:
        return markdown
    return resolve_and_extract_markdown_links(markdown, base_url=base_url, dom_links=dom_links)[0]


def extract_links_from_markdown(
    markdown: str,
    *,
    base_url: str | None = None,
    dom_links: Sequence[LinkRecord] | None = None,
) -> Sequence[LinkRecord]:
    return resolve_and_extract_markdown_links(markdown, base_url=base_url, dom_links=dom_links)[1]


def format_links_appendix(records: Sequence[LinkRecord]) -> str:
    """Format a `## Links Appendix` section with DOM-vs-OCR delta notes."""
    if not records:
        return ""
    matched = sum(1 for r in records if r.source == "DOM+OCR" and r.delta == "✓")
    mismatched = sum(1 for r in records if r.source == "DOM+OCR" and r.delta != "✓")
    dom_only = sum(1 for r in records if r.source == "DOM")
    ocr_only = sum(1 for r in records if r.source == "OCR")
    pdf_count = sum(1 for r in records if r.pdf_pages)
    pdf_summary = f", pdf_annotations={pdf_count}" if pdf_count else ""

    lines = [
        "## Links Appendix",
        (
            f"<!-- links-appendix: total={len(records)}, matched={matched}, "
            f"mismatched={mismatched}, dom_only={dom_only}, ocr_only={ocr_only}{pdf_summary} -->"
        ),
    ]
    for rec in records:
        label = (rec.text or rec.href).strip() or rec.href
        lines.append(f"- {_format_link(label, rec.href)} — source: {rec.source} ({rec.delta})")
    return "\n".join(lines)


def append_links_appendix(markdown: str, records: Sequence[LinkRecord]) -> str:
    """Append the `## Links Appendix` section to stitched Markdown when links exist."""
    if not records:
        return markdown
    if "<!-- links-appendix:" in markdown and _source_evidence(markdown).regions[-1][1] < len(
        markdown
    ):
        return markdown
    appendix = format_links_appendix(records)
    if not appendix:
        return markdown
    base = markdown.rstrip()
    if not base:
        return appendix
    return f"{base}\n\n{appendix}"


def blend_dom_with_ocr(
    *,
    dom_links: Sequence[LinkRecord],
    ocr_links: Sequence[LinkRecord],
) -> Sequence[LinkRecord]:
    """Merge DOM + OCR signals to flag mismatches for the Links tab."""

    results: dict[str, LinkRecord] = {}
    for record in dom_links:
        key = record.href
        results[key] = LinkRecord(
            text=record.text,
            href=record.href,
            source="DOM",
            delta="DOM only",
            rel=record.rel,
            target=record.target,
            kind=record.kind,
            domain=record.domain,
        )

    for record in ocr_links:
        key = record.href
        if key in results:
            combined = results[key]
            if combined.source == "OCR":
                # Repeated OCR sightings share a target but provide no DOM evidence.
                continue
            combined.source = "DOM+OCR"
            if not combined.text:
                combined.text = record.text
            if combined.text and record.text and combined.text != record.text:
                combined.delta = "text mismatch"
            else:
                combined.delta = "✓"
        else:
            results[key] = LinkRecord(
                text=record.text,
                href=record.href,
                source="OCR",
                delta="OCR only",
                rel=record.rel,
                target=record.target,
                kind=record.kind,
                domain=record.domain,
            )

    return list(results.values())


def blend_pdf_with_ocr(
    targets: Mapping[str, list[int]],
    ocr_links: Sequence[LinkRecord],
) -> list[LinkRecord]:
    """Preserve annotation order and page evidence, even for repeated destinations."""
    observed: dict[str, LinkRecord] = {}
    for link in ocr_links:
        observed.setdefault(link.href, link)
    merged = []
    for href, pages in targets.items():
        ocr = observed.pop(href, None)
        merged.append(
            LinkRecord(
                href=href,
                text=ocr.text if ocr and ocr.text else f"PDF page {pages[0]}",
                source="PDF+OCR" if ocr else "PDF",
                delta="URL match" if ocr else "PDF only",
                kind="anchor",
                pdf_pages=tuple(pages),
            )
        )
    return [*merged, *observed.values()]


def serialize_links(records: Iterable[LinkRecord]) -> list[dict[str, object]]:
    """Convert link records to JSON-serializable dictionaries."""

    payload: list[dict[str, object]] = []
    for record in records:
        rel_values = list(record.rel)
        domain = record.domain or _derive_domain(record.href)
        if domain is None:
            continue
        markdown_text = record.text or record.href
        payload.append(
            {
                "text": record.text,
                "href": record.href,
                "source": record.source,
                "delta": record.delta,
                "rel": rel_values,
                "target": record.target,
                "kind": record.kind,
                "domain": domain,
                "markdown": _format_link(markdown_text, record.href),
                **({"pdf_pages": list(record.pdf_pages)} if record.pdf_pages else {}),
            }
        )
    return payload


def demo_dom_links() -> list[LinkRecord]:
    """Provide deterministic sample DOM links for UI/tests."""

    return [
        LinkRecord(
            text="Example Docs",
            href="https://example.com/docs",
            source="DOM",
            delta="✓",
            target="_blank",
            rel=("noopener",),
            domain="example.com",
        ),
        LinkRecord(
            text="Support",
            href="https://example.com/support",
            source="DOM",
            delta="✓",
            domain="example.com",
        ),
    ]


def demo_ocr_links() -> list[LinkRecord]:
    """Provide deterministic sample OCR-only or conflicting links."""

    return [
        LinkRecord(
            text="Unknown link",
            href="https://demo.invalid",
            source="OCR",
            delta="Δ +1",
            kind="markdown",
            domain="demo.invalid",
        ),
    ]


def normalize_heading_text(text: str) -> str:
    """Normalize heading text for matching between DOM + OCR content."""

    collapsed = re.sub(r"\s+", " ", text).strip().lower()
    stripped = re.sub(r"[^a-z0-9\s]", "", collapsed)
    return re.sub(r"\s+", " ", stripped).strip()


def _normalize_rel(value: object | None) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, (list, tuple, set)):
        tokens = [str(token).strip().lower() for token in value]
    else:
        tokens = [segment.strip().lower() for segment in str(value).split()]
    return tuple(token for token in tokens if token)


def _derive_domain(href: str) -> str | None:
    if not href:
        return "(unknown)"
    try:
        parsed = urlparse(href)
        host = parsed.hostname
        if parsed.scheme in {"http", "https"} and (not host or parsed.port == 0):
            return None
    except ValueError:
        return None
    if host:
        return host.lower()
    if href.startswith("#"):
        return "(fragment)"
    if parsed.scheme:
        return f"{parsed.scheme}:"
    return "(relative)"
