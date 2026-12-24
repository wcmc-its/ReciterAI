import pytest

from pipeline_grants.models import Opportunity
from pipeline_grants.denoise import regex_gate


def _opp(**kw):
    base = dict(opportunity_id="grants_gov:1", source="grants_gov", source_id="1",
               source_url="http://x", sponsor="NIH", title="Research Project Grant",
               synopsis="study of disease", status="posted", due_date="2099-01-01")
    base.update(kw)
    return Opportunity(**base)


def test_keeps_research_grant():
    kept, reason = regex_gate(_opp())
    assert kept is True and reason == ""


def test_excludes_travel_award_by_title():
    kept, reason = regex_gate(_opp(title="Conference Travel Award"))
    assert kept is False and "type" in reason


def test_excludes_expired_due_date():
    kept, reason = regex_gate(_opp(due_date="2000-01-01"))
    assert kept is False and "expired" in reason


def test_continuous_with_no_due_date_is_kept():
    kept, reason = regex_gate(_opp(due_date="", status="continuous"))
    assert kept is True


@pytest.mark.parametrize("title", [
    "Shared Instrumentation Grant (SIG) Program (S10 Clinical Trial Not Allowed)",
    "Small Instruments and Modern Equipment for Shared-use Biomedical Research Facilities and "
    "Resources (S15 Clinical Trial Not Allowed)",
    "Major Research Instrumentation Program: (MRI)",
])
def test_keeps_shared_instrument_programs(title):
    assert regex_gate(_opp(title=title)) == (True, "")
    assert regex_gate(_opp(title=title, due_date="2000-01-01"))[0] is False  # still expires


@pytest.mark.parametrize("title", [
    "Limited Competition: Instrumentation Grant Program for Resource-Limited Institutions (S10 - "
    "Clinical Trial Not Allowed)",
    "Harvest to Hallways: National School Lunch Program, Equipment Assistance Grants",
    "Oceanographic Facilities and Equipment Support",
])
def test_still_excludes_other_equipment_awards(title):
    assert regex_gate(_opp(title=title))[0] is False
