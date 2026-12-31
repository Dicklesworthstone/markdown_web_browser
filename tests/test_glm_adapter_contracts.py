from __future__ import annotations

import pytest

from app.ocr_client import (
    GLM_DEFAULT_PROMPT,
    GLM_MAAS_DEFAULT_MODEL,
    GLM_OPENAI_DEFAULT_MODEL,
    _extract_markdown_batch,
    build_glm_maas_payload,
    build_glm_openai_chat_payload,
    extract_glm_maas_markdown,
    extract_glm_openai_markdown,
    normalize_glm_file_reference,
)


def test_normalize_glm_file_reference_accepts_urls_data_uri_and_raw_b64() -> None:
    assert (
        normalize_glm_file_reference("https://example.com/file.png")
        == "https://example.com/file.png"
    )
    assert (
        normalize_glm_file_reference("data:image/png;base64,AAAA") == "data:image/png;base64,AAAA"
    )
    converted = normalize_glm_file_reference("QUJDRA==")
    assert converted == "data:image/png;base64,QUJDRA=="


def test_build_glm_maas_payload_contract_shape() -> None:
    payload = build_glm_maas_payload(
        file_ref="https://example.com/a.png",
        model=GLM_MAAS_DEFAULT_MODEL,
    )
    assert payload["model"] == GLM_MAAS_DEFAULT_MODEL
    assert payload["file"] == "https://example.com/a.png"


def test_build_glm_openai_payload_contract_shape() -> None:
    payload = build_glm_openai_chat_payload(
        image_b64="AAAA",
        prompt=GLM_DEFAULT_PROMPT,
        model=GLM_OPENAI_DEFAULT_MODEL,
    )
    assert payload["model"] == GLM_OPENAI_DEFAULT_MODEL
    messages = payload["messages"]
    assert isinstance(messages, list) and len(messages) == 1
    content = messages[0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_extract_glm_maas_markdown_from_nested_shapes() -> None:
    assert extract_glm_maas_markdown({"markdown": "# title"}) == "# title"
    assert (
        extract_glm_maas_markdown({"result": {"data": {"content": "nested markdown"}}})
        == "nested markdown"
    )


def test_extract_glm_openai_markdown_from_string_and_content_parts() -> None:
    assert (
        extract_glm_openai_markdown({"choices": [{"message": {"content": "plain markdown"}}]})
        == "plain markdown"
    )
    assert (
        extract_glm_openai_markdown(
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "line one"},
                                {"type": "text", "text": "line two"},
                            ]
                        }
                    }
                ]
            }
        )
        == "line one\nline two"
    )


def test_extract_glm_helpers_raise_for_missing_content() -> None:
    with pytest.raises(ValueError):
        extract_glm_maas_markdown({"result": {}})
    with pytest.raises(ValueError):
        extract_glm_openai_markdown({"choices": [{"message": {"content": []}}]})


@pytest.mark.parametrize(
    "reason", ["length", "content_filter", "tool_calls", "function_call", None]
)
def test_openai_incomplete_choices_cannot_fall_back_to_other_text(reason) -> None:
    response = {
        "choices": [{"finish_reason": reason, "message": {"content": "Truncated invoice 123"}}],
        "markdown": "Misleading successful fallback",
        "results": [{"text": "Another fallback"}],
    }
    with pytest.raises(ValueError):
        _extract_markdown_batch(response, ["tile"], backend_mode="openai-compatible")


@pytest.mark.parametrize(
    "message",
    [
        {"content": "Partial text", "refusal": "Refused"},
        {"content": "Partial text", "role": "user"},
        {"content": "Partial text", "tool_calls": [{"id": "call-1"}]},
        {"content": None},
        {"content": 42},
        {"content": {"text": "Unrecognized shape"}},
        {"content": [{"type": "text", "text": "Partial"}, {"type": "refusal", "refusal": "No"}]},
        {"content": [{"type": "text", "text": "Partial"}, {"type": "text", "text": None}]},
    ],
)
def test_openai_refused_or_malformed_messages_never_become_markdown(message) -> None:
    response = {"choices": [{"finish_reason": "stop", "message": message}], "text": "fallback"}
    with pytest.raises(ValueError):
        extract_glm_openai_markdown(response)


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        {"choices": [], "markdown": "fallback"},
        {"choices": {"message": {"content": "Invalid choices"}}},
        {"error": {"message": "Provider failed"}, "text": "Partial"},
        {"markdown": None},
        {"content": False},
        {"text": {"message": "This is not recognized text"}},
        {"results": [{"text": None}]},
        {"data": ["Unrecognized entry"]},
        {"results": [{"text": "First"}, {"text": "Unexpected extra page"}]},
        {"results": [{"text": "Partial", "error": {"code": "failed"}}]},
    ],
)
def test_invalid_direct_and_batch_results_are_not_coerced_or_silently_shortened(response) -> None:
    with pytest.raises(ValueError):
        _extract_markdown_batch(response, ["tile"], backend_mode="openai-compatible")


def test_complete_blank_transcriptions_and_ordered_direct_batches_remain_valid() -> None:
    response = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "", "refusal": None},
            }
        ],
    }
    assert extract_glm_openai_markdown(response) == ""
    assert _extract_markdown_batch(
        {"results": [{"text": "First page"}, {"markdown": ""}, {"content": "Last page"}]},
        ["first", "blank", "last"],
        backend_mode="openai-compatible",
    ) == ["First page", "", "Last page"]
    assert _extract_markdown_batch(
        {"data": [{"markdown": ""}]},
        ["blank"],
        backend_mode="openai-compatible",
    ) == [""]
    with pytest.raises(ValueError):
        _extract_markdown_batch(
            {"results": [{"text": "First page"}]},
            ["first", "missing"],
            backend_mode="openai-compatible",
        )


def test_glm_maas_documented_result_and_all_nested_parts_are_preserved() -> None:
    # The provider's layout_parsing contract names the complete transcription md_results:
    # https://docs.z.ai/api-reference/tools/layout-parsing
    response = {
        "id": "task-fixture",
        "model": "GLM-OCR",
        "md_results": "# Invoice\n\nTotal: 123.45",
        "layout_details": [[{"label": "text", "content": "Do not substitute layout text"}]],
    }
    assert extract_glm_maas_markdown(response) == "# Invoice\n\nTotal: 123.45"
    assert extract_glm_maas_markdown({"md_results": ""}) == ""
    assert (
        extract_glm_maas_markdown(
            {"result": [{"text": "First section"}, {"text": "Second section"}]}
        )
        == "First section\n\nSecond section"
    )


@pytest.mark.parametrize(
    "response",
    [
        {"error": {"message": "Failed"}, "md_results": "Partial"},
        {"md_results": None, "content": "fallback"},
        {"md_results": {"text": "Not a string"}},
        {"result": [{"text": "First section"}, {"error": "Second section failed"}]},
        {"data": {"error": "Failed", "content": "Partial"}},
    ],
)
def test_glm_maas_rejects_errors_and_malformed_text_at_every_nesting_level(response) -> None:
    with pytest.raises(ValueError):
        extract_glm_maas_markdown(response)
