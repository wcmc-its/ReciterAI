"""Shared LLM call path for the daily-enrichment workers.

Synopsis and impact generation both run the same call pattern: one AWS
Bedrock call, retried once on a transient empty return.

Bedrock only, no other vendor. Sonnet reproducibly content-filters some of
WCM's biomedical animal-model abstracts (NSG immunocompromised-mouse
strains, euthanasia / humane-endpoint language). Such an item gets no
label: `call_with_fallback` raises `RuntimeError(CONTENT_FILTERED)`, which
the callers' per-item error handling records as the error
`"content_filtered"`.

`call_with_fallback` returns the response *text* plus token usage and the
model used; callers do their own lenient JSON parse
(`parse_json_lenient`) and their own length-retry loops.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Optional

from utils.bedrock_client import (
    BedrockClient,
    BedrockEmptyContentError,
    SONNET_MODEL,
)

logger = logging.getLogger(__name__)

# Bedrock Converse stopReasons that mean the model-side safety filter
# blocked the response: the item gets no label. Any *other* empty return
# (e.g. 'max_tokens', or 'end_turn' with no content) is treated as a
# transient miss and retried on Bedrock once before failing.
CONTENT_FILTER_STOP_REASONS = frozenset({"content_filtered", "guardrail_intervened"})

# The message of the RuntimeError raised for a content-filtered call, and so
# the per-item error string callers record for it.
CONTENT_FILTERED = "content_filtered"


@dataclass
class LLMCallResult:
    """One enrichment LLM call outcome.

    `model` is the Bedrock model that answered, for per-call cost
    attribution and the persisted `model` columns.
    """

    text: str
    input_tokens: int
    output_tokens: int
    model: str


# Module-level lazy Bedrock client. Construction is cheap (the boto3
# client is itself created lazily on first call), but caching it lets the
# per-PMID enrichment loop reuse one boto3 connection.
_default_bedrock_client: Optional[BedrockClient] = None


def get_default_bedrock_client() -> BedrockClient:
    """Return the module-level default BedrockClient, creating it on first use."""
    global _default_bedrock_client
    if _default_bedrock_client is None:
        _default_bedrock_client = BedrockClient()
    return _default_bedrock_client


def parse_json_lenient(text: str) -> dict:
    """Parse a JSON object from an LLM response, tolerating wrapping.

    Bedrock Converse has no strict-JSON response mode, so Sonnet 4.6 may
    wrap the object in a ```json fence, surround it with prose, OR append
    additional text after the closing brace (the most common quirk —
    surfaced by the 2026-05-20 #112 backfill on PMIDs 31431602 / 35940021,
    where the prior regex fallback ``\\{.*\\}`` greedily matched into
    trailing content that contained its own braces).

    Strategy:
      1. Strip ```json fences + surrounding whitespace.
      2. `JSONDecoder.raw_decode` from the start — parses the first valid
         JSON object and ignores any trailing content. Covers both the
         clean case and the trailing-text case.
      3. If raw_decode fails (the object isn't anchored at the start),
         regex-extract the first `{...}` block and parse that.

    Raises:
        json.JSONDecodeError: if no JSON object can be recovered.
    """
    cleaned = re.sub(r'```json\n?|\n?```', '', text or '').strip()
    try:
        parsed, _ = json.JSONDecoder().raw_decode(cleaned)
        return parsed
    except json.JSONDecodeError:
        match = re.search(r'\{.*\}', cleaned, re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


def call_with_fallback(
    *,
    system_prompt: str,
    user_prompt: str,
    model: str = SONNET_MODEL,
    max_tokens: int = 512,
    bedrock_client: Optional[BedrockClient] = None,
) -> LLMCallResult:
    """Call Bedrock for an enrichment generation.

    One `BedrockClient.call_with_usage` call on `model` (SONNET_MODEL by
    default). A content-filter block is not retried and there is no other
    vendor: it raises `RuntimeError(CONTENT_FILTERED)`. On any other empty
    return it retries Bedrock once.

    Args:
        system_prompt, user_prompt: the prompt.
        model: the Bedrock model ID.
        max_tokens: Bedrock `maxTokens`. The enrichment JSON objects are
            small, so the default 512 is ample.
        bedrock_client: injectable BedrockClient; defaults to the module
            lazy singleton.

    Returns:
        LLMCallResult — response text, token usage, and the model used.

    Raises:
        RuntimeError: Bedrock content-filtered the call; the message is
            CONTENT_FILTERED and the cause is the BedrockEmptyContentError.
        BedrockEmptyContentError: a non-content-filter empty return whose
            single Bedrock retry also came back empty.
        botocore.exceptions.ClientError: non-retryable Bedrock errors.
    """
    bedrock = bedrock_client or get_default_bedrock_client()

    try:
        return _bedrock_call(bedrock, model, system_prompt, user_prompt, max_tokens)
    except BedrockEmptyContentError as empty_err:
        if empty_err.stop_reason in CONTENT_FILTER_STOP_REASONS:
            raise RuntimeError(CONTENT_FILTERED) from empty_err
        # Not a content filter — a transient empty return (long-abstract
        # misses were observed in the model spike). Retry Bedrock once; a
        # second empty propagates as a hard failure the caller marks
        # per-PMID.
        logger.info(
            "Bedrock returned empty content (stopReason=%r, not a content "
            "filter); retrying once",
            empty_err.stop_reason,
        )
        return _bedrock_call(bedrock, model, system_prompt, user_prompt, max_tokens)


def _bedrock_call(
    bedrock: BedrockClient, model: str, system_prompt: str,
    user_prompt: str, max_tokens: int,
) -> LLMCallResult:
    """One Bedrock Converse call → LLMCallResult tagged with the Bedrock model."""
    result = bedrock.call_with_usage(
        model=model,
        messages=[{"role": "user", "content": user_prompt}],
        system=system_prompt,
        max_tokens=max_tokens,
    )
    return LLMCallResult(
        text=result.text,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        model=model,
    )
