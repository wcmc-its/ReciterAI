"""
Bedrock client for ReCiter AI Chatbot pipeline.

Ported and adapted from CViche's unified_pipeline/llm_client.py.

Provides BedrockClient with:
- boto3 Converse API with lazy client initialization
- Exponential backoff retry on transient errors (ThrottlingException, etc.)
- JSON fence stripping and validation with retry on non-JSON responses
- Reusable for both offline scoring pipeline (Phase 1) and chat runtime (Phase 2)

Usage:
    from utils.bedrock_client import BedrockClient, HAIKU_MODEL, SONNET_MODEL

    client = BedrockClient()
    result = client.call(
        model=HAIKU_MODEL,
        messages=[{"role": "user", "content": "Score this publication..."}],
        system="You are a scoring assistant.",
    )

    # For JSON responses:
    data = client.call_json(
        model=SONNET_MODEL,
        messages=[{"role": "user", "content": "Return topic scores as JSON..."}],
    )
"""

import boto3
import json
import re
import time
import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Pinned model IDs (cross-region inference profiles, all ACTIVE in us-east-1).
# Previous generation, for rollback: Haiku "us.anthropic.claude-haiku-4-5-20251001-v1:0",
# Sonnet "us.anthropic.claude-sonnet-4-6", Opus "us.anthropic.claude-opus-4-7".
HAIKU_MODEL = "us.anthropic.claude-haiku-5-5"
SONNET_MODEL = "us.anthropic.claude-sonnet-5-5"
OPUS_MODEL = "us.anthropic.claude-opus-5-5"

# The 5.x generation reasons by default (adaptive thinking), rejects every
# sampling parameter ("`temperature` is deprecated for this model"), rejects
# assistant prefill, and takes ``output_config.effort`` as the control for how
# much it thinks. Older models keep their old request shape, so a rollback of
# the constants above restores the previous behavior byte-for-byte.
_GEN5_MODEL_RE = re.compile(r"anthropic\.claude-(?:haiku|sonnet|opus)-5\b")

# One central effort choice per model. Effort is sent as Converse
# additionalModelRequestFields {"output_config": {"effort": ...}}; a caller that
# passes its own ``output_config`` wins. API defaults are medium (Haiku 5.5,
# Opus 5.5) and high (Sonnet 5.5).
#   - Haiku: low. High-volume screening / assignment / critic calls that ran
#     with no thinking on Haiku 4.5; low keeps cost and latency close to that.
#   - Sonnet: low. Scoring, synopsis/impact, taxonomy and relabel calls ran
#     with no thinking on Sonnet 4.6; low is the closest match and the
#     recommended level for classification, extraction and content generation.
#   - Opus: high. Spotlight lede, the one quality-first call.
DEFAULT_EFFORT_BY_MODEL: dict[str, str] = {
    HAIKU_MODEL: "low",
    SONNET_MODEL: "low",
    OPUS_MODEL: "high",
}

# Thinking spends the same maxTokens budget as the reply, so a cap sized for a
# no-thinking reply (e.g. the critic's 200 or the lede's 300) would truncate.
# Callers keep passing the size of the REPLY they expect; for a model that
# thinks, the client adds this allowance on top. It is a ceiling, not a spend:
# only tokens actually generated are billed.
THINKING_HEADROOM_BY_EFFORT: dict[str, int] = {
    "low": 4096,
    "medium": 8192,
    "high": 16384,
    "xhigh": 32768,
    "max": 32768,
}


def is_gen5_model(model: str) -> bool:
    """True for a Claude 5.x model ID (``us.anthropic.claude-sonnet-5-5`` etc.)."""
    return bool(_GEN5_MODEL_RE.search(model or ""))


