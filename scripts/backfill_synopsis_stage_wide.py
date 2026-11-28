#!/usr/bin/env python3
"""Wide backfill: a synopsis and a translational stage for research articles
the daily enrichment job never covers.

The daily job only enriches papers with a full-time-faculty author. This
script runs the same synopsis call (``generate_synopsis``: one Sonnet call
returning synopsis + stage + confidence) over every other research article
from 2020 onward and writes a stage-only ``IMPACT#`` row for each.

Work set, from reciterdb: Academic Articles, ``articleYear >= 2020``, that
ReCiter marks as a research article (``researchArticleV2 = 1``: iCite's
research-article type, not a preprint) and that have a real abstract (see
``usable_abstract``: whitespace-only values and stubs such as "Not
available." are not abstracts, and a stage read from the title alone must not
be stored as ``translational_stage_source='abstract'``); minus any pmid that
already has an ``IMPACT#`` row, minus any ``INVALID#`` pmid.

The row deliberately has NO ``synopsis`` and NO ``impact_score`` attribute.
Several readers treat "the IMPACT# row has a ``synopsis``" as "this paper is
enriched" (the hot-path eligibility sweep would topic-score it; the faculty
gap scan would stop the backstop from enriching it). The text is stored as
``stage_synopsis`` instead, with ``enrichment_scope='stage_only'``.

Idempotency: each write is a PutItem conditional on the row not existing, so
it can never overwrite a row the daily job wrote, and a re-run only spends on
papers that still have no row. A paper whose call failed or returned no valid
stage gets no row and is retried by a later run.

Each result is written (table and CSV) as soon as its own call finishes, in
completion order, so one slow call does not hold back the others. A failed
chunk fetch, a run of consecutive failed writes, or Ctrl-C stops the run
cleanly: calls already in flight are collected and written, nothing new is
submitted, and the summary is still printed (exit code 1).

Usage:
    python3 scripts/backfill_synopsis_stage_wide.py --limit 20            # dry run: call the model, write nothing
    python3 scripts/backfill_synopsis_stage_wide.py --limit 20 --out x.csv
    python3 scripts/backfill_synopsis_stage_wide.py --apply --max-usd 50  # write, stop at $50 measured spend

A dry run still calls the model (that is the point: it shows the output and
the cost). Use --limit to keep it small. --max-usd stops submitting new
papers once measured spend reaches it; calls already in flight finish.
"""

from __future__ import annotations

import argparse
import collections
import csv
import logging
import statistics
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from botocore.exceptions import ClientError
from sqlalchemy import text

from pipeline_enrichment.synopsis import SYNOPSIS_MAX_CHARS, generate_synopsis
from utils.db import get_engine
from utils import stage_records
from utils.dynamodb_helpers import get_dynamo_client, get_table, scan_invalid_pmids
from utils.iso_clock import now_iso
from utils.llm_cost import cost_for
from utils.sql_queries import fetch_publications_for_enrichment

logger = logging.getLogger(__name__)

TABLE_NAME = "reciterai"
IMPACT_PK_PREFIX = "IMPACT#pmid_"
IMPACT_SK = "SCORE"
STAGE_SOURCE = "abstract"
ENRICHMENT_SCOPE = "stage_only"
# STAGE# ledger row per --apply run (#528): STAGE#stage_backfill_wide#GLOBAL.
# A failed row is what the daily drift evaluator alerts on.
LEDGER_STAGE = "stage_backfill_wide"
LEDGER_SCOPE = "GLOBAL"
FETCH_CHUNK = 500
WORKERS = 8
# Shortest text that counts as an abstract, after collapsing whitespace. Below
# this reciterdb holds a lone carriage return, "Not available.",
# "[Figure: see text].", or a one-symbol stub, never an abstract.
MIN_ABSTRACT_CHARS = 50
# Stop the run after this many failed writes in a row: the table is unreachable
# and every further model call would be paid for and thrown away.
MAX_CONSECUTIVE_WRITE_ERRORS = 5

# Same Academic Article / 2020 invariant as the daily job, widened from
# "has a full-time-faculty author" to "ReCiter research article with an abstract".
# researchArticleV2 is ReCiterDB's own flag (populateAnalysisSummaryTables_v2):
# iCite's research-article type minus preprints. A paper iCite has not reached
# yet is 0 and joins the work set on the first weekly run after iCite does (#528).
#
# The length test is a coarse pre-filter only (MySQL TRIM strips spaces, not
# carriage returns, so it cannot express "non-blank"). Raw length is never
# shorter than the collapsed length, so SQL never drops a paper that
# ``usable_abstract`` would keep; ``run`` applies the exact rule per row.
WORK_SET_SQL = f"""
SELECT a.pmid
FROM analysis_summary_article a
JOIN reporting_abstracts r ON r.pmid = a.pmid
WHERE a.publicationTypeCanonical = 'Academic Article'
  AND a.articleYear >= 2020
  AND a.researchArticleV2 = 1
  AND CHAR_LENGTH(COALESCE(r.abstractVarchar, '')) >= {MIN_ABSTRACT_CHARS}
ORDER BY a.pmid DESC
"""


