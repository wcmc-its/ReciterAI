#!/usr/bin/env python3
"""T0 substage: label staged T0/T1 papers and grants as in vivo or not, and
as testing a therapy or not.

Reads papers and grants already staged T0 or T1 that carry no current label,
asks Sonnet two yes/no questions about each from its title and abstract
(``SUBSTAGE_SYSTEM``), and with ``--apply`` stores the answers on the item's
own row. Without ``--apply`` nothing is written (dry run; ``--out`` keeps a CSV).

- ``in_vivo``: does the work include experiments in living animals?
- ``therapeutic_intervention``: does it test a treatment?

Both labels are INTERNAL ONLY downstream: Scholars hides live-animal work from
external viewers, and these say the same thing per paper. Do not copy them
into a public artifact.

What a labelled row carries (``stage.SUBSTAGE_ATTRS``): ``in_vivo`` and
``therapeutic_intervention`` (booleans), ``substage_confidence`` (only when the
model gave a valid one) and ``substage_prompt_version``. They describe the
text, not the stage, so they stay valid if the stage is later re-read. Null
means not labelled, never "basic".

The prompt lives here, not in ``pipeline_enrichment/prompts.py``, so neither
``PROMPT_VERSION`` nor the stage prompt moves and nothing is re-scored.

Work set (rows whose ``substage_prompt_version`` is current are skipped, so a
re-run only pays for new or unlabelled items):

- ``--kind paper``: IMPACT# rows with ``translational_stage`` T0 or T1; title
  and abstract from reciterdb. Papers without a usable abstract are skipped.
- ``--kind grant``: AREAINPUT grants in ``full`` mode with a usable abstract
  whose AREASIGNAL row is staged T0 or T1.

Bedrock Sonnet only, no fallback to another vendor. An item Bedrock
content-filters gets no label: nothing is stored, it is counted, and the next
run asks again.

``--limit N`` takes a random sample of N (``--seed``). ``--max-usd`` stops
submitting once measured spend reaches it. Each batch is written before the
next starts, so Ctrl-C keeps what is done. An ``--apply`` run writes a
``STAGE#t0_substage_<kind>#GLOBAL`` ledger row; a failed one is what
reciterai-drift-daily alerts on.

Usage:
    python3 scripts/t0_substage.py --kind paper --limit 200 --out papers.csv
    python3 scripts/t0_substage.py --kind grant --apply --max-usd 2
    python3 scripts/t0_substage.py --kind paper --apply --max-usd 100   # backfill

The CSV carries titles and model labels only. Keep it out of the repo.
"""

from __future__ import annotations

import argparse
import collections
import csv
import html
import logging
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline_area_signals.drain import get_signal, list_inputs
from pipeline_area_signals.signals import SIGNAL_SK, signal_pk
from pipeline_area_signals.stage import usable_abstract, wants_stage
from pipeline_enrichment.llm_call import (CONTENT_FILTER_STOP_REASONS,
                                          get_default_bedrock_client, parse_json_lenient)
from utils import stage_records
from utils.bedrock_client import SONNET_MODEL, BedrockEmptyContentError
from utils.db import get_engine
from utils.dynamodb_helpers import get_dynamo_client, get_table
from utils.iso_clock import now_iso
from utils.llm_cost import cost_for
from utils.sql_queries import fetch_publications_for_enrichment

logger = logging.getLogger(__name__)

TABLE_NAME = "reciterai"
IMPACT_PK_PREFIX = "IMPACT#pmid_"
IMPACT_SK = "SCORE"
# Bump when SUBSTAGE_SYSTEM changes: every staged row is then asked again.
SUBSTAGE_PROMPT_VERSION = "2026-12-14"
FILTERED = "content_filtered"
# Stop after this many failed writes in a row: the table is unreachable and
# every further model call would be paid for and thrown away.
MAX_CONSECUTIVE_WRITE_ERRORS = 5
STAGES = ("T0", "T1")
CONFIDENCES = ("high", "medium", "low")
FETCH_CHUNK = 500
WORKERS = 8
BATCH = WORKERS * 4

