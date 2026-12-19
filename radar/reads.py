#!/usr/bin/env python3
"""
reads.py - when each board on a paced platform was last read, and how well.

Found on 2026-12-19 through the morning check's "13/59 Workday boards did NOT
answer". Two things were wrong with that line. It came from board_health, which
runs at 06:50 on weekdays, so on a Saturday afternoon it was Friday's news. And
"answered" was the wrong question: a Workday tenant behind Cloudflare's
challenge reports no error when ANY of its 13 search terms gets through, so a
board can look healthy for days on a fraction of its postings. Over three days
seven boards went 36 hours or more between reads with nothing saying so.

So every sweep that polls a paced platform writes down, per board, whether it
was read IN FULL, in part, or refused. Two things use it:

  * the sweep retries, once in each `retry_hours` hour, only the boards whose
    last attempt was not a full read. Boards that answered are left alone.
  * the morning check prints how long each board has gone without a full
    read, from the sweeps themselves, so it is never older than the last poll.

Run it to see the table:
    python3 reads.py
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

__all__ = ["FULL", "PART", "REFUSED", "LATE_HOURS", "ensure", "load",
           "workday_outcomes", "plain_outcomes", "record", "to_retry",
           "report", "main"]

HERE = os.path.dirname(os.path.abspath(__file__))

FULL, PART, REFUSED = "full", "part", "refused"

# The promise is that a posting is at most a day old when it reaches the mail
# digest. A board with no full read for longer than this may be breaking it.
LATE_HOURS = 24


def ensure(c):
    c.execute("CREATE TABLE IF NOT EXISTS board_reads("
              "board TEXT PRIMARY KEY, platform TEXT, last_try TEXT, "
              "last_any TEXT, last_full TEXT, detail TEXT)")


def load(path):
    """{board: row}. Empty on any failure: with nothing known there is nothing
    to retry, and the next slot poll reads every board anyway."""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            return {r["board"]: dict(r)
                    for r in c.execute("SELECT * FROM board_reads")}
        finally:
            c.close()
    except sqlite3.Error:
        return {}


def workday_outcomes(names, wd_reads, wd_terms, failed):
    """-> {name: (FULL | PART | REFUSED, detail)} for the tenants polled.

    FULL is one of two things: the empty-query read of the whole Canadian
    board, or - for a board too big to page - every keyword term answered,
    which is the most that board is ever read. A full read REFUSED that fell
    back to keywords is PART even when all 13 terms came back, because the
    keyword read is a strict subset of the full one (see fetch_workday).
    """
    how = {}
    for name, kind, why in wd_reads:
        how[name] = (kind, why)             # the last word on a tenant wins
    out = {}
    for name in names:
        if name in failed:
            out[name] = (REFUSED, "every request refused")
            continue
        kind, why = how.get(name, ("", ""))
        if kind == "full":
            out[name] = (FULL, why)
            continue
        got, asked = wd_terms.get(name, (0, 0))
        if kind == "keywords" and "too big" in why and asked and got == asked:
            out[name] = (FULL, f"all {asked} terms, {why}")
        elif kind == "keywords":
            out[name] = (PART, f"{got} of {asked} terms, {why}")
        else:
            # Polled, no error, and the adapter said nothing about how. Not
            # evidence of a full read, so it is not recorded as one.
            out[name] = (PART, "read, extent unknown")
    return out


def plain_outcomes(names, failed):
    """For a platform with one request per board: it answered or it did not."""
    return {n: ((REFUSED, "request refused") if n in failed else (FULL, ""))
            for n in names}


def record(conn, platform, outcomes, now):
    """Write one sweep's outcomes. `now` is an ISO-8601 UTC string."""
    ensure(conn)
    for name, (what, detail) in sorted(outcomes.items()):
        board = f"{platform}/{name}"
        conn.execute("INSERT OR IGNORE INTO board_reads(board, platform) "
                     "VALUES(?,?)", (board, platform))
        conn.execute("UPDATE board_reads SET last_try=?, detail=? "
                     "WHERE board=?", (now, f"{what}: {detail}".rstrip(": "),
                                       board))
        if what in (FULL, PART):
            conn.execute("UPDATE board_reads SET last_any=? WHERE board=?",
                         (now, board))
        if what == FULL:
            conn.execute("UPDATE board_reads SET last_full=? WHERE board=?",
                         (now, board))


def _when(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def to_retry(rows, platform, names, now=None):
    """-> the subset of `names` worth another try in this hour.

    A board is retried when its LAST attempt was not a full read, and it has
    not already been tried in this clock hour. The second half is what keeps
    the cost fixed: the daily lane runs at :07 and :37, and without it a
    retry hour would be two more attempts per board, not one.

    A board with no row has never been polled by a sweep that records, so
    there is nothing to retry; its next slot poll starts the record.
    """
    now = now or datetime.now().astimezone()
    hour = now.replace(minute=0, second=0, microsecond=0)
    again = set()
    for name in names:
        row = rows.get(f"{platform}/{name}")
        if not row or not row.get("last_try"):
            continue
        try:
            tried = _when(row["last_try"])
            full = _when(row["last_full"]) if row.get("last_full") else None
        except ValueError:
            continue                        # unreadable row: leave it alone
        if full is not None and full >= tried:
            continue                        # the last attempt read it in full
        if tried >= hour:
            continue                        # already tried this hour
        again.add(name)
    return again


def _age(s, now):
    if not s:
        return None
    try:
        return (now - _when(s)).total_seconds() / 3600
    except ValueError:
        return None


def _fmt(h):
    return "never" if h is None else f"{h:.0f}h ago" if h >= 1 else "<1h ago"


def report(rows, configured, now=None, late=LATE_HOURS):
    """-> lines for the morning check.

    `configured` is {platform: [board names]} for the paced platforms, so a
    board the sweep has never recorded is listed rather than left out.
    """
    now = now or datetime.now(timezone.utc)
    L = []
    for platform, names in sorted(configured.items()):
        ages = []
        for name in names:
            row = rows.get(f"{platform}/{name}") or {}
            ages.append((_age(row.get("last_full"), now),
                         _age(row.get("last_any"), now), name))
        if not any(f is not None or a is not None for f, a, _ in ages):
            L.append(f"  {platform}: no sweep has recorded a read yet "
                     f"({len(names)} boards) - the next poll starts the record")
            continue
        ok = [x for x in ages if x[0] is not None and x[0] <= late]
        behind = sorted((x for x in ages if x not in ok),
                        key=lambda x: (-(x[0] if x[0] is not None else 1e9),
                                       x[2]))
        L.append(f"  {platform}: {len(ok)} of {len(names)} boards read in "
                 f"full in the last {late}h")
        if behind:
            L.append(f"  not read in full for over {late}h "
                     f"(postings there may be reaching you late):")
            for full, anyr, name in behind:
                L.append(f"    {name:28} in full {_fmt(full):>8}   "
                         f"in part {_fmt(anyr):>8}")
    return L


def main():
    sys.path.insert(0, HERE)
    import job_radar as jr
    tg = json.load(open(jr.TARGETS))
    paced = [k for k in (tg.get(jr.PACE_KEY) or {}) if not k.startswith("_")]
    configured = {p: [t["name"] if isinstance(t, dict) else t
                      for t in tg.get(p, [])] for p in paced}
    if not configured:
        print("  no platform is on a reduced cadence, nothing to report")
        return 0
    for line in report(load(os.path.join(HERE, "seen.sqlite3")), configured):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
