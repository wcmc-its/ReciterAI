from unittest.mock import MagicMock

import pytest

import pipeline_grants.ingest as ingest
from pipeline_grants.safe_fetch import FetchRejected


def test_run_ingest_filters_and_persists(monkeypatch):
    # Two search hits; one is a travel award (regex-dropped), one is a real research grant.
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"oppHits": [{"id": "1"}, {"id": "2"}]})

    details = {
        "1": {"data": {"id": "1", "opportunityTitle": "Conference Travel Award",
                       "synopsis": {"synopsisDesc": "travel"}}},
        "2": {"data": {"id": "2", "opportunityTitle": "Cancer Research Project",
                       "synopsis": {"synopsisDesc": "research", "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}}},
    }
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity", lambda oid: details[oid]["data"])
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest.scoring, "score_grant_text",
                        lambda **kw: {"breast_cancer": {"score": 0.9, "rationale": "r"}})
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "reason": "", "appeal_by_stage": {}})
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())

    captured = {}
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())
    def _fake_put(client, items, **kw):
        captured["items"] = items
        return len(items)
    monkeypatch.setattr(ingest, "put_grants", _fake_put)
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})

    summary = ingest.run(rows=10, keyword="")
    assert summary["fetched"] == 2
    assert summary["kept"] == 1          # travel award dropped by regex_gate
    assert summary["persisted"] == 1
    assert captured["items"][0]["PK"]["S"] == "GRANT#grants_gov:2"


def test_run_ingest_drops_off_domain_grant(monkeypatch):
    # A construction-safety NOFO is real research (is_research=True) and scores well onto some
    # biomedical topic, but the judge flags is_biomedical_relevant=False -> it must be dropped,
    # not surfaced (#293). Without the gate the grant is kept (this asserts the gate fires).
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"oppHits": [{"id": "1"}]})
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity",
                        lambda oid: {"id": oid, "opportunityTitle": "Construction Safety Research",
                                     "synopsis": {"synopsisDesc": "occupational safety",
                                                  "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest.scoring, "score_grant_text",
                        lambda **kw: {"epidemiology": {"score": 0.9, "rationale": "r"}})
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "is_biomedical_relevant": False,
                                              "reason": "off-domain", "appeal_by_stage": {}})
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())

    persisted = []
    monkeypatch.setattr(ingest, "put_grants",
                        lambda client, items, **kw: (persisted.extend(items), len(items))[1])
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})

    summary = ingest.run(rows=10, keyword="")
    assert summary["kept"] == 0 and summary["persisted"] == 0
    assert persisted == []


def test_run_ingest_drops_grant_below_topic_floor(monkeypatch):
    # A biomedical-passing grant whose best topic still lands below the score floor (0.3) is a
    # force-fit (argmax onto noise) and must be dropped rather than surfaced (#293). Without the
    # floor the grant is kept.
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"oppHits": [{"id": "1"}]})
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity",
                        lambda oid: {"id": oid, "opportunityTitle": "Weakly Related Project",
                                     "synopsis": {"synopsisDesc": "research",
                                                  "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest.scoring, "score_grant_text",
                        lambda **kw: {"breast_cancer": {"score": 0.1, "rationale": "r"}})  # < score_floor
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "is_biomedical_relevant": True,
                                              "reason": "", "appeal_by_stage": {}})
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())

    persisted = []
    monkeypatch.setattr(ingest, "put_grants",
                        lambda client, items, **kw: (persisted.extend(items), len(items))[1])
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})

    summary = ingest.run(rows=10, keyword="")
    assert summary["kept"] == 0 and summary["persisted"] == 0
    assert persisted == []


