from __future__ import annotations

import pytest

from app.ocr_policy import (
    OCRBackendCandidate,
    OCRHysteresisSettings,
    OCRPolicyDecision,
    OCRPolicyInputs,
    OCRPolicyRuntimeState,
    OCRReevaluationContext,
    OCRRuntimeSignal,
    REASON_LOCAL_CPU_FALLBACK,
    REASON_LOCAL_GPU_PREFERRED,
    REASON_REEVAL_FAILURE,
    REASON_REEVAL_LATENCY,
    REASON_REEVAL_NOT_REQUIRED,
    REASON_REEVAL_RECOVERED,
    REASON_REEVAL_SUPPRESSED_COOLDOWN,
    REASON_REEVAL_SUPPRESSED_FLAPPING,
    REASON_REEVAL_TIMER,
    REASON_REMOTE_FALLBACK,
    REASON_SKIP_UNHEALTHY,
    select_ocr_backend,
    should_reevaluate_policy,
)


def test_select_ocr_backend_prefers_local_gpu() -> None:
    decision = select_ocr_backend(
        OCRPolicyInputs(
            candidates=(
                OCRBackendCandidate(
                    backend_id="glm-ocr-local-openai",
                    backend_mode="openai-compatible",
                    hardware_path="gpu",
                ),
                OCRBackendCandidate(
                    backend_id="glm-ocr-remote-openai",
                    backend_mode="openai-compatible",
                    hardware_path="remote",
                ),
            )
        )
    )
    assert decision.backend_id == "glm-ocr-local-openai"
    assert REASON_LOCAL_GPU_PREFERRED in decision.reason_codes
    assert decision.fallback_chain == ("glm-ocr-remote-openai",)
    assert decision.reevaluate_after_s == 120


def test_select_ocr_backend_uses_cpu_when_no_gpu_candidate() -> None:
    decision = select_ocr_backend(
        OCRPolicyInputs(
            candidates=(
                OCRBackendCandidate(
                    backend_id="glm-ocr-local-openai",
                    backend_mode="openai-compatible",
                    hardware_path="cpu",
                ),
                OCRBackendCandidate(
                    backend_id="glm-ocr-remote-openai",
                    backend_mode="openai-compatible",
                    hardware_path="remote",
                ),
            )
        )
    )
    assert decision.backend_id == "glm-ocr-local-openai"
    assert REASON_LOCAL_CPU_FALLBACK in decision.reason_codes
    assert decision.reevaluate_after_s == 30


def test_select_ocr_backend_skips_unhealthy_primary() -> None:
    decision = select_ocr_backend(
        OCRPolicyInputs(
            candidates=(
                OCRBackendCandidate(
                    backend_id="glm-ocr-local-openai",
                    backend_mode="openai-compatible",
                    hardware_path="gpu",
                    healthy=False,
                ),
                OCRBackendCandidate(
                    backend_id="glm-ocr-remote-openai",
                    backend_mode="openai-compatible",
                    hardware_path="remote",
                    healthy=True,
                ),
            )
        )
    )
    assert decision.backend_id == "glm-ocr-remote-openai"
    assert REASON_SKIP_UNHEALTHY in decision.reason_codes
    assert REASON_REMOTE_FALLBACK in decision.reason_codes


def test_select_ocr_backend_requires_candidates() -> None:
    with pytest.raises(ValueError):
        select_ocr_backend(OCRPolicyInputs(candidates=()))


def test_should_reevaluate_policy_signals() -> None:
    decision = OCRPolicyDecision(
        backend_id="glm-ocr-local-openai",
        backend_mode="openai-compatible",
        hardware_path="cpu",
        fallback_chain=("glm-ocr-remote-openai",),
        reason_codes=(REASON_LOCAL_CPU_FALLBACK,),
        reevaluate_after_s=30,
    )
    assert (
        should_reevaluate_policy(
            signal=OCRRuntimeSignal.REQUEST_FAILED, decision=decision
        ).reason_code
        == REASON_REEVAL_FAILURE
    )
    assert (
        should_reevaluate_policy(
            signal=OCRRuntimeSignal.BACKEND_UNHEALTHY, decision=decision
        ).reason_code
        == REASON_REEVAL_FAILURE
    )
    assert (
        should_reevaluate_policy(
            signal=OCRRuntimeSignal.BACKEND_RECOVERED, decision=decision
        ).reason_code
        == REASON_REEVAL_RECOVERED
    )
    assert (
        should_reevaluate_policy(
            signal=OCRRuntimeSignal.LATENCY_SPIKE, decision=decision
        ).reason_code
        == REASON_REEVAL_LATENCY
    )
    assert (
        should_reevaluate_policy(
            signal=OCRRuntimeSignal.PERIODIC_TIMER, decision=decision
        ).reason_code
        == REASON_REEVAL_TIMER
    )
    assert (
        should_reevaluate_policy(signal=OCRRuntimeSignal.NO_CHANGE, decision=decision).reason_code
        == REASON_REEVAL_NOT_REQUIRED
    )


