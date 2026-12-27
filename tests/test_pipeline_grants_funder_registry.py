"""Funder page registry: synthetic pages only (no real funder data in this repo)."""
import json

import pytest

from pipeline_grants import funder_registry as R
from pipeline_grants.ingest_submissions import corpus_record

TODAY = "2026-12-17"
PAD = " Lorem ipsum about the foundation and its mission." * 12

LISTING = {"url": "https://fund.example.org/grants/", "text": (
    "Our grants. Alpha Investigator Award (AIA) Open to Applications, deadline January 11, 2027. "
    "Beta Fellowship deadline February 2, 2027." + PAD),
    "links": [("https://fund.example.org/grants/alpha-investigator-award/", "Alpha Investigator Award"),
              ("https://fund.example.org/about/", "About us")]}
OWN_CLOSED = {"url": "https://fund.example.org/grants/alpha-investigator-award/",
              "text": "Alpha Investigator Award (AIA). Invited Applicants Only." + PAD, "links": []}
OWN_OPEN = {"url": "https://fund.example.org/grants/alpha-investigator-award/",
            "text": "Alpha Investigator Award (AIA). Applications due January 11, 2027." + PAD, "links": []}


def agrees(due, **kw):
    """A second read that agrees with the first. The marker is only in that read's request."""
    return ("Grants we already hold", {"open": "yes", "first_deadline": due, "all_year": due is None,
                                       "wcm_can_apply": "yes", "pays_for": "research", "same_as": None, **kw})


class FakeBedrock:
    """Answers by which page is in the prompt; records calls."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def call_json(self, model, messages, system=None, **kw):
        content = messages[0]["content"]
        self.calls.append(content[:80])
        for marker, answer in self.answers:
            if marker in content:
                return answer
        return {"funder_status": "unknown", "programs": []}


def prog(title, status, date, quote, page):
    return {"title": title, "status": status, "first_deadline": date, "quote": quote, "page": page}


LISTING_READ = {"funder_status": "open_deadline", "status_quote": "", "programs": [
    prog("Alpha Investigator Award (AIA)", "open_deadline", "2027-01-11",
         "Open to Applications, deadline January 11, 2027", LISTING["url"]),
    prog("Beta Fellowship", "open_deadline", "2027-02-02", "Beta Fellowship deadline February 2, 2027", LISTING["url"]),
]}


def new_grants(res):
    return {a[1].title: a[1] for a in R.plan_grants(res, [], TODAY) if a[0] == "new"}


def test_quote_must_be_on_the_page():
    assert R.quote_on_page("Deadline:  May 1,\n2027", "x deadline may 1 2027 y")
    assert not R.quote_on_page("due May 2, 2027", "due May 1, 2027")
    assert not R.quote_on_page("May", "May")  # too short to prove anything


def test_check_programs_drops_unquoted_and_demotes_past_or_missing_dates():
    read = {"programs": [
        prog("Real", "open_deadline", "2027-03-01", "Beta Fellowship deadline February 2, 2027", LISTING["url"]),
        prog("Invented", "open_deadline", "2027-03-01", "Apply by March 1, 2027", LISTING["url"]),
        prog("Past", "open_deadline", "2026-01-01", "Beta Fellowship deadline February 2, 2027", LISTING["url"]),
        prog("Bad date", "open_deadline", "2027-02-30", "Beta Fellowship deadline February 2, 2027", LISTING["url"]),
    ]}
    kept, drops = R.check_programs(read, [LISTING], TODAY)
    assert [p["title"] for p in kept] == ["Real", "Past", "Bad date"]
    assert [p["status"] for p in kept] == ["open_deadline", "unknown", "unknown"]
    assert drops == ["'Invented': quote not on the page"]


def test_quote_found_on_another_page_reassigns_the_page():
    other = {"url": "https://fund.example.org/b/", "text": "Gamma due March 3, 2027." + PAD}
    kept, _ = R.check_programs({"programs": [prog("Gamma", "open_deadline", "2027-03-03",
                                                  "Gamma due March 3, 2027", LISTING["url"])]},
                               [LISTING, other], TODAY)
    assert kept[0]["page"] == other["url"]


def test_own_page_candidates_follow_the_matching_link():
    cands = R.own_page_candidates("Alpha Investigator Award (AIA)", LISTING["url"], LISTING["links"], [LISTING])
    assert cands == ["https://fund.example.org/grants/alpha-investigator-award/"]


def test_listing_claim_is_rejected_when_own_page_disagrees():
    """A listing says open; the program's own page says invited applicants only."""
    br = FakeBedrock([
        ("Invited Applicants Only", {"funder_status": "invitation_only", "programs": [
            prog("Alpha Investigator Award", "invitation_only", None, "Invited Applicants Only", OWN_CLOSED["url"])]}),
        ("Our grants.", LISTING_READ),
    ])
    res = R.assess_funder("Example Fund", [LISTING], bedrock=br, fetch=lambda u: OWN_CLOSED, today=TODAY)
    by = {p["title"]: p for p in res["programs"]}
    alpha, beta = by["Alpha Investigator Award (AIA)"], by["Beta Fellowship"]
    assert (alpha["status"], alpha["confirmed"]) == ("invitation_only", False)
    # Beta has no own page anywhere: the listing gives its deadline with the year, so it counts.
    assert (beta["status"], beta["confirmed"]) == ("open_deadline", True)
    assert res["status"] == "open_deadline"
    assert list(new_grants(res)) == ["Beta Fellowship"]


def test_listing_claim_confirmed_on_own_page_becomes_a_grant():
    br = FakeBedrock([
        ("Applications due January 11", {"funder_status": "open_deadline", "programs": [
            prog("Alpha Investigator Award", "open_deadline", "2027-01-11",
                 "Applications due January 11, 2027", OWN_OPEN["url"])]}),
        ("Our grants.", LISTING_READ),
    ])
    res = R.assess_funder("Example Fund", [LISTING], bedrock=br, fetch=lambda u: OWN_OPEN, today=TODAY)
    assert res["status"] == "open_deadline"
    opp = new_grants(res)["Alpha Investigator Award (AIA)"]
    assert (opp.source, opp.due_date, opp.source_url, opp.sponsor) == (
        "funder_page", "2027-01-11", OWN_OPEN["url"], "Example Fund")


def test_own_page_date_never_takes_the_listings_kind():
    listed = {**LISTING_READ, "programs": [{**p, "first_deadline_kind": "letter of intent"} for p in LISTING_READ["programs"]]}
    own = prog("Alpha Investigator Award", "open_deadline", "2027-01-11", "Applications due January 11, 2027", OWN_OPEN["url"])
    own.pop("first_deadline_kind", None)
    br = FakeBedrock([("Applications due January 11", {"funder_status": "open_deadline", "programs": [own]}),
                      ("Our grants.", listed)])
    res = R.assess_funder("Example Fund", [LISTING], bedrock=br, fetch=lambda u: OWN_OPEN, today=TODAY)
    assert new_grants(res)["Alpha Investigator Award (AIA)"].due_date_kind == {}


def _own_page_says(text, status, quote):
    own = {**OWN_OPEN, "text": "Alpha Investigator Award (AIA). " + text + PAD}
    br = FakeBedrock([
        (text, {"funder_status": status, "programs": [prog("Alpha Investigator Award", status, None, quote, own["url"])]}),
        ("Our grants.", LISTING_READ),
    ])
    res = R.assess_funder("Example Fund", [LISTING], bedrock=br, fetch=lambda u: own, today=TODAY)
    return {p["title"]: p for p in res["programs"]}["Alpha Investigator Award (AIA)"], res