def response_text(response: dict, model: str = "") -> str:
    """Return the text of a Converse response, skipping reasoning blocks.

    A model that thinks can return ``reasoningContent`` blocks before the text,
    so ``content[0]["text"]`` is not safe. Joins every text block. Raises
    ``BedrockEmptyContentError`` (carrying the stopReason) when there is no text
    at all, e.g. a content filter, or a reply that ran out of tokens while
    still thinking (stopReason='max_tokens').
    """
    blocks = (response or {}).get('output', {}).get('message', {}).get('content') or []
    texts = [b['text'] for b in blocks if isinstance(b, dict) and 'text' in b]
    if not texts:
        raise BedrockEmptyContentError(
            stop_reason=(response or {}).get('stopReason', 'unknown'),
            model=model,
        )
    return ''.join(texts)

# Stage-keyed view of the pinned model IDs. Used by Phase 9 substrate
# (utils.stage_records.compute_input_hash) so a model swap in any stage
# invalidates that stage's content-addressed skip cache automatically.
# Keys are stage names; values are the model ID strings above.
#
# Adding a stage: append a row here. Removing a stage: leave the key in
# place but point it at a comment explaining the deprecation, since
# input_hash records persisted in DynamoDB still reference it.
MODEL_IDS_BY_STAGE: dict[str, str] = {
    "screening":               HAIKU_MODEL,   # score_publications Pass 1
    "scoring":                 SONNET_MODEL,  # score_publications Pass 2
    "subtopic_discovery":      SONNET_MODEL,  # discover_subtopics
    "subtopic_assignment":     HAIKU_MODEL,   # assign_subtopics
    "subtopic_relabel":        SONNET_MODEL,  # relabel_subtopics (display_name/short_description)
    "taxonomy_generation":     SONNET_MODEL,  # generate_taxonomy
    "see_also_generation":     SONNET_MODEL,  # generate_see_also
    "spotlight_lede":          OPUS_MODEL,    # spotlight.lede_generator
    "spotlight_critic":        HAIKU_MODEL,   # spotlight.critic
    "subtopic_reconcile_arbiter": SONNET_MODEL,  # durable-ID reconcile Stage-3 arbiter (#191 brick B)
}


# ---------------------------------------------------------------------------
# Per-run cost capture (opt-in)
# ---------------------------------------------------------------------------
# A stage that wants to measure its Bedrock spend sets a `utils.llm_cost`
# CostAccumulator here for the duration of its run; every `BedrockClient.call()`
# then records that call's token usage into it. Default None = no-op, so every
# other caller is unaffected. Capture is best-effort: a missing price entry (or
# any other error) is swallowed and never propagates into a Bedrock call — cost
# accounting must not be able to abort a publish.
_ACTIVE_COST_ACCUMULATOR = None


def set_cost_accumulator(accumulator) -> None:
    """Activate per-run Bedrock cost capture (pass None to deactivate).

    While set, each ``BedrockClient.call()`` records its Converse token usage
    into ``accumulator`` (a ``utils.llm_cost.CostAccumulator``). Process-scoped
    and opt-in: callers that never set it see no behavior change.
    """
    global _ACTIVE_COST_ACCUMULATOR
    _ACTIVE_COST_ACCUMULATOR = accumulator


def _record_call_cost(model: str, response: dict) -> None:
    """Best-effort: record one Converse call's token usage into the active
    accumulator. Swallows every error — cost capture must never break a call."""
    acc = _ACTIVE_COST_ACCUMULATOR
    if acc is None:
        return
    try:
        usage = (response or {}).get("usage") or {}
        acc.record(
            model=model,
            input_tokens=int(usage.get("inputTokens") or 0),
            output_tokens=int(usage.get("outputTokens") or 0),
        )
    except Exception:  # noqa: BLE001 — never let cost capture abort a Bedrock call
        logger.debug("Bedrock cost capture skipped (model=%s)", model, exc_info=True)


class BedrockEmptyContentError(RuntimeError):
    """Raised when Bedrock Converse returns no content blocks.

    Happens when Bedrock's safety filter (stopReason='content_filtered' or
    'guardrail_intervened') blocks the response, leaving `output.message.content`
    as an empty list. Surfaces as a structured per-call failure with the
    stopReason in the message, instead of an opaque `IndexError: list index
    out of range` from `content[0]`.
    """

    def __init__(self, *, stop_reason: str, model: str):
        self.stop_reason = stop_reason
        self.model = model
        super().__init__(
            f"Bedrock returned empty content from model={model} "
            f"(stopReason={stop_reason!r})"
        )


