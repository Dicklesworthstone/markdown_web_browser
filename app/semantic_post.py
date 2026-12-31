"""Optional semantic post-processing pass that cleans Markdown via an LLM."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlparse
import json
import logging
import re
import time

import httpx

from app.citations import _source_evidence, write_inline


MAX_SEMANTIC_RESPONSE_BYTES = 20 * 1024 * 1024
_PRODUCER_COMMENT = re.compile(
    r"<!--[ \t]*(?:(?:source|seam-marker|dom-assist|normalized-heading|overlap-dedup|dedup|inline):"
    r"|(?:table-header-trimmed|code-continued)\b)[\s\S]*?(?:-->|\Z)"
)
_TOKEN_COUNTERS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
    }
)


@dataclass(slots=True)
class SemanticPostSettings:
    """Configuration for semantic post-processing."""

    enabled: bool = False
    endpoint: str = ""
    model: str = ""
    api_key: str = ""
    timeout_ms: int = 30000
    max_chars: int | None = None


LOGGER = logging.getLogger(__name__)

RequestFn = Callable[[str, dict[str, Any], dict[str, str], float], Awaitable[Mapping[str, Any]]]


class SemanticPostResult:
    """Return value describing the semantic correction stage."""

    __slots__ = ("markdown", "summary")

    def __init__(self, markdown: str, summary: dict[str, Any] | None) -> None:
        self.markdown = markdown
        self.summary = summary


class _SemanticPostRejected(ValueError):
    """A fixed local reason, never provider-controlled error text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class _SourceContract:
    comments: tuple[str, ...]
    code: tuple[str, ...]
    has_content: bool


async def _await_semantic_task[T](task: asyncio.Task[T]) -> T:
    """Keep admitted parsing and transport cleanup owned through cancellation."""
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.done():
                try:
                    result = task.result()
                except Exception as exc:
                    raise asyncio.CancelledError from exc
                break
        except Exception as exc:
            if cancelled:
                raise asyncio.CancelledError from exc
            raise
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _semantic_work[T](operation: Callable[[], T]) -> T:
    return await _await_semantic_task(asyncio.create_task(asyncio.to_thread(operation)))


def _bounded_utf8(text: str) -> int:
    if len(text) > MAX_SEMANTIC_RESPONSE_BYTES:
        raise _SemanticPostRejected("response_too_large")
    if "\x00" in text:
        raise _SemanticPostRejected("invalid_response")
    size = 0
    try:
        for offset in range(0, len(text), 8192):
            size += len(text[offset : offset + 8192].encode("utf-8"))
            if size > MAX_SEMANTIC_RESPONSE_BYTES:
                raise _SemanticPostRejected("response_too_large")
    except UnicodeError:
        raise _SemanticPostRejected("invalid_response") from None
    return size


def _source_contract(markdown: str) -> _SourceContract:
    _bounded_utf8(markdown)
    evidence = _source_evidence(markdown)
    return _SourceContract(
        # Real boundaries can be inline in tables or inside an OCR-open fence.
        # Protect their exact bytes/order, including literal producer examples.
        comments=tuple(match[0] for match in _PRODUCER_COMMENT.finditer(markdown)),
        code=tuple(markdown[left:right] for left, right in evidence.code),
        has_content=any(markdown[left:right].strip() for left, right in evidence.visible),
    )


def _bounded_response(response: Mapping[str, Any]) -> None:
    """Apply the wire bound to injected requesters as well as real HTTP replies."""
    try:
        size = 0
        for part in json.JSONEncoder(
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).iterencode(dict(response)):
            if len(part) > MAX_SEMANTIC_RESPONSE_BYTES - size:
                raise _SemanticPostRejected("response_too_large")
            size += len(part.encode("utf-8"))
            if size > MAX_SEMANTIC_RESPONSE_BYTES:
                raise _SemanticPostRejected("response_too_large")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, _SemanticPostRejected):
            raise
        raise _SemanticPostRejected("invalid_response") from None


