"""Grants.gov ingest orchestrator: fetch -> normalize -> denoise -> score -> persist.

Run: python -m pipeline_grants.ingest --rows 200 --keyword ""
"""
import argparse
import logging
from datetime import date, timedelta
from itertools import islice

from pipeline_grants import grants_gov, scoring
from pipeline_grants.dedupe import is_dead, load_corpus_key_index, scan_grants
from pipeline_grants.denoise import judge_opportunity, regex_gate
from pipeline_grants.exclusions import load_excluded_ids
from pipeline_grants.ingest_submissions import apply_wcm_update, page_program
from pipeline_grants.match_compile import compile_match as _compile_match, load_vocab_or_disable
from pipeline_grants.nih_dates import next_due_date
from pipeline_grants.normalize import normalize_grantsgov
from pipeline_grants.persist import (build_grant_item, held_text, publish_opportunities_artifact, put_grants,
                                     refresh_held)
from pipeline_grants.safe_fetch import fetch_page
from utils.bedrock_client import BedrockClient
from utils.dynamodb_helpers import TABLE_NAME, get_dynamo_client
from utils.event_records import load_thresholds
from utils.iso_clock import now_iso

log = logging.getLogger("pipeline_grants.ingest")

# Off-domain force-fit guard: `persist.build_grant_item` picks primary_topic_id = argmax, so an
# off-domain grant always lands on SOME biomedical topic. Drop it when even its best topic cannot
# clear the same relevance bar the scorer screens topics on (config/thresholds.json score_floor) —
# i.e. nothing really fit. Pairs with the is_biomedical_relevant judge gate. See #293.
_PRIMARY_TOPIC_FLOOR = load_thresholds()["score_floor"]

# A notice that is off the open list and has no record is withdrawn, but one empty reply is not
# proof. ``ingested_at`` is renewed every night the notice is listed, so it says when we last saw it.
_WITHDRAWN_AFTER_DAYS = 7


# A description shorter than this ("Not available", "This is a reissue of ...") says too little to
# match a grant to topics. On 2026-12-28, 5 of 1,007 live federal grants and 31 of 727 dropped were under it.
_THIN_SYNOPSIS_CHARS = 150


def fuller_synopsis(client, opp, bedrock) -> str:
    """A longer description for a listing that has almost none, or "" (the reason is logged).

    The one we already hold wins, so a grant's text and topics don't shift with every nightly
    rewrite and one failed read can't undo a good one. Otherwise the full notice it links to.
    ponytail: a held description is never read again; clear ``synopsis`` on the row to redo it.
    """
    held = held_text(client, opp.opportunity_id, "synopsis")
    if len(held) >= _THIN_SYNOPSIS_CHARS:
        return held
    if not opp.notice_url:
        log.info("thin-synopsis %s: %r, no link to a notice", opp.opportunity_id, opp.synopsis)
        return ""
    try:
        page = page_program(opp.notice_url, opp.title, bedrock, fetch=lambda url: fetch_page(url)[1])
        text = (page.get("synopsis") or "").strip()
    except Exception as exc:  # noqa: BLE001 - the listing's own text is still there to use
        log.warning("thin-synopsis %s: %s failed: %s", opp.opportunity_id, opp.notice_url, exc)
        return ""
    if len(text) <= len(opp.synopsis):
        log.warning("thin-synopsis %s: %r, nothing better at %s", opp.opportunity_id, opp.synopsis, opp.notice_url)
        return ""
    log.info("notice-read %s: description from %s", opp.opportunity_id, opp.notice_url)
    return text


def set_nih_deadline(client, opp, detail: dict) -> bool:
    """Swap an NIH listing's closing day for its next real deadline. False when it can't be read.

    Then the date we hold stays, unless it is the closing day itself: no date beats a wrong one.
    """
    closes = opp.due_date
    due = next_due_date(detail, opp.notice_url, closes, now_iso()[:10])
    if due is None:
        held = held_text(client, opp.opportunity_id, "due_date")
        opp.due_date = held if held != closes else ""
        return False
    opp.due_date = due
    if due:
        opp.due_date_kind = {"due_date_kind": {"M": {"date": {"S": due}, "kind": {"S": "application"}}}}
    return True


