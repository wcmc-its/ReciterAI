"""The next application deadline of an NIH notice, from the notice itself.

Grants.gov gives the day a listing closes. For NIH that is mostly the end of a notice open for
years with a round every few months: on 2026-12-30 it was the wrong day for 151 of the 171
grants checked, nearly all of them months late. The real dates are only in the full notice,
which Grants.gov attaches, or for older ones on the NIH page the listing links to.
"""
import logging
import re
from datetime import datetime
from typing import Optional

from pipeline_grants.safe_fetch import FetchRejected, fetch_html, strip_html_text

log = logging.getLogger("pipeline_grants.nih_dates")

_ATTACHMENT_URL = "https://apply07.grants.gov/grantsws/rest/opportunity/att/download/{}"
_GUIDE_RE = re.compile(r"^https?://grants\.nih\.gov/grants/guide/", re.I)

_DATE_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d\d)\b", re.I)
_TABLE_RE = re.compile(r"<table\b.*?</table>", re.I | re.S)
_ROW_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
_CELL_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.I | re.S)
# Notices with dates of their own list them in a line of text instead of a table.
_LINE_RE = re.compile(r"Application Due Date\(s\)(.*?)(?:AIDS Application Due Date|Scientific Merit Review)", re.S)


def _dates(text: str) -> list:
    out = []
    for month, day, year in _DATE_RE.findall(text):
        try:
            out.append(datetime.strptime(f"{month[:3]} {day} {year}", "%b %d %Y").date().isoformat())
        except ValueError:  # "February 30"
            continue
    return out


def due_dates(page: str) -> tuple:
    """(every deadline for a new application, oldest first; whether they come from NIH's table).

    A notice with nothing in the "New" column takes only renewals, or only AIDS research, so the
    next column that has dates is used.
    """
    for table in _TABLE_RE.findall(page):
        if "Renewal / Resubmission" not in strip_html_text(table):
            continue
        rows = [[strip_html_text(c) for c in _CELL_RE.findall(r)] for r in _ROW_RE.findall(table)]
        for column in (0, 1, 2):
            found = sorted({d for r in rows if len(r) > column for d in _dates(r[column])})
            if found:
                return found, True
    line = _LINE_RE.search(strip_html_text(page))
    return (sorted(set(_dates(line.group(1)))) if line else []), False


def notice_urls(detail: dict, notice_url: str) -> list:
    """Where the full notice may be, best first."""
    urls = [_ATTACHMENT_URL.format(a["id"])
            for folder in detail.get("synopsisAttachmentFolders") or []
            for a in folder.get("synopsisAttachments") or []
            if "full-announcement" in (a.get("fileName") or "").lower()]
    return urls + ([notice_url] if _GUIDE_RE.match(notice_url) else [])


def next_due_date(detail: dict, notice_url: str, closes: str, today: str, fetch=fetch_html) -> Optional[str]:
    """The next deadline, or the last one when all have passed, which ends the grant.

    "" when the notice names no deadline (supplements ask each institute). None when it could not
    be read, so the caller can keep what it holds. ``closes`` is the listing's closing day: NIH
    moves it up to end a notice early and leaves the notice's own table alone, so a date after it
    no longer counts.
    """
    failed = False
    for url in notice_urls(detail, notice_url):
        try:
            page = fetch(url)
        except FetchRejected as exc:
            log.warning("nih-date %s: %s", url, exc)
            failed = True
            continue
        found, from_table = due_dates(page)
        found = [d for d in found if not closes or d <= closes]
        upcoming = next((d for d in found if d >= today), None)
        # A sentence may name only the first round, so only the table can say that all are over.
        if upcoming or (found and from_table):
            return upcoming or found[-1]
    return None if failed else ""
