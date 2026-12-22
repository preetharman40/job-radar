#!/usr/bin/env python3
"""
board_health.py - catch boards that quietly stopped returning jobs.

The JSON adapters fail loudly: a dead Greenhouse token 404s and the sweep
reports it. The HTML-parsing ones do not. If Phenom, SuccessFactors, Jobvite or
the generic scraper meets a redesigned page, the parser matches nothing, the
adapter returns an empty list, and the sweep reports success. A board can stop
working for weeks without a single error.

This records how many jobs each board returns, and alerts when one that used to
produce drops to zero.

It also triages the boards that fail to FETCH, which is a different fault with
a different remedy: a 404 means the token is dead and the board should be
repointed or pruned, while a 429 means the board is fine and is refusing us.
Those two were reported as one list under one instruction until 2026-11-18 -
see TRIAGE below for what that nearly cost.

    python3 board_health.py              # record a sample, report regressions
    python3 board_health.py --report     # show history, record nothing
    python3 board_health.py --notify     # push regressions to ntfy

Standard library only.
"""

import argparse
import collections
import concurrent.futures as cf
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import adapters  # noqa: E402
import fetchcore  # noqa: E402
import job_radar as jr  # noqa: E402

# How many consecutive zero samples before it counts as a regression. One zero
# could be a blip; three in a row on a board with history is a broken parser.
ZEROES_BEFORE_ALERT = 3
# sample()'s "error" for a board that was not asked because its host had
# asked for quiet. Never counted as an error.
NOT_ASKED = "not asked"
# A board whose best-ever count was 1 or 2 going quiet is a small employer with
# nothing open, not a broken adapter. Alerting on those teaches you to ignore
# the monitor - 35 of the tracked boards have a best_count of 1-2, so each would
# eventually fire the same false alarm. greenhouse/community (Rome Community
# Partners: one posting, never produced a match) was the first to do it.
MIN_BEST_TO_ALERT = 3
# A deleted board token 404s forever. Three strikes is enough to tell that from
# a transient network failure.
ERRORS_BEFORE_ALERT = 3
DICT_SRC = ("workday", "phenom", "successfactors", "oracle", "jobvite", "html")

# TRIAGE. A fetch error's status code is the difference between "prune this
# board" and "leave it alone", and until 2026-11-18 this threw it away:
# sample() recorded only type(e).__name__, so a deleted token and a throttled
# one both read "HTTPError" and landed in ONE list under ONE instruction -
# "the token is probably gone, prune them".
#
# On the morning of 2026-11-18 that list was 31 boards. Twenty-nine were
# Workday tenants being refused by Cloudflare during an IP-wide throttle, and
# RBC, BMO, TD Bank and CIBC each still held last_count=300 - their cap. Their
# tokens were perfect. Acting on the advice would have deleted the four best
# boards on the radar because a third party was rate-limiting us, and the
# printed list was capped at 12 so it did not even show that they were all one
# platform. A monitor that names the wrong remedy is worse than a silent one,
# because it is actionable.
GONE_CODES = (404, 410)            # the token is dead - repoint or prune
REFUSED_CODES = (403, 429, 503)    # the board is there and is refusing us

# Cloudflare's own word for "I served a bot challenge", which it delivers with
# status 429. fetchcore.req puts the header into the exception message, so the
# distinction survives all the way to here.
CHALLENGE_MARK = "cf-mitigated"


