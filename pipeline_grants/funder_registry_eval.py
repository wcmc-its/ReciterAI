"""Score the funder registry's reader against a saved pilot (pages + answer key).

The pilot folder is private and stays outside this repo. It holds:
  pages.json        {funder: [{url, text}]}  pages saved by the pilot crawl
  pages-right.json  {funder: [{url, text}]}  the right program pages for funders whose crawl missed them
  answer-key.json   [{funder, status, programs: [{first_deadline}]}]
  adjudications.json (optional) {"aliases": {key name: pages name},
                                 "funders": {key name: {"status": [accepted], "deadlines": [iso]}}}
                    for the pilot's own settled calls (key "unknown" settled on saved pages, etc.)

Measures, as in the pilot: funders whose status is right; and of the deadlines we would
publish as grants, how many are not in the answer key.

    python -m pipeline_grants.funder_registry_eval --pilot DIR [--right-pages] [--live-confirm]
    python -m pipeline_grants.funder_registry_eval --pilot DIR --registry FILE --live-confirm
    python -m pipeline_grants.funder_registry_eval --pilot DIR --score-file DIR/reader-b.json
"""
import argparse
import collections
import json
import pathlib
from concurrent.futures import ThreadPoolExecutor

from pipeline_grants import funder_registry as R


def load(pilot: pathlib.Path, name: str, default=None):
    path = pilot / name
    return json.loads(path.read_text()) if path.exists() else default


def score(results: dict, key: list, adj: dict) -> dict:
    """results: {funder: {status, programs:[{status, first_deadline, confirmed?}]}}."""
    aliases, settled = adj.get("aliases", {}), adj.get("funders", {})
    right, published, wrong, rows = 0, 0, [], []
    for k in key:
        name = aliases.get(k["funder"], k["funder"])
        res = results.get(name) or {}
        ok_status = set(settled.get(k["funder"], {}).get("status") or [k["status"]])
        dates = {p.get("first_deadline") for p in k.get("programs", [])} | set(
            settled.get(k["funder"], {}).get("deadlines") or [])
        hit = res.get("status") in ok_status
        right += hit
        for p in res.get("programs", []):
            if p.get("status") == "open_deadline" and p.get("confirmed", True):
                published += 1
                if p.get("first_deadline") not in dates:
                    wrong.append((k["funder"], p.get("first_deadline"), p.get("title", "")[:60]))
        rows.append((hit, k["funder"], res.get("status"), sorted(ok_status)))
    return {"statuses_right": right, "funders": len(key), "deadlines_published": published,
            "deadlines_wrong": len(wrong), "wrong": wrong, "rows": rows}


def report(s: dict) -> None:
    for hit, funder, got, want in s["rows"]:
        print(f"{'OK' if hit else 'XX'}  {funder[:48]:48} got {got!s:16} key {'/'.join(want)}")
    print(f"\nstatuses right: {s['statuses_right']} of {s['funders']}")
    print(f"deadlines wrong: {s['deadlines_wrong']} of {s['deadlines_published']} published")
    for w in s["wrong"]:
        print("  wrong:", w)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--pilot", required=True, help="private pilot folder")
    p.add_argument("--score-file", help="score a saved reader output ({results: {funder: read}}) instead of running")
    p.add_argument("--right-pages", action="store_true", help="add pages-right.json, as a curated registry would")
    p.add_argument("--registry", help="read this registry's pages live instead of the saved ones (tests page finding)")
    p.add_argument("--live-confirm", action="store_true",
                   help="fetch listing pages' links and programs' own pages live (robots.txt obeyed)")
    p.add_argument("--today", default="2026-12-17", help="the pilot's date")
    p.add_argument("--out", help="write the run's results here (JSON)")
    a = p.parse_args(argv)
    pilot = pathlib.Path(a.pilot).expanduser()
    key, adj = load(pilot, "answer-key.json"), load(pilot, "adjudications.json", {})

    if a.score_file:
        raw = json.loads(pathlib.Path(a.score_file).read_text())["results"]
        results = {f: {"status": r.get("funder_status"), "programs": r.get("programs", [])} for f, r in raw.items()}
        report(score(results, key, adj))
        return 0

    if a.registry:
        with ThreadPoolExecutor(6) as ex:
            found = R.load_registry(a.registry)
            live = ex.map(lambda r: list(filter(None, map(R.Fetcher(), r["pages"]))), found)
            pages = {r["funder"]: ps for r, ps in zip(found, live) if ps}
    else:
        pages = load(pilot, "pages.json")
    if a.right_pages:
        for f, extra in load(pilot, "pages-right.json", {}).items():
            pages[f] = pages.get(f, []) + [x for x in extra if x["url"] not in {y["url"] for y in pages.get(f, [])}]
    pages = {f: [x for x in ps if len(x["text"]) >= 500] for f, ps in pages.items()}

    from utils import bedrock_client
    from utils.bedrock_client import BedrockClient
    from utils.llm_cost import cost_for
    usage = collections.Counter()

    class Acc:
        def record(self, model, input_tokens, output_tokens):
            usage.update(calls=1, input=input_tokens, output=output_tokens)

    bedrock_client.set_cost_accumulator(Acc())
    br = BedrockClient(read_timeout=180)

    def one(funder):
        fetch = R.Fetcher() if a.live_confirm else (lambda url: None)
        ps = pages[funder]
        if a.live_confirm:  # saved text stays as the pilot read it; only the links are live
            ps = [{**x, "links": (fetch(x["url"]) or {}).get("links", [])} for x in ps]
        try:
            return funder, R.assess_funder(funder, ps, bedrock=br, fetch=fetch, today=a.today)
        except Exception as exc:  # noqa: BLE001 - scored as a miss
            return funder, {"status": "failed", "programs": [], "drops": [f"read failed: {exc}"]}

    with ThreadPoolExecutor(6) as ex:
        results = dict(ex.map(one, pages))
    bedrock_client.set_cost_accumulator(None)
    s = score(results, key, adj)
    report(s)
    for f, r in results.items():
        for d in r["drops"]:
            print("  drop", f[:30], "|", d[:140])
    print("usage", dict(usage), "cost $%.2f" % cost_for(R.SONNET_MODEL, usage["input"], usage["output"]))
    if a.out:
        pathlib.Path(a.out).write_text(json.dumps(results, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