def test_dated_listing_beats_a_yearless_timeline_on_the_own_page():
    alpha, res = _own_page_says("Submissions open in September; full proposals due mid-January.",
                                "not_yet_open", "Submissions open in September")
    assert (alpha["status"], alpha["confirmed"], alpha["first_deadline"]) == ("open_deadline", True, "2027-01-11")
    opp = new_grants(res)[alpha["title"]]
    assert (opp.due_date, opp.source_url) == ("2027-01-11", LISTING["url"])


@pytest.mark.parametrize("text,status,quote", [
    ("Applications open September 1, 2027.", "not_yet_open", "Applications open September 1, 2027"),
    ("This program is closed.", "closed", "This program is closed"),
])
def test_own_page_with_a_year_or_closed_still_wins(text, status, quote):
    alpha, res = _own_page_says(text, status, quote)
    assert (alpha["status"], alpha["confirmed"]) == (status, False)
    assert alpha["title"] not in new_grants(res)


def test_own_page_that_does_not_say_leaves_the_dated_listing_to_decide():
    vague = {**OWN_OPEN, "text": "Alpha Investigator Award (AIA). Details to come." + PAD}
    br = FakeBedrock([
        ("Details to come", {"funder_status": "unknown", "programs": [
            prog("Alpha Investigator Award", "unknown", None, "Details to come", vague["url"])]}),
        ("Our grants.", LISTING_READ),
    ])
    res = R.assess_funder("Example Fund", [LISTING], bedrock=br, fetch=lambda u: vague, today=TODAY)
    assert res["status"] == "open_deadline"
    assert new_grants(res)["Alpha Investigator Award (AIA)"].eligibility_raw == R.SEE_GUIDELINES


def _listed(who, listing=LISTING, read=LISTING_READ):
    """Beta is on the listing only (no link, no own page)."""
    br = FakeBedrock([("Programs to describe", {"programs": [
        {"title": "Beta Fellowship", "about": [], "who": who, "applicants": ["faculty"], "offer": "research_funding"}]}),
        ("Our grants.", read)])
    res = R.assess_funder("Example Fund", [listing], bedrock=br, fetch=lambda u: None, today=TODAY)
    return {p["title"]: p for p in res["programs"]}["Beta Fellowship"], res


def test_listing_alone_counts_when_it_gives_the_year():
    listing = {**LISTING, "text": LISTING["text"] + " Beta is open to junior faculty at US institutions."}
    beta, res = _listed(["Beta is open to junior faculty at US institutions."], listing)
    assert beta["confirmed"] is True
    assert new_grants(res)["Beta Fellowship"].eligibility_raw == "Beta is open to junior faculty at US institutions."


def test_listing_that_does_not_say_who_may_apply_points_to_the_guidelines():
    beta, res = _listed(["Beta is open to junior faculty at US institutions."])  # not on the listing
    assert beta["confirmed"] is True and beta["who"] == []
    assert new_grants(res)["Beta Fellowship"].eligibility_raw == R.SEE_GUIDELINES
    assert any("no page says who may apply" in d for d in res["drops"])


@pytest.mark.parametrize("answer,written", [("unknown", 1), ("no", 0)])
def test_second_read_still_stops_a_grant_wcm_cannot_apply_to(answer, written):
    _, res = _listed([])
    corpus = []
    actions = [a for a in R.plan_grants(res, corpus, TODAY) if a[1].title == "Beta Fellowship"]
    br = FakeBedrock([agrees("2027-02-02", wcm_can_apply=answer)])
    kept, _ = R.check_actions(res, actions, corpus, [LISTING], bedrock=br, fetch=lambda u: None, today=TODAY)
    assert len(kept) == written


@pytest.mark.parametrize("own_text,named", [
    ("Beta Fellowship. Open to junior faculty at US institutions.", True),
    ("Fellowships. Open to junior faculty at US institutions.", False),  # does not name Beta: not its page
])
def test_listing_only_program_takes_who_only_from_a_page_that_names_it(own_text, named):
    beta_url = "https://fund.example.org/grants/beta-fellowship/"
    listing = {**LISTING, "links": LISTING["links"] + [(beta_url, "Beta Fellowship")]}
    own = {"url": beta_url, "text": own_text + PAD, "links": []}
    br = FakeBedrock([("Programs to describe", {"programs": [
        {"title": "Beta Fellowship", "about": [], "who": ["Open to junior faculty at US institutions."],
         "applicants": ["faculty"], "offer": "research_funding"}]}), ("Our grants.", LISTING_READ)])
    res = R.assess_funder("Example Fund", [listing], bedrock=br, fetch=lambda u: own if u == beta_url else None, today=TODAY)
    assert new_grants(res)["Beta Fellowship"].eligibility_raw == (
        "Open to junior faculty at US institutions." if named else R.SEE_GUIDELINES)


def test_listing_alone_does_not_count_without_the_year():
    read = {**LISTING_READ, "programs": [LISTING_READ["programs"][0],
            prog("Beta Fellowship", "open_deadline", "2027-02-02", "Beta Fellowship deadline February 2", LISTING["url"])]}
    beta, res = _listed([], read=read)
    assert beta["confirmed"] is False and any("gives no year" in d for d in res["drops"])


def test_date_without_a_year_needs_proof_the_program_is_open_now():
    page = {"url": "https://fund.example.org/z/", "text": "Zeta Pilot Grant. Applications are now being accepted. Deadline is May 1." + PAD}
    def read(**extra):
        p = {**prog("Zeta Pilot Grant", "open_deadline", "2027-05-01", "Deadline is May 1", page["url"]), "year_inferred": True, **extra}
        return R.check_programs({"programs": [p]}, [page], TODAY)[0][0]["status"]
    assert read(open_quote="Applications are now being accepted") == "open_deadline"
    assert read(open_quote="Apply today") == "unknown"                      # not on the page
    assert read() == "unknown"                                              # no proof offered
    assert read(open_quote="Applications are now being accepted", first_deadline="2028-05-01") == "unknown"  # not the next May 1


def test_date_without_a_year_is_kept_when_the_page_shows_a_standing_yearly_schedule():
    page = {"url": "https://fund.example.org/z/", "text": "Zeta Pilot Grant. Letter of Intent deadline January 15, April 15, October 1." + PAD}
    def read(**extra):
        p = {**prog("Zeta Pilot Grant", "open_deadline", "2027-01-15", "Letter of Intent deadline January 15", page["url"]), "year_inferred": True, **extra}
        return R.check_programs({"programs": [p]}, [page], TODAY)[0][0]["status"]
    assert read(schedule_quote="Letter of Intent deadline January 15, April 15, October 1") == "open_deadline"
    assert read(schedule_quote="Deadlines recur every year") == "unknown"   # not on the page


def test_year_no_page_prints_counts_as_inferred_even_when_the_reader_does_not_say_so():
    page = {"url": "https://fund.example.org/y/", "text": "Eta Grant. Applications are due May 1." + PAD}
    p = prog("Eta Grant", "open_deadline", "2027-05-01", "Applications are due May 1", page["url"])
    kept, drops = R.check_programs({"programs": [p]}, [page], TODAY)
    assert kept[0]["year_inferred"] and kept[0]["status"] == "unknown" and drops


