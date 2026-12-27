import http.server
import threading
import urllib.error

import pytest

from pipeline_grants.safe_fetch import (
    FetchRejected,
    MAX_PDF_BYTES,
    MIN_TEXT_CHARS,
    fetch_page_text,
    fetch_submitted_page,
    strip_html_text,
)

PUBLIC = [(2, 1, 6, "", ("93.184.216.34", 443))]
PRIVATE = [(2, 1, 6, "", ("10.20.30.40", 443))]
METADATA = [(2, 1, 6, "", ("169.254.169.254", 443))]

LONG_BODY = "<html><body><p>" + "Research grant details. " * 40 + "</p></body></html>"


class _FakeHeaders:
    def __init__(self, content_type="text/html", charset="utf-8"):
        self._ct = content_type
        self._cs = charset

    def get_content_type(self):
        return self._ct

    def get_content_charset(self):
        return self._cs


class _FakeResponse:
    def __init__(self, body: str, content_type="text/html"):
        self._body = body if isinstance(body, bytes) else body.encode("utf-8")
        self.headers = _FakeHeaders(content_type)

    def read(self, n):
        return self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _resolver(table):
    def fake_getaddrinfo(host, port, **kwargs):
        return table[host]
    return fake_getaddrinfo


def test_rejects_http():
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text("http://skincancer.org/grants")
    assert exc.value.code == "https_required"


def test_rejects_private_resolution(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"internal.example.org": PRIVATE}))
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text("https://internal.example.org/grants")
    assert exc.value.code == "ssrf_blocked"


def test_happy_path_strips_tags(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"skincancer.org": PUBLIC}))
    monkeypatch.setattr("pipeline_grants.safe_fetch._open", lambda req, timeout: _FakeResponse(LONG_BODY))
    text = fetch_page_text("https://skincancer.org/research-grants")
    assert "Research grant details." in text
    assert "<p>" not in text


def test_redirect_hop_to_metadata_ip_is_blocked(monkeypatch):
    monkeypatch.setattr(
        "socket.getaddrinfo",
        _resolver({"skincancer.org": PUBLIC, "metadata.internal": METADATA}),
    )

    def redirecting(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url, 302, "Found", {"Location": "https://metadata.internal/latest"}, None,
        )

    monkeypatch.setattr("pipeline_grants.safe_fetch._open", redirecting)
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text("https://skincancer.org/grants")
    assert exc.value.code == "ssrf_blocked"


