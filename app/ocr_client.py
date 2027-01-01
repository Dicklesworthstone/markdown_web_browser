"""olmOCR client adapters for remote/local inference."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, nullcontext
import base64
import hashlib
import json
import logging
import time
from urllib.parse import urlparse
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, Protocol, Sequence
from weakref import WeakKeyDictionary

import httpx

from app.hardware import HardwareCapabilitySnapshot, available_cores, get_host_capabilities
from app.local_ocr import ensure_local_ocr_service
from app.ocr_policy import (
    BACKEND_MODE_MAAS,
    BACKEND_MODE_OPENAI_COMPATIBLE,
    OCRBackendCandidate,
    OCRHysteresisSettings,
    OCRPolicyDecision,
    OCRPolicyInputs,
    OCRPolicyRuntimeState,
    OCRReevaluationContext,
    OCRRuntimeSignal,
    PROMPT_TEMPLATE_GENERIC_OCR,
    PROMPT_TEMPLATE_GLM_OCR_DEFAULT,
    REASON_REEVAL_SUPPRESSED_COOLDOWN,
    REASON_REEVAL_SUPPRESSED_FLAPPING,
    load_model_policies,
    resolve_prompt_template,
    select_ocr_backend,
    should_reevaluate_policy,
)
from app.settings import Settings, get_settings, resolve_ocr_backend_defaults
from app.remote_ocr import (
    NATIVE_REMOTE_MODES,
    RemoteOCRError,
    remote_client,
    remote_endpoint,
    remote_headers,
    remote_health_url,
    remote_request_identity,
    send_with_cleanup,
    submit_remote_tile,
)
from app.worker_capacity import (
    CapacityConfigurationError,
    SharedResourceCapacity,
    async_capacity_slot,
)

if TYPE_CHECKING:
    from app.tesseract import TesseractResult

LOGGER = logging.getLogger(__name__)
DEFAULT_ENDPOINT_SUFFIX = "/chat/completions"  # OpenAI-compatible endpoint
REQUEST_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
_BACKOFF_SCHEDULE = (3.0, 9.0)
_MAX_ATTEMPTS = len(_BACKOFF_SCHEDULE) + 1
_QUOTA_WARNING_RATIO = 0.7
_CPU_LATENCY_SPIKE_MS = 20_000
_CIRCUIT_BREAKER_FAILURE_THRESHOLD = 2
_CIRCUIT_BREAKER_OPEN_SECONDS = 120
_POLICY_HYSTERESIS_DEFAULTS = OCRHysteresisSettings()
REASON_FAILOVER_SUBMISSION_FAILED = "runtime.failover.submission-failed"
REASON_FAILOVER_LOCAL_UNHEALTHY = "runtime.failover.local-unhealthy"
REASON_FAILOVER_CIRCUIT_OPEN = "runtime.failover.circuit-open"
REASON_FAILOVER_COMPLETE_CHECKPOINT = "runtime.failover.complete-checkpoint"
REASON_FAILOVER_PROMOTED = "runtime.failover.promoted"
OCR_PREVIEW_TILE_LIMIT = 64
OCR_PREVIEW_TILE_BYTES = 8 * 1024
GLM_OPENAI_DEFAULT_MODEL = "glm-ocr"
GLM_MAAS_DEFAULT_MODEL = "glm-ocr"
GLM_MAAS_DEFAULT_API_URL = "https://open.bigmodel.cn/api/paas/v4/layout_parsing"
GLM_DEFAULT_PROMPT = (
    "Recognize the text in the image and output in Markdown format. Preserve the original "
    "layout including headings, paragraphs, tables, and formulas."
)
OLMOCR_V4_YAML_PROMPT = (
    "Attached is one page of a document that you must process. "
    "Just return the plain text representation of this document as if you were reading it naturally. "
    "Convert equations to LaTeX and tables to HTML.\n"
    "If there are any figures or charts, label them with the following markdown syntax "
    "![Alt text describing the contents of the figure](page_startx_starty_width_height.png)\n"
    "Return your output as markdown, with a front matter section on top specifying values for the "
    "primary_language, is_rotation_valid, rotation_correction, is_table, and is_diagram parameters."
)
GENERIC_OCR_PROMPT = (
    "Extract all visible text from the attached image and return clean Markdown preserving headings, "
    "lists, tables, code blocks, and reading order."
)


@asynccontextmanager
async def _focr_slot(settings: Settings) -> AsyncGenerator[tuple[int, ...]]:
    """Count local inference globally and admit only one loaded model at a time."""
    local = SharedResourceCapacity(settings.storage.db_path, 1, resource="ocr-local")
    capacity = SharedResourceCapacity(
        settings.storage.db_path, settings.ocr.global_max_concurrency, resource="ocr"
    )
    try:
        # Wait for the model first, leaving remote requests their global budget.
        async with (
            async_capacity_slot(local) as local_lease,
            async_capacity_slot(capacity) as global_lease,
        ):
            yield local_lease.inherited_fds + global_lease.inherited_fds
    finally:
        try:
            await capacity.aclose()
        finally:
            await local.aclose()


def _matching_model_policy(name: str | None):
    """Return the origin policy for ``name``, including disabled entries."""

    if not name:
        return None
    folded = name.casefold()
    for policy in load_model_policies():
        if folded in {value.casefold() for value in [policy.key, *policy.aliases]}:
            return policy
    return None


@dataclass(slots=True, frozen=True)
class OCRBackendRuntime:
    """Normalized OCR backend identity captured in manifests/telemetry."""

    backend_id: str
    backend_mode: str
    hardware_path: str
    fallback_chain: tuple[str, ...]
    provider: str
    reason_codes: tuple[str, ...] = ()
    reevaluate_after_s: int = 120


@dataclass(slots=True, frozen=True)
class OCRBackendProbe:
    """Static backend capabilities resolved from runtime configuration."""

    backend: OCRBackendRuntime
    endpoint: str
    model: str
    capabilities: dict[str, object]
    local_service: dict[str, object] | None = None


@dataclass(slots=True, frozen=True)
class OCRBackendHealth:
    """Best-effort backend health check metadata."""

    backend: OCRBackendRuntime
    healthy: bool
    status_code: int | None = None
    latency_ms: int | None = None
    reason_code: str | None = None
    detail: str | None = None
    local_service: dict[str, object] | None = None


class OCRBackend(Protocol):
    """Backend contract used by policy/autopilot and adapter implementations."""

    async def submit(
        self,
        *,
        requests: Sequence["OCRRequest"],
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> "SubmitTilesResult": ...

    async def probe(
        self,
        *,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> OCRBackendProbe: ...

    async def health(
        self,
        *,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> OCRBackendHealth: ...


def normalize_glm_file_reference(file_ref: str, *, mime_type: str = "image/png") -> str:
    """Normalize GLM MaaS file input to URL or data URI.

    GLM MaaS accepts either an HTTP(S) URL or a ``data:<mime>;base64,...`` URI for the
    ``file`` field. This helper wraps raw base64 input into a standards-compliant data URI.
    """

    raw = file_ref.strip()
    if not raw:
        raise ValueError("GLM file reference cannot be empty")
    if raw.startswith(("http://", "https://", "data:")):
        return raw
    return f"data:{mime_type};base64,{raw}"


def build_glm_maas_payload(
    *,
    file_ref: str,
    model: str = GLM_MAAS_DEFAULT_MODEL,
) -> dict[str, Any]:
    """Build request payload for GLM MaaS layout parsing API."""

    return {
        "model": model,
        "file": normalize_glm_file_reference(file_ref),
    }


def build_glm_openai_chat_payload(
    *,
    image_b64: str,
    model: str = GLM_OPENAI_DEFAULT_MODEL,
    prompt: str = GLM_DEFAULT_PROMPT,
    max_tokens: int = 4096,
    temperature: float = 0.01,
) -> dict[str, Any]:
    """Build OpenAI-compatible vision payload for GLM self-hosted endpoints."""

    image_ref = normalize_glm_file_reference(image_b64)
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_ref}},
                ],
            }
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }


class OCRResponseError(ValueError):
    """A provider returned incomplete or invalid output; contains no response text."""


def _validate_ocr_response(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise OCRResponseError("OCR response must be a JSON object")
    if payload.get("error") or payload.get("errors"):
        raise OCRResponseError("OCR response contains a provider error")
    if "finish_reason" in payload and payload["finish_reason"] != "stop":
        raise OCRResponseError("OCR response is incomplete or refused")
    if payload.get("refusal") not in (None, ""):
        raise OCRResponseError("OCR response contains a refusal")
    if payload.get("tool_calls") or payload.get("function_call"):
        raise OCRResponseError("OCR response contains a tool call instead of a transcription")


def _extract_direct_text(payload: dict[str, Any], keys: Sequence[str]) -> str | None:
    """An explicit text field must be a string, including a valid blank result."""
    for key in keys:
        if key in payload:
            value = payload[key]
            if not isinstance(value, str):
                raise OCRResponseError("OCR response contains malformed transcription text")
            return value.strip()
    return None


def extract_glm_openai_markdown(response_json: dict[str, Any]) -> str:
    """Read one complete OpenAI-compatible choice or a direct text response.

    Some local endpoints omit completion metadata. When it is supplied it must
    affirm a normal stop; a truncated/refused choice cannot fall through to an
    unrelated top-level text field. Null is never a blank transcription.
    """

    _validate_ocr_response(response_json)
    if "choices" in response_json:
        choices = response_json["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise OCRResponseError("OCR response must contain exactly one completion choice")
        first = choices[0]
        _validate_ocr_response(first)
        if "message" in first:
            message = first["message"]
            _validate_ocr_response(message)
            if message.get("role", "assistant") != "assistant":
                raise OCRResponseError("OCR response is not an assistant message")
            return _extract_openai_message_content(message.get("content"))
        content = _extract_direct_text(first, ("text",))
    else:
        content = _extract_direct_text(response_json, ("markdown", "content", "text"))
    if content is not None:
        return content
    raise OCRResponseError("GLM OpenAI response missing markdown/text content")


def extract_glm_maas_markdown(response_json: dict[str, Any]) -> str:
    """Extract Markdown from GLM MaaS responses.

    The layout_parsing API uses ``md_results``. Configured adapters may also
    return typed text fields in nested result/data blocks.
    """

    _validate_ocr_response(response_json)
    content = _extract_glm_nested_text(response_json)
    if content is not None:
        return content
    raise OCRResponseError("GLM MaaS response missing markdown/text content")


def _extract_openai_message_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list) or not content:
        raise OCRResponseError("OCR message contains no transcription text")
    parts: list[str] = []
    for item in content:
        _validate_ocr_response(item)
        if item.get("type") != "text" or not isinstance(item.get("text"), str):
            raise OCRResponseError("OCR message contains unexpected or malformed content")
        parts.append(item["text"].strip())
    return "\n".join(parts)


def _extract_glm_nested_text(payload: Any) -> str | None:
    if isinstance(payload, str):
        return payload.strip()
    if isinstance(payload, list):
        if not payload:
            return None
        parts: list[str] = []
        for entry in payload:
            nested = _extract_glm_nested_text(entry)
            if nested is None:
                raise OCRResponseError("GLM MaaS response contains an incomplete result list")
            parts.append(nested)
        return "\n\n".join(parts)
    if not isinstance(payload, dict):
        return None

    _validate_ocr_response(payload)
    text = _extract_direct_text(
        payload, ("md_results", "markdown", "content", "text", "result_markdown")
    )
    if text is not None:
        return text

    for key in ("data", "result", "output"):
        if key in payload:
            nested = _extract_glm_nested_text(payload[key])
            if nested is None:
                raise OCRResponseError("GLM MaaS response contains malformed nested output")
            return nested
    return None


class OCRPreviewError(RuntimeError):
    """Provisional output could not be published; never retry it as an OCR failure."""


class OCRCheckpointError(RuntimeError):
    """Durable OCR receipts could not be restored or published; never fail over."""


class OCRCheckpointStore(Protocol):
    """Job-scoped persistence bound by the caller to its owner and frozen source."""

    async def load(
        self,
        *,
        request_index: int,
        tile_id: str,
        tile_sha256: str,
        request_fingerprint: str,
    ) -> dict[str, Any] | None: ...

    async def save(
        self,
        *,
        request_index: int,
        tile_id: str,
        tile_sha256: str,
        request_fingerprint: str,
        result: dict[str, Any],
    ) -> None: ...


@dataclass(slots=True)
class OCRRequest:
    """Describe each tile submission to the OCR backend."""

    tile_id: str
    tile_bytes: bytes
    model: str | None = None


@dataclass(slots=True)
class OCRBatchTelemetry:
    """Structured metrics for each HTTP request sent to the OCR backend."""

    tile_ids: tuple[str, ...]
    latency_ms: int
    status_code: int
    request_id: str | None
    payload_bytes: int
    attempts: int
    requested_model: str | None = None
    served_model: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    reused: bool = False


@dataclass(slots=True)
class OCRQuotaStatus:
    """Tracks daily quota usage for hosted OCR endpoints."""

    limit: int | None
    used: int | None
    threshold_ratio: float
    warning_triggered: bool


@dataclass(slots=True)
class OCRFailoverEvent:
    """Structured failover transition/skip/failure metadata."""

    event: str
    backend_id: str
    backend_mode: str
    hardware_path: str
    reason_code: str
    from_backend_id: str | None = None
    next_backend_id: str | None = None
    status_code: int | None = None
    detail: str | None = None
    circuit_open: bool = False

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "event": self.event,
            "backend_id": self.backend_id,
            "backend_mode": self.backend_mode,
            "hardware_path": self.hardware_path,
            "reason_code": self.reason_code,
            "circuit_open": self.circuit_open,
        }
        if self.from_backend_id is not None:
            payload["from_backend_id"] = self.from_backend_id
        if self.next_backend_id is not None:
            payload["next_backend_id"] = self.next_backend_id
        if self.status_code is not None:
            payload["status_code"] = self.status_code
        if self.detail is not None:
            payload["detail"] = self.detail
        return payload


def _default_backend_runtime() -> OCRBackendRuntime:
    return OCRBackendRuntime(
        backend_id="olmocr-remote-openai",
        backend_mode=BACKEND_MODE_OPENAI_COMPATIBLE,
        hardware_path="remote",
        fallback_chain=("olmocr-remote-openai",),
        provider="olmocr",
        reason_codes=("policy.remote.fallback",),
        reevaluate_after_s=120,
    )


@dataclass(slots=True)
class SubmitTilesResult:
    """Return value for :func:`submit_tiles` with telemetry + quota state."""

    markdown_chunks: list[str]
    batches: list[OCRBatchTelemetry]
    quota: OCRQuotaStatus
    backend: OCRBackendRuntime = field(default_factory=_default_backend_runtime)
    host_capabilities: dict[str, object] | None = None
    local_service: dict[str, object] | None = None
    failover_events: list[OCRFailoverEvent] = field(default_factory=list)
    autotune: "OcrAutotuneSnapshot | None" = None
    reevaluate_policy: bool = False
    reevaluation_reason_code: str | None = None
    served_model: str | None = None
    prompt_template: str | None = None
    reused_tiles: int = 0
    ocr_layouts: list[dict[str, Any] | None] = field(default_factory=list)


@dataclass(slots=True)
class _EncodedTile:
    """Internal helper storing base64 payload + size metadata."""

    tile_id: str
    image_b64: str
    size_bytes: int
    model: str | None


@dataclass(slots=True)
class OcrAutotuneEvent:
    previous_limit: int
    new_limit: int
    reason: str
    status_code: int
    latency_ms: int
    attempts: int


@dataclass(slots=True)
class OcrAutotuneSnapshot:
    initial_limit: int
    final_limit: int
    peak_limit: int
    events: list[OcrAutotuneEvent] = field(default_factory=list)
    reevaluate_policy: bool = False
    reevaluation_reason_code: str | None = None
    policy_suppression_count: int = 0
    policy_cooldown_suppression_count: int = 0
    policy_flap_suppression_count: int = 0
    policy_switch_count_window: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "initial_limit": self.initial_limit,
            "final_limit": self.final_limit,
            "peak_limit": self.peak_limit,
            "reevaluate_policy": self.reevaluate_policy,
            "reevaluation_reason_code": self.reevaluation_reason_code,
            "policy_suppression_count": self.policy_suppression_count,
            "policy_cooldown_suppression_count": self.policy_cooldown_suppression_count,
            "policy_flap_suppression_count": self.policy_flap_suppression_count,
            "policy_switch_count_window": self.policy_switch_count_window,
            "events": [
                {
                    "previous_limit": e.previous_limit,
                    "new_limit": e.new_limit,
                    "reason": e.reason,
                    "status_code": e.status_code,
                    "latency_ms": e.latency_ms,
                    "attempts": e.attempts,
                }
                for e in self.events
            ],
        }


class _QuotaTracker:
    """Process-level tracker for hosted OCR quota consumption."""

    def __init__(self) -> None:
        self._current_day: str | None = None
        self._count: int = 0
        self._warned: bool = False

    def record(self, tiles: int, *, limit: int | None, ratio: float) -> OCRQuotaStatus:
        today = time.strftime("%Y-%m-%d")
        if self._current_day != today:
            self._current_day = today
            self._count = 0
            self._warned = False
        self._count += tiles
        warning = False
        if limit and not self._warned and self._count >= int(limit * ratio):
            warning = True
            self._warned = True
        return OCRQuotaStatus(
            limit=limit,
            used=self._count if limit else None,
            threshold_ratio=ratio,
            warning_triggered=warning,
        )

    def reset(self) -> None:
        """Reset tracker (useful for tests)."""

        self._current_day = None
        self._count = 0
        self._warned = False


_quota_tracker = _QuotaTracker()


class _CircuitBreaker:
    """Simple per-backend circuit breaker with failure threshold + cooldown."""

    def __init__(self, *, threshold: int, open_seconds: int) -> None:
        self._threshold = max(1, threshold)
        self._open_seconds = max(1, open_seconds)
        self._consecutive_failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def is_open(self, backend_id: str) -> bool:
        until = self._open_until.get(backend_id, 0.0)
        now = time.monotonic()
        if until <= now:
            if backend_id in self._open_until:
                self._open_until.pop(backend_id, None)
            return False
        return True

    def open_until(self, backend_id: str) -> float | None:
        until = self._open_until.get(backend_id)
        if until is None:
            return None
        remaining = until - time.monotonic()
        if remaining <= 0:
            self._open_until.pop(backend_id, None)
            return None
        return remaining

    def record_failure(self, backend_id: str) -> tuple[bool, float | None]:
        failures = self._consecutive_failures.get(backend_id, 0) + 1
        self._consecutive_failures[backend_id] = failures
        if failures < self._threshold:
            return False, None
        until = time.monotonic() + float(self._open_seconds)
        self._open_until[backend_id] = until
        return True, self._open_seconds

    def record_success(self, backend_id: str) -> None:
        self._consecutive_failures.pop(backend_id, None)
        self._open_until.pop(backend_id, None)

    def reset(self) -> None:
        self._consecutive_failures.clear()
        self._open_until.clear()


_circuit_breaker = _CircuitBreaker(
    threshold=_CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    open_seconds=_CIRCUIT_BREAKER_OPEN_SECONDS,
)
_policy_runtime_state_by_backend: dict[str, OCRPolicyRuntimeState] = {}


class _AutotuneController:
    """Latency/error-based concurrency controller."""

    def __init__(self, *, min_limit: int, max_limit: int) -> None:
        self._min = max(1, min_limit)
        self._max = max(self._min, max_limit)
        self._initial = self._min
        self._current = self._min
        self._peak = self._min
        self._events: list[OcrAutotuneEvent] = []
        self._success_streak = 0

    @property
    def current(self) -> int:
        return self._current

    def observe(self, telemetry: OCRBatchTelemetry) -> OcrAutotuneEvent | None:
        status = telemetry.status_code
        latency = telemetry.latency_ms
        attempts = telemetry.attempts
        new_limit = self._current
        reason: str | None = None

        if status in {408, 429} or status >= 500:
            new_limit = max(self._min, self._current - 1)
            reason = f"http-{status}"
            self._success_streak = 0
        elif attempts > 1:
            new_limit = max(self._min, self._current - 1)
            reason = "retry"
            self._success_streak = 0
        elif latency >= 7000:
            new_limit = max(self._min, self._current - 1)
            reason = "slow"
            self._success_streak = 0
        else:
            self._success_streak += 1
            if self._success_streak >= 2 and latency <= 3500 and self._current < self._max:
                new_limit = min(self._max, self._current + 1)
                reason = "healthy"

        if new_limit == self._current or reason is None:
            return None

        event = OcrAutotuneEvent(
            previous_limit=self._current,
            new_limit=new_limit,
            reason=reason,
            status_code=status,
            latency_ms=latency,
            attempts=attempts,
        )
        self._current = new_limit
        self._peak = max(self._peak, self._current)
        self._events.append(event)
        if len(self._events) > 50:
            del self._events[: len(self._events) - 50]
        return event

    def snapshot(self) -> OcrAutotuneSnapshot:
        return OcrAutotuneSnapshot(
            initial_limit=self._initial,
            final_limit=self._current,
            peak_limit=self._peak,
            events=list(self._events),
        )


class _AdaptiveLimiter:
    """Async semaphore wrapper with adjustable concurrency."""

    def __init__(self, controller: _AutotuneController) -> None:
        self._controller = controller
        self._semaphore = asyncio.Semaphore(controller.current)
        self._pending_reduction = 0
        self._limit_lock = asyncio.Lock()

    @asynccontextmanager
    async def slot(self):
        await self._semaphore.acquire()
        try:
            yield
        finally:
            # Protect _pending_reduction access to prevent race conditions
            async with self._limit_lock:
                if self._pending_reduction > 0:
                    self._pending_reduction -= 1
                else:
                    self._semaphore.release()

    async def record(self, telemetry: OCRBatchTelemetry) -> OcrAutotuneEvent | None:
        event = self._controller.observe(telemetry)
        if not event:
            return None
        async with self._limit_lock:
            diff = event.new_limit - event.previous_limit
            if diff > 0:
                for _ in range(diff):
                    self._semaphore.release()
            elif diff < 0:
                self._pending_reduction += -diff
        return event

    def snapshot(self) -> OcrAutotuneSnapshot:
        return self._controller.snapshot()


def resolve_ocr_backend(
    settings: Settings | None = None,
    *,
    capabilities: HardwareCapabilitySnapshot | None = None,
) -> OCRBackendRuntime:
    """Return normalized backend identity from runtime settings."""

    cfg = settings or get_settings()
    capability_snapshot = capabilities or get_host_capabilities()
    backend_id, backend_mode, hardware_path, fallback_chain, provider = (
        resolve_ocr_backend_defaults(cfg.ocr)
    )
    if cfg.ocr.local_engine:
        return OCRBackendRuntime(
            backend_id,
            backend_mode,
            hardware_path,
            fallback_chain,
            provider,
            reason_codes=(f"policy.{backend_id}.explicit",),
        )
    ordered_ids = [backend_id, *fallback_chain]
    deduped_ids: list[str] = []
    for candidate_id in ordered_ids:
        if candidate_id and candidate_id not in deduped_ids:
            deduped_ids.append(candidate_id)
    policy_candidates: list[OCRBackendCandidate] = []
    for candidate_id in deduped_ids:
        candidate_mode = (
            backend_mode if candidate_id == backend_id else _mode_from_backend_id(candidate_id)
        )
        candidate_hardware = _hardware_path_for_candidate(
            candidate_id,
            default_hardware_path=hardware_path,
            preferred_local_hardware=capability_snapshot.preferred_hardware_path,
        )
        policy_candidates.append(
            OCRBackendCandidate(
                backend_id=candidate_id,
                backend_mode=candidate_mode,
                hardware_path=candidate_hardware,
                healthy=None,
            )
        )
    decision = select_ocr_backend(OCRPolicyInputs(candidates=tuple(policy_candidates)))
    effective_chain = (decision.backend_id, *decision.fallback_chain)
    return OCRBackendRuntime(
        backend_id=decision.backend_id,
        backend_mode=decision.backend_mode,
        hardware_path=decision.hardware_path,
        fallback_chain=effective_chain,
        provider=provider,
        reason_codes=decision.reason_codes,
        reevaluate_after_s=decision.reevaluate_after_s,
    )


async def probe_ocr_backend(
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> OCRBackendProbe:
    """Resolve backend endpoint + static capabilities without sending OCR payloads."""

    _ = client  # Reserved for future adapter-specific probe requests.
    cfg = settings or get_settings()
    capabilities_snapshot = get_host_capabilities()
    backend = resolve_ocr_backend(cfg, capabilities=capabilities_snapshot)
    local_service: dict[str, object] | None = None
    if backend.backend_id == "tesseract":
        from app.tesseract import TesseractError, probe_identity

        local_service = {"model_inference_verified": False, "language": cfg.ocr.tesseract_language}
        try:
            version, digest = await probe_identity(
                executable=cfg.ocr.tesseract_executable,
                language=cfg.ocr.tesseract_language,
                timeout_seconds=min(cfg.ocr.tesseract_timeout_seconds, 5),
            )
            local_service.update(binary_ready=True, cli_version=version, recognizer_sha256=digest)
        except TesseractError as exc:
            local_service.update(binary_ready=False, error=str(exc))
        return OCRBackendProbe(
            backend=backend,
            endpoint=cfg.ocr.tesseract_executable,
            model=cfg.ocr.model,
            capabilities={
                "supports_submit": local_service["binary_ready"],
                "supports_probe": True,
                "supports_health": True,
                "protocol": "tesseract stdin stdout",
            },
            local_service=local_service,
        )
    if backend.backend_id == "focr":
        from app.focr import FocrError, probe_focr_version

        local_service = {"model_inference_verified": False}
        try:
            version = await probe_focr_version(
                executable=cfg.ocr.focr_executable,
                timeout_seconds=min(cfg.ocr.focr_timeout_seconds, 5),
            )
            local_service.update(binary_ready=True, cli_version=version)
        except FocrError as exc:
            local_service.update(binary_ready=False, error=str(exc))
        return OCRBackendProbe(
            backend=backend,
            endpoint=cfg.ocr.focr_executable,
            model=cfg.ocr.model,
            capabilities={
                "supports_submit": local_service["binary_ready"],
                "supports_probe": True,
                "supports_health": True,
                "protocol": "ocr-batch --json",
                "batches_per_capture": 1,
            },
            local_service=local_service,
        )
    if backend.backend_id.endswith("-local-openai"):
        status = await ensure_local_ocr_service(
            settings=cfg,
            capabilities=capabilities_snapshot,
            preferred_hardware_path=backend.hardware_path,
        )
        local_service = status.to_dict()
    native_remote = backend.backend_mode in NATIVE_REMOTE_MODES
    endpoint = (
        remote_endpoint(settings=cfg.ocr, backend_mode=backend.backend_mode)
        if native_remote
        else _normalize_endpoint(
            _select_server_url(cfg, backend=backend),
            backend_mode=backend.backend_mode,
        )
    )
    model_policy = _matching_model_policy(cfg.ocr.model)
    capabilities: dict[str, object] = {
        "supports_submit": backend.backend_mode
        in {BACKEND_MODE_OPENAI_COMPATIBLE, BACKEND_MODE_MAAS, *NATIVE_REMOTE_MODES},
        "supports_probe": True,
        "supports_health": True,
        "max_batch_tiles": cfg.ocr.max_batch_tiles,
        "max_batch_bytes": cfg.ocr.max_batch_bytes,
        "max_tiles_in_flight": (
            model_policy.max_tiles_in_flight if model_policy else cfg.ocr.max_concurrency
        ),
        "prompt_template": (
            PROMPT_TEMPLATE_GENERIC_OCR if native_remote else resolve_prompt_template(cfg.ocr.model)
        ),
        "long_side_px": model_policy.long_side_px if model_policy else 1288,
        "reason_codes": list(backend.reason_codes),
        "reevaluate_after_s": backend.reevaluate_after_s,
        "host_capabilities": capabilities_snapshot.to_dict(),
    }
    min_concurrency, max_concurrency, tuning_profile = _resolve_runtime_concurrency_limits(
        settings=cfg,
        backend=backend,
        capabilities=capabilities_snapshot,
    )
    capabilities["min_concurrency"] = min_concurrency
    capabilities["max_concurrency"] = max_concurrency
    capabilities["tuning_profile"] = tuning_profile
    if native_remote:
        capabilities["transport"] = cfg.ocr.remote.transport
        capabilities["max_output_tokens"] = cfg.ocr.remote.max_output_tokens
        capabilities["reasoning_effort"] = cfg.ocr.remote.reasoning_effort
    if backend.backend_id.endswith("-local-openai"):
        capabilities["model_aliases"] = list(
            _model_alias_candidates(cfg.ocr.model, backend_id=backend.backend_id)
        )
        if local_service is not None:
            capabilities["local_service"] = local_service
    return OCRBackendProbe(
        backend=backend,
        endpoint=endpoint,
        model=cfg.ocr.model,
        capabilities=capabilities,
        local_service=local_service,
    )


async def healthcheck_ocr_backend(
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> OCRBackendHealth:
    """Run a best-effort liveness check for the configured OCR backend endpoint."""

    probe = await probe_ocr_backend(settings=settings, client=client)
    cfg = settings or get_settings()
    if probe.backend.backend_id == "tesseract":
        from io import BytesIO

        from PIL import Image, ImageDraw, ImageFont

        from app.tesseract import TesseractError

        local_service = dict(probe.local_service or {})
        if not local_service.get("binary_ready"):
            return OCRBackendHealth(
                backend=probe.backend,
                healthy=False,
                reason_code="tesseract-unavailable",
                detail=str(local_service.get("error")),
                local_service=local_service,
            )
        image = Image.new("RGB", (480, 128), "white")
        ImageDraw.Draw(image).text(
            (24, 28),
            "INVOICE 7319",
            fill="black",
            font=ImageFont.load_default(size=42),
        )
        png = BytesIO()
        image.save(png, format="PNG")
        started = time.perf_counter()
        try:
            async with asyncio.timeout(cfg.ocr.tesseract_timeout_seconds):
                result = await submit_tiles(
                    requests=[OCRRequest("health-check", png.getvalue())], settings=cfg
                )
            if "7319" not in result.markdown_chunks[0]:
                raise TesseractError("Tesseract could not read the test digits")
        except (TesseractError, CapacityConfigurationError, TimeoutError) as exc:
            return OCRBackendHealth(
                backend=probe.backend,
                healthy=False,
                reason_code="tesseract-inference-failed",
                detail=str(exc) or "Tesseract health check timed out",
                local_service=local_service,
            )
        return OCRBackendHealth(
            backend=probe.backend,
            healthy=True,
            latency_ms=int((time.perf_counter() - started) * 1000),
            local_service={**(result.local_service or {}), "model_inference_verified": True},
        )
    if probe.backend.backend_id == "focr":
        from io import BytesIO

        from PIL import Image, ImageDraw

        from app.focr import FocrError, run_focr_batch

        local_service = dict(probe.local_service or {})
        if not local_service.get("binary_ready"):
            return OCRBackendHealth(
                backend=probe.backend,
                healthy=False,
                reason_code="focr-binary-unavailable",
                detail=str(local_service.get("error")),
                local_service=local_service,
            )
        image = Image.new("RGB", (192, 64), "white")
        ImageDraw.Draw(image).text((10, 15), "OCR health check", fill="black")
        png = BytesIO()
        image.save(png, format="PNG")
        started = time.perf_counter()
        try:
            async with (
                asyncio.timeout(cfg.ocr.focr_timeout_seconds),
                _focr_slot(cfg) as inherited_fds,
            ):
                result = await run_focr_batch(
                    requests=[OCRRequest("health-check", png.getvalue())],
                    executable=probe.endpoint,
                    model=probe.model,
                    timeout_seconds=cfg.ocr.focr_timeout_seconds,
                    inherited_fds=inherited_fds,
                )
        except (FocrError, CapacityConfigurationError, TimeoutError) as exc:
            return OCRBackendHealth(
                backend=probe.backend,
                healthy=False,
                reason_code="focr-inference-failed",
                detail=str(exc) or "focr health check exceeded its admission/inference deadline",
                local_service=local_service,
            )
        return OCRBackendHealth(
            backend=probe.backend,
            healthy=True,
            latency_ms=int((time.perf_counter() - started) * 1000),
            local_service={**result.diagnostics, "model_inference_verified": True},
        )
    native_remote = probe.backend.backend_mode in NATIVE_REMOTE_MODES
    # The HTTP probe is the source of truth: a reachable endpoint (status < 500) wins
    # even when the local vLLM autostart failed. Only when both the probe failed AND
    # local service is unhealthy do we surface local-service-unhealthy so operators see
    # the actionable cause instead of a generic network-error.
    request_timeout = _resolve_request_timeout(backend=probe.backend)
    owns_client = client is None
    http_client = client or (
        remote_client(settings=cfg.ocr)
        if native_remote
        else httpx.AsyncClient(timeout=request_timeout, http2=True)
    )
    headers: dict[str, str] = {}
    if not native_remote and cfg.ocr.api_key and not cfg.ocr.local_url:
        headers["Authorization"] = f"Bearer {cfg.ocr.api_key}"

    status_code: int | None = None
    latency_ms: int | None = None
    reason_code: str | None = None
    detail: str | None = None
    healthy = False
    probe_url = (
        remote_health_url(settings=cfg.ocr, backend_mode=probe.backend.backend_mode)
        if native_remote
        else _health_probe_url(probe.endpoint, backend_mode=probe.backend.backend_mode)
    )
    try:
        if native_remote:
            headers = remote_headers(settings=cfg.ocr, backend_mode=probe.backend.backend_mode)
        started = time.perf_counter()
        if native_remote:
            # Do not inherit another provider's auth/cookies from an injected
            # client, follow redirects, or download an unneeded models body.
            request = httpx.Request("GET", probe_url, headers=headers)
            async with asyncio.timeout(cfg.ocr.remote.timeout_s):
                response = await http_client.send(
                    request, auth=None, follow_redirects=False, stream=True
                )
                await response.aclose()
        else:
            response = await http_client.get(probe_url, headers=headers)
        latency_ms = int((time.perf_counter() - started) * 1000)
        status_code = response.status_code
        # Treat auth/not-found/method-not-allowed as reachable in infra.
        healthy = 200 <= status_code < 300 if native_remote else status_code < 500
        if not healthy:
            reason_code = f"http-{status_code}"
            detail = f"Backend health probe to {probe_url} returned {status_code}."
    except Exception as exc:  # pragma: no cover - network dependent
        reason_code = "network-error"
        detail = type(exc).__name__ if native_remote else str(exc)
    finally:
        if owns_client:
            await http_client.aclose()
    # When the probe failed with a network error AND local service is unhealthy AND
    # the configured backend is local-openai, prefer the actionable local reason over
    # network-error so operators see the real cause (vLLM not running).
    local_service = probe.local_service or {}
    if (
        not healthy
        and reason_code == "network-error"
        and probe.backend.backend_id.endswith("-local-openai")
        and not bool(local_service.get("healthy"))
    ):
        local_status_value = local_service.get("status_code")
        local_status_code = local_status_value if isinstance(local_status_value, int) else None
        local_reason = str(local_service.get("reason") or "local-service-unhealthy")
        return OCRBackendHealth(
            backend=probe.backend,
            healthy=False,
            status_code=local_status_code,
            reason_code="local-service-unhealthy",
            detail=local_reason,
            local_service=probe.local_service,
        )
    return OCRBackendHealth(
        backend=probe.backend,
        healthy=healthy,
        status_code=status_code,
        latency_ms=latency_ms,
        reason_code=reason_code,
        detail=detail,
        local_service=probe.local_service,
    )


async def submit_tiles(
    *,
    requests: Sequence[OCRRequest],
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    on_progress: Callable[..., None] | None = None,
    on_preview: Callable[[str, dict[str, Any]], None] | None = None,
    checkpoint_store: OCRCheckpointStore | None = None,
    early: EarlyReader | None = None,
) -> SubmitTilesResult:
    """Submit tiles to the selected OCR/vision API and return Markdown + telemetry.

    Progress is a monotonic high-water mark across backend attempts. The optional
    third callback argument reports the current backend's actual ``attempt_done``
    count, so retrying earlier tiles does not masquerade as new work. Completion
    is reported only after the winning backend returns the complete output.

    ``on_preview`` receives provisional ``markdown-reset`` and ``markdown-chunk``
    events on the event loop. Each attempt resets earlier output; chunks identify
    the source request and its ordered index, independent of completion order.
    Only the first 64 requests are previewed, with at most 8 KiB of UTF-8 per tile.
    The full returned chunks remain unchanged for canonical stitching. A failed
    or cancelled final attempt leaves its last preview explicitly provisional.

    An optional job-scoped checkpoint store retains full validated tile
    results before progress is published. A complete saved attempt takes
    precedence over new provider work, even when it came from a fallback.
    Otherwise recovery requests only missing tiles from the same backend
    and request identity. Local ``focr`` saves fully decoded rows from a
    validated batch, binding recovery to the installed binary and model files.

    ``early`` holds what Tesseract read during the capture. The caller closes it.
    """

    cfg = settings or get_settings()
    capabilities_snapshot = get_host_capabilities()
    backend = resolve_ocr_backend(cfg, capabilities=capabilities_snapshot)
    if not requests:
        empty_quota = OCRQuotaStatus(
            limit=None, used=None, threshold_ratio=_QUOTA_WARNING_RATIO, warning_triggered=False
        )
        return SubmitTilesResult(
            markdown_chunks=[],
            batches=[],
            quota=empty_quota,
            backend=backend,
            host_capabilities=capabilities_snapshot.to_dict(),
            local_service=None,
            served_model=(
                None
                if cfg.ocr.local_engine or backend.backend_mode in NATIVE_REMOTE_MODES
                else cfg.ocr.model
            ),
            prompt_template=(
                None
                if cfg.ocr.local_engine
                else PROMPT_TEMPLATE_GENERIC_OCR
                if backend.backend_mode in NATIVE_REMOTE_MODES
                else resolve_prompt_template(cfg.ocr.model)
            ),
        )

    failover_events: list[OCRFailoverEvent] = []
    chain = list(backend.fallback_chain)
    if not chain:
        chain = [backend.backend_id]
    last_error: Exception | None = None
    previous_backend_id: str | None = None
    reported_done = 0
    backend_attempt = 0

    def notify_progress(done: int, metadata: dict[str, Any]) -> None:
        if not callable(on_progress):
            return
        metadata.update(done=done, total=len(requests))
        try:
            on_progress(done, len(requests), metadata)
        except TypeError:
            try:
                on_progress(done, len(requests))
            except Exception:
                pass
        except Exception:
            pass

    def notify_preview(event: str, payload: dict[str, Any]) -> None:
        if on_preview is None:
            return
        try:
            on_preview(event, payload)
        except (Exception, asyncio.CancelledError) as exc:
            # Publication failure is not evidence that a provider failed. Do not
            # bill another backend or turn a cancelled observer into a partial win.
            raise OCRPreviewError("Provisional Markdown publication failed") from exc

    def reset_preview(candidate_id: str, attempt: int) -> None:
        if on_preview is not None:
            notify_preview(
                "markdown-reset",
                {
                    "backend_id": candidate_id,
                    "backend_attempt": attempt,
                    "total": len(requests),
                    "max_tiles": OCR_PREVIEW_TILE_LIMIT,
                    "max_tile_bytes": OCR_PREVIEW_TILE_BYTES,
                },
            )

    def preview_chunk(
        index: int,
        source: OCRRequest,
        markdown: str,
        *,
        candidate_id: str,
        attempt: int,
    ) -> None:
        if on_preview is None or index >= OCR_PREVIEW_TILE_LIMIT:
            return
        # Bound the temporary encoding as well as the event. Cropping the bytes
        # can split a multibyte character; decoding drops only that partial tail.
        encoded = markdown[:OCR_PREVIEW_TILE_BYTES].encode("utf-8", errors="replace")
        preview = encoded[:OCR_PREVIEW_TILE_BYTES].decode("utf-8", errors="ignore")
        notify_preview(
            "markdown-chunk",
            {
                "backend_id": candidate_id,
                "backend_attempt": attempt,
                "total": len(requests),
                "request_index": index,
                "tile_id": source.tile_id,
                "markdown": preview,
                "truncated": preview != markdown,
            },
        )

    if backend.backend_id == "tesseract":
        reset_preview("tesseract", 1)
        return await _submit_tesseract(
            requests,
            settings=cfg,
            backend=backend,
            capabilities=capabilities_snapshot,
            checkpoint_store=checkpoint_store,
            on_progress=notify_progress,
            on_chunk=lambda i, request, text: preview_chunk(
                i, request, text, candidate_id="tesseract", attempt=1
            ),
            early=early,
        )

    if backend.backend_id == "focr":
        from app.focr import run_focr_batch

        if any(request.model not in (None, cfg.ocr.model) for request in requests):
            raise ValueError("A focr batch must use the configured local model")
        reset_preview("focr", 1)
        if checkpoint_store is not None:
            return await _submit_focr_checkpoints(
                requests,
                settings=cfg,
                backend=backend,
                capabilities=capabilities_snapshot,
                checkpoint_store=checkpoint_store,
                on_progress=notify_progress,
                on_chunk=lambda i, request, text: preview_chunk(
                    i, request, text, candidate_id="focr", attempt=1
                ),
            )
        started = time.perf_counter()
        async with _focr_slot(cfg) as inherited_fds:
            batch = await run_focr_batch(
                requests=requests,
                executable=cfg.ocr.focr_executable,
                model=cfg.ocr.model,
                timeout_seconds=cfg.ocr.focr_timeout_seconds * len(requests),
                inherited_fds=inherited_fds,
            )
        telemetry = OCRBatchTelemetry(
            tile_ids=tuple(request.tile_id for request in requests),
            latency_ms=int((time.perf_counter() - started) * 1000),
            status_code=0,  # Process exit status for the local CLI protocol.
            request_id=None,
            payload_bytes=sum(len(request.tile_bytes) for request in requests),
            attempts=1,
            requested_model=cfg.ocr.model,
        )
        if on_preview is not None:
            # The local CLI returns a complete batch; publish only once those
            # actual outputs are available, without inventing per-tile timing.
            for index, markdown in enumerate(batch.markdown_chunks[:OCR_PREVIEW_TILE_LIMIT]):
                preview_chunk(index, requests[index], markdown, candidate_id="focr", attempt=1)
        notify_progress(len(requests), {"tile_ids": list(telemetry.tile_ids), "backend_id": "focr"})
        return SubmitTilesResult(
            markdown_chunks=batch.markdown_chunks,
            batches=[telemetry],
            quota=OCRQuotaStatus(None, None, _QUOTA_WARNING_RATIO, False),
            backend=backend,
            host_capabilities=capabilities_snapshot.to_dict(),
            local_service=batch.diagnostics,
        )

    candidates = [
        _runtime_for_backend_candidate(
            selected=backend,
            candidate_id=candidate_id,
            capabilities=capabilities_snapshot,
        )
        for candidate_id in chain
    ]
    # A worker can die after committing the last fallback response, before
    # stitching or publishing the manifest. Never run the primary again just
    # to rediscover that a complete, verified attempt is already available.
    resume_index = 0
    initial_checkpoints = None
    if checkpoint_store is not None:
        for idx, candidate in enumerate(candidates):
            saved = await _load_checkpoints(
                checkpoint_store,
                requests,
                settings=cfg,
                backend=candidate,
                complete_only=idx > 0,
            )
            if saved is None:
                continue
            initial_checkpoints = saved
            if all(batch is not None for _, batch in saved):
                resume_index = idx
                break

    for idx, candidate in enumerate(candidates):
        next_backend_id = chain[idx + 1] if idx + 1 < len(chain) else None
        if idx < resume_index:
            failover_events.append(
                OCRFailoverEvent(
                    event="backend_skipped",
                    backend_id=candidate.backend_id,
                    backend_mode=candidate.backend_mode,
                    hardware_path=candidate.hardware_path,
                    reason_code=REASON_FAILOVER_COMPLETE_CHECKPOINT,
                    from_backend_id=previous_backend_id,
                    next_backend_id=next_backend_id,
                )
            )
            previous_backend_id = candidate.backend_id
            continue
        checkpoints = initial_checkpoints
        if idx > resume_index and checkpoint_store is not None:
            checkpoints = await _load_checkpoints(
                checkpoint_store,
                requests,
                settings=cfg,
                backend=candidate,
            )
        fully_reused = checkpoints is not None and all(
            batch is not None for _, batch in checkpoints
        )

        if not fully_reused and _circuit_breaker.is_open(candidate.backend_id):
            open_remaining = _circuit_breaker.open_until(candidate.backend_id)
            detail = (
                f"circuit-open-{open_remaining:.0f}s"
                if isinstance(open_remaining, (int, float))
                else "circuit-open"
            )
            failover_events.append(
                OCRFailoverEvent(
                    event="backend_skipped",
                    backend_id=candidate.backend_id,
                    backend_mode=candidate.backend_mode,
                    hardware_path=candidate.hardware_path,
                    reason_code=REASON_FAILOVER_CIRCUIT_OPEN,
                    from_backend_id=previous_backend_id,
                    next_backend_id=next_backend_id,
                    detail=detail,
                    circuit_open=True,
                )
            )
            previous_backend_id = candidate.backend_id
            continue

        local_service: dict[str, object] | None = None
        if not fully_reused and candidate.backend_id.endswith("-local-openai"):
            status = await ensure_local_ocr_service(
                settings=cfg,
                capabilities=capabilities_snapshot,
                preferred_hardware_path=candidate.hardware_path,
            )
            local_service = status.to_dict()
            if not status.healthy:
                circuit_opened, cooldown_s = _circuit_breaker.record_failure(candidate.backend_id)
                detail_parts = [str(status.reason or status.action)]
                if circuit_opened and cooldown_s is not None:
                    detail_parts.append(f"circuit-open-{int(cooldown_s)}s")
                status_code = local_service.get("status_code")
                failover_events.append(
                    OCRFailoverEvent(
                        event="backend_failed",
                        backend_id=candidate.backend_id,
                        backend_mode=candidate.backend_mode,
                        hardware_path=candidate.hardware_path,
                        reason_code=REASON_FAILOVER_LOCAL_UNHEALTHY,
                        from_backend_id=previous_backend_id,
                        next_backend_id=next_backend_id,
                        status_code=status_code if isinstance(status_code, int) else None,
                        detail=", ".join(detail_parts),
                        circuit_open=circuit_opened,
                    )
                )
                previous_backend_id = candidate.backend_id
                last_error = RuntimeError(
                    f"Local OCR service unavailable ({status.reason or status.action})"
                )
                continue

        backend_attempt += 1
        reset_preview(candidate.backend_id, backend_attempt)
        completion_metadata: dict[str, Any] = {
            "backend_id": candidate.backend_id,
            "backend_attempt": backend_attempt,
            "attempt_done": len(requests),
            "retrying": False,
        }

        def report_attempt_progress(
            done: int, total: int, metadata: dict[str, Any] | None = None
        ) -> None:
            nonlocal reported_done, completion_metadata
            details = dict(metadata or {})
            details.update(
                backend_id=candidate.backend_id,
                backend_attempt=backend_attempt,
                attempt_done=done,
                retrying=done < reported_done,
            )
            if done == total:
                # The submission can still fail while validating/assembling its
                # result. Never expose 100% for an attempt that is discarded.
                completion_metadata = details
                return
            reported_done = max(reported_done, done)
            notify_progress(reported_done, details)

        def report_attempt_chunk(
            index: int,
            source: OCRRequest,
            markdown: str,
            *,
            candidate_id: str = candidate.backend_id,
            attempt: int = backend_attempt,
        ) -> None:
            preview_chunk(index, source, markdown, candidate_id=candidate_id, attempt=attempt)

        try:
            result = await _submit_tiles_single_backend(
                requests=requests,
                settings=cfg,
                capabilities=capabilities_snapshot,
                backend=candidate,
                local_service=local_service,
                client=client,
                on_progress=report_attempt_progress if callable(on_progress) else None,
                on_chunk=report_attempt_chunk if on_preview is not None else None,
                checkpoint_store=checkpoint_store,
                checkpoints=checkpoints,
            )
        except (OCRPreviewError, OCRCheckpointError, CapacityConfigurationError):
            raise
        except Exception as exc:
            circuit_opened, cooldown_s = _circuit_breaker.record_failure(candidate.backend_id)
            status_code = _status_code_from_exception(exc)
            detail_parts = [f"{exc.__class__.__name__}: {exc}"]
            if circuit_opened and cooldown_s is not None:
                detail_parts.append(f"circuit-open-{int(cooldown_s)}s")
            failover_events.append(
                OCRFailoverEvent(
                    event="backend_failed",
                    backend_id=candidate.backend_id,
                    backend_mode=candidate.backend_mode,
                    hardware_path=candidate.hardware_path,
                    reason_code=REASON_FAILOVER_SUBMISSION_FAILED,
                    from_backend_id=previous_backend_id,
                    next_backend_id=next_backend_id,
                    status_code=status_code,
                    detail=", ".join(detail_parts),
                    circuit_open=circuit_opened,
                )
            )
            previous_backend_id = candidate.backend_id
            last_error = exc
            continue

        if result.reused_tiles < len(requests):
            _circuit_breaker.record_success(candidate.backend_id)
        if idx > 0:
            failover_events.append(
                OCRFailoverEvent(
                    event="backend_selected",
                    backend_id=candidate.backend_id,
                    backend_mode=candidate.backend_mode,
                    hardware_path=candidate.hardware_path,
                    reason_code=REASON_FAILOVER_PROMOTED,
                    from_backend_id=previous_backend_id,
                )
            )
        result.failover_events = failover_events
        notify_progress(len(requests), completion_metadata)
        return result

    if last_error is None:
        last_error = RuntimeError("No OCR backend candidates available")
    if isinstance(last_error, (RemoteOCRError, OCRResponseError)):
        # Validation errors expose a sanitized, actionable explanation. Preserve
        # it after all candidates failed and sibling requests have drained.
        raise last_error
    raise RuntimeError(
        "OCR failover exhausted all backend candidates: " + ", ".join(chain)
    ) from last_error


async def _submit_focr_checkpoints(
    requests: Sequence[OCRRequest],
    *,
    settings: Settings,
    backend: OCRBackendRuntime,
    capabilities: HardwareCapabilitySnapshot,
    checkpoint_store: OCRCheckpointStore,
    on_progress: Callable[[int, dict[str, Any]], None],
    on_chunk: Callable[[int, OCRRequest, str], None],
) -> SubmitTilesResult:
    """Persist complete local rows, even when another image fails in the same process."""
    from app.focr import (
        FOCR_VERSION,
        FocrError,
        FocrPartialError,
        probe_focr_identity,
        run_focr_batch,
    )

    ocr = settings.ocr
    chunks = [""] * len(requests)
    telemetry: list[OCRBatchTelemetry] = []
    row_diagnostics: list[dict[str, Any] | None] = [None] * len(requests)
    async with _focr_slot(settings) as inherited_fds:
        installation = await probe_focr_identity(
            executable=ocr.focr_executable,
            model=ocr.model,
            input_bytes=requests[0].tile_bytes,
            timeout_seconds=ocr.focr_timeout_seconds,
            inherited_fds=inherited_fds,
        )
        checkpoints = await _load_checkpoints(
            checkpoint_store,
            requests,
            settings=settings,
            backend=backend,
            local_fingerprint=installation.fingerprint,
        )
        assert checkpoints is not None
        reused = sum(batch is not None for _, batch in checkpoints)
        diagnostics: dict[str, Any] = {}

        def accept(index: int, batch: _BatchResult) -> None:
            chunks[index] = batch.markdown[0]
            row_diagnostics[index] = batch.local_diagnostics
            telemetry.append(batch.telemetry)
            on_chunk(index, requests[index], chunks[index])
            on_progress(
                len(telemetry),
                {
                    "tile_ids": list(batch.tile_ids),
                    "backend_id": "focr",
                    "backend_attempt": 1,
                    "attempt_done": len(telemetry),
                    "retrying": False,
                    "reused": batch.telemetry.reused,
                    "reused_tiles": reused,
                },
            )

        for index, (_, saved) in enumerate(checkpoints):
            if saved is not None:
                accept(index, saved)
        pending = [index for index, (_, saved) in enumerate(checkpoints) if saved is None]
        if pending:
            partial_error = None
            try:
                result = await run_focr_batch(
                    requests=[requests[index] for index in pending],
                    executable=installation.executable,
                    model=installation.model,
                    timeout_seconds=ocr.focr_timeout_seconds * len(pending),
                    inherited_fds=inherited_fds,
                    identity=installation,
                )
                successes = dict(enumerate(result.markdown_chunks))
                diagnostics = result.diagnostics
            except FocrPartialError as exc:
                successes = exc.successes
                diagnostics = exc.diagnostics
                partial_error = exc
            # The entire report has already passed identity validation. Save all
            # its complete rows before callbacks, which can fail independently.
            saved_rows = []
            native_tiles = diagnostics.get("tiles", [])
            if not isinstance(native_tiles, list):
                raise FocrError("Invalid focr batch diagnostics")
            diagnostic_tiles = {tile["tile_id"]: tile for tile in native_tiles}
            for pending_index, markdown in sorted(successes.items()):
                index = pending[pending_index]
                request = requests[index]
                batch = _BatchResult(
                    tile_ids=(request.tile_id,),
                    markdown=[markdown],
                    prompt_template="focr-batch",
                    local_diagnostics={
                        "decode_mode": diagnostics.get("decode_mode"),
                        "tile": diagnostic_tiles.get(request.tile_id, {"tile_id": request.tile_id}),
                    },
                    telemetry=OCRBatchTelemetry(
                        tile_ids=(request.tile_id,),
                        latency_ms=0,
                        status_code=0,
                        request_id=None,
                        payload_bytes=len(request.tile_bytes),
                        attempts=1,
                        requested_model=ocr.model,
                    ),
                )
                # Zero timing means unmeasured per-image latency; never divide
                # the process duration into invented individual timings.
                await _save_checkpoint(checkpoint_store, checkpoints[index][0], batch)
                saved_rows.append((index, batch))
            for index, batch in saved_rows:
                accept(index, batch)
            if partial_error is not None:
                raise partial_error
        installation.verify()
    return SubmitTilesResult(
        markdown_chunks=chunks,
        batches=telemetry,
        quota=OCRQuotaStatus(None, None, _QUOTA_WARNING_RATIO, False),
        backend=backend,
        host_capabilities=capabilities.to_dict(),
        reused_tiles=reused,
        local_service={
            **diagnostics,
            "cli_version": FOCR_VERSION,
            "schema_version": 1,
            "requested_model": ocr.model,
            "resolved_model_id": installation.model_id,
            "recognizer_sha256": installation.fingerprint,
            "tile_count": len(requests),
            "reused_tiles": reused,
            "decode_mode": next(
                (row["decode_mode"] for row in row_diagnostics if row is not None), None
            ),
            "tiles": [row["tile"] for row in row_diagnostics if row is not None],
        },
    )


class EarlyReader:
    """Reads screenshots with Tesseract while the browser still takes the next ones.

    A reading counts only if the same picture is submitted later and the engine is still the
    same. All captures of a server share half of the cores for this. Chrome needs the others.
    """

    _shared: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()

    def __init__(self, settings: Settings) -> None:
        self._ocr = settings.ocr
        self._capacity = SharedResourceCapacity(
            settings.storage.db_path, settings.ocr.global_max_concurrency, resource="ocr"
        )
        self._turns = self._shared.setdefault(
            asyncio.get_running_loop(),
            asyncio.Semaphore(min(settings.ocr.max_concurrency, available_cores() // 2)),
        )
        self._readings: dict[str, asyncio.Task[tuple[TesseractResult, int]]] = {}
        self._begun: set[str] = set()
        self._probing = asyncio.Lock()
        self._recognizer = ""
        self._page: tuple[str, str | None] = "", None

    @staticmethod
    def helps(settings: Settings) -> bool:
        return settings.ocr.backend == "tesseract" and available_cores() >= 4

    def offer(
        self,
        pictures: Sequence[bytes],
        elements: Sequence[Mapping[str, object]] = (),
        declared: str | None = None,
    ) -> None:
        """Read these as soon as it is their turn.

        What the first screenshot shows of the page decides in which languages. If all of the page
        then needs others, nothing read here counts.
        """
        if not self._recognizer and not self._page[0]:
            self._page = "\n".join(str(item.get("text") or "") for item in elements), declared
        for png in pictures:
            digest = hashlib.sha256(png).hexdigest()
            if digest not in self._readings:
                self._readings[digest] = asyncio.create_task(self._read(digest, png))

    async def _read(self, digest: str, png: bytes) -> tuple[TesseractResult, int]:
        from app.tesseract import language_for_page, probe_identity, recognize_tile, scripts_of

        async with self._turns, async_capacity_slot(self._capacity) as slot:
            self._begun.add(digest)
            async with self._probing:
                ocr = self._ocr
                if not self._recognizer:
                    language, _ = await language_for_page(
                        scripts_of(*self._page),
                        configured=ocr.tesseract_language,
                        executable=ocr.tesseract_executable,
                        timeout_seconds=min(ocr.tesseract_timeout_seconds, 5),
                        inherited_fds=slot.inherited_fds,
                    )
                    _, self._recognizer = await probe_identity(
                        executable=ocr.tesseract_executable,
                        language=language,
                        timeout_seconds=min(ocr.tesseract_timeout_seconds, 5),
                        inherited_fds=slot.inherited_fds,
                    )
                    ocr = self._ocr = replace(ocr, tesseract_language=language)
            started = time.perf_counter()
            result = await recognize_tile(
                png,
                executable=ocr.tesseract_executable,
                language=ocr.tesseract_language,
                timeout_seconds=ocr.tesseract_timeout_seconds,
                inherited_fds=slot.inherited_fds,
                include_layout=True,
            )
            return result, int((time.perf_counter() - started) * 1000)

    def capture_over(self, pictures: Sequence[bytes]) -> None:
        """Give up what isn't needed, and what hasn't begun: from here on all cores are free for it."""
        wanted = {hashlib.sha256(png).hexdigest() for png in pictures}
        for digest, reading in self._readings.items():
            if digest not in self._begun or digest not in wanted:
                reading.cancel()

    async def take(self, png: bytes, recognizer: str) -> tuple[TesseractResult, int] | None:
        """What was read of this picture, or None if it has to be read now."""
        from app.tesseract import TesseractError

        reading = self._readings.get(hashlib.sha256(png).hexdigest())
        if reading is None or reading.cancelled() or reading.cancelling():
            return None
        try:
            found = await reading
        except (TesseractError, CapacityConfigurationError):
            return None  # The second try reports what is wrong.
        return found if self._recognizer == recognizer else None

    async def aclose(self) -> None:
        for reading in self._readings.values():
            reading.cancel()
        await asyncio.gather(*self._readings.values(), return_exceptions=True)
        await self._capacity.aclose()


async def _submit_tesseract(
    requests: Sequence[OCRRequest],
    *,
    settings: Settings,
    backend: OCRBackendRuntime,
    capabilities: HardwareCapabilitySnapshot,
    checkpoint_store: OCRCheckpointStore | None,
    on_progress: Callable[[int, dict[str, Any]], None],
    on_chunk: Callable[[int, OCRRequest, str], None],
    early: EarlyReader | None = None,
) -> SubmitTilesResult:
    """Run a bounded pool of local processes. Never enter the network failover chain."""
    from app.tesseract import probe_identity, recognize_tile

    ocr = settings.ocr
    if any(request.model not in (None, ocr.model) for request in requests):
        raise ValueError("Tesseract requires the configured local language")
    capacity = SharedResourceCapacity(
        settings.storage.db_path, ocr.global_max_concurrency, resource="ocr"
    )
    chunks = [""] * len(requests)
    layouts: list[dict[str, Any] | None] = [None] * len(requests)
    telemetry: list[OCRBatchTelemetry] = []
    if early is not None:
        early.capture_over([request.tile_bytes for request in requests])
    try:
        async with async_capacity_slot(capacity) as lease:
            version, digest = await probe_identity(
                executable=ocr.tesseract_executable,
                language=ocr.tesseract_language,
                timeout_seconds=min(ocr.tesseract_timeout_seconds, 5),
                inherited_fds=lease.inherited_fds,
            )
        checkpoints = None
        if checkpoint_store is not None:
            checkpoints = await _load_checkpoints(
                checkpoint_store,
                requests,
                settings=settings,
                backend=backend,
                local_fingerprint=digest,
            )
        reused = sum(batch is not None for _, batch in checkpoints) if checkpoints else 0

        def accept(index: int, batch: _BatchResult) -> None:
            chunks[index] = batch.markdown[0]
            layouts[index] = batch.ocr_layout
            telemetry.append(batch.telemetry)
            on_chunk(index, requests[index], chunks[index])
            on_progress(
                len(telemetry),
                {
                    "tile_ids": list(batch.tile_ids),
                    "backend_id": backend.backend_id,
                    "backend_attempt": 1,
                    "attempt_done": len(telemetry),
                    "retrying": False,
                    "reused": batch.telemetry.reused,
                    "reused_tiles": reused,
                },
            )

        if checkpoints:
            for index, (_, restored) in enumerate(checkpoints):
                if restored is not None:
                    accept(index, restored)
        pending = (
            (index, request)
            for index, request in enumerate(requests)
            if checkpoints is None or checkpoints[index][1] is None
        )

        async def worker() -> None:
            for index, request in pending:
                # Without a slot: the reading it waits for has one.
                found = await early.take(request.tile_bytes, digest) if early is not None else None
                async with async_capacity_slot(capacity) as slot:
                    if found is None:
                        started = time.perf_counter()
                        recognized = await recognize_tile(
                            request.tile_bytes,
                            executable=ocr.tesseract_executable,
                            language=ocr.tesseract_language,
                            timeout_seconds=ocr.tesseract_timeout_seconds,
                            inherited_fds=slot.inherited_fds,
                            include_layout=True,
                        )
                        latency_ms = int((time.perf_counter() - started) * 1000)
                    else:
                        recognized, latency_ms = found
                    tile_ids = (request.tile_id,)
                    batch = _BatchResult(
                        tile_ids=tile_ids,
                        markdown=[recognized.markdown],
                        served_model=ocr.model,
                        prompt_template="tesseract-tsv",
                        ocr_layout=recognized.layout,
                        telemetry=OCRBatchTelemetry(
                            tile_ids=tile_ids,
                            latency_ms=latency_ms,
                            status_code=0,
                            request_id=None,
                            payload_bytes=len(request.tile_bytes),
                            attempts=1,
                            requested_model=ocr.model,
                            served_model=ocr.model,
                        ),
                    )
                    if checkpoint_store is not None and checkpoints is not None:
                        await _save_checkpoint(checkpoint_store, checkpoints[index][0], batch)
                accept(index, batch)

        try:
            async with asyncio.TaskGroup() as group:
                # Each process keeps one core busy. More of them only wait for each other.
                for _ in range(min(available_cores(), ocr.max_concurrency, len(requests) - reused)):
                    group.create_task(worker())
        except ExceptionGroup as errors:
            raise errors.exceptions[0]
    finally:
        await capacity.aclose()

    return SubmitTilesResult(
        markdown_chunks=chunks,
        batches=telemetry,
        quota=OCRQuotaStatus(None, None, _QUOTA_WARNING_RATIO, False),
        backend=backend,
        host_capabilities=capabilities.to_dict(),
        local_service={
            "cli_version": version,
            "recognizer_sha256": digest,
            "language": ocr.tesseract_language,
            "model_inference_verified": bool(telemetry),
        },
        served_model=ocr.model,
        prompt_template="tesseract-tsv",
        reused_tiles=reused,
        ocr_layouts=layouts,
    )


async def _submit_tiles_single_backend(
    *,
    requests: Sequence[OCRRequest],
    settings: Settings,
    capabilities: HardwareCapabilitySnapshot,
    backend: OCRBackendRuntime,
    local_service: dict[str, object] | None,
    client: httpx.AsyncClient | None,
    on_progress: Callable[..., None] | None = None,
    on_chunk: Callable[[int, OCRRequest, str], None] | None = None,
    checkpoint_store: OCRCheckpointStore | None = None,
    checkpoints: Sequence[tuple[_CheckpointIdentity, _BatchResult | None]] | None = None,
) -> SubmitTilesResult:
    native_remote = backend.backend_mode in NATIVE_REMOTE_MODES
    if backend.backend_mode not in {
        BACKEND_MODE_OPENAI_COMPATIBLE,
        BACKEND_MODE_MAAS,
        *NATIVE_REMOTE_MODES,
    }:
        raise NotImplementedError(
            "Configured OCR backend mode is not wired for tile submission yet: "
            f"{backend.backend_mode}"
        )

    endpoint = (
        remote_endpoint(settings=settings.ocr, backend_mode=backend.backend_mode)
        if native_remote
        else _normalize_endpoint(
            _select_server_url(settings, backend=backend), backend_mode=backend.backend_mode
        )
    )

    headers = {"Content-Type": "application/json"}
    if (
        not native_remote
        and settings.ocr.api_key
        and not backend.backend_id.endswith("-local-openai")
    ):
        headers["Authorization"] = f"Bearer {settings.ocr.api_key}"

    min_limit, max_limit, _ = _resolve_runtime_concurrency_limits(
        settings=settings,
        backend=backend,
        capabilities=capabilities,
    )
    limiter = _AdaptiveLimiter(_AutotuneController(min_limit=min_limit, max_limit=max_limit))
    capacity = SharedResourceCapacity(
        settings.storage.db_path, settings.ocr.global_max_concurrency, resource="ocr"
    )
    telemetry: list[OCRBatchTelemetry] = []
    markdown_chunks = [""] * len(requests)
    observed_served_models: list[str] = []
    observed_prompt_templates: list[str] = []
    reused_tiles = (
        sum(batch is not None for _, batch in checkpoints) if checkpoints is not None else 0
    )
    pending = (
        (index, request)
        for index, request in enumerate(requests)
        if checkpoints is None or checkpoints[index][1] is None
    )

    def accept_batch(index: int, request: OCRRequest, batch: _BatchResult) -> None:
        (markdown_chunks[index],) = batch.markdown
        if on_chunk is not None:
            on_chunk(index, request, markdown_chunks[index])
        telemetry.append(batch.telemetry)
        if batch.served_model:
            observed_served_models.append(batch.served_model)
        if batch.prompt_template:
            observed_prompt_templates.append(batch.prompt_template)
        if on_progress is not None:
            on_progress(
                len(telemetry),
                len(requests),
                {
                    "tile_ids": list(batch.tile_ids),
                    "request_id": batch.telemetry.request_id,
                    "reused": batch.telemetry.reused,
                    "reused_tiles": reused_tiles,
                },
            )

    async def submit_worker(http_client: httpx.AsyncClient) -> None:
        # Every protocol produces one tile per response. Only encode after a
        # slot opens, including while the adaptive limiter is shrinking.
        for index, request in pending:
            async with limiter.slot():
                if native_remote:
                    response = await submit_remote_tile(
                        tile_bytes=request.tile_bytes,
                        model=request.model or settings.ocr.model,
                        settings=settings.ocr,
                        backend_mode=backend.backend_mode,
                        client=http_client,
                        capacity=capacity,
                    )
                    tile_ids = (request.tile_id,)
                    batch = _BatchResult(
                        tile_ids=tile_ids,
                        markdown=[response.markdown],
                        telemetry=OCRBatchTelemetry(
                            tile_ids=tile_ids,
                            latency_ms=response.latency_ms,
                            status_code=response.status_code,
                            request_id=response.request_id,
                            payload_bytes=response.payload_bytes,
                            attempts=response.attempts,
                            requested_model=response.requested_model,
                            served_model=response.served_model,
                            usage=response.usage,
                        ),
                        served_model=response.served_model,
                        prompt_template=PROMPT_TEMPLATE_GENERIC_OCR,
                    )
                else:
                    batch = await _submit_batch(
                        [_encode_request(request, settings)],
                        endpoint=endpoint,
                        headers=headers,
                        http_client=http_client,
                        use_fp8=settings.ocr.use_fp8,
                        backend_mode=backend.backend_mode,
                        backend_id=backend.backend_id,
                        capacity=capacity,
                    )
                if checkpoint_store is not None and checkpoints is not None:
                    # Admit the durable write before another await can deliver
                    # a sibling's cancellation and discard this verified result.
                    await _save_checkpoint(checkpoint_store, checkpoints[index][0], batch)
                await limiter.record(batch.telemetry)
            accept_batch(index, request, batch)

    try:
        if checkpoints is not None:
            for index, (_, batch) in enumerate(checkpoints):
                if batch is not None:
                    accept_batch(index, requests[index], batch)
        if reused_tiles < len(requests):
            client_context = (
                nullcontext(client)
                if client is not None
                else remote_client(settings=settings.ocr)
                if native_remote
                else httpx.AsyncClient(
                    timeout=_resolve_request_timeout(backend=backend), http2=True
                )
            )
            async with client_context as http_client:
                try:
                    async with asyncio.TaskGroup() as group:
                        for _ in range(min(len(requests) - reused_tiles, max_limit)):
                            group.create_task(submit_worker(http_client))
                except ExceptionGroup as errors:
                    # Persistence and local admission failures are never
                    # provider failures, even when a sibling also fails.
                    for error in errors.exceptions:
                        if isinstance(
                            error, (OCRPreviewError, OCRCheckpointError, CapacityConfigurationError)
                        ):
                            raise error
                    # Every sibling and admitted write has drained before
                    # choosing whether another backend should be attempted.
                    raise errors.exceptions[0]
    finally:
        await capacity.aclose()

    fresh_batches = [batch for batch in telemetry if not batch.reused]
    quota_status = _quota_tracker.record(
        len(fresh_batches), limit=settings.ocr.daily_quota_tiles, ratio=_QUOTA_WARNING_RATIO
    )
    reevaluate_policy, reevaluation_reason_code, policy_state = (
        _evaluate_runtime_policy_reevaluation(
            backend=backend,
            batches=fresh_batches,
        )
        if fresh_batches
        else (False, None, None)
    )
    autotune_snapshot = limiter.snapshot()
    autotune_snapshot.reevaluate_policy = reevaluate_policy
    autotune_snapshot.reevaluation_reason_code = reevaluation_reason_code
    if policy_state is not None:
        autotune_snapshot.policy_suppression_count = policy_state.suppression_count
        autotune_snapshot.policy_cooldown_suppression_count = (
            policy_state.cooldown_suppression_count
        )
        autotune_snapshot.policy_flap_suppression_count = policy_state.flap_suppression_count
        autotune_snapshot.policy_switch_count_window = len(policy_state.switch_timestamps)
    default_model = requests[0].model or settings.ocr.model
    served_model = (
        observed_served_models[0]
        if observed_served_models
        else None
        if native_remote
        else default_model
    )
    prompt_template = (
        observed_prompt_templates[0]
        if observed_prompt_templates
        else resolve_prompt_template(default_model)
    )
    return SubmitTilesResult(
        markdown_chunks=markdown_chunks,
        batches=telemetry,
        quota=quota_status,
        backend=backend,
        host_capabilities=capabilities.to_dict(),
        local_service=local_service,
        autotune=autotune_snapshot,
        reevaluate_policy=reevaluate_policy,
        reevaluation_reason_code=reevaluation_reason_code,
        served_model=served_model,
        prompt_template=prompt_template,
        reused_tiles=reused_tiles,
    )


def reset_quota_tracker() -> None:
    """Reset quota accounting (exposed for testability)."""

    _quota_tracker.reset()


def reset_circuit_breakers() -> None:
    """Reset failover circuit breaker state (exposed for testability)."""

    _circuit_breaker.reset()


def reset_policy_runtime_state() -> None:
    """Reset hysteresis/flapping runtime state (exposed for testability)."""

    _policy_runtime_state_by_backend.clear()


@dataclass(slots=True)
class _BatchResult:
    tile_ids: tuple[str, ...]
    markdown: list[str]
    telemetry: OCRBatchTelemetry
    served_model: str | None = None
    prompt_template: str | None = None
    ocr_layout: dict[str, Any] | None = None
    local_diagnostics: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _CheckpointIdentity:
    request_index: int
    tile_id: str
    tile_sha256: str
    request_fingerprint: str
    allowed_models: frozenset[tuple[str, str]]
    native_remote: bool
    local_process: bool = False
    requires_layout: bool = False


def compatible_ocr_cache_fingerprints(settings: Settings) -> tuple[str, ...]:
    """Bind a capture to every eligible HTTP route before its pixels exist.

    Use one fixed input with the same wire fingerprint as a real tile. This
    includes endpoint normalization, model aliases, rewrites and prompt text,
    without copying endpoint URLs or credentials into any public receipt.
    """
    capabilities = get_host_capabilities()
    selected = resolve_ocr_backend(settings, capabilities=capabilities)
    request = OCRRequest(tile_id="cache-identity", tile_bytes=b"")
    return tuple(
        _checkpoint_identity(
            0,
            request,
            settings=settings,
            backend=_runtime_for_backend_candidate(
                selected=selected,
                candidate_id=candidate_id,
                capabilities=capabilities,
            ),
        ).request_fingerprint
        for candidate_id in selected.fallback_chain or (selected.backend_id,)
    )


def _checkpoint_identity(
    index: int,
    request: OCRRequest,
    *,
    settings: Settings,
    backend: OCRBackendRuntime,
    local_fingerprint: str | None = None,
) -> _CheckpointIdentity:
    """Hash exact request variants, including aliases, without saving secrets."""
    tile_sha256 = hashlib.sha256(request.tile_bytes).hexdigest()
    model = request.model or settings.ocr.model
    native_remote = backend.backend_mode in NATIVE_REMOTE_MODES
    identity: dict[str, Any] = {
        "schema": "mdwb.ocr-tile.v1",
        "backend_id": backend.backend_id,
        "backend_mode": backend.backend_mode,
        "hardware_path": backend.hardware_path,
        "provider": backend.provider,
        "tile_sha256": tile_sha256,
        "requested_model": model,
        "use_fp8": settings.ocr.use_fp8,
    }
    if backend.backend_id == "tesseract":
        if not local_fingerprint:
            raise ValueError("Tesseract checkpoints require a verified installation")
        identity["request"] = {
            "recognizer_sha256": local_fingerprint,
            "language": settings.ocr.tesseract_language,
            "protocol": "tesseract-tsv-v2",
        }
        allowed_models = {(model, "tesseract-tsv")}
    elif backend.backend_id == "focr":
        if not local_fingerprint:
            raise ValueError("focr checkpoints require a verified installation")
        identity["request"] = {
            "recognizer_sha256": local_fingerprint,
            "protocol": "focr-batch-json-v1",
        }
        allowed_models = {(model, "focr-batch")}
    elif native_remote:
        identity["request"] = remote_request_identity(
            model=model,
            settings=settings.ocr,
            backend_mode=backend.backend_mode,
        )
        allowed_models = {(model, PROMPT_TEMPLATE_GENERIC_OCR)}
    else:
        endpoint = _normalize_endpoint(
            _select_server_url(settings, backend=backend),
            backend_mode=backend.backend_mode,
        )
        # Real image bytes are bound above. Build small payloads through the
        # same alias, prompt and endpoint rewrite paths used by submission.
        placeholder = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
        tile = _EncodedTile(request.tile_id, placeholder, len(placeholder), model)
        variants = []
        allowed_models = set()
        for alias in _model_alias_candidates(model, backend_id=backend.backend_id):
            payload = _build_payload(
                [tile],
                use_fp8=settings.ocr.use_fp8,
                backend_mode=backend.backend_mode,
                backend_id=backend.backend_id,
                model_override=alias,
                endpoint=endpoint,
            )
            variants.append(payload)
            allowed_models.add((payload["model"], resolve_prompt_template(alias)))
        if not variants:
            raise ValueError("OCR checkpoints require a selected model")
        identity["request"] = {"endpoint": endpoint, "transport": "httpx", "variants": variants}
    fingerprint = hashlib.sha256(
        json.dumps(
            identity,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return _CheckpointIdentity(
        index,
        request.tile_id,
        tile_sha256,
        fingerprint,
        frozenset(allowed_models),
        native_remote,
        local_process=backend.backend_id in {"tesseract", "focr"},
        requires_layout=backend.backend_id == "tesseract",
    )


def _validated_checkpoint(identity: _CheckpointIdentity, result: Any) -> _BatchResult:
    """Restore only a full, successful receipt belonging to the exact request."""
    invalid = OCRCheckpointError("Stored OCR tile checkpoint is invalid")
    expected_fields = {"markdown", "telemetry", "served_model", "prompt_template"}
    if identity.requires_layout:
        expected_fields.add("ocr_layout")
    elif identity.local_process:
        expected_fields.add("local_diagnostics")
    if (
        not isinstance(result, dict)
        or set(result) != expected_fields
        or not isinstance(result["markdown"], str)
    ):
        raise invalid
    if identity.requires_layout:
        from app.tesseract import TesseractError, validate_layout

        try:
            validate_layout(result["ocr_layout"], result["markdown"])
        except TesseractError as exc:
            raise invalid from exc
    elif identity.local_process:
        from app.focr import FocrError, validate_tile_diagnostics

        try:
            validate_tile_diagnostics(result["local_diagnostics"], identity.tile_id)
        except FocrError as exc:
            raise invalid from exc
    telemetry = result["telemetry"]
    if not isinstance(telemetry, dict) or set(telemetry) != {
        "tile_ids",
        "latency_ms",
        "status_code",
        "request_id",
        "payload_bytes",
        "attempts",
        "requested_model",
        "served_model",
        "usage",
        "reused",
    }:
        raise invalid
    if telemetry["tile_ids"] != [identity.tile_id] or telemetry["reused"] is not False:
        raise invalid
    for key in ("latency_ms", "status_code", "payload_bytes", "attempts"):
        if type(telemetry[key]) is not int or telemetry[key] < 0:
            raise invalid
    status = telemetry["status_code"]
    success = status == 0 if identity.local_process else 200 <= status < 300
    if not success or telemetry["attempts"] < 1:
        raise invalid
    if not isinstance(telemetry["requested_model"], str) or not telemetry["requested_model"]:
        raise invalid
    for value in (
        telemetry["request_id"],
        telemetry["served_model"],
        result["served_model"],
        result["prompt_template"],
    ):
        if value is not None and not isinstance(value, str):
            raise invalid
    usage = telemetry["usage"]
    if not isinstance(usage, dict) or any(
        not isinstance(key, str) or not key or type(value) is not int or value < 0
        for key, value in usage.items()
    ):
        raise invalid
    if (telemetry["requested_model"], result["prompt_template"]) not in identity.allowed_models:
        raise invalid
    expected_served = (
        telemetry["served_model"] if identity.native_remote else telemetry["requested_model"]
    )
    if identity.local_process and not identity.requires_layout:
        # focr's batch schema does not report a served model. Its attested
        # installation is in the request fingerprint, not a fabricated field.
        expected_served = None
    if identity.local_process and telemetry["served_model"] != expected_served:
        raise invalid
    if result["served_model"] != expected_served:
        raise invalid
    return _BatchResult(
        tile_ids=(identity.tile_id,),
        markdown=[result["markdown"]],
        telemetry=OCRBatchTelemetry(
            tile_ids=(identity.tile_id,),
            latency_ms=telemetry["latency_ms"],
            status_code=telemetry["status_code"],
            request_id=telemetry["request_id"],
            payload_bytes=telemetry["payload_bytes"],
            attempts=telemetry["attempts"],
            requested_model=telemetry["requested_model"],
            served_model=telemetry["served_model"],
            usage=usage,
            reused=False,
        ),
        served_model=result["served_model"],
        prompt_template=result["prompt_template"],
        ocr_layout=result.get("ocr_layout"),
        local_diagnostics=result.get("local_diagnostics"),
    )


async def _load_checkpoints(
    checkpoint_store: OCRCheckpointStore,
    requests: Sequence[OCRRequest],
    *,
    settings: Settings,
    backend: OCRBackendRuntime,
    complete_only: bool = False,
    local_fingerprint: str | None = None,
) -> list[tuple[_CheckpointIdentity, _BatchResult | None]] | None:
    restored = []
    try:
        for index, request in enumerate(requests):
            identity = _checkpoint_identity(
                index,
                request,
                settings=settings,
                backend=backend,
                local_fingerprint=local_fingerprint,
            )
            saved = await checkpoint_store.load(
                request_index=index,
                tile_id=identity.tile_id,
                tile_sha256=identity.tile_sha256,
                request_fingerprint=identity.request_fingerprint,
            )
            if saved is None and complete_only:
                # A cold fallback needs just one lookup. If failover becomes
                # necessary, load its partial results under its own identity.
                return None
            batch = _validated_checkpoint(identity, saved) if saved is not None else None
            if batch is not None:
                batch.telemetry.reused = True
            restored.append((identity, batch))
    except OCRCheckpointError:
        raise
    except Exception as exc:
        raise OCRCheckpointError("Could not restore durable OCR tile checkpoints") from exc
    return restored


async def _save_checkpoint(
    checkpoint_store: OCRCheckpointStore,
    identity: _CheckpointIdentity,
    batch: _BatchResult,
) -> None:
    try:
        result = {
            "markdown": batch.markdown[0],
            "telemetry": {**asdict(batch.telemetry), "tile_ids": list(batch.telemetry.tile_ids)},
            "served_model": batch.served_model,
            "prompt_template": batch.prompt_template,
        }
        if batch.ocr_layout is not None:
            result["ocr_layout"] = batch.ocr_layout
        if batch.local_diagnostics is not None:
            result["local_diagnostics"] = batch.local_diagnostics
        if batch.tile_ids != (identity.tile_id,) or len(batch.markdown) != 1:
            raise OCRCheckpointError("OCR tile checkpoint has an unexpected response identity")
        _validated_checkpoint(identity, result)
        await checkpoint_store.save(
            request_index=identity.request_index,
            tile_id=identity.tile_id,
            tile_sha256=identity.tile_sha256,
            request_fingerprint=identity.request_fingerprint,
            result=result,
        )
    except OCRCheckpointError:
        raise
    except Exception as exc:
        raise OCRCheckpointError("Could not publish a durable OCR tile checkpoint") from exc


async def _submit_batch(
    tiles: list[_EncodedTile],
    *,
    endpoint: str,
    headers: dict[str, str],
    http_client: httpx.AsyncClient,
    use_fp8: bool,
    backend_mode: str,
    backend_id: str,
    capacity: SharedResourceCapacity | None = None,
) -> _BatchResult:
    payload_bytes = sum(tile.size_bytes for tile in tiles) + 2048
    attempts = 0
    last_error: Exception | None = None
    status_code = 0
    request_id: str | None = None
    tile_ids = tuple(tile.tile_id for tile in tiles)
    model_aliases = _model_alias_candidates(tiles[0].model or "", backend_id=backend_id)
    model_alias_index = 0
    while attempts < _MAX_ATTEMPTS:
        attempts += 1
        model_override = model_aliases[model_alias_index] if model_aliases else None
        payload = _build_payload(
            tiles,
            use_fp8=use_fp8,
            backend_mode=backend_mode,
            backend_id=backend_id,
            model_override=model_override,
            endpoint=endpoint,
        )
        served_model = payload.get("model") if isinstance(payload, dict) else None
        prompt_template = resolve_prompt_template(model_override or tiles[0].model or served_model)
        try:
            async with (
                async_capacity_slot(capacity) if capacity is not None else nullcontext() as lease
            ):
                start = time.perf_counter()
                response = await send_with_cleanup(
                    http_client,
                    http_client.build_request("POST", endpoint, headers=headers, json=payload),
                    capacity_lease=lease,
                )
                latency_ms = int((time.perf_counter() - start) * 1000)
            status_code = response.status_code
            response.raise_for_status()
            try:
                data = response.json()
            except ValueError as exc:
                raise OCRResponseError("OCR response is not valid JSON") from exc
            markdown = _extract_markdown_batch(data, tile_ids, backend_mode=backend_mode)
            request_id = _extract_request_id(response, data)
            telemetry = OCRBatchTelemetry(
                tile_ids=tile_ids,
                latency_ms=latency_ms,
                status_code=status_code,
                request_id=request_id,
                payload_bytes=payload_bytes,
                attempts=attempts,
                requested_model=payload.get("model"),
                served_model=data.get("model") if isinstance(data.get("model"), str) else None,
            )
            return _BatchResult(
                tile_ids=tile_ids,
                markdown=markdown,
                telemetry=telemetry,
                served_model=str(served_model) if served_model is not None else None,
                prompt_template=prompt_template,
            )
        except CapacityConfigurationError:
            raise
        except OCRResponseError:
            # An identical request cannot repair refused/truncated/malformed
            # output. Let the configured failover policy choose another backend.
            raise
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if _should_try_next_model_alias(
                exc.response,
                backend_mode=backend_mode,
                backend_id=backend_id,
                current_alias_index=model_alias_index,
                model_aliases=model_aliases,
            ):
                previous_model = model_aliases[model_alias_index]
                model_alias_index += 1
                next_model = model_aliases[model_alias_index]
                attempts = max(0, attempts - 1)
                LOGGER.warning(
                    "OCR model alias fallback (mode=%s, backend=%s): %s -> %s",
                    backend_mode,
                    backend_id,
                    previous_model,
                    next_model,
                )
                continue
            if status_code not in {408, 409, 429} and status_code < 500:
                raise
            last_error = exc
            LOGGER.warning(
                "OCR request failed (mode=%s, status=%s, attempt=%s/%s)",
                backend_mode,
                status_code,
                attempts,
                _MAX_ATTEMPTS,
            )
        except Exception as exc:
            last_error = exc
            LOGGER.warning(
                "OCR request error (mode=%s) on attempt %s/%s: %s",
                backend_mode,
                attempts,
                _MAX_ATTEMPTS,
                exc,
            )
        if attempts >= _MAX_ATTEMPTS:
            break
        await _sleep(_BACKOFF_SCHEDULE[attempts - 1])
    raise RuntimeError(
        f"OCR request failed after {_MAX_ATTEMPTS} attempts (mode={backend_mode})"
    ) from last_error


def _build_payload(
    tiles: Sequence[_EncodedTile],
    *,
    use_fp8: bool,
    backend_mode: str,
    backend_id: str,
    model_override: str | None = None,
    endpoint: str | None = None,
) -> dict:
    if not tiles:
        raise ValueError("Must provide at least one tile")

    if backend_mode == BACKEND_MODE_MAAS:
        if len(tiles) != 1:
            raise ValueError("GLM MaaS requests must contain exactly one tile")
        tile = tiles[0]
        model = model_override or tile.model or GLM_MAAS_DEFAULT_MODEL
        return build_glm_maas_payload(file_ref=tile.image_b64, model=model)

    # OpenAI-compatible vision format with multiple images in content array
    # Add allenai/ prefix if not present (for DeepInfra)
    model = model_override or tiles[0].model
    if not model:
        raise ValueError("Model must be specified for OCR requests")
    prompt_template = resolve_prompt_template(model)
    if (
        backend_id.endswith("-remote-openai")
        and endpoint is not None
        and urlparse(endpoint).hostname == "api.deepinfra.com"
        and not model.startswith("allenai/")
        and "olmocr" in model.lower()
    ):
        model = f"allenai/{model.split('-FP8')[0]}"  # Remove -FP8 suffix and add prefix

    if prompt_template == PROMPT_TEMPLATE_GLM_OCR_DEFAULT or backend_id.startswith("glm"):
        if len(tiles) == 1:
            return build_glm_openai_chat_payload(
                image_b64=tiles[0].image_b64,
                model=model,
                prompt=GLM_DEFAULT_PROMPT,
            )
        prompt_text = GLM_DEFAULT_PROMPT
        max_tokens = 4096
        temperature = 0.01
    elif prompt_template == PROMPT_TEMPLATE_GENERIC_OCR:
        prompt_text = GENERIC_OCR_PROMPT
        max_tokens = 8000
        temperature = 0.1
    else:
        prompt_text = OLMOCR_V4_YAML_PROMPT
        max_tokens = 8000
        temperature = 0.1

    content = [
        {
            "type": "text",
            "text": prompt_text,
        }
    ]

    # Add all tile images
    for tile in tiles:
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{tile.image_b64}"}}
        )

    return {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }


def _encode_request(request: OCRRequest, settings: Settings) -> _EncodedTile:
    image_b64 = base64.b64encode(request.tile_bytes).decode("ascii")
    model = request.model or settings.ocr.model
    return _EncodedTile(
        tile_id=request.tile_id,
        image_b64=image_b64,
        size_bytes=len(image_b64),
        model=model,
    )


def _extract_markdown_batch(
    response_json: dict,
    tile_ids: Sequence[str],
    *,
    backend_mode: str,
) -> list[str]:
    """Normalize various olmOCR response formats with multi-input support."""

    _validate_ocr_response(response_json)

    if backend_mode == BACKEND_MODE_MAAS:
        if len(tile_ids) != 1:
            raise OCRResponseError("GLM MaaS response requires exactly one tile id")
        return [extract_glm_maas_markdown(response_json)]

    # A recognized protocol owns its result, including any validation failure.
    # Never rescue an incomplete choice with unrelated top-level/batch fields.
    if "choices" in response_json or any(
        key in response_json for key in ("markdown", "content", "text")
    ):
        if len(tile_ids) != 1:
            raise OCRResponseError("OpenAI-compatible responses require exactly one tile id")
        return [extract_glm_openai_markdown(response_json)]

    for key in ("results", "data"):
        if key not in response_json:
            continue
        source = response_json[key]
        if not isinstance(source, list) or len(source) != len(tile_ids) or not source:
            raise OCRResponseError("OCR response result count does not match the submitted tiles")
        chunks: list[str] = []
        for entry in source:
            _validate_ocr_response(entry)
            chunk = _extract_direct_text(entry, ("markdown", "content", "text"))
            if chunk is None:
                raise OCRResponseError("OCR response missing markdown content for a tile")
            chunks.append(chunk)
        return chunks

    raise OCRResponseError("OCR response missing markdown content for batch")


def _extract_request_id(response: httpx.Response, payload: dict) -> str | None:
    header_id = response.headers.get("x-request-id") or response.headers.get("X-Request-ID")
    if header_id:
        return header_id
    req_id = payload.get("request_id")
    if isinstance(req_id, str):
        return req_id
    payload_id = payload.get("id") or payload.get("task_id")
    if isinstance(payload_id, str):
        return payload_id
    return None


def _status_code_from_exception(exc: Exception) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    if isinstance(exc, RemoteOCRError):
        return exc.status_code
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, Exception):
        return _status_code_from_exception(cause)
    return None


def _runtime_for_backend_candidate(
    *,
    selected: OCRBackendRuntime,
    candidate_id: str,
    capabilities: HardwareCapabilitySnapshot,
) -> OCRBackendRuntime:
    if candidate_id == selected.backend_id:
        return selected

    candidate_mode = _mode_from_backend_id(candidate_id)
    candidate_hardware = _hardware_path_for_candidate(
        candidate_id,
        default_hardware_path=selected.hardware_path,
        preferred_local_hardware=capabilities.preferred_hardware_path,
    )
    reason_codes = list(selected.reason_codes)
    if REASON_FAILOVER_PROMOTED not in reason_codes:
        reason_codes.append(REASON_FAILOVER_PROMOTED)
    return OCRBackendRuntime(
        backend_id=candidate_id,
        backend_mode=candidate_mode,
        hardware_path=candidate_hardware,
        fallback_chain=selected.fallback_chain,
        provider=selected.provider,
        reason_codes=tuple(reason_codes),
        reevaluate_after_s=selected.reevaluate_after_s,
    )


def _select_server_url(
    settings: Settings,
    *,
    backend: OCRBackendRuntime | None = None,
) -> str:
    if backend and backend.backend_id.endswith("-local-openai"):
        if settings.ocr.local_url:
            return settings.ocr.local_url
        return settings.ocr.server_url
    if settings.ocr.local_url and backend is None:
        return settings.ocr.local_url
    return settings.ocr.server_url


def _normalize_endpoint(base: str, *, backend_mode: str = BACKEND_MODE_OPENAI_COMPATIBLE) -> str:
    base = base.rstrip("/")
    if backend_mode == BACKEND_MODE_MAAS:
        return base
    if base.endswith(DEFAULT_ENDPOINT_SUFFIX.strip("/")):
        return base
    return f"{base}{DEFAULT_ENDPOINT_SUFFIX}"


def _health_probe_url(endpoint: str, *, backend_mode: str) -> str:
    """Return a low-cost URL used for connectivity checks."""

    endpoint = endpoint.rstrip("/")
    if backend_mode == BACKEND_MODE_MAAS:
        return endpoint
    if endpoint.endswith("/chat/completions"):
        return f"{endpoint.removesuffix('/chat/completions')}/models"
    if endpoint.endswith("/v1"):
        return f"{endpoint}/models"
    if endpoint.endswith("/models"):
        return endpoint
    return f"{endpoint}/models"


async def _sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def _resolve_runtime_concurrency_limits(
    *,
    settings: Settings,
    backend: OCRBackendRuntime,
    capabilities: HardwareCapabilitySnapshot,
) -> tuple[int, int, str]:
    min_limit = max(1, settings.ocr.min_concurrency)
    max_limit = max(min_limit, settings.ocr.max_concurrency)
    profile = "configured"

    if backend.backend_id.endswith("-local-openai") and backend.hardware_path == "gpu":
        # On multi-GPU hosts, scale the ceiling automatically so local vLLM/SGLang
        # deployments can keep devices saturated without user tuning.
        suggested_max = min(16, max(max_limit, max(1, capabilities.gpu_count) * 4))
        max_limit = max(min_limit, suggested_max)
        min_limit = max(2, min_limit)
        profile = "local-gpu-adaptive"
    elif backend.backend_id.endswith("-local-openai") and backend.hardware_path == "cpu":
        # CPU path intentionally stays conservative to avoid starving capture/stitch threads.
        cpu_cores = max(1, capabilities.cpu_logical_cores)
        suggested_max = max(1, min(4, max(1, cpu_cores // 4)))
        max_limit = max(1, min(max_limit, suggested_max))
        min_limit = 1
        profile = "local-cpu-conservative"
    else:
        model_policy = _matching_model_policy(settings.ocr.model)
        if model_policy is not None:
            max_limit = max(min_limit, min(max_limit, model_policy.max_tiles_in_flight))

    return min_limit, max_limit, profile


def _resolve_request_timeout(*, backend: OCRBackendRuntime) -> httpx.Timeout:
    if backend.backend_id.endswith("-local-openai") and backend.hardware_path == "cpu":
        return httpx.Timeout(connect=10.0, read=180.0, write=60.0, pool=10.0)
    return REQUEST_TIMEOUT


def _runtime_policy_decision_from_backend(backend: OCRBackendRuntime) -> OCRPolicyDecision:
    fallback_chain = tuple(
        candidate for candidate in backend.fallback_chain if candidate != backend.backend_id
    )
    return OCRPolicyDecision(
        backend_id=backend.backend_id,
        backend_mode=backend.backend_mode,
        hardware_path=backend.hardware_path,
        fallback_chain=fallback_chain,
        reason_codes=backend.reason_codes,
        reevaluate_after_s=backend.reevaluate_after_s,
    )


def _evaluate_runtime_policy_reevaluation(
    *,
    backend: OCRBackendRuntime,
    batches: Sequence[OCRBatchTelemetry],
) -> tuple[bool, str | None, OCRPolicyRuntimeState | None]:
    if not batches:
        return False, None, None
    if not (backend.backend_id.endswith("-local-openai") and backend.hardware_path == "cpu"):
        return False, None, None

    signal = OCRRuntimeSignal.NO_CHANGE
    if any(batch.attempts >= 2 for batch in batches):
        signal = OCRRuntimeSignal.REQUEST_FAILED
    elif max(batch.latency_ms for batch in batches) >= _CPU_LATENCY_SPIKE_MS:
        signal = OCRRuntimeSignal.LATENCY_SPIKE

    if signal == OCRRuntimeSignal.NO_CHANGE:
        return False, None, None

    previous_state = _policy_runtime_state_by_backend.get(
        backend.backend_id, OCRPolicyRuntimeState()
    )

    decision = should_reevaluate_policy(
        signal=signal,
        decision=_runtime_policy_decision_from_backend(backend),
        context=OCRReevaluationContext(
            now_ts=time.monotonic(),
            state=previous_state,
            hysteresis=_POLICY_HYSTERESIS_DEFAULTS,
        ),
    )
    _policy_runtime_state_by_backend[backend.backend_id] = decision.state
    if decision.should_reevaluate:
        LOGGER.warning(
            "OCR runtime requested policy reevaluation (backend=%s, signal=%s, reason=%s)",
            backend.backend_id,
            signal.value,
            decision.reason_code,
        )
        return True, decision.reason_code, decision.state
    if decision.reason_code in {
        REASON_REEVAL_SUPPRESSED_COOLDOWN,
        REASON_REEVAL_SUPPRESSED_FLAPPING,
    }:
        LOGGER.info(
            "OCR runtime policy reevaluation suppressed (backend=%s, signal=%s, reason=%s, cooldown_remaining_s=%s, flap_window_count=%s)",
            backend.backend_id,
            signal.value,
            decision.reason_code,
            decision.cooldown_remaining_s,
            decision.flap_window_count,
        )
        return False, decision.reason_code, decision.state
    return False, None, decision.state


def _model_alias_candidates(model: str, *, backend_id: str) -> tuple[str, ...]:
    normalized = model.strip()
    if not normalized:
        return tuple()

    candidates: list[str] = []

    def _add(candidate: str) -> None:
        value = candidate.strip()
        if value and value not in candidates:
            candidates.append(value)

    _add(normalized)

    if not backend_id.endswith("-local-openai"):
        return tuple(candidates)

    if "/" in normalized:
        _add(normalized.rsplit("/", 1)[-1])

    lower_model = normalized.lower()
    if "glm" in lower_model:
        _add(GLM_OPENAI_DEFAULT_MODEL)
        _add("GLM-4.1V-9B-Thinking")
        _add("THUDM/GLM-4.1V-9B-Thinking")
        _add("zai-org/GLM-4.1V-9B-Thinking")
    elif "olmocr" in lower_model:
        bare_model = normalized.removeprefix("allenai/")
        _add(bare_model)
        _add(f"allenai/{bare_model}")

    return tuple(candidates)


def _should_try_next_model_alias(
    response: httpx.Response,
    *,
    backend_mode: str,
    backend_id: str,
    current_alias_index: int,
    model_aliases: Sequence[str],
) -> bool:
    if backend_mode != BACKEND_MODE_OPENAI_COMPATIBLE:
        return False
    if not backend_id.endswith("-local-openai"):
        return False
    if current_alias_index + 1 >= len(model_aliases):
        return False
    if response.status_code not in {400, 404}:
        return False
    try:
        detail = response.text.lower()
    except Exception:  # pragma: no cover - defensive
        return False
    return "model" in detail and any(
        token in detail for token in ("not found", "does not exist", "unknown", "invalid")
    )


def _mode_from_backend_id(backend_id: str) -> str:
    if backend_id.endswith("-maas"):
        return BACKEND_MODE_MAAS
    return BACKEND_MODE_OPENAI_COMPATIBLE


def _hardware_path_for_candidate(
    backend_id: str,
    *,
    default_hardware_path: str,
    preferred_local_hardware: str,
) -> str:
    if backend_id.endswith("-local-openai"):
        return preferred_local_hardware
    if backend_id.endswith("-maas"):
        return "remote"
    if default_hardware_path == "local-auto":
        return "remote"
    return default_hardware_path if backend_id.endswith("-openai") else "remote"