SUBSTAGE_SYSTEM = """You read the title and abstract of a biomedical paper or grant and answer two questions about the work it describes.

in_vivo: does the work include experiments in living non-human animals?
- true: any experiment carried out in a living animal of any species (mice, rats, non-human primates, pigs, zebrafish, flies, worms and so on). This includes disease models, knockout or transgenic animals studied alive, xenografts grown in animals, pharmacokinetics or dosing in animals, and behavioural testing.
- false: work only in cells, cell lines, organoids or tissue (including cells or tissue taken from animals and studied outside the body), molecules, structures, computation on existing data, or samples from or studies of people.
- If the work has several parts or aims, answer true when at least one of them is in living animals.

therapeutic_intervention: does the work test something as a treatment?
- true: it tests a drug, biologic, vaccine, gene or cell therapy, device or combination for its effect on a disease or disease model, in cells, in animals or in people.
- false: it studies mechanism, disease biology, genetics, biomarkers or diagnostics without testing a treatment. Deleting or altering a gene to learn what it does is not a treatment.

Judge only what the text says. Respond with only a JSON object:
{"in_vivo": true|false, "therapeutic_intervention": true|false, "confidence": "high|medium|low"}
"""

CSV_FIELDS = ("kind", "id", "year", "stage", "stage_confidence", "in_vivo",
              "therapeutic_intervention", "confidence", "model", "usd", "error", "title")


def build_user_content(*, title: str, abstract: str) -> str:
    return f"Title: {html.unescape(title or '')}\nAbstract: {html.unescape(abstract or '')}"


def parse_substage(obj: Any) -> Optional[tuple[bool, bool, Optional[str]]]:
    """(in_vivo, therapeutic_intervention, confidence), or None when either
    answer is not a real boolean. A string "true" is rejected, never guessed at."""
    if not isinstance(obj, dict):
        return None
    in_vivo, therapy = obj.get("in_vivo"), obj.get("therapeutic_intervention")
    if not isinstance(in_vivo, bool) or not isinstance(therapy, bool):
        return None
    conf = obj.get("confidence")
    return in_vivo, therapy, conf if conf in CONFIDENCES else None


def sample(items: list, limit: Optional[int], seed: int) -> list:
    """All of ``items``, or a seeded random ``limit`` of them. Pure."""
    if limit is None or limit >= len(items):
        return list(items)
    return random.Random(seed).sample(items, limit)


def classify(item: dict[str, Any]) -> dict[str, Any]:
    """One model call. Never raises: a failure comes back with empty answers."""
    out = {k: item.get(k, "") for k in ("kind", "id", "year", "stage", "stage_confidence", "title")}
    out.update(in_vivo="", therapeutic_intervention="", confidence="", model="", usd=0.0, error="")
    try:
        res = get_default_bedrock_client().call_with_usage(
            model=SONNET_MODEL, system=SUBSTAGE_SYSTEM, max_tokens=200,
            messages=[{"role": "user", "content": build_user_content(
                title=item["title"], abstract=item["abstract"])}],
        )
        out["model"] = SONNET_MODEL
        out["usd"] = float(cost_for(SONNET_MODEL, res.input_tokens, res.output_tokens))
        parsed = parse_substage(parse_json_lenient(res.text))
        if parsed is None:
            out["error"] = "no valid answer in response"
        else:
            out["in_vivo"], out["therapeutic_intervention"], conf = parsed
            out["confidence"] = conf or ""
    except BedrockEmptyContentError as e:
        # No other vendor: a filtered item simply gets no label.
        out["error"] = FILTERED if e.stop_reason in CONTENT_FILTER_STOP_REASONS else str(e)
    except Exception as e:  # noqa: BLE001 - one bad item must not stop the run
        out["error"] = str(e)
    return out


def scan_staged_pmids(client) -> dict[str, tuple[str, str]]:
    """{pmid: (stage, stage_confidence)} for every IMPACT# row staged T0 or T1
    that has no current substage label."""
    kwargs: dict[str, Any] = {
        "TableName": TABLE_NAME,
        "FilterExpression": ("begins_with(PK, :p) AND translational_stage IN (:a, :b) AND "
                             "(attribute_not_exists(substage_prompt_version) OR "
                             "substage_prompt_version <> :v)"),
        "ExpressionAttributeValues": {":p": {"S": IMPACT_PK_PREFIX},
                                      ":a": {"S": STAGES[0]}, ":b": {"S": STAGES[1]},
                                      ":v": {"S": SUBSTAGE_PROMPT_VERSION}},
        "ProjectionExpression": "PK, translational_stage, translational_stage_confidence",
    }
    out: dict[str, tuple[str, str]] = {}
    while True:
        resp = client.scan(**kwargs)
        for it in resp["Items"]:
            out[it["PK"]["S"][len(IMPACT_PK_PREFIX):]] = (
                it["translational_stage"]["S"],
                it.get("translational_stage_confidence", {}).get("S", ""))
        if "LastEvaluatedKey" not in resp:
            return out
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def load_papers(limit: Optional[int], seed: int) -> list[dict[str, Any]]:
    staged = scan_staged_pmids(get_dynamo_client())
    pmids = sample(sorted(staged, key=lambda p: int(p) if p.isdigit() else 0), limit, seed)
    engine = get_engine()
    items = []
    for i in range(0, len(pmids), FETCH_CHUNK):
        for r in fetch_publications_for_enrichment(engine, pmids[i:i + FETCH_CHUNK]):
            if not usable_abstract(r.get("abstractVarchar")):
                continue
            pmid = str(r["pmid"])
            items.append({"kind": "paper", "id": pmid, "year": r.get("articleYear") or "",
                          "stage": staged[pmid][0], "stage_confidence": staged[pmid][1],
                          "title": r.get("articleTitle") or "", "abstract": r["abstractVarchar"]})
    print(f"papers staged T0/T1 without a current label: {len(staged)}; drawn: {len(pmids)}; with a usable abstract: {len(items)}")
    return items


