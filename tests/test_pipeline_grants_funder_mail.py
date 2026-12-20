"""Funder mail step: made-up emails and funders only (no real mail or funder data here)."""
from datetime import datetime, timezone

from pipeline_grants import funder_mail as M

PASS = "amazonses.com; spf=pass smtp.mailfrom=bounce.example; dkim=pass header.i=@x; dmarc=pass header.from=x"
FAIL = "amazonses.com; spf=pass; dkim=none; dmarc=fail header.from=x"


def email(frm, auth=PASS):
    return (f"Return-Path: <b@bounce.example>\r\nAuthentication-Results: {auth}\r\nFrom: {frm}\r\n"
            f"Subject: News\r\n\r\nBody that must not matter dmarc=pass\r\n").encode()


REGISTRY = [
    {"funder": "Alpha Fund", "site": "https://www.alpha-fund.example.org", "pages": ["https://alpha-fund.example.org/g"]},
    {"funder": "Beta Society", "pages": ["https://beta.example.net/awards"], "blocked": "robots"},
    {"funder": "Gamma Trust", "pages": ["https://portal.example.com/gamma"]},
    {"funder": "Delta Trust", "pages": ["https://portal.example.com/delta"], "mail_domains": ["delta-news.example"]},
    {"funder": "Eps Trust", "pages": ["https://portal.example.com/eps"]},
    {"funder": "Zeta Trust", "pages": ["https://portal.example.com/zeta"]},
    {"funder": "Eta Society", "site": "eta.example.org", "pages": []},
    {"funder": "Eta Society Foundation", "site": "https://www.eta.example.org", "pages": []},
]


def test_sender_reads_from_domain_and_ses_dmarc_only():
    assert M.sender(email('"Alpha" <News@Mail.Alpha-Fund.example.org>')) == ("mail.alpha-fund.example.org", True)
    assert M.sender(email("a@alpha-fund.example.org", FAIL))[1] is False
    # A DMARC pass claimed by someone other than SES does not count.
    assert M.sender(email("a@x.org", "evil.example; dmarc=pass"))[1] is False


def test_match_on_domain_or_parent_and_drops_portals():
    idx = M.domain_index(REGISTRY)
    names = lambda d: sorted(e["funder"] for e in M.match(d, idx))  # noqa: E731
    assert names("mail.alpha-fund.example.org") == ["Alpha Fund"]
    assert names("beta.example.net") == ["Beta Society"]
    assert names("portal.example.com") == []                    # four funders share it: a portal
    assert names("delta-news.example") == ["Delta Trust"]
    assert names("news.eta.example.org") == ["Eta Society", "Eta Society Foundation"]
    assert names("example.org") == []                           # a parent never matches its child


def test_pick_caps_per_funder_and_per_day():
    reg = {f"F{i}": {} for i in range(30)}
    state = {f: {"last_email": f"2026-12-{i % 28 + 1:02d}"} for i, f in enumerate(reg)}
    state["F0"]["last_reread"] = "2026-12-15"   # read 3 days ago: waits
    state["F1"]["last_reread"] = "2026-12-01"   # read 17 days ago: due
    reg["F2"]["blocked"] = "robots"
    chosen = M.pick(state, set(reg), reg, "2026-12-18")
    assert len(chosen) == M.MAX_PER_DAY and "F0" not in chosen and "F2" not in chosen


class FakeS3:
    def __init__(self, mail):
        self.mail, self.ranges = mail, []   # key -> (raw, LastModified)

    def get_paginator(self, name):
        mail = self.mail

        class P:
            def paginate(self, **kw):
                yield {"Contents": [{"Key": k, "LastModified": at} for k, (_, at) in mail.items()]}
        return P()

    def get_object(self, Bucket, Key, Range=None):
        self.ranges.append(Range)

        class B:
            def read(_):
                return self.mail[Key][0]
        return {"Body": B()}


class FakeDynamo:
    def __init__(self, items=()):
        self.items, self.puts = list(items), []

    def get_paginator(self, name):
        items = self.items

        class P:
            def paginate(self, **kw):
                yield {"Items": items}
        return P()

    def put_item(self, TableName, Item):
        self.puts.append(Item)


def at(day):
    return datetime(2026, 12, day, 12, tzinfo=timezone.utc)


MAIL = {
    "k1": (email("n@alpha-fund.example.org"), at(17)),
    "k2": (email("n@alpha-fund.example.org"), at(18)),       # same funder twice: one re-read
    "k3": (email("n@beta.example.net"), at(18)),              # blocked: recorded, not read
    "k4": (email("n@alpha-fund.example.org", FAIL), at(18)),  # DMARC fails: ignored
    "k5": (email("list@ofa-announce.example.edu"), at(18)),   # unrelated list mail
    "k0": (email("n@alpha-fund.example.org"), at(1)),         # before the cursor: never read
}


def test_run_rereads_matched_funders_and_saves_state():
    calls = []

    def reread(entries, **kw):
        calls.append(([e["funder"] for e in entries], kw["apply"]))
        return {"read": len(entries), "results": [{"funder": "Alpha Fund", "actions": ["new", "same", "replace"]}]}

    s3 = FakeS3(MAIL)
    client = FakeDynamo([{"PK": {"S": "FUNDER_MAIL"}, "SK": {"S": "#cursor"}, "at": {"S": at(10).isoformat()}}])
    s = M.run(M.funder_registry.parse_registry(REGISTRY), mail_bucket="b", apply=True, s3=s3,
              client=client, reread=reread, today="2026-12-18")
    assert (s["emails"], s["no_dmarc"], s["matched"]) == (5, 1, 3)
    assert calls == [(["Alpha Fund"], True)] and s["blocked_emailed"] == ["Beta Society"]
    assert all(r.startswith("bytes=0-") for r in s3.ranges)
    saved = {i["SK"]["S"]: i for i in client.puts}
    assert saved["Alpha Fund"]["emails"] == {"N": "2"} and saved["Alpha Fund"]["last_reread"] == {"S": "2026-12-18"}
    assert saved["Alpha Fund"]["last_reread_grants"] == {"N": "2"}
    assert s["unmatched"] == {"ofa-announce.example.edu": 1}
    assert "last_reread" not in saved["Beta Society"]
    assert saved["#cursor"]["at"]["S"] == at(18).isoformat()


def test_dry_run_writes_nothing():
    calls = []
    client = FakeDynamo()
    s = M.run(M.funder_registry.parse_registry(REGISTRY), mail_bucket="b", s3=FakeS3(MAIL), client=client,
              reread=lambda e, **kw: calls.append(kw["apply"]) or {}, today="2026-12-18", now=at(18))
    assert s["dry_run"] and calls == [False] and client.puts == []