def test_should_reevaluate_policy_suppresses_within_cooldown_window() -> None:
    decision = OCRPolicyDecision(
        backend_id="glm-ocr-local-openai",
        backend_mode="openai-compatible",
        hardware_path="cpu",
        fallback_chain=("glm-ocr-remote-openai",),
        reason_codes=(REASON_LOCAL_CPU_FALLBACK,),
        reevaluate_after_s=30,
    )
    result = should_reevaluate_policy(
        signal=OCRRuntimeSignal.LATENCY_SPIKE,
        decision=decision,
        context=OCRReevaluationContext(
            now_ts=120.0,
            state=OCRPolicyRuntimeState(last_switch_ts=100.0, switch_timestamps=(100.0,)),
            hysteresis=OCRHysteresisSettings(
                cooldown_seconds=45,
                flap_window_seconds=180,
                flap_threshold=3,
            ),
        ),
    )
    assert result.should_reevaluate is False
    assert result.reason_code == REASON_REEVAL_SUPPRESSED_COOLDOWN
    assert result.cooldown_remaining_s == 25
    assert result.state.suppression_count == 1
    assert result.state.cooldown_suppression_count == 1


def test_should_reevaluate_policy_suppresses_flapping() -> None:
    decision = OCRPolicyDecision(
        backend_id="glm-ocr-local-openai",
        backend_mode="openai-compatible",
        hardware_path="cpu",
        fallback_chain=("glm-ocr-remote-openai",),
        reason_codes=(REASON_LOCAL_CPU_FALLBACK,),
        reevaluate_after_s=30,
    )
    result = should_reevaluate_policy(
        signal=OCRRuntimeSignal.PERIODIC_TIMER,
        decision=decision,
        context=OCRReevaluationContext(
            now_ts=220.0,
            state=OCRPolicyRuntimeState(
                last_switch_ts=170.0,
                switch_timestamps=(100.0, 140.0, 170.0),
            ),
            hysteresis=OCRHysteresisSettings(
                cooldown_seconds=0,
                flap_window_seconds=180,
                flap_threshold=3,
            ),
        ),
    )
    assert result.should_reevaluate is False
    assert result.reason_code == REASON_REEVAL_SUPPRESSED_FLAPPING
    assert result.flap_window_count == 3
    assert result.state.suppression_count == 1
    assert result.state.flap_suppression_count == 1


def test_should_reevaluate_policy_hard_failure_bypasses_suppression() -> None:
    decision = OCRPolicyDecision(
        backend_id="glm-ocr-local-openai",
        backend_mode="openai-compatible",
        hardware_path="cpu",
        fallback_chain=("glm-ocr-remote-openai",),
        reason_codes=(REASON_LOCAL_CPU_FALLBACK,),
        reevaluate_after_s=30,
    )
    result = should_reevaluate_policy(
        signal=OCRRuntimeSignal.REQUEST_FAILED,
        decision=decision,
        context=OCRReevaluationContext(
            now_ts=220.0,
            state=OCRPolicyRuntimeState(
                last_switch_ts=210.0,
                switch_timestamps=(100.0, 140.0, 210.0),
            ),
            hysteresis=OCRHysteresisSettings(
                cooldown_seconds=45,
                flap_window_seconds=180,
                flap_threshold=3,
            ),
        ),
    )
    assert result.should_reevaluate is True
    assert result.reason_code == REASON_REEVAL_FAILURE
    assert result.hard_failure_bypass is True


