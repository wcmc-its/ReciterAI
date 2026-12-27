from pipeline_grants import ingest_submissions as mod
from pipeline_grants.safe_fetch import FetchRejected
from utils.bedrock_client import SONNET_MODEL

URL = "https://www.skincancer.org/about-us/research-grants"

EXTRACTION = {
    "programs": [
        {"title": "Todd Nagel Memorial Research Grant Award",
         "sponsor": "The Skin Cancer Foundation",
         "synopsis": "One-year research grant for early-career dermatology investigators.",
         "eligibility_raw": "dermatology residents, fellows and investigators within 10 years",
         "estimated_funding": "$50,000", "due_date": None},
        {"title": "Annual Melanoma Symposium Travel Award",
         "sponsor": "The Skin Cancer Foundation",
         "synopsis": "Travel support to attend the symposium.",
         "eligibility_raw": "", "estimated_funding": 2000, "due_date": None},
        {"title": "Expired Pilot Award",
         "sponsor": "The Skin Cancer Foundation",
         "synopsis": "A pilot award whose deadline has passed.",
         "eligibility_raw": "", "due_date": "2020-01-01"},
        {"title": "Hartwell Individual Biomedical Research Award",
         "sponsor": "The Hartwell Foundation",
         "synopsis": "Already in the corpus under another source.",
         "eligibility_raw": "", "due_date": None},
    ],
}


class _FakeBedrock:
    """Both calls are now Sonnet (#eligibility Sonnet swap), so route by purpose, not model:
    the per-opportunity judge sends a "Title: ..." user turn; page extraction sends page text."""

    def call_json(self, model, messages, **kwargs):
        assert model == SONNET_MODEL
        content = messages[0]["content"]
        if not content.startswith("Title:"):  # the page-extraction call
            return EXTRACTION
        if "Travel Award" in content:          # the judge call
            return {"is_research": False, "reason": "travel support, not research funding"}
        return {"is_research": True, "reason": "substantive",
                "appeal_by_stage": {"grad": 0.2, "postdoc": 0.6, "early": 0.9, "mid": 0.5, "senior": 0.3}}


def _scoring_stub(**kwargs):
    return {"skin_cancer": {"score": 0.9, "rationale": "dermatology research"}}


def _process(monkeypatch, corpus, url=URL, final=None):
    monkeypatch.setattr(mod, "fetch_submitted_page", lambda url: (final or url, "Research grants page text " * 40))
    monkeypatch.setattr(mod.scoring, "score_grant_text", lambda **kw: _scoring_stub(**kw))
    return mod.process_submission(
        {"sk": "2026-07-06T12:00:00.000Z#ab12cd34", "url": url},
        bedrock=_FakeBedrock(), taxonomy={}, taxonomy_version="taxonomy_v2",
        int_to_id={}, id_to_int={}, corpus=corpus,
    )


def test_source_id_is_deterministic_and_url_scoped():
    a = mod.make_submission_source_id("Todd Nagel Award", URL)
    b = mod.make_submission_source_id("Todd Nagel Award", URL)
    c = mod.make_submission_source_id("Todd Nagel Award", "https://other.org/page")
    assert a == b
    assert a != c  # same award name on a different page never collides
    assert a.startswith("todd-nagel-award-")


def test_build_opportunity_coerces_amounts_and_dates():
    opp = mod.build_opportunity(
        {"title": "X Award", "sponsor": "", "synopsis": "s",
         "estimated_funding": "$50,000", "award_ceiling": "junk", "due_date": "next spring"},
        url=URL, ingested_at="2026-07-06T00:00:00Z",
    )
    assert opp.estimated_funding == 50000
    assert opp.award_ceiling is None
    assert opp.due_date == ""            # non-ISO date degrades to unknown, not garbage
    assert opp.sponsor == ""             # blank, never the web address
    assert opp.source == "manual_url"
    assert opp.opportunity_id.startswith("manual_url:x-award-")


