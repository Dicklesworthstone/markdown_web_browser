"""Pydantic DTOs shared across endpoints."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal, TypedDict
from urllib.parse import unquote, urlparse, urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    computed_field,
    Field,
    HttpUrl,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from app.ocr_policy import validate_ocr_policy


class AgentError(BaseModel):
    """Stable failure details shared by every canonical agent command."""

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    http_status: int | None = Field(default=None, ge=100, le=599)


class AgentDiagnostics(BaseModel):
    """Only observed backend details are added by a command."""

    model_config = ConfigDict(extra="allow")
    error: AgentError | None = None


class AgentEnvelope(BaseModel):
    """Versioned agent result; partial success uses exit 2, errors use exit 1."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_name: Literal["mdwb.agent.v1"] = Field(default="mdwb.agent.v1", alias="schema")
    verb: Literal[
        "capture",
        "watch",
        "search",
        "reindex",
        "find",
        "read",
        "links",
        "follow",
        "summarize",
        "todos",
        "extract",
        "cite",
        "heading",
        "diff",
        "import-bundle",
        "doctor",
    ]
    ok: bool
    status: Literal["complete", "partial", "error"]
    started_at: datetime
    finished_at: datetime
    elapsed_ms: int = Field(ge=0)
    data: dict[str, Any] = Field(default_factory=dict)
    diagnostics: AgentDiagnostics = Field(default_factory=AgentDiagnostics)
    warnings: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent_outcome(self) -> AgentEnvelope:
        failed = self.status == "error"
        if self.ok == failed:
            raise ValueError("ok must be false exactly when status is error")
        if failed != (self.diagnostics.error is not None):
            raise ValueError("only errors must include diagnostics.error")
        return self


def validate_profile_id(value: str) -> str:
    if value.endswith("."):
        raise ValueError("Profile IDs cannot end with a dot")
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", value):
        raise ValueError(
            "Profile IDs must start with a letter, digit, _ or - and contain only letters, digits, ., _ or - (max 128)"
        )
    return value


ProfileId = Annotated[str, AfterValidator(validate_profile_id)]
OCRPolicyId = Annotated[str, AfterValidator(validate_ocr_policy)]
CapturePriority = Literal["critical", "high", "normal", "low"]


class _PriorityRequest(BaseModel):
    """Serialize scheduling changes without changing existing default receipts."""

    @model_serializer(mode="wrap")
    def _serialize_priority(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        result = handler(self)
        # Normal admission and an omitted priority have the same identity. An
        # override's default is None, so explicit normal still resets a source.
        if result.get("priority") == type(self).model_fields["priority"].default:
            result.pop("priority", None)
        return result


CaptureMode = Literal["screenshot", "auto", "pdf"]


def uses_pdf_capture(url: str, mode: str) -> bool:
    return mode == "pdf" or (
        mode == "auto" and unquote(urlsplit(url).path).casefold().endswith(".pdf")
    )


class JobCreateRequest(_PriorityRequest):
    """Payload clients submit to kick off a capture job."""

    model_config = ConfigDict(extra="forbid")
    ocr_policy: OCRPolicyId | None = None
    tags: list[str] = Field(default_factory=list, max_length=100)
    priority: CapturePriority = Field(
        default="normal",
        description="Redis capture queue; local execution retains admission order",
    )

    url: str = Field(description="Target URL to capture")
    # Omit the original default to preserve durable request and retry identities.
    capture_mode: CaptureMode = Field(
        default="screenshot",
        exclude_if=lambda value: value == "screenshot",
        description=(
            "Every mode captures web pages and PDFs, except pdf, which takes only PDFs and "
            "starts no browser. screenshot opens the URL in Chromium; auto first looks for "
            "a PDF by the URL path and, without a profile, by the HTTP response"
        ),
    )

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("URL cannot be empty")

        # Basic URL format validation
        parsed = urlparse(value)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("URL must have a valid scheme and domain")

        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError("URL scheme must be http or https")

        return value

    profile_id: ProfileId | None = Field(default=None, description="Browser profile identifier")
    viewport_width: int | None = Field(
        default=None, ge=1, le=32767, description="Override viewport width"
    )
    viewport_height: int | None = Field(
        default=None, ge=1, le=32767, description="Override viewport height"
    )
    device_scale_factor: int | None = Field(
        default=None, ge=1, le=10, description="Override device scale factor"
    )
    color_scheme: str | None = Field(default=None, description="Override color scheme (light|dark)")

    @field_validator("color_scheme")
    @classmethod
    def _validate_color_scheme(cls, value: str | None) -> str | None:
        if value is None:
            return value

        value = value.strip().lower()
        if value not in ("light", "dark"):
            raise ValueError("color_scheme must be 'light' or 'dark'")

        return value

    long_side_px: int | None = Field(
        default=None, ge=1, le=16384, description="Override tile longest side policy"
    )
    reuse_cache: bool = Field(
        default=True, description="Reuse cached captures when an identical configuration exists"
    )
    semantic_post_enabled: bool = Field(
        default=False,
        description=(
            "Run the optional LLM semantic post-processing pass on the stitched "
            "Markdown. Requires SEMANTIC_POST_ENDPOINT (and optional model/api_key) "
            "to be set in the environment; no-op otherwise."
        ),
    )
    semantic_post_max_chars: int | None = Field(
        default=None,
        ge=1,
        le=200_000,
        description="Cap the Markdown characters sent to the semantic fixer (default 50000).",
    )


class ReplayRequest(_PriorityRequest):
    """Payload for replaying a stored manifest."""

    model_config = ConfigDict(extra="forbid")
    manifest: dict[str, Any] = Field(description="Manifest JSON to replay")
    priority: CapturePriority | None = Field(
        default=None,
        description="Queue override; omitted or null inherits the manifest request",
    )

    @field_validator("manifest")
    @classmethod
    def _require_url(cls, value: dict[str, Any]) -> dict[str, Any]:
        url = value.get("url")
        if not isinstance(url, str) or not url.strip():
            msg = "Manifest must include a non-empty 'url' field"
            raise ValueError(msg)
        profile_val = value.get("profile_id")
        if profile_val is not None:
            if not isinstance(profile_val, str):
                raise ValueError("Manifest profile_id must be a string")
            validate_profile_id(profile_val)
        policy_val = value.get("ocr_policy") or value.get("selected_ocr_policy")
        if isinstance(policy_val, str) and policy_val.strip():
            validate_ocr_policy(policy_val)
        return value


class JobSnapshotResponse(BaseModel):
    """Lightweight job view for polling and SSE streaming."""

    id: str
    state: str
    url: str
    progress: dict[str, int] | None = Field(
        default=None, description="Tile progress (done vs total)"
    )
    manifest_path: str | None = Field(
        default=None, description="Filesystem path to manifest.json if persisted"
    )
    manifest: ManifestMetadata | dict[str, Any] | None = Field(
        default=None,
        description="Latest manifest payload if available",
    )
    error: str | None = Field(default=None, description="Failure message when state=FAILED")
    profile_id: str | None = Field(
        default=None, description="Profile identifier requested for the capture"
    )
    cache_hit: bool | None = Field(
        default=None, description="True when the job reused cached artifacts"
    )
    cache_source_job_id: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Owned source job for a cache alias or a capture shared in flight",
    )
    tags: list[str] = Field(default_factory=list, description="Job tags")


class ConcurrencyWindow(BaseModel):
    """Min/max concurrency envelope for OCR/autopilot settings."""

    min: int = Field(ge=0, description="Minimum parallel OCR requests")
    max: int = Field(ge=0, description="Maximum parallel OCR requests")


class ViewportSettings(BaseModel):
    """Viewport and device-scale metadata."""

    width: int = Field(ge=1)
    height: int = Field(ge=1)
    device_scale_factor: int = Field(ge=1)
    color_scheme: str = Field(description="CSS color-scheme applied during capture")