def _validate_semantic_response(
    response: Any,
    source: _SourceContract,
) -> tuple[str, dict[str, int]]:
    if not isinstance(response, Mapping):
        raise _SemanticPostRejected("invalid_response")
    _bounded_response(response)
    markdown = _extract_semantic_markdown(response)
    if markdown is None:
        raise _SemanticPostRejected("missing_markdown")
    candidate = _source_contract(markdown)
    if not candidate.has_content:
        raise _SemanticPostRejected("empty_markdown")
    if source.comments != candidate.comments:
        raise _SemanticPostRejected("provenance_changed")
    if source.code != candidate.code:
        raise _SemanticPostRejected("literal_code_changed")
    raw_usage = response.get("token_usage") or response.get("usage")
    usage = (
        {
            key: value
            for key, value in raw_usage.items()
            if key in _TOKEN_COUNTERS and type(value) is int and value >= 0
        }
        if isinstance(raw_usage, Mapping)
        else {}
    )
    return markdown, usage


def _preserved_result(
    markdown: str,
    *,
    settings: SemanticPostSettings,
    provider: str,
    reason: str,
    start: float,
    skipped: bool = False,
) -> SemanticPostResult:
    if not skipped:
        LOGGER.warning("Semantic post-processing retained original Markdown: %s", reason)
    return SemanticPostResult(
        markdown,
        _build_summary(
            status="skipped" if skipped else "error",
            settings=settings,
            provider=provider,
            reason=reason,
            error=None if skipped else reason,
            latency_ms=int((time.perf_counter() - start) * 1000),
            applied=False,
            extra={"preserved_original": True, "input_chars": len(markdown)},
        ),
    )


async def apply_semantic_post(
    *,
    markdown: str,
    manifest: Any,
    job_id: str,
    settings: SemanticPostSettings,
    requester: RequestFn | None = None,
) -> SemanticPostResult:
    """Run the optional semantic fixer if it's enabled and properly configured."""

    if not settings.enabled:
        return SemanticPostResult(markdown, None)

    requester = requester or _post_semantic_payload
    summary: dict[str, Any] | None = None
    if not settings.endpoint:
        summary = _build_summary(
            status="skipped",
            settings=settings,
            provider=_provider_label(settings.endpoint),
            reason="missing_endpoint",
        )
        return SemanticPostResult(markdown, summary)

    if not markdown.strip():
        summary = _build_summary(
            status="skipped",
            settings=settings,
            provider=_provider_label(settings.endpoint),
            reason="empty_markdown",
        )
        return SemanticPostResult(markdown, summary)

    if settings.max_chars and len(markdown) > settings.max_chars:
        summary = _build_summary(
            status="skipped",
            settings=settings,
            provider=_provider_label(settings.endpoint),
            reason="exceeds_max_chars",
            extra={"max_chars": settings.max_chars, "observed_chars": len(markdown)},
        )
        return SemanticPostResult(markdown, summary)

    start = time.perf_counter()
    provider = _provider_label(settings.endpoint)
    try:
        # Places of links and code would no longer be right after a change of the text.
        sent = await _semantic_work(lambda: write_inline(markdown))
        source = await _semantic_work(lambda: _source_contract(sent))
    except _SemanticPostRejected as exc:
        oversize = exc.code == "response_too_large"
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason="exceeds_validation_limit" if oversize else exc.code,
            skipped=oversize,
        )
    except Exception:
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason="invalid_response",
        )
    if not source.has_content:
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason="empty_markdown",
            skipped=True,
        )

    endpoint_url = _normalize_semantic_endpoint(settings.endpoint)
    is_openai_chat = endpoint_url.rstrip("/").endswith("/chat/completions")
    messages = [
        {
            "role": "system",
            "content": (
                "You are a Markdown post-processor. Clean OCR artifacts, broken words, "
                "and duplicated seam lines while preserving all factual content, headings, "
                "links, tables, code blocks, and provenance HTML comments. Return only the "
                "cleaned Markdown."
            ),
        },
        {"role": "user", "content": sent},
    ]
    if is_openai_chat:
        payload: dict[str, Any] = {
            "model": settings.model or "gpt-4o-mini",
            "messages": messages,
            "temperature": 0.0,
        }
    else:
        payload = {
            "job_id": job_id,
            "markdown": sent,
            "model": settings.model,
            "manifest": _manifest_excerpt(manifest),
            "messages": messages,
        }
    headers = {
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    }
    if settings.api_key:
        raw_key = settings.api_key.strip()
        if raw_key:
            headers["Authorization"] = (
                raw_key if raw_key.lower().startswith("bearer ") else f"Bearer {raw_key}"
            )

    try:
        timeout = settings.timeout_ms / 1000.0
        async with asyncio.timeout(timeout):
            response = await requester(endpoint_url, payload, headers, timeout)
    except _SemanticPostRejected as exc:
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason=exc.code,
        )
    except TimeoutError:
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason="request_timeout",
        )
    except Exception:
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason="request_failed",
        )

    try:
        new_markdown, usage = await _semantic_work(
            lambda: _validate_semantic_response(response, source)
        )
    except _SemanticPostRejected as exc:
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason=exc.code,
        )
    except Exception:
        return _preserved_result(
            markdown,
            settings=settings,
            provider=provider,
            start=start,
            reason="invalid_response",
        )

    applied = new_markdown != sent
    if not applied:
        new_markdown = markdown
    summary = _build_summary(
        status="success",
        settings=settings,
        provider=provider,
        latency_ms=int((time.perf_counter() - start) * 1000),
        applied=applied,
        delta_chars=len(new_markdown) - len(markdown),
        extra={
            "token_usage": usage or None,
            "input_chars": len(markdown),
            "output_chars": len(new_markdown),
        },
    )
    return SemanticPostResult(new_markdown, summary)


