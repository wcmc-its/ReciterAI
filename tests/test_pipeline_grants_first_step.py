"""What a grant is about and what is due first: synthetic pages only."""
from unittest.mock import MagicMock

import pytest

from pipeline_grants import first_step as F

TODAY = "2027-01-01"
TEXT = ("LUMEN. What if every person with narcolepsy could be treated as an individual? Track 3: choosing and testing "
        "interventions. You must first submit a Solution Summary. Track 1: October 21, 2026. "
        "Track 3: January 19, 2027 (3:00PM ET). Full proposals follow.")
READ = {"subject": "narcolepsy", "subject_quote": "What if every person with narcolepsy could be treated as an individual?",
        "step": "pre-proposal", "step_name": "Solution Summary", "step_date": "2027-01-19", "step_time": "3:00 PM ET",
        "required": "yes", "step_quote": "You must first submit a Solution Summary"}


def row(**kw):
    return {"opportunity_id": "funder_page:lumen-3", "source": "funder_page", "source_url": "https://a.example.org/lumen",
            "title": "LUMEN Track 3", "sponsor": "Example Agency", "synopsis": "Choosing and testing interventions.",
            "status": "open", "due_date": "2027-01-19", "is_research": True, "subject": "", "first_step": {}, **kw}


def step(attrs):
    return {k: v["S"] for k, v in attrs["first_step"]["M"].items()}


def test_keeps_what_the_page_says_and_puts_a_missing_subject_in_the_synopsis():
    got = F.checked(READ, row(), TEXT, TODAY)
    assert got["subject"] == {"S": "narcolepsy"}
    assert step(got) == {"date": "2027-01-19", "kind": "pre-proposal", "name": "Solution Summary", "time": "3:00 PM ET",
                         "required": "yes", "read_at": TODAY}
    assert got["synopsis"]["S"] == READ["subject_quote"] + " Choosing and testing interventions."


def test_a_synopsis_that_names_the_subject_is_left_alone():
    assert "synopsis" not in F.checked(READ, row(synopsis="Narcolepsy interventions."), TEXT, TODAY)


@pytest.mark.parametrize("change", [{"step_quote": "Send a Solution Summary by mail"}, {"step_date": "2027-02-19"},
                                    {"step_date": None}, {"step": "other"}])
def test_a_step_the_page_does_not_bear_out_is_unknown(change):
    got = step(F.checked({**READ, **change}, row(), TEXT, TODAY))
    assert got == {"date": "2027-01-19", "kind": "unknown", "name": "", "time": "", "required": "unknown", "read_at": TODAY}


@pytest.mark.parametrize("quote,kind", [
    ("first submit a Solution Summary ... Track 3: January 19, 2027", "pre-proposal"),
    ("You must first submit a Solution Summary. Track 3: January 19, 2027 (3:00PM ET).", "pre-proposal"),
    ("You must first submit a Solution Summary. Send it by mail only.", "unknown"),
])
def test_every_sentence_of_a_quote_must_be_on_the_page(quote, kind):
    assert step(F.checked({**READ, "step_quote": quote}, row(), TEXT, TODAY))["kind"] == kind


@pytest.mark.parametrize("seen,says", [("2026-10-21", "FIRST STEP PASSED"), ("2027-02-19", "CHECK DATE")])
def test_another_date_is_logged_and_never_written(seen, says, caplog):
    got = F.checked({**READ, "step_date": seen}, row(), TEXT, TODAY)
    assert says in caplog.text and step(got)["date"] == "2027-01-19" and "due_date" not in got


@pytest.mark.parametrize("kind,name,shown", [
    ("letter of intent", "Mandatory Letter of Intent (LOI) to Propose", "Letter of intent"),
    ("letter of intent", "Letter of Inquiry", "Letter of inquiry"), ("letter of intent", "LOI", ""),
    ("pre-proposal", "Required Concept Paper (2 pages)", "Concept Paper"), ("application", "Full Proposals", ""),
])
def test_step_names(kind, name, shown):
    assert F._step_name(kind, name) == shown


def test_any_field_is_not_a_subject():
    text = TEXT + " It funds basic, translational, or applied biomedical sciences."
    got = F.checked({**READ, "subject": "basic, translational, or applied biomedical sciences"}, row(), text, TODAY)
    assert got["subject"] == {"S": ""}


def test_words_not_on_the_page_are_dropped():
    got = F.checked({**READ, "subject": "sleep apnea", "step_name": "White Paper", "step_time": "5:00 PM ET"}, row(), TEXT, TODAY)
    assert got["subject"] == {"S": ""} and "synopsis" not in got
    assert step(got)["name"] == step(got)["time"] == ""


def test_a_missing_answer_is_unknown_never_an_error():
    got = F.checked({}, row(), TEXT, TODAY)
    assert got["subject"] == {"S": ""} and step(got)["kind"] == "unknown"


DONE = {"date": "2027-01-19", "kind": "application", "read_at": "2026-12-20"}


@pytest.mark.parametrize("change,due", [
    ({}, True),
    ({"first_step": DONE, "subject": "narcolepsy"}, False),
    ({"first_step": {**DONE, "date": "2026-07-19"}, "subject": "narcolepsy"}, True),  # the date has moved
    ({"first_step": {**DONE, "kind": "unknown"}, "subject": "narcolepsy"}, False),
    ({"first_step": {**DONE, "kind": "unknown", "read_at": "2026-12-01"}, "subject": "narcolepsy"}, True),
    ({"first_step": {**DONE, "read_at": "2026-12-01"}}, True),  # no subject yet
    ({"source": "grants_gov"}, False), ({"status": "closed"}, False), ({"due_date": "2026-12-31"}, False),
    ({"is_research": False}, False), ({"source_url": ""}, False),
])
def test_which_grants_are_read(change, due):
    assert F.needs_read(row(**change), TODAY) is due


def test_run_writes_only_with_apply_and_goes_on_after_a_failure(monkeypatch):
    rows = [row(opportunity_id="b", due_date="2027-03-01"), row(opportunity_id="a"), row(opportunity_id="c", source_url="https://gone.example.org")]
    monkeypatch.setattr(F, "load_rows", lambda client: rows)
    written = []
    monkeypatch.setattr(F, "apply_wcm_update", lambda client, oid, attrs: written.append(oid))
    bedrock = MagicMock()
    fetch = lambda url: None if "gone" in url else {"url": url, "text": TEXT, "links": []}  # noqa: E731
    for apply in (False, True):
        bedrock.call_json.side_effect = [READ, ValueError("bad reply")]  # soonest first, so "a" is the good one
        got = F.run(apply=apply, client=MagicMock(), bedrock=bedrock, fetch=fetch, today=TODAY)
        assert (got["read"], got["failed"], got["unreadable"], got["synopsis_changed"]) == (1, 1, 1, 1)
        assert written == (["a"] if apply else [])
        assert "2027-01-19" not in str(bedrock.call_json.call_args_list[-2].kwargs["messages"]).replace(TEXT, "")
