"""Funder emails as a re-read signal.

The funding mailbox (SES) drops every email into S3 under ``funding/``. Most of it has
nothing to do with funders. For each email not seen before:

1. Read the headers only (a ranged GET, no body). Keep the email when SES says DMARC
   passed and the From domain is a watched funder's domain. DMARC pass means the From
   domain is the authenticated one, so no DKIM check is needed on top, and mail sent
   through Mailchimp and the like still matches on the funder's own From domain.
2. Re-read that funder's pages with ``funder_registry.run``: at most once per funder per
   ``MIN_DAYS`` and at most ``MAX_PER_DAY`` funders per run; the rest wait for the weekly
   run. A funder marked ``blocked`` in the registry is recorded but not read (our reader
   can't read its site); the log names it, for the hand pass.

State lives in the ``reciterai`` table under PK ``FUNDER_MAIL``: one row per funder that
has emailed (first and last email, count, last re-read and the grants it found) and a
``#cursor`` row holding the newest S3 LastModified looked at. The S3 keys are SES message ids, not ordered.

Dry run is the default: nothing is read again and nothing is written.

    python -m pipeline_grants.funder_mail [--registry PATH|s3://...] [--mail-bucket NAME] [--apply]

Defaults: the registry at ``REGISTRY_URI`` and the SPS inbound-mail bucket of this account.
"""
import argparse
import json
import logging
import re
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from email.parser import BytesHeaderParser
from email.utils import parseaddr

import boto3

from pipeline_grants import funder_registry
from utils.dynamodb_helpers import TABLE_NAME, get_dynamo_client

log = logging.getLogger("pipeline_grants.funder_mail")

MAIL_PREFIX = "funding/"
STATE_PK = "FUNDER_MAIL"
CURSOR_SK = "#cursor"
HEADER_BYTES = 65_536   # headers come first; a ranged GET never pulls the body
MIN_DAYS = 7
MAX_PER_DAY = 20
FIRST_RUN_DAYS = 7      # with no cursor yet, look back this far
MAX_SHARED = 3          # more funders than this on one mail domain = a portal
REGISTRY_URI = funder_registry.REGISTRY_URI


# ---------------------------------------------------------------------------
# Pure parts
# ---------------------------------------------------------------------------

def sender(raw_headers: bytes):
    """(From domain, DMARC passed at SES). Only SES's own Authentication-Results counts."""
    h = BytesHeaderParser().parsebytes(raw_headers)
    addr = parseaddr(str(h.get("From", "")))[1]
    domain = addr.rpartition("@")[2].strip().lower().rstrip(">") if "@" in addr else ""
    dmarc = any(re.match(r"\s*amazonses\.com\s*;", str(v), re.I) and re.search(r"\bdmarc=pass\b", str(v), re.I)
                for v in h.get_all("Authentication-Results") or [])
    return domain or None, dmarc


def _host(url: str) -> str:
    host = urllib.parse.urlsplit(url if "//" in url else "https://" + url).hostname or ""
    return host[4:] if host.startswith("www.") else host


def domain_index(registry: list) -> dict:
    """Mail domain -> funder entries. A funder's domains are its ``site`` (else its pages'
    hosts) plus any ``mail_domains``. A few funders on one domain (a society and its
    foundation) are all re-read; a domain shared by more than ``MAX_SHARED`` is a grants
    portal and is dropped, since it can't say which funder wrote."""
    owners = {}
    for entry in registry:
        hosts = {_host(entry["site"])} if entry.get("site") else {_host(u) for u in entry["pages"]}
        hosts |= {d.lower() for d in entry.get("mail_domains", [])}
        for d in hosts - {""}:
            owners.setdefault(d, []).append(entry)
    return {d: es for d, es in owners.items() if len(es) <= MAX_SHARED}


def match(domain: str, index: dict) -> list:
    """The funders whose domain is ``domain`` or a parent of it (mail.x.org -> x.org)."""
    parts = domain.split(".")
    for i in range(len(parts) - 1):
        hit = index.get(".".join(parts[i:]))
        if hit:
            return hit
    return []


def pick(state: dict, emailed: set, registry: dict, today: str) -> list:
    """Funders to re-read now: emailed this run, not blocked, not re-read in MIN_DAYS;
    most recent email first, at most MAX_PER_DAY."""
    cutoff = (date.fromisoformat(today) - timedelta(days=MIN_DAYS)).isoformat()
    due = [f for f in emailed if not registry[f].get("blocked") and state[f].get("last_reread", "") <= cutoff]
    due.sort(key=lambda f: state[f]["last_email"], reverse=True)
    return due[:MAX_PER_DAY]


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

load_registry = funder_registry.load_registry


