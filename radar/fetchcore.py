#!/usr/bin/env python3
"""fetchcore.py - the primitives every ATS adapter needs, and nothing else.

This is the bottom layer of the radar:

    fetchcore.py      HTTP transport, HTML -> text, the posting record
         |
    adapters/*.py     one module per ATS platform
         |
    job_radar.py      filtering, scoring, state, notification, reporting

It deliberately imports nothing from the radar. Keeping it dependency-free is
what lets 21 adapter modules share a transport without any of them being able
to reach back into the classifier or the database.

`job()` is the one record shape the whole pipeline agrees on: an adapter's only
job is to return a list of these.
"""

import collections
import gzip
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from html import unescape as html_unescape
from datetime import datetime, timezone


__all__ = ["UA", "TAG", "BoardGone", "CF_MITIGATED", "RETRYABLE_4XX",
           "days_ago", "drop_scripts", "get_text", "job", "long_date",
           "req", "retryable", "strip_html",
           # being asked to slow down
           "BackingOff", "BACKOFF_FIRST", "BACKOFF_MAX", "BACKOFF_FLOOR",
           "share_backoff", "backing_off", "forget_backoff", "retry_after",
           "shared_state",
           # not downloading what has not changed
           "CACHE_MAX_AGE", "CACHE_KEEP_DAYS", "COND", "use_cache",
           "prune_cache"]


class BoardGone(Exception):
    """The ATS says this board does not exist - as distinct from empty.

    Some platforms answer a deleted or renamed token with HTTP 200 and an empty
    result rather than a 404, which makes "the company moved ATS" look
    identical to "the company has nothing open right now". Ashby is the clearest
    case: a real but empty board returns `jobBoard: {jobPostings: []}` while a
    bogus token returns `jobBoard: null`, both inside a 200. targets.json's
    _confluent_note has recorded that distinction since October, but the adapter
    collapsed both into an empty list, so a vanished board was filed as "used to
    return 14, now 0" - a regression to investigate - instead of "the token is
    gone" - a board to repoint. ashby/maple went missing that way on 2026-11-14
    and was only found by hand on the 18th.

    Raising a NAMED exception rather than returning [] puts a vanished board in
    front of board_health's error path, where ERRORS_BEFORE_ALERT and the
    triage in _classify can act on it. Any adapter whose platform can report a
    missing board inside a 200 should raise this.
    """

UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "*/*",
    "Content-Type": "application/json",
}


# Python 3.10's urllib handles 301/302/303/307 but NOT 308 - a permanent
# redirect just raises HTTPError. Instacart's careers host uses 308, which made
# a live posting look unreachable. Teach the default opener to follow it.
class _Redirect308(urllib.request.HTTPRedirectHandler):
    # Overriding http_error_308 alone is not enough: redirect_request itself
    # whitelists 301/302/303/307 and raises on anything else.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code == 308:
            code = 301
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_308(self, req, fp, code, msg, headers):
        return self.http_error_301(req, fp, code, msg, headers)


urllib.request.install_opener(urllib.request.build_opener(_Redirect308))


# A 4xx is the server telling us the REQUEST is wrong, so sending it again
# unchanged a second later cannot do anything but add load. 408 and 425 are
# the two exceptions in the range: both explicitly mean "try again".
#
# This mattered more than it looks. Until 2026-11-21 req() retried every
# exception, 429 included, which meant each refused Workday query cost three
# refused requests rather than one. On 2026-11-21 the daily lane logged 4,081
# 429s - about 12,000 actual requests into a wall - and the retries were
# measurably futile: three sequential attempts against RBC, spaced exactly as
# this function spaces them, returned `cf-mitigated: challenge` all three
# times, while Alberta Energy Regulator answered 200 all three times. The
# outcome is decided by the tenant, not by trying again.
#
# The cost of not retrying is one run's data for that board, and the next
# sweep is the retry. 5xx and transport errors still retry, which is what
# this function was written for: at 1,370 concurrent tasks a single blip
# would otherwise silently drop a whole board.
RETRYABLE_4XX = frozenset({408, 425})