def test_run_ingest_skips_failed_item_and_persists_the_rest(monkeypatch):
    # Middle opportunity's scoring raises (e.g. a non-JSON Bedrock reply); the run must
    # skip it and still persist the two good ones, not abort the whole batch.
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"oppHits": [{"id": "1"}, {"id": "2"}, {"id": "3"}]})
    titles = {"1": "Cancer Research Project", "2": "Diabetes Research Project",
              "3": "Heart Research Project"}
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity",
                        lambda oid: {"id": oid, "opportunityTitle": titles[oid],
                                     "synopsis": {"synopsisDesc": "research",
                                                  "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))

    def _score(**kw):
        if kw["opportunity_id"] == "grants_gov:2":
            raise RuntimeError("grant scoring failed for grants_gov:2: Expecting value")
        return {"breast_cancer": {"score": 0.9, "rationale": "r"}}
    monkeypatch.setattr(ingest.scoring, "score_grant_text", _score)
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "reason": "", "appeal_by_stage": {}})
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())

    persisted_items = []
    monkeypatch.setattr(ingest, "put_grants",
                        lambda client, items, **kw: (persisted_items.extend(items), len(items))[1])
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})

    summary = ingest.run(rows=10, keyword="")
    assert summary["fetched"] == 3
    assert summary["kept"] == 2
    assert summary["failed"] == 1
    assert summary["persisted"] == 2
    assert {i["PK"]["S"] for i in persisted_items} == {"GRANT#grants_gov:1", "GRANT#grants_gov:3"}


def test_run_ingest_respects_limit(monkeypatch):
    # Three research hits are available; --limit 1 must fetch/process only the first, so the
    # per-item Bedrock cost of a paginated sweep stays boundable.
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"hitCount": 3, "oppHits": [{"id": "1"}, {"id": "2"}, {"id": "3"}]})
    titles = {"1": "Cancer Research Project", "2": "Diabetes Research Project", "3": "Heart Research Project"}
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity",
                        lambda oid: {"id": oid, "opportunityTitle": titles[oid],
                                     "synopsis": {"synopsisDesc": "research"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest.scoring, "score_grant_text",
                        lambda **kw: {"breast_cancer": {"score": 0.9, "rationale": "r"}})
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "reason": "", "appeal_by_stage": {}})
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())
    monkeypatch.setattr(ingest, "put_grants", lambda client, items, **kw: len(items))
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})

    summary = ingest.run(rows=10, keyword="", limit=1)
    assert summary["fetched"] == 1
    assert summary["kept"] == 1


def test_run_ingest_skips_key_already_held_by_corpus(monkeypatch):
    # The corpus already holds this normalized key under an equal-priority source
    # (a different grants.gov listing) -> the incoming hit is skipped BEFORE any
    # Bedrock spend (judge would explode if reached).
    from pipeline_grants import dedupe

    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"oppHits": [{"id": "2"}]})
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity",
                        lambda oid: {"id": oid, "opportunityTitle": "Cancer Research Project",
                                     "synopsis": {"synopsisDesc": "research"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())

    index = dedupe.CorpusKeyIndex()
    index.add(opportunity_id="grants_gov:999", source="grants_gov",
              title="The Cancer Research Project", sponsor="")
    monkeypatch.setattr(ingest, "load_corpus_key_index", lambda client: index)

    def _boom(*_a, **_k):
        raise AssertionError("judge called for a corpus-duplicate")
    monkeypatch.setattr(ingest, "judge_opportunity", _boom)

    persisted = []
    monkeypatch.setattr(ingest, "put_grants",
                        lambda client, items, **kw: (persisted.extend(items), len(items))[1])
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})

    summary = ingest.run(rows=10, keyword="")
    assert summary["kept"] == 0 and summary["persisted"] == 0
    assert persisted == []


def test_run_ingest_counts_empty_synopsis_without_calling_bedrock(monkeypatch):
    # A content-free opportunity used to reach the scorer, fail json.loads at char 0, and land
    # in `failed` alongside genuine network blips (#269). It must now be dropped before any
    # Bedrock call and counted in its own bucket.
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"oppHits": [{"id": "1"}, {"id": "2"}]})
    details = {
        # Forecast-shaped item whose body failed to normalize -> empty synopsis.
        "1": {"data": {"id": "1", "opportunityTitle": "Cancer Research Forecast",
                       "synopsis": {"synopsisDesc": "   "}}},
        "2": {"data": {"id": "2", "opportunityTitle": "Cancer Research Project",
                       "synopsis": {"synopsisDesc": "research",
                                    "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}}},
    }
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity", lambda oid: details[oid]["data"])
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest.scoring, "score_grant_text",
                        lambda **kw: {"breast_cancer": {"score": 0.9, "rationale": "r"}})

    judged = []
    def _judge(opp, bedrock):
        judged.append(opp.opportunity_id)
        return {"is_research": True, "reason": "", "appeal_by_stage": {}}
    monkeypatch.setattr(ingest, "judge_opportunity", _judge)
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())
    monkeypatch.setattr(ingest, "put_grants", lambda client, items, **kw: len(items))
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})

    summary = ingest.run(rows=10, keyword="")
    assert summary["no_synopsis"] == 1
    assert summary["kept"] == 1
    assert summary["failed"] == 0            # counted as its own class, not as a failure
    assert judged == ["grants_gov:2"]        # the empty one never reached Bedrock