def load_state(client, table_name: str = TABLE_NAME) -> dict:
    out = {}
    for page in client.get_paginator("query").paginate(
            TableName=table_name, KeyConditionExpression="PK = :pk",
            ExpressionAttributeValues={":pk": {"S": STATE_PK}}):
        for item in page.get("Items", []):
            out[item["SK"]["S"]] = {k: (v.get("S") if "S" in v else int(v["N"]))
                                    for k, v in item.items() if k not in ("PK", "SK")}
    return out


def save_state(client, rows: dict, table_name: str = TABLE_NAME) -> None:
    for sk, row in rows.items():
        item = {"PK": {"S": STATE_PK}, "SK": {"S": sk}}
        item.update({k: ({"N": str(v)} if isinstance(v, int) else {"S": v}) for k, v in row.items()})
        client.put_item(TableName=table_name, Item=item)


def new_emails(s3, bucket: str, since: str):
    """(key, LastModified iso) of each email newer than ``since``, oldest first."""
    found = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=MAIL_PREFIX):
        for obj in page.get("Contents", []):
            at = obj["LastModified"].astimezone(timezone.utc).isoformat()
            if at > since:
                found.append((obj["Key"], at))
    return sorted(found, key=lambda x: x[1])


def run(registry: list, *, mail_bucket: str, apply: bool = False, s3=None, client=None,
        reread=funder_registry.run, today: str = None, now: datetime = None) -> dict:
    today = today or date.today().isoformat()
    now = now or datetime.now(timezone.utc)
    s3 = s3 or boto3.client("s3")
    client = client or get_dynamo_client()
    state = load_state(client)
    since = state.get(CURSOR_SK, {}).get("at") or (now - timedelta(days=FIRST_RUN_DAYS)).isoformat()
    index = domain_index(registry)
    by_name = {e["funder"]: e for e in registry}

    summary = {"emails": 0, "no_dmarc": 0, "matched": 0, "unmatched": {}, "blocked_emailed": [], "reread": [],
               "dry_run": not apply}
    emailed, changed = set(), {}
    newest = since
    for key, at in new_emails(s3, mail_bucket, since):
        newest = max(newest, at)
        summary["emails"] += 1
        raw = s3.get_object(Bucket=mail_bucket, Key=key, Range=f"bytes=0-{HEADER_BYTES - 1}")["Body"].read()
        domain, dmarc = sender(raw)
        if not dmarc:
            summary["no_dmarc"] += 1
            continue
        entries = match(domain or "", index)
        summary["matched"] += bool(entries)
        if not entries and domain:  # a funder's own mail domain shows up here first: add it to mail_domains
            summary["unmatched"][domain] = summary["unmatched"].get(domain, 0) + 1
        for entry in entries:
            f = entry["funder"]
            row = changed[f] = state.setdefault(f, {})
            row.setdefault("first_email", at[:10])
            row["last_email"] = at[:10]
            row["emails"] = row.get("emails", 0) + 1
            emailed.add(f)
            if entry.get("blocked") and f not in summary["blocked_emailed"]:
                summary["blocked_emailed"].append(f)

    chosen = pick(state, emailed, by_name, today)
    summary["reread"] = chosen
    for f in summary["blocked_emailed"]:
        log.info("BLOCKED funder emailed (hand pass): %s", f)
    if summary["unmatched"]:
        log.info("DMARC-pass senders matching no funder: %s", summary["unmatched"])
    found = {}
    if chosen:
        log.info("re-reading %d funder(s): %s", len(chosen), chosen)
        result = reread([by_name[f] for f in chosen], apply=apply, client=client, today=today)
        # ponytail: counts new + replace before the judge, so a judge drop still counts; split if that matters
        found = {r["funder"]: sum(a in ("new", "replace") for a in r.get("actions", []))
                 for r in result.pop("results", None) or []}
        summary["registry"] = result
    if apply:
        for f in chosen:
            changed[f]["last_reread"] = today
            changed[f]["last_reread_grants"] = found.get(f, 0)  # 0 also when unchanged or unreadable
        changed[CURSOR_SK] = {"at": newest}
        save_state(client, changed)
    return summary


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    p = argparse.ArgumentParser(description="Re-read funders that just emailed the funding mailbox")
    p.add_argument("--registry", default=REGISTRY_URI, help="registry JSON, local path or s3://bucket/key")
    p.add_argument("--mail-bucket", help="bucket SES writes funding/ mail to (default: sps-inbound-mail-<account>)")
    p.add_argument("--apply", action="store_true", help="re-read with writes and save state (default: dry run)")
    args = p.parse_args(argv)
    bucket = args.mail_bucket or "sps-inbound-mail-" + boto3.client("sts").get_caller_identity()["Account"]
    summary = run(load_registry(args.registry), mail_bucket=bucket, apply=args.apply)
    log.info("funder mail summary: %s", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
