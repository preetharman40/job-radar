#!/usr/bin/env python3
"""
reposts.py - is this mailed job one you already have under another link?

LinkedIn gives a reposted job a NEW number. Every duplicate check the mail lane
had was by link, so a repost looked new each time: it buzzed the phone and took
another tracker row. The tracker's own guard (find_tracker_dupe) could not help,
because it lets a same-source repeat through on purpose - one ATS board listing
a title twice is two reqs - and a LinkedIn repost is exactly a same-source
repeat. Measured on 2026-12-20, before that day's clean-up: 249 of the 542
tracker rows came from LinkedIn mail, and 41 of them were a second or third
copy of a company and title already there.

Deleting a row did not help either. The web app remembered the deleted LINK, so
the job came straight back under its next number.

So a job is also known by what it is: employer, title and location. Three
things are compared, all before the phone is pushed:

  * the rows in the tracker,
  * the jobs deleted from it (table `dismissed_job`, written at delete time),
  * the other rows of the same run.

A match is never dropped. It stays in the digest, flagged with what it matched,
and is held out of the push and the tracker only.

The price is stated rather than hidden: an employer that really opens a second
req with the same title in the same place is held back as a repost of the
first. It is still listed, and both memories let go after DAYS days, so a title
that returns after two months is treated as a new opening.

Rows deleted before 2026-12-20 were remembered by link alone. To add what a
tracker backup still knows about them (dry run unless --apply):
    python3 reposts.py --backfill backups/applications.md.<stamp>.bak --apply
"""
import argparse
import os
import sqlite3
import sys
from datetime import date, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import job_radar as jr  # noqa: E402

__all__ = ["DAYS", "job_key", "same_place", "same_job", "ensure", "remember",
           "deleted", "tracked", "known", "find", "describe", "merge_run",
           "backfill", "main"]

# How long a tracked or deleted job goes on claiming its reposts.
DAYS = 60


def job_key(j):
    """(employer, title) folded for comparison, or None if either is missing.

    None means "too little to match on", and a row like that is never called a
    repost of anything. It matters for mail that names no employer: the tracker
    files those under the SOURCE ("Linkedin.com"), and matching on that would
    merge every unnamed job with the same title.
    """
    co = jr.dupe_norm(jr.pretty_company(j.get("company")))
    ti = jr.dupe_norm(j.get("title"))
    return (co, ti) if co and ti else None


def same_place(a, b):
    """Do two location strings FROM THE SAME PUBLISHER name the same place?

    Stricter than job_radar.loc_compatible, which lets a vague "Canada" stand
    for any city. That is right between two publishers, who describe one req
    differently. One publisher describes it the same way every time, so here
    "Canada" against "Toronto, ON" is two jobs - an employer with a remote req
    and a Toronto req under one title is common, and merging them would hide
    one.
    """
    na, nb = jr.dupe_norm(a), jr.dupe_norm(b)
    if na == nb:
        return True
    if na in jr.TRACK_VAGUE_LOC or nb in jr.TRACK_VAGUE_LOC:
        return False
    ta, tb = set(na.split()), set(nb.split())
    return ta <= tb or tb <= ta


def same_job(a, b):
    """Same employer, same title, and a location that agrees."""
    ka = job_key(a)
    if ka is None or ka != job_key(b):
        return False
    if jr.dupe_norm(a.get("source")) == jr.dupe_norm(b.get("source")):
        return same_place(a.get("location"), b.get("location"))
    return jr.loc_compatible(a.get("location"), b.get("location"))


def ensure(c):
    c.execute(jr.DISMISSED_JOB_DDL)


def remember(c, row, at):
    """Record what a deleted job WAS, not only its link. True if recorded."""
    if not row or not row.get("url") or job_key(row) is None:
        return False
    ensure(c)
    c.execute("INSERT OR REPLACE INTO dismissed_job VALUES(?,?,?,?,?,?)",
              (row["url"], row.get("company") or "", row.get("title") or "",
               row.get("location") or "", row.get("source") or "", at))
    return True


def _day(s):
    try:
        return date.fromisoformat(str(s or "")[:10])
    except ValueError:
        return None


def _within(day, today, days):
    return not days or (today - day).days <= days


def deleted(c, today, days=DAYS):
    """Deleted jobs still inside the window, newest first.

    A row whose date cannot be read is left out: it cannot be shown to be
    recent, and wrongly pushing a repost costs one buzz where wrongly holding
    a job back costs the job.
    """
    try:
        got = c.execute("SELECT url, company, title, location, source, at "
                        "FROM dismissed_job ORDER BY at DESC").fetchall()
    except sqlite3.Error:
        return []
    out = []
    for url, co, ti, loc, src, at in got:
        d = _day(at)
        if d is not None and _within(d, today, days):
            out.append({"url": url, "company": co, "title": ti,
                        "location": loc, "source": src, "at": d.isoformat()})
    return out