def classify(err, code):
    """-> "gone" | "challenged" | "refused" | "unclear" for one failed sample.

    Keyed on the status code, and NOT on last_count, deliberately. A healthy
    last_count is tempting as a "this worked yesterday, so it cannot be dead"
    signal, and it is wrong in exactly the case that matters most: an ATS
    migration leaves the old board 404ing the day after it served 22 postings,
    which is precisely how greenhouse/mindbody read on the morning it was
    found. The code is the platform's own answer about itself and needs no
    corroboration.

    BoardGone is grouped with the 404s because it means the same thing on a
    platform that reports a missing board inside an HTTP 200 - see its
    docstring in fetchcore.

    Anything with no status - a timeout, a DNS failure, a truncated body -
    is "unclear" and gets a message that says to look rather than to act.

    "challenged" was split out of "refused" on 2026-11-21. Both are refusals
    and neither is a dead token, but their remedies are opposites: a throttle
    is answered by slowing down, and a bot challenge is not answered at all.
    For six days the 429s on 50 Workday tenants read as a throttle and the
    alert said to lower WD_TENANT_BURST; a single isolated request then came
    back `cf-mitigated: challenge`, which proves pacing is the wrong lever -
    there was nothing to pace. Telling the reader to slow down in that case is
    the same class of mistake as telling them to prune a board that is merely
    being throttled.
    """
    if err == "BoardGone" or code in GONE_CODES:
        return "gone"
    if CHALLENGE_MARK in (err or ""):
        return "challenged"
    if code in REFUSED_CODES:
        return "refused"
    return "unclear"


# What to print for each bucket: the headline, and the remedy. The remedy is
# the part that was wrong before, so it is written here next to the condition
# it belongs to rather than in one shared sentence.
TRIAGE_MSG = {
    "gone":    ("the token is gone (404/410)", "repoint or prune them"),
    "challenged": ("the board served a BOT CHALLENGE (cf-mitigated), "
                   "the tokens are fine",
                   "do NOT prune and do NOT re-pace - pacing cannot clear a "
                   "challenge; cut the footprint with _cadence or drop them"),
    "refused": ("the board is REFUSING us (403/429/503), the tokens are fine",
                "do NOT prune - wait out the throttle or slow the lane down"),
    "unclear": ("failing for an unclear reason - no HTTP status",
                "look before acting"),
}


