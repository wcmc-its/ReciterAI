"""Shape of the weekly wide stage backfill task and rule (#528)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from scripts import backfill_synopsis_stage_wide as mod

INFRA = Path(__file__).resolve().parent.parent / "infra"
TASK_DEF = json.loads((INFRA / "stage_backfill_task_definition.json").read_text())
ENRICHMENT = json.loads((INFRA / "ecs_task_definition.json").read_text())
RULES = {r["name"]: r for r in json.loads((INFRA / "eventbridge.json").read_text())["rules"]}
CONTAINER = TASK_DEF["containerDefinitions"][0]


def test_scheduled_command_applies_under_a_spend_cap_and_parses():
    cmd = CONTAINER["command"]
    assert cmd[:3] == ["python", "-m", "scripts.backfill_synopsis_stage_wide"]
    assert "--apply" in cmd and "--max-usd" in cmd
    # The script's own parser accepts the scheduled arguments.
    with patch.object(mod, "_backfill", return_value=(0, {"usd": 0.0, "written": 0, "aborted": "",
                                                          "write_errors": 0})) as run, \
         patch.object(mod, "_write_ledger"):
        assert mod.main(cmd[3:]) == 0
    args = run.call_args.args[0]
    assert args.apply and args.max_usd == 10


def test_reuses_the_enrichment_role_secrets_and_log_group():
    enr = ENRICHMENT["containerDefinitions"][0]
    assert TASK_DEF["family"] == "reciterai-stage-backfill"
    assert TASK_DEF["taskRoleArn"] == ENRICHMENT["taskRoleArn"]
    assert CONTAINER["secrets"] == enr["secrets"]
    assert CONTAINER["logConfiguration"]["options"]["awslogs-group"] == "/ecs/reciterai-enrichment"


def test_rule_is_weekly_after_enrichment_and_targets_the_family():
    rule = RULES["reciterai-stage-backfill-weekly"]
    assert rule["schedule_expression"] == "cron(0 12 ? * WED *)"
    assert rule["target"]["kind"] == "ecs"
    assert rule["target"]["task_definition_template"].endswith("task-definition/reciterai-stage-backfill")
    assert rule["target"]["role_arn_template"].endswith("role/reciterai-eventbridge-invoke-ecs")