def _normalize_semantic_endpoint(endpoint: str) -> str:
    cleaned = endpoint.strip()
    if cleaned.rstrip("/").endswith("/v1"):
        return f"{cleaned.rstrip('/')}/chat/completions"
    return cleaned


def _check_completion(*layers: Mapping[str, Any]) -> None:
    for layer in layers:
        if layer.get("error"):
            raise _SemanticPostRejected("provider_error")
        if layer.get("refusal"):
            raise _SemanticPostRejected("provider_refusal")
        if layer.get("tool_calls") or layer.get("function_call"):
            raise _SemanticPostRejected("tool_calls")
    for layer in layers:
        if "finish_reason" in layer and layer["finish_reason"] != "stop":
            raise _SemanticPostRejected("incomplete_response")
        if (
            layer.get("status") in ("incomplete", "in_progress", "queued", "truncated")
            or layer.get("incomplete_details") is not None
            or layer.get("truncated") is True
            or layer.get("incomplete") is True
        ):
            raise _SemanticPostRejected("incomplete_response")
        if layer.get("status") in ("failed", "error", "cancelled"):
            raise _SemanticPostRejected("provider_error")


def _extract_semantic_markdown(response: Mapping[str, Any]) -> str | None:
    _check_completion(response)
    direct: str | None = None
    first: Mapping[str, Any] | None = None
    message: Mapping[str, Any] | None = None
    choices = response.get("choices")
    if choices is not None:
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise _SemanticPostRejected("invalid_response")
        first = choices[0]
        raw_message = first.get("message")
        if raw_message is not None:
            if not isinstance(raw_message, Mapping):
                raise _SemanticPostRejected("invalid_response")
            message = raw_message
        _check_completion(first, message or {})
    if "markdown" in response:
        if not isinstance(response["markdown"], str):
            raise _SemanticPostRejected("invalid_response")
        direct = response["markdown"]
    if message is not None:
        content = message.get("content")
        if isinstance(content, str):
            return direct if direct is not None else content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if not isinstance(item, Mapping):
                    raise _SemanticPostRejected("invalid_response")
                _check_completion(item)
                kind = item.get("type", "text")
                if kind == "refusal":
                    raise _SemanticPostRejected("provider_refusal")
                if kind in ("tool_call", "tool_use", "function_call"):
                    raise _SemanticPostRejected("tool_calls")
                if kind not in ("text", "output_text") or not isinstance(item.get("text"), str):
                    raise _SemanticPostRejected("invalid_response")
                parts.append(item["text"])
            return direct if direct is not None else "\n".join(parts)
        if content is not None:
            raise _SemanticPostRejected("invalid_response")
    if first is not None and "text" in first:
        if not isinstance(first["text"], str):
            raise _SemanticPostRejected("invalid_response")
        return direct if direct is not None else first["text"]
    return direct