def test_program_on_its_own_page_needs_no_second_read():
    page = {"url": "https://fund.example.org/delta/", "text": "Delta Award. Letters of intent due March 9, 2027." + PAD}
    br = FakeBedrock([("Delta Award", {"funder_status": "open_deadline", "programs": [
        prog("Delta Award", "open_deadline", "2027-03-09", "Letters of intent due March 9, 2027", page["url"])]})])
    res = R.assess_funder("Example Fund", [page], bedrock=br, fetch=lambda u: None, today=TODAY)
    reads = [c for c in br.calls if "\nPrograms to " not in c]  # not the limits and describe reads
    assert len(reads) == 1 and res["status"] == "open_deadline"


def test_rolling_program_on_its_own_page_becomes_an_undated_continuous_grant():
    page = {"url": "https://fund.example.org/e/", "text": "Epsilon grants are accepted all year." + PAD}
    br = FakeBedrock([("Epsilon", {"funder_status": "open_all_year", "programs": [
        prog("Epsilon Grant", "open_all_year", None, "Epsilon grants are accepted all year", page["url"])]})])
    res = R.assess_funder("Example Fund", [page], bedrock=br, fetch=lambda u: None, today=TODAY)
    assert res["status"] == "open_all_year"
    [(kind, opp)] = R.plan_grants(res, [], TODAY)
    assert (kind, opp.due_date, opp.status) == ("new", "", "continuous")


ROLLING_LISTING = {"url": "https://fund.example.org/grants/", "text": (
    "Our grants. Zeta Pilot Grant: applications accepted on a rolling basis. "
    "Eta Grant: applications accepted on a rolling basis." + PAD),
    "links": [("https://fund.example.org/grants/zeta-pilot-grant/", "Zeta Pilot Grant")]}
ROLLING_READ = {"funder_status": "open_all_year", "programs": [
    prog("Zeta Pilot Grant", "open_all_year", None, "Zeta Pilot Grant: applications accepted on a rolling basis", ROLLING_LISTING["url"]),
    prog("Eta Grant", "open_all_year", None, "Eta Grant: applications accepted on a rolling basis", ROLLING_LISTING["url"])]}


def test_rolling_program_on_a_listing_needs_its_own_page():
    """Zeta's own page says rolling: a grant. Eta has no own page: the listing alone never
    confirms a rolling program, since it gives no year to check."""
    own = {"url": "https://fund.example.org/grants/zeta-pilot-grant/", "text": "Zeta Pilot Grant. We review applications year-round." + PAD, "links": []}
    br = FakeBedrock([
        ("year-round", {"funder_status": "open_all_year", "programs": [
            prog("Zeta Pilot Grant", "open_all_year", None, "We review applications year-round", own["url"])]}),
        ("Our grants.", ROLLING_READ)])
    res = R.assess_funder("Example Fund", [ROLLING_LISTING], bedrock=br,
                          fetch=lambda u: own if u == own["url"] else None, today=TODAY)
    by = {p["title"]: p for p in res["programs"]}
    assert by["Zeta Pilot Grant"]["confirmed"] and not by["Eta Grant"]["confirmed"]
    assert any("Eta Grant" in d and "open all year" in d for d in res["drops"])
    assert [(a[0], a[1].title) for a in R.plan_grants(res, [], TODAY)] == [("new", "Zeta Pilot Grant")]


def test_rolling_program_leaves_a_held_dated_row_alone():
    corpus = [_held("2027-03-09")]
    res = {"funder": "Example Fund", "programs": [
        {"title": "Delta Award", "status": "open_all_year", "confirmed": True, "first_deadline": None,
         "page": "https://fund.example.org/delta/", "quote": "x", "offer": "research_funding"}]}
    assert R.plan_grants(res, corpus, TODAY) == [
        ("same", "funder_page:delta-abc123", {"is_honorific": {"BOOL": False}})]


def _result(due, title="Delta Award"):
    return {"funder": "Example Fund", "programs": [
        {"title": title, "status": "open_deadline", "confirmed": True, "first_deadline": due,
         "page": "https://fund.example.org/delta/", "quote": "x"}]}


def _held(due, source="funder_page"):
    return corpus_record(opportunity_id=f"{source}:delta-abc123", source=source, title="Delta Award",
                         sponsor="Example Fund", source_url="https://fund.example.org/delta/", due_date=due)


def test_returning_program_replaces_last_years_row_under_its_id():
    corpus = [_held("2026-03-09")]
    actions = R.plan_grants(_result("2027-03-09"), corpus, TODAY)
    assert actions[0][0] == "replace"
    assert actions[0][1].opportunity_id == "funder_page:delta-abc123"
    assert len(corpus) == 1 and corpus[0]["due_date"] == "2027-03-09"


def test_current_program_with_a_moved_date_updates_and_same_date_is_left():
    corpus = [_held("2027-03-01")]
    # "Delta Award" with no describe offer is still honorific by title; our own row takes this read's call.
    hon = {"is_honorific": {"BOOL": True}}
    assert R.plan_grants(_result("2027-03-09"), corpus, TODAY) == [
        ("update", "funder_page:delta-abc123", {**hon, "due_date": {"S": "2027-03-09"}})]
    assert R.plan_grants(_result("2027-03-09"), corpus, TODAY) == [("same", "funder_page:delta-abc123", hon)]


def test_kind_of_deadline_is_stored_with_the_date_it_describes():
    def planned(kind, due, corpus, **kw):
        res = _result(due)
        res["programs"][0].update(first_deadline_kind=kind, **kw)
        return R.plan_grants(res, corpus, TODAY)[0]

    loi = {"due_date_kind": {"M": {"date": {"S": "2027-03-09"}, "kind": {"S": "letter of intent"}}}}
    assert planned("letter of intent", "2027-03-09", [])[1].due_date_kind == loi
    assert planned("letter of intent", "2027-03-09", [_held("2027-03-09")])[2].items() >= loi.items()
    assert planned("letter of intent", "2027-03-09", [_held("2027-03-01")])[2].items() >= loi.items()
    # A guessed year does not move the held date, so its kind is not stored either.
    assert "due_date_kind" not in planned("letter of intent", "2027-02-01", [_held("2027-03-01")], year_inferred=True)[2]
    for vague in ("other", None):
        assert "due_date_kind" not in planned(vague, "2027-03-09", [_held("2027-03-09")])[2]


def test_guessed_year_never_replaces_a_held_date(caplog):
    corpus, res = [_held("2027-03-01")], _result("2027-02-01")
    res["programs"][0]["year_inferred"] = True
    [(kind, _, attrs)] = R.plan_grants(res, corpus, TODAY)
    assert kind == "same" and "due_date" not in attrs and corpus[0]["due_date"] == "2027-03-01"
    assert "CHECK DATE" in caplog.text
    # last year's row has no current date to protect, so the new round still replaces it
    assert R.plan_grants(res, [_held("2026-02-01")], TODAY)[0][0] == "replace"


def test_describe_offer_lifts_a_wrong_honorific_flag_on_our_held_row():
    corpus = [_held("2027-03-09")]
    res = _result("2027-03-09")
    res["programs"][0]["offer"] = "fellowship_or_career_award"
    assert R.plan_grants(res, corpus, TODAY) == [
        ("same", "funder_page:delta-abc123", {"is_honorific": {"BOOL": False}})]
    res["programs"][0]["offer"] = "research_funding"
    [(kind, opp)] = R.plan_grants(res, [], TODAY)
    assert kind == "new" and opp.offer == "research_funding"