class ManifestEnvironment(BaseModel):
    """Environment metadata echoed into manifest.json files."""

    cft_version: str = Field(description="Chrome for Testing label+build")
    cft_label: str = Field(description="Chrome for Testing track label")
    server_runtime: str = Field(
        default="uvicorn",
        description="ASGI server runtime handling the job (e.g., uvicorn or granian)",
    )
    playwright_channel: str = Field(description="Playwright browser channel")
    playwright_version: str | None = Field(
        default=None, description="Resolved Playwright version at runtime"
    )
    browser_transport: str = Field(description="Browser transport (cdp or bidi)")
    viewport: ViewportSettings = Field(description="Viewport used during capture")
    viewport_overlap_px: int = Field(ge=0, description="Overlap between viewport sweeps")
    tile_overlap_px: int = Field(ge=0, description="Overlap between pyvips OCR tiles")
    scroll_settle_ms: int = Field(ge=0, description="Settle delay between sweeps")
    max_viewport_sweeps: int = Field(ge=1, description="Safety cap for sweep count")
    screenshot_style_hash: str = Field(description="Hash of screenshot mask/style bundle")
    screenshot_mask_selectors: tuple[str, ...] = Field(
        default_factory=tuple,
        description="Selectors masked during screenshot capture",
    )
    ocr_model: str = Field(description="olmOCR model identifier")
    ocr_provider: str | None = Field(
        default=None,
        description="OCR provider family (for example olmocr or glm-ocr)",
    )
    ocr_use_fp8: bool = Field(description="Whether FP8 acceleration is enabled")
    ocr_concurrency: ConcurrencyWindow = Field(description="Concurrency envelope for OCR requests")
    ocr_global_max_concurrency: int = Field(
        default=8,
        ge=1,
        description="Shared OCR admission limit across workers using the same run database",
    )
    ocr_backend_id: str = Field(
        default="olmocr-remote-openai",
        description="Resolved backend identifier used for OCR requests",
    )
    ocr_backend_mode: str = Field(
        default="openai-compatible",
        description="Backend protocol mode (for example openai-compatible or maas)",
    )
    ocr_hardware_path: str = Field(
        default="remote",
        description="Hardware execution path (remote, local-auto, gpu, cpu)",
    )
    ocr_fallback_chain: tuple[str, ...] = Field(
        default_factory=tuple,
        description="Ordered backend fallback chain considered by runtime policy",
    )


class ManifestWarning(BaseModel):
    """Structured warning emitted during capture."""

    code: str = Field(description="Stable identifier (e.g., canvas-heavy)")
    message: str = Field(description="Human-friendly details")
    count: float = Field(ge=0, description="Observed count/ratio triggering the warning")
    threshold: float = Field(ge=0, description="Configured threshold for the warning")


class ManifestTimings(BaseModel):
    """Timing metrics captured for each job."""

    capture_ms: int | None = Field(default=None, ge=0)
    ocr_ms: int | None = Field(default=None, ge=0)
    stitch_ms: int | None = Field(default=None, ge=0)
    total_ms: int | None = Field(default=None, ge=0)
    semantic_post_ms: int | None = Field(
        default=None,
        ge=0,
        description="Wall-clock time spent in the optional LLM semantic post-processor.",
    )


class ManifestScrollPolicy(BaseModel):
    """The coordinate scope and sweep policy used for captured screenshots."""

    settle_ms: int = Field(ge=0)
    max_steps: int = Field(ge=1)
    viewport_overlap_px: int = Field(ge=0)
    viewport_step_px: int = Field(ge=1)
    inner_scrollport: tuple[int, int] | None = Field(
        default=None,
        description="Visible top and bottom of an inner reader, in CSS viewport pixels",
    )
    inner_scrollport_rect: tuple[int, int, int, int] | None = Field(
        default=None,
        description="Captured reader's left, top, right, bottom in CSS viewport pixels; excludes sidebars outside this rectangle",
    )
    capture_scope: Literal["document", "reading_pane"] = Field(
        default="document",
        description="Whether screenshots cover the document width or an independently scrolling reading pane",
    )


class ManifestSweepStats(BaseModel):
    """Viewport sweep counters recorded for diagnostics."""

    sweep_count: int = Field(ge=0, description="Number of viewport sweeps performed")
    total_scroll_height: int = Field(ge=0, description="Final scroll height observed")
    shrink_events: int = Field(ge=0, description="How often the page height shrank mid-run")
    retry_attempts: int = Field(
        ge=0, description="Viewport sweep retries triggered by shrink events"
    )
    overlap_pairs: int = Field(
        ge=0, description="Adjacent tile pairs compared for overlap matching"
    )
    overlap_match_ratio: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Ratio of overlap pairs that matched; 1.0 means that all screenshots fit together",
    )
    attempt_count: int = Field(default=1, ge=1, description="Total sweep attempts executed")
    abandoned_tile_count: int = Field(
        default=0, ge=0, description="Tiles preserved from abandoned shrink attempts"
    )
    truncated_by_max_steps: bool = Field(
        default=False, description="True when capture stopped at max_viewport_sweeps before bottom"
    )
    busy_timeout_count: int = Field(
        default=0, ge=0, description="Count of sweeps where [aria-busy='true'] timed out"
    )
    attempt_history: list[dict[str, Any]] = Field(
        default_factory=list, description="Per-attempt diagnostic telemetry across shrink restarts"
    )


class ManifestOCRBatch(BaseModel):
    """Per-request OCR telemetry persisted in manifests."""

    tile_ids: list[str]
    latency_ms: int = Field(ge=0)
    status_code: int = Field(ge=0)
    request_id: str | None = Field(default=None)
    payload_bytes: int | None = Field(default=None, ge=0)
    attempts: int = Field(default=1, ge=1)
    requested_model: str | None = None
    served_model: str | None = None
    reused: bool = Field(
        default=False,
        description="True when this original provider receipt was recovered from a tile checkpoint",
    )
    usage: dict[str, int] = Field(
        default_factory=dict,
        description="Provider-reported token counts; absent counters stay absent",
    )


class ManifestOCRQuota(BaseModel):
    """Quota accounting for hosted OCR usage."""

    limit: int | None = Field(default=None, ge=1)
    used: int | None = Field(default=None, ge=0)
    threshold_ratio: float = Field(default=0.7, ge=0.0, le=1.0)
    warning_triggered: bool = Field(default=False)


class ManifestDeduplicationStats(BaseModel):
    """Deduplication statistics for tile overlap removal."""

    total_events: int = Field(ge=0, description="Total deduplication attempts")
    lines_removed: int = Field(ge=0, description="Total lines removed across all tiles")
    exact_matches: int = Field(ge=0, description="Deduplication via exact matching")
    sequence_matches: int = Field(ge=0, description="Deduplication via sequence matching")
    fuzzy_matches: int = Field(ge=0, description="Deduplication via fuzzy matching")
    position_matches: int = Field(
        default=0,
        ge=0,
        description="Deduplication by where Tesseract read the lines",
    )
    no_matches: int = Field(ge=0, description="Tiles with overlap but no confident match")
    avg_similarity: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Average similarity score for successful matches",
    )


class PageSourceMetadata(TypedDict, total=False):
    """Publisher declarations and the retained artifact that supports them."""

    requested_url: str
    document_url: str
    canonical_url: str
    title: str
    language: str
    published_at: str
    dom_artifact: str
    dom_sha256: str
    pdf_sha256: str
    pdf_pages: int
    pdf_bytes: int
    renderer: str
    pypdfium2_version: str
    declarations: dict[str, str]