def load_grants(limit: Optional[int], seed: int) -> list[dict[str, Any]]:
    table = get_table()
    eligible = sorted((i for i in list_inputs(table) if wants_stage(i)),
                      key=lambda i: str(i.get("text_key")))
    items = []
    for inp in eligible:
        sig = get_signal(table, "grant", str(inp["text_key"])) or {}
        if (sig.get("translational_stage") in STAGES
                and sig.get("substage_prompt_version") != SUBSTAGE_PROMPT_VERSION):
            items.append({"kind": "grant", "id": str(inp["text_key"]),
                          "year": inp.get("start_year") or "",
                          "stage": sig["translational_stage"],
                          "stage_confidence": sig.get("translational_stage_confidence") or "",
                          "title": inp.get("title") or "", "abstract": inp["text"]})
    drawn = sample(items, limit, seed)
    print(f"grants with an abstract: {len(eligible)}; staged T0/T1 without a current label: {len(items)}; drawn: {len(drawn)}")
    return drawn


def build_update(r: dict[str, Any]) -> dict[str, Any]:
    """Table.update_item kwargs that put one answered result on its own row.
    Pure. Never creates a row: the condition fails when it is gone."""
    key = ({"PK": f"{IMPACT_PK_PREFIX}{r['id']}", "SK": IMPACT_SK} if r["kind"] == "paper"
           else {"PK": signal_pk("grant", r["id"]), "SK": SIGNAL_SK})
    expression = "SET in_vivo = :i, therapeutic_intervention = :t, substage_prompt_version = :v"
    values = {":i": r["in_vivo"], ":t": r["therapeutic_intervention"], ":v": SUBSTAGE_PROMPT_VERSION}
    if r["confidence"]:
        expression += ", substage_confidence = :c"
        values[":c"] = r["confidence"]
    else:
        expression += " REMOVE substage_confidence"
    return {"Key": key, "UpdateExpression": expression, "ExpressionAttributeValues": values,
            "ConditionExpression": "attribute_exists(PK)"}


def run(items: list[dict[str, Any]], writer, max_usd: Optional[float],
        classify_fn=classify, table=None) -> dict[str, Any]:
    """Classify in batches; each batch's rows are written (CSV, and the table
    when ``table`` is given) before the next starts. Stops submitting once
    measured spend reaches ``max_usd``. Never raises for a failed write: a run
    of them sets ``aborted`` and stops."""
    s: dict[str, Any] = {"results": [], "written": 0, "gone": 0, "write_errors": 0, "aborted": ""}
    consecutive = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        for i in range(0, len(items), BATCH):
            if s["aborted"]:
                break
            if max_usd is not None and sum(r["usd"] for r in s["results"]) >= max_usd:
                print(f"stopped at --max-usd {max_usd}: {len(s['results'])}/{len(items)} done")
                break
            batch = list(ex.map(classify_fn, items[i:i + BATCH]))
            s["results"].extend(batch)
            for r in batch:
                if writer:
                    writer.writerow({k: r[k] for k in CSV_FIELDS})
                if table is None or r["error"]:
                    continue
                try:
                    table.update_item(**build_update(r))
                    s["written"] += 1
                    consecutive = 0
                except Exception as e:  # noqa: BLE001 - BotoCoreError is not ClientError
                    if getattr(e, "response", {}).get("Error", {}).get("Code") == \
                            "ConditionalCheckFailedException":
                        s["gone"] += 1  # the row was deleted since the scan
                        consecutive = 0
                        continue
                    s["write_errors"] += 1
                    consecutive += 1
                    logger.error("update failed for %s %s: %s", r["kind"], r["id"], e)
                    if consecutive >= MAX_CONSECUTIVE_WRITE_ERRORS:
                        s["aborted"] = f"{consecutive} consecutive write errors, last: {e}"
                        break
    return s