def test_close_ended_closes_only_what_grants_gov_says_is_over(monkeypatch):
    def rec(oid, source="grants_gov", status="posted", due="2099-01-01", seen="2026-12-23"):
        return {"opportunity_id": oid, "source": source, "status": status, "due_date": due,
                "ingested_at": f"{seen}T04:00:00Z"}
    monkeypatch.setattr(ingest, "now_iso", lambda: "2026-12-24T03:00:00Z")
    monkeypatch.setattr(ingest, "scan_grants", lambda client: [
        rec("grants_gov:listed"), rec("grants_gov:archived"), rec("grants_gov:closed", due=""),
        rec("grants_gov:open", seen="2026-06-22"), rec("grants_gov:norecord", seen="2026-12-17"),
        rec("grants_gov:withdrawn", seen="2026-12-16"), rec("grants_gov:error", seen="2026-06-22"),
        rec("grants_gov:already", status="closed"), rec("grants_gov:expired", due="2020-01-01"),
        rec("spin:archived", source="spin"),
    ])
    states = {"archived": {"ost": "ARCHIVED"}, "closed": {"ost": "CLOSED"},
              "open": {"ost": "POSTED"}, "norecord": {}, "withdrawn": {}}
    asked = []

    def _fetch(source_id):
        asked.append(source_id)
        if source_id == "error":
            raise RuntimeError("timeout")
        return states[source_id]
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity", _fetch)
    client = MagicMock()
    assert ingest.close_ended(client, {"listed"}) == 3
    assert asked == ["archived", "closed", "open", "norecord", "withdrawn", "error"]
    assert [c.kwargs["Key"]["PK"]["S"] for c in client.update_item.call_args_list] == [
        "GRANT#grants_gov:archived", "GRANT#grants_gov:closed", "GRANT#grants_gov:withdrawn"]
    assert client.update_item.call_args.kwargs["ExpressionAttributeValues"] == {":closed": {"S": "closed"}}


def test_close_ended_runs_on_full_sweeps_only(monkeypatch):
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities", lambda **kw: {"oppHits": []})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: MagicMock())
    monkeypatch.setattr(ingest, "put_grants", lambda client, items, **kw: 0)
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {})
    calls = []
    monkeypatch.setattr(ingest, "close_ended", lambda client, listed: calls.append(listed) or 7)
    assert ingest.run(rows=10, keyword="", limit=5)["closed"] == 0
    assert ingest.run(rows=10, keyword="cancer")["closed"] == 0
    assert calls == []
    assert ingest.run(rows=10, keyword="")["closed"] == 7


def _client_holding(*held):
    """A DynamoDB client whose update_item fails its condition for rows not in ``held``."""
    from botocore.exceptions import ClientError

    def _update(**kw):
        if kw["Key"]["PK"]["S"] not in held:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
    client = MagicMock()
    client.update_item.side_effect = _update
    return client


