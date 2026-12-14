#!/usr/bin/env python3
"""Dry run: split T0 work into basic and in vivo, and mark therapy-testing work.

Validation step for a proposed T0 substage. Reads papers and grants already
staged T0 or T1, asks the model two yes/no questions about each from its title
and abstract, and writes the answers to a CSV. It never writes to DynamoDB:
there is no --apply. The write path is built only if the labels hold up
against a hand-labelled sample.

The two questions (``SUBSTAGE_SYSTEM``):

- ``in_vivo``: does the work include experiments in living animals?
- ``therapeutic_intervention``: does it test a treatment?

The prompt lives here, not in ``pipeline_enrichment/prompts.py``, so neither
``PROMPT_VERSION`` nor the stage prompt moves and nothing is re-scored.

Work set:

- ``--kind paper``: IMPACT# rows with ``translational_stage`` T0 or T1; title
  and abstract from reciterdb (2020 onward, Academic Articles, the daily job's
  rule). Papers without a usable abstract are skipped.
- ``--kind grant``: AREAINPUT grants in ``full`` mode with a usable abstract
  whose AREASIGNAL row is staged T0 or T1.

``--limit N`` takes a random sample of N (``--seed``, default 0, so a re-run
draws the same sample). ``--max-usd`` stops submitting once measured spend
reaches it. Rows are written as each batch finishes, so Ctrl-C keeps what is
done.

Sonnet content-filters some animal-model abstracts and the call falls back to
OpenAI (``pipeline_enrichment/llm_call.py``). The ``model`` column records
which model answered; read the in vivo labels by model before trusting them.

Usage:
    python3 scripts/t0_substage_dryrun.py --kind paper --limit 200 --out papers.csv
    python3 scripts/t0_substage_dryrun.py --kind grant --limit 100 --out grants.csv
    python3 scripts/t0_substage_dryrun.py --kind paper --max-usd 30 --out all-papers.csv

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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pipeline_area_signals.drain import get_signal, list_inputs
from pipeline_area_signals.stage import usable_abstract, wants_stage
from pipeline_enrichment.llm_call import call_with_fallback, parse_json_lenient
from utils.db import get_engine
from utils.dynamodb_helpers import get_dynamo_client, get_table
from utils.llm_cost import cost_for
from utils.sql_queries import fetch_publications_for_enrichment

logger = logging.getLogger(__name__)

TABLE_NAME = "reciterai"
IMPACT_PK_PREFIX = "IMPACT#pmid_"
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
        res = call_with_fallback(
            system_prompt=SUBSTAGE_SYSTEM,
            user_prompt=build_user_content(title=item["title"], abstract=item["abstract"]),
            max_tokens=200,
        )
        out["model"] = res.model
        out["usd"] = float(cost_for(res.model, res.input_tokens, res.output_tokens))
        parsed = parse_substage(parse_json_lenient(res.text))
        if parsed is None:
            out["error"] = "no valid answer in response"
        else:
            out["in_vivo"], out["therapeutic_intervention"], conf = parsed
            out["confidence"] = conf or ""
    except Exception as e:  # noqa: BLE001 - one bad item must not stop the run
        out["error"] = str(e)
    return out


def scan_staged_pmids(client) -> dict[str, tuple[str, str]]:
    """{pmid: (stage, stage_confidence)} for every IMPACT# row staged T0 or T1."""
    kwargs: dict[str, Any] = {
        "TableName": TABLE_NAME,
        "FilterExpression": "begins_with(PK, :p) AND translational_stage IN (:a, :b)",
        "ExpressionAttributeValues": {":p": {"S": IMPACT_PK_PREFIX},
                                      ":a": {"S": STAGES[0]}, ":b": {"S": STAGES[1]}},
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
    print(f"papers staged T0/T1: {len(staged)}; drawn: {len(pmids)}; with a usable abstract: {len(items)}")
    return items


def load_grants(limit: Optional[int], seed: int) -> list[dict[str, Any]]:
    table = get_table()
    eligible = sorted((i for i in list_inputs(table) if wants_stage(i)),
                      key=lambda i: str(i.get("text_key")))
    items = []
    for inp in eligible:
        sig = get_signal(table, "grant", str(inp["text_key"])) or {}
        if sig.get("translational_stage") in STAGES:
            items.append({"kind": "grant", "id": str(inp["text_key"]),
                          "year": inp.get("start_year") or "",
                          "stage": sig["translational_stage"],
                          "stage_confidence": sig.get("translational_stage_confidence") or "",
                          "title": inp.get("title") or "", "abstract": inp["text"]})
    drawn = sample(items, limit, seed)
    print(f"grants with an abstract: {len(eligible)}; staged T0/T1: {len(items)}; drawn: {len(drawn)}")
    return drawn


def run(items: list[dict[str, Any]], writer, max_usd: Optional[float],
        classify_fn=classify) -> list[dict[str, Any]]:
    """Classify in batches, writing each batch's rows before starting the next.
    Stops submitting once measured spend reaches ``max_usd``."""
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(WORKERS) as ex:
        for i in range(0, len(items), BATCH):
            if max_usd is not None and sum(r["usd"] for r in results) >= max_usd:
                print(f"stopped at --max-usd {max_usd}: {len(results)}/{len(items)} done")
                break
            batch = list(ex.map(classify_fn, items[i:i + BATCH]))
            for r in batch:
                writer.writerow({k: r[k] for k in CSV_FIELDS})
            results.extend(batch)
    return results


def summarize(results: Iterable[dict[str, Any]]) -> str:
    results = list(results)
    ok = [r for r in results if not r["error"]]
    usd = sum(r["usd"] for r in results)
    lines = [f"answered: {len(ok)}/{len(results)}"]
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


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kind", choices=("paper", "grant"), required=True)
    parser.add_argument("--out", required=True, help="CSV of every label. Keep it out of the repo.")
    parser.add_argument("--limit", type=int, default=None, help="Random sample of N items.")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--max-usd", type=float, default=None,
                        help="Stop submitting once measured spend reaches this.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    items = (load_papers if args.kind == "paper" else load_grants)(args.limit, args.seed)
    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        try:
            results = run(items, writer, args.max_usd)
        except KeyboardInterrupt:
            print("interrupted; rows written so far are in the CSV")
            return 1
    print(summarize(results))
    print("dry run: nothing written to DynamoDB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