def summarize(results: Iterable[dict[str, Any]]) -> str:
    results = list(results)
    ok = [r for r in results if not r["error"]]
    usd = sum(r["usd"] for r in results)
    filtered = sum(r["error"] == FILTERED for r in results)
    lines = [f"answered: {len(ok)}/{len(results)}; content-filtered (no label): {filtered}; "
             f"other errors: {len(results) - len(ok) - filtered}"]
    for stage in STAGES:
        rows = [r for r in ok if r["stage"] == stage]
        if rows:
            lines.append(f"{stage}: {len(rows)}; in vivo {sum(r['in_vivo'] for r in rows)}; "
                         f"tests a therapy {sum(r['therapeutic_intervention'] for r in rows)}; "
                         f"both {sum(r['in_vivo'] and r['therapeutic_intervention'] for r in rows)}")
    lines.append("models: " + ", ".join(
        f"{k or 'none'}={v}" for k, v in collections.Counter(r["model"] for r in results).most_common()))
    lines.append(f"cost: ${usd:.2f} (${usd / max(len(results), 1):.5f} per item)")
    return "\n".join(lines)


def failure(s: dict[str, Any]) -> str:
    """Why an --apply run counts as failed, or "". Pure. Content-filtered items
    are expected and never fail a run; a run where calls errored and nothing
    was labelled does (Bedrock is down or the key is bad)."""
    if s["aborted"]:
        return s["aborted"]
    if s["write_errors"]:
        return f"{s['write_errors']} write errors"
    errors = sum(bool(r["error"]) and r["error"] != FILTERED for r in s["results"])
    if errors and not s["written"]:
        return f"{errors} model calls failed and nothing was labelled"
    return ""


def _write_ledger(kind: str, started_at: str, t0: float, s: Optional[dict[str, Any]],
                  error: str) -> None:
    """One STAGE# row for an --apply run. Never raises."""
    stage = f"t0_substage_{kind}"
    common = dict(
        stage=stage, scope="GLOBAL",
        input_hash=stage_records.compute_input_hash(stage, {"started_at": started_at}),
        started_at=started_at, duration_ms=int((time.monotonic() - t0) * 1000),
        cost_observed_usd=Decimal(str(round(sum(r["usd"] for r in s["results"]), 4))) if s
        else Decimal("0"),
    )
    try:
        if error:
            stage_records.write_failed(get_table(), error_code="t0_substage_failed",
                                       error_message=error[:1000], **common)
        else:
            stage_records.write_complete(
                get_table(), records_written=s["written"],
                content_filter_count=sum(r["error"] == FILTERED for r in s["results"]), **common)
    except Exception as e:  # noqa: BLE001
        logger.error("could not write the STAGE# ledger row: %s", e)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kind", choices=("paper", "grant"), required=True)
    parser.add_argument("--apply", action="store_true",
                        help="Write the labels. Without this flag nothing is written.")
    parser.add_argument("--out", default=None, help="CSV of every label. Keep it out of the repo.")
    parser.add_argument("--limit", type=int, default=None, help="Random sample of N items.")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-usd", type=float, default=5.0,
                        help="Stop submitting once measured spend reaches this (default 5).")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    started_at, t0 = now_iso(), time.monotonic()

    out_file = open(args.out, "w", newline="") if args.out else None
    writer = csv.DictWriter(out_file, fieldnames=CSV_FIELDS) if out_file else None
    if writer:
        writer.writeheader()
    s = None
    try:
        items = (load_papers if args.kind == "paper" else load_grants)(args.limit, args.seed)
        s = run(items, writer, args.max_usd, table=get_table() if args.apply else None)
    except KeyboardInterrupt:
        print("interrupted; labels already written stay written and a re-run skips them")
        return 1
    except Exception as e:
        if args.apply:
            _write_ledger(args.kind, started_at, t0, None, f"{type(e).__name__}: {e}")
        raise
    finally:
        if out_file:
            out_file.close()
    print(summarize(s["results"]))
    if not args.apply:
        print("dry run: nothing written to DynamoDB")
        return 0
    print(f"written: {s['written']}; row gone: {s['gone']}; write errors: {s['write_errors']}")
    error = failure(s)
    if error:
        print(f"FAILED: {error}")
    _write_ledger(args.kind, started_at, t0, s, error)
    return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main())