def test_process_submission_keeps_research_drops_travel_expired_and_dup(monkeypatch):
    corpus = [mod.corpus_record(title="The Hartwell Individual Biomedical Research Award",
                                opportunity_id="wcm_curated:hartwell-abc123", source="wcm_curated")]
    outcome = _process(monkeypatch, corpus)
    assert outcome["status"] == "processed"
    # 4 extracted: travel (judge), expired (gate), Hartwell (token-identical dup) drop
    assert len(outcome["produced"]) == 1
    assert outcome["produced"][0].startswith("manual_url:todd-nagel-memorial")
    assert len(outcome["items"]) == 1
    item = outcome["items"][0]
    assert item["source"]["S"] == "manual_url"
    assert item["is_research"]["BOOL"] is True
    # the kept program now guards the rest of the run against re-submission
    assert corpus[-1]["title"] == "Todd Nagel Memorial Research Grant Award"
    assert corpus[-1]["opportunity_id"] == outcome["produced"][0]


def test_a_newsletter_link_is_stored_as_the_page_it_leads_to(monkeypatch):
    mailer = "https://click.email.example.org/?qs=reader-token"
    item = _process(monkeypatch, [], url=mailer, final="https://acme.org/grants?id=7")["items"][0]
    assert item["source_url"]["S"] == "https://acme.org/grants?id=7"
    # The id still comes from the submitted link, so submitting it again makes no second grant.
    title = item["title"]["S"]
    assert item["opportunity_id"]["S"].endswith(mod.make_submission_source_id(title, mailer))
    # On the same site the submitted link stands, with the part of the page it points to.
    assert mod._page_address("https://acme.org/g#two", "https://acme.org/grants/") == "https://acme.org/g#two"


def test_process_submission_rejects_when_nothing_survives(monkeypatch):
    monkeypatch.setattr(mod, "fetch_submitted_page", lambda url: (url, "text " * 200))
    monkeypatch.setattr(
        mod, "extract_programs",
        lambda text, url, bedrock: [{"title": "Old Award", "due_date": "2020-01-01", "synopsis": "s"}],
    )
    outcome = mod.process_submission(
        {"sk": "s", "url": URL}, bedrock=None, taxonomy={}, taxonomy_version="v",
        int_to_id={}, id_to_int={}, corpus=[],
    )
    assert outcome["status"] == "rejected"
    assert "expired deadline" in outcome["reject_reason"]
    assert outcome["items"] == []


def test_process_submission_rejects_on_guarded_fetch_failure(monkeypatch):
    def blocked(url):
        raise FetchRejected("ssrf_blocked", "resolves to non-public 10.0.0.5")
    monkeypatch.setattr(mod, "fetch_submitted_page", blocked)
    outcome = mod.process_submission(
        {"sk": "s", "url": "https://internal.example.org"}, bedrock=None, taxonomy={},
        taxonomy_version="v", int_to_id={}, id_to_int={}, corpus=[],
    )
    assert outcome["status"] == "rejected"
    assert "ssrf_blocked" in outcome["reject_reason"]


def test_mark_submission_update_shape():
    calls = {}

    class _FakeClient:
        def update_item(self, **kwargs):
            calls.update(kwargs)

    mod.mark_submission(_FakeClient(), "2026-07-06T12:00:00.000Z#ab12cd34",
                        status="processed", produced=["manual_url:x-award-abc123"])
    assert calls["Key"] == {"PK": {"S": "SUBMISSION"}, "SK": {"S": "2026-07-06T12:00:00.000Z#ab12cd34"}}
    assert ":ids" in calls["ExpressionAttributeValues"]
    assert calls["ExpressionAttributeNames"] == {"#st": "status"}
    assert "reject_reason" not in calls["UpdateExpression"]


# --- suppressed submissions (status recheck in the drain + produced-row cleanup) ---
def test_get_submission_status_reads_item():
    class _FakeClient:
        def get_item(self, **kw):
            assert kw["Key"] == {"PK": {"S": "SUBMISSION"}, "SK": {"S": "sk1"}}
            return {"Item": {"status": {"S": "suppressed"}}}

    assert mod.get_submission_status(_FakeClient(), "sk1") == "suppressed"


def test_get_submission_status_missing_row_is_empty():
    class _FakeClient:
        def get_item(self, **kw):
            return {}

    assert mod.get_submission_status(_FakeClient(), "gone") == ""


