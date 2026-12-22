"""Generic HTML table scrape - the fallback for sites with no API.

Part of the adapters package: one module per ATS platform. See
adapters/__init__.py for the contract every module here implements.
"""

from html import unescape as html_unescape
import http.cookiejar
import re
import urllib.parse
import urllib.request

from fetchcore import UA, days_ago, get_text, job, strip_html


# Last resort for careers sites that render their job list server-side but run
# no recognisable ATS. Rather than a bespoke parser per employer, this pulls
# every anchor that looks like a job posting and takes surrounding table cells
# as location/date. Configured entirely in targets.json:
#
#   {"name": "City of Calgary",
#    "url": "https://www.calgary.ca/careers.html",
#    "link_re": "recruiting\\.calgary\\.ca",      # hrefs that are real postings
#    "default_location": "Calgary, AB"}
#
# Fragile by nature - a redesign breaks it. discover.py --verify catches that.
#
# The list page is titles and closing dates, nothing more: measured 2026-12-17,
# 71 characters beyond the title, and it was filed with the platforms that
# "deliver the description in the list". So a target also says where the
# description is on a posting page, and finalists are read in pass 2:
#
#    "description": {"start": "id=HRS_SCH_PSTDSC_DESCRLONG\\$\\d+\\s*>",
#                    "end": "<div[^>]*id='win0div\\$ICField",
#                    "cookies": true}
#
# `start` and `end` are regexes. A posting may be split into several blocks,
# so `start` may match more than once: the description runs from the first
# match to the first `end` after the LAST match, or to the end of the page if
# `end` never matches. `cookies` is for sites that refuse a client which will
# not hold a session cookie across their own redirect - Calgary's PeopleSoft
# answers "You must have cookies enabled" otherwise. It is a cookie jar for
# the length of one request, nothing more: no login, no stored session.
# A target without `description` gets no pass-2 read, and selftest fails on
# it, because that is a board scored on titles.

GEN_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
GEN_CELL = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S | re.I)
GEN_LINK = re.compile(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
GEN_DATE = re.compile(r"(\d{4})[/-](\d{2})[/-](\d{2})")


def _page(url, cookies, timeout=25):
    if not cookies:
        return get_text(url, timeout=timeout)
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    rq = urllib.request.Request(url, headers={"User-Agent": UA["User-Agent"]})
    with opener.open(rq, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def hydrate(j, kind):
    _, url, start, end, cookies = kind
    h = _page(url, cookies)
    hits = list(re.finditer(start, h))
    if not hits:
        # The cookie-refusal page and a redesign both land here, and both
        # should be retried or flagged rather than scored as a bare title.
        raise ValueError("no description block on the posting page")
    stop = re.search(end, h[hits[-1].end():]) if end else None
    body = h[hits[0].end():hits[-1].end() + stop.start() if stop else len(h)]
    text = strip_html(body).strip()
    if len(text) < 80:
        raise ValueError("description block on the posting page is empty")
    j["blob"] += " " + text[:8000]


def fetch_html(t):
    url = t["url"]
    name = t.get("name", url)
    keep = re.compile(t["link_re"], re.I) if t.get("link_re") else None
    default_loc = t.get("default_location", "")
    dd = t.get("description") or {}
    try:
        h = get_text(url)
    except Exception:
        return []

    out, seen = [], set()
    for row in GEN_ROW.findall(h):
        link = GEN_LINK.search(row)
        if not link:
            continue
        href, anchor = html_unescape(link.group(1)), strip_html(link.group(2)).strip()
        if keep and not keep.search(href):
            continue
        if not anchor or len(anchor) < 4 or len(anchor) > 140:
            continue
        full = href if href.startswith("http") else urllib.parse.urljoin(url, href)
        if full in seen:
            continue
        seen.add(full)
        cells = [strip_html(c).strip() for c in GEN_CELL.findall(row)]
        # A closing date is not a posting date - only take a date if the cell
        # says so, otherwise leave age unknown rather than inventing one.
        posted = ""
        for c in cells:
            if re.search(r"post(ed|ing date)", c, re.I):
                m = GEN_DATE.search(c)
                if m:
                    posted = "-".join(m.groups())
        loc = default_loc
        for c in cells:
            if re.search(r"\b(AB|ON|BC|QC)\b|alberta|ontario|calgary|edmonton", c, re.I) \
                    and len(c) < 60 and "date" not in c.lower():
                loc = c
                break
        out.append(job("html", name, anchor, loc, full, posted,
                       days_ago(posted) if posted else None,
                       f"{anchor} {loc} {' '.join(cells)[:400]}",
                       hyd=("html", full, dd["start"], dd.get("end", ""),
                            bool(dd.get("cookies"))) if dd.get("start")
                       else None))
    return out
