from __future__ import annotations

import re
import time
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Optional, Sequence

import httpx

import typer
from rich.console import Console

from scripts import mdwb_cli

console = Console(stderr=True)

TERMINAL_STATES = {"DONE", "FAILED", "CANCELLED"}


@dataclass(slots=True)
class CaptureResult:
    job_id: str
    snapshot: dict
    markdown: str


def resolve_settings(api_base: Optional[str]) -> mdwb_cli.APISettings:
    """Reuse mdwb_cli's settings resolver."""

    return mdwb_cli._resolve_settings(api_base)


def _ctx(shared: httpx.Client | None, settings: mdwb_cli.APISettings, *, http2: bool = True):
    return mdwb_cli._client_ctx_or_shared(shared, settings, http2=http2)


def submit_job(
    url: str,
    settings: mdwb_cli.APISettings,
    *,
    http2: bool = True,
    profile: Optional[str] = None,
    ocr_policy: Optional[str] = None,
    cache: bool = True,
    client: httpx.Client | None = None,
) -> dict:
    """Submit a capture job and return the JSON payload."""

    with _ctx(client, settings, http2=http2) as active_client:
        payload: dict[str, object] = {"url": url, "reuse_cache": cache}
        if profile:
            payload["profile_id"] = profile
        if ocr_policy:
            payload["ocr_policy"] = ocr_policy
        response = active_client.post("/jobs", json=payload)
        response.raise_for_status()
        job = response.json()
        if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"].strip():
            raise RuntimeError("Capture API did not return a valid job id.")
        console.print(f"[green]Submitted job {job.get('id')} for {url}[/]")
        return job


def wait_for_completion(
    job_id: str,
    settings: mdwb_cli.APISettings,
    *,
    http2: bool = True,
    poll_interval: float = 2.0,
    timeout: float = 300.0,
    client: httpx.Client | None = None,
) -> dict:
    """Poll /jobs/{id} until the job reaches a terminal state."""

    deadline = time.monotonic() + timeout
    with _ctx(client, settings, http2=http2) as active_client:
        while True:
            response = active_client.get(f"/jobs/{job_id}")
            response.raise_for_status()
            snapshot = response.json()
            state = snapshot.get("state")
            if state in TERMINAL_STATES:
                return snapshot
            if time.monotonic() > deadline:
                raise TimeoutError(f"Job {job_id} did not finish within {timeout} seconds.")
            time.sleep(poll_interval)


def fetch_markdown(
    job_id: str,
    settings: mdwb_cli.APISettings,
    *,
    http2: bool = True,
    client: httpx.Client | None = None,
) -> str:
    """Download the final Markdown artifact for a job."""

    with _ctx(client, settings, http2=http2) as active_client:
        response = active_client.get(f"/jobs/{job_id}/result.md")
        response.raise_for_status()
        return response.text


def capture_markdown(
    *,
    url: Optional[str],
    job_id: Optional[str],
    settings: mdwb_cli.APISettings,
    http2: bool = True,
    profile: Optional[str] = None,
    ocr_policy: Optional[str] = None,
    poll_interval: float = 2.0,
    timeout: float = 300.0,
    reuse_session: bool = False,
) -> CaptureResult:
    """Ensure final Markdown is available by submitting or reusing a job."""

    if not url and not job_id:
        raise typer.BadParameter("Provide either --url or --job-id.", param_hint="--url/--job-id")

    if url and job_id:
        console.print("[yellow]Both URL and job id provided; using the existing job id.[/]")

    effective_job_id = job_id
    snapshot: dict

    shared_client: httpx.Client | None = (
        mdwb_cli._client(settings, http2=http2) if reuse_session else None
    )
    try:
        if effective_job_id is None:
            job = submit_job(
                url=url or "",
                settings=settings,
                http2=http2,
                profile=profile,
                ocr_policy=ocr_policy,
                client=shared_client,
            )
            job_id_value = job.get("id")
            if not job_id_value:
                raise RuntimeError("Capture job did not return a job id.")
            effective_job_id = str(job_id_value)

        snapshot = wait_for_completion(
            effective_job_id,
            settings,
            http2=http2,
            poll_interval=poll_interval,
            timeout=timeout,
            client=shared_client,
        )

        state = snapshot.get("state")
        if state != "DONE":
            manifest = snapshot.get("manifest")
            raise RuntimeError(
                f"Job {effective_job_id} finished in state {state}: {manifest or snapshot}"
            )

        markdown = fetch_markdown(effective_job_id, settings, http2=http2, client=shared_client)
        return CaptureResult(job_id=effective_job_id, snapshot=snapshot, markdown=markdown)
    finally:
        if shared_client is not None:
            shared_client.close()


