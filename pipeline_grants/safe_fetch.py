"""SSRF-guarded fetch of a staff-submitted opportunity URL (SPS /edit intake).

Submitted URLs come from an authenticated, audited WCM staff population, but
this fetch runs on pipeline compute (laptop or, later, Fargate) so the guard is
defense-in-depth: https only, every DNS answer must be globally routable (which
rejects loopback, RFC1918, link-local/metadata 169.254.*, CGNAT 100.64/10, and
the other reserved ranges via ``ipaddress.is_global``), redirects are followed
manually with each hop re-validated, the response is size/time-capped, and only
text content or a PDF is accepted. The page text is returned tag-stripped, ready for
the extraction prompt.

ponytail: resolve-then-connect leaves a DNS-rebinding TOCTOU (urllib re-resolves
after our check); pinning the connection to the validated IP needs a custom
HTTPSConnection. Add that if this ever serves an adversarial submitter
population — today's callers are dev-role staff whose every submission is
audit-logged upstream.
"""
import html
import io
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib

from pypdf import PdfReader

MAX_BYTES = 2 * 1024 * 1024
MAX_PDF_BYTES = 10 * 1024 * 1024  # a cut-off PDF can't be opened, so a larger one is refused
MAX_PDF_PAGES = 40
TIMEOUT_S = 15
MAX_REDIRECTS = 5
MIN_TEXT_CHARS = 500  # thinner than this = JS-rendered or empty; reject with reason

_PDF = "application/pdf"
_ACCEPTED_TYPES = ("text/html", "text/plain", _PDF)
_USER_AGENT = "ReciterAI-opportunity-ingest/1.0 (Weill Cornell Medicine research development)"

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


class FetchRejected(Exception):
    """A guarded fetch that refused or failed; ``code`` is the machine-readable
    reason mirrored onto the SUBMISSION item's ``reject_reason``."""

    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """``urlopen`` follows redirects by itself, past the guard. Refusing here makes a redirect
    surface as an HTTPError, which ``_get`` follows one checked hop at a time."""

    def redirect_request(self, *args, **kwargs):
        return None


_open = urllib.request.build_opener(_NoRedirect).open


def _require_public_https(url: str) -> str:
    """Validate one hop's URL; returns the hostname. Raises FetchRejected."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise FetchRejected("https_required", url)
    host = parsed.hostname
    if not host:
        raise FetchRejected("invalid_url", url)
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise FetchRejected("fetch_failed", f"DNS failure for {host}: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise FetchRejected("ssrf_blocked", f"{host} resolves to non-public {ip}")
    return host


def strip_html_text(body: str) -> str:
    """Script/style-blocks out, tags to whitespace, entities decoded, ws collapsed."""
    no_blocks = _SCRIPT_STYLE_RE.sub(" ", body)
    return _WS_RE.sub(" ", html.unescape(_TAG_RE.sub(" ", no_blocks))).strip()


def _unzipped(raw: bytes, cap: int) -> bytes:
    """Some servers gzip the body though we never ask for it (russellsage.org). ``cap`` bounds
    what it may grow to; a body cut off at the size cap still gives its first part."""
    if raw[:2] != b"\x1f\x8b":
        return raw
    try:
        return zlib.decompressobj(zlib.MAX_WBITS | 16).decompress(raw, cap)
    except zlib.error as exc:
        raise FetchRejected("fetch_failed", f"broken gzip body: {exc}") from exc


def pdf_text(raw: bytes) -> str:
    """The text of a PDF. A scan has none, so its caller sees ``content_too_thin``."""
    try:
        return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(raw)).pages[:MAX_PDF_PAGES])
    except Exception as exc:  # noqa: BLE001 - pypdf raises many types on a broken or locked file
        raise FetchRejected("pdf_unreadable", f"{type(exc).__name__}: {exc}") from exc


def _next_hop(current: str, location: str) -> str:
    """Where a redirect leads. Some sites bounce through http:// on the way to their own
    https:// page, so ask for https straight away."""
    return re.sub(r"^http://", "https://", urllib.parse.urljoin(current, location), flags=re.I)