# Cloudflare names its own mitigation in this header. `challenge` means a bot
# challenge was served - a thing a non-browser client cannot pass and must not
# try to - and Cloudflare delivers it with status 429, which is why six days
# of "rate limiting" read as a throttle. The distinction is not cosmetic: a
# throttle is answered by slowing down, and a challenge is not answered at all.
CF_MITIGATED = "cf-mitigated"


# ---------------------------------------------------------------- back-off --
# A real 429 is a host asking for quiet, and until 2026-12-21 nothing here
# listened. req() rightly does not send the same request again, but every
# OTHER request to that host still went out - the rest of a 201-board
# Greenhouse burst - and so did the next run five minutes later. Ashby showed
# what that looks like on 2026-11-06: 6-14 boards refused per sweep, every
# sweep, until the pacing in adapters/ashby.py was added by hand.
#
# So the first 429 from a host closes it. Every later request to that host
# raises BackingOff WITHOUT being sent, for as long as the server asked
# (Retry-After) or, when it did not say, for BACKOFF_FIRST, doubling each time
# the host refuses again straight after a wait and capped at BACKOFF_MAX. The
# first answer after a wait clears it.
#
# A Cloudflare bot challenge is NOT this, although it arrives with the same
# status. It is decided per request and waiting does not clear it (see
# CF_MITIGATED), so backing off would only add blindness: the 59 Workday
# tenants are challenged in waves and read between them.
#
# In memory unless share_backoff() names a file. The sweep names one, so the
# fast lane honours a wait the 30-minute lane was given and the other way
# round. Nothing else does, and a unit test that fakes a 429 cannot close a
# real host.
BACKOFF_FIRST = 15 * 60
BACKOFF_MAX = 6 * 3600
# A server may say "Retry-After: 1". With 24 workers mid-burst that is no
# pause at all, so a wait is never shorter than this.
BACKOFF_FLOOR = 60

_BO_LOCK = threading.Lock()
_BO = {}                    # host -> {"until": epoch, "step": n, "why": str}
_BO_FILE = [None]


class BackingOff(Exception):
    """Not sent: this host asked for quiet and the wait is not over."""

    def __init__(self, host, until, why=""):
        self.host, self.until, self.why = host, until, why
        super().__init__(
            f"{host} asked for quiet ({why or 'no reason given'}); not asking "
            f"again before {time.strftime('%H:%M', time.localtime(until))}")


def _host(url):
    return urllib.parse.urlsplit(url).netloc.lower()


def _bo_read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            got = json.load(fh)
    except (OSError, ValueError):
        return {}
    out = {}
    for host, e in (got.items() if isinstance(got, dict) else ()):
        try:
            out[host] = {"until": float(e["until"]), "step": int(e["step"]),
                         "why": str(e.get("why") or "")}
        except (KeyError, TypeError, ValueError):
            continue            # one bad entry must not blind the rest
    return out


def _bo_write(host):
    """Put this host's entry in the shared file, or take it out.

    Read-change-replace, so two lanes writing about two different hosts do not
    lose each other's entry. Best effort: a wait that cannot be written still
    holds for the rest of this run.
    """
    path = _BO_FILE[0]
    if not path:
        return
    try:
        shared = _bo_read(path)
        if host in _BO:
            shared[host] = _BO[host]
        else:
            shared.pop(host, None)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(shared, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        pass


def share_backoff(path):
    """Keep waits in `path`, so every lane honours what any lane was told."""
    with _BO_LOCK:
        _BO_FILE[0] = path
        for host, e in _bo_read(path).items():
            _BO.setdefault(host, e)


def shared_state():
    """(back-off file, cache directory) - None for each that is not shared."""
    return _BO_FILE[0], _CACHE_DIR[0]


def forget_backoff():
    """Drop every wait held in memory. For tests."""
    with _BO_LOCK:
        _BO.clear()


def backing_off(now=None):
    """{host: entry} for every wait still running."""
    now = time.time() if now is None else now
    with _BO_LOCK:
        return {h: dict(e) for h, e in _BO.items() if e["until"] > now}


def retry_after(headers, now=None):
    """Seconds the server asked for, or None. Both spellings RFC 9110 allows:
    a number of seconds, or a date."""
    try:
        raw = (headers.get("Retry-After") or "").strip()
    except Exception:
        return None
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, int(when.timestamp() - (time.time() if now is None
                                              else now)))
    except (TypeError, ValueError):
        return None