def _article_markdown(markdown: str) -> str:
    """Keep article content while excluding generated metadata and fenced code."""

    lines: list[str] = []
    fence_char: str | None = None
    fence_length = 0
    in_comment = False
    for raw_line in markdown.splitlines():
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", raw_line)
        if fence_char is not None:
            if (
                fence
                and fence[1][0] == fence_char
                and len(fence[1]) >= fence_length
                and not fence[2].strip()
            ):
                fence_char = None
            continue
        if (
            not in_comment
            and lines
            and lines[-1] == "## Links Appendix"
            and raw_line.startswith("<!-- links-appendix:")
        ):
            lines.pop()
            break
        fragments: list[str] = []
        position = 0
        while position < len(raw_line):
            if in_comment:
                end = raw_line.find("-->", position)
                if end == -1:
                    break
                position = end + 3
                in_comment = False
            else:
                start = raw_line.find("<!--", position)
                if start == -1:
                    fragments.append(raw_line[position:])
                    break
                fragments.extend((raw_line[position:start], " "))
                position = start + 4
                in_comment = True
        line = "".join(fragments)
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            fence_char, fence_length = fence[1][0], len(fence[1])
            continue
        lines.append(line)
    return "\n".join(lines)


def _strip_markdown(markdown: str) -> str:
    """Coarsely strip visible article Markdown to help extractive summaries."""

    text = _article_markdown(markdown)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"^>+\s*", "", text, flags=re.M)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\*{1,3}([^*]+)\*{1,3}", r"\1", text)
    text = re.sub(r"_([^_]+)_", r"\1", text)
    text = re.sub(r"~{2}([^~]+)~{2}", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def summarize_markdown(markdown: str, *, sentences: int = 5) -> str:
    """Return the first N visible article sentences, without generated metadata."""

    if sentences <= 0:
        return ""
    plain = _strip_markdown(markdown)
    if not plain:
        return ""
    chunks = re.split(r"(?<=[.!?])\s+", plain)
    return " ".join(chunks[:sentences]).strip()


def _normalize_task_line(line: str, *, under_task_heading: bool = False) -> Optional[str]:
    stripped = line.strip()
    if not stripped or re.fullmatch(r"[-_* ]{3,}", stripped):
        return None
    bullet = re.match(r"^(?:[-*+]|\d+[.)])\s+(.*)$", stripped)
    body = bullet[1] if bullet else stripped
    checkbox = re.match(r"^\[([ xX])\]\s*(.*)$", body)
    if checkbox:
        return checkbox[2].strip() if checkbox[1] == " " else None
    keyword = re.match(r"^(?:todo|task|next|action):\s*(.*)$", body, re.I)
    if keyword:
        return keyword[1].strip()
    if under_task_heading:
        return body
    return None


def extract_todos(
    markdown: str,
    *,
    max_tasks: int = 8,
    heading_keywords: Optional[Sequence[str]] = None,
) -> list[str]:
    """Extract unfinished tasks explicitly marked or inside an action section."""

    if max_tasks <= 0:
        return []
    keywords = tuple(heading_keywords or ("todo", "task", "next", "action", "action-item"))
    tasks: list[str] = []
    seen: set[str] = set()
    headings: list[tuple[int, bool]] = []

    for raw_line in _article_markdown(markdown).splitlines():
        line = raw_line.strip()
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            depth = len(heading[1])
            while headings and headings[-1][0] >= depth:
                headings.pop()
            actionable = any(
                re.search(rf"(?<!\w){re.escape(keyword)}s?(?!\w)", heading[2], re.I)
                for keyword in keywords
                if keyword
            )
            headings.append((depth, actionable))
            continue
        candidate = _normalize_task_line(
            line, under_task_heading=any(actionable for _, actionable in headings)
        )
        if candidate:
            cleaned = candidate.rstrip(".").strip()
            if cleaned and cleaned not in seen:
                tasks.append(cleaned)
                seen.add(cleaned)
        if len(tasks) >= max_tasks:
            break
    return tasks


def save_text(path: Path, content: str) -> None:
    """Write text content to disk (UTF-8) creating parent directories."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def save_json(path: Path, payload: object) -> None:
    """Write JSON payload to disk (pretty-printed)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
