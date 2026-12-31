from __future__ import annotations

import time
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Optional, Sequence

import httpx

import typer
from rich.console import Console

from app.extraction import extract_source_todos, summarize_source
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


def summarize_markdown(markdown: str, *, sentences: int = 5) -> str:
    """Use the same source-grounded sentence selection as GET /jobs/{id}/summary."""
    return " ".join(summarize_source(markdown, sentences=sentences).texts)


def extract_todos(
    markdown: str,
    *,
    max_tasks: int = 8,
    heading_keywords: Optional[Sequence[str]] = None,
) -> list[str]:
    """Use the same explicit task selection as GET /jobs/{id}/todos."""
    return extract_source_todos(
        markdown,
        max_tasks=max_tasks,
        heading_keywords=heading_keywords,
    ).texts


def save_text(path: Path, content: str) -> None:
    """Write text content to disk (UTF-8) creating parent directories."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def save_json(path: Path, payload: object) -> None:
    """Write JSON payload to disk (pretty-printed)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