def test_held_program_from_another_source_is_matched_not_duplicated():
    corpus = [_held("2027-03-09", source="manual_url")]
    # another source's row: matched, and its honorific flag is not ours to change
    assert R.plan_grants(_result("2027-03-09"), corpus, TODAY) == [("same", "manual_url:delta-abc123", {})]


def test_reworded_title_on_the_same_page_and_date_is_the_held_grant():
    res = _result("2027-03-09", title="Delta Award Competition (2027)")
    [(kind, oid, _)] = R.plan_grants(res, [_held("2027-03-09")], TODAY)
    assert (kind, oid) == ("same", "funder_page:delta-abc123")
    # another page or another date: not enough to call it the same grant
    assert R.plan_grants(res, [_held("2027-04-01")], TODAY)[0][0] == "new"
    other = {**_held("2027-03-09"), "source_url": "https://fund.example.org/other/"}
    assert R.plan_grants(res, [other], TODAY)[0][0] == "new"


def test_program_read_from_its_pdf_call_is_the_held_grant():
    res = _result("2027-03-09", title="Delta Award Competition (2027)")
    res["programs"][0]["page"] = "https://fund.example.org/uploads/2026/12/Delta-RFA.pdf?v=2"
    assert R.plan_grants(res, [_held("2027-03-09")], TODAY)[0][:2] == ("same", "funder_page:delta-abc123")
    assert R.plan_grants(res, [_held("2027-04-01")], TODAY)[0][0] == "new"


def test_sibling_awards_on_one_page_and_date_stay_separate():
    """Shields shares most of its title with Elterman, but Elterman is in this read too."""
    res = _result("2027-03-09", title="Example Shields Research Grant")
    res["programs"].append({**res["programs"][0], "title": "Example Elterman Research Grant"})
    assert [a[0] for a in R.plan_grants(res, [], TODAY)] == ["new", "new"]
    held = corpus_record(**{**_held("2027-03-09"), "title": "Example Elterman Research Grant"})
    assert [a[0] for a in R.plan_grants(res, [held], TODAY)] == ["new", "same"]


def test_source_id_ignores_the_page():
    assert R.make_source_id("Fund", "Delta Award") == R.make_source_id("fund", "delta award")
    assert R.make_source_id("Fund", "Delta Award") != R.make_source_id("Other", "Delta Award")


def test_fetcher_caches_and_spaces_requests_per_host():
    calls, sleeps = [], []

    def fetch(url):
        calls.append(url)
        return url, "text", []

    f = R.Fetcher(fetch=fetch, delay=1.0, sleep=sleeps.append, host_delay=lambda u: 0)
    f("https://a.org/1"); f("https://a.org/1"); f("https://a.org/2"); f("https://b.org/1")
    assert calls == ["https://a.org/1", "https://a.org/2", "https://b.org/1"]
    assert len(sleeps) == 1  # only the second a.org fetch waited


def test_fetcher_records_refusals():
    from pipeline_grants.safe_fetch import FetchRejected

    def fetch(url):
        raise FetchRejected("fetch_failed", f"HTTP 403 at {url}")

    f = R.Fetcher(fetch=fetch, delay=0, host_delay=lambda u: 0)
    assert f("https://a.org/x") is None
    assert f.errors == {"https://a.org/x": "fetch_failed: HTTP 403 at https://a.org/x"}


class FakeDynamo:
    def __init__(self, hashes=None, read_at="2026-12-10", grants=(), programs=None):
        self.hashes, self.read_at, self.grants, self.puts = hashes or {}, read_at, list(grants), []
        self.programs = programs or {}

    def get_paginator(self, op):
        hashes, read_at, grants, programs = self.hashes, self.read_at, self.grants, self.programs

        class P:
            def paginate(self, **kw):
                if kw.get("ExpressionAttributeValues", {}).get(":pk") == {"S": R.STATUS_PK}:
                    yield {"Items": [{"SK": {"S": f}, "programs": {"S": json.dumps(p)}} for f, p in programs.items()]}
                elif op == "query":
                    yield {"Items": [{"SK": {"S": u}, "text_hash": {"S": h}, "read_at": {"S": read_at}} for u, h in hashes.items()]}
                else:
                    yield {"Items": [{k: {"S": v} for k, v in g.items()} for g in grants]}
        return P()

    def put_item(self, **kw):
        self.puts.append(kw)

    def update_item(self, **kw):
        self.puts.append(kw)


def test_run_skips_funders_whose_pages_are_unchanged():
    page = {"url": "https://fund.example.org/delta/", "text": "Delta Award due March 9, 2027." + PAD, "links": []}
    client = FakeDynamo({page["url"]: R.text_hash(page["text"])})
    br = FakeBedrock([])
    s = R.run([{"funder": "Example Fund", "pages": [page["url"]]}], client=client, bedrock=br,
              fetch=lambda u: page, today=TODAY)
    assert s["unchanged"] == 1 and s["read"] == 0 and br.calls == []


def test_dry_run_reads_but_writes_nothing():
    page = {"url": "https://fund.example.org/delta/", "text": "Delta Award due March 9, 2027." + PAD, "links": []}
    client = FakeDynamo()
    br = FakeBedrock([agrees("2027-03-09"), ("Delta", {"funder_status": "open_deadline", "programs": [
        prog("Delta Award", "open_deadline", "2027-03-09", "Delta Award due March 9, 2027", page["url"])]})])
    s = R.run([{"funder": "Example Fund", "pages": [page["url"]]}], client=client, bedrock=br,
              fetch=lambda u: page, today=TODAY)
    assert (s["read"], s["new"], s["dry_run"]) == (1, 1, True)
    assert client.puts == []


def test_load_registry_keeps_https_pages_only(tmp_path):
    p = tmp_path / "r.json"
    p.write_text('[{"funder": " X ", "pages": ["https://x.org/g", "http://x.org/h"]}, {"funder": ""}]')
    assert R.load_registry(str(p)) == [{"funder": "X", "pages": ["https://x.org/g"]}]


def test_fetcher_honours_a_longer_crawl_delay():
    sleeps = []
    f = R.Fetcher(fetch=lambda u: (u, "t", []), delay=1.0, sleep=sleeps.append, host_delay=lambda u: 10)
    f("https://a.org/1"); f("https://a.org/2")
    assert len(sleeps) == 1 and sleeps[0] > 9


def test_failed_ai_read_writes_nothing_so_the_next_run_retries():
    page = {"url": "https://fund.example.org/delta/", "text": "Delta Award due March 9, 2027." + PAD, "links": []}

    class Down:
        def call_json(self, **kw):
            raise RuntimeError("ServiceUnavailable")

    client = FakeDynamo()
    s = R.run([{"funder": "Example Fund", "pages": [page["url"]]}], apply=True, client=client, bedrock=Down(),
              fetch=lambda u: page, score={}, today=TODAY)
    assert s["failed"] == 1 and s["read"] == 0 and client.puts == []


RICH = {"url": "https://fund.example.org/delta/", "links": [], "text": (
    "Delta Award. Letters of intent due March 9, 2027. The Delta Award supports basic research in "
    "immunology and microbiology. Applicants must hold a faculty appointment at a US institution. "
    "Awards are $300,000 over three years." + PAD)}
