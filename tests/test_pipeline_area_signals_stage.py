"""pipeline_area_signals.stage + the run's stage pass: translational stages for
full-text grants.

Covers who gets a stage (full-text grants only), the attributes written and the
omit rules, the stage pass's selection (rows missing the current
``stage_prompt_version``), dry run, the cost ceiling and the breaker, and that
no path that rewrites an AREASIGNAL row loses a stored stage. Same table and
Bedrock fakes as test_pipeline_area_signals_run. Fixtures are synthetic.
"""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal

from botocore.exceptions import ClientError

from pipeline_area_signals import drain, prompts, run as run_mod, signals, stage
from pipeline_enrichment.prompts import SYNOPSIS_SYSTEM
from test_pipeline_area_signals_run import (
    FakeConverse, TV, do_run, inp, make_table, stage_rows,
)

ABSTRACT = ("Synthetic grant abstract describing aims, methods and expected outcomes "
            "of a funded research project.")
assert stage.usable_abstract(ABSTRACT)

# sha256 of pipeline_enrichment.prompts.SYNOPSIS_SYSTEM when STAGE_PROMPT_VERSION
# was last set.
SYNOPSIS_SYSTEM_SHA256 = "5de375cd344b85a770bc0be9eebb0652c1d3359135cc77e14fc69b651177434e"

STAGE_PK = "AREASIGNAL#grant:{}"


class StageConverse(FakeConverse):
    """FakeConverse that also answers the publication (stage) prompt."""

    def __init__(self, *, stage_="T1", confidence="high", deny_stage=None, **kw):
        super().__init__(**kw)
        self.stage = stage_
        self.confidence = confidence
        self.deny_stage = deny_stage
        self.stage_calls = 0
        self.stage_users = []

    def converse(self, **kw):
        system = " ".join(s.get("text", "") for s in kw.get("system", []))
        if "translational research spectrum" not in system:
            return super().converse(**kw)
        self.calls += 1
        self.stage_calls += 1
        self.stage_users.append(kw["messages"][0]["content"][0]["text"])
        if self.deny_stage:
            raise ClientError({"Error": {"Code": self.deny_stage, "Message": "denied"}},
                              "Converse")
        body = {"synopsis": "Synthetic publication-style synopsis of the grant",
                "stage": self.stage, "stage_confidence": self.confidence}
        return {"output": {"message": {"content": [{"text": json.dumps(body)}]}},
                "usage": {"inputTokens": 900, "outputTokens": 40}, "stopReason": "end_turn"}


def grant(key, **over):
    over.setdefault("text", ABSTRACT)
    return inp("grant", key, **over)


def scored(key, kind="grant", **over):
    """A grant scored under the current taxonomy and prompt (not due for scoring)."""
    fields = {"text": ABSTRACT, "status": "scored", "taxonomy_version": TV,
              "prompt_version": prompts.PROMPT_VERSION, **over}
    return inp(kind, key, **fields)


def row(key, kind="grant", **over):
    r = {"PK": signals.signal_pk(kind, key), "SK": "META", "kind": kind, "text_key": key,
         "mode": "full", "synopsis": "Stored grant synopsis", "topic_scores": [],
         "taxonomy_version": TV}
    r.update(over)
    return r


def staged(**over):
    attrs = stage.stage_attrs("T2", "medium")
    attrs.update(over)
    return attrs


def signal(table, key, kind="grant"):
    return table.store.get((signals.signal_pk(kind, key), "META"))


# --- the prompt and the rule ---------------------------------------------------------------

def test_stage_prompt_is_pinned():
    """A change to the publication prompt changes what a grant's stage means.
    Decide whether to bump stage.STAGE_PROMPT_VERSION (re-stages every full-text
    grant, about $0.003 each), then update the hash here."""
    assert hashlib.sha256(SYNOPSIS_SYSTEM.encode()).hexdigest() == SYNOPSIS_SYSTEM_SHA256


def test_wants_stage_only_for_full_text_grants():
    assert stage.wants_stage({"kind": "grant", "mode": "full", "text": ABSTRACT})
    assert not stage.wants_stage({"kind": "grant", "mode": "title", "text": ABSTRACT})
    assert not stage.wants_stage({"kind": "trial", "mode": "full", "text": ABSTRACT})
    assert not stage.wants_stage({"kind": "grant", "mode": "full", "text": "Too short."})
    # Whitespace does not count toward the abstract minimum.
    assert not stage.wants_stage({"kind": "grant", "mode": "full",
                                  "text": "a \r\n\r\n" + " " * 80})