class ManifestMetadata(BaseModel):
    """Top-level manifest metadata for a capture run (CfT/Playwright/timings/OCR telemetry)."""

    environment: ManifestEnvironment
    source_metadata: PageSourceMetadata = Field(default_factory=dict)
    timings: ManifestTimings = Field(default_factory=ManifestTimings)
    backend_id: str | None = Field(
        default=None,
        description="Resolved OCR backend identifier for this run",
    )
    backend_mode: str | None = Field(
        default=None,
        description="Resolved OCR backend mode for this run",
    )
    hardware_path: str | None = Field(
        default=None,
        description="Hardware path selected for OCR execution",
    )
    requested_ocr_policy: str | None = Field(
        default=None,
        description="OCR policy or model override requested by the caller",
    )
    selected_ocr_policy: str | None = Field(
        default=None,
        description="Resolved OCR policy profile from docs/models.yaml",
    )
    ocr_model: str | None = Field(
        default=None,
        description="Effective OCR model identifier configured for the run",
    )
    served_ocr_model: str | None = Field(
        default=None,
        description="Actual OCR model identifier sent to/served by the backend",
    )
    ocr_use_fp8: bool | None = Field(
        default=None,
        description="Whether FP8 acceleration was enabled for this run",
    )
    ocr_prompt_template: str | None = Field(
        default=None,
        description="Resolved prompt template used for OCR requests",
    )
    ocr_max_tiles_in_flight: int | None = Field(
        default=None,
        ge=1,
        description="Maximum tiles in flight configured for the selected OCR profile",
    )
    ocr_global_max_concurrency: int | None = Field(
        default=None,
        ge=1,
        description="Shared OCR admission limit applied to this capture",
    )
    browser_max_concurrency: int | None = Field(
        default=None,
        ge=1,
        description="Shared browser limit across local captures and Redis workers",
    )
    browser_capacity_wait_ms: int | None = Field(
        default=None,
        ge=0,
        description="Time spent waiting for browser capacity before capture starts",
    )
    backend_reason_codes: list[str] = Field(
        default_factory=list,
        description="Normalized OCR policy reason codes explaining backend selection",
    )
    backend_reevaluate_after_s: int | None = Field(
        default=None,
        ge=1,
        description="Suggested interval for policy re-evaluation/failover checks",
    )
    fallback_chain: list[str] = Field(
        default_factory=list,
        description="Ordered fallback backend IDs evaluated by OCR runtime policy",
    )
    hardware_capabilities: dict[str, Any] | None = Field(
        default=None,
        description="Detected host CPU/GPU capability snapshot used by runtime policy",
    )
    tiles_total: int | None = Field(
        default=None,
        ge=0,
        description="Total OCR tiles emitted for the run",
    )
    long_side_px: int | None = Field(
        default=None,
        ge=0,
        description="Longest side (px) enforced during tiling",
    )
    scroll_policy: ManifestScrollPolicy | None = Field(
        default=None,
        description="Captured coordinate scope, reader bounds, and viewport sweep policy",
    )
    sweep_stats: ManifestSweepStats | None = Field(
        default=None,
        description="Viewport sweep counters and overlap ratio metadata",
    )
    overlap_match_ratio: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Shortcut for sweep_stats.overlap_match_ratio when summarizing",
    )
    blocklist_version: str | None = Field(
        default=None,
        description="Version label for the selector blocklist used during capture",
    )
    blocklist_hits: dict[str, int] = Field(
        default_factory=dict,
        description="Selectors hidden during capture mapped to hit counts",
    )
    warnings: list[ManifestWarning] = Field(
        default_factory=list,
        description="Structured warnings emitted by capture heuristics",
    )
    validation_failures: list[str] = Field(
        default_factory=list,
        description="Capture validation failures (visible images, tile checksums, PNG decode, dimensions)",
    )
    ocr_batches: list[ManifestOCRBatch] = Field(
        default_factory=list,
        description="Per-request OCR telemetry (request IDs, latency, payload sizes)",
    )
    ocr_reused_tiles: int = Field(
        default=0,
        ge=0,
        description="Completed source tiles recovered without another OCR request",
    )
    ocr_quota: ManifestOCRQuota | None = Field(
        default=None,
        description="Snapshot of hosted OCR daily quota usage",
    )
    ocr_local_service: dict[str, Any] | None = Field(
        default=None,
        description="Local OCR lifecycle metadata (reuse/autostart/restart diagnostics)",
    )
    ocr_failover_events: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Structured OCR backend failover transitions and circuit-breaker events",
    )
    profile_id: str | None = Field(
        default=None,
        description="Browser profile identifier used for the capture, when specified",
    )
    profile_state_sha256: str | None = Field(
        default=None,
        description="Saved login revision supplied to this capture, without credentials",
    )
    profile_state_status: str | None = Field(
        default=None,
        description="Login state outcome: read_only for direct PDF cookies; saved, conflict, invalid_state, invalid_profile, too_large, or unavailable for browser publication",
    )
    cache_hit: bool | None = Field(
        default=None,
        description="True when artifacts were reused from cache instead of running a new capture",
    )
    source_checkpoint_sha256: str | None = Field(
        default=None,
        description="Digest of immutable screenshots and DOM saved before OCR",
    )
    source_capture_job_id: str | None = Field(
        default=None,
        description="Job that originally captured the saved browser source",
    )
    capture_reused: bool = Field(
        default=False,
        description="True when OCR resumed from saved screenshots without navigation",
    )
    cache_seed: str | None = Field(
        default=None,
        description="Backend-agnostic cache fingerprint seed derived from capture/OCR inputs",
    )
    cache_key: str | None = Field(
        default=None,
        description="Deterministic hash used to look up cached captures (includes runtime backend path)",
    )
    dom_assists: list[dict[str, Any]] = Field(
        default_factory=list,
        description="DOM overlays injected to repair low-confidence OCR spans",
    )
    dom_assist_summary: dict[str, Any] | None = Field(
        default=None,
        description="Aggregated DOM-assist counts/reasons for quick diagnostics",
    )
    semantic_post_summary: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional LLM semantic post-processor summary (status, applied, "
            "elapsed_ms, provider, reason). Null when the pass was not requested."
        ),
    )
    seam_markers: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Seam hash metadata keyed by tile index/position to trace stitched boundaries",
    )
    seam_marker_events: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Logged seam-fallback decisions with tile pair metadata",
    )
    dedup_events: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Tile overlap deduplication events with removal counts and methods",
    )
    dedup_summary: ManifestDeduplicationStats | None = Field(
        default=None,
        description="Aggregated deduplication statistics for quick diagnostics",
    )
    embedding_model: str | None = Field(
        default=None,
        description="Embedder model used to index section embeddings on capture completion",
    )
    embedding_dim: int | None = Field(
        default=None,
        description="Vector dimension of the indexed section embeddings",
    )
    sections_embedded: int | None = Field(
        default=None,
        description="Number of sections embedded and persisted for this capture",
    )
    embedding_requested_model: str | None = Field(
        default=None,
        description="Server-selected embedding backend requested for this capture",
    )
    embedding_status: Literal["indexed", "empty", "failed"] | None = Field(
        default=None,
        description="Outcome of automatic indexing; capture Markdown survives indexing failure",
    )

    @model_validator(mode="after")
    def _normalize_backend_fields(self) -> ManifestMetadata:
        """Backfill top-level backend fields from the environment block.

        This keeps contract-v2 manifests explicit while preserving compatibility with
        older payload shapes that only include environment metadata.
        """

        if self.backend_id is None:
            self.backend_id = self.environment.ocr_backend_id
        if self.backend_mode is None:
            self.backend_mode = self.environment.ocr_backend_mode
        if self.hardware_path is None:
            self.hardware_path = self.environment.ocr_hardware_path
        if self.ocr_model is None:
            self.ocr_model = self.environment.ocr_model
        if self.ocr_use_fp8 is None:
            self.ocr_use_fp8 = self.environment.ocr_use_fp8
        if not self.fallback_chain:
            fallback = list(self.environment.ocr_fallback_chain)
            if not fallback and self.backend_id:
                fallback = [self.backend_id]
            self.fallback_chain = fallback
        return self


class EmbeddingSearchRequest(BaseModel):
    """Payload for querying sqlite-vec section embeddings."""

    vector: list[float] | None = Field(
        default=None,
        description="Query embedding vector matching the job's indexed dimension",
    )
    query: str | None = Field(
        default=None,
        description="Optional natural-language query to embed using the job's embedder",
    )
    model: str | None = Field(
        default=None,
        description="Optional embedder model name to enforce compatibility",
    )
    top_k: int = Field(default=5)


class SectionEmbeddingMatch(BaseModel):
    """Single section similarity result."""

    section_id: str
    tile_start: int | None = None
    tile_end: int | None = None
    similarity: float
    distance: float
    run_id: str | None = None
    model: str | None = None


class EmbeddingSearchResponse(BaseModel):
    """Response envelope for embeddings jump-to-section queries."""

    total_sections: int
    matches: list[SectionEmbeddingMatch]


class WebhookRegistrationRequest(BaseModel):
    """Webhook callback registration payload."""

    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=8192, description="Callback URL to invoke on job events")

    @field_validator("url")
    @classmethod
    def _validate_webhook_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Webhook URL cannot be empty")

        # Basic URL format validation
        parsed = urlparse(value)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("Webhook URL must have a valid scheme and domain")

        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError("Webhook URL scheme must be http or https")

        return value

    events: list[str] | None = Field(
        default=None,
        max_length=32,
        description="States that should trigger the webhook (defaults to DONE/FAILED)",
    )


class JobSubmissionRequest(JobCreateRequest):
    """Subscriptions belong to this admission, never to replayable capture options."""

    webhooks: list[WebhookRegistrationRequest] = Field(
        default_factory=list,
        max_length=32,
        description="Register these callbacks atomically before the first QUEUED snapshot",
    )


class WebhookSubscription(BaseModel):
    """Persisted webhook metadata returned by the API."""

    url: str
    events: list[str]
    created_at: datetime


class WebhookDeliveryReceipt(BaseModel):
    """Owner-visible callback outcome without internal locking credentials."""

    id: str
    webhook_id: int
    event_sequence: int
    state: str
    status: Literal["pending", "sending", "delivered", "failed", "cancelled"]
    attempts: int
    next_attempt_at: float
    created_at: datetime
    finished_at: datetime | None = None
    last_error: str | None = None
    http_status: int | None = None


class WebhookDeliveryList(BaseModel):
    job_id: str
    total: int
    limit: int
    offset: int
    deliveries: list[WebhookDeliveryReceipt]


class WebhookDeleteRequest(BaseModel):
    """Request body for deleting webhook registrations."""

    id: int | None = Field(default=None, description="Webhook record ID to delete")
    url: str | None = Field(default=None, description="Webhook URL to delete")

    @field_validator("url")
    @classmethod
    def _validate_delete_url(cls, value: str | None) -> str | None:
        if value is None:
            return value

        value = value.strip()
        if not value:
            raise ValueError("Webhook URL cannot be empty if provided")

        # Basic URL format validation
        parsed = urlparse(value)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("Webhook URL must have a valid scheme and domain")

        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError("Webhook URL scheme must be http or https")

        return value

    @model_validator(mode="after")
    def _require_selector(self) -> WebhookDeleteRequest:
        if self.id is None and not self.url:
            raise ValueError("Provide id or url to delete a webhook")
        return self