DELTA_READ = {"funder_status": "open_deadline", "programs": [
    prog("Delta Award", "open_deadline", "2027-03-09", "Letters of intent due March 9, 2027", RICH["url"])]}


def _described(desc, page=RICH):
    br = FakeBedrock([("Programs to describe", {"programs": [{"title": "Delta Award", **desc}]}),
                      ("Delta Award", DELTA_READ)])
    return R.assess_funder("Example Fund", [page], bedrock=br, fetch=lambda u: page, today=TODAY)


def test_description_comes_from_passages_found_on_the_page():
    res = _described({
        "about": ["The Delta Award supports basic research in immunology and microbiology.",
                  "It also funds work on rare cancers."],  # second one is not on the page
        "who": ["Applicants must hold a faculty appointment at a US institution."],
        "award": "Awards are $300,000 over three years.", "applicants": ["faculty"], "offer": "research_funding"})
    p = res["programs"][0]
    assert p["about"] == ["The Delta Award supports basic research in immunology and microbiology."]
    opp = R.plan_grants(res, [], TODAY)[0][1]
    assert opp.synopsis == ("Delta Award. Example Fund. The Delta Award supports basic research in immunology and microbiology."
                            "\n\nAward: Awards are $300,000 over three years.")
    assert opp.eligibility_raw == "Applicants must hold a faculty appointment at a US institution."
    assert opp.award_ceiling == 300000


def test_program_with_no_usable_description_keeps_the_title_only_text():
    res = _described({"about": ["Made up by the reader."], "who": [], "award": "", "offer": "research_funding"})
    assert res["programs"][0]["about"] == [] and any("title only" in d for d in res["drops"])
    assert R.plan_grants(res, [], TODAY)[0][1].synopsis.startswith("Delta Award. Example Fund.")


@pytest.mark.parametrize("desc, reason", [
    ({"offer": "job"}, "not a grant (job)"),
    ({"offer": "in_kind"}, "not a grant (in_kind)"),
    ({"offer": "contest"}, "not a grant (contest)"),
    ({"closed_group": True, "who": ["Applicants must hold a faculty appointment at a US institution."]},
     "past awardees or members only"),
    ({"elsewhere_only": True, "who": ["Applicants must hold a faculty appointment at a US institution."]},
     "applicants must be based elsewhere"),
])
def test_programs_not_for_faculty_are_left_out_by_rule(desc, reason):
    res = _described(desc)
    assert res["programs"][0]["left_out"] == reason
    assert res["status"] == "open_deadline"  # the funder is still open; this program just makes no grant
    assert R.plan_grants(res, [], TODAY) == []


def test_who_may_apply_rule_needs_a_passage_from_the_page():
    res = _described({"applicants": ["medical_student"], "who": ["Open to medical students only."]})
    assert res["programs"][0]["left_out"] == "" and len(R.plan_grants(res, [], TODAY)) == 1


def test_elsewhere_only_needs_a_passage_from_the_page():
    res = _described({"elsewhere_only": True, "who": ["Open to UK-based researchers only."]})
    assert res["programs"][0]["left_out"] == "" and len(R.plan_grants(res, [], TODAY)) == 1


def test_students_only_programs_are_kept_for_the_matcher_to_gate():
    res = _described({"applicants": ["medical_student"],
                      "who": ["Applicants must hold a faculty appointment at a US institution."]})
    assert res["programs"][0]["left_out"] == "" and len(R.plan_grants(res, [], TODAY)) == 1


def test_students_and_postdocs_together_are_kept():
    res = _described({"applicants": ["graduate_student", "postdoc"],
                      "who": ["Applicants must hold a faculty appointment at a US institution."]})
    assert res["programs"][0]["left_out"] == ""


def test_failed_describe_read_fails_the_funder():
    class DescribeDown(FakeBedrock):
        def call_json(self, model, messages, system=None, **kw):
            if "Programs to describe" in messages[0]["content"]:
                raise RuntimeError("ServiceUnavailable")
            return super().call_json(model, messages, system, **kw)

    client = FakeDynamo()
    s = R.run([{"funder": "Example Fund", "pages": [RICH["url"]]}], apply=True, client=client,
              bedrock=DescribeDown([("Delta Award", DELTA_READ)]), fetch=lambda u: RICH, score={}, today=TODAY)
    assert s["failed"] == 1 and client.puts == []


def test_award_ceiling_trusts_one_plain_figure_only():
    assert R.award_ceiling("Awards are $300,000 over three years.") == 300000
    assert R.award_ceiling("$10\u201320,000 maximum") is None      # a range, not $10
    assert R.award_ceiling("Typical awards: $1m\u2013$1.3m over 3 years") is None
    assert R.award_ceiling("Up to $100,000 annually ($200,000 total)") is None
    assert R.award_ceiling("a $50 gift card") is None
    assert R.award_ceiling("") is None


def test_run_never_reads_a_blocked_funder(monkeypatch):
    monkeypatch.setattr(R, "load_hashes", lambda client: {})
    monkeypatch.setattr(R, "load_programs", lambda *a, **k: {})
    monkeypatch.setattr(R, "load_corpus", lambda client: [])
    fetched = []
    s = R.run([{"funder": "Walled", "pages": ["https://c.example.org/"], "blocked": True}], apply=False,
              client=object(), bedrock=object(), fetch=lambda u: fetched.append(u), score={})
    assert fetched == [] and s["blocked"] == 1


def test_run_never_writes_a_program_held_by_hand(monkeypatch):
    monkeypatch.setattr(R, "load_hashes", lambda client: {})
    monkeypatch.setattr(R, "load_programs", lambda *a, **k: {})
    monkeypatch.setattr(R, "load_corpus", lambda client: [])
    br = FakeBedrock([
        ("Applications due January 11", {"funder_status": "open_deadline", "programs": [
            prog("Alpha Investigator Award", "open_deadline", "2027-01-11", "Applications due January 11, 2027", OWN_OPEN["url"])]}),
    ])
    entry = {"funder": "Example Fund", "pages": [OWN_OPEN["url"]], "hold": ["Alpha Investigator Award (AIA)"]}
    s = R.run([entry], apply=False, client=object(), bedrock=br, fetch=lambda u: OWN_OPEN, score={})
    assert s["new"] == 0
    assert R.parse_registry([entry])[0]["hold"] == ["Alpha Investigator Award (AIA)"]


def test_linked_calls_are_the_current_pdf_calls_newest_first():
    up = "https://fund.example.org/wp-content/uploads/"
    page = {"url": LISTING["url"], "text": "", "links": [
        (up + "2026/11/CommonAimsRFAFY27.pdf", "More Information"),
        (up + "2026/12/FY27InnovativeRFA.pdf", "More Information"),
        (up + "2026/11/Catalyst.pdf", "Catalyst application guidelines"),
        (up + "2026/11/Catalyst.pdf", "Again: application guidelines"),
        (up + "2024/07/Wave2-RFA.pdf", "Download RFA"),            # old
        (up + "2026/09/Open-Science-Policy.pdf", "Policy"),        # not a call
        (up + "2026/09/Surface-Biology.pdf", "Annual report"),     # "rfa" only inside a word
        ("https://fund.example.org/rfa/", "Request for applications")]}
    assert [u.rsplit("/", 1)[-1] for u in R.linked_calls([page], TODAY)] == [
        "FY27InnovativeRFA.pdf", "CommonAimsRFAFY27.pdf", "Catalyst.pdf"]