def test_run_ingest_refreshes_a_held_grant_the_judge_rejects(monkeypatch):
    # 273 rows kept their June dates until December: the judge said no every night, and the
    # sweep skipped the row without copying the notice's new deadline.
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities",
                        lambda **kw: {"oppHits": [{"id": "1"}, {"id": "2"}]})
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity",
                        lambda oid: {"id": oid, "opportunityTitle": f"Linguistics {oid}",
                                     "agencyDetails": {"agencyName": "National Science Foundation"},
                                     "synopsis": {"synopsisDesc": "language", "agencyName": "Pat Doe\nGrantor",
                                                  "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "is_biomedical_relevant": False, "reason": "no"})
    client = _client_holding("GRANT#grants_gov:1")
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: client)
    monkeypatch.setattr(ingest, "put_grants", lambda client, items, **kw: len(items))
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {})

    summary = ingest.run(rows=10, keyword="", limit=2)
    assert (summary["refreshed"], summary["kept"], summary["failed"]) == (1, 0, 0)   # "2" is not held: not added
    values = client.update_item.call_args_list[0].kwargs["ExpressionAttributeValues"]
    assert values[":due_date"] == {"S": "2099-10-19"}
    assert values[":sponsor"] == {"S": "National Science Foundation"}
    # The verdict is stored on the held row only, so SPS can keep it behind a checkbox.
    verdicts = [c.kwargs["Key"]["PK"]["S"] for c in client.update_item.call_args_list
                if c.kwargs["ExpressionAttributeValues"].get(":is_biomedical_relevant") == {"BOOL": False}]
    assert verdicts == ["GRANT#grants_gov:1"]


@pytest.mark.parametrize("research,biomedical", [(False, False), (True, True)])
def test_held_row_carries_tonights_verdict_even_when_dropped(monkeypatch, research, biomedical):
    # "Not research" is dropped before the off-domain gate, and a later yes can still fall under
    # the topic floor. Either way the held row must not keep an old verdict.
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities", lambda **kw: {"oppHits": [{"id": "1"}]})
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity",
                        lambda oid: {"id": oid, "opportunityTitle": "Study",
                                     "synopsis": {"synopsisDesc": "research", "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest.scoring, "score_grant_text", lambda **kw: {"t": {"score": 0.1, "rationale": "r"}})
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: object())
    monkeypatch.setattr(ingest, "judge_opportunity", lambda opp, bedrock: {
        "is_research": research, "is_biomedical_relevant": biomedical, "reason": "", "appeal_by_stage": {}})
    client = _client_holding("GRANT#grants_gov:1")
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: client)
    monkeypatch.setattr(ingest, "put_grants", lambda client, items, **kw: len(items))
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {})

    summary = ingest.run(rows=10, keyword="", limit=1)
    assert (summary["refreshed"], summary["kept"], summary["failed"]) == (1, 0, 0)
    stored = [v[":is_biomedical_relevant"] for c in client.update_item.call_args_list
              if ":is_biomedical_relevant" in (v := c.kwargs["ExpressionAttributeValues"])]
    assert stored == [{"BOOL": biomedical}]


def test_refresh_held_keeps_text_and_judgements_but_clears_a_dropped_deadline():
    from pipeline_grants.models import Opportunity
    from pipeline_grants.persist import refresh_held
    client = _client_holding("GRANT#grants_gov:1")
    opp = ingest.normalize_grantsgov({"data": {"id": "1", "opportunityTitle": "T", "synopsis": {}}})
    assert isinstance(opp, Opportunity)
    assert refresh_held(client, opp) is True
    kw = client.update_item.call_args.kwargs
    assert kw["ExpressionAttributeValues"][":due_date"] == {"S": ""}
    touched = set(kw["ExpressionAttributeNames"].values())
    assert not touched & {"sponsor", "synopsis", "eligibility_raw", "eligibility", "topic_vector",
                          "is_research", "is_honorific", "wcm_internal_deadline"}


_LONG = "Supports research on interventions to improve health in Native populations. " * 3