class BatchJobRequest(_PriorityRequest):
    """Submit N URLs in one round-trip; each becomes its own job.

    Agents use this for "process this list of pages" workflows so they don't
    pay N×RTT overhead. The response is a list of per-URL outcomes mirroring
    the single-URL POST /jobs contract (id, state, cache_hit, etc.).
    """

    model_config = ConfigDict(extra="forbid")
    urls: list[str] = Field(
        ..., min_length=1, max_length=200, description="URLs to capture in parallel"
    )
    capture_mode: CaptureMode = Field(
        default="screenshot",
        exclude_if=lambda value: value == "screenshot",
    )
    profile_id: ProfileId | None = Field(default=None)
    reuse_cache: bool = True
    ocr_policy: OCRPolicyId | None = None
    priority: CapturePriority = Field(
        default="normal", description="Redis queue for every child capture"
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Free-form labels (e.g. 'dataset:2026-q1', 'team:research') for later /jobs filtering",
    )


class JobTagRequest(BaseModel):
    """Append a single tag to a job's tag set."""

    tag: str = Field(..., min_length=1, max_length=200, description="Tag label to append")


class JobTagResponse(BaseModel):
    """Response for POST /jobs/{id}/tag."""

    job_id: str
    tags: list[str] = Field(default_factory=list)


class BatchJobItem(BaseModel):
    """Single-URL outcome inside a batch submission."""

    url: str
    job_id: str | None = None
    state: str | None = None
    cache_hit: bool = False
    error: str | None = None
    index: int | None = Field(default=None, ge=0)
    admission_status: (
        Literal["pending", "admitted", "failed", "cancelled", "unavailable"] | None
    ) = None


class BatchJobResponse(BaseModel):
    """Response for POST /jobs/batch."""

    submitted: int
    cache_hits: int
    queued: int
    failed: int
    items: list[BatchJobItem]
    batch_id: str | None = None
    state: Literal["running", "completed", "failed", "cancelled"] | None = None
    pending: int = Field(default=0, ge=0)
    admitted: int = Field(default=0, ge=0)
    active: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    cancelled: int = Field(default=0, ge=0)
    unavailable: int = Field(default=0, ge=0)
    cancel_requested: bool = False
    created_at: str | None = None


class BatchListResponse(BaseModel):
    """Owner-scoped durable batches, including work awaiting capture capacity."""

    items: list[BatchJobResponse]
    total: int = Field(ge=0)
    filtered: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    offset: int = Field(ge=0)


class JobListItem(BaseModel):
    """Compact summary entry for GET /jobs."""

    id: str
    url: str
    state: str
    created_at: str | None = None
    finished_at: str | None = None
    cache_hit: bool = False
    profile_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    error: str | None = None
    manifest_path: str | None = None
    embedding_model: str | None = None
    embedding_dim: int | None = None


class JobListResponse(BaseModel):
    """Filtered list of jobs for GET /jobs."""

    items: list[JobListItem]
    total: int
    filtered: int
    filters: dict[str, str]


class SectionLocation(BaseModel):
    """Location in the returned Markdown revision, excluding child sections."""

    level: int = Field(ge=1, le=6, description="Heading level 1-6")
    heading: str
    anchor: str | None = Field(default=None, description="Unique section slug within this revision")
    tile_indices: list[int] = Field(default_factory=list)
    occurrence: int = Field(
        default=0, ge=0, description="Zero-based match for this case-folded heading"
    )
    start_char: int | None = Field(
        default=None, ge=0, description="Heading start in result.md, in Unicode characters"
    )
    body_start_char: int | None = Field(
        default=None, ge=0, description="First position after the heading lines"
    )
    end_char: int | None = Field(
        default=None, ge=0, description="Exclusive section end in result.md"
    )


class StructuredSection(SectionLocation):
    """A heading and its normalized body, parsed from the stitched Markdown."""

    body: str
    outbound_links: list[str] = Field(default_factory=list, max_length=200)


class StructuredLink(BaseModel):
    """A normalized outbound link with provenance."""

    href: str
    text: str | None = None
    title: str | None = None
    source: str = Field(description="DOM, PDF, OCR, DOM+OCR or PDF+OCR")
    pdf_pages: list[int] = Field(default_factory=list, exclude_if=lambda pages: not pages)
    delta: str | None = Field(default=None, description="match | mismatch | null")


class StructuredResult(BaseModel):
    """Machine-friendly, parsed result for /jobs/{id}/result.json.

    Sections + structured links let agents extract a table-of-contents or
    answer "give me the headings" without re-parsing Markdown. Headings come
    from the stitched output; links are the DOM/OCR blend.
    """

    job_id: str
    url: str
    state: str
    word_count: int
    char_count: int
    markdown_sha256: str | None = None
    source_metadata: PageSourceMetadata = Field(default_factory=dict)
    sections: list[StructuredSection]
    links: list[StructuredLink]
    total_links: int = Field(
        default=0, ge=0, description="All links of the page; `links` has the first 200"
    )
    cache_hit: bool = False
    profile_id: str | None = None


class CrawlRequest(_PriorityRequest):
    """Request a bounded breadth-first crawl via the existing capture pipeline.

    Agents use this to bulk-discover and capture multiple pages sharing a domain in one
    request, reusing the same OCR/concurrency settings across the entire crawl.
    """

    model_config = ConfigDict(extra="forbid")
    url: HttpUrl = Field(..., description="Seed URL to crawl (becomes depth 0)")
    capture_mode: CaptureMode = Field(
        default="screenshot",
        exclude_if=lambda value: value == "screenshot",
        description="Mode for each URL. Auto renders .pdf paths directly and browses other pages.",
    )
    max_pages: int = Field(default=10, ge=1, le=200, description="Hard cap on captured pages")
    max_depth: int = Field(
        default=1, ge=0, le=2, description="0=seed only, 1=seed+discovered, 2=two hops"
    )
    max_concurrency: int = Field(
        default=1,
        strict=True,
        ge=1,
        le=16,
        description="Maximum active page captures; shared browser/OCR limits still apply",
    )
    domain_allowlist: list[str] = Field(
        default_factory=list,
        description=(
            "Restrict expansion to these hostnames (and subdomains) or exact IP addresses. "
            "Optional ports do not restrict the port. Empty = follow any link."
        ),
    )
    respect_robots_txt: bool = Field(default=True, description="Honor robots.txt Disallow rules")
    crawl_delay_ms: int = Field(
        default=500, ge=0, le=60_000, description="Minimum spacing between page admissions (ms)"
    )
    reuse_cache: bool = Field(default=True, description="Reuse content-addressed captures")
    priority: CapturePriority = Field(
        default="normal", description="Redis queue for every child capture"
    )
    profile_id: ProfileId | None = Field(
        default=None, description="Auth profile id (passed to each child job)"
    )
    # A retired policy must not prevent recovery of a consumed operation key.
    # New parents validate availability through JobCreateRequest after lookup.
    ocr_policy: str | None = Field(
        default=None, min_length=1, max_length=200, description="OCR policy key for each child"
    )

    @field_validator("domain_allowlist")
    @classmethod
    def _validate_crawl_domains(cls, value: list[str]) -> list[str]:
        from app.crawler import normalize_crawl_domains

        return normalize_crawl_domains(value)


class CrawlResumeRequest(BaseModel):
    """Continue unfinished work in a new crawl without recapturing verified pages."""

    model_config = ConfigDict(extra="forbid")
    max_pages: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        le=200,
        description="Total page budget including reused successes; may increase the source limit",
    )


class CrawlResponse(BaseModel):
    """Accepted or recovered crawl identity and its current queued work."""

    crawl_id: str
    seed_url: str
    status: str
    started_at: str
    max_concurrency: int = 1
    child_job_ids: list[str] = Field(default_factory=list)
    queued_urls: list[str] = Field(default_factory=list)


class CrawlUrlResult(BaseModel):
    """Per-URL outcome inside a crawl."""

    url: str
    status: str
    job_id: str | None
    depth: int
    discovered_links: int
    error: str | None = None


class CrawlSummary(BaseModel):
    """Persisted crawl counters without materializing its page frontier."""

    crawl_id: str
    seed_url: str
    status: str
    started_at: str
    finished_at: str | None
    error: str | None = None
    cancel_requested: bool = False
    source_crawl_id: str | None = None
    reused_pages: int = 0
    max_pages: int
    max_depth: int
    max_concurrency: int = 1
    visited: int
    completed: int
    failed: int
    active: int = 0
    pending: int


