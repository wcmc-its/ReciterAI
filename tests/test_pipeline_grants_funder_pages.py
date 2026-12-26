import json
"""Funder page finder: synthetic sites only (no real funder data in this repo)."""
from pipeline_grants import funder_pages as P

PAD = " Lorem ipsum about the foundation and its mission." * 12
B = "https://www.fund.example.org"


def site(pages):
    """{path: [(path, label)]} -> fetch(url), recording what was read."""
    read = []

    def fetch(url):
        read.append(url)
        path = url.removeprefix(B) or "/"
        if path not in pages:
            return None
        return {"url": url, "text": path + PAD,
                "links": [(u if u.startswith("http") else B + u, t) for u, t in pages[path]]}
    fetch.read = read
    return fetch


class Picker:
    """Picks every listed link whose line contains one of ``want``."""

    def __init__(self, *want, reply=None):
        self.want, self.reply, self.seen = want, reply, ""

    def call_json(self, model, messages, system=None, **kw):
        self.seen = messages[0]["content"]
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply is not None:
            return self.reply
        lines = [x for x in self.seen.splitlines() if x[:1].isdigit()]
        return {"pages": [int(x.split(".")[0]) for x in lines if any(w in x for w in self.want)]}


MENU = [("/grants", "Grants"), ("/about", "About us"), ("/news/grants-awarded", "Grants awarded"),
        ("/stories/grant", "A grant story")]
SITE = {"/": MENU, "/grants": MENU + [("/aspire", "ASPIRE"), ("/closed-award?utm_source=x", "Closed Award")],
        "/aspire": MENU, "/closed-award": MENU}


def test_link_score_keeps_career_pages_and_drops_news_and_explainers():
    assert P.link_score(B + "/Career-Advancement/Awards-and-Training-Programs", "") > 0
    assert P.link_score(B + "/programs/scholars", "Programs") > 0
    for path in ("/news/funding", "/2026/10/announcing-grantees", "/what-is-a-grant", "/our-stories/award", "/rfa.pdf"):
        assert P.link_score(B + path, "") is None, path


def test_program_named_only_on_a_hub_page_is_a_candidate_but_menu_links_are_not():
    links, fetched = P.collect(B + "/", [], site(SITE))
    urls = [u for _, u, _ in links]
    assert B + "/aspire" in urls            # no grant word, but the grants page links to it
    assert B + "/closed-award" in urls      # tracking parameter removed
    assert B + "/about" not in urls
    assert fetched <= P.MAX_FETCHES


def test_one_request_for_proposal_counts_like_many():
    assert P.link_score(B + "/request_for_proposal/new-idea", "") >= P.SITEMAP_SCORE


def test_sitemap_reads_the_index_and_leaves_posts_for_last():
    maps = {"/sitemap.xml": ("index", ["/post-sitemap.xml", "/page-sitemap.xml"]),
            "/page-sitemap.xml": ("pages", ["/research-grants/deep"]), "/post-sitemap.xml": ("pages", ["/a-post"])}
    read = []

    def fetch(url):
        path = url.removeprefix(B)
        read.append(path)
        return {"text": maps[path][0], "links": [B + u for u in maps[path][1]]} if path in maps else None
    found = P.sitemap_urls(B + "/", fetch, lambda s: [B + "/sitemap.xml", B + "/missing.xml"])
    assert found == [B + "/research-grants/deep", B + "/a-post"]
    assert read[-1] == "/post-sitemap.xml"


def test_a_page_only_the_sitemap_names_can_be_picked():
    pages = {**SITE, "/research-grants/deep": []}
    found = [B + "/research-grants/deep", B + "/news/research-grants", B + "/about-us", "https://other.example.com/research-grants"]
    ai = Picker("deep", "news", "other", "about-us")
    r = P.find_pages({"funder": "F", "site": B + "/"}, bedrock=ai, fetch=site(pages), sitemap=lambda s: found)
    assert r["pages"] == [B + "/research-grants/deep"]


def test_a_pick_that_leads_to_a_login_or_error_page_is_not_kept():
    pages = site(SITE)

    def fetch(url):
        page = pages(url)
        return {**page, "url": B + "/my-account/login/"} if url.endswith("/aspire") else page
    r = P.find_pages({"funder": "F", "site": B + "/"}, bedrock=Picker("aspire", "closed-award"), fetch=fetch)
    assert r["pages"] == [B + "/closed-award"]


def test_find_pages_keeps_only_picks_that_load():
    fetch = site({k: v for k, v in SITE.items() if k != "/closed-award"})
    r = P.find_pages({"funder": "F", "site": "http://www.fund.example.org/"}, bedrock=Picker("ASPIRE", "Closed"), fetch=fetch)
    assert r["pages"] == [B + "/aspire"] and "1 of 2" in r["note"]


def test_numbers_outside_the_list_are_ignored():
    r = P.find_pages({"funder": "F", "site": B + "/"}, fetch=site(SITE),
                     bedrock=Picker(reply={"pages": [0, -1, 999, True, "1"]}))
    assert r["pages"] == []


def test_failures_leave_the_funder_empty_with_a_reason():
    assert P.find_pages({"funder": "F", "site": None}, bedrock=Picker(), fetch=site({}))["note"] == "no site"
    assert "not read" in P.find_pages({"funder": "F", "site": B}, bedrock=Picker(), fetch=site({}))["note"]
    r = P.find_pages({"funder": "F", "site": B + "/"}, bedrock=Picker(reply=ValueError("bad json")), fetch=site(SITE))
    assert r["pages"] == [] and "AI call failed" in r["note"]


