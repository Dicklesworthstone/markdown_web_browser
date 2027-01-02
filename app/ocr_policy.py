"""Deterministic OCR autopilot policy engine."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from app import bundled_path
from app.tiler import _require_pyvips
from app.worker_capacity import SharedResourceCapacity, async_capacity_slot

if TYPE_CHECKING:
    from app.settings import Settings
    from app.tesseract import Script


class OCRModelPolicy(BaseModel):
    """Executable limits from the project's declared model inventory."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    key: str
    provider: str
    display_name: str
    long_side_px: int = Field(gt=0, le=16384)
    fp8_preferred: bool
    max_tiles_in_flight: int = Field(gt=0)
    prompt_template: str
    disabled: bool = False
    notes: str = ""
    refs: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)


@lru_cache(maxsize=4)
def load_model_policies(
    path: Path = bundled_path("docs") / "models.yaml",
) -> tuple[OCRModelPolicy, ...]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not payload:
        raise ValueError("Model policies must be a nonempty mapping")
    policies = []
    names: set[str] = set()
    for key, values in payload.items():
        if not isinstance(key, str) or not isinstance(values, dict):
            raise ValueError("Each model policy must have a string key and object definition")
        policy = OCRModelPolicy.model_validate({**values, "key": key})
        for name in [key, *policy.aliases]:
            if name.casefold() in names:
                raise ValueError(f"Duplicate model policy name: {name}")
            names.add(name.casefold())
        policies.append(policy)
    return tuple(policies)


def resolve_model_policy(name: str) -> OCRModelPolicy:
    for policy in load_model_policies():
        if name.casefold() in {value.casefold() for value in [policy.key, *policy.aliases]}:
            if policy.disabled:
                raise ValueError(f"OCR policy {policy.key} is disabled")
            native_remote = policy.provider in {"openai", "anthropic", "gemini"}
            local_templates = {"focr": "focr-native", "tesseract": "tesseract-tsv"}
            expected_prompt = local_templates.get(policy.key, "olmocr_v4")
            if policy.prompt_template != expected_prompt and not (
                policy.key not in local_templates
                and native_remote
                and policy.prompt_template == "generic_ocr"
            ):
                raise ValueError(f"OCR prompt {policy.prompt_template} is not implemented")
            return policy
    raise ValueError(f"Unknown OCR policy: {name}")


def validate_ocr_policy(name: str) -> str:
    resolve_model_policy(name)
    return name


def settings_for_policy(settings: Settings, name: str | None) -> Settings:
    if name is None:
        return settings
    policy = resolve_model_policy(name)
    if settings.ocr.local_engine and policy.key != settings.ocr.backend:
        raise ValueError(
            f"The server is configured for local {settings.ocr.backend} captures only; "
            "MDWB_OCR_BACKEND=auto allows other engines"
        )
    if policy.key == "tesseract":
        return replace(settings, ocr=settings.ocr.for_tesseract())
    if policy.key == "focr":
        return replace(settings, ocr=settings.ocr.for_focr())
    limit = min(settings.ocr.max_concurrency, policy.max_tiles_in_flight)
    return replace(
        settings,
        ocr=replace(
            settings.ocr,
            model=policy.key,
            use_fp8=policy.fp8_preferred,
            min_concurrency=min(settings.ocr.min_concurrency, limit),
            max_concurrency=limit,
            remote_provider=(
                policy.provider if policy.provider in {"openai", "anthropic", "gemini"} else None
            ),
        ),
    )