class CrawlListResponse(BaseModel):
    """Owner-scoped, paginated summaries for GET /crawl."""

    items: list[CrawlSummary]
    total: int
    filtered: int
    filters: dict[str, str]


class CrawlStatusResponse(CrawlSummary):
    """Persisted crawl status and per-URL outcomes, available across restarts."""

    queued_urls: list[str]
    results: list[CrawlUrlResult]


class JobRerunResponse(BaseModel):
    """Response for POST /jobs/{id}/rerun.

    A new job_id is created (so tags/cache/profile_id/profile persist) but the
    new run is independent (failure of original does not block re-run; success
    of re-run does not retroactively mark original as DONE).
    """

    original_job_id: str
    new_job_id: str
    url: str
    reuse_cache: bool = False


class JobDiffRequest(BaseModel):
    """Request for POST /jobs/{id}/diff."""

    other_job_id: str = Field(..., min_length=1, max_length=128)
    include_links: bool = Field(default=True, description="Also diff link sets")
    max_chars_per_section: int = Field(default=2000, ge=0, le=50_000)
    changes_only: bool = Field(
        default=False, strict=True, description="Show only changes with source-context excerpts"
    )
    offset: int = Field(default=0, ge=0, strict=True)
    limit: int | None = Field(default=None, ge=1, le=100, strict=True)
    a_markdown_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    b_markdown_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")

    @model_validator(mode="after")
    def validate_page(self) -> JobDiffRequest:
        if self.offset and not (self.a_markdown_sha256 and self.b_markdown_sha256):
            raise ValueError("Continuing a diff requires both Markdown revisions")
        if self.limit is None and (self.changes_only or self.offset):
            self.limit = 25
        return self


class JobDiffCounts(BaseModel):
    """Counts for the entire comparison before filtering or paging."""

    added: int = 0
    removed: int = 0
    changed: int = 0
    unchanged: int = 0


class JobDiffSection(BaseModel):
    """One section-level diff entry."""

    heading: str
    anchor: str | None = None
    state: str = Field(description="added | removed | changed | unchanged")
    a_chars: int = 0
    b_chars: int = 0
    a_excerpt: str = ""
    b_excerpt: str = ""
    occurrence: int = Field(
        default=0, ge=0, description="Zero-based occurrence of the case-folded heading"
    )
    a_source: ArticleReadSpan | None = None
    b_source: ArticleReadSpan | None = None


class JobDiffResponse(BaseModel):
    """Response for POST /jobs/{id}/diff.

    Two captures compared at the section (heading) level. `added` = present in B
    but not A; `removed` = present in A but not B; `changed` = same heading
    with different body; `unchanged` = same heading + same body hash.
    """

    a_job_id: str
    b_job_id: str
    a_word_count: int
    b_word_count: int
    a_url: str
    b_url: str
    sections: list[JobDiffSection]
    links_a_only: list[str] = Field(default_factory=list)
    links_b_only: list[str] = Field(default_factory=list)
    links_common: list[str] = Field(default_factory=list)
    a_markdown_sha256: str
    b_markdown_sha256: str
    counts: JobDiffCounts
    total: int = Field(ge=0, description="Number of matching sections before paging")
    changes_only: bool
    offset: int
    limit: int | None
    next_offset: int | None = None
    partial: bool = False
    warnings: list[str] = Field(default_factory=list)


class CitationRequest(BaseModel):
    """Select literal evidence, optionally pinned to its revision and occurrence."""

    model_config = ConfigDict(extra="forbid")

    span: str = Field(min_length=1, max_length=8192, strict=True)
    start_char: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="Zero-based Unicode character offset in the original Markdown, not a byte offset",
    )
    markdown_sha256: str | None = Field(
        default=None,
        strict=True,
        min_length=64,
        max_length=64,
        pattern=r"^[a-fA-F0-9]{64}$",
        description="Expected SHA-256 of the original UTF-8 Markdown; a mismatch returns 409",
    )


class JobSearchRequest(BaseModel):
    """Lexical, vector, or hybrid search across stored, owned Markdown.

    Whitespace-separated terms are AND-combined; quoted phrases match literal
    substrings. Results are ranked by matching-term density. Provenance comments,
    generated link appendices and link destinations are excluded from matching.
    """

    query: str = Field(..., min_length=1, max_length=512)
    mode: Literal["lexical", "vector", "hybrid"] = "lexical"
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Embedding backend; defaults to the configured capture backend for semantic search",
    )
    job_id: str | None = Field(default=None, description="Search one owned capture only")
    crawl_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Search completed captures belonging to this owned crawl; intersects other filters",
    )
    distinct_revisions: bool = Field(
        default=False,
        description="Group hits from the same URL and exact Markdown revision before ranking. "
        "Total matched still counts all eligible hits before grouping.",
    )
    state: str | None = Field(
        default=None,
        description="State filter; defaults to DONE for vector/hybrid, any for lexical",
    )
    limit: int = Field(default=25, ge=1, le=200)
    cursor: str | None = Field(default=None, min_length=1, max_length=160)
    rank_window: int | None = Field(
        default=None,
        ge=200,
        le=2000,
        description="Optional fixed rank budget per tier across all pages, from 200 to 2000.",
    )
    url_contains: str | None = None
    tag: str | None = None
    context_chars: int = Field(default=80, ge=0, le=400)

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Search query must contain text")
        return value


class JobSearchHit(BaseModel):
    """A verbatim excerpt and its offsets in a particular captured document."""

    job_id: str
    url: str
    state: str
    matched_line: str
    line_number: int
    score: float = Field(ge=0.0, description="Higher is better; density-based")
    quote: str = Field(default="", description="Exact excerpt from the captured Markdown")
    markdown_sha256: str = Field(default="", description="SHA-256 of the captured UTF-8 Markdown")
    match_start: int = Field(default=0, ge=0, description="Excerpt start character offset")
    match_end: int = Field(default=0, ge=0, description="Excerpt end character offset (exclusive)")


class JobSearchResponse(BaseModel):
    """Complete corpus scan counts and the highest-ranked requested results."""

    query: str
    matches: list[JobSearchHit]
    total_scanned: int
    returned: int
    total_matched: int = Field(default=0, ge=0)
    unreadable: int = Field(default=0, ge=0, description="Runs with absent or unreadable Markdown")
    oversized: int = Field(
        default=0, ge=0, description="Unreadable runs exceeding the 4 MiB source limit"
    )
    next_cursor: str | None = None
    rank_window_exhausted: bool = False


class EmbeddingTextRequest(BaseModel):
    """Request for POST /embeddings/text.

    Returns a deterministic 1536-dim float32 vector computed from the input
    text without shipping a model. Useful for agents that want to score
    candidate queries against a job's stored embeddings.
    """

    text: str = Field(..., min_length=1, max_length=20_000, description="Text to embed")
    model: str = Field(
        default="hash-bucket-v1",
        description=(
            "Embedder to use. Only 'hash-bucket-v1' is built-in; this is a "
            "hash-bucketed projection that gives a stable 1536-dim vector "
            "without any model weights. Agents that bring their own embedder "
            "should call /jobs/{id}/embeddings/search directly with the vector."
        ),
    )


class EmbeddingTextResponse(BaseModel):
    """Response for POST /embeddings/text."""

    model: str
    dim: int
    vector: list[float]
    text_chars: int


class Slosummary(BaseModel):
    """Per-category SLO summary, returned by /metrics/slo.json + /jobs/{id}/slo."""

    p50_total_ms: int | None = None
    p95_total_ms: int | None = None
    p50_capture_ms: int | None = None
    p95_capture_ms: int | None = None
    p50_ocr_ms: int | None = None
    p95_ocr_ms: int | None = None
    budget_ms: int | None = None
    budget_breaches: int = 0
    status: str = "unknown"
    count: int = 0


class JobTagMultiRequest(BaseModel):
    """Request to append multiple tags to a job in one call."""

    tags: list[str] = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Tags to append (deduplicated + sorted on persist).",
    )


class JobTagDeleteResponse(BaseModel):
    """Response for DELETE /jobs/{id}/tag/{tag}."""

    job_id: str
    removed: bool
    tags: list[str] = Field(default_factory=list)


class BatchStatusRequest(BaseModel):
    """Request for POST /jobs/batch/status."""

    job_ids: list[str] = Field(..., min_length=1, max_length=500)


class BatchStatusItem(BaseModel):
    """Compact status record for a single job in a batch status query."""

    job_id: str
    state: str
    cache_hit: bool = False
    url: str = ""
    progress: dict[str, int] | None = None
    error: str | None = None
    tags: list[str] = Field(default_factory=list)


class BatchStatusResponse(BaseModel):
    """Response for POST /jobs/batch/status."""

    count: int
    statuses: list[BatchStatusItem]