def test_run_reads_the_calls_a_page_links(monkeypatch):
    call = "https://fund.example.org/uploads/2026/12/Zeta-RFA.pdf"
    site = {"https://fund.example.org/z/": {"url": "https://fund.example.org/z/", "text": "Our grants." + PAD,
                                           "links": [(call, "More information")]},
            call: {"url": call, "text": "Zeta Pilot Grant. Letter of intent due January 27, 2027." + PAD, "links": []}}
    monkeypatch.setattr(R, "load_hashes", lambda c: {})
    monkeypatch.setattr(R, "load_programs", lambda *a, **k: {})
    monkeypatch.setattr(R, "load_corpus", lambda c: [])
    bedrock = FakeBedrock([agrees("2027-01-27"), ("Zeta Pilot Grant", {"funder_status": "open_deadline", "programs": [
        prog("Zeta Pilot Grant", "open_deadline", "2027-01-27", "Letter of intent due January 27, 2027", call)]})])
    out = R.run([{"funder": "Fund", "pages": ["https://fund.example.org/z/"]}],
                client=object(), bedrock=bedrock, fetch=site.get, today=TODAY)
    assert out["new"] == 1 and out["results"][0]["programs"][0]["page"] == call


HELD = [corpus_record(opportunity_id="funder_page:x", source="funder_page", title="Pilot Awards", sponsor="Fund", due_date="2027-03-09")]


@pytest.mark.parametrize("change, due, reason, settled", [
    ({}, "2027-03-09", "", True),
    ({"open": "opens_later"}, "2027-03-09", "", True),
    ({"first_deadline": None, "all_year": True}, "", "", True),
    ({"same_as": 1}, "2027-03-09", "second copy of funder_page:x", True),
    ({"same_as": 7}, "2027-03-09", "", True),                       # not a number we listed
    ({"wcm_can_apply": "no"}, "2027-03-09", "not open to WCM", True),
    ({"pays_for": "travel_or_visit"}, "2027-03-09", "not research money (travel_or_visit)", True),
    ({"open": "no"}, "2027-03-09", "second read says open: no", False),
    ({"first_deadline": "2027-02-01"}, "2027-03-09", "second read has 2027-02-01, first read 2027-03-09", False),
    ({"all_year": False}, "", "second read does not say it is open all year", False),
    ({"own_circle_only": True, "who_quote": "Our affiliates may apply."}, "2027-03-09",
     "only for the funder's own affiliates or people it invites", True),
])
def test_disagreement_between_the_two_reads(change, due, reason, settled):
    assert R.disagreement({**agrees("2027-03-09")[1], **change}, due, HELD) == (reason, settled)


def test_an_empty_second_read_never_passes():
    assert R.disagreement({}, "2027-03-09", [])[0]


@pytest.mark.parametrize("answer, hashes", [({"pays_for": "meeting"}, 1), ({"open": "no"}, 0)])
def test_a_grant_the_second_read_rejects_is_not_written(monkeypatch, answer, hashes):
    """The reason is kept with the funder's status. Page hashes are stored only when there is
    nothing to wait for, so a disagreement is read again next week."""
    monkeypatch.setattr(R, "put_grants", lambda client, items: written.extend(items))
    written, client = [], FakeDynamo()
    br = FakeBedrock([agrees("2027-03-09", **answer), ("Programs to describe", {"programs": []}), ("Delta Award", DELTA_READ)])
    s = R.run([{"funder": "Example Fund", "pages": [RICH["url"]]}], apply=True, client=client, bedrock=br,
              fetch=lambda u: RICH, score={}, today=TODAY)
    assert (written, s["new"], s["stopped_by_check"]) == ([], 0, 1)
    items = [p["Item"] for p in client.puts]
    assert "second read: " in items[0]["programs"]["S"]
    assert sum(i["PK"]["S"] == R.PAGE_PK for i in items) == hashes


def test_failed_second_read_writes_nothing_so_the_next_run_retries():
    class HalfDown(FakeBedrock):
        def call_json(self, model, messages, **kw):
            if "Grants we already hold" in messages[0]["content"]:
                raise RuntimeError("ServiceUnavailable")
            return super().call_json(model, messages, **kw)

    client = FakeDynamo()
    s = R.run([{"funder": "Example Fund", "pages": [RICH["url"]]}], apply=True, client=client,
              bedrock=HalfDown([("Programs to describe", {"programs": []}), ("Delta Award", DELTA_READ)]),
              fetch=lambda u: RICH, score={}, today=TODAY)
    assert s["failed"] == 1 and client.puts == []


def test_two_copies_in_one_read_do_not_rule_each_other_out():
    """The second is a copy of the first; the first is checked before the second counts as held."""
    page = {**RICH, "text": RICH["text"] + " Gamma Prize for early work is due March 9, 2027."}
    result = {"funder": "Example Fund", "drops": [], "programs": [
        {**prog(t, "open_deadline", "2027-03-09", "q", page["url"]), "confirmed": True} for t in ("Delta Award", "Gamma Prize")]}
    corpus = []
    actions = R.plan_grants(result, corpus, TODAY)

    class SaysCopy:
        def call_json(self, messages, **kw):
            held = "1. " in messages[0]["content"].split("=== PAGE")[0]
            return agrees("2027-03-09", same_as=1 if held else None)[1]

    kept, settled = R.check_actions(result, actions, corpus, [page], bedrock=SaysCopy(), fetch=lambda u: page, today=TODAY)
    assert [a[1].title for a in kept] == ["Delta Award"] and settled
    assert len(corpus) == 1


def test_a_moved_date_needs_the_second_read_too():
    result = {**_result("2027-04-01"), "drops": []}
    corpus = [_held("2027-03-09")]
    actions = R.plan_grants(result, corpus, TODAY)
    assert actions[0][0] == "update"
    page = {"url": "https://fund.example.org/delta/", "text": "Delta Award", "links": []}
    for date_read, n in (("2027-04-01", 1), ("2027-03-09", 0)):
        kept, _ = R.check_actions(result, actions, corpus, [page], bedrock=FakeBedrock([agrees(date_read)]), fetch=lambda u: page, today=TODAY)
        assert len(kept) == n


def test_a_next_rounds_date_is_not_moved_back_to_a_later_step_of_the_missed_round():
    page = {"url": "https://fund.example.org/delta/", "text": "Delta Award", "links": []}
    for next_round, n in (("2027-06-15", 0), (None, 1), ("2027-09-01", 1)):
        result, corpus = {**_result("2027-01-10"), "drops": []}, [_held("2027-06-15")]
        actions = R.plan_grants(result, corpus, TODAY)
        kept, settled = R.check_actions(result, actions, corpus, [page], fetch=lambda u: page, today=TODAY,
                                        bedrock=FakeBedrock([agrees("2027-01-10", next_round=next_round)]))
        assert (len(kept), settled) == (n, bool(n)), next_round


def test_held_nearby_finds_the_funder_under_another_name_on_the_same_site():
    rows = [corpus_record(opportunity_id=i, source="funder_page", title=i, sponsor=sp, due_date=due, source_url=url) for i, sp, due, url in (
        ("same-site", "Square Foundation", "2027-02-01", "https://www.square.example.org/lotus"),
        ("like-name", "Example Fund (EXF)", "2027-02-01", "https://other.example.com/a"),
        ("last-year", "Example Fund", "2026-02-01", "https://square.example.org/old"),
        ("unrelated", "Another Trust", "2027-02-01", "https://trust.example.net/a"))]
    got = R.held_nearby(rows, "Example Fund", "https://square.example.org/x", "", TODAY)
    assert [r["opportunity_id"] for r in got] == ["same-site", "like-name"]


