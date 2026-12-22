#!/usr/bin/env python3
"""
pending.py - postings whose description could not be fetched yet.

Found on 2026-12-17 through BMO's "AI & Agentic Platform DevOps Engineer". The
radar read its title on 2026-12-11, the description request failed, hydrate()
swallowed the error, and the posting was scored on its title alone: 14 against
a threshold of 15. It was then claimed in `seen`, so nothing ever tried again.
With its description it scores 82. It was not a one-off: 12 of the 16 new
Workday postings since 2026-12-07 had gone the same way.

So a posting with no description is HELD here instead of being claimed, and
retried whenever its platform is polled. If HOLD_HOURS and MIN_TRIES both pass
without an answer it is filed anyway, past the score threshold and labelled:
a title-only score is not evidence that a job is a poor match.

Run it to see what is waiting:
    python3 pending.py
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

__all__ = ["HOLD_HOURS", "MIN_TRIES", "STUCK_HOURS", "ensure", "load", "due",
           "revive", "is_closed", "hold", "release", "stuck", "main"]

HERE = os.path.dirname(os.path.abspath(__file__))

# A day, because Workday is polled 8 times a day and a single request gets
# through about 40% of the time. MIN_TRIES covers the day the VM was off: the
# clock alone would expire a posting nobody had really retried.
HOLD_HOURS = 24
MIN_TRIES = 4
# Past this the release rule itself is broken, and morning_check says so. It
# leaves room for an outage plus the tries still owed after it.
STUCK_HOURS = 72

# Set while a sweep runs; meaningless in the next one.
TRANSIENT = ("no_jd", "closed", "revived", "held_days", "force",
             "score", "kw", "level")


def ensure(c):
    c.execute("CREATE TABLE IF NOT EXISTS pending_jd("
              "url TEXT PRIMARY KEY, title TEXT, company TEXT, platform TEXT, "
              "payload TEXT, found TEXT, first_miss TEXT, last_try TEXT, "
              "tries INTEGER, reason TEXT)")


def _hours(a, b):
    return (datetime.fromisoformat(b)
            - datetime.fromisoformat(a)).total_seconds() / 3600


def load(path):
    """{url: row}. Empty on any failure: the postings stay held on disk and
    the next sweep picks them up, so a failed read costs time, not a job."""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return {}
    try:
        c.row_factory = sqlite3.Row
        return {r["url"]: dict(r) for r in c.execute("SELECT * FROM pending_jd")}
    except sqlite3.Error as e:
        if "no such table" not in str(e):
            print(f">> could not read pending_jd ({e})", file=sys.stderr)
        return {}
    finally:
        c.close()


def due(row, now):
    """Has it waited long enough to be filed without a description?

    `row` is the state BEFORE the attempt that has just failed, hence the +1.
    """
    return (row is not None and _hours(row["first_miss"], now) >= HOLD_HOURS
            and (row["tries"] or 0) + 1 >= MIN_TRIES)


def held_days(row, now):
    return max(0, int(_hours(row["found"], now) // 24))


def revive(row, now):
    """The pass-1 posting again, aged by the time it has spent waiting.

    Needed because a board read is partial: a challenged tenant answers some
    search terms and not others, so a held posting is often not in the list.
    """
    j = json.loads(row["payload"])
    if isinstance(j.get("hyd"), list):
        j["hyd"] = tuple(j["hyd"])          # JSON has no tuples
    if j.get("age") is not None:
        j["age"] += held_days(row, now)
    j["revived"] = True
    return j


def is_closed(e):
    """Does this error say the POSTING is gone, rather than refuse us?

    Workday answers 403 with errorCode S22 for a withdrawn requisition, and a
    plain 403 under load, so the code alone proves nothing - the same test
    verify_tracked applies.
    """
    code = getattr(e, "code", None)
    if code in (404, 410):
        return True
    if code != 403:
        return False
    try:
        body = json.loads(e.read(500).decode("utf-8", "replace"))
        return body.get("errorCode") == "S22"
    except Exception:
        return False


def hold(c, j, now):
    """Record one failed attempt. Never touches a posting already claimed."""
    payload = {k: v for k, v in j.items() if k not in TRANSIENT}
    c.execute(
        "INSERT INTO pending_jd SELECT ?,?,?,?,?,?,?,?,1,? "
        "WHERE NOT EXISTS (SELECT 1 FROM seen WHERE url=?) "
        "ON CONFLICT(url) DO UPDATE SET tries=tries+1, "
        "last_try=excluded.last_try, reason=excluded.reason",
        (j["url"], j["title"], j["company"], j["hyd"][0],
         json.dumps(payload, default=str), now, now, now,
         j.get("no_jd") or "", j["url"]))


def release(c, urls):
    c.executemany("DELETE FROM pending_jd WHERE url=?", [(u,) for u in urls])


def stuck(rows, now):
    return [r for r in rows.values()
            if _hours(r["first_miss"], now) > STUCK_HOURS]


def main():
    rows = load(os.path.join(HERE, "seen.sqlite3"))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not rows:
        print("  none - every posting found was scored on its description")
        return 0
    print(f"  {len(rows)} waiting; each is filed anyway after {HOLD_HOURS}h "
          f"and {MIN_TRIES} tries")
    for r in sorted(rows.values(), key=lambda r: r["first_miss"]):
        print(f"    {_hours(r['first_miss'], now):4.0f}h  {r['tries']} tries  "
              f"{r['title'][:52]} - {r['company']}")
    late = stuck(rows, now)
    if late:
        print(f"  !! {len(late)} held for more than {STUCK_HOURS}h - they "
              f"should have been filed by now")
    return int(bool(late))


if __name__ == "__main__":
    sys.exit(main())