class BundleImportResponse(BaseModel):
    """A verified archive restored as a new, independently owned capture."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_name: Literal["mdwb.bundle-import.v1"] = Field(
        default="mdwb.bundle-import.v1", alias="schema"
    )
    job_id: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=8192)
    state: Literal["DONE"] = "DONE"
    bundle_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_job_id: str | None = Field(default=None, max_length=128)
    imported_at: datetime
    restored_files: int = Field(ge=1, le=8192, strict=True)
    tiles_verified: int = Field(ge=0, le=4096, strict=True)
    reused: bool = False
    partial: bool = False
    warnings: list[str] = Field(default_factory=list, max_length=200)


class JobArtifactsFile(BaseModel):
    """Single file inside /jobs/{id}/artifacts."""

    path: str
    url: str = ""
    absolute: str
    size: int
    sha256: str | None = None
    kind: str


class JobArtifactsResponse(BaseModel):
    """Response for GET /jobs/{id}/artifacts."""

    job_id: str
    artifact_root: str
    file_count: int
    total_bytes: int
    offset: int = 0
    limit: int = 200
    has_more: bool = False
    cache_hit: bool = False
    cache_source_job_id: str | None = None
    shared_with_job_ids: list[str] = Field(default_factory=list)
    purge_at: str | None = None
    files: list[JobArtifactsFile]
    synthetic: dict[str, str]


class JobLinksResponse(BaseModel):
    """Per-source link breakdown for GET /jobs/{id}/links."""

    job_id: str
    by_source: dict[str, list[dict]] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    total: int
    anchors: list[dict] = Field(default_factory=list)


LinkSource = Literal["dom", "ocr", "pdf", "both", "other"]


class NavigationLink(BaseModel):
    """A stored link identified by its position in the unfiltered snapshot."""

    index: int = Field(ge=0, strict=True)
    href: str
    text: str | None = None
    source: LinkSource
    pdf_pages: list[int] = Field(default_factory=list, exclude_if=lambda pages: not pages)
    target_url: str | None = None


class LinkPage(BaseModel):
    """A filtered slice with stable absolute link indices for subsequent navigation."""

    job_id: str
    url: str
    links_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    offset: int = Field(ge=0, strict=True)
    limit: int = Field(ge=1, le=100, strict=True)
    total: int = Field(ge=0, strict=True)
    next_offset: int | None = Field(default=None, ge=0, strict=True)
    links: list[NavigationLink] = Field(max_length=100)
    partial: bool = False
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_page(self) -> LinkPage:
        size = min(self.limit, max(0, self.total - self.offset))
        if len(self.links) != size:
            raise ValueError("Link count does not match the requested page")
        after = self.offset + size
        if self.next_offset != (after if after < self.total else None):
            raise ValueError("Link continuation does not match the filtered total")
        previous = self.offset - 1
        for link in self.links:
            if link.index <= previous:
                raise ValueError("Absolute link indices must preserve source order")
            previous = link.index
        return self


class JobEventsJsonResponse(BaseModel):
    """Single-shot JSON dump of the event log."""

    job_id: str
    count: int
    events: list[dict] = Field(default_factory=list)


class JobShareResponse(BaseModel):
    """Response for POST /jobs/{id}/share."""

    job_id: str
    token: str
    expires_at: str
    share_url: str


class JobSharePublicResponse(BaseModel):
    """Public view of a job accessible via a share token (no API key needed).

    Mirrors a subset of JobSnapshotResponse so an external agent can use a
    shared run without enrolling in the host system.
    """

    job_id: str
    url: str
    state: str
    cache_hit: bool = False
    profile_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    created_at: str | None = None
    finished_at: str | None = None
    manifest: dict[str, Any] | None = None
    share_expires_at: str | None = None


class EmbeddingStoreRequest(BaseModel):
    """Request for POST /jobs/{id}/embeddings/store."""

    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Embedding backend; omitted uses the configured capture/search backend",
    )
    sections: list[str] | None = Field(
        default=None,
        description=(
            "Override embedding inputs without captured-source bindings. By default, "
            "reindex canonical result.md with exact revision and section offsets."
        ),
    )
    replace: bool = Field(
        default=False,
        description="If true, drop existing embeddings before re-storing",
    )


class EmbeddingStoreResponse(BaseModel):
    """Response for POST /jobs/{id}/embeddings/store."""

    job_id: str
    model: str
    stored: int
    replaced: int
    dim: int


class EmbeddingRebuildRequest(BaseModel):
    """Rebuild one bounded page of an explicitly selected owned capture collection."""

    model_config = ConfigDict(extra="forbid")

    job_id: str | None = Field(default=None, min_length=1, max_length=128)
    crawl_id: str | None = Field(default=None, min_length=1, max_length=128)
    all: bool = Field(
        default=False, strict=True, description="Select this owner's completed captures"
    )
    model: str | None = Field(default=None, min_length=1, max_length=128)
    limit: int = Field(default=1, ge=1, le=5, strict=True)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)

    @field_validator("job_id", "crawl_id", "model", "cursor")
    @classmethod
    def _nonblank(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not value:
                raise ValueError("Rebuild identifiers and cursor must not be blank")
        return value

    @model_validator(mode="after")
    def _one_scope(self) -> EmbeddingRebuildRequest:
        if sum((self.job_id is not None, self.crawl_id is not None, self.all)) != 1:
            raise ValueError("Select exactly one job_id, crawl_id, or all=true")
        return self


class EmbeddingRebuildItem(BaseModel):
    job_id: str = Field(min_length=1)
    url: str
    model: str = Field(min_length=1)
    status: Literal["rebuilt", "failed"]
    markdown_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    stored: int = Field(default=0, ge=0)
    replaced: int = Field(default=0, ge=0)
    error_code: str | None = None
    error: str | None = None

    @model_validator(mode="after")
    def _rebuilt_source(self) -> EmbeddingRebuildItem:
        if self.status == "rebuilt" and (
            self.markdown_sha256 is None or self.error_code is not None or self.error is not None
        ):
            raise ValueError("A rebuilt index requires its source revision and no failure")
        return self


class EmbeddingRebuildResponse(BaseModel):
    """Per-capture outcomes; continuation never automatically runs another page."""

    model: str = Field(min_length=1)
    items: list[EmbeddingRebuildItem] = Field(default_factory=list, max_length=5)
    next_cursor: str | None = None


class SourceIndexRebuildRequest(BaseModel):
    """Rebuild local source indexes for one bounded page of owned captures."""

    model_config = ConfigDict(extra="forbid")

    job_id: str | None = Field(default=None, min_length=1, max_length=128)
    crawl_id: str | None = Field(default=None, min_length=1, max_length=128)
    all: bool = Field(
        default=False, strict=True, description="Select this owner's completed captures"
    )
    limit: int = Field(default=1, ge=1, le=5, strict=True)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)

    @field_validator("job_id", "crawl_id", "cursor")
    @classmethod
    def _nonblank(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not value:
                raise ValueError("Rebuild identifiers and cursor must not be blank")
        return value

    @model_validator(mode="after")
    def _one_scope(self) -> SourceIndexRebuildRequest:
        if sum((self.job_id is not None, self.crawl_id is not None, self.all)) != 1:
            raise ValueError("Select exactly one job_id, crawl_id, or all=true")
        return self


class SourceIndexRebuildItem(BaseModel):
    job_id: str = Field(min_length=1)
    url: str
    version: int = Field(ge=1, strict=True)
    status: Literal["rebuilt", "failed"]
    markdown_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    stored: int = Field(default=0, ge=0, strict=True)
    error_code: str | None = None
    error: str | None = None

    @model_validator(mode="after")
    def _rebuilt_source(self) -> SourceIndexRebuildItem:
        if self.status == "rebuilt" and (
            self.markdown_sha256 is None or self.error_code is not None or self.error is not None
        ):
            raise ValueError("A rebuilt source index requires its source revision and no failure")
        return self


class SourceIndexRebuildResponse(BaseModel):
    """Local, provider-independent rebuild results and an explicit continuation."""

    version: int = Field(ge=1, strict=True)
    items: list[SourceIndexRebuildItem] = Field(default_factory=list, max_length=5)
    next_cursor: str | None = None


class JobTocResponse(BaseModel):
    """Response for GET /jobs/{id}/toc — text-only table of contents."""

    job_id: str
    url: str
    markdown_sha256: str | None = None
    sections: list["TocEntry"] = Field(default_factory=list)
    outbound_links: list[str] = Field(default_factory=list, max_length=200)
    total_outbound_links: int = Field(
        default=0,
        ge=0,
        description="All outbound links; `outbound_links` has the first `max_links`",
    )


class TocEntry(SectionLocation):
    """Single heading in a TOC."""

    body_chars: int = 0


# "7 Conclusion", "3.2. Attention", "§ 107. Fair use", "Appendix A: Setup", "Part IV – Results"
_HEADING_NUMBER = re.compile(
    r"(?:(?i:appendix|chapter|section|part)\s+|§\s*)?"
    r"(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*|[IVXLC]+)(?:[.):]|\s*[-–—])?\s+(?=\S)"
)


def heading_matches(heading: str, wanted: str) -> bool:
    """Whether a heading is the wanted text with a number in front, which a reader may leave out."""
    number = _HEADING_NUMBER.match(heading)
    return bool(number) and heading[number.end() :].casefold() == wanted.casefold()


class ExtractedSourceSpan(BaseModel):
    """One exact visible quotation in the original, revision-bound result.md."""

    quote: str = Field(min_length=1, max_length=8192)
    start_char: int = Field(ge=0, strict=True, description="Inclusive Unicode character offset")
    end_char: int = Field(gt=0, strict=True, description="Exclusive Unicode character offset")
    source_line: int = Field(ge=1, strict=True)

    @model_validator(mode="after")
    def matching_span_length(self) -> ExtractedSourceSpan:
        if self.end_char - self.start_char != len(self.quote):
            raise ValueError("Source offsets must cover the exact quotation")
        return self


class ArticleReadRequest(BaseModel):
    """Page through the visible text of one Markdown revision, in source order."""

    model_config = ConfigDict(extra="forbid")
    start_char: int = Field(default=0, ge=0, strict=True)
    max_chars: int = Field(default=4096, ge=1, le=8192, strict=True)
    markdown_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")


class ArticleReadSpan(ExtractedSourceSpan):
    tile_index: int | None = Field(
        default=None, ge=0, description="Source marker hint; /cite verifies the PNG"
    )


ARTICLE_READ_MAX_SPANS = 64


class ArticleReadPage(BaseModel):
    job_id: str
    url: str
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_chars: int = Field(
        ge=0, description="Length of the complete stored Markdown in Unicode characters"
    )
    start_char: int = Field(ge=0, strict=True)
    max_chars: int = Field(ge=1, le=8192, strict=True)
    spans: list[ArticleReadSpan] = Field(default_factory=list, max_length=ARTICLE_READ_MAX_SPANS)
    next_start_char: int | None = Field(default=None, ge=0, strict=True)
    partial: bool = False
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_page_bounds(self) -> ArticleReadPage:
        end = self.start_char
        returned = 0
        for span in self.spans:
            if span.start_char < end or span.end_char > self.source_chars:
                raise ValueError("Read spans must follow source order within the Markdown revision")
            end = span.end_char
            returned += len(span.quote)
        if returned > self.max_chars:
            raise ValueError("Read spans exceed the requested character budget")
        if self.next_start_char is not None and (
            not self.spans or not end <= self.next_start_char < self.source_chars
        ):
            raise ValueError("Reading continuation must advance within this Markdown revision")
        return self


class FindRequest(BaseModel):
    """Find literal non-overlapping occurrences in a single captured Markdown revision."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=512)
    case_sensitive: bool = False
    start_char: int = Field(default=0, ge=0)
    limit: int = Field(default=25, ge=1, le=100)
    context_chars: int = Field(default=80, ge=0, le=400)
    markdown_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")

    @field_validator("query")
    @classmethod
    def require_visible_query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Find requires a nonblank literal query")
        return value