def _thin_run(monkeypatch, *, desc="<p>Not available</p>", link="http://grants.nih.gov/x.html", held="",
              programs=None, fetch=None):
    """One listing with a near-empty description. Returns (summary, scored texts, saved items, pages read)."""
    title = "Native American Health Research"
    monkeypatch.setattr(ingest.grants_gov, "search_opportunities", lambda **kw: {"oppHits": [{"id": "1"}]})
    monkeypatch.setattr(ingest.grants_gov, "fetch_opportunity", lambda oid: {
        "id": oid, "opportunityTitle": title,
        "synopsis": {"synopsisDesc": desc, "fundingDescLinkUrl": link, "responseDate": "Oct 19, 2099 12:00:00 AM EDT"}})
    monkeypatch.setattr(ingest.scoring, "load_taxonomy", lambda: {"taxonomy_version": "taxonomy_v2", "topics": []})
    monkeypatch.setattr(ingest.scoring, "build_index", lambda tax: ({}, {}))
    monkeypatch.setattr(ingest, "judge_opportunity",
                        lambda opp, bedrock: {"is_research": True, "reason": "", "appeal_by_stage": {}})
    monkeypatch.setattr(ingest, "publish_opportunities_artifact", lambda arts, **kw: {"count": len(arts)})
    scored, saved, read = [], [], []
    monkeypatch.setattr(ingest.scoring, "score_grant_text",
                        lambda **kw: (scored.append(kw["synopsis"]), {"t": {"score": 0.9, "rationale": "r"}})[1])
    monkeypatch.setattr(ingest, "put_grants", lambda client, items, **kw: (saved.extend(items), len(items))[1])

    def _fetch(url):
        read.append(url)
        if fetch:
            return fetch(url)
        return url, "page text", []
    monkeypatch.setattr(ingest, "fetch_page", _fetch)
    client, bedrock = MagicMock(), MagicMock()
    client.get_item.return_value = {"Item": {"synopsis": {"S": held}}} if held else {}
    bedrock.call_json.return_value = {
        "programs": [{"title": title, "synopsis": _LONG}] if programs is None else programs}
    monkeypatch.setattr(ingest, "get_dynamo_client", lambda region=None: client)
    monkeypatch.setattr(ingest, "BedrockClient", lambda *a, **k: bedrock)
    summary = ingest.run(rows=10, keyword="")
    refreshed = [c.kwargs["ExpressionAttributeValues"][":synopsis"]["S"] for c in client.update_item.call_args_list
                 if ":synopsis" in c.kwargs["ExpressionAttributeValues"]]
    return summary, scored, saved, read, refreshed


def test_thin_description_is_replaced_from_the_notice_it_links_to(monkeypatch):
    # grants_gov:358375 (an NIH R01) was skipped every night: its description is "Not available".
    summary, scored, saved, read, refreshed = _thin_run(monkeypatch)
    assert read == ["https://grants.nih.gov/x.html"]          # http:// link, asked for over https
    assert scored == [_LONG.strip()] == refreshed
    assert saved[0]["synopsis"]["S"] == _LONG.strip()
    assert "notice_url" not in saved[0]
    assert (summary["thin"], summary["still_thin"], summary["kept"]) == (1, 0, 1)


def test_thin_description_keeps_the_longer_one_we_hold(monkeypatch):
    # No nightly rewrite, and nothing is read again.
    summary, scored, _, read, refreshed = _thin_run(monkeypatch, held=_LONG)
    assert read == [] and scored == [_LONG] == refreshed
    assert (summary["thin"], summary["still_thin"]) == (1, 0)


def _rejected(url):
    raise FetchRejected("robots_disallowed", url)


def _crashed(url):
    raise ValueError("boom")


@pytest.mark.parametrize("kw, pages", [
    ({"fetch": _rejected}, 1), ({"fetch": _crashed}, 1), ({"programs": []}, 1),
    ({"programs": [{"title": "Fisheries Conservation", "synopsis": _LONG}]}, 1),   # the link leads to another program
    ({"programs": [{"title": "Native American Health Research", "synopsis": None}]}, 1),
    ({"link": "https://"}, 0), ({"link": None}, 0),
])
def test_thin_description_stays_and_the_reason_is_logged(monkeypatch, caplog, kw, pages):
    caplog.set_level("INFO")
    summary, scored, _, read, _ = _thin_run(monkeypatch, **kw)
    assert len(read) == pages and scored == ["Not available"]
    assert (summary["thin"], summary["still_thin"], summary["failed"]) == (1, 1, 0)
    assert "thin-synopsis grants_gov:1" in caplog.text


def test_normal_description_reads_no_page(monkeypatch):
    summary, scored, _, read, _ = _thin_run(monkeypatch, desc=_LONG)
    assert read == [] and scored == [_LONG.strip()] and summary["thin"] == 0