def _guard(url):
    """Raise BackingOff instead of sending, while this host's wait runs."""
    host = _host(url)
    with _BO_LOCK:
        e = _BO.get(host)
        if e and e["until"] > time.time():
            raise BackingOff(host, e["until"], e["why"])


def _refused(url, err):
    """A response came back as an error. Start a wait if it was a real 429."""
    if getattr(err, "code", None) != 429:
        return
    try:
        if err.headers.get(CF_MITIGATED):
            return                      # a challenge, not a request for quiet
    except Exception:
        pass
    host, now = _host(url), time.time()
    with _BO_LOCK:
        was = _BO.get(host)
        if was and was["until"] > now:
            # The rest of the burst that was already in flight. One request
            # for quiet, however many requests it is delivered on.
            return
        if was and now - was["until"] > BACKOFF_MAX:
            was = None                  # long since over: not a repeat
        step = (was["step"] + 1) if was else 1
        asked = retry_after(getattr(err, "headers", None), now)
        if asked is None:
            wait = BACKOFF_FIRST * 2 ** (step - 1)
            why = "HTTP 429, no Retry-After"
        else:
            wait, why = asked, f"HTTP 429, Retry-After {asked}s"
        wait = max(BACKOFF_FLOOR, min(BACKOFF_MAX, wait))
        _BO[host] = {"until": now + wait, "step": step, "why": why}
        _bo_write(host)


def _answered(url):
    """The host answered. If it was waited on, the wait is over and so is the
    doubling."""
    if not _BO:
        return
    host = _host(url)
    with _BO_LOCK:
        if host in _BO and _BO[host]["until"] <= time.time():
            del _BO[host]
            _bo_write(host)


# ----------------------------------------------------- conditional requests --
# The fast lane asks 100 boards for their whole listing every five minutes and
# almost every answer is byte-for-byte the one before. Measured 2026-12-21:
# Greenhouse, Lever and SmartRecruiters all send an ETag and all answer 304
# with an empty body when it is sent back - against 293 kB for one Lever board.
#
# So a request made with cond=True keeps the body it got and the ETag that came
# with it, sends the ETag next time, and on 304 returns the body it kept. Same
# data, same number of requests, a fraction of the load on their side - which
# is the point: these three carry ~18,000 of the radar's requests a day and
# have never refused one.
#
# Two guards against a cache that lies. An entry older than CACHE_MAX_AGE is
# not offered, so every board is downloaded whole at least that often whatever
# the server says about it. And a 304 whose kept body cannot be read is thrown
# away and the request made again plainly.
#
# Off unless use_cache() names a directory, which only the sweep does.
CACHE_MAX_AGE = 6 * 3600
CACHE_KEEP_DAYS = 7
_CACHE_DIR = [None]
# (host, "unchanged" | "downloaded") -> requests, for the sweep's footer.
COND = collections.Counter()


def use_cache(path):
    os.makedirs(path, exist_ok=True)
    _CACHE_DIR[0] = path


def _cache_path(url):
    return os.path.join(_CACHE_DIR[0],
                        hashlib.sha1(url.encode()).hexdigest() + ".json.gz")


def _cache_get(url):
    """(etag, body text) if a usable copy is held, else None."""
    if not _CACHE_DIR[0]:
        return None
    try:
        with gzip.open(_cache_path(url), "rt", encoding="utf-8") as fh:
            e = json.load(fh)
        if e["url"] != url or not e["etag"] or not isinstance(e["body"], str):
            return None
        if time.time() - float(e["at"]) > CACHE_MAX_AGE:
            return None
        return e["etag"], e["body"]
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        return None