JSON_RETRY_HINT = "Respond with valid JSON only. No markdown fences."


def _build_json_retry_messages(messages: list, bad_content: str) -> list:
    """Messages for call_json's one-shot retry, with roles kept alternating.

    Bedrock Converse rejects consecutive same-role turns for Anthropic models
    with a ValidationException, which is not in RETRYABLE_CODES — appending the
    hint as a second user turn made the retry raise before it could ever help.

    So the model's bad output goes back as the assistant turn it actually was,
    which both restores alternation and shows the model what it got wrong.
    When the response is blank, Converse would reject the echoed empty text
    block, so the hint is folded into the trailing user turn rather than added
    as a new one.
    """
    retry = list(messages)
    last_user = next(
        (i for i in range(len(retry) - 1, -1, -1) if retry[i].get("role") == "user"),
        None,
    )
    trailing_user = last_user is not None and all(
        m.get("role") == "system" for m in retry[last_user + 1:]
    )

    if not trailing_user:
        return retry + [{"role": "user", "content": JSON_RETRY_HINT}]

    if bad_content and bad_content.strip():
        return retry + [
            {"role": "assistant", "content": bad_content},
            {"role": "user", "content": JSON_RETRY_HINT},
        ]

    # Blank response: fold the hint into the existing user turn.
    folded = dict(retry[last_user])
    folded["content"] = f"{folded.get('content', '')}\n\n{JSON_RETRY_HINT}".strip()
    return retry[:last_user] + [folded] + retry[last_user + 1:]


@dataclass
class BedrockCallResult:
    """One Bedrock Converse call outcome — response text plus token usage.

    Returned by ``BedrockClient.call_with_usage``. ``call`` / ``call_json``
    discard the Converse ``usage`` block; callers that attribute per-call
    cost — the daily-enrichment synopsis + impact workers — need it, so
    this carries the ``usage.{inputTokens,outputTokens}`` counts and the
    ``stopReason`` alongside the response text.
    """

    text: str
    input_tokens: int
    output_tokens: int
    stop_reason: str