def fetch_in_scope_pmids(engine) -> list[str]:
    """Every in-scope pmid from reciterdb, newest (highest pmid) first. Read only."""
    with engine.connect() as conn:
        return [str(r[0]) for r in conn.execute(text(WORK_SET_SQL))]


def scan_impact_pmids(client) -> set[str]:
    """The pmid of every IMPACT# row, whatever attributes it carries."""
    kwargs: dict[str, Any] = {
        "TableName": TABLE_NAME,
        "FilterExpression": "begins_with(PK, :p)",
        "ExpressionAttributeValues": {":p": {"S": IMPACT_PK_PREFIX}},
        "ProjectionExpression": "PK",
    }
    pmids: set[str] = set()
    while True:
        resp = client.scan(**kwargs)
        for it in resp["Items"]:
            pmids.add(it["PK"]["S"][len(IMPACT_PK_PREFIX):])
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return pmids


def select_work_set(in_scope: Iterable[str], have_row: set[str], invalid: set[str],
                    limit: Optional[int] = None) -> list[str]:
    """In-scope pmids with no IMPACT# row and no INVALID# row, pmid descending. Pure."""
    keep = sorted({str(p) for p in in_scope} - set(have_row) - set(invalid), key=int, reverse=True)
    return keep if limit is None else keep[:limit]


def usable_abstract(abstract: Any) -> bool:
    """True when the text is long enough to be an abstract. Pure.

    Whitespace is collapsed first, so a lone carriage return (which is truthy,
    and which the synopsis prompt would send as "Abstract: \\r") counts as empty.
    """
    return isinstance(abstract, str) and len(" ".join(abstract.split())) >= MIN_ABSTRACT_CHARS


def summarize(row: dict[str, Any]) -> dict[str, Any]:
    """One paper through the production synopsis call, exactly as the daily job
    calls it. Never raises: a failure comes back with synopsis None."""
    pmid = str(row["pmid"])
    out: dict[str, Any] = {"pmid": pmid, "title": row.get("articleTitle") or "", "synopsis": None,
                           "stage": None, "confidence": None, "model": "", "usd": 0.0, "error": ""}
    try:
        syn = generate_synopsis(
            pmid=pmid,
            title=out["title"],
            journal=row.get("journalTitleVerbose"),
            year=row.get("articleYear"),
            abstract=row.get("abstractVarchar"),
        )
        out.update(synopsis=syn.synopsis, stage=syn.stage, confidence=syn.stage_confidence,
                   model=syn.model, error=syn.error or "")
        if syn.input_tokens or syn.output_tokens:
            out["usd"] = float(cost_for(syn.model, syn.input_tokens, syn.output_tokens))
        if syn.synopsis and not syn.stage and not out["error"]:
            out["error"] = "no valid stage in response"
    except Exception as e:  # noqa: BLE001 - one bad paper must not stop the backfill
        out["error"] = str(e)
    return out


def build_put(*, pmid: str, synopsis: str, model: str, stage: Optional[str],
              confidence: Optional[str], enriched_at: str) -> dict[str, Any]:
    """PutItem kwargs for one stage-only row. Pure.

    Never emits 'synopsis' or 'impact_score' (see the module docstring), and is
    conditional on the row not existing so it cannot overwrite the daily job.
    Stage and confidence follow ddb_writer.build_impact_item's omit rule.
    """
    item = {
        "PK": {"S": f"{IMPACT_PK_PREFIX}{pmid}"},
        "SK": {"S": IMPACT_SK},
        "pmid": {"S": str(pmid)},
        "stage_synopsis": {"S": synopsis},
        "stage_synopsis_model": {"S": model},
        "translational_stage_source": {"S": STAGE_SOURCE},
        "enrichment_scope": {"S": ENRICHMENT_SCOPE},
        "enriched_at": {"S": enriched_at},
    }
    if stage:
        item["translational_stage"] = {"S": stage}
        if confidence:
            item["translational_stage_confidence"] = {"S": confidence}
    return {"TableName": TABLE_NAME, "Item": item, "ConditionExpression": "attribute_not_exists(PK)"}


