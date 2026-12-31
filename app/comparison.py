"""Compare the authoritative Markdown of two completed captures in source order."""

from __future__ import annotations

from array import array
from bisect import bisect_right
from collections.abc import Callable, Iterator
import hashlib
from itertools import chain, zip_longest
import json
import re
from typing import Any

from app.citations import (
    CitationError,
    _published_rows,
    _source_evidence,
    artifact_source_identities,
)
from app.jobs import _parse_markdown_sections
from app.retrieval import MAX_MARKDOWN_BYTES, _MarkdownTooLargeError, _read_markdown, _tile_hint
from app.schemas import (
    ArticleReadSpan,
    JobDiffCounts,
    JobDiffRequest,
    JobDiffResponse,
    JobDiffSection,
)
from app.store import Store


_WORD = re.compile(r"\S+")
_Section = dict[str, Any]


class ComparisonCapture:
    """Bind sections and visible ranges to the same immutable text used for hashing."""

    def __init__(
        self,
        store: Store,
        job_id: str,
        url: str,
        pin: str | None,
        include_links: bool,
        normalize_links: Callable[[Any], list[dict[str, Any]]],
    ) -> None:
        self.job_id = job_id
        self.url = url
        try:
            self.manifest = store.read_manifest(job_id)
        except (FileNotFoundError, KeyError):
            self.manifest = {}
        if not isinstance(self.manifest, dict):
            raise CitationError(409, "source_mismatch", "Invalid capture manifest")
        hashes = self.manifest.get("artifact_sha256", {})
        if not isinstance(hashes, dict):
            raise CitationError(409, "source_mismatch", "Invalid published artifact hashes")
        try:
            # Older captures may only have the store's legacy text representation.
            self.text = (
                _read_markdown(store, job_id) if self.manifest else store.read_markdown(job_id)
            )
        except _MarkdownTooLargeError as exc:
            raise CitationError(413, "source_too_large", str(exc)) from exc
        data = self.text.encode("utf-8")
        if len(data) > MAX_MARKDOWN_BYTES:
            raise CitationError(413, "source_too_large", "Markdown exceeds the comparison limit")
        self.digest = hashlib.sha256(data).hexdigest()
        if pin and self.digest != pin.lower():
            raise CitationError(
                409, "stale_capture", f"Markdown for {job_id} changed. Restart the comparison."
            )
        if hashes and self.digest != hashes.get("out.md"):
            raise CitationError(
                409, "source_mismatch", "Stored Markdown disagrees with the published capture"
            )

        self.links: set[str] = set()
        if include_links:
            if "links.json" in hashes:
                raw = store.resolve_artifact(job_id, "links.json").read_bytes()
                if hashlib.sha256(raw).hexdigest() != hashes["links.json"]:
                    raise CitationError(
                        409, "source_mismatch", "Link evidence disagrees with the published capture"
                    )
                payload = json.loads(raw)
            else:
                payload = store.read_links(job_id)
            self.links = {str(a["href"]) for a in normalize_links(payload) if a.get("href")}

        if "artifact/artifacts.json" in hashes:
            artifacts = _published_rows(store, job_id, "artifact/artifacts.json", hashes)
        elif hashes:
            artifacts = []  # No tile identities were published with this revision.
        else:
            try:
                artifacts = store.read_artifacts(job_id)
            except (FileNotFoundError, KeyError):
                artifacts = []
        self.sources = artifact_source_identities(artifacts)
        self.evidence = _source_evidence(self.text, known_sources=self.sources)
        sections = _parse_markdown_sections(
            self.text,
            include_preamble=True,
            source_evidence=self.evidence,
        )
        self.sections = {(s["heading"].casefold(), s["occurrence"]): s for s in sections}
        self.lines = array("I", (m.end() for m in re.finditer("\n", self.text)))

    def words(self, section: _Section, *, heading: bool = False) -> Iterator[re.Match[str]]:
        left = section["start_char"] if heading else section["body_start_char"]
        right = section["body_start_char"] if heading else section["end_char"]
        visible = self.evidence.visible
        index = bisect_right(visible, left, key=lambda region: region[1])
        while index < len(visible) and visible[index][0] < right:
            start, end = visible[index]
            yield from _WORD.finditer(self.text, max(left, start), min(right, end))
            index += 1

    def quote(self, section: _Section, position: int, limit: int) -> ArticleReadSpan:
        """Keep context within one source region, one section and one line."""
        visible = self.evidence.visible
        index = bisect_right(visible, position, key=lambda region: region[0]) - 1
        start, end = visible[index]
        line = bisect_right(self.lines, position)
        start = max(start, section["start_char"], self.lines[line - 1] if line else 0)
        end = min(
            end, section["end_char"], self.lines[line] if line < len(self.lines) else len(self.text)
        )
        start = max(start, min(position - limit // 2, end - limit))
        end = min(end, start + limit)
        while self.text[start].isspace():
            start += 1
        while self.text[end - 1].isspace():
            end -= 1
        return ArticleReadSpan(
            quote=self.text[start:end],
            start_char=start,
            end_char=end,
            source_line=line + 1,
            tile_index=_tile_hint(self.evidence, start, self.sources),
        )

    def first_quote(self, section: _Section, limit: int) -> ArticleReadSpan | None:
        word = next(self.words(section), None) or next(self.words(section, heading=True), None)
        return self.quote(section, word.start(), limit) if word else None


def _changed_quotes(
    before: ComparisonCapture,
    after: ComparisonCapture,
    a: _Section,
    b: _Section,
    limit: int,
) -> tuple[ArticleReadSpan | None, ArticleReadSpan | None]:
    # Stop at the first visible difference. Never align repeated text with a
    # quadratic edit matrix, or quote a hidden URL as if it were visible.
    heading = a["body"] == b["body"]
    last_a = last_b = None
    for old, new in zip_longest(before.words(a, heading=heading), after.words(b, heading=heading)):
        if old and new and old[0] == new[0]:
            last_a, last_b = old.end() - 1, new.end() - 1
            continue
        prefix = 0
        if old and new:
            for left, right in zip(old[0], new[0]):
                if left != right:
                    break
                prefix += 1
        old_pos = min(old.start() + prefix, old.end() - 1) if old else last_a
        new_pos = min(new.start() + prefix, new.end() - 1) if new else last_b
        return (
            before.quote(a, old_pos, limit) if old_pos is not None else None,
            after.quote(b, new_pos, limit) if new_pos is not None else None,
        )
    return None, None


def compare_captures(
    before: ComparisonCapture,
    after: ComparisonCapture,
    request: JobDiffRequest,
) -> JobDiffResponse:
    """Count all pairs, constructing excerpts and evidence only for the requested page."""
    counts = JobDiffCounts()
    total = 0
    sections = []
    excerpt_limit = request.max_chars_per_section
    quote_limit = min(excerpt_limit, 512)
    removed = (key for key in before.sections if key not in after.sections)
    for key in chain(after.sections, removed):
        a, b = before.sections.get(key), after.sections.get(key)
        if b is None:
            state = "removed"
            counts.removed += 1
        elif a is None:
            state = "added"
            counts.added += 1
        elif (a["heading"], a["level"], a["body"].rstrip("\n")) != (
            b["heading"],
            b["level"],
            b["body"].rstrip("\n"),
        ):
            state = "changed"
            counts.changed += 1
        else:
            state = "unchanged"
            counts.unchanged += 1
            if request.changes_only:
                continue
        total += 1
        if total <= request.offset or (
            request.limit is not None and len(sections) >= request.limit
        ):
            continue
        source_a = source_b = None
        if state != "unchanged" and quote_limit:
            if a and b:
                source_a, source_b = _changed_quotes(before, after, a, b, quote_limit)
            elif a:
                source_a = before.first_quote(a, quote_limit)
            elif b:
                source_b = after.first_quote(b, quote_limit)
        body_a = a["body"] if a else ""
        body_b = b["body"] if b else ""
        section = b or before.sections[key]
        sections.append(
            JobDiffSection(
                heading=section["heading"],
                occurrence=key[1],
                anchor=section["anchor"],
                state=state,
                a_chars=len(body_a),
                b_chars=len(body_b),
                a_source=source_a,
                b_source=source_b,
                a_excerpt=(source_a.quote if source_a else "")
                if request.changes_only
                else body_a[:excerpt_limit],
                b_excerpt=(source_b.quote if source_b else "")
                if request.changes_only
                else body_b[:excerpt_limit],
            )
        )
    end = request.offset + len(sections)
    return JobDiffResponse(
        a_job_id=before.job_id,
        b_job_id=after.job_id,
        a_url=before.url,
        b_url=after.url,
        a_markdown_sha256=before.digest,
        b_markdown_sha256=after.digest,
        a_word_count=sum(1 for _ in _WORD.finditer(before.text)),
        b_word_count=sum(1 for _ in _WORD.finditer(after.text)),
        counts=counts,
        sections=sections,
        total=total,
        next_offset=end if end < total else None,
        changes_only=request.changes_only,
        offset=request.offset,
        limit=request.limit,
        links_a_only=sorted(before.links - after.links),
        links_b_only=sorted(after.links - before.links),
        links_common=sorted(before.links & after.links),
    )
