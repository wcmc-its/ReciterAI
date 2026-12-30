"""NIH deadlines: Grants.gov's date is the day the listing closes, not a due date."""
from unittest.mock import MagicMock

import pytest

import pipeline_grants.ingest as ingest
from pipeline_grants.nih_dates import due_dates, next_due_date
from pipeline_grants.safe_fetch import FetchRejected

TODAY = "2026-12-30"
GUIDE = "https://grants.nih.gov/grants/guide/pa-files/PAR-00-001.html"


def _table(*rows):
    head = ("<tr><th>Application Due Dates</th><th>Review and Award Cycles</th></tr>"
            "<tr><th>New</th><th>Renewal / Resubmission / Revision (as allowed)</th><th>AIDS</th></tr>")
    body = "".join("<tr>" + "".join(f"<td> {c} </td>" for c in r) + "<td>July 2027</td></tr>" for r in rows)
    return f"<p>Open Date January 05, 2025</p><table>{head}{body}</table>"


ROUNDS = _table(("October 05, 2026 *", "November 05, 2026 *", "January 07, 2027 *"),
                ("February 05, 2027 *", "March 05, 2027 *", "Not Applicable"),
                ("June 05, 2027 *", "July 05, 2027 *", "Not Applicable"))


def _next(page, closes="2028-01-07"):
    return next_due_date({}, GUIDE, closes, TODAY, fetch=lambda url: page)


def test_next_round_for_a_new_application_wins():
    assert _next(ROUNDS) == "2027-02-05"


def test_a_notice_ended_early_has_no_round_after_its_closing_day():
    assert _next(ROUNDS, closes="2027-03-06") == "2027-02-05"
    # Its last round has passed: that date, in the past, takes the grant off the live list.
    assert _next(ROUNDS, closes="2027-01-07") == "2026-10-05"


def test_renewal_only_and_aids_only_notices_use_the_column_that_has_dates():
    assert _next(_table(("Not Applicable", "March 05, 2027 *", "May 07, 2027"))) == "2027-03-05"
    assert _next(_table(("Not Applicable", "Not Applicable", "May 07, 2027"))) == "2027-05-07"


@pytest.mark.parametrize("line,expected", [
    ("September 7, 2026; January 4, 2027; May 3, 2027", "2027-01-04"),
    ("Applications are due January 11th, 2027 (01/11/2027).", "2027-01-11"),
    # Only the first round is named, so its passing doesn't end the grant.
    ("The first Application Due Date is March 3, 2025.", ""),
    ("Due dates may vary by awarding IC.", ""),
])
def test_dates_in_a_sentence(line, expected):
    page = f"<b>Application Due Date(s)</b> {line} <b>AIDS Application Due Date(s)</b> March 9, 2027"
    assert _next(page) == expected


def test_impossible_date_is_skipped():
    assert due_dates(_table(("February 30, 2027", "", ""))) == ([], False)


def test_attached_notice_first_then_the_nih_page():
    # Older attachments only redirect to the NIH page.
    detail = {"synopsisAttachmentFolders": [{"synopsisAttachments": [
        {"id": 7, "fileName": "PAR-00-001-Full-Announcement.html"}, {"id": 8, "fileName": "budget.xlsx"}]}]}
    read = []

    def fetch(url):
        read.append(url)
        return ROUNDS if url == GUIDE else "<html></html>"
    assert next_due_date(detail, GUIDE, "", TODAY, fetch) == "2027-02-05"
    assert [u.rsplit("/", 1)[1] for u in read] == ["7", "PAR-00-001.html"]


def test_unreadable_is_not_the_same_as_no_deadline():
    def fetch(url):
        raise FetchRejected("fetch_failed", url)
    assert next_due_date({}, GUIDE, "2028-01-07", TODAY, fetch) is None
    assert next_due_date({}, "https://example.org/x", "2028-01-07", TODAY, fetch) == ""


@pytest.mark.parametrize("found,held,expected", [
    ("2099-02-05", "2099-10-19", "2099-02-05"),
    ("", "2099-10-19", ""),
    (None, "2099-02-05", "2099-02-05"),   # one failed read keeps last night's date
    (None, "2099-10-19", ""),             # but never the closing day
])
def test_ingest_saves_the_real_deadline(monkeypatch, found, held, expected):
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities", lambda **kw: {"oppHits": [{"id": "1"}]})
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity", lambda oid: {
        "id": oid, "owningAgencyCode": "HHS-NIH11", "opportunityTitle": "Asthma (R01)",
        "synopsis": {"synopsisDesc": "Research on asthma in children. " * 9,
                     "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}})
    monkeypatch.setattr(ingest, "next_due_date", lambda *a, **kw: found)
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "t", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest.scoring, "score_grant_text", lambda **kw: {"t": {"score": 0.9, "rationale": "r"}})
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "reason": "", "appeal_by_stage": {}})
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {})
    saved, client = [], MagicMock()
    client.get_item.return_value = {"Item": {"due_date": {"S": held}}}
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: client)
    monkeypatch.setattr(ingest, "put_grants", lambda c, items, **kw: (saved.extend(items), len(items))[1])

    summary = ingest.run(rows=10, keyword="", limit=1)
    refreshed = client.update_item.call_args_list[0].kwargs["ExpressionAttributeValues"]
    assert saved[0]["due_date"] == refreshed[":due_date"] == {"S": expected}
    assert ("due_date_kind" in saved[0]) == bool(found)
    assert summary["nih_unread"] == (found is None)