def test_drain_skips_submission_suppressed_after_listing(monkeypatch):
    monkeypatch.setattr(mod.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2"})
    monkeypatch.setattr(mod.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(mod, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(mod, "get_dynamo_client", lambda region=None: object())
    monkeypatch.setattr(mod, "list_pending", lambda client: [
        {"sk": "sk-suppressed", "url": "https://a.org", "note": "", "submitted_by": ""},
        {"sk": "sk-live", "url": "https://b.org", "note": "", "submitted_by": ""},
    ])
    monkeypatch.setattr(mod, "load_corpus", lambda client: [])

    def no_list():
        raise OSError("funder list not readable")  # it only names sponsors: the drain goes on
    monkeypatch.setattr(mod, "funder_names", no_list)
    statuses = {"sk-suppressed": "suppressed", "sk-live": "pending"}
    monkeypatch.setattr(mod, "get_submission_status", lambda client, sk: statuses[sk])

    processed_sks = []

    def _process(sub, **kw):
        processed_sks.append(sub["sk"])
        return {"status": "processed", "produced": ["manual_url:x"], "reject_reason": None,
                "items": [{"PK": {"S": "GRANT#manual_url:x"}}], "artifact": []}

    monkeypatch.setattr(mod, "process_submission", _process)
    marked = []
    monkeypatch.setattr(mod, "mark_submission", lambda client, sk, **kw: marked.append(sk))
    monkeypatch.setattr(mod, "put_grants", lambda client, items, **kw: len(items))

    summary = mod.drain()
    assert processed_sks == ["sk-live"]       # suppressed one never fetched/scored
    assert marked == ["sk-live"]              # ...and its status row is left alone
    assert summary["skipped_not_pending"] == 1 and summary["processed"] == 1
    # The drain must NOT publish the grants/latest opportunities artifact: SPS reads
    # the GRANT# rows via DDB, and a drain-side publish of only this run's items would
    # trip persist.py's shrink guard against the same-night full-sweep manifest on the
    # shared daily Fargate task (or, if it passed, clobber the sweep's artifact).
    # Re-adding the import/call requires solving that interaction first.
    assert not hasattr(mod, "publish_opportunities_artifact")


class _CleanupClient:
    """Query pages of suppressed SUBMISSION rows; records deletes + updates."""

    def __init__(self, items):
        self._items = items
        self.deleted, self.updated = [], []

    def get_paginator(self, _op):
        items = self._items

        class _P:
            def paginate(self, **_kw):
                return [{"Items": items}]

        return _P()

    def delete_item(self, **kw):
        self.deleted.append(kw)

    def update_item(self, **kw):
        self.updated.append(kw)


def _suppressed_item(sk, produced, deleted_at=""):
    item = {"PK": {"S": "SUBMISSION"}, "SK": {"S": sk}, "status": {"S": "suppressed"},
            "produced_opportunity_ids": {"L": [{"S": p} for p in produced]}}
    if deleted_at:
        item["produced_deleted_at"] = {"S": deleted_at}
    return item


def test_cleanup_suppressed_dry_run_is_default_and_deletes_nothing():
    client = _CleanupClient([_suppressed_item("sk1", ["manual_url:a", "manual_url:b"])])
    summary = mod.cleanup_suppressed(client)
    assert summary == {"suppressed": 1, "with_produced": 1,
                       "grant_items_deleted": 0, "dry_run": True}
    assert client.deleted == [] and client.updated == []


def test_cleanup_suppressed_apply_deletes_produced_and_stamps():
    client = _CleanupClient([
        _suppressed_item("sk1", ["manual_url:a", "manual_url:b"]),
        _suppressed_item("sk2", []),               # suppressed before it ever produced
    ])
    summary = mod.cleanup_suppressed(client, apply=True)
    assert summary["grant_items_deleted"] == 2 and summary["with_produced"] == 1
    assert [d["Key"]["PK"]["S"] for d in client.deleted] == ["GRANT#manual_url:a", "GRANT#manual_url:b"]
    assert all(d["Key"]["SK"] == {"S": "META"} for d in client.deleted)
    # the drained submission is stamped so re-runs skip it; the empty one untouched
    assert len(client.updated) == 1
    upd = client.updated[0]
    assert upd["Key"] == {"PK": {"S": "SUBMISSION"}, "SK": {"S": "sk1"}}
    assert "produced_deleted_at" in upd["UpdateExpression"]


def test_cleanup_suppressed_skips_already_cleaned():
    client = _CleanupClient(
        [_suppressed_item("sk1", ["manual_url:a"], deleted_at="2026-07-01T00:00:00Z")])
    summary = mod.cleanup_suppressed(client, apply=True)
    assert summary["grant_items_deleted"] == 0 and summary["with_produced"] == 0
    assert client.deleted == [] and client.updated == []


# --- submissions with ``details`` (built from a WCM funding email) ---
WCM = "https://research.weill.cornell.edu/funding/funding-opportunities/"
TODAY = "2026-12-17"


def _details(**over):
    return {"title": "Acme Scholars Program", "sponsor": "", "description": "Funds early research.",
            "eligibility": "Assistant professors.", "budget": "$100,000 per year", "limit": "1 application",
            "shared_with_ithaca": False, "internal_deadline": "2027-01-13",
            "sponsor_deadline": "2027-03-01", "anticipated": False, "wcm_page": "", **over}


def _held(**over):
    return mod.corpus_record(**{"opportunity_id": "wcm_curated:acme", "source": "wcm_curated",
                                "title": "Acme Scholars Program", **over})


def _run(monkeypatch, details, corpus=None, url="https://acme.org/scholars", page=None, score=True):
    def fetch(_url):
        if page is None:
            raise FetchRejected("fetch_failed", "HTTP 403")
        return "page"
    monkeypatch.setattr(mod, "now_iso", lambda: TODAY + "T12:00:00Z")
    monkeypatch.setattr(mod, "fetch_page_text", fetch)
    monkeypatch.setattr(mod, "fetch_submitted_page", lambda u: (u, fetch(u)))
    monkeypatch.setattr(mod, "extract_programs", lambda *a: page)
    monkeypatch.setattr(mod.scoring, "score_grant_text", lambda **kw: _scoring_stub(**kw))
    return mod.process_submission(
        {"sk": "s", "url": url, "details": details}, bedrock=_FakeBedrock(), taxonomy={},
        taxonomy_version="v", int_to_id={}, id_to_int={}, corpus=[] if corpus is None else corpus, score=score)


def test_details_build_the_grant_without_the_page(monkeypatch):
    def no_fetch(*a):
        raise AssertionError("a complete email needs no fetch")
    monkeypatch.setattr(mod, "_page_program", no_fetch)
    item = _run(monkeypatch, _details())["items"][0]
    assert item["due_date"]["S"] == "2027-03-01" and item["status"]["S"] == "open"
    assert item["award_ceiling"]["N"] == "100000" and "Award: $100,000 per year" in item["synopsis"]["S"]
    assert item["wcm_internal_deadline"] == {"S": "2027-01-13"}
    assert item["wcm_application_limit"] == {"S": "1 application"}
    assert item["wcm_shared_with_ithaca"] == {"BOOL": False}
    assert item["wcm_page"] == {"NULL": True}     # written even when unknown: see PRESERVED_ATTRS


def test_unreadable_page_keeps_the_grant(monkeypatch):
    out = _run(monkeypatch, _details(description="", eligibility="", budget=""))
    assert out["status"] == "processed"
    assert out["items"][0]["synopsis"]["S"] == "Acme Scholars Program."


def test_page_first_uses_the_email_only_when_the_page_is_unreadable(monkeypatch):
    d = _details(title="Awards for Widgets", internal_deadline="", page_first=True)
    page = [{"title": "Widget Prize One", "synopsis": "s"}, {"title": "Widget Grant Two", "synopsis": "s"}]
    assert len(_run(monkeypatch, d, page=page)["produced"]) == 2
    out = _run(monkeypatch, d)
    assert out["produced"][0].startswith("manual_url:awards-for-widgets") and out["items"][0]["due_date"]["S"] == "2027-03-01"


def test_page_fills_blanks_and_email_deadline_wins(monkeypatch):
    page = [{"title": "Other Award", "synopsis": "no"},
            {"title": "The Acme Scholars Award", "synopsis": "From the page.", "due_date": "2027-09-09"}]
    item = _run(monkeypatch, _details(description=""), page=page)["items"][0]
    assert item["synopsis"]["S"].startswith("From the page.") and item["due_date"]["S"] == "2027-03-01"
    # last round's date still on the page is not this round's
    page[1]["due_date"] = "2026-03-01"
    assert _run(monkeypatch, _details(sponsor_deadline=""), page=page)["status"] == "processed"
    item = _run(monkeypatch, _details(sponsor_deadline="", budget=""), page=page)["items"][0]
    assert item["due_date"]["S"] == ""


def test_anticipated_is_forecasted_and_passed_wcm_deadline_is_rejected(monkeypatch):
    assert _run(monkeypatch, _details(anticipated=True))["items"][0]["status"]["S"] == "forecasted"
    out = _run(monkeypatch, _details(internal_deadline="2026-12-16"))
    assert out["status"] == "rejected" and "expired deadline 2026-12-16" in out["reject_reason"]
    # today is still open; a sponsor deadline before WCM's own is dropped, not trusted
    out = _run(monkeypatch, _details(internal_deadline=TODAY, sponsor_deadline="2026-01-01"))
    assert out["items"][0]["due_date"]["S"] == "" and out["items"][0]["wcm_sponsor_deadline"] == {"NULL": True}


def test_returning_program_updates_its_stale_row_in_place(monkeypatch):
    for held in (_held(), _held(due_date="2026-02-01"), _held(due_date="2027-02-01", wcm_internal_deadline="2026-11-01")):
        corpus = [held]
        out = _run(monkeypatch, _details(), corpus)
        assert out["produced"] == ["wcm_curated:acme"]
        assert out["items"][0]["PK"]["S"] == "GRANT#wcm_curated:acme" and out["items"][0]["source"]["S"] == "wcm_curated"
        assert len(corpus) == 1 and corpus[0]["wcm_internal_deadline"] == "2027-01-13"
        # the same round again in the same run is a duplicate
        assert "duplicate of wcm_curated:acme" in _run(monkeypatch, _details(), corpus)["reject_reason"]


def test_update_keeps_held_text_the_email_lacks(monkeypatch):
    corpus = [_held(synopsis="Held synopsis.", sponsor="Acme Foundation")]
    item = _run(monkeypatch, _details(description=""), corpus)["items"][0]
    assert item["synopsis"]["S"].startswith("Held synopsis.") and item["sponsor"]["S"] == "Acme Foundation"


def test_current_row_takes_the_wcm_deadline_only(monkeypatch):
    grants_gov = _held(opportunity_id="grants_gov:1", source="grants_gov", due_date="2029-05-25")
    for held in (grants_gov, _held(opportunity_id="grants_gov:1", source="grants_gov")):   # dated; rolling
        out = _run(monkeypatch, _details(), [held])
        assert (out["status"], out["produced"], out["items"]) == ("processed", [], [])
        oid, attrs = out["wcm_update"]
        assert oid == "grants_gov:1" and attrs["wcm_internal_deadline"] == {"S": "2027-01-13"}
        assert "due_date" not in attrs and "status" not in attrs   # the daily sweep owns those
    # WCM's deadline passing does not close a grants.gov notice: next round annotates it again
    held = _held(opportunity_id="grants_gov:1", source="grants_gov", due_date="2029-05-25", wcm_internal_deadline="2026-01-01")
    assert _run(monkeypatch, _details(limit=""), [held])["wcm_update"][1]["wcm_application_limit"] == {"NULL": True}


def test_extended_deadline_reaches_a_current_row_without_erasing_the_limit(monkeypatch):
    corpus = [_held(wcm_internal_deadline="2027-01-04", due_date="2027-02-01")]
    _, attrs = _run(monkeypatch, _details(limit=""), corpus)["wcm_update"]
    assert attrs["wcm_internal_deadline"] == {"S": "2027-01-13"} and attrs["due_date"] == {"S": "2027-03-01"}
    assert "wcm_application_limit" not in attrs
    assert corpus[0]["wcm_internal_deadline"] == "2027-01-13"


def test_closed_grants_gov_notice_is_not_reused(monkeypatch):
    held = _held(opportunity_id="grants_gov:1", source="grants_gov", due_date="2026-01-01")
    out = _run(monkeypatch, _details(), [held])
    assert out["produced"][0].startswith("manual_url:acme-scholars")


def test_undated_email_never_replaces_an_undated_row(monkeypatch):
    out = _run(monkeypatch, _details(internal_deadline="", sponsor_deadline=""), [_held()])
    assert "duplicate" in out["reject_reason"]


def _find(corpus, title, urls=(), sponsor=""):
    rec = mod.find_held(corpus, title=title, sponsor=sponsor, urls=list(urls), today=TODAY, incoming_dated=True)
    return rec and rec["opportunity_id"]


def test_find_held_evidence_order():
    by_page = _held(opportunity_id="p", title="Acme Foundation - Acme Fellows", source_url=WCM + "acme-fellows")
    assert _find([by_page], "Acme Senior Fellows 2027", [WCM + "acme-fellows"]) == "p"
    # the general WCM list, and a funder page shared by several awards, identify nothing
    assert _find([_held(title="X", source_url=WCM + "wcm-funding-database")], "Y", [WCM + "wcm-funding-database?f=1"]) is None
    assert _find([_held(title="X", source_url="https://acme.org/apply")], "Y", ["https://acme.org/apply"]) is None
    # generic words are ignored, but an ambiguous or one-word match updates nothing
    assert _find([_held(title="Acme Scholars Awards")], "Acme Foundation Scholars Program") == "wcm_curated:acme"
    assert _find([_held(title="Acme Scholars Awards"), _held(title="Acme Scholars Grant")], "Acme Foundation Scholars") is None
    assert _find([_held(title="Acme Award")], "Acme Grant Program") is None
    assert _find([_held(title="Centers for X (P30)")], "NIH: Centers for X (P30)") == "wcm_curated:acme"
    # same title, different funder
    assert _find([_held(title="Young Investigator Award", sponsor="Beta Society")], "Young Investigator Award", sponsor="Acme Fund") is None


def test_find_held_keeps_different_programs_apart():
    # real pairs from the review: one funder's two programs, and one title at several funders
    assert _find([_held(title="St. Baldrick's Fellowship Award")], "St. Baldrick's Foundation: Research Grants") is None
    held = [_held(title="Acme Scholars", source_url=WCM + "acme-a")]
    assert _find(held, "Acme Scholars", [WCM + "acme-2027"]) == "wcm_curated:acme"   # same title, new page
    assert _find(held, "Acme Scholars Award", [WCM + "acme-b"]) is None              # reworded and a new page
    many = [_held(title="Postdoctoral Fellowships", sponsor=f"American {x} Society") for x in ("Cancer", "Heart")]
    assert _find(many, "Postdoctoral Fellowships") is None
    assert _find(many[:1], "Postdoctoral Fellowships", sponsor="American Heart Association") is None
    assert _find(many, "Postdoctoral Fellowships", sponsor="American Cancer Society") == "wcm_curated:acme"


def test_agency_prefix_submitted_twice_is_one_grant(monkeypatch):
    corpus = []
    d = _details(title="NIH: Widget Biology Centers (P50)")
    assert _run(monkeypatch, d, corpus)["status"] == "processed"
    assert "duplicate" in _run(monkeypatch, d, corpus, url="https://other.org/x")["reject_reason"]


def test_nih_email_without_a_colon_marks_the_grants_gov_row(monkeypatch):
    held = _held(opportunity_id="grants_gov:1", source="grants_gov", title="The Widget Consortium (U01)", due_date="2027-03-05")
    out = _run(monkeypatch, _details(title="NIH The Widget Consortium (U01)"), [held])
    assert out["wcm_update"][0] == "grants_gov:1" and not out["items"]


def test_announcement_page_repeats_a_current_grants_gov_row_only(monkeypatch):
    d = {"title": "Announcement: Full announcement", "page_first": True}
    dated = {"synopsis": "s", "due_date": "2027-03-05"}
    held = dict(opportunity_id="grants_gov:1", source="grants_gov", title="Widgets &amp; Cells &ndash; Tools (R01)", due_date="2027-03-05")
    for title in ("PAR-27-081: Widgets & Cells \u2013 Tools (R01)", "Widgets & Cells \u2013 Tools (R01) - RFA-DA-28-015",
                  "NIH Widgets & Cells \u2013 Tools (R01) (RFA-DA-28-015)"):
        page = [{"title": title, **dated}]
        assert "duplicate of grants_gov:1" in _run(monkeypatch, d, [_held(**held)], page=page)["reject_reason"]
        # a reissued notice keeps its title: an expired row does not block the new round
        assert _run(monkeypatch, d, [_held(**{**held, "due_date": "2026-03-05"})], page=page)["status"] == "processed"
        assert _run(monkeypatch, d, [_held(**{**held, "source": "spin"})], page=page)["status"] == "processed"


def test_next_years_round_clears_last_years_limit(monkeypatch):
    held = _held(wcm_internal_deadline="2026-12-20", due_date="2027-01-05")
    _, attrs = _run(monkeypatch, _details(internal_deadline="2027-12-01", sponsor_deadline="", limit=""), [held])["wcm_update"]
    assert attrs["wcm_application_limit"] == {"NULL": True}
    assert attrs["due_date"] == {"S": ""} and held["due_date"] == ""   # before WCM's deadline: last round's


def test_sponsor_date_alone_does_not_reopen_a_closed_round(monkeypatch):
    held = _held(wcm_internal_deadline="2026-12-01", due_date="2027-02-01")
    d = _details(internal_deadline="", sponsor_deadline="2027-02-01")
    assert "duplicate" in _run(monkeypatch, d, [held])["reject_reason"]
    assert _run(monkeypatch, {**d, "sponsor_deadline": "2027-11-01"}, [held])["produced"] == ["wcm_curated:acme"]


def test_page_about_another_program_is_ignored(monkeypatch):
    page = [{"title": "Totally Different Prize", "synopsis": "Wrong.", "due_date": "2020-01-01"}]
    item = _run(monkeypatch, _details(description="", internal_deadline="", sponsor_deadline=""), page=page)["items"][0]
    assert "Wrong." not in item["synopsis"]["S"]


def test_sole_amount():
    assert mod._sole_amount("Up to $1.5 million over 3 years") == 1500000
    assert mod._sole_amount("$250K-$350K for 2 years") is None
    assert mod._sole_amount("125% of the NIH level") is None


def test_list_pending_reads_details_and_old_items():
    details = {"M": {"title": {"S": "T"}, "shared_with_ithaca": {"BOOL": True}, "limit": {"NULL": True}}}
    client = _CleanupClient([{"SK": {"S": "a"}, "details": details}, {"SK": {"S": "b"}}, {"SK": {"S": "c"}, "details": {"NULL": True}}])
    assert [p["details"] for p in mod.list_pending(client)] == [
        {"title": "T", "shared_with_ithaca": True, "limit": None}, None, None]


def test_apply_wcm_update_touches_only_named_attributes():
    client = _CleanupClient([])
    mod.apply_wcm_update(client, "grants_gov:1", {"status": {"S": "open"}})
    kw = client.updated[0]
    assert kw["Key"]["PK"] == {"S": "GRANT#grants_gov:1"} and kw["UpdateExpression"] == "SET #status = :status"
    assert kw["ConditionExpression"] == "attribute_exists(PK)"


def test_a_closed_row_does_not_block_a_page_that_is_open_now(monkeypatch):
    d, page = {"title": "x", "page_first": True}, [{"title": "Widget Scholars", "synopsis": "s", "due_date": "2027-03-05"}]
    for status, want in (("open", "rejected"), ("closed", "processed")):
        assert _run(monkeypatch, d, [_held(title="Widget Scholars", status=status)], page=page)["status"] == want


def test_a_missing_sponsor_comes_from_the_funder_list_and_is_never_a_web_address(tmp_path, caplog):
    import json
    path = tmp_path / "registry.json"
    path.write_text(json.dumps([
        {"funder": "Skin Cancer Foundation", "site": "https://www.skincancer.org", "pages": []},
        {"funder": "A Society", "site": "https://shared.org", "pages": []},
        {"funder": "Its Foundation", "site": "https://shared.org", "pages": []}]))
    names = mod.funder_names(str(path))

    def sponsor(url, said=""):
        return mod.build_opportunity({"title": "X Award", "sponsor": said}, url=url, ingested_at="", funder_of=names).sponsor
    assert sponsor(URL) == "Skin Cancer Foundation"
    assert sponsor(URL, "Named On The Page") == "Named On The Page"
    assert not caplog.records
    assert sponsor("https://shared.org/x") == sponsor("https://unknown.org/x") == ""
    assert sum("NO SPONSOR" in r.message for r in caplog.records) == 2