class FindMatch(ExtractedSourceSpan):
    """Exact occurrence plus context from the same visible source region."""

    context: str
    context_start: int = Field(ge=0)
    tile_index: int | None = Field(
        default=None, ge=0, description="Tile marker hint; /cite verifies the PNG"
    )

    @model_validator(mode="after")
    def quote_within_context(self) -> FindMatch:
        relative = self.start_char - self.context_start
        if relative < 0 or self.context[relative : relative + len(self.quote)] != self.quote:
            raise ValueError(
                "Find context must contain this exact quotation at its reported offset"
            )
        return self


class FindResponse(BaseModel):
    job_id: str
    url: str
    query: str
    case_sensitive: bool
    start_char: int = Field(ge=0)
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    matches: list[FindMatch] = Field(default_factory=list)
    next_start_char: int | None = Field(default=None, ge=0)
    partial: bool = False
    warnings: list[str] = Field(default_factory=list)


class GroundedText(BaseModel):
    """Display text with separate citeable spans around hidden Markdown metadata."""

    text: str = Field(min_length=1)
    spans: list[ExtractedSourceSpan] = Field(min_length=1)


class JobSummaryResponse(BaseModel):
    """First visible article sentences, with exact source bindings; no generated claims."""

    job_id: str
    url: str
    summary: str
    section_count: int
    char_count: int
    outbound_link_count: int
    embedding_model: str | None = None
    generated_at: str
    method: Literal["extractive-first-sentences"] = "extractive-first-sentences"
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    sources: list[GroundedText] = Field(default_factory=list)
    partial: bool = False
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def matching_summary_sources(self) -> JobSummaryResponse:
        if self.summary != " ".join(source.text for source in self.sources):
            raise ValueError("Every summary sentence must have its source bindings")
        return self


class JobTodosResponse(BaseModel):
    """Unfinished tasks explicitly marked in the captured source, never invented."""

    job_id: str
    url: str
    todos: list[str] = Field(default_factory=list)
    method: Literal["source-task-extraction"] = "source-task-extraction"
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    sources: list[GroundedText] = Field(default_factory=list)
    partial: bool = False
    warnings: list[str] = Field(default_factory=list)
    generated_at: str

    @model_validator(mode="after")
    def matching_todo_sources(self) -> JobTodosResponse:
        if self.todos != [source.text for source in self.sources]:
            raise ValueError("Every task must have its source bindings")
        return self


class JobSearchTextRequest(BaseModel):
    """Alias of JobSearchRequest — kept for /jobs/search/text clarity."""

    query: str = Field(..., min_length=1, max_length=512)
    job_id: str | None = None
    crawl_id: str | None = Field(default=None, min_length=1, max_length=128)
    distinct_revisions: bool = False
    state: str | None = Field(default=None)
    limit: int = Field(default=25, ge=1, le=200)
    cursor: str | None = Field(default=None, min_length=1, max_length=160)
    rank_window: int | None = Field(default=None, ge=200, le=2000)
    url_contains: str | None = None
    tag: str | None = None
    context_chars: int = Field(default=80, ge=0, le=400)


class EmbeddingBatchRequest(BaseModel):
    """Request for POST /embeddings/text/batch."""

    texts: list[str] = Field(..., min_length=1, max_length=200)
    model: str = Field(default="hash-bucket-v1")


class EmbeddingBatchItem(BaseModel):
    """Single embedding result."""

    text: str
    dim: int
    vector: list[float]


class EmbeddingBatchResponse(BaseModel):
    """Response for POST /embeddings/text/batch."""

    model: str
    dim: int
    count: int
    vectors: list[EmbeddingBatchItem]


class JobCountsResponse(BaseModel):
    """Response for GET /metrics/job-counts."""

    total: int
    by_state: dict[str, int]
    by_issue: dict[str, int]
    by_day: dict[str, int]  # ISO date -> count (last 30 days)
    generated_at: str


class EmbedderStatsResponse(BaseModel):
    """Response for GET /metrics/embedders."""

    available: list[str]
    default: str
    counts: dict[str, int] = Field(
        default_factory=dict,
        description="Per-model usage count (looked up from the manifest.embedding_model field).",
    )


class JobReprocessRequest(_PriorityRequest):
    """OCR-only overrides for a new job using an existing captured source."""

    model_config = ConfigDict(extra="forbid", strict=True)
    priority: CapturePriority | None = Field(
        default=None,
        description="Queue override; omitted or null inherits the source request",
    )

    ocr_policy: OCRPolicyId | None = Field(
        default=None,
        description="OCR policy override; omitted or null inherits the source request.",
    )
    semantic_post_enabled: bool | None = Field(
        default=None,
        description="Override semantic post-processing; false disables it, omitted or null inherits.",
    )
    semantic_post_max_chars: int | None = Field(
        default=None,
        ge=1,
        le=200_000,
        description="Semantic post-processing character limit; omitted or null inherits.",
    )


class JobReprocessResponse(BaseModel):
    """Admission receipt for OCR processing of verified, frozen browser evidence."""

    original_job_id: str
    new_job_id: str
    url: str
    state: str
    source_checkpoint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class JobReplayRequest(_PriorityRequest):
    """Request for POST /jobs/{id}/replay — re-emit as a fresh run."""

    model_config = ConfigDict(extra="forbid")
    reuse_cache: bool = True
    profile_id: ProfileId | None = None
    ocr_policy: OCRPolicyId | None = None
    priority: CapturePriority | None = Field(
        default=None,
        description="Queue override; omitted or null inherits the source request",
    )


class JobReplayResponse(BaseModel):
    """Response for POST /jobs/{id}/replay."""

    original_job_id: str
    new_job_id: str
    url: str