def test_check_finds_the_program_even_if_its_title_was_tidied():
    result = {**_result("2027-04-01", title=" Delta  Award &amp; Prize "), "drops": []}
    corpus = []
    actions = R.plan_grants(result, corpus, TODAY)
    page = {"url": "https://fund.example.org/delta/", "text": "Delta Award", "links": []}
    kept, _ = R.check_actions(result, actions, corpus, [page], bedrock=FakeBedrock([agrees("2027-04-01")]), fetch=lambda u: page, today=TODAY)
    assert len(kept) == 1


DELTA = {"url": "https://fund.example.org/delta/", "text": "Delta Award due March 9, 2027." + PAD, "links": []}


def _grant(due="2027-03-09", **kw):
    return {"opportunity_id": "funder_page:delta", "source": "funder_page", "source_url": DELTA["url"], "title": "Delta Award",
            "sponsor": "Example Fund", "due_date": due, "status": "open", "last_confirmed": "2026-12-10", **kw}


def _run_unchanged(grants, answers=(), today=TODAY):
    client = FakeDynamo({DELTA["url"]: R.text_hash(DELTA["text"])}, grants=grants)
    br = FakeBedrock(list(answers))
    s = R.run([{"funder": "Example Fund", "pages": [DELTA["url"]]}], apply=True, client=client, bedrock=br,
              fetch=lambda u: DELTA, score={}, today=today)
    return s, br, client.puts


def _updates(puts):
    return [(p["Key"]["PK"]["S"], {k.strip(":"): v["S"] for k, v in p["ExpressionAttributeValues"].items()}) for p in puts if "Key" in p]


def test_unchanged_page_confirms_the_grants_it_confirmed_last_time():
    s, br, puts = _run_unchanged([
        _grant(),
        _grant(opportunity_id="spin:never-confirmed", source="spin", title="Old Award", last_confirmed=""),
        _grant(opportunity_id="funder_page:not-seen-last-time", title="Gone Award", last_confirmed="2026-11-01"),
        _grant(opportunity_id="funder_page:closed", title="Shut Award", status="closed"),
        _grant(opportunity_id="funder_page:other-page", title="Far Award", source_url="https://fund.example.org/far/")])
    assert (s["unchanged"], s["reconfirmed"], br.calls) == (1, 1, [])
    assert _updates(puts) == [("GRANT#funder_page:delta", {"last_confirmed": TODAY})]


def test_a_grant_near_its_deadline_is_read_again_once_though_its_page_is_unchanged():
    read = ("Delta Award", {"funder_status": "open_deadline", "programs": [
        prog("Delta Award", "open_deadline", "2027-03-09", "Delta Award due March 9, 2027", DELTA["url"])]})
    assert _run_unchanged([_grant()], [read], today="2027-02-06")[0]["reread"] == 0  # 31 days before
    s, br, _ = _run_unchanged([_grant()], [read], today="2027-02-07")
    assert (s["reread"], s["read"], s["unchanged"], s["same"]) == (1, 1, 0, 1) and br.calls
    assert R.reread_due([_grant()], "2027-02-07", "2027-02-14") == []  # read inside the window already
    assert R.reread_due([_grant(due=""), _grant(due="2027-01")], "2026-12-10", TODAY) == []


def _seen(status="open_deadline", due="2027-03-09", **kw):
    return {"title": "Delta Award", "status": status, "first_deadline": due, "left_out": "", **kw}


@pytest.mark.parametrize("seen, grants, hold, today, n", [
    (_seen(), [], [], "2027-01-09", 1),                                          # open, not held, 30 days since the read
    (_seen("open_all_year", None), [], [], "2027-01-09", 1),
    (_seen(), [], [], "2027-01-08", 0),                                          # once a month at most
    (_seen(), [_grant(due="2027-06-01")], [], "2027-01-09", 0),                  # held
    (_seen(left_out="for students only"), [], [], "2027-01-09", 0),              # left out for a reason
    (_seen(), [], ["Delta Award"], "2027-01-09", 0),                             # held back by hand
    (_seen(due="2027-01-05"), [], [], "2027-01-09", 0),                          # passed
    (_seen("closed"), [], [], "2027-01-09", 0)])
def test_an_open_program_that_was_not_saved_is_read_again(seen, grants, hold, today, n):
    client = FakeDynamo({DELTA["url"]: R.text_hash(DELTA["text"])}, grants=grants, programs={"Example Fund": [seen]})
    read = ("Delta Award", {"funder_status": "unknown", "programs": []})
    s = R.run([{"funder": "Example Fund", "pages": [DELTA["url"]], "hold": hold}], client=client,
              bedrock=FakeBedrock([read]), fetch=lambda u: DELTA, today=today)
    assert (s["reread"], s["unchanged"]) == (n, 1 - n)


CLOSED_READ = {"funder_status": "closed", "programs": [
    prog("Delta Award", "closed", "2026-12-01", "Delta Award due March 9, 2027", DELTA["url"])]}


@pytest.mark.parametrize("second, closed", [("no", True), ("yes", False), ("opens_later", False), ("unknown", False), (None, False)])
def test_a_grant_whose_first_step_has_passed_is_closed_only_if_both_reads_agree(second, closed):
    client = FakeDynamo(grants=[_grant()])
    s = R.run([{"funder": "Example Fund", "pages": [DELTA["url"]]}], apply=True, client=client, score={}, today=TODAY,
              bedrock=FakeBedrock([agrees(None, open=second), ("Delta Award", CLOSED_READ)]), fetch=lambda u: DELTA)
    assert s["close"] == closed
    assert _updates(client.puts) == ([("GRANT#funder_page:delta", {"status": "closed", "last_confirmed": TODAY})] if closed else [])


@pytest.mark.parametrize("next_round, closed", [("2027-06-15", False), ("2026-06-15", True), ("June 15", True)])
def test_a_grant_with_a_later_round_on_the_page_is_not_closed(next_round, closed):
    client = FakeDynamo(grants=[_grant()])
    s = R.run([{"funder": "Example Fund", "pages": [DELTA["url"]]}], apply=True, client=client, score={}, today=TODAY,
              bedrock=FakeBedrock([agrees(None, open="no", next_round=next_round), ("Delta Award", CLOSED_READ)]), fetch=lambda u: DELTA)
    assert s["close"] == closed and bool(_updates(client.puts)) == closed


def _plan(programs, **held):
    result = {"funder": "Example Fund", "drops": [], "programs": programs}
    corpus = [corpus_record(**_grant(**held))]
    return [a[:2] if a[0] != "new" else ("new",) for a in R.plan_grants(result, corpus, TODAY)], result