def _cache_put(url, etag, body):
    if not _CACHE_DIR[0] or not etag:
        return
    path = _cache_path(url)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump({"url": url, "etag": etag, "at": time.time(),
                       "body": body}, fh)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _cache_drop(url):
    try:
        os.unlink(_cache_path(url))
    except OSError:
        pass


def prune_cache(days=CACHE_KEEP_DAYS):
    """Delete copies not rewritten in `days`. A board still being polled is
    rewritten at least every CACHE_MAX_AGE, so what is left belongs to boards
    that were removed. Returns how many went."""
    d, gone = _CACHE_DIR[0], 0
    if not d:
        return 0
    cutoff = time.time() - days * 86400
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for n in names:
        p = os.path.join(d, n)
        try:
            if os.path.getmtime(p) < cutoff:
                os.unlink(p)
                gone += 1
        except OSError:
            pass
    return gone


def retryable(e):
    """Is sending this exact request again likely to do anything but harm?"""
    code = getattr(e, "code", None)
    if isinstance(code, int) and 400 <= code < 500:
        return code in RETRYABLE_4XX
    return True


def req(url, data=None, timeout=25, retries=2, cond=False):
    """Retry on transport failures - at 400+ concurrent tasks a single blip
    would otherwise silently drop a whole board from the results.

    A 4xx is not retried (see RETRYABLE_4XX), and a response carrying
    Cloudflare's cf-mitigated header is re-raised with that header in the
    message, so the log line records WHY we were refused instead of leaving
    every reader to assume a rate limit.

    A host that has asked for quiet is not asked at all: BackingOff is raised
    before anything is sent. `cond=True` makes a GET conditional on the copy
    kept from last time - see "conditional requests" above.
    """
    _guard(url)
    held = _cache_get(url) if cond and data is None else None
    last = None
    for attempt in range(retries + 1):
        try:
            headers = dict(UA)
            if held:
                headers["If-None-Match"] = held[0]
            r = urllib.request.Request(
                url, data=json.dumps(data).encode() if data is not None else None,
                headers=headers, method="POST" if data is not None else "GET")
            with urllib.request.urlopen(r, timeout=timeout) as f:
                text = f.read().decode("utf-8", "replace")
                out = json.loads(text)
                _answered(url)
                if cond and data is None and _CACHE_DIR[0]:
                    _cache_put(url, f.headers.get("ETag"), text)
                    COND[_host(url), "downloaded"] += 1
                return out
        except urllib.error.HTTPError as e:
            if e.code == 304 and held:
                # Nothing changed. Hand back what was kept - unless it will
                # not parse, in which case forget it and ask again plainly.
                _answered(url)
                try:
                    out = json.loads(held[1])
                except ValueError:
                    _cache_drop(url)
                    held = None
                    return req(url, data, timeout, retries, cond=False)
                COND[_host(url), "unchanged"] += 1
                return out
            _refused(url, e)
            # Build the enriched error BEFORE deciding to retry, so the
            # evidence survives either path.
            mit = None
            try:
                mit = e.headers.get(CF_MITIGATED)
            except Exception:
                pass
            if mit:
                e = urllib.error.HTTPError(
                    e.url, e.code, f"{e.reason} ({CF_MITIGATED}: {mit})",
                    e.headers, None)
            last = e
            if attempt < retries and retryable(e):
                time.sleep(1.0 * (attempt + 1))
            else:
                break
        except Exception as e:
            last = e
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
            else:
                break
    raise last


def get_text(url, timeout=25, accept_gzip=False):
    """Fetch a URL and decode it as text.

    `accept_gzip` is opt-in rather than always-on. It is worth about 6x on a
    whole-board feed - SuccessFactors' RMK job feed measures 9.16 MB plain and
    1.53 MB compressed, 13.3s down to 2.8s - but asking for it on all 400+
    tasks in a sweep would change the request every adapter makes, against
    boards that have proved fussy about headers before, to save nothing on
    pages measured in kilobytes. Turn it on where the payload is big.

    A server may ignore the header, so decompress on the response's say-so
    rather than on ours.
    """
    _guard(url)
    headers = dict(UA)
    if accept_gzip:
        headers["Accept-Encoding"] = "gzip"
    r = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as f:
            raw = f.read()
            if f.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
    except urllib.error.HTTPError as e:
        _refused(url, e)
        raise
    _answered(url)
    return raw.decode("utf-8", "replace")