def run(pmids: list[str], fetch_rows: Callable[[list[str]], list[dict]], *, max_usd: float,
        client=None, apply: bool = False, workers: int = WORKERS,
        summarize_fn: Callable[[dict], dict] = summarize,
        on_result: Optional[Callable[[dict], None]] = None) -> dict[str, Any]:
    """Process the work set newest first; write each row as its call finishes.

    Results are handled in completion order, not submission order, so a slow
    call never holds back the write or the CSV row of a finished one.

    Stops submitting once measured spend reaches ``max_usd`` (calls already in
    flight finish, so spend can pass the cap by up to ``workers - 1`` papers).
    Without ``apply`` nothing is written.

    Never raises for a failed fetch, a failed write or Ctrl-C: it stops
    submitting, collects the calls already in flight, and returns the summary
    with ``aborted`` set to the reason.
    """
    s: dict[str, Any] = {"results": [], "usd": 0.0, "written": 0, "already": 0, "write_errors": 0,
                         "not_found": 0, "no_abstract": 0, "not_submitted": 0, "budget_hit": False,
                         "aborted": ""}
    lock = threading.Lock()
    stop = threading.Event()
    pending: set[Future] = set()
    consecutive_write_errors = 0

    def work(row):
        with lock:
            if stop.is_set():
                return None
            if s["usd"] >= max_usd:
                s["budget_hit"] = True
                return None
        r = summarize_fn(row)
        with lock:
            s["usd"] += r["usd"]
        return r

    def handle(r):
        nonlocal consecutive_write_errors
        s["results"].append(r)
        if on_result:
            on_result(r)
        if not (apply and r["synopsis"] and r["stage"]):
            return
        try:
            client.put_item(**build_put(
                pmid=r["pmid"], synopsis=r["synopsis"], model=r["model"], stage=r["stage"],
                confidence=r["confidence"], enriched_at=now_iso()))
            s["written"] += 1
            consecutive_write_errors = 0
            return
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                s["already"] += 1  # the daily job (or another run) wrote it since the scan
                consecutive_write_errors = 0
                return
            err: Exception = e
        except Exception as e:  # noqa: BLE001 - connection/timeout errors are BotoCoreError, not ClientError
            err = e
        s["write_errors"] += 1
        consecutive_write_errors += 1
        logger.error("put failed for pmid=%s: %s", r["pmid"], err)
        if consecutive_write_errors >= MAX_CONSECUTIVE_WRITE_ERRORS and not s["aborted"]:
            s["aborted"] = f"{consecutive_write_errors} consecutive write errors, last: {err}"
            stop.set()

    def collect():
        for f in as_completed(list(pending)):
            pending.discard(f)
            r = f.result()
            if r is not None:
                handle(r)

    with ThreadPoolExecutor(workers) as ex:
        try:
            for i in range(0, len(pmids), FETCH_CHUNK):
                if stop.is_set():
                    break
                if s["usd"] >= max_usd:
                    s["budget_hit"] = True
                    break
                chunk = pmids[i:i + FETCH_CHUNK]
                rows = sorted(fetch_rows(chunk), key=lambda r: int(r["pmid"]), reverse=True)
                s["not_found"] += len(chunk) - len(rows)
                usable = [r for r in rows if usable_abstract(r.get("abstractVarchar"))]
                s["no_abstract"] += len(rows) - len(usable)
                pending.update(ex.submit(work, r) for r in usable)
                collect()
        except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001 - report what was done, then stop
            s["aborted"] = s["aborted"] or (
                "interrupted" if isinstance(e, KeyboardInterrupt) else f"{type(e).__name__}: {e}")
            logger.error("run stopped: %s", s["aborted"])
            # Nothing new starts; calls already in flight are paid for, so keep them.
            stop.set()
            for f in list(pending):
                if f.cancel():
                    pending.discard(f)
            try:
                collect()
            except Exception as e2:  # noqa: BLE001
                logger.error("could not collect in-flight results: %s", e2)
    s["not_submitted"] = len(pmids) - len(s["results"]) - s["not_found"] - s["no_abstract"]
    return s


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true",
                        help="Write the rows. Without this flag nothing is written.")
    parser.add_argument("--limit", type=int, default=None,
                        help="Only the first N papers of the work set (by pmid descending, newest first).")
    parser.add_argument("--out", default=None, help="Write every result to this CSV.")
    parser.add_argument("--max-usd", type=float, default=25.0,
                        help="Stop submitting new papers once measured spend reaches this (default 25).")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    started_at, t0 = now_iso(), time.monotonic()
    try:
        rc, s = _backfill(args)
    except Exception as e:
        if args.apply:
            _write_ledger(started_at, t0, None, f"{type(e).__name__}: {e}")
        raise
    if args.apply:
        _write_ledger(started_at, t0, s, s["aborted"] or (
            f"{s['write_errors']} write errors" if s["write_errors"] else ""))
    return rc


