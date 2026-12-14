"""Translational stage for grant texts: one extra call per full-text grant.

The grant synopsis prompt (``prompts.GRANT_SYNOPSIS_SYSTEM``) does not ask for a
stage, and changing it would move ``prompts.PROMPT_VERSION`` and re-score every
item. So a grant with a real abstract gets a second, separate call: the
PUBLICATION synopsis prompt (``generate_synopsis`` with its default system
prompt), the one the 2026-11-16 pilot validated for stages
(docs/experiments/translational-stage-pilot-2026-11-16.md). Only its stage and
confidence are kept; its synopsis is thrown away, and the grant synopsis and
area scores are never touched.

Who gets a stage (``wants_stage``): ``kind == "grant"``, ``mode == "full"`` and a
usable abstract (``usable_abstract``, the same rule as
``scripts/backfill_synopsis_stage_wide.py``). A title-only grant gets none: a
stage read from a title alone must not be labelled ``abstract``. Trials get none
either; Scholars derives theirs from the trial phase.

What the AREASIGNAL row carries (``stage_attrs``):

- ``translational_stage``: T0, T1, T2, T3-4 or NA
- ``translational_stage_confidence``: high, medium or low; only with a stage,
  omitted when the model's value is not one of these
- ``translational_stage_source``: ``"abstract"``
- ``stage_prompt_version``: ``STAGE_PROMPT_VERSION``

A response with no valid stage writes nothing, so the row stays without
``stage_prompt_version`` and the next run asks again (as the wide paper backfill
leaves such a paper without a row).

``STAGE_PROMPT_VERSION`` moves the stage only, never the area scores: the daily
run's stage pass re-reads every eligible grant row whose stored version is not
the current one. Bump it when the publication synopsis prompt's stage
instructions change (``test_stage_prompt_is_pinned`` fails until you decide).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

from pipeline_area_signals.signals import AreaInput, systemic_error
from pipeline_enrichment.synopsis import generate_synopsis
from utils.openai_client import GPT5_MODEL

STAGE_PROMPT_VERSION = "2026-11-28"
STAGE_SOURCE = "abstract"

# Shortest text that counts as an abstract, after collapsing whitespace (the
# wide paper backfill's rule).
MIN_ABSTRACT_CHARS = 50

STAGE_ATTRS = ("translational_stage", "translational_stage_confidence",
               "translational_stage_source", "stage_prompt_version")
# Written by scripts/t0_substage.py. They describe the text, so they ride
# along on a re-score like the stage does. INTERNAL ONLY downstream.
SUBSTAGE_ATTRS = ("in_vivo", "therapeutic_intervention", "substage_confidence",
                  "substage_prompt_version")

# One publication-prompt synopsis call: measured about $0.003 (the 2026-11-16
# pilot and the wide backfill), rounded up. Measured spend replaces it on the
# STAGE# row.
EST_STAGE_USD = Decimal("0.004")


def usable_abstract(text: Any) -> bool:
    return isinstance(text, str) and len(" ".join(text.split())) >= MIN_ABSTRACT_CHARS


def wants_stage(item: dict) -> bool:
    """True for an AREAINPUT item (or anything with its fields) that gets a stage."""
    return (item.get("kind") == "grant" and item.get("mode") == "full"
            and usable_abstract(item.get("text")))


def needs_stage(row: Optional[dict]) -> bool:
    """True for a stored AREASIGNAL row whose stage is missing or out of date."""
    return row is not None and row.get("stage_prompt_version") != STAGE_PROMPT_VERSION


def carry_over(existing: Optional[dict], item: dict) -> bool:
    """Copy a stored row's stage onto its re-scored replacement.

    The row's key is SPS's text key, a hash of the grant's title and abstract,
    so a re-score of the same row (taxonomy or prompt change) reads the same
    text and the stage still applies. An out-of-date ``stage_prompt_version``
    rides along too, so the stage pass still refreshes it.
    """
    if not existing:
        return False
    copied = False
    for attr in STAGE_ATTRS:
        if attr in existing:
            item[attr] = existing[attr]
            copied = True
    for attr in SUBSTAGE_ATTRS:
        if attr in existing:
            item[attr] = existing[attr]
    return copied


def stage_attrs(stage: str, confidence: Optional[str]) -> dict:
    attrs = {"translational_stage": stage, "translational_stage_source": STAGE_SOURCE,
             "stage_prompt_version": STAGE_PROMPT_VERSION}
    if confidence:
        attrs["translational_stage_confidence"] = confidence
    return attrs


@dataclass
class StageRead:
    stage: Optional[str] = None
    confidence: Optional[str] = None
    usage: list = field(default_factory=list)  # [(model, input_tokens, output_tokens)]
    error: Optional[str] = None
    systemic: Optional[str] = None


def read_stage(inp: AreaInput, client) -> StageRead:
    """One publication-prompt call for ``inp``. Never raises.

    ``client`` is the run's ``MeteredBedrockClient``; its usage and errors are
    reset first, so the result's ``usage`` is this call's spend alone.
    """
    client.usage, client.errors = [], []
    try:
        result = generate_synopsis(
            pmid=f"{inp.kind}:{inp.text_key}", title=inp.title,
            journal=inp.synopsis_context() or None, year=inp.start_year,
            abstract=inp.text, client=client,
        )
    except Exception as exc:  # noqa: BLE001 - one grant never aborts the pass
        return StageRead(usage=list(client.usage), error=f"{type(exc).__name__}: {exc}",
                         systemic=systemic_error(client.errors))
    usage = list(client.usage)
    if result.model == GPT5_MODEL:  # the OpenAI fallback never reaches the meter
        usage.append((GPT5_MODEL, result.input_tokens, result.output_tokens))
    if not result.synopsis:
        return StageRead(usage=usage, error=f"stage: {result.error or 'empty response'}",
                         systemic=systemic_error(client.errors))
    return StageRead(stage=result.stage, confidence=result.stage_confidence if result.stage
                     else None, usage=usage)