async def _post_semantic_payload(
    endpoint: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> Mapping[str, Any]:
    client = httpx.AsyncClient(timeout=timeout)
    response: httpx.Response | None = None

    async def close() -> None:
        try:
            if response is not None:
                await response.aclose()
        finally:
            await client.aclose()

    try:
        request = client.build_request("POST", endpoint, json=payload, headers=headers)
        response = await client.send(request, stream=True)
        response.raise_for_status()
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise _SemanticPostRejected("invalid_response")
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
            try:
                declared = int(content_length)
            except ValueError:
                raise _SemanticPostRejected("invalid_response") from None
            if declared < 0:
                raise _SemanticPostRejected("invalid_response")
            if declared > MAX_SEMANTIC_RESPONSE_BYTES:
                raise _SemanticPostRejected("response_too_large")
        if not isinstance(response.stream, httpx.AsyncByteStream):
            raise _SemanticPostRejected("invalid_response")
        body = bytearray()
        # Encoding is already identity. HTTPX's aiter_bytes/aiter_raw closes
        # at EOF and marks the response closed before stream.aclose finishes.
        # Keep that close exclusively in the drained finally task below.
        async for chunk in response.stream:
            if len(body) + len(chunk) > MAX_SEMANTIC_RESPONSE_BYTES:
                raise _SemanticPostRejected("response_too_large")
            body.extend(chunk)
        return await _semantic_work(lambda: _decode_response(bytes(body)))
    finally:
        await _await_semantic_task(asyncio.create_task(close()))


def _decode_response(payload: bytes) -> Mapping[str, Any]:
    def invalid_constant(value: str) -> None:
        raise _SemanticPostRejected("invalid_response")

    try:
        response = json.loads(payload.decode("utf-8"), parse_constant=invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise _SemanticPostRejected("invalid_response") from None
    if not isinstance(response, dict):
        raise _SemanticPostRejected("invalid_response")
    return response


def _build_summary(
    *,
    status: str,
    settings: SemanticPostSettings,
    provider: str,
    reason: str | None = None,
    error: str | None = None,
    latency_ms: int | None = None,
    applied: bool | None = None,
    delta_chars: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "enabled": settings.enabled,
        "status": status,
        "provider": provider,
    }
    if settings.model:
        summary["configured_model"] = settings.model
    if reason:
        summary["reason"] = reason
    if latency_ms is not None:
        summary["latency_ms"] = latency_ms
    if applied is not None:
        summary["applied"] = applied
    if delta_chars is not None:
        summary["delta_chars"] = delta_chars
    if error:
        summary["error"] = error[:300]
    if extra:
        for key, value in extra.items():
            if value is not None:
                summary[key] = value
    return summary


def _manifest_excerpt(manifest: Any) -> Mapping[str, Any] | None:
    if manifest is None:
        return None
    payload: Mapping[str, Any] | None = None
    if is_dataclass(manifest):
        payload = asdict(manifest)
    elif isinstance(manifest, Mapping):
        payload = manifest
    if not payload:
        return None
    excerpt: dict[str, Any] = {}
    for key in (
        "url",
        "tiles_total",
        "warnings",
        "dom_assist_summary",
        "blocklist_hits",
        "validation_failures",
    ):
        value = payload.get(key)
        if value not in (None, "", []):
            excerpt[key] = value
    if "environment" in payload and isinstance(payload["environment"], Mapping):
        env = payload["environment"]
        excerpt["environment"] = {
            "cft_label": env.get("cft_label"),
            "cft_version": env.get("cft_version"),
            "browser_transport": env.get("browser_transport"),
            "ocr_model": env.get("ocr_model"),
        }
    return excerpt or None


def _provider_label(endpoint: str | None) -> str:
    if not endpoint:
        return "semantic-post"
    try:
        return urlparse(endpoint).hostname or "semantic-post"
    except ValueError:
        return "semantic-post"