class BedrockClient:
    """
    Bedrock Converse API client with retry, JSON validation, and lazy initialization.

    Design decisions:
    - Lazy client init: boto3 client is NOT created in __init__, only on first call.
      This means imports don't require AWS credentials at import time.
    - Exponential backoff: sleeps min(2**attempt, 30) seconds between retries.
    - JSON retry: if call_json receives non-JSON, retries once with stronger hint.
    - Region: reads from AWS_DEFAULT_REGION env var (defaults to us-east-1).

    Security (T-01-02):
    - AWS credentials via default credential chain (IAM role or ~/.aws/credentials).
    - Never passed as parameters or logged.
    - Bedrock responses are not logged at DEBUG level to prevent faculty data disclosure.
    """

    # Bedrock error codes that should trigger retry (ported from CViche lines 54-58)
    RETRYABLE_CODES = frozenset({
        "ThrottlingException",
        "ModelTimeoutException",
        "InternalServerException",
        "ServiceUnavailableException",
    })

    def __init__(self, region: str = None, read_timeout: int = 900):
        """
        Initialize the BedrockClient.

        Args:
            region: AWS region. If None, reads AWS_DEFAULT_REGION env var,
                    defaults to 'us-east-1'.
            read_timeout: per-call socket read timeout in seconds (default 900,
                    suited to long generations like overviews/biosketches). Set a
                    smaller value for many small calls (e.g. cores triage) so a
                    single hung connection can't block for the full 900s — a
                    serial caller stalls on the worst-case timeout.

        Note: Does NOT create the boto3 client here. Client is created lazily
        on the first API call to avoid import-time side effects.
        """
        self.region = region or os.environ.get('AWS_DEFAULT_REGION', 'us-east-1')
        self.read_timeout = read_timeout
        self._client = None  # Lazy init — set on first call to _get_client()

    def _get_client(self):
        """Get or create the Bedrock Runtime boto3 client (lazy initialization).

        Creates the client only once and caches it on self._client.
        Uses default AWS credential chain (env vars, ~/.aws/credentials, IAM role).
        """
        if self._client is None:
            from botocore.config import Config
            self._client = boto3.client(
                'bedrock-runtime',
                region_name=self.region,
                config=Config(read_timeout=self.read_timeout, retries={'max_attempts': 0}),
            )
        return self._client

    def call(
        self,
        model: str,
        messages: list,
        system: str = None,
        max_tokens: int = 4096,
        temperature: float | None = 0.0,
        cache_system: bool = False,
    ) -> str:
        """
        Make a Bedrock Converse API call and return the response text.

        Args:
            model: Bedrock model ID (e.g., HAIKU_MODEL, SONNET_MODEL, OPUS_MODEL).
            messages: List of message dicts in OpenAI-style format:
                      [{"role": "user", "content": "text"}]
            system: Optional system prompt string.
            max_tokens: Maximum tokens in response (default 4096).
            temperature: Sampling temperature (default 0.0 for deterministic scoring).
                Ignored for the 5.x models, which reject sampling parameters.
                Pass ``None`` to omit it for any model.

        Returns:
            The response text content as a string.

        Raises:
            botocore.exceptions.ClientError: On non-retryable Bedrock errors.
            BedrockEmptyContentError: If Bedrock returns no content blocks
                (e.g. stopReason='content_filtered'). Caller can inspect
                `stop_reason` to decide whether to retry or mark the unit
                failed.
        """
        messages_converse, system_list = self._translate_messages(messages, system, cache_system=cache_system)
        response = self._call_with_retry(
            model=model,
            messages_converse=messages_converse,
            system_list=system_list,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        _record_call_cost(model, response)
        # Read the text block, not the first block: a 5.x model can put a
        # reasoningContent block ahead of it.
        return response_text(response, model)

    def call_json(
        self,
        model: str,
        messages: list,
        system: str = None,
        max_tokens: int = 4096,
        temperature: float = 0.0,
        cache_system: bool = False,
    ) -> dict:
        """
        Make a Bedrock Converse API call and return parsed JSON.

        Strips markdown fences (```json ... ```) before parsing.
        On JSONDecodeError, retries ONCE with a stronger hint appended to messages.

        Args:
            model: Bedrock model ID.
            messages: List of message dicts in OpenAI-style format.
            system: Optional system prompt string.
            max_tokens: Maximum tokens in response.
            temperature: Sampling temperature.

        Returns:
            Parsed dict from the JSON response.

        Raises:
            json.JSONDecodeError: If response is not valid JSON after retry.
            botocore.exceptions.ClientError: On non-retryable Bedrock errors.
        """
        content = self.call(
            model=model,
            messages=messages,
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            cache_system=cache_system,
        )

        # Strip markdown fences (ported from CViche JSON validation, lines 369-389)
        cleaned = re.sub(r'```json\n?|\n?```', '', content).strip()

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            logger.warning(
                "Bedrock response is not valid JSON. Retrying with stronger hint..."
            )
            retry_messages = _build_json_retry_messages(messages, content)
            retry_content = self.call(
                model=model,
                messages=retry_messages,
                system=system,
                max_tokens=max_tokens,
                temperature=temperature,
                cache_system=cache_system,
            )
            retry_cleaned = re.sub(r'```json\n?|\n?```', '', retry_content).strip()
            return json.loads(retry_cleaned)

    def call_with_usage(
        self,
        model: str,
        messages: list,
        system: str = None,
        max_tokens: int = 4096,
        temperature: float | None = 0.0,
    ) -> BedrockCallResult:
        """
        Make a Bedrock Converse API call and return text + token usage.

        Like ``call``, but returns a ``BedrockCallResult`` carrying the
        ``usage.{inputTokens,outputTokens}`` counts and the ``stopReason``,
        not just the response string. Used by callers that attribute
        per-call cost — the daily-enrichment synopsis + impact workers.

        ``call`` / ``call_json`` are deliberately left untouched so their
        existing callers (``score_publications`` etc.) are unaffected; the
        few lines of response handling below are intentionally duplicated
        rather than refactored into a shared private helper.

        Args:
            model: Bedrock model ID (e.g., HAIKU_MODEL, SONNET_MODEL).
            messages: OpenAI-style message list, as for ``call``.
            system: Optional system prompt string.
            max_tokens: Maximum tokens in response (default 4096).
            temperature: Sampling temperature (default 0.0). Pass ``None``
                to omit it — see ``call``.

        Returns:
            BedrockCallResult with the response text and token usage.

        Raises:
            BedrockEmptyContentError: If Bedrock returns no content blocks
                (e.g. stopReason='content_filtered'). Callers inspect
                ``stop_reason`` to branch to a content-filter fallback.
            botocore.exceptions.ClientError: On non-retryable Bedrock errors.
        """
        messages_converse, system_list = self._translate_messages(messages, system)
        response = self._call_with_retry(
            model=model,
            messages_converse=messages_converse,
            system_list=system_list,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        stop_reason = response.get('stopReason', 'unknown')
        # Text blocks only: a 5.x model can put a reasoningContent block first.
        text = response_text(response, model)
        # Whitespace-only text is functionally empty for JSON-returning enrichment
        # callers — observed 2026-05-20 11:01 UTC tick where a PMID's impact call
        # returned non-empty content_blocks with text that wouldn't json-parse,
        # so call_with_fallback's "transient empty retry" never fired and one bad
        # response failed the whole 36-PMID delta. Hoisting the empty-text check
        # here routes that case through the existing retry path.
        if not text.strip():
            raise BedrockEmptyContentError(stop_reason=stop_reason, model=model)
        usage = response.get('usage') or {}
        return BedrockCallResult(
            text=text,
            input_tokens=int(usage.get('inputTokens') or 0),
            output_tokens=int(usage.get('outputTokens') or 0),
            stop_reason=stop_reason,
        )

    def _call_with_retry(
        self,
        model: str,
        messages_converse: list,
        system_list: list,
        max_tokens: int,
        temperature: float,
        additional_model_request_fields: dict | None = None,
    ) -> dict:
        """
        Call Bedrock Converse API with exponential backoff retry.

        Retries up to 3 attempts on retryable error codes.
        Non-retryable errors raise immediately.

        Args:
            model: Bedrock model ID.
            messages_converse: Messages in Converse API format.
            system_list: System prompts in Converse API format (list of {"text": "..."}).
            max_tokens: Max tokens for inferenceConfig.
            temperature: Temperature for inferenceConfig.
            additional_model_request_fields: Optional model-specific request
                fields, sent as Converse ``additionalModelRequestFields``
                (e.g. ``{"thinking": {"type": "disabled"}}`` for Haiku 5.5).
                For a 5.x model the client adds
                ``{"output_config": {"effort": DEFAULT_EFFORT_BY_MODEL[model]}}``
                unless the caller passed its own ``output_config`` or turned
                thinking off. Omitted from the request when nothing is left
                to send.

        For a 5.x model ``temperature`` is never sent (the models reject it),
        and ``max_tokens`` is raised by THINKING_HEADROOM_BY_EFFORT unless the
        caller turned thinking off.

        Returns:
            Raw Bedrock Converse API response dict.

        Raises:
            botocore.exceptions.ClientError: On non-retryable errors or exhausted retries.
        """
        from botocore.exceptions import ClientError, ConnectionClosedError, EndpointConnectionError, ReadTimeoutError

        client = self._get_client()

        gen5 = is_gen5_model(model)
        extra_fields = dict(additional_model_request_fields or {})
        thinking_off = (extra_fields.get('thinking') or {}).get('type') == 'disabled'
        # A caller that turned thinking off explicitly (area-signals subareas,
        # measured that way) keeps its exact request: no effort injected.
        if gen5 and not thinking_off and 'output_config' not in extra_fields:
            effort = DEFAULT_EFFORT_BY_MODEL.get(model)
            if effort:
                extra_fields['output_config'] = {'effort': effort}
        if gen5 and not thinking_off:
            # Thinking shares maxTokens with the reply; give it room on top of
            # the reply size the caller asked for.
            effort = (extra_fields.get('output_config') or {}).get('effort', 'medium')
            max_tokens = max_tokens + THINKING_HEADROOM_BY_EFFORT.get(effort, 8192)

        inference_config: dict = {'maxTokens': max_tokens}
        # The 5.x models (and Opus 4.7) reject temperature: it is dropped for
        # them whatever the caller passed, and callers can pass None to drop it
        # for any model. Older Sonnet/Haiku still honor temperature.
        if temperature is not None and not gen5:
            inference_config['temperature'] = float(temperature)

        call_kwargs = {
            'modelId': model,
            'messages': messages_converse,
            'inferenceConfig': inference_config,
        }
        if system_list:
            call_kwargs['system'] = system_list
        if extra_fields:
            call_kwargs['additionalModelRequestFields'] = extra_fields

        last_error = None
        max_attempts = 3

        for attempt in range(max_attempts):
            try:
                return client.converse(**call_kwargs)
            except ClientError as e:
                error_code = e.response.get('Error', {}).get('Code', '')
                if error_code not in self.RETRYABLE_CODES:
                    # Non-retryable: raise immediately
                    raise
                last_error = e
                if attempt < max_attempts - 1:
                    # Exponential backoff: 1s, 2s, 4s... capped at 30s
                    wait = min(2 ** attempt, 30)
                    logger.warning(
                        f"Bedrock call failed (attempt {attempt + 1}/{max_attempts}): "
                        f"{error_code}. Retrying in {wait}s..."
                    )
                    time.sleep(wait)
            # A dropped connection is as transient as a read timeout (12-18: one
            # killed a 3-hour registry write halfway through).
            except (ReadTimeoutError, ConnectionClosedError, EndpointConnectionError) as e:
                last_error = e
                if attempt < max_attempts - 1:
                    wait = min(2 ** attempt, 30)
                    logger.warning(
                        f"Bedrock {type(e).__name__} (attempt {attempt + 1}/{max_attempts}). "
                        f"Retrying in {wait}s..."
                    )
                    time.sleep(wait)

        raise last_error

    def _translate_messages(
        self,
        messages: list,
        system: str = None,
        cache_system: bool = False,
    ) -> tuple:
        """
        Convert OpenAI-style messages to Bedrock Converse API format.

        OpenAI format: [{"role": "user", "content": "text"}]
        Converse format: [{"role": "user", "content": [{"text": "text"}]}]

        System messages in the messages list are extracted and merged with
        the system parameter (if provided).

        Args:
            messages: OpenAI-style message list.
            system: Optional system prompt string.

        Returns:
            Tuple of (converse_messages, system_list) where:
            - converse_messages: List of messages in Converse API format
            - system_list: List of system prompt dicts [{"text": "..."}] or []
        """
        converse_messages = []
        system_texts = []

        # Collect system prompt from parameter
        if system:
            system_texts.append(system)

        for msg in messages:
            role = msg.get('role', 'user')
            content = msg.get('content', '')

            if role == 'system':
                # Extract system messages from the messages list
                system_texts.append(content)
            else:
                converse_messages.append({
                    'role': role,
                    'content': [{'text': content}],
                })

        # Combine all system texts into system_list
        if system_texts:
            combined_system = '\n\n'.join(system_texts)
            system_list = [{'text': combined_system}]
            if cache_system:
                # Bedrock prompt caching: a cachePoint after the system text caches the
                # whole prefix (system) so repeated calls sharing it bill the cached span
                # at read rates (~0.1x). Worth it only when the system prefix is large and
                # reused (e.g. a fixed candidate vocab); no-op for callers that don't opt in.
                system_list.append({'cachePoint': {'type': 'default'}})
        else:
            system_list = []

        return converse_messages, system_list