def test_settings_ocr_alias_fallback_and_decouple_helpers(tmp_path) -> None:
    from app.settings import (
        get_settings,
        resolve_openai_embedder_settings,
        resolve_semantic_post_settings,
    )

    env_file = tmp_path / ".env.test"
    env_file.write_text(
        "\n".join(
            [
                "OCR_SERVER=https://custom-ocr.example.com/v1",
                "OCR_API_KEY=ocr-alias-secret",
                "OCR_MODEL=olmOCR-2-7B-1025",
                "SEMANTIC_POST_ENABLED=true",
                "SEMANTIC_POST_ENDPOINT=https://llm.example.com/v1",
                "SEMANTIC_POST_MODEL=gpt-4o-mini",
                "SEMANTIC_POST_API_KEY=sem-key",
                "SEMANTIC_POST_MAX_CHARS=9000",
                "OPENAI_BASE_URL=https://embed.example.com/v1",
                "OPENAI_API_KEY=emb-key",
                "OPENAI_EMBEDDING_MODEL=text-embedding-3-small",
            ]
        ),
        encoding="utf-8",
    )

    built = get_settings(str(env_file))
    assert built.ocr.server_url == "https://custom-ocr.example.com/v1"
    assert built.ocr.api_key == "ocr-alias-secret"
    assert built.ocr.model == "olmOCR-2-7B-1025"

    sem = resolve_semantic_post_settings(built)
    assert sem.enabled is True
    assert sem.endpoint == "https://llm.example.com/v1"
    assert sem.model == "gpt-4o-mini"
    assert sem.api_key == "sem-key"
    assert sem.max_chars == 9000

    emb = resolve_openai_embedder_settings(built)
    assert emb.openai_base_url == "https://embed.example.com/v1"
    assert emb.openai_api_key == "emb-key"
    assert emb.openai_embedding_model == "text-embedding-3-small"


def test_declared_model_policy_changes_provider_limits_and_capture_size(monkeypatch):
    from dataclasses import replace

    from app import ocr_policy
    from app.jobs import _build_capture_config, _build_cache_seed
    from app.schemas import JobCreateRequest
    from app.settings import get_settings

    policies = ocr_policy.load_model_policies()
    default = ocr_policy.resolve_model_policy("olmOCR-2-7B-1025-FP8")
    smaller = ocr_policy.OCRModelPolicy.model_validate(
        {**default.model_dump(), "long_side_px": 640}
    )
    monkeypatch.setattr(
        ocr_policy,
        "load_model_policies",
        lambda: tuple(smaller if p.key == default.key else p for p in policies),
    )
    request = JobCreateRequest(url="https://example.com", ocr_policy=default.key.lower())
    settings = ocr_policy.settings_for_policy(get_settings(), request.ocr_policy)
    config = _build_capture_config(request, settings)
    assert config.long_side_px == 640
    assert settings.ocr.model == default.key and settings.ocr.use_fp8 is True
    fp16 = ocr_policy.settings_for_policy(get_settings(), "olmocr-2-7b-1025")
    assert fp16.ocr.model == "olmOCR-2-7B-1025"
    assert fp16.ocr.max_concurrency <= 6 and fp16.ocr.use_fp8 is False
    other_config = _build_capture_config(
        JobCreateRequest(url=request.url, ocr_policy=fp16.ocr.model), fp16
    )
    assert other_config.long_side_px == 1288
    # Tesseract reads the captured pixels: an unscaled 1280-pixel viewport at DPR 2.
    local = get_settings()
    local = replace(local, ocr=replace(local.ocr, focr_model="unlimited-ocr"))
    for engine, density, size, expected in (
        ("tesseract", None, None, 2560),
        ("tesseract", 1, None, 1288),
        ("tesseract", None, 900, 900),
        ("focr", None, None, 1288),
    ):
        sized = _build_capture_config(
            JobCreateRequest(
                url=request.url, ocr_policy=engine, device_scale_factor=density, long_side_px=size
            ),
            ocr_policy.settings_for_policy(local, engine),
        )
        assert sized.long_side_px == expected
    assert _build_cache_seed(config=config, settings=settings) != _build_cache_seed(
        config=other_config, settings=fp16
    )
    with pytest.raises(ValueError, match="exceeds"):
        _build_capture_config(
            JobCreateRequest(url=request.url, ocr_policy=default.key, long_side_px=1288), settings
        )