def _write_ledger(started_at: str, t0: float, s: Optional[dict[str, Any]], error: str) -> None:
    """One STAGE# row for an --apply run: complete, or failed with the reason.
    Never raises: the IMPACT# rows are already written either way."""
    common = dict(
        stage=LEDGER_STAGE, scope=LEDGER_SCOPE,
        input_hash=stage_records.compute_input_hash(LEDGER_STAGE, {"started_at": started_at}),
        started_at=started_at, duration_ms=int((time.monotonic() - t0) * 1000),
        cost_observed_usd=Decimal(str(round(s["usd"], 4))) if s else Decimal("0"),
    )
    try:
        if error:
            stage_records.write_failed(get_table(), error_code="stage_backfill_failed",
                                       error_message=error[:1000], **common)
        else:
            stage_records.write_complete(get_table(), records_written=s["written"], **common)
    except Exception as e:  # noqa: BLE001
        logger.error("could not write the STAGE# ledger row: %s", e)


def _backfill(args) -> tuple[int, dict[str, Any]]:
    engine = get_engine()
    client = get_dynamo_client()
    in_scope = fetch_in_scope_pmids(engine)
    have_row = scan_impact_pmids(client)
    invalid = set(scan_invalid_pmids(client, TABLE_NAME))
    remaining = select_work_set(in_scope, have_row, invalid)
    pmids = remaining if args.limit is None else remaining[:args.limit]
    scope = set(in_scope)
    print(f"in scope: {len(scope)}; already have an IMPACT# row: {len(scope & have_row)}; "
          f"invalid: {len((scope - have_row) & invalid)}; remaining: {len(remaining)}; "
          f"this run: {len(pmids)}; max spend: ${args.max_usd:.2f}; mode: {'APPLY' if args.apply else 'dry run'}")

    out_file = open(args.out, "w", newline="") if args.out else None
    writer = csv.writer(out_file) if out_file else None
    if writer:
        writer.writerow(["pmid", "title", "synopsis", "stage", "confidence", "model", "usd", "error"])

    def on_result(r):
        if writer:
            writer.writerow([r["pmid"], r["title"], r["synopsis"] or "", r["stage"] or "",
                             r["confidence"] or "", r["model"], f"{r['usd']:.6f}", r["error"]])
            out_file.flush()

    try:
        s = run(pmids, lambda chunk: fetch_publications_for_enrichment(engine, chunk),
                max_usd=args.max_usd, client=client, apply=args.apply, on_result=on_result)
    finally:
        if out_file:
            out_file.close()

    results = s["results"]
    usable = [r for r in results if r["synopsis"] and r["stage"]]
    lengths = [len(r["synopsis"]) for r in results if r["synopsis"]]
    print(f"processed: {len(results)}/{len(pmids)}; usable (synopsis and stage): {len(usable)}; "
          f"no synopsis: {sum(not r['synopsis'] for r in results)}; "
          f"synopsis but no stage: {sum(bool(r['synopsis']) and not r['stage'] for r in results)}; "
          f"not in reciterdb fetch: {s['not_found']}; no usable abstract (skipped, no call): {s['no_abstract']}")
    if s["aborted"]:
        print(f"ABORTED ({s['aborted']}): {s['not_submitted']} papers of this run not processed; "
              f"rows already written stay written and a re-run skips them")
    elif s["budget_hit"]:
        print(f"STOPPED at --max-usd ${args.max_usd:.2f}: {s['not_submitted']} papers of this run not submitted")
    print("stages: " + ", ".join(f"{k}={v}" for k, v in sorted(collections.Counter(r['stage'] for r in usable).items())))
    print("confidence: " + ", ".join(f"{k}={v}" for k, v in collections.Counter(r['confidence'] for r in usable).most_common()))
    print("models: " + ", ".join(f"{k or 'none'}={v}" for k, v in collections.Counter(r['model'] for r in results).most_common()))
    if lengths:
        print(f"synopsis length: min={min(lengths)}, median={statistics.median(lengths):g}, max={max(lengths)}; "
              f"over {SYNOPSIS_MAX_CHARS}: {sum(n > SYNOPSIS_MAX_CHARS for n in lengths)}")
    print(f"cost: ${s['usd']:.2f} (${s['usd'] / max(len(results), 1):.5f} per paper)")
    if args.apply:
        print(f"written: {s['written']}; already present: {s['already']}; write errors: {s['write_errors']}")
    else:
        print("dry run: nothing written")
    return (1 if s["write_errors"] or s["aborted"] else 0), s


if __name__ == "__main__":
    sys.exit(main())