# Public, unlike the rest of these: SuccessFactors needs tag removal without
# the space strip_html() inserts, so the regex itself is part of the interface.
TAG = re.compile(r"<[^>]+>")
_ENT = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'",
        "&nbsp;": " ", "&rsquo;": "'", "&ndash;": "-", "&mdash;": "-"}
_NUM_ENT = {"&#8211;": "-", "&#8212;": "-", "&#8217;": "'", "&#8216;": "'",
            "&#8220;": '"', "&#8221;": '"', "&#160;": " ", "&#8230;": "...",
            "&#x27;": "'", "&#x2019;": "'"}


# <script> and <style> bodies are not markup - the tag stripper turns them into
# prose. A Global Relay posting came back as 25,588 characters of Google Tag
# Manager config and IE11 polyfills with the words "Kubernetes",
# "responsibilities" and "qualifications" appearing exactly zero times; the real
# description started past character 20,000. Anything reading these blobs - the
# radar's skill scoring, gaps.py, tailor.py - was reading JavaScript.
_SCRIPT = re.compile(r"(?is)<(script|style|noscript|template)\b[^>]*>.*?</\1\s*>")
_COMMENT = re.compile(r"(?s)<!--.*?-->")


def drop_scripts(h):
    """HTML with script/style bodies and comments removed, markup intact.

    What you want when you are searching the page's own text for a phrase
    rather than extracting prose - verify_tracked looks for "no longer
    accepting applications", and a Google Tag Manager blob can contain
    anything.
    """
    return _COMMENT.sub(" ", _SCRIPT.sub(" ", h or ""))


def strip_html(h):
    if not h:
        return ""
    h = drop_scripts(h)
    t = TAG.sub(" ", h)
    for k, v in _ENT.items():
        t = t.replace(k, v)
    # Numeric entities survived this stripper until now, so WordPress REST
    # titles came through as "Business Analyst &#8211; Senior" - visible in the
    # tracker and in push notifications. _ENT deliberately folds dashes and
    # quotes to ASCII, so fold the numeric spellings the same way rather than
    # letting html_unescape turn them into real en-dashes, then unescape
    # whatever is left (&amp;#x27;, &hellip;, named entities not in _ENT).
    for k, v in _NUM_ENT.items():
        t = t.replace(k, v)
    if "&" in t:
        t = html_unescape(t)
    return re.sub(r"\s+", " ", t)


def days_ago(iso):
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return max(0, (datetime.now(timezone.utc) - d).days)
    except Exception:
        return None


def job(src, company, title, loc, url, posted=None, age=None, blob="", hyd=None,
        updated=None):
    """`posted` is true publication. `updated` is last-modified where the
    platform exposes it - an old req edited recently often means the recruiter
    is actively working it, which a publication date alone does not show."""
    return dict(source=src, company=company, title=title, location=loc or "",
                url=url, posted=posted or "", age=age, blob=blob, hyd=hyd,
                updated=updated or "", offices=[])


# posted_date arrives as "September 25, 2026", and sometimes space-padded to a
# fixed width - "September  1, 2026". strptime("%B %d, %Y") would read it, but
# %B is locale-dependent and cron runs with a minimal environment where LC_TIME
# is not guaranteed to be English, so the date would silently become None on
# exactly the runs that matter. Map the months by hand instead.
_MONTHS = {m: i for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"), 1)}
_DATE = re.compile(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})")


def long_date(s):
    """"September 25, 2026" -> "2026-09-25". days_ago() needs ISO."""
    m = _DATE.search(s or "")
    if not m:
        return ""
    mon = _MONTHS.get(m.group(1).lower())
    return f"{int(m.group(3)):04d}-{mon:02d}-{int(m.group(2)):02d}" if mon else ""