@pytest.fixture
def two_sites(monkeypatch):
    """Real local servers: a page that redirects, and the site it leads to. The fakes above
    raise on a redirect by themselves, so only a real request shows who follows it."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.hits += 1
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{landing.server_port}/grants")
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
            self.end_headers()
            if self.path != "/start":
                self.wfile.write(b"Research grant details. " * 40)

        def log_message(self, *args):
            pass

    monkeypatch.setattr("pipeline_grants.safe_fetch._next_hop", lambda current, location: location)
    first, landing = (http.server.HTTPServer(("127.0.0.1", 0), Handler) for _ in range(2))
    for server in (first, landing):
        server.hits = 0
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield first, landing
    for server in (first, landing):
        server.shutdown()
        server.server_close()


def test_a_real_redirect_is_checked_before_it_is_followed(monkeypatch, two_sites):
    first, landing = two_sites

    def guard(url):
        if f":{landing.server_port}/" in url:
            raise FetchRejected("ssrf_blocked", url)
    monkeypatch.setattr("pipeline_grants.safe_fetch._require_public_https", guard)
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text(f"http://127.0.0.1:{first.server_port}/start")
    assert exc.value.code == "ssrf_blocked"
    assert landing.hits == 0


def test_the_address_returned_is_where_the_redirect_led(monkeypatch, two_sites):
    first, landing = two_sites
    monkeypatch.setattr("pipeline_grants.safe_fetch._require_public_https", lambda url: None)
    final, text = fetch_submitted_page(f"http://127.0.0.1:{first.server_port}/start")
    assert final == f"http://127.0.0.1:{landing.server_port}/grants"
    assert text.startswith("Research grant details.")


def test_a_redirect_through_http_is_asked_for_over_https(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"a.org": PUBLIC}))

    def bounce(req, timeout):
        if req.full_url.endswith("/old/"):
            raise urllib.error.HTTPError(req.full_url, 301, "Moved", {"Location": "http://a.org/new"}, None)
        return _FakeResponse(LONG_BODY)

    monkeypatch.setattr("pipeline_grants.safe_fetch._open", bounce)
    assert fetch_submitted_page("https://a.org/old/")[0] == "https://a.org/new"


def test_redirect_loop_bounded(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"a.org": PUBLIC}))

    def always_redirect(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url, 301, "Moved", {"Location": "https://a.org/again"}, None,
        )

    monkeypatch.setattr("pipeline_grants.safe_fetch._open", always_redirect)
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text("https://a.org/grants")
    assert exc.value.code == "too_many_redirects"


def test_rejects_unsupported_content_type(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"a.org": PUBLIC}))
    monkeypatch.setattr(
        "pipeline_grants.safe_fetch._open",
        lambda req, timeout: _FakeResponse(LONG_BODY, content_type="image/png"),
    )
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text("https://a.org/grants.png")
    assert exc.value.code == "content_type_unsupported"


def _pdf(text: str) -> bytes:
    """A one-page PDF that shows ``text``."""
    stream = b"BT /F1 12 Tf 72 720 Td (" + text.encode("ascii") + b") Tj ET"
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, at = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        at.append(len(out))
        out += b"%d 0 obj%s\nendobj\n" % (i, obj)
    xref = b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % n for n in at)
    return out + xref + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % len(out)


@pytest.mark.parametrize("body, want", [
    (_pdf("Letter of intent due January 27, 2027. " * 20), None),
    (_pdf("Scan"), "content_too_thin"),
    (b"%PDF-1.4 cut off", "pdf_unreadable"),
    (b"%PDF-1.4" + b" " * MAX_PDF_BYTES, "pdf_too_large"),
])
def test_reads_a_pdf_or_says_why_not(monkeypatch, body, want):
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"a.org": PUBLIC}))
    monkeypatch.setattr("pipeline_grants.safe_fetch._open",
                        lambda req, timeout: _FakeResponse(body, content_type="application/pdf"))
    if want is None:
        assert "due January 27, 2027" in fetch_page_text("https://a.org/rfa.pdf")
        return
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text("https://a.org/rfa.pdf")
    assert exc.value.code == want


def test_rejects_thin_pages(monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"a.org": PUBLIC}))
    monkeypatch.setattr(
        "pipeline_grants.safe_fetch._open",
        lambda req, timeout: _FakeResponse("<html><body>Loading…</body></html>"),
    )
    with pytest.raises(FetchRejected) as exc:
        fetch_page_text("https://a.org/spa-page")
    assert exc.value.code == "content_too_thin"


def test_strip_html_text_removes_script_blocks():
    text = strip_html_text(
        "<script>var x = 'never shown';</script><p>Visible &amp; decoded</p>"
        "<style>p { color: red }</style>",
    )
    assert text == "Visible & decoded"
    assert len("x" * MIN_TEXT_CHARS) == MIN_TEXT_CHARS  # constant exported for callers


# --- robots.txt (scheduled reads only) ---------------------------------------

import pipeline_grants.safe_fetch as SF


def _site(monkeypatch, robots, robots_status=200):
    """a.org serves ``robots`` at /robots.txt (or the given HTTP error) and LONG_BODY elsewhere."""
    SF._ROBOTS.clear()
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"a.org": PUBLIC}))
    seen = []

    def urlopen(req, timeout):
        seen.append(req.full_url)
        if req.full_url.endswith("/robots.txt"):
            if robots_status != 200:
                raise urllib.error.HTTPError(req.full_url, robots_status, "x", {}, None)
            return _FakeResponse(robots, content_type="text/plain")
        return _FakeResponse('<a href="/grants/x">X grant</a><a href="http://a.org/y">insecure</a>' + LONG_BODY)

    monkeypatch.setattr("pipeline_grants.safe_fetch._open", urlopen)
    return seen


def test_fetch_page_obeys_robots_disallow(monkeypatch):
    seen = _site(monkeypatch, "User-agent: *\nDisallow: /private/\n")
    with pytest.raises(FetchRejected) as e:
        SF.fetch_page("https://a.org/private/page")
    assert e.value.code == "robots_disallowed"
    assert seen == ["https://a.org/robots.txt"]  # the page itself was never requested


def test_fetch_page_obeys_a_rule_for_our_agent(monkeypatch):
    _site(monkeypatch, "User-agent: ReciterAI\nDisallow: /\n")
    with pytest.raises(FetchRejected):
        SF.fetch_page("https://a.org/grants")


def test_fetch_page_allowed_returns_text_and_https_links(monkeypatch):
    _site(monkeypatch, "User-agent: *\nDisallow: /private/\n")
    final, text, links = SF.fetch_page("https://a.org/grants")
    assert final == "https://a.org/grants" and "Research grant details" in text
    assert links == [("https://a.org/grants/x", "X grant")]


def test_missing_robots_allows_and_forbidden_robots_disallows(monkeypatch):
    _site(monkeypatch, "", robots_status=404)
    assert SF.robots_allowed("https://a.org/grants")
    _site(monkeypatch, "", robots_status=403)
    assert not SF.robots_allowed("https://a.org/grants")


def test_staff_submission_fetch_does_not_consult_robots(monkeypatch):
    seen = _site(monkeypatch, "User-agent: *\nDisallow: /\n")
    assert "Research grant details" in fetch_page_text("https://a.org/grants")
    assert seen == ["https://a.org/grants"]


def test_crawl_delay_read_from_robots(monkeypatch):
    _site(monkeypatch, "User-agent: *\nCrawl-delay: 10\n")
    assert SF.crawl_delay("https://a.org/grants") == 10.0


def test_spaces_and_accents_in_a_link_are_encoded_once(monkeypatch):
    asked = []
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"fund.example.org": PUBLIC}))
    monkeypatch.setattr("pipeline_grants.safe_fetch._open",
                        lambda req, timeout: asked.append(req.full_url) or _FakeResponse(LONG_BODY))
    fetch_page_text("https://fund.example.org/Our Grants/médical%20one?q=a b&c=d")
    assert asked == ["https://fund.example.org/Our%20Grants/m%C3%A9dical%20one?q=a%20b&c=d"]


def test_sitemap_addresses_come_from_robots_and_files_are_parsed(monkeypatch):
    from pipeline_grants import safe_fetch as S
    monkeypatch.setattr(S, "_ROBOTS", {})
    files = {
        "https://a.example.org/robots.txt": ("text/plain", "User-agent: *\nDisallow: /private\nSitemap: https://a.example.org/maps.xml\n"),
        "https://b.example.org/robots.txt": ("text/plain", ""),
        "https://a.example.org/maps.xml": ("text/xml", "<sitemapindex><sitemap><loc> https://a.example.org/p.xml </loc></sitemap></sitemapindex>"),
        "https://a.example.org/p.xml": ("application/xml", "<urlset><url><loc><![CDATA[http://a.example.org/grants?a=1&amp;b=2]]></loc></url></urlset>"),
    }

    def get(url, *, accepted=(), obey_robots=False):
        if obey_robots and not S.robots_allowed(url):
            raise FetchRejected("robots_disallowed", url)
        kind, body = files[url]
        assert kind in accepted
        return url, kind, body
    monkeypatch.setattr(S, "_get", get)
    assert S.sitemap_locations("https://a.example.org/x") == ["https://a.example.org/maps.xml"]
    assert S.sitemap_locations("https://b.example.org/") == ["https://b.example.org/sitemap.xml"]
    assert S.fetch_sitemap("https://a.example.org/maps.xml")[1:] == ("index", ["https://a.example.org/p.xml"])
    assert S.fetch_sitemap("https://a.example.org/p.xml")[1:] == ("pages", ["https://a.example.org/grants?a=1&b=2"])
    with pytest.raises(FetchRejected):
        S.fetch_sitemap("https://a.example.org/private/s.xml")


def test_a_gzipped_page_is_unpacked_though_we_never_ask_for_one(monkeypatch):
    import gzip
    from pipeline_grants import safe_fetch as sf
    zipped = gzip.compress(LONG_BODY.encode())
    monkeypatch.setattr("socket.getaddrinfo", _resolver({"skincancer.org": PUBLIC}))
    for body in (zipped, b"\x1f\x8bnot gzip at all"):
        monkeypatch.setattr("pipeline_grants.safe_fetch._open", lambda req, timeout: _FakeResponse(body))
        if body is zipped:
            assert "Research grant details." in fetch_page_text("https://skincancer.org/research-grants")
        else:
            with pytest.raises(FetchRejected, match="broken gzip"):
                fetch_page_text("https://skincancer.org/research-grants")
    assert len(sf._unzipped(gzip.compress(b"0" * 5_000_000), 1000)) == 1000  # never grows past the cap
    assert sf._unzipped(zipped[:-20], 10_000).startswith(b"<html>")           # cut off at the size cap