def close_ended(client, listed_ids: set) -> int:
    """Close held grants.gov rows that Grants.gov marks closed or archived, or has withdrawn.

    A row missing from the open list is only a candidate; its own record decides. One that
    is still open or fails to load is left alone and asked again next run. So is one with no
    record, until it has been gone for ``_WITHDRAWN_AFTER_DAYS``: left open for good, a
    withdrawn notice blocks the one that replaced it (same title, new number).
    """
    today = now_iso()[:10]
    gone_since = (date.fromisoformat(today) - timedelta(days=_WITHDRAWN_AFTER_DAYS)).isoformat()
    closed = 0
    for rec in scan_grants(client):
        oid = rec["opportunity_id"]
        source_id = oid.partition(":")[2]
        if rec["source"] != "grants_gov" or source_id in listed_ids or is_dead(rec, today):
            continue
        try:
            state = grants_gov.fetch_opportunity(source_id).get("ost")
            withdrawn = state is None and rec["ingested_at"][:10] < gone_since
            if state not in ("CLOSED", "ARCHIVED") and not withdrawn:
                log.info("not-listed %s: left as %s, Grants.gov says %s", oid, rec["status"], state)
                continue
            client.update_item(
                TableName=TABLE_NAME,
                Key={"PK": {"S": f"GRANT#{oid}"}, "SK": {"S": "META"}},
                UpdateExpression="SET #s = :closed",
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":closed": {"S": "closed"}},
            )
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the ingest
            log.warning("close-check failed %s: %s", oid, exc)
            continue
        closed += 1
        log.info("closed %s: Grants.gov says %s", oid, state or "nothing, withdrawn")
    return closed


