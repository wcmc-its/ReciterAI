"""scripts/t0_substage.py: the pure pieces, the no-raise contract and the write path."""
from __future__ import annotations

import csv
import io
import json
from unittest.mock import patch

from pipeline_enrichment import prompts
from unittest.mock import MagicMock

from botocore.exceptions import ClientError

from pipeline_area_signals import stage
from scripts import t0_substage as mod
from utils.bedrock_client import SONNET_MODEL, BedrockCallResult, BedrockEmptyContentError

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


def bedrock(reply=None, error=None):
    client = MagicMock()
    client.call_with_usage.side_effect = error
    client.call_with_usage.return_value = reply
    return patch.object(mod, "get_default_bedrock_client", return_value=client), client


def reply(text):
    return BedrockCallResult(text=text, input_tokens=500, output_tokens=20, stop_reason="end_turn")


def test_classify_returns_labels_and_cost():
    p, client = bedrock(reply(json.dumps({"in_vivo": True, "therapeutic_intervention": True,
                                          "confidence": "medium"})))
    with p:
        out = mod.classify(ITEM)
    kwargs = client.call_with_usage.call_args.kwargs
    assert kwargs["messages"][0]["content"] == "Title: A & B\nAbstract: Mice were dosed."
    assert kwargs["model"] == SONNET_MODEL
    assert (out["in_vivo"], out["therapeutic_intervention"], out["confidence"]) == (True, True, "medium")
    assert out["model"] == SONNET_MODEL and out["usd"] > 0 and out["error"] == ""


def test_classify_never_raises_and_a_filtered_item_gets_no_label():
    p, _ = bedrock(error=RuntimeError("boom"))
    with p:
        out = mod.classify(ITEM)
    assert out["error"] == "boom" and out["in_vivo"] == ""

    p, _ = bedrock(reply('{"in_vivo": "yes"}'))
    with p:
        assert mod.classify(ITEM)["error"] == "no valid answer in response"

    p, _ = bedrock(error=BedrockEmptyContentError(stop_reason="content_filtered", model=SONNET_MODEL))
    with p:
        out = mod.classify(ITEM)
    assert out["error"] == mod.FILTERED and out["in_vivo"] == "" and out["usd"] == 0.0


def test_no_other_vendor():
    src = open(mod.__file__).read()
    assert "openai" not in src.lower() and "call_with_fallback" not in src


def answered(item, **over):
    return {**{k: item.get(k, "") for k in mod.CSV_FIELDS}, "in_vivo": True,
            "therapeutic_intervention": False, "confidence": "high", "usd": 1.0, "error": "", **over}


def test_run_writes_rows_and_stops_at_max_usd():
    items = [dict(ITEM, id=str(i)) for i in range(mod.BATCH * 3)]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=mod.CSV_FIELDS)
    writer.writeheader()
    s = mod.run(items, writer, max_usd=float(mod.BATCH), classify_fn=answered)
    assert len(s["results"]) == mod.BATCH  # one batch reaches the cap; no second batch starts
    assert len(buf.getvalue().splitlines()) == mod.BATCH + 1
    assert "abstract" not in mod.CSV_FIELDS  # the CSV never carries abstract text
    assert "T0: 32; in vivo 32; tests a therapy 0; both 0" in mod.summarize(s["results"])
    assert s["written"] == 0  # no table: dry run


def test_build_update_targets_the_items_own_row_and_never_creates_one():
    paper = mod.build_update(answered(ITEM))
    assert paper["Key"] == {"PK": "IMPACT#pmid_42", "SK": "SCORE"}
    assert paper["ConditionExpression"] == "attribute_exists(PK)"
    assert paper["ExpressionAttributeValues"] == {
        ":i": True, ":t": False, ":v": mod.SUBSTAGE_PROMPT_VERSION, ":c": "high"}
    grant = mod.build_update(answered(dict(ITEM, kind="grant", id="abc"), confidence=""))
    assert grant["Key"] == {"PK": "AREASIGNAL#grant:abc", "SK": "META"}
    assert grant["UpdateExpression"].endswith("REMOVE substage_confidence")
    assert ":c" not in grant["ExpressionAttributeValues"]
    # Every attribute written is one the area-signals re-score carries over.
    for attr in ("in_vivo", "therapeutic_intervention", "substage_prompt_version"):
        assert attr in paper["UpdateExpression"] and attr in stage.SUBSTAGE_ATTRS


def test_apply_writes_only_answered_items_and_counts_a_vanished_row():
    items = [dict(ITEM, id=str(i)) for i in range(3)]
    table = MagicMock()
    table.update_item.side_effect = [None, ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")]

    def fake(item):
        return answered(item, error=mod.FILTERED if item["id"] == "2" else "")

    s = mod.run(items, None, None, classify_fn=fake, table=table)
    assert table.update_item.call_count == 2  # the filtered item is never written
    assert (s["written"], s["gone"], s["write_errors"]) == (1, 1, 0)
    assert mod.failure(s) == ""  # a filtered item does not fail the run


def test_consecutive_write_errors_abort_and_fail_the_run():
    items = [dict(ITEM, id=str(i)) for i in range(mod.BATCH * 2)]
    table = MagicMock()
    table.update_item.side_effect = ConnectionError("down")
    s = mod.run(items, None, None, classify_fn=answered, table=table)
    assert table.update_item.call_count == mod.MAX_CONSECUTIVE_WRITE_ERRORS
    assert len(s["results"]) == mod.BATCH and "consecutive write errors" in mod.failure(s)


def test_failure_when_every_call_errors():
    s = {"aborted": "", "write_errors": 0, "written": 0,
         "results": [answered(ITEM, error="throttled")]}
    assert "nothing was labelled" in mod.failure(s)


def test_carry_over_keeps_substage_labels_on_a_rescore():
    existing = {"translational_stage": "T0", "in_vivo": True, "therapeutic_intervention": False,
                "substage_prompt_version": mod.SUBSTAGE_PROMPT_VERSION}
    item: dict = {}
    assert stage.carry_over(existing, item)
    assert item["in_vivo"] is True and item["therapeutic_intervention"] is False
    assert not stage.carry_over({"in_vivo": True}, {})  # labels alone are not a carried stage


def test_scheduled_command_parses():
    import shlex
    from pathlib import Path
    task = json.loads((Path(mod.__file__).resolve().parents[1] / "infra" /
                       "ecs_task_definition.json").read_text())
    cmd = task["containerDefinitions"][0]["command"]
    assert cmd[:2] == ["sh", "-c"] and cmd[2].startswith("python -m scripts.run_daily_enrichment; rc=$?;")
    assert cmd[2].endswith("exit $rc")  # the task's exit code stays the enrichment job's
    calls = [shlex.split(c) for c in cmd[2].split(";") if "scripts.t0_substage" in c]
    assert sorted(c[c.index("--kind") + 1] for c in calls) == ["grant", "paper"]
    for c in calls:
        with patch.object(mod, "load_papers", return_value=[]), \
             patch.object(mod, "load_grants", return_value=[]), \
             patch.object(mod, "get_table"), patch.object(mod, "_write_ledger") as ledger:
            assert mod.main(c[3:]) == 0
        assert ledger.call_args.args[-1] == ""
        assert "--apply" in c and float(c[c.index("--max-usd") + 1]) <= 5
