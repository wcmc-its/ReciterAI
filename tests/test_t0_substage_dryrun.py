"""scripts/t0_substage_dryrun.py — the pure pieces and the no-raise, no-write contract."""
from __future__ import annotations

import csv
import io
import json
from unittest.mock import patch

from pipeline_enrichment import prompts
from pipeline_enrichment.llm_call import LLMCallResult
from scripts import t0_substage_dryrun as mod
from utils.bedrock_client import SONNET_MODEL

ITEM = {"kind": "paper", "id": "42", "year": 2022, "stage": "T0", "stage_confidence": "high",
        "title": "A &amp; B", "abstract": "Mice were dosed."}


def test_parse_substage_accepts_only_real_booleans():
    assert mod.parse_substage({"in_vivo": True, "therapeutic_intervention": False,
                               "confidence": "high"}) == (True, False, "high")
    assert mod.parse_substage({"in_vivo": False, "therapeutic_intervention": True,
                               "confidence": "certain"}) == (False, True, None)
    assert mod.parse_substage({"in_vivo": "true", "therapeutic_intervention": False}) is None
    assert mod.parse_substage({"in_vivo": True}) is None
    assert mod.parse_substage(None) is None


def test_sample_is_seeded_and_whole_when_no_limit():
    items = list(range(100))
    assert mod.sample(items, None, 0) == items
    assert mod.sample(items, 500, 0) == items
    assert mod.sample(items, 10, 0) == mod.sample(items, 10, 0)
    assert len(set(mod.sample(items, 10, 0))) == 10


def test_prompt_is_separate_from_the_stage_prompts():
    # The substage prompt must not ride on the synopsis prompt: that would move
    # PROMPT_VERSION and re-score everything.
    assert "in_vivo" not in prompts.SYNOPSIS_SYSTEM
    assert "in_vivo" not in prompts.STAGE_FROM_SYNOPSIS_SYSTEM
    assert '"in_vivo": true|false' in mod.SUBSTAGE_SYSTEM


def test_classify_returns_labels_and_cost():
    reply = LLMCallResult(text=json.dumps({"in_vivo": True, "therapeutic_intervention": True,
                                           "confidence": "medium"}),
                          input_tokens=500, output_tokens=20, model=SONNET_MODEL)
    with patch.object(mod, "call_with_fallback", return_value=reply) as call:
        out = mod.classify(ITEM)
    assert call.call_args.kwargs["user_prompt"] == "Title: A & B\nAbstract: Mice were dosed."
    assert (out["in_vivo"], out["therapeutic_intervention"], out["confidence"]) == (True, True, "medium")
    assert out["model"] == SONNET_MODEL and out["usd"] > 0 and out["error"] == ""


def test_classify_never_raises():
    with patch.object(mod, "call_with_fallback", side_effect=RuntimeError("boom")):
        out = mod.classify(ITEM)
    assert out["error"] == "boom" and out["in_vivo"] == ""

    bad = LLMCallResult(text='{"in_vivo": "yes"}', input_tokens=1, output_tokens=1, model=SONNET_MODEL)
    with patch.object(mod, "call_with_fallback", return_value=bad):
        assert mod.classify(ITEM)["error"] == "no valid answer in response"


def test_run_writes_rows_and_stops_at_max_usd():
    items = [dict(ITEM, id=str(i)) for i in range(mod.BATCH * 3)]

    def fake(item):
        return {**{k: item.get(k, "") for k in mod.CSV_FIELDS}, "in_vivo": True,
                "therapeutic_intervention": False, "usd": 1.0, "error": ""}

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=mod.CSV_FIELDS)
    writer.writeheader()
    results = mod.run(items, writer, max_usd=float(mod.BATCH), classify_fn=fake)
    assert len(results) == mod.BATCH  # one batch reaches the cap; no second batch starts
    assert len(buf.getvalue().splitlines()) == mod.BATCH + 1
    assert "abstract" not in mod.CSV_FIELDS  # the CSV never carries abstract text
    assert "T0: 32; in vivo 32; tests a therapy 0; both 0" in mod.summarize(results)


def test_script_has_no_write_path():
    src = open(mod.__file__).read()
    for call in ("update_item", "put_item", "batch_writer", "delete_item"):
        assert call not in src