@pytest.mark.parametrize("policy", ["unknown", "GLM-OCR-MaaS", "GOT-OCR-2", ""])
def test_unavailable_policies_refused_before_new_capture_admission(policy):
    from app.schemas import BatchJobRequest, CrawlRequest, JobCreateRequest, JobReplayRequest

    for model, payload in (
        (JobCreateRequest, {"url": "https://example.com"}),
        (BatchJobRequest, {"urls": ["https://example.com"]}),
        (CrawlRequest, {"url": "https://example.com"}),
        (JobReplayRequest, {}),
    ):
        if model is CrawlRequest and policy:
            # Crawl receipt lookup precedes mutable policy validation. A new
            # parent still builds this validated child before its first write.
            request = model.model_validate({**payload, "ocr_policy": policy})
            with pytest.raises(ValueError):
                JobCreateRequest(url=str(request.url), ocr_policy=request.ocr_policy)
        else:
            with pytest.raises(ValueError):
                model.model_validate({**payload, "ocr_policy": policy})


def test_ignored_nested_capture_options_now_refuse():
    from app.schemas import BatchJobRequest, CrawlRequest, JobCreateRequest, JobReplayRequest

    for model, payload in (
        (JobCreateRequest, {"url": "https://example.com"}),
        (BatchJobRequest, {"urls": ["https://example.com"]}),
        (CrawlRequest, {"url": "https://example.com"}),
        (JobReplayRequest, {}),
    ):
        for key, value in (
            ("viewport", {"width": 640}),
            ("ocr", {"model": "unknown"}),
            ("typo", True),
        ):
            with pytest.raises(ValueError, match="Extra inputs"):
                model.model_validate({**payload, key: value})


@pytest.mark.parametrize("content", ["[]", "{}", "x: []", "x: {long_side_px: -1}"])
def test_model_registry_rejects_malformed_definition(tmp_path, content):
    from app.ocr_policy import load_model_policies

    path = tmp_path / "models.yaml"
    path.write_text(content)
    with pytest.raises(ValueError):
        load_model_policies(path)


@pytest.mark.parametrize(
    "alias,provider,model,mode",
    [
        ("luna", "openai", "gpt-6-luna", "openai-responses"),
        ("haiku", "anthropic", "claude-haiku-5-5", "anthropic-messages"),
        ("hydrogen", "gemini", "gemini-4-hydrogen", "gemini-interactions"),
    ],
)
def test_native_policy_selects_provider_over_local_backend(alias, provider, model, mode):
    from dataclasses import replace

    from app.ocr_policy import settings_for_policy
    from app.schemas import BatchJobRequest, CrawlRequest, JobCreateRequest, JobReplayRequest
    from app.settings import get_settings, resolve_ocr_backend_defaults

    base = get_settings()
    base = replace(base, ocr=replace(base.ocr, local_url="http://localhost:8001/v1"))
    for schema, payload in (
        (JobCreateRequest, {"url": "https://example.com"}),
        (BatchJobRequest, {"urls": ["https://example.com"]}),
        (CrawlRequest, {"url": "https://example.com"}),
        (JobReplayRequest, {}),
    ):
        request = schema.model_validate({**payload, "ocr_policy": alias})
        settings = settings_for_policy(base, request.ocr_policy)
        backend_id, backend_mode, hardware, fallbacks, actual_provider = (
            resolve_ocr_backend_defaults(settings.ocr)
        )
        assert (settings.ocr.model, settings.ocr.remote_provider) == (model, provider)
        assert (backend_mode, hardware, actual_provider) == (mode, "remote", provider)
        assert fallbacks == (backend_id,)
        assert settings.ocr.max_concurrency <= 8
        assert settings.ocr.use_fp8 is False
    returned = settings_for_policy(settings, "olmOCR-2-7B-1025-FP8")
    assert returned.ocr.remote_provider is None
    assert resolve_ocr_backend_defaults(returned.ocr)[0].endswith("-local-openai")