class JobDeleteResponse(BaseModel):
    """Response for DELETE /jobs/{id}."""

    job_id: str
    deleted: bool
    dry_run: bool = False
    artifacts_removed: int
    bytes_freed: int
    candidate_files: int = 0
    candidate_bytes: int = 0
    inventory_complete: bool = True
    shared_with_job_ids: list[str] = Field(default_factory=list)
    artifacts_preserved: bool = True
    purge_at: str | None = None


class JobSectionsResponse(BaseModel):
    """Response for GET /jobs/{id}/sections — flat list of headings + anchors."""

    job_id: str
    url: str
    markdown_sha256: str | None = None
    sections: list["TocEntry"] = Field(default_factory=list)
    total_chars: int


class ExtractedLink(BaseModel):
    """One outbound link from /jobs/{id}/extract."""

    href: str
    text: str | None = None
    title: str | None = None
    source: str | None = None


class ExtractedTable(BaseModel):
    """One table block from /jobs/{id}/extract."""

    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)
    source_line: int | None = None
    total_rows: int = Field(default_factory=lambda data: len(data["rows"]), ge=0)

    @computed_field
    @property
    def rows_truncated(self) -> bool:
        return self.total_rows > len(self.rows)

    @computed_field
    @property
    def next_offset(self) -> int | None:
        return len(self.rows) if self.rows_truncated else None


class TableCell(BaseModel):
    """Displayed cell content and its exact, individually citeable Markdown spans."""

    text: str
    spans: list[ExtractedSourceSpan] = Field(default_factory=list)


class TablePage(BaseModel):
    """One page of body rows. Empty cells retain their column position."""

    job_id: str
    url: str
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    table_index: int = Field(ge=0)
    source_line: int = Field(ge=1)
    headers: list[TableCell]
    rows: list[list[TableCell]] = Field(default_factory=list)
    offset: int = Field(ge=0)
    total_rows: int = Field(ge=0)
    next_offset: int | None = None


class ExtractedCodeBlock(BaseModel):
    """One code block from /jobs/{id}/extract or /jobs/{id}/code."""

    language: str | None = None
    content: str
    source_line: int | None = None
    total_chars: int = Field(default_factory=lambda data: len(data["content"]), ge=0)

    @computed_field
    @property
    def content_truncated(self) -> bool:
        return self.total_chars > len(self.content)


class CodePage(BaseModel):
    """One page of whole code blocks in source order."""

    job_id: str
    url: str
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=200)
    total_code_blocks: int = Field(ge=0)
    code_blocks: list[ExtractedCodeBlock] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def valid_page(self) -> CodePage:
        if len(self.code_blocks) != min(self.limit, max(0, self.total_code_blocks - self.offset)):
            raise ValueError("Code page must contain the requested slice of its block count")
        if any(block.content_truncated for block in self.code_blocks):
            raise ValueError("Code page must contain whole blocks")
        return self

    @computed_field
    @property
    def next_offset(self) -> int | None:
        next_offset = self.offset + len(self.code_blocks)
        return next_offset if next_offset < self.total_code_blocks else None


class ExtractedValue(BaseModel):
    """Literal numeric or date expression in the captured Markdown."""

    kind: Literal["number", "date"]
    text: str
    source_line: int
    start_char: int = Field(ge=0, description="Inclusive Unicode character offset in result.md")
    end_char: int = Field(gt=0, description="Exclusive Unicode character offset in result.md")


class ValuePage(BaseModel):
    """One bounded page of visible numeric/date occurrences in source order."""

    job_id: str
    url: str
    markdown_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    kind: Literal["number", "date"] | None = None
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=200)
    total_values: int = Field(ge=0)
    values: list[ExtractedValue] = Field(default_factory=list, max_length=200)
    partial: bool = False
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_page(self) -> ValuePage:
        expected = min(self.limit, max(0, self.total_values - self.offset))
        if len(self.values) != expected:
            raise ValueError("Value page must contain the requested slice of its occurrence count")
        previous_end = 0
        for value in self.values:
            if self.kind is not None and value.kind != self.kind:
                raise ValueError("Value page contains an occurrence outside its kind filter")
            if (
                not value.text
                or value.source_line < 1
                or value.end_char != value.start_char + len(value.text)
                or value.start_char < previous_end
            ):
                raise ValueError("Value occurrences must have exact, ordered source spans")
            previous_end = value.end_char
        return self

    @computed_field
    @property
    def next_offset(self) -> int | None:
        next_offset = self.offset + len(self.values)
        return next_offset if next_offset < self.total_values else None


class ExtractResponse(BaseModel):
    """Response for GET /jobs/{id}/extract."""

    job_id: str
    url: str
    links: list[ExtractedLink] = Field(default_factory=list)
    total_links: int = Field(
        default=0, ge=0, description="All links of the page; `links` has the first 200"
    )
    tables: list[ExtractedTable] = Field(default_factory=list)
    total_tables: int = 0
    table_preview_rows: int | None = Field(default=None, ge=0, le=200)
    code_blocks: list[ExtractedCodeBlock] = Field(default_factory=list)
    total_code_blocks: int = 0
    markdown_sha256: str | None = Field(default=None, description="Revision of result.md")
    values: list[ExtractedValue] = Field(default_factory=list)
    values_truncated: bool = False


class LinkLookupResponse(BaseModel):
    """Response for GET /jobs/{id}/links/{query} — fuzzy lookup by text/anchor."""

    job_id: str
    query: str
    matches: list[ExtractedLink] = Field(default_factory=list)


class AdminStatsResponse(BaseModel):
    """Response for GET /admin/stats — per-day time series (last 90 days)."""

    total: int
    by_state: dict[str, int]
    by_day: dict[str, int]  # ISO date -> count
    embedder_default: str
    embedder_counts: dict[str, int]
    cache_hits: int
    generated_at: str


class AdminPruneRequest(BaseModel):
    """Request for POST /admin/jobs/prune."""

    older_than_days: int = Field(
        ..., ge=1, le=365, description="Delete DONE/FAILED jobs older than N days"
    )
    state: str | None = Field(default=None, description="Restrict to a given state")
    dry_run: bool = Field(
        default=True, description="If true, just count candidates without deleting"
    )


class AdminPruneResponse(BaseModel):
    """Response for POST /admin/jobs/prune."""

    candidates: int
    deleted: int
    dry_run: bool
    cutoff: str
    candidate_job_ids: list[str] = Field(default_factory=list)
    shared_protected_job_ids: list[str] = Field(default_factory=list)


class AdminCacheClearResponse(BaseModel):
    """Response for POST /admin/cache/clear."""

    cache_name: str
    cleared_entries: int
    cleared_at: str


class HeadingBodyResponse(TocEntry):
    """Response for GET /jobs/{id}/headings/{heading} — full body + sub-sections for a heading."""

    job_id: str
    url: str
    markdown_sha256: str | None = None
    match_count: int = Field(default=1, ge=1)
    body: str
    subsections: list["TocEntry"] = Field(default_factory=list)
    outbound_links: list[str] = Field(default_factory=list, max_length=200)


class FollowResponse(BaseModel):
    """Response for GET /jobs/{id}/follow?anchor=… — resolve an in-page anchor to its link target."""

    job_id: str
    anchor: str
    markdown_sha256: str | None = None
    resolved_href: str | None = None
    resolved_text: str | None = None
    candidates: list[str] = Field(
        default_factory=list, description="Other in-page anchors that may match"
    )


class ExportMdQuery(BaseModel):
    """Query for /jobs/{id}/export.md — controls streaming behavior."""

    max_chars: int | None = Field(default=None, ge=1, le=2_000_000)
    strip_provenance: bool = Field(
        default=True, description="Remove '<!-- source: ... -->' comments"
    )


class ExportMdResponse(BaseModel):
    """Single-shot response for /jobs/{id}/export.md (non-streaming variant)."""

    job_id: str
    char_count: int
    truncated: bool
    markdown: str


class BatchQueryRequest(BaseModel):
    """Request for POST /jobs/{id}/queries — answer multiple queries in one call."""

    queries: list[str] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="Each query is one of: 'sections' | 'links' | 'headings' | 'summary' | 'toc'",
    )


class BatchQueryResponse(BaseModel):
    """Response for POST /jobs/{id}/queries."""

    job_id: str
    results: dict[str, Any] = Field(
        default_factory=dict,
        description="Map of query name -> answer payload (each answer is a typed Pydantic model).",
    )


class CacheMetricsResponse(BaseModel):
    """Response for GET /metrics/cache."""

    cache_name: str
    entries: int
    hit_rate: float = Field(ge=0.0, le=1.0, description="Hits / (Hits + Misses)")
    hits: int
    misses: int
    ttl_seconds: int | None = None
    enabled: bool


class QueueMetricsResponse(BaseModel):
    """Response for GET /metrics/queue."""

    by_state: dict[str, int]
    watchdog_running: bool
    watchdog_uptime_seconds: float | None = None
    last_run_at: str | None = None
    in_flight: int
    total_completed: int