def test_stage_attrs_omit_rules():
    assert stage.stage_attrs("T0", "low") == {
        "translational_stage": "T0", "translational_stage_confidence": "low",
        "translational_stage_source": "abstract",
        "stage_prompt_version": stage.STAGE_PROMPT_VERSION}
    assert "translational_stage_confidence" not in stage.stage_attrs("NA", None)


# --- a new grant is staged the night it is scored -----------------------------------------

def test_full_text_grant_gets_stage_attributes():
    table = make_table([grant("g1", funder="Synthetic Funder", mechanism="R01")])
    fake = StageConverse()
    code, summary, alerts = do_run(table, fake)

    assert code == 0 and alerts == []
    assert summary["outcomes"] == {"scored": 1}
    assert fake.stage_calls == 1 and fake.calls == 4   # synopsis + screen + dense + stage
    r = signal(table, "g1")
    assert r["translational_stage"] == "T1"
    assert r["translational_stage_confidence"] == "high"
    assert r["translational_stage_source"] == "abstract"
    assert r["stage_prompt_version"] == stage.STAGE_PROMPT_VERSION
    # The grant synopsis and area scores are the grant prompt's, untouched.
    assert r["synopsis"] == "Synthetic synopsis"
    assert r["topic_scores"][0]["score"] == Decimal("0.8")
    # The stage call is the publication prompt, with the grant's funder as context.
    (user,) = fake.stage_users
    assert user.startswith("Title: Synthetic grant g1\nJournal: Synthetic Funder R01\nYear: 2023\n")
    assert summary["grant_stages_written"] == 1 and summary["grant_stages_due"] == 1
    (ledger,) = stage_rows(table)
    assert ledger["records_written"] == 2
    assert ledger["tunable_inputs"]["grant_stages_written"] == 1
    assert ledger["tunable_inputs"]["stage_prompt_version"] == stage.STAGE_PROMPT_VERSION
    assert ledger["cost_observed_usd"] > 0


def test_title_only_grants_and_trials_get_no_stage():
    table = make_table([grant("g1", mode="title"), inp("trial", "t1", text=ABSTRACT),
                        grant("g2", text="Short funder text.")])
    fake = StageConverse()
    code, summary, _ = do_run(table, fake)
    assert code == 0 and summary["outcomes"] == {"scored": 3}
    assert fake.stage_calls == 0
    for kind, key in (("grant", "g1"), ("trial", "t1"), ("grant", "g2")):
        assert not set(stage.STAGE_ATTRS) & set(signal(table, key, kind))
    assert summary["grant_stages_due"] == 0


def test_invalid_stage_is_omitted_and_asked_again_next_run():
    table = make_table([grant("g1")])
    fake = StageConverse(stage_="T5")
    _, summary, _ = do_run(table, fake)
    assert summary["grant_stages_invalid"] == 1 and summary["grant_stages_written"] == 0
    assert not set(stage.STAGE_ATTRS) & set(signal(table, "g1"))

    fake.stage, fake.confidence = "NA", "sure"   # valid stage, invalid confidence
    _, summary, _ = do_run(table, fake)
    assert fake.stage_calls == 2 and summary["grant_stages_written"] == 1
    r = signal(table, "g1")
    assert r["translational_stage"] == "NA"
    assert "translational_stage_confidence" not in r
    assert r["stage_prompt_version"] == stage.STAGE_PROMPT_VERSION


def test_stage_is_not_asked_again_once_current():
    table = make_table([grant("g1")])
    fake = StageConverse()
    do_run(table, fake)
    _, summary, _ = do_run(table, fake)
    assert fake.stage_calls == 1 and summary["due"] == 0 and summary["grant_stages_due"] == 0


# --- the catch-up pass -----------------------------------------------------------------