def run(rows: int, keyword: str, *, flush_every: int = 25, compile_match: bool = False,
        limit: int | None = None) -> dict:
    run_started_at = now_iso()
    taxonomy = scoring.load_taxonomy()
    taxonomy_version = taxonomy.get("taxonomy_version", "taxonomy_v2")
    int_to_id, id_to_int = scoring.build_index(taxonomy)
    # Short read timeout: the default 900s lets one hung Bedrock socket read stall this
    # serial loop for up to ~45min (3 retry attempts). 90s is ~18x a normal call; a truly
    # hung item times out fast and is skipped by the per-item guard below.
    bedrock = BedrockClient(read_timeout=90)
    dynamo = get_dynamo_client()
    # Off by default: compiling the matcher DSL+query is 2 extra Sonnet calls/grant for data
    # nothing reads until the SPS consumer ships. An empty/failed vocab load leaves vocab=[],
    # which disables compilation for the run (no abort, no wasted Bedrock call).
    vocab = load_vocab_or_disable(log) if compile_match else []

    # Paginate to hitCount (was one page of `rows`) and include forecasted NOFOs. `rows` is
    # now the page size; `limit` caps total opportunities fetched (None = all) so a run's
    # per-item Bedrock cost stays boundable now that a full sweep is ~2-3k opportunities.
    hits = list(islice(grants_gov.search_all_opportunities(keyword=keyword, rows=rows), limit))
    # Full sweeps only: in a keyword or --limit run nearly every held row is "not listed".
    closed = close_ended(dynamo, {str(h["id"]) for h in hits}) if not keyword and limit is None else 0
    # Cross-source duplicate guard: normalized-key index over the persisted corpus so
    # an opportunity already held by an equal-or-higher-priority source is skipped
    # before any Bedrock spend (see pipeline_grants/dedupe.py). Loaded after close_ended,
    # so a notice closed tonight does not block its renewal.
    corpus_index = load_corpus_key_index(dynamo)
    excluded = load_excluded_ids()
    pending, artifact = [], []
    kept = failed = persisted = no_synopsis = refreshed = thin = still_thin = nih_unread = 0
    for hit in hits:
        # Isolate each opportunity: one transient Bedrock/network failure skips that
        # item, it does not abort the whole run (a 1000-row run hits the occasional
        # non-JSON Bedrock reply, which otherwise raised and lost every prior item).
        try:
            detail = grants_gov.fetch_opportunity(hit["id"])
            opp = normalize_grantsgov({"data": detail})
            if opp.opportunity_id in excluded:
                log.info("excluded %s (held out of matching)", opp.opportunity_id)
                continue
            # Both before refresh_held, which writes the deadline and the description.
            if opp.status == "posted" and (detail.get("owningAgencyCode") or "").startswith("HHS-NIH"):
                nih_unread += not set_nih_deadline(dynamo, opp, detail)
            if len(opp.synopsis) < _THIN_SYNOPSIS_CHARS:
                thin += 1
                opp.synopsis = fuller_synopsis(dynamo, opp, bedrock) or opp.synopsis
                still_thin += len(opp.synopsis) < _THIN_SYNOPSIS_CHARS
            # Before any check below: they decide whether to ADD a grant. One we already hold
            # must follow its source even when tonight's verdict is no, or it goes stale.
            held = refresh_held(dynamo, opp)
            refreshed += held
            duplicate_of = corpus_index.blocking_id(
                opportunity_id=opp.opportunity_id, source=opp.source,
                title=opp.title, sponsor=opp.sponsor)
            if duplicate_of:
                log.info("cross-dup %s: key already held by %s", opp.opportunity_id, duplicate_of)
                continue
            ok, reason = regex_gate(opp)
            if not ok:
                log.info("regex-drop %s: %s", opp.opportunity_id, reason)
                continue
            # An empty body cannot be screened: the model answers "I don't see the publication
            # content" and json.loads dies at char 0, so three Bedrock calls buy a failure
            # indistinguishable from a network blip. Counted, not silent — a rise here means a
            # source changed shape again, the way forecasts did in #269.
            # ponytail: strictly empty, no char floor. A thin body with no better text still gets screened
            # and the existing topic-score floor drops it if it says nothing.
            if not opp.synopsis.strip():
                no_synopsis += 1
                log.info("no-synopsis-drop %s: empty body", opp.opportunity_id)
                continue
            verdict = judge_opportunity(opp, bedrock)
            # A held grant stays whatever the verdict, but carries tonight's: SPS keeps an
            # off-topic one behind "Include outside medicine". Before the drops below, so a
            # "not research" is marked too and a later yes clears the mark.
            if held:
                apply_wcm_update(dynamo, opp.opportunity_id, {
                    "is_biomedical_relevant": {"BOOL": verdict.get("is_biomedical_relevant", True)}})
            if not verdict["is_research"]:
                log.info("llm-drop %s: %s", opp.opportunity_id, verdict["reason"])
                continue
            if not verdict.get("is_biomedical_relevant", True):
                log.info("offdomain-drop %s: %s", opp.opportunity_id, verdict["reason"])
                continue
            dense = scoring.score_grant_text(
                title=opp.title, synopsis=opp.synopsis, opportunity_id=opp.opportunity_id,
                bedrock=bedrock, taxonomy=taxonomy, int_to_id=int_to_id, id_to_int=id_to_int,
            )
            top_score = max((d.get("score", 0.0) for d in dense.values()), default=0.0)
            if top_score < _PRIMARY_TOPIC_FLOOR:
                log.info("floor-drop %s: top topic score %.3f < %.2f",
                         opp.opportunity_id, top_score, _PRIMARY_TOPIC_FLOOR)
                continue
            m_dsl, m_query = _compile_match(opp.title, opp.synopsis, vocab, bedrock=bedrock) if vocab else (None, None)
            item = build_grant_item(opp, dense, taxonomy_version=taxonomy_version, judge=verdict,
                                    match_dsl=m_dsl, match_query=m_query)
        except Exception as exc:  # noqa: BLE001 - skip-and-continue is the point
            failed += 1
            log.warning("skip %s: %s", hit.get("id"), exc)
            continue
        kept += 1
        pending.append(item)
        corpus_index.add(opportunity_id=opp.opportunity_id, source=opp.source,
                         title=opp.title, sponsor=opp.sponsor)
        artifact.append({
            "opportunity_id": opp.opportunity_id, "title": opp.title, "sponsor": opp.sponsor,
            "due_date": opp.due_date, "primary_topic_id": item["primary_topic_id"]["S"],
        })
        # ponytail: flush in batches so a late crash on a long run keeps the items already
        # scored (DDB is the source of truth). Drop to a single end-of-loop put_grants if
        # batch churn ever matters.
        if len(pending) >= flush_every:
            persisted += put_grants(dynamo, pending)
            pending = []

    persisted += put_grants(dynamo, pending)
    manifest = publish_opportunities_artifact(artifact, run_started_at=run_started_at)
    summary = {"fetched": len(hits), "kept": kept, "failed": failed, "persisted": persisted,
               "no_synopsis": no_synopsis, "thin": thin, "still_thin": still_thin, "nih_unread": nih_unread,
               "closed": closed, "refreshed": refreshed, "artifact_version": manifest.get("version")}
    log.info("ingest summary: %s", summary)
    return summary


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    p = argparse.ArgumentParser(description="Grants.gov opportunity ingest")
    p.add_argument("--rows", type=int, default=200, help="page size (the ingest paginates to hitCount)")
    p.add_argument("--limit", type=int, default=None,
                   help="cap total opportunities fetched (default: all; use for bounded/cost-limited runs)")
    p.add_argument("--keyword", default="")
    p.add_argument("--compile-match", action="store_true",
                   help="compile + cache the grant->researcher matcher DSL+query on each GRANT# "
                        "(2 extra Sonnet calls/grant; off by default until the SPS consumer ships)")
    args = p.parse_args(argv)
    run(args.rows, args.keyword, compile_match=args.compile_match, limit=args.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