def tracked(body, today, days=DAYS, dismissed=(), closed=()):
    """Tracker rows that still claim their reposts.

    The same "active" rule append_to_tracker uses - a rejected row, or one
    whose posting was found gone, has let go - and the same window as deleted
    jobs. A row with no Found date keeps its claim: it is sitting in the
    tracker in plain sight, and a second row for it is the duplicate this
    exists to stop.
    """
    out = []
    for r in jr.parse_tracker_rows(body):
        if not jr.tracker_row_active(r, dismissed, closed):
            continue
        d = _day(r.get("found"))
        if d is None or _within(d, today, days):
            out.append(r)
    return out


def known(c, tracker_path, today, days=DAYS):
    """(tracker rows, deleted jobs) to compare a mailed job against."""
    try:
        with open(tracker_path, encoding="utf-8") as fh:
            body = fh.read()
    except OSError:
        body = ""
    gone, closed = set(), set()
    try:
        gone = {u for (u,) in c.execute("SELECT url FROM dismissed")}
        closed = {u for (u,) in c.execute(
            "SELECT url FROM tracked_live WHERE state IN ('gone', 'stale')")}
    except sqlite3.Error:
        pass
    return tracked(body, today, days, gone, closed), deleted(c, today, days)


def find(cand, tracker_rows, deleted_rows):
    """What `cand` is a repost of, or None.

    {"kind": "tracker", "num": N, "status": ...} or
    {"kind": "deleted", "at": "YYYY-MM-DD"}. The tracker is asked first: a row
    you can open says more than a date.
    """
    if job_key(cand) is None:
        return None
    for r in tracker_rows:
        if same_job(cand, r):
            return {"kind": "tracker", "num": r["num"],
                    "status": r.get("status") or ""}
    for r in deleted_rows:
        if same_job(cand, r):
            return {"kind": "deleted", "at": r["at"]}
    return None


def describe(hit):
    """The digest's words for a repost."""
    if hit["kind"] == "tracker":
        did = (" — you already applied"
               if hit.get("status", "").lower() == "applied" else "")
        return (f"repost of row #{hit['num']} in your tracker{did} — "
                f"new link, not pushed or added again")
    return (f"repost of a job you deleted on {hit['at']} — "
            f"not pushed or added again")


def merge_run(rows):
    """Mark the extra copies of one job inside a single run.

    The best-scoring copy is kept and every other gets r["same_as"] = the kept
    copy's URL. Pass only rows that would otherwise be pushed: then every row
    marked here has a twin that IS pushed, and nothing can be lost to it.
    Returns the rows that were marked.
    """
    kept, marked = [], []
    for r in sorted(rows, key=lambda r: -r["score"]):
        twin = next((k for k in kept if same_job(r, k)), None)
        if twin is None:
            kept.append(r)
        else:
            r["same_as"] = twin["url"]
            marked.append(r)
    return marked


def backfill(c, backup_body, tracker_body, apply=False):
    """Remember deleted jobs from a tracker backup. Returns (found, added).

    Only rows that are in `dismissed` (so they were deliberately deleted), are
    not in the tracker now, and are not remembered yet. Each keeps the date it
    was deleted on, so the window runs from the delete and not from today.
    """
    ensure(c)
    when = dict(c.execute("SELECT url, at FROM dismissed"))
    have = {u for (u,) in c.execute("SELECT url FROM dismissed_job")}
    here = {r["url"] for r in jr.parse_tracker_rows(tracker_body)}
    found = added = 0
    for r in jr.parse_tracker_rows(backup_body):
        u = r["url"]
        if not u or u not in when or u in here or u in have:
            continue
        if job_key(r) is None:
            continue
        found += 1
        if apply and remember(c, r, when[u]):
            have.add(u)
            added += 1
    if apply:
        c.commit()
    return found, added


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[2])
    ap.add_argument("--backfill", metavar="TRACKER_BACKUP",
                    help="remember the deleted jobs this backup still lists")
    ap.add_argument("--apply", action="store_true",
                    help="write them (default is a dry run)")
    a = ap.parse_args()
    c = sqlite3.connect(jr.DB, timeout=30)
    ensure(c)
    c.commit()
    if a.backfill:
        with open(a.backfill, encoding="utf-8") as fh:
            old = fh.read()
        try:
            with open(jr.TRACKER, encoding="utf-8") as fh:
                now = fh.read()
        except OSError:
            now = ""
        found, added = backfill(c, old, now, a.apply)
        print(f"  {found} deleted job(s) in that backup are not remembered "
              f"yet; {added} added"
              + ("" if a.apply else " (dry run - pass --apply to write)"))
        return 0
    today = datetime.now().date()
    total = c.execute("SELECT COUNT(*) FROM dismissed_job").fetchone()[0]
    live = len(deleted(c, today))
    print(f"  deleted jobs remembered: {total} "
          f"({live} inside the {DAYS}-day window)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