@pytest.mark.parametrize(
    "provider,model",
    [("openai", "gpt-6-luna"), ("anthropic", "claude-haiku-5-5"), ("gemini", "gemini-4-hydrogen")],
)
def test_native_environment_defaults_and_secret_free_metadata(
    tmp_path, monkeypatch, provider, model
):
    from app.settings import get_settings

    config = tmp_path / "native.env"
    config.write_text("OCR_LOCAL_URL=http://localhost:8001/v1\n", encoding="utf-8")
    monkeypatch.setenv("OCR_REMOTE_PROVIDER", provider)
    monkeypatch.setenv("OCR_REMOTE_MODEL", "")
    monkeypatch.setenv("OCR_REMOTE_TRANSPORT", "asupersync")
    monkeypatch.setenv("OPENAI_API_KEY", "private-openai-fixture")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-anthropic-fixture")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GOOGLE_API_KEY", "private-gemini-fixture")
    settings = get_settings(str(config))
    assert settings.ocr.model == model
    assert settings.ocr.remote_provider == provider
    assert settings.ocr.use_fp8 is False
    assert settings.ocr.remote.transport == "asupersync"
    assert settings.ocr.remote.gemini_api_key == "private-gemini-fixture"
    metadata = settings.manifest_environment().model_dump_json()
    assert model in metadata and provider in metadata
    assert "private-" not in metadata
    assert "private-" not in repr(settings.ocr.remote)


@pytest.mark.parametrize(
    "key,value",
    [
        ("OCR_REMOTE_PROVIDER", "unsupported"),
        ("OCR_REMOTE_TRANSPORT", "auto"),
        ("OCR_REMOTE_TIMEOUT_S", "0"),
        ("OCR_REMOTE_TIMEOUT_S", "601"),
        ("OCR_REMOTE_MAX_OUTPUT_TOKENS", "0"),
        ("OCR_REMOTE_MAX_OUTPUT_TOKENS", "65537"),
        ("OCR_REMOTE_REASONING_EFFORT", "unbounded"),
        ("MDWB_RUNTIME_BINARY", ""),
    ],
)
def test_native_environment_refuses_invalid_limits(tmp_path, monkeypatch, key, value):
    from app.settings import get_settings

    config = tmp_path / "invalid-native.env"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        get_settings(str(config))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "alias,provider,mode",
    [
        ("luna", "openai", "openai-responses"),
        ("haiku", "anthropic", "anthropic-messages"),
        ("hydrogen", "gemini", "gemini-interactions"),
    ],
)
async def test_native_policy_and_mandatory_focr_keep_distinct_routing(alias, provider, mode):
    from dataclasses import replace

    from app.ocr_client import resolve_ocr_backend, submit_tiles
    from app.ocr_policy import resolve_model_policy, settings_for_policy
    from app.settings import get_settings, resolve_ocr_backend_defaults

    base = get_settings()
    base = replace(base, ocr=replace(base.ocr, backend="auto", focr_model="unlimited-ocr"))
    remote = settings_for_policy(base, alias)
    assert remote.ocr.remote_provider == provider and remote.ocr.backend == "auto"
    assert resolve_ocr_backend(remote).backend_mode == mode
    remote_empty = await submit_tiles(requests=[], settings=remote)
    assert remote_empty.served_model is None and remote_empty.prompt_template == "generic_ocr"

    local = settings_for_policy(remote, "focr")
    assert resolve_model_policy("focr").prompt_template == "focr-native"
    assert local.ocr.backend == "focr" and local.ocr.remote_provider is None
    assert local.ocr.model == "unlimited-ocr"
    assert local.ocr.min_concurrency == local.ocr.max_concurrency == 1
    assert resolve_ocr_backend_defaults(local.ocr) == (
        "focr",
        "focr-batch",
        "cpu",
        ("focr",),
        "franken_ocr",
    )
    assert resolve_ocr_backend(local).backend_id == "focr"
    assert resolve_ocr_backend_defaults(replace(local.ocr, remote_provider=provider))[0] == "focr"
    assert settings_for_policy(local, None) is local
    with pytest.raises(ValueError, match="local focr captures only"):
        settings_for_policy(local, alias)
    local_empty = await submit_tiles(requests=[], settings=local)
    assert local_empty.markdown_chunks == [] and local_empty.batches == []
    assert local_empty.served_model is None and local_empty.prompt_template is None