def _middle(png: bytes) -> bytes:
    """The middle third of a page: enough to tell its language, and read three times as fast."""
    image = _require_pyvips().Image.new_from_buffer(png, "")
    third = max(1, image.height // 3)
    return image.crop(0, (image.height - third) // 2, image.width, third).pngsave_buffer()


async def _scripts_of_scan(pictures: Sequence[bytes], settings: Settings) -> list[Script]:
    """What the pages of a scan are written in. Up to four of them tell it."""
    some = min(4, len(pictures))
    pages = [pictures[(2 * number + 1) * len(pictures) // (2 * some)] for number in range(some)]
    parts = await asyncio.gather(*(asyncio.to_thread(_middle, page) for page in pages))
    return await _scripts_of_pictures(parts, settings) or await _scripts_of_pictures(
        pages, settings
    )


async def _scripts_of_pictures(
    pictures: Sequence[bytes], settings: Settings, parts: Sequence[float] = ()
) -> list[Script]:
    """Tesseract guesses the script of each. Then one is read, and its words tell the language.

    With ``parts``, the pictures have only lines that were hard to read, and these parts of the
    document's text. Formulas and drawings are also hard to read, so the guess has to fit better.
    """
    from app.tesseract import (
        LEAST_CERTAINTY,
        SCRIPT_LANGUAGES,
        TesseractError,
        certainty,
        guess_script,
        language_for_page,
        recognize_tile,
        recognized_text,
        scripts_of,
        unsure_lines,
    )

    ocr = settings.ocr
    capacity = SharedResourceCapacity(
        settings.storage.db_path, ocr.global_max_concurrency, resource="ocr"
    )
    executable, seconds = ocr.tesseract_executable, ocr.tesseract_timeout_seconds

    async def guess(png: bytes) -> tuple[float, list[str]]:
        async with async_capacity_slot(capacity) as slot:
            try:
                return await guess_script(
                    png,
                    executable=executable,
                    timeout_seconds=seconds,
                    inherited_fds=slot.inherited_fds,
                )
            except TesseractError:
                return 0.0, []  # An empty page, a drawing, or nothing installed for this.

    guesses = await asyncio.gather(*map(guess, pictures))
    votes = Counter(script for _, names in guesses for script in names if script != "Latin")
    if parts and not votes:
        return []
    _, _, best = max(
        (max((votes[script] for script in names), default=0), sure, number)
        for number, (sure, names) in enumerate(guesses)
    )
    shares: Counter[str] = Counter()
    for share, (_, names) in zip(parts or [1 / len(pictures)] * len(pictures), guesses):
        shares.update(dict.fromkeys(names, share))
    guessed = [
        (script, shares[script], SCRIPT_LANGUAGES[script][0])
        for script, _ in votes.most_common()
        if script in SCRIPT_LANGUAGES
    ]
    async with async_capacity_slot(capacity) as slot:
        language, unreadable = await language_for_page(
            guessed,
            configured=ocr.tesseract_language,
            executable=executable,
            timeout_seconds=min(seconds, 5),
            inherited_fds=slot.inherited_fds,
        )
        read = await recognize_tile(
            pictures[best],
            executable=executable,
            language=language,
            timeout_seconds=seconds,
            inherited_fds=slot.inherited_fds,
            include_layout=True,
        )
    scripts = scripts_of(recognized_text(read.markdown), None)
    if parts:
        names = guesses[best][1]
        scripts = [entry for entry in scripts if entry[0] in names]
        unsure, _ = unsure_lines(read.layout)
        # In 22 documents with another script, at most 46 % of these lines stayed unsure, and at
        # least half of the letters were in it. In 15 wrong guesses, over 60 % or under 30 %.
        if unsure > 0.6 or sum(share for _, share, _ in scripts) < 0.4:
            return [
                (script, share, language)
                for script, share, language in unreadable
                if script in names and share >= 0.03 and unsure >= 0.9
            ]
        scripts = [
            (script, share * shares[script], language) for script, share, language in scripts
        ]
    elif certainty([read.layout]) < LEAST_CERTAINTY:
        return unreadable  # If there are none, the guess was wrong.
    # Read with both, a text in one kind of Chinese characters gets some of the other.
    chinese = [script for script in scripts if script[0].endswith("Chinese")]
    return [script for script in scripts if script not in chinese[1:]]


async def settings_for_page(
    settings: Settings,
    scripts: list[Script],
    pdf: Sequence[bytes] = (),
    *,
    corrected: bool = False,
) -> tuple[Settings, list[tuple[str, float]]]:
    """Let Tesseract read a page in the languages it is written in, as far as they are installed.

    The pages of a PDF tell them if its text doesn't. Text in a script none of them has comes back
    as Latin gibberish. For each such script also return what to tell the reader, and its share of
    the letters. Wrong accents don't count on a web page, nor in a PDF that is ``corrected`` by
    its own text.
    """
    from app.tesseract import language_for_page

    ocr = settings.ocr
    if ocr.backend != "tesseract":
        return settings, []
    if pdf and not scripts:
        scripts = await _scripts_of_scan(pdf, settings)
    language, unreadable = await language_for_page(
        scripts,
        configured=ocr.tesseract_language,
        executable=ocr.tesseract_executable,
        timeout_seconds=min(ocr.tesseract_timeout_seconds, 5),
    )
    if language != ocr.tesseract_language:
        ocr = replace(ocr, tesseract_language=language).for_tesseract()
    place, it = ("in this PDF", "the PDF") if pdf else ("on this page", "the page")
    failures = []
    for script, share, missing in unreadable:
        if script != "Latin":
            failure = (
                f"{share:.0%} of the letters {place} are {script}, but Tesseract has no language "
                "installed that reads them, so that text is wrong in the result."
            )
        elif pdf and not corrected:
            failure = (
                "The language of this PDF isn't installed for Tesseract, so many words with accents "
                "are wrong in the result."
            )
        else:
            continue
        failures.append(
            (
                f"{failure} Install the language {missing} (Debian and Ubuntu: "
                f"tesseract-ocr-{missing.replace('_', '-')}) and capture {it} again.",
                share,
            )
        )
    return replace(settings, ocr=ocr), failures


async def settings_for_unsure_lines(
    settings: Settings, pages: Sequence[bytes], layouts: Sequence[dict[str, Any] | None]
) -> tuple[Settings, list[tuple[str, float]]]:
    """Add the language of text in another script to those a scan was read in, as settings_for_page.

    Tesseract takes a page with nine paragraphs in English and one in Thai for an English one. The
    lines it was unsure of are in Thai if it is sure of them in that language.
    """
    from app.tesseract import unsure_lines, with_only

    if settings.ocr.backend != "tesseract":
        return settings, []
    found = [
        (*unsure_lines(layout), page)
        for page, layout in zip(pages, layouts, strict=True)
        if layout is not None
    ]
    most = sorted((entry for entry in found if entry[1]), key=lambda entry: -entry[0])[:4]
    if not most:
        return settings, []
    pictures = await asyncio.gather(
        *(asyncio.to_thread(with_only, page, lines) for _, lines, page in most)
    )
    parts = [share / len(found) for share, _, _ in most]
    scripts = await _scripts_of_pictures(pictures, settings, parts)
    return await settings_for_page(settings, scripts, pages) if scripts else (settings, [])


BACKEND_MODE_OPENAI_COMPATIBLE = "openai-compatible"
BACKEND_MODE_MAAS = "maas"

PROMPT_TEMPLATE_OLMOCR_V4 = "olmocr_v4"
PROMPT_TEMPLATE_OLMOCR_V4_YAML = PROMPT_TEMPLATE_OLMOCR_V4
PROMPT_TEMPLATE_GLM_OCR_DEFAULT = "glm_ocr_default"
PROMPT_TEMPLATE_GENERIC_OCR = "generic_ocr"
VALID_PROMPT_TEMPLATES = frozenset(
    {
        PROMPT_TEMPLATE_OLMOCR_V4,
        PROMPT_TEMPLATE_GLM_OCR_DEFAULT,
        PROMPT_TEMPLATE_GENERIC_OCR,
        "focr-native",
        "tesseract-tsv",
    }
)


def resolve_prompt_template(policy_or_model: str | None) -> str:
    """Resolve a prompt template via the origin model-policy loader.

    Unknown names fall back by family so GLM/generic callers keep working
    without a second models.yaml catalog.
    """

    if not policy_or_model:
        return PROMPT_TEMPLATE_OLMOCR_V4
    folded = policy_or_model.casefold()
    for policy in load_model_policies():
        names = [policy.key, *policy.aliases]
        if folded in {value.casefold() for value in names}:
            return policy.prompt_template
    lower = policy_or_model.lower()
    if "glm" in lower:
        return PROMPT_TEMPLATE_GLM_OCR_DEFAULT
    if "got-ocr" in lower or "texthawk" in lower:
        return PROMPT_TEMPLATE_GENERIC_OCR
    return PROMPT_TEMPLATE_OLMOCR_V4


REASON_LOCAL_GPU_PREFERRED = "policy.local.gpu-preferred"
REASON_LOCAL_CPU_FALLBACK = "policy.local.cpu-fallback"
REASON_REMOTE_FALLBACK = "policy.remote.fallback"
REASON_SKIP_UNHEALTHY = "policy.skip.unhealthy"
REASON_REEVAL_TIMER = "policy.reeval.timer"
REASON_REEVAL_FAILURE = "policy.reeval.failure"
REASON_REEVAL_RECOVERED = "policy.reeval.recovered"
REASON_REEVAL_LATENCY = "policy.reeval.latency"
REASON_REEVAL_NOT_REQUIRED = "policy.reeval.not-required"
REASON_REEVAL_SUPPRESSED_COOLDOWN = "policy.reeval.suppressed.cooldown"
REASON_REEVAL_SUPPRESSED_FLAPPING = "policy.reeval.suppressed.flapping"


@dataclass(slots=True, frozen=True)
class OCRBackendCandidate:
    """Candidate backend considered by the autopilot selector."""

    backend_id: str
    backend_mode: str
    hardware_path: str
    healthy: bool | None = None


@dataclass(slots=True, frozen=True)
class OCRPolicyInputs:
    """Input payload used to select an OCR backend deterministically."""

    candidates: tuple[OCRBackendCandidate, ...]


@dataclass(slots=True, frozen=True)
class OCRPolicyDecision:
    """Final OCR backend decision with policy trace metadata."""

    backend_id: str
    backend_mode: str
    hardware_path: str
    fallback_chain: tuple[str, ...]
    reason_codes: tuple[str, ...]
    reevaluate_after_s: int


class OCRRuntimeSignal(str, Enum):
    """Runtime signals that can trigger policy re-evaluation."""

    REQUEST_FAILED = "request_failed"
    BACKEND_UNHEALTHY = "backend_unhealthy"
    BACKEND_RECOVERED = "backend_recovered"
    LATENCY_SPIKE = "latency_spike"
    PERIODIC_TIMER = "periodic_timer"
    NO_CHANGE = "no_change"


@dataclass(slots=True, frozen=True)
class OCRHysteresisSettings:
    """Default anti-flap controls for runtime policy switching."""

    cooldown_seconds: int = 45
    flap_window_seconds: int = 180
    flap_threshold: int = 3


@dataclass(slots=True, frozen=True)
class OCRPolicyRuntimeState:
    """Small state blob for anti-flap suppression accounting."""

    last_switch_ts: float | None = None
    switch_timestamps: tuple[float, ...] = ()
    suppression_count: int = 0
    cooldown_suppression_count: int = 0
    flap_suppression_count: int = 0


@dataclass(slots=True, frozen=True)
class OCRReevaluationContext:
    """Inputs required for deterministic hysteresis/cooldown decisions."""

    now_ts: float
    state: OCRPolicyRuntimeState = field(default_factory=OCRPolicyRuntimeState)
    hysteresis: OCRHysteresisSettings = field(default_factory=OCRHysteresisSettings)


@dataclass(slots=True, frozen=True)
class OCRReevaluationDecision:
    should_reevaluate: bool
    reason_code: str
    state: OCRPolicyRuntimeState
    cooldown_remaining_s: int | None = None
    flap_window_count: int = 0
    hard_failure_bypass: bool = False


def select_ocr_backend(inputs: OCRPolicyInputs) -> OCRPolicyDecision:
    """Select the best backend using explicit GPU/CPU/remote priorities."""

    candidates = list(inputs.candidates)
    if not candidates:
        raise ValueError("OCR policy requires at least one backend candidate")

    reason_codes: list[str] = []
    selected: OCRBackendCandidate | None = None
    for candidate in candidates:
        if candidate.healthy is False:
            reason_codes.append(REASON_SKIP_UNHEALTHY)
            continue
        selected = candidate
        break

    if selected is None:
        selected = candidates[0]
        reason_codes.append(REASON_SKIP_UNHEALTHY)

    if selected.hardware_path == "gpu":
        reason_codes.append(REASON_LOCAL_GPU_PREFERRED)
    elif selected.hardware_path == "cpu":
        reason_codes.append(REASON_LOCAL_CPU_FALLBACK)
    else:
        reason_codes.append(REASON_REMOTE_FALLBACK)

    fallback_chain = tuple(
        candidate.backend_id
        for candidate in candidates
        if candidate.backend_id != selected.backend_id
    )
    # Re-evaluate faster when not on the top-tier local GPU path.
    reevaluate_after_s = 30 if selected.hardware_path != "gpu" else 120

    return OCRPolicyDecision(
        backend_id=selected.backend_id,
        backend_mode=selected.backend_mode,
        hardware_path=selected.hardware_path,
        fallback_chain=fallback_chain,
        reason_codes=tuple(reason_codes),
        reevaluate_after_s=reevaluate_after_s,
    )


def should_reevaluate_policy(
    *,
    signal: OCRRuntimeSignal,
    decision: OCRPolicyDecision,
    context: OCRReevaluationContext | None = None,
) -> OCRReevaluationDecision:
    """Evaluate whether runtime conditions should trigger failover re-selection.

    Hard-failure signals are never blocked by anti-flap suppression.
    """

    base_reason, base_should = _base_reevaluation_reason(signal=signal, decision=decision)
    if context is None:
        state = OCRPolicyRuntimeState()
        if not base_should:
            return OCRReevaluationDecision(False, REASON_REEVAL_NOT_REQUIRED, state=state)
        return OCRReevaluationDecision(True, base_reason, state=state)

    hysteresis = context.hysteresis
    state = _prune_runtime_state(
        context.state,
        now_ts=context.now_ts,
        flap_window_seconds=hysteresis.flap_window_seconds,
    )
    if not base_should:
        return OCRReevaluationDecision(False, REASON_REEVAL_NOT_REQUIRED, state=state)

    hard_failure = signal in {OCRRuntimeSignal.REQUEST_FAILED, OCRRuntimeSignal.BACKEND_UNHEALTHY}
    flap_window_count = len(state.switch_timestamps)
    cooldown_remaining = _cooldown_remaining_seconds(
        state=state,
        now_ts=context.now_ts,
        cooldown_seconds=hysteresis.cooldown_seconds,
    )
    flap_limit_hit = (
        hysteresis.flap_threshold > 0 and flap_window_count >= hysteresis.flap_threshold
    )
    if hard_failure:
        return OCRReevaluationDecision(
            True,
            REASON_REEVAL_FAILURE,
            state=_record_switch(
                state,
                now_ts=context.now_ts,
                flap_window_seconds=hysteresis.flap_window_seconds,
            ),
            flap_window_count=flap_window_count,
            hard_failure_bypass=(cooldown_remaining is not None or flap_limit_hit),
        )

    if cooldown_remaining is not None:
        return OCRReevaluationDecision(
            False,
            REASON_REEVAL_SUPPRESSED_COOLDOWN,
            state=_record_suppression(state, cooldown=True),
            cooldown_remaining_s=cooldown_remaining,
            flap_window_count=flap_window_count,
        )
    if flap_limit_hit:
        return OCRReevaluationDecision(
            False,
            REASON_REEVAL_SUPPRESSED_FLAPPING,
            state=_record_suppression(state, flap=True),
            flap_window_count=flap_window_count,
        )
    return OCRReevaluationDecision(
        True,
        base_reason,
        state=_record_switch(
            state,
            now_ts=context.now_ts,
            flap_window_seconds=hysteresis.flap_window_seconds,
        ),
        flap_window_count=flap_window_count,
    )


def _base_reevaluation_reason(
    *, signal: OCRRuntimeSignal, decision: OCRPolicyDecision
) -> tuple[str, bool]:
    if signal in {OCRRuntimeSignal.REQUEST_FAILED, OCRRuntimeSignal.BACKEND_UNHEALTHY}:
        return REASON_REEVAL_FAILURE, True
    if signal == OCRRuntimeSignal.BACKEND_RECOVERED:
        return REASON_REEVAL_RECOVERED, True
    if signal == OCRRuntimeSignal.LATENCY_SPIKE and decision.hardware_path != "gpu":
        return REASON_REEVAL_LATENCY, True
    if signal == OCRRuntimeSignal.PERIODIC_TIMER:
        return REASON_REEVAL_TIMER, True
    return REASON_REEVAL_NOT_REQUIRED, False


def _prune_runtime_state(
    state: OCRPolicyRuntimeState,
    *,
    now_ts: float,
    flap_window_seconds: int,
) -> OCRPolicyRuntimeState:
    if flap_window_seconds <= 0 or not state.switch_timestamps:
        return state
    cutoff = now_ts - float(flap_window_seconds)
    filtered = tuple(ts for ts in state.switch_timestamps if ts >= cutoff)
    if filtered == state.switch_timestamps:
        return state
    return replace(state, switch_timestamps=filtered)


def _record_switch(
    state: OCRPolicyRuntimeState,
    *,
    now_ts: float,
    flap_window_seconds: int,
) -> OCRPolicyRuntimeState:
    next_state = _prune_runtime_state(
        state,
        now_ts=now_ts,
        flap_window_seconds=flap_window_seconds,
    )
    return replace(
        next_state,
        last_switch_ts=now_ts,
        switch_timestamps=(*next_state.switch_timestamps, now_ts),
    )


def _record_suppression(
    state: OCRPolicyRuntimeState,
    *,
    cooldown: bool = False,
    flap: bool = False,
) -> OCRPolicyRuntimeState:
    return replace(
        state,
        suppression_count=state.suppression_count + 1,
        cooldown_suppression_count=state.cooldown_suppression_count + (1 if cooldown else 0),
        flap_suppression_count=state.flap_suppression_count + (1 if flap else 0),
    )


def _cooldown_remaining_seconds(
    *,
    state: OCRPolicyRuntimeState,
    now_ts: float,
    cooldown_seconds: int,
) -> int | None:
    if cooldown_seconds <= 0:
        return None
    if state.last_switch_ts is None:
        return None
    elapsed = now_ts - state.last_switch_ts
    if elapsed >= cooldown_seconds:
        return None
    return max(1, int(cooldown_seconds - elapsed))