def db():
    c = sqlite3.connect(jr.DB, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    # `errors` belongs in this CREATE. It was added to the live table by hand
    # when the error-counting path was written and never added here, so on any
    # database this statement actually creates - a fresh checkout, a restored
    # backup, a test fixture - the very next query died with "no such column:
    # errors". The live DB had the column, so nothing ever noticed; it was
    # found by pointing a test at a temp database on 2026-11-18.
    c.execute("CREATE TABLE IF NOT EXISTS board_health("
              "board TEXT PRIMARY KEY, platform TEXT, last_count INTEGER, "
              "best_count INTEGER, zeroes INTEGER DEFAULT 0, checked TEXT, "
              "errors INTEGER DEFAULT 0)")
    # IF NOT EXISTS does nothing to a table that already exists, so a database
    # created before the column was invented still needs it adding. Idempotent:
    # a duplicate-column error is the success case on every later run.
    try:
        c.execute("ALTER TABLE board_health ADD COLUMN errors INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    return c


def sample(task):
    src, tok, fn = task
    name = tok.get("name", str(tok)) if isinstance(tok, dict) else tok
    try:
        # Probe query-driven platforms with an EMPTY query, never a keyword.
        # "engineer" made small tenants look dead: WCB Alberta returns 7 jobs
        # but none of its titles contain the word, so health read 0 and would
        # have alerted on a board that was working perfectly. An empty query
        # asks the only question health cares about - is anything coming back -
        # and measured no slower on the largest tenants.
        if src == "workday":
            n = len(fn({**tok, "_query": ""}))
        elif src == "successfactors":
            n = len(fn({**tok, "_query": ""}))
        elif src == "oracle":
            n = len(fn({**tok, "_query": ""}))
        elif src == "jobvite":
            n = len(fn({**tok, "_query": ""}))
        else:
            n = len(fn(tok))
        return src, name, n, None, None
    except fetchcore.BackingOff as e:
        # The host asked for quiet and was not asked. That says nothing about
        # this board, so it must not walk its error counter toward a "dead
        # board" alert: main() leaves a NOT_ASKED row exactly as it found it.
        return src, name, None, NOT_ASKED, None
    except Exception as e:
        # Keep the STATUS CODE, not just the exception class. See TRIAGE below
        # for the morning this cost - "HTTPError" is the same string for a
        # deleted token and a rate-limited one, and the two need opposite
        # remedies. urllib puts the status on HTTPError.code; everything else
        # (URLError, timeout, JSONDecodeError, BoardGone) has no code and is
        # identified by name.
        code = getattr(e, "code", None)
        if not isinstance(code, int):
            code = None
        err = f"HTTP {code}" if code else type(e).__name__
        # Carry Cloudflare's mitigation through, so classify() can tell a bot
        # challenge from a throttle. Without this both are "HTTP 429" and get
        # the remedy for the wrong one.
        if CHALLENGE_MARK in str(e):
            err = f"{err} {CHALLENGE_MARK}"
        return src, name, None, err, code


# Hours without a full sweep before board_health calls the poller dead. See the
# reasoning where it is used: 11h is normal at 06:50, so 20h means an evening
# of sweeps never happened.
STALE_SWEEP_HOURS = 20


# The most rows a prune will remove in one go. A handful of boards are dropped
# at a time; a targets.json that has lost half its contents is a broken file,
# and that must not take months of best_count history with it.
PRUNE_LIMIT = 25


def configured(tg):
    """Every board key targets.json currently asks for, paused or not."""
    return {f"{src}/{tok.get('name', str(tok)) if isinstance(tok, dict) else tok}"
            for src in adapters.ADAPTERS for tok in tg.get(src, [])}


def prune(conn, tg):
    """Forget boards that are no longer in targets.json.

    Rows were only ever added. A board removed from the config kept its last
    row for good, and its last row is usually an error - that is why it was
    removed. On 2026-12-19 the morning check listed eight boards as not
    answering; seven had been taken out three days earlier, and the selftest's
    dark-platform fraction was counting them too.

    Returns the keys removed. Removes nothing if the answer looks like a
    damaged config rather than a tidy-up.
    """
    want = configured(tg)
    have = [b for (b,) in conn.execute("SELECT board FROM board_health")]
    gone = sorted(b for b in have if b not in want)
    if not gone:
        return []
    if not want or len(gone) > PRUNE_LIMIT:
        print(f"  !! {len(gone)} of {len(have)} health rows are for boards not "
              f"in targets.json - too many to be a tidy-up, nothing removed")
        return []

    def _go():
        conn.executemany("DELETE FROM board_health WHERE board=?",
                         [(b,) for b in gone])
    if not jr.db_write(conn, _go, label="board_health-prune"):
        print("  !! could not prune board_health - database stayed locked")
        return []
    print(f"  forgot {len(gone)} board(s) no longer in targets.json: "
          + ", ".join(gone))
    return gone


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prune", action="store_true",
                    help="only forget boards no longer in targets.json")
    ap.add_argument("--report", action="store_true", help="show history, record nothing")
    ap.add_argument("--notify", action="store_true", help="push regressions to ntfy")
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()

    conn = db()
    if a.report:
        rows = list(conn.execute(
            "SELECT board, platform, last_count, best_count, zeroes, checked "
            "FROM board_health ORDER BY zeroes DESC, best_count DESC"))
        print(f"  {'board':24}{'platform':16}{'last':>6}{'best':>6}{'zeroes':>8}")
        for b, p, last, best, z, _ in rows[:40]:
            flag = "  <-- REGRESSED" if z >= ZEROES_BEFORE_ALERT else ""
            print(f"  {b[:24]:24}{p:16}{last if last is not None else '?':>6}"
                  f"{best:>6}{z:>8}{flag}")
        print(f"\n  {len(rows)} boards tracked")
        return 0

    tg = json.load(open(jr.TARGETS))
    prune(conn, tg)
    if a.prune:
        return 0
    # Honour a platform pause. Without this the health lane keeps probing a
    # platform the sweep has stopped touching, which costs the traffic the
    # pause exists to stop AND walks its error counter up toward an alert
    # about a board nobody is polling. See paused_sources in job_radar.
    paused, pause_problems = jr.paused_sources(tg)
    for p in pause_problems:
        print(f"  !! _paused is malformed - {p}")
    tasks = [(src, tok, fn) for src, fn in adapters.ADAPTERS.items()
             if src not in paused
             for tok in tg.get(src, [])]
    if paused:
        for src in sorted(paused):
            print(f"  -- {src} PAUSED until {paused[src]} - "
                  f"{len(tg.get(src, []))} boards not sampled")
    with cf.ThreadPoolExecutor(a.workers) as ex:
        results = list(ex.map(sample, tasks))

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prior = {b: (best, z) for b, best, z in
             conn.execute("SELECT board, best_count, zeroes FROM board_health")}
    regressed, broken, new_zero = [], [], 0
    prior_err = {b: e for b, e in
                 conn.execute("SELECT board, COALESCE(errors,0) FROM board_health")}
    pend_err, pend_ok = [], []
    not_asked = collections.Counter()
    for src, name, n, err, code in results:
        key = f"{src}/{name}"
        best, zeroes = prior.get(key, (0, 0))
        if n is None and err == NOT_ASKED:
            not_asked[src] += 1
            continue
        if n is None:
            # A fetch error used to `continue` - deliberately, so one network
            # blip could not look like a dead parser. But a board whose token
            # has been deleted answers 404 forever, and `continue` meant it was
            # never counted, never alerted, and silently polled for weeks. Four
            # Greenhouse boards (amplitude, civicplus, enthought, linkedin) sat
            # 404ing and were only found by reading the sweep's footer by hand.
            # Count consecutive errors instead and alert once it is clearly not
            # a blip. A single bad run still resets on the next success.
            errs = prior_err.get(key, 0) + 1
            if errs >= ERRORS_BEFORE_ALERT:
                broken.append((key, err or "fetch error", errs,
                               classify(err, code)))
            pend_err.append((key, src, 0, best, zeroes, now, errs))
            continue
        if n > 0:
            best, zeroes = max(best, n), 0
        else:
            zeroes += 1
            new_zero += 1
            if best >= MIN_BEST_TO_ALERT and zeroes >= ZEROES_BEFORE_ALERT:
                regressed.append((key, best, zeroes))
        # Name the columns. A bare VALUES(...) broke the moment `errors` was
        # added to the table.
        pend_ok.append((key, src, n, best, zeroes, now))

    # Collected during the loop and written once here so the write can be
    # retried on a lock. The other order - execute inside the loop, commit at
    # the end - cannot be retried at all, because db_write rolls back before
    # retrying and that would discard every row the loop had queued. This
    # samples every board in targets.json before it writes, so a blocked
    # commit used to throw the whole sample away.
    def _save():
        if pend_err:
            conn.executemany(
                "INSERT INTO board_health(board,platform,last_count,"
                "best_count,zeroes,checked,errors) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(board) DO UPDATE SET errors=excluded.errors,"
                "checked=excluded.checked", pend_err)
        if pend_ok:
            conn.executemany(
                "INSERT INTO board_health"
                "(board,platform,last_count,best_count,zeroes,checked,errors) "
                "VALUES(?,?,?,?,?,?,0) "
                "ON CONFLICT(board) DO UPDATE SET last_count=excluded.last_count,"
                "best_count=excluded.best_count, zeroes=excluded.zeroes,"
                "checked=excluded.checked, errors=0", pend_ok)
    if not jr.db_write(conn, _save, label="board_health"):
        print("  !! board_health could not save - database stayed locked")

    n_err = sum(1 for r in results if r[2] is None and r[3] != NOT_ASKED)
    for src in sorted(not_asked):
        print(f"  -- {src}: {not_asked[src]} boards NOT sampled - the host "
              f"asked for quiet (see the sweep footer). Their counters are "
              f"unchanged.")
    print(f"  sampled {len(results) - sum(not_asked.values())} boards · "
          f"{n_err} fetch errors · "
          f"{new_zero} returned zero · "
          f"{len(regressed)} regressed")
    for key, best, z in regressed:
        print(f"  !! REGRESSED {key} - used to return {best}, now 0 "
              f"for {z} consecutive checks")
    for bucket in ("gone", "challenged", "refused", "unclear"):
        rows = [r for r in broken if r[3] == bucket]
        if not rows:
            continue
        what, remedy = TRIAGE_MSG[bucket]
        print(f"  !! {len(rows)} board(s) failing to fetch for "
              f"{ERRORS_BEFORE_ALERT}+ consecutive checks - {what} - {remedy}:")
        # The platform breakdown is one line and it is the most useful line in
        # the block. On 2026-11-18 the list was 31 boards printed 12 at a time,
        # which hid the single fact that mattered - 29 of them were the same
        # platform, so this was one upstream problem and not 31 dead tokens.
        by_src = {}
        for k, _, _, _ in rows:
            by_src[k.split("/", 1)[0]] = by_src.get(k.split("/", 1)[0], 0) + 1
        if len(by_src) > 1 or len(rows) > 1:
            print("       by platform: " + ", ".join(
                f"{p} x{c}" for p, c in sorted(by_src.items(),
                                               key=lambda kv: -kv[1])))
        # A refused bucket is one upstream fault, so a long roster adds
        # nothing; a gone bucket is a to-do list and every line is an action.
        cap = 12 if bucket == "gone" else 6
        for k, e, n, _ in rows[:cap]:
            print(f"     {k:34} {e} (x{n})")
        if len(rows) > cap:
            print(f"     ... and {len(rows) - cap} more")

    # Did the poller actually RUN? cronwrap.sh catches a lane that fails, but
    # nothing catches a lane that never started - a crashed cron daemon, a
    # machine that was asleep, a syntax error in a .sh that makes cron give up
    # silently. Those produce no exit code to react to, and the symptom is the
    # worst kind: the radar looks fine and quietly shows yesterday's jobs.
    #
    # This runs at 06:50, before the lanes start at 07:00, so the newest sweep
    # should be from about 19:41 the previous evening - roughly 11 hours. 20
    # hours means a full evening of sweeps is missing. Measured over the 31
    # days to 2026-10-27 the daily lane recorded 26 sweeps every single day, so
    # a gap this size is a real outage and not normal variance.
    stale_hours = None
    # `sweeps` is created by job_radar, so on a database where the poller has
    # never run this raised "no such table" and killed the run - on the one
    # install where the message three lines down ("has the poller run?") is the
    # correct answer and the whole point of this block.
    try:
        last = conn.execute("SELECT MAX(ts) FROM sweeps").fetchone()[0]
    except sqlite3.OperationalError:
        last = None
    if last:
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(last)
            stale_hours = age.total_seconds() / 3600.0
        except Exception:
            stale_hours = None
    if stale_hours is None:
        print("  !! no sweep has ever been recorded - has the poller run?")
    elif stale_hours > STALE_SWEEP_HOURS:
        print(f"  !! LAST FULL SWEEP WAS {stale_hours:.1f}h AGO "
              f"(expected under {STALE_SWEEP_HOURS}h) - the poller is not running")
    else:
        print(f"  last full sweep {stale_hours:.1f}h ago")

    stale = stale_hours is None or stale_hours > STALE_SWEEP_HOURS
    if (regressed or broken or stale) and a.notify:
        topic = jr.ntfy_topic()
        if topic:
            lines = [f"{k} (was {b})" for k, b, _ in regressed[:6]]
            lines += [f"{k} ERR {e}" for k, e, _, _ in broken[:6]]
            what = []
            if stale:
                hrs = "never" if stale_hours is None else f"{stale_hours:.0f}h ago"
                what.append(f"POLLER NOT RUNNING (last sweep {hrs})")
                lines.insert(0, f"last sweep {hrs}")
            if regressed:
                what.append(f"{len(regressed)} stopped returning jobs")
            # "31 failing to fetch" was true and useless: it read as 31 dead
            # boards when it was one throttle plus two real ones, and the
            # notification is the only part of this most mornings.
            for bucket, label in (("gone", "tokens gone"),
                                  ("challenged", "boards bot-challenged"),
                                  ("refused", "boards refusing us"),
                                  ("unclear", "failing, cause unclear")):
                k = sum(1 for r in broken if r[3] == bucket)
                if k:
                    what.append(f"{k} {label}")
            jr.notify([{"score": 0, "title": "board health: " + ", ".join(what),
                        "company": "board health",
                        "location": "; ".join(lines)[:60], "age": None,
                        "kw": [], "family": "devops", "url": ""}], topic)
    return 0


if __name__ == "__main__":
    # Honour a wait the sweep was given, and tell the sweep about one given
    # here. From the command line only - see job_radar.share_http_state.
    fetchcore.share_backoff(jr.BACKOFF_FILE)
    sys.exit(main())