def test_stage_pass_selects_only_rows_missing_the_current_version():
    table = make_table([
        scored("current"), row("current", **staged()),
        scored("old"), row("old", **staged(translational_stage="T0",
                                           stage_prompt_version="2000-01-01")),
        scored("none"), row("none"),
        scored("title", mode="title"), row("title", mode="title"),
        scored("trial", kind="trial"), row("trial", kind="trial"),
        scored("norow"),
    ])
    fake = StageConverse(stage_="T3-4", confidence=None)
    code, summary, _ = do_run(table, fake)

    assert code == 0 and summary["due"] == 0
    assert fake.calls == fake.stage_calls == 2          # no scoring
    assert summary["grant_stages_due"] == 2 and summary["grant_stages_written"] == 2
    assert signal(table, "current")["translational_stage"] == "T2"   # untouched
    for key in ("old", "none"):
        r = signal(table, key)
        assert r["translational_stage"] == "T3-4"
        assert r["stage_prompt_version"] == stage.STAGE_PROMPT_VERSION
        assert "translational_stage_confidence" not in r   # the old row's is removed
        assert r["synopsis"] == "Stored grant synopsis"
    assert not set(stage.STAGE_ATTRS) & set(signal(table, "title"))
    assert not set(stage.STAGE_ATTRS) & set(signal(table, "trial", "trial"))
    assert signal(table, "norow") is None                 # never creates a row


def test_stage_pass_skipped_for_a_trial_only_run():
    table = make_table([scored("g1"), row("g1")])
    fake = StageConverse()
    _, summary, _ = do_run(table, fake, kinds=("trial",))
    assert fake.stage_calls == 0 and summary["grant_stages_due"] == 0


def test_limit_caps_the_stage_pass():
    table = make_table([x for n in range(3) for x in (scored(f"g{n}"), row(f"g{n}"))])
    fake = StageConverse()
    _, summary, _ = do_run(table, fake, limit=2)
    assert fake.stage_calls == 2 and summary["grant_stages_due"] == 2


def test_dry_run_counts_stages_and_writes_nothing():
    table = make_table([
        grant("new"),                                   # scored and staged this run
        scored("missing"), row("missing"),
        scored("current"), row("current", **staged()),
        scored("title", mode="title"), row("title", mode="title"),
    ])
    fake = StageConverse()
    code, summary, alerts = do_run(table, fake, dry_run=True)
    assert code == 0 and alerts == []
    assert summary["grant_stages_due"] == 2
    assert Decimal(summary["estimated_stage_usd"]) == 2 * stage.EST_STAGE_USD
    # One full grant to score ($0.02) plus two stage calls.
    assert Decimal(summary["estimated_usd"]) == Decimal("0.02") + 2 * stage.EST_STAGE_USD
    assert fake.calls == 0
    table.put_item.assert_not_called()
    table.update_item.assert_not_called()
    assert stage_rows(table) == []


def _needs_stage_table(n):
    return make_table([x for i in range(n) for x in (scored(f"g{i}"), row(f"g{i}"))])


def test_cost_ceiling_stops_the_stage_pass():
    table = _needs_stage_table(5)
    fake = StageConverse()
    _, summary, alerts = do_run(table, fake, workers=1, max_cost_usd=Decimal("0.005"))
    written = summary["grant_stages_written"]
    assert summary["run_status"] == "budget_stopped"
    assert 1 <= written < 5 and fake.stage_calls == written
    assert summary["grant_stages_not_reached"] == 5 - written
    assert [a[0] for a in alerts] == ["WARN"]
    assert Decimal(summary["measured_usd"]) <= Decimal("0.005")


def test_ceiling_below_one_stage_call_makes_no_call():
    table = _needs_stage_table(2)
    fake = StageConverse()
    _, summary, _ = do_run(table, fake, max_cost_usd=Decimal("0.001"))
    assert fake.stage_calls == 0 and summary["grant_stages_not_reached"] == 2
    assert summary["run_status"] == "budget_stopped"


def test_scoring_stopped_at_the_ceiling_skips_the_stage_pass():
    table = make_table([grant(str(n)) for n in range(3)] + [scored("old"), row("old")])
    fake = StageConverse()
    _, summary, _ = do_run(table, fake, workers=1, max_cost_usd=Decimal("0.03"))
    assert summary["run_status"] == "budget_stopped"
    assert fake.stage_calls == 0 and summary["grant_stages_due"] == 0