def _get(url: str, *, accepted=_ACCEPTED_TYPES, obey_robots: bool = False):
    """Guarded GET -> (final_url, content_type, body). Every redirect hop is re-validated,
    and with ``obey_robots`` each hop must also be allowed by its host's robots.txt."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        # Links in the wild hold raw spaces and accents; urllib raises on both.
        current = urllib.parse.quote(current.strip(), safe="%/:=&?~#+!$,;'@()*[]")
        _require_public_https(current)
        if obey_robots and not robots_allowed(current):
            raise FetchRejected("robots_disallowed", current)
        request = urllib.request.Request(current, headers={"User-Agent": _USER_AGENT})
        try:
            # Cookies/auth are never attached: a bare opener per hop, no CookieJar.
            with _open(request, timeout=TIMEOUT_S) as response:
                content_type = response.headers.get_content_type()
                if content_type not in accepted:
                    raise FetchRejected("content_type_unsupported", f"{content_type} at {current}")
                if content_type == _PDF:
                    raw = _unzipped(response.read(MAX_PDF_BYTES + 1), MAX_PDF_BYTES + 1)
                    if len(raw) > MAX_PDF_BYTES:
                        raise FetchRejected("pdf_too_large", current)
                    return current, content_type, pdf_text(raw)
                raw = _unzipped(response.read(MAX_BYTES), MAX_BYTES)  # cap; a longer page is truncated
                charset = response.headers.get_content_charset() or "utf-8"
        except FetchRejected:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location")
                if not location:
                    raise FetchRejected("fetch_failed", f"redirect without Location at {current}") from exc
                current = _next_hop(current, location)
                continue
            raise FetchRejected("fetch_failed", f"HTTP {exc.code} at {current}") from exc
        except OSError as exc:  # URLError, socket timeout, TLS failure
            raise FetchRejected("fetch_failed", f"{exc} at {current}") from exc
        return current, content_type, raw.decode(charset, errors="replace")
    raise FetchRejected("too_many_redirects", url)


def _page_text(content_type: str, body: str, url: str) -> str:
    text = strip_html_text(body) if content_type == "text/html" else _WS_RE.sub(" ", body).strip()
    if len(text) < MIN_TEXT_CHARS:
        raise FetchRejected(
            "content_too_thin",
            f"only {len(text)} chars of text at {url} (JS-rendered or empty page?)",
        )
    return text


def fetch_html(url: str) -> str:
    """The raw HTML of one page, for a reader that needs its tables."""
    return _get(url, accepted=("text/html",))[2]


def fetch_page_text(url: str) -> str:
    """The text half of ``fetch_submitted_page``."""
    return fetch_submitted_page(url)[1]


def fetch_submitted_page(url: str) -> tuple:
    """Fetch ``url`` under the guard; returns (final_url, visible text).

    Raises FetchRejected with code ``https_required`` / ``invalid_url`` /
    ``ssrf_blocked`` / ``too_many_redirects`` / ``content_type_unsupported`` /
    ``content_too_thin`` / ``pdf_too_large`` / ``pdf_unreadable`` / ``fetch_failed``.

    robots.txt is NOT consulted here: this path serves one URL a staff member pasted,
    like a browser would. Scheduled reading uses ``fetch_page``, which obeys it.
    """
    final, content_type, body = _get(url)
    return final, _page_text(content_type, body, final)


# Scheduled reads only. One answer per host for the life of the process (a weekly run).
_ROBOTS: dict = {}
ROBOTS_AGENT = "ReciterAI"


def robots_allowed(url: str) -> bool:
    """May our reader fetch ``url``? Missing robots.txt (404/410) allows; 401/403 or an
    unreadable robots.txt disallows, so a failure never turns into reading a site
    that may have said no."""
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    rp = _ROBOTS.get(origin)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        try:
            _, _, body = _get(f"{origin}/robots.txt", accepted=("text/plain", "text/html"))
            rp.parse(body.splitlines())
        except FetchRejected as exc:
            if re.search(r"HTTP (404|410) ", str(exc)):
                rp.parse([])
            else:
                rp.disallow_all = True
        _ROBOTS[origin] = rp
    return rp.can_fetch(ROBOTS_AGENT, url) and rp.can_fetch(_USER_AGENT, url)


def crawl_delay(url: str) -> float:
    """The host's robots.txt Crawl-delay for our reader, in seconds (0 if none)."""
    robots_allowed(url)  # loads and caches the host's robots.txt
    parts = urllib.parse.urlsplit(url)
    rp = _ROBOTS.get(f"{parts.scheme}://{parts.netloc}")
    try:
        return float(rp.crawl_delay(ROBOTS_AGENT) or 0) if rp else 0.0
    except (TypeError, ValueError):
        return 0.0


_LINK_RE = re.compile(r"""<a\b[^>]*?href=["']([^"'#]+)["'][^>]*>(.*?)</a>""", re.IGNORECASE | re.DOTALL)


def fetch_page(url: str):
    """Scheduled read of a funder page: robots.txt obeyed on every hop, same guards as
    ``fetch_page_text``. Returns (final_url, text, links) with links as
    [(absolute https url, anchor text)]."""
    final, content_type, body = _get(url, obey_robots=True)
    text = _page_text(content_type, body, final)
    links = []
    if content_type == "text/html":
        for href, label in _LINK_RE.findall(body):
            link = urllib.parse.urljoin(final, html.unescape(href.strip()))
            if link.startswith("https://"):
                links.append((link, strip_html_text(label)))
    return final, text, links


_LOC_RE = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", re.IGNORECASE | re.DOTALL)


def fetch_sitemap(url: str):
    """One sitemap file, robots.txt obeyed. Returns (final_url, "index" or "pages", [https url])."""
    final, _, body = _get(url, accepted=("application/xml", "text/xml", "text/plain"), obey_robots=True)
    kind = "index" if "<sitemapindex" in body[:5000].lower() else "pages"
    urls = [re.sub(r"^http://", "https://", html.unescape(u), flags=re.I) for u in _LOC_RE.findall(body)]
    return final, kind, [u for u in urls if u.startswith("https://")]


def sitemap_locations(site: str) -> list:
    """The sitemaps a site names in robots.txt, else the usual address."""
    robots_allowed(site)  # loads and caches the host's robots.txt
    parts = urllib.parse.urlsplit(site)
    origin = f"{parts.scheme}://{parts.netloc}"
    named = [u for u in (_ROBOTS[origin].site_maps() or []) if u.startswith("https://")]
    return named or [f"{origin}/sitemap.xml"]
