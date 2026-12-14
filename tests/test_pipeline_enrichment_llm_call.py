"""Tests for pipeline_enrichment.llm_call — the shared Bedrock call path
for the daily-enrichment workers.

Covers: lenient JSON parsing, the Bedrock happy path, the no-label outcome
on a content-filter block (no other vendor), and the single Bedrock retry
on a non-content-filter empty return.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from pipeline_enrichment import llm_call as llm_call_mod
from pipeline_enrichment.llm_call import (
    CONTENT_FILTERED,
    LLMCallResult,
    call_with_fallback,
    parse_json_lenient,
)
from utils.bedrock_client import BedrockCallResult, BedrockEmptyContentError, SONNET_MODEL


class _FakeBedrock:
    """Stand-in BedrockClient. `results` is consumed one per call_with_usage
    call — a BedrockCallResult is returned, an Exception is raised."""

    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def call_with_usage(self, *, model, messages, system, max_tokens):
        self.calls.append(
            {"model": model, "messages": messages, "system": system, "max_tokens": max_tokens}
        )
        item = self._results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _bedrock_result(text="{}", *, input_tokens=120, output_tokens=15,
                    stop_reason="end_turn") -> BedrockCallResult:
    return BedrockCallResult(
        text=text, input_tokens=input_tokens,
        output_tokens=output_tokens, stop_reason=stop_reason,
    )


# --- parse_json_lenient ------------------------------------------------------


def test_parse_json_lenient_plain():
    assert parse_json_lenient('{"a": 1}') == {"a": 1}


def test_parse_json_lenient_strips_fences():
    assert parse_json_lenient('```json\n{"a": 1}\n```') == {"a": 1}


def test_parse_json_lenient_extracts_object_from_prose():
    assert parse_json_lenient('Here is the result: {"a": 1} — done.') == {"a": 1}


def test_parse_json_lenient_raises_on_unrecoverable():
    with pytest.raises(json.JSONDecodeError):
        parse_json_lenient("no json object here at all")


def test_parse_json_lenient_tolerates_trailing_text():
    """Sonnet 4.6 sometimes emits commentary after the JSON closing brace.

    Real failure mode from 2026-05-20 #112 backfill — PMIDs 31431602 and
    35940021 both failed with `Extra data: line 3 column 1` because the
    response contained a complete JSON object followed by additional prose,
    and the prior regex fallback `{.*}` greedily matched into that prose
    when it contained its own braces.
    """
    assert parse_json_lenient(
        '{"synopsis": "Mock synopsis text."}\n\nNote: the above summary '
        'covers the {primary} findings from the paper.'
    ) == {"synopsis": "Mock synopsis text."}


def test_parse_json_lenient_prefers_first_object_when_multiple():
    """raw_decode anchors on the start of the string — any subsequent
    object is trailing content, not a competing candidate."""
    assert parse_json_lenient(
        '{"first": 1}\n{"second": 2}'
    ) == {"first": 1}


# --- call_with_fallback: Bedrock happy path ---------------------------------


def test_call_with_fallback_bedrock_happy_path():
    fake = _FakeBedrock([_bedrock_result('{"synopsis": "ok"}')])
    result = call_with_fallback(
        system_prompt="SYS", user_prompt="USER",
        model=SONNET_MODEL, max_tokens=512, bedrock_client=fake,
    )

    assert isinstance(result, LLMCallResult)
    assert result.text == '{"synopsis": "ok"}'
    assert result.input_tokens == 120
    assert result.output_tokens == 15
    assert result.model == SONNET_MODEL
    # Bedrock called once; the prompt is passed through verbatim.
    assert len(fake.calls) == 1
    assert fake.calls[0]["system"] == "SYS"
    assert fake.calls[0]["messages"] == [{"role": "user", "content": "USER"}]
    assert fake.calls[0]["max_tokens"] == 512


# --- call_with_fallback: content-filter → no label, no other vendor ---------


@pytest.mark.parametrize("stop_reason", ["content_filtered", "guardrail_intervened"])
def test_call_with_fallback_content_filter_is_no_label_without_openai(stop_reason):
    fake = _FakeBedrock([
        BedrockEmptyContentError(stop_reason=stop_reason, model=SONNET_MODEL),
    ])
    with patch("utils.openai_client.call_with_retry") as openai_call, \
         patch("utils.openai_client.get_default_client") as openai_client:
        with pytest.raises(RuntimeError) as exc_info:
            call_with_fallback(system_prompt="SYS", user_prompt="USER", bedrock_client=fake)

    assert str(exc_info.value) == CONTENT_FILTERED
    assert exc_info.value.__cause__.stop_reason == stop_reason
    assert len(fake.calls) == 1  # a filtered call is not retried
    openai_call.assert_not_called()
    openai_client.assert_not_called()
    assert "openai" not in open(llm_call_mod.__file__).read().lower()


# --- call_with_fallback: non-content-filter empty → one Bedrock retry -------


def test_call_with_fallback_retries_once_on_non_filter_empty():
    fake = _FakeBedrock([
        BedrockEmptyContentError(stop_reason="max_tokens", model=SONNET_MODEL),
        _bedrock_result('{"synopsis": "second try"}'),
    ])
    result = call_with_fallback(
        system_prompt="SYS", user_prompt="USER", bedrock_client=fake,
    )

    assert result.text == '{"synopsis": "second try"}'
    assert result.model == SONNET_MODEL
    assert len(fake.calls) == 2


def test_call_with_fallback_raises_when_retry_also_empty():
    fake = _FakeBedrock([
        BedrockEmptyContentError(stop_reason="max_tokens", model=SONNET_MODEL),
        BedrockEmptyContentError(stop_reason="max_tokens", model=SONNET_MODEL),
    ])
    with pytest.raises(BedrockEmptyContentError):
        call_with_fallback(system_prompt="SYS", user_prompt="USER", bedrock_client=fake)