def test_systemic_error_in_the_stage_pass_opens_the_breaker(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    table = _needs_stage_table(6)
    fake = StageConverse(deny_stage="AccessDeniedException")
    code, summary, alerts = do_run(table, fake, workers=2)
    assert code == 1 and summary["run_status"] == "aborted"
    assert [a[0] for a in alerts] == ["ERROR"]
    assert summary["grant_stage_errors"] == 2 and summary["grant_stages_not_reached"] == 4
    assert stage_rows(table)[-1]["status"] == "failed"
    assert all(not set(stage.STAGE_ATTRS) & set(signal(table, f"g{i}")) for i in range(6))


def test_a_streak_of_stage_failures_opens_the_breaker(monkeypatch):
    monkeypatch.setattr(run_mod, "BREAKER_STREAK", 3)
    monkeypatch.setattr(stage, "generate_synopsis", lambda **kw: _empty(kw))
    table = _needs_stage_table(5)
    code, summary, _ = do_run(table, StageConverse(), workers=1)
    assert code == 1 and summary["run_status"] == "aborted"
    assert summary["grant_stage_errors"] == 3 and summary["grant_stages_not_reached"] == 2


def _empty(kw):
    from pipeline_enrichment.synopsis import SynopsisResult
    return SynopsisResult(pmid=kw["pmid"], synopsis=None, model="m", input_tokens=0,
                          output_tokens=0, error="empty")


def test_a_failed_stage_call_is_not_written_and_does_not_fail_the_run(monkeypatch):
    table = _needs_stage_table(1)
    monkeypatch.setattr(stage, "generate_synopsis", lambda **kw: _empty(kw))
    code, summary, alerts = do_run(table)
    assert code == 0 and alerts == [] and summary["grant_stage_errors"] == 1
    assert "stage_prompt_version" not in signal(table, "g0")


# --- rewrites never lose a stage ------------------------------------------------------

def test_taxonomy_rescore_carries_the_stored_stage_without_a_call():
    item = scored("g1", taxonomy_version="taxonomy_v2@0123456789ab")
    table = make_table([item, row("g1", taxonomy_version="taxonomy_v2@0123456789ab",
                                  input_hash="0" * 64, **staged())])
    fake = StageConverse()
    _, summary, _ = do_run(table, fake)
    assert summary["outcomes"] == {"scored": 1}
    assert fake.stage_calls == 0 and summary["grant_stages_carried"] == 1
    r = signal(table, "g1")
    assert r["taxonomy_version"] == TV and r["synopsis"] == "Synthetic synopsis"
    assert {a: r.get(a) for a in stage.STAGE_ATTRS} == staged()


def test_rescore_of_an_out_of_date_stage_is_refreshed_the_same_run():
    item = scored("g1", taxonomy_version="taxonomy_v2@0123456789ab")
    table = make_table([item, row("g1", taxonomy_version="taxonomy_v2@0123456789ab",
                                  **staged(stage_prompt_version="2000-01-01"))])
    fake = StageConverse(stage_="T0", confidence="low")
    _, summary, _ = do_run(table, fake)
    assert summary["outcomes"] == {"scored": 1} and fake.stage_calls == 1
    r = signal(table, "g1")
    assert r["translational_stage"] == "T0" and r["translational_stage_confidence"] == "low"
    assert r["stage_prompt_version"] == stage.STAGE_PROMPT_VERSION


def test_crash_recovery_reuse_keeps_the_stage():
    item = grant("g1")   # pending, but its row is current: the reuse path
    table = make_table([item, row("g1", input_hash=signals.AreaInput.from_item(item).input_hash(),
                                  **staged())])
    fake = StageConverse()
    _, summary, _ = do_run(table, fake)
    assert summary["outcomes"] == {"reused": 1} and fake.calls == 0
    assert signal(table, "g1")["translational_stage"] == "T2"


# --- the write --------------------------------------------------------------------------

def test_set_stage_never_creates_a_row():
    table = make_table([])
    assert drain.set_stage(table, "grant", "gone", stage.stage_attrs("T1", "high")) is False
    assert table.store == {}


def test_set_stage_expression_names_only_used_placeholders():
    table = make_table([row("g1", **staged())])
    assert drain.set_stage(table, "grant", "g1", stage.stage_attrs("T1", None))
    assert drain.set_stage(table, "grant", "g1", stage.stage_attrs("T1", "high"))
    for call in table.update_item.call_args_list:
        kw = call.kwargs
        expr = kw["UpdateExpression"] + " " + kw["ConditionExpression"]
        for name in kw["ExpressionAttributeNames"]:
            assert re.search(re.escape(name) + r"\b", expr), name
        for value in kw["ExpressionAttributeValues"]:
            assert re.search(re.escape(value) + r"\b", expr), value
    assert signal(table, "g1")["translational_stage_confidence"] == "high"