def test_collect_stops_at_the_fetch_limit_and_stays_on_the_site():
    many = {"/": [(f"/grants/{i}", "Grant") for i in range(40)] + [("https://other.example.com/grants", "Grants")]}
    many.update({f"/grants/{i}": [] for i in range(40)})
    fetch = site(many)
    links, _ = P.collect(B + "/", [], fetch)
    assert len(fetch.read) == P.MAX_FETCHES
    assert not any("other" in u for _, u, _ in links)


def test_refresh_adds_to_the_old_pages_and_skips_blocked(tmp_path, monkeypatch):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps([
        {"funder": "Found", "site": "https://a.example.org", "pages": ["https://a.example.org/old"], "mail_domains": ["a.example.org"]},
        {"funder": "Lost", "site": "https://b.example.org", "pages": ["https://b.example.org/old"]},
        {"funder": "Walled", "site": "https://c.example.org", "pages": ["https://c.example.org/old"], "blocked": True},
    ]))
    new = {"Found": ["https://a.example.org/new"], "Lost": [], "Walled": ["https://c.example.org/new"]}
    monkeypatch.setattr(P, "BedrockClient", lambda **kw: None)
    monkeypatch.setattr(P, "Fetcher", lambda: lambda url: None)
    monkeypatch.setattr(P, "find_pages", lambda e, **kw: {"funder": e["funder"], "pages": new[e["funder"]], "note": "", "fetched": 1})
    assert P.main(["--sites", str(reg), "--out", str(reg), "--refresh", "--workers", "1"]) == 0
    out = {r["funder"]: r for r in json.loads(reg.read_text())}
    assert out["Found"]["pages"] == ["https://a.example.org/old", "https://a.example.org/new"] and out["Found"]["mail_domains"] == ["a.example.org"]
    assert out["Lost"]["pages"] == ["https://b.example.org/old"]
    assert out["Walled"]["pages"] == ["https://c.example.org/old"] and out["Walled"]["blocked"] is True


def test_merge_drops_only_pages_that_are_gone_or_repeat_another():
    site = "https://a.example.org"
    texts = {"/hand": "one", "/moved": "two", "/now-here": "two", "/new": "three", "/copy": "one"}

    def fetch(url):
        path = url.removeprefix(site)
        final = {"/moved": "/now-here"}.get(path, path)
        return {"url": site + final, "text": texts[path], "links": []} if path in texts else None
    fetch.errors = {f"{site}/gone": f"fetch_failed: HTTP 404 at {site}/gone",
                    f"{site}/down": f"fetch_failed: HTTP 503 at {site}/down"}
    old = [f"{site}/hand", f"{site}/gone", f"{site}/down", f"{site}/moved"]
    assert P.merge_pages(old, [f"{site}/copy", f"{site}/now-here", f"{site}/new", f"{site}/hand/"], fetch) == [
        f"{site}/hand", f"{site}/down", f"{site}/moved", f"{site}/new"]


def test_merge_keeps_every_old_page_when_the_site_shows_one_notice_everywhere():
    old = [f"https://a.example.org/{p}" for p in ("one", "two", "three")]
    down = {"url": "https://a.example.org/maintenance", "text": "Back soon", "links": []}
    assert P.merge_pages(old, ["https://a.example.org/new"], lambda url: down) == old


def test_merge_stops_adding_at_the_limit_but_never_cuts_old_pages():
    old = [f"https://a.example.org/old{i}" for i in range(P.MAX_KEPT + 2)]
    assert P.merge_pages(old, ["https://a.example.org/new", old[-1]], lambda url: None) == old
    assert len(P.merge_pages(old[:-3], [f"https://a.example.org/new{i}" for i in range(5)], lambda url: None)) == P.MAX_KEPT


def test_refresh_reports_blocked_funders_that_now_read_but_keeps_the_flag(tmp_path, monkeypatch, caplog):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps([
        {"funder": "Opened", "site": "https://d.example.org", "pages": ["https://d.example.org/grants"], "blocked": True},
        {"funder": "Shell", "site": "https://e.example.org", "pages": ["https://e.example.org/grants"], "blocked": True},
        {"funder": "NoPages", "site": "http://f.example.org", "blocked": True},
    ]))
    readable = {"https://d.example.org/grants", "https://f.example.org"}  # Shell's page is too thin: None
    read = []

    def fetch(url):
        read.append(url)
        return {"url": url, "text": PAD, "links": []} if url in readable else None
    monkeypatch.setattr(P, "BedrockClient", lambda **kw: None)
    monkeypatch.setattr(P, "Fetcher", lambda: fetch)
    monkeypatch.setattr(P, "find_pages", lambda e, **kw: (_ for _ in ()).throw(AssertionError("blocked funder searched")))
    with caplog.at_level("INFO", logger="pipeline_grants.funder_pages"):
        assert P.main(["--sites", str(reg), "--out", str(reg), "--refresh", "--workers", "1"]) == 0
    assert sorted(read) == ["https://d.example.org/grants", "https://e.example.org/grants", "https://f.example.org"]
    line = next(r.getMessage() for r in caplog.records if "BLOCKED BUT READABLE" in r.getMessage())
    assert "Opened <https://d.example.org/grants>" in line and "NoPages <https://f.example.org>" in line
    assert "Shell" not in line
    assert all(r["blocked"] is True for r in json.loads(reg.read_text()))