def test_close_is_only_for_our_own_current_row_with_no_open_round():
    shut = prog("Delta Award", "closed", "2026-12-01", "q", DELTA["url"])
    passed = prog("Delta Award", "unknown", "2026-12-01", "q", DELTA["url"])  # an "open" program whose date has gone
    unclear = prog("Delta Award", "unknown", "", "q", DELTA["url"])
    again = {**prog("Delta Award", "open_deadline", "2027-03-09", "q", DELTA["url"]), "confirmed": True}
    close = [("close", "funder_page:delta")]
    assert _plan([shut])[0] == _plan([passed])[0] == _plan([shut], due="")[0] == close
    assert _plan([unclear])[0] == _plan([shut], source="manual_url")[0] == _plan([shut], due="2026-11-01")[0] == []
    assert _plan([shut, again])[0] == _plan([again, shut])[0] == [("same", "funder_page:delta")]
    assert _plan([shut, {**again, "confirmed": False}])[0] == []
    assert _plan([shut], sponsor="Totally Different Society")[0] == []  # same title, another funder's grant
    assert _plan([{**shut, "held_by_hand": True}])[0] == []


def test_another_funders_grant_with_the_same_title_keeps_its_deadline():
    read = {**prog("Investigator Initiated Research (IIR)", "open_deadline", "2027-01-22", "q", DELTA["url"]), "confirmed": True}
    other = dict(title="Investigator Initiated Research (IIR) Grants", sponsor="Another Safety Trust",
                 source_url="https://trust.example.net/iir")
    assert _plan([read], due="2027-02-15", **other)[0] == [("new",)]
    assert _plan([read], due="2027-02-15", **{**other, "source_url": "https://trust.example.net/iir.pdf"})[0] == [("new",)]
    assert _plan([read], due="2027-01-22", **other)[0] == [("same", "funder_page:delta")]  # a joint award
    assert _plan([read], due="2027-02-15", **{**other, "source_url": DELTA["url"]})[0] == [("update", "funder_page:delta")]


def test_next_round_reopens_a_closed_grant():
    again = {**prog("Delta Award", "open_deadline", "2027-03-09", "q", DELTA["url"]), "confirmed": True}
    result = {"funder": "Example Fund", "drops": [], "programs": [again]}
    actions = R.plan_grants(result, [corpus_record(**_grant(status="closed"))], TODAY)
    assert [a[0] for a in actions] == ["replace"]
    assert (actions[0][1].opportunity_id, actions[0][1].status) == ("funder_page:delta", "open")


@pytest.mark.parametrize("said, kept", [
    ({"institution_limit": 2, "limit_quote": "Each institution may nominate two candidates"}, (2, False)),
    ({"invited_institutions": True, "limit_quote": "Each institution may nominate two candidates"}, (None, True)),
    ({"institution_limit": 2, "limit_quote": "One application per campus"}, (None, False)),  # not on the page
    ({"institution_limit": 2}, (None, False)),
    ({"institution_limit": True, "limit_quote": "Each institution may nominate two candidates"}, (None, False)),
    ({}, (None, False)),
])
def test_a_limit_counts_only_with_a_passage_from_the_page(said, kept):
    page = {**DELTA, "text": DELTA["text"] + " Each institution may nominate two candidates."}
    br = FakeBedrock([("Programs to check for limits", {"programs": [{"title": "Delta Award", **said}]})])
    got = R.add_limits("Example Fund", DELTA_READ["programs"], [page], br)[0]
    assert (got["institution_limit"], got["invited_institutions"]) == kept and bool(got["limit_quote"]) == any(kept)


def test_a_limited_program_is_kept_with_the_status_and_makes_no_new_grant():
    page = {**DELTA, "text": DELTA["text"] + " Each institution may nominate two candidates."}
    read = {"funder_status": "open_deadline", "programs": [{
        **prog("Delta Award", "open_deadline", "2027-03-09", "Delta Award due March 9, 2027", DELTA["url"]),
        "first_deadline_kind": "nomination"}]}
    limit = {"programs": [{"title": "Delta Award", "institution_limit": 2, "limit_quote": "Each institution may nominate two candidates"}]}
    for grants, new, same in (([], 0, 0), ([_grant()], 0, 1)):  # one we hold already is left alone
        client = FakeDynamo(grants=grants)
        s = R.run([{"funder": "Example Fund", "pages": [DELTA["url"]]}], apply=True, client=client, score={}, today=TODAY,
                  bedrock=FakeBedrock([("Programs to check for limits", limit), ("Programs to describe", {"programs": []}), ("Delta Award", read)]),
                  fetch=lambda u: page)
        assert (s["new"], s["same"]) == (new, same)
        row = next(p["Item"] for p in client.puts if p.get("Item", {}).get("PK") == {"S": R.STATUS_PK})
        saved = json.loads(row["programs"]["S"])[0]
        assert (saved["institution_limit"], saved["first_deadline_kind"]) == (2, "nomination")
        assert saved["left_out"] == ("" if grants else "limited to 2 per institution")
    shut = {**prog("Delta Award", "open_deadline", "2027-03-09", "q", DELTA["url"]), "confirmed": True, "institution_limit": 2}
    assert _plan([shut], status="closed")[0] == _plan([shut], due="2026-03-09")[0] == []  # a new round doesn't bring it back



def test_a_disputed_close_is_read_again_next_week():
    for second, hashes in (("unknown", 0), ("no", 1)):
        client = FakeDynamo(grants=[_grant()])
        R.run([{"funder": "Example Fund", "pages": [DELTA["url"]]}], apply=True, client=client, score={}, today=TODAY,
              bedrock=FakeBedrock([agrees(None, open=second), ("Delta Award", CLOSED_READ)]), fetch=lambda u: DELTA)
        assert sum(p.get("Item", {}).get("PK") == {"S": R.PAGE_PK} for p in client.puts) == hashes


def test_a_grant_open_under_a_reworded_title_is_not_closed():
    """The old round reads closed and claims the held row; the open one is then a copy of that row."""
    old, new = prog("Delta Award", "closed", "2026-12-01", "q", DELTA["url"]), {
        **prog("Delta Award 2027 Competition", "open_deadline", "2027-03-09", "q", DELTA["url"]), "confirmed": True}
    result, corpus = {"funder": "Example Fund", "drops": [], "programs": [old, new]}, [corpus_record(**_grant())]
    actions = R.plan_grants(result, corpus, TODAY)
    br = FakeBedrock([("Program: Delta Award 2027", agrees("2027-03-09", same_as=1)[1]), agrees(None, open="no")])
    assert R.check_actions(result, actions, corpus, [DELTA], bedrock=br, fetch=lambda u: DELTA, today=TODAY) == ([], False)


def test_an_unchanged_page_is_read_again_every_month_while_a_grant_is_closed():
    for today, n in (("2027-01-08", 0), ("2027-01-09", 1)):  # last read 2026-12-10
        assert _run_unchanged([_grant(status="closed")], today=today)[0]["reread"] == n
    assert _run_unchanged([_grant(due="2026-11-01")], today="2027-01-09")[0]["reread"] == 0


def test_one_funders_failed_write_does_not_stop_the_run():
    class Flaky(FakeDynamo):
        def update_item(self, **kw):
            raise RuntimeError("ConditionalCheckFailed")

    entry = {"funder": "Example Fund", "pages": [DELTA["url"]]}
    read = {"funder_status": "open_deadline", "programs": [
        prog("Delta Award", "open_deadline", "2027-03-09", "Delta Award due March 9, 2027", DELTA["url"])]}
    for hashes in ({DELTA["url"]: R.text_hash(DELTA["text"])}, {}):  # unchanged page, then a read one
        client = Flaky(hashes, grants=[_grant()])
        s = R.run([entry, entry], apply=True, client=client, bedrock=FakeBedrock([("Delta Award", read)]),
                  fetch=lambda u: DELTA, score={}, today=TODAY)
        assert s["failed"] == 2 and client.puts == []
