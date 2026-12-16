#!/usr/bin/env python3
"""
logq.py - ask questions of the radar's run history.

Every lane goes through cronwrap.sh, which appends one JSON record per run to
events.jsonl. This reads that file so the questions you actually have after a
quiet failure are one command instead of an afternoon of grepping:

    python3 logq.py                  # last 24h per lane + failures + gaps
    python3 logq.py --days 7         # wider window
    python3 logq.py --lane daily     # one lane's history and trend
    python3 logq.py --failures       # every failure, with its captured tail
    python3 logq.py --gaps           # runs that should have happened and did not

Why it exists: the prose logs cannot answer "when did this lane last succeed",
"which run did the 429s start in", or "did it run at all on the 14th" without
regex archaeology - and doing that archaeology by hand produced three wrong
conclusions in ratecheck.py alone.

Standard library only.
"""
import argparse
import collections
import glob
import gzip
import json
import os
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
EVENTS = os.path.join(HERE, "events.jsonl")

# How often each lane is supposed to run, for --gaps. Taken from the crontab;
# if you change the schedule, change this, because a gap check that does not
# know the schedule cannot tell "did not run" from "was not due".
# The third field is the hours of the day the lane runs between, or None for a
# lane that fires once per day or less. It exists because the cadence alone
# cannot say how stale a lane is allowed to look: a lane that only runs 08-18
# is legitimately 14h old at 08:00, and judging it against its 1h cadence
# called it overdue every single morning.
CADENCE = {
    "fast":      ("every 5 min, 07-19", 5 / 60, (7, 19)),
    "daily":     (":07 and :37, 07-19", 0.5, (7, 19)),
    "verify":    (":25, 08-18", 1.0, (8, 18)),
    "health":    ("06:50 Mon-Fri", 24.0, None),
    "inbox":     ("19:52 daily", 24.0, None),
    "backup":    ("18:40 daily", 24.0, None),
    "ratecheck": ("07:40 Mondays", 168.0, None),
    "prune":     ("03:40 Sundays", 168.0, None),
    "refresh":   ("05:10 Sundays", 168.0, None),
    "logrotate": ("03:17 Sundays", 168.0, None),
}

# logq owns the event log, so floorcheck.py reads it from here rather than
# growing a second copy of the rotated-generation walk in _sources() - that
# walk is load-bearing, and a duplicate of it would go stale at the first
# logrotate. Declaring the surface puts the dependency under selftest's
# boundary check instead of leaving it as a reach-in.
__all__ = ["CADENCE", "EVENTS", "gaps", "load", "main", "overdue_limit",
           "scheduled_silence"]


def _sources():
    """events.jsonl plus every rotated generation, oldest first.

    Reading the rotated files matters: logrotate keeps 12 monthly generations,
    and if this only read the live file then every rotation would silently
    shorten the window you can ask about - which is the same class of problem
    as the `find -delete` this replaced.
    """
    files = [EVENTS] if os.path.exists(EVENTS) else []
    files += sorted(glob.glob(EVENTS + "-*"))
    return files


def load(days):
    srcs = _sources()
    if not srcs:
        print(f"  {EVENTS} does not exist yet - no wrapped lane has run since "
              f"event logging was added.", file=sys.stderr)
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    out = []
    for path in srcs:
        opener = gzip.open if path.endswith(".gz") else open
        try:
            fh = opener(path, "rt", errors="replace")
        except Exception as e:
            print(f"  !! cannot read {path} ({e})", file=sys.stderr)
            continue
        with fh:
            for n, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                    r["_dt"] = datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))
                except Exception as e:
                    # A corrupt line is itself a finding, not something to hide.
                    print(f"  !! {os.path.basename(path)}:{n} is not parseable "
                          f"({e})", file=sys.stderr)
                    continue
                if r["_dt"] >= cutoff:
                    out.append(r)
    return sorted(out, key=lambda r: r["_dt"])


def _ago(dt):
    s = (datetime.now(timezone.utc) - dt).total_seconds()
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s / n:.0f}{unit} ago"
    return "just now"


def summary(rows, days):
    by = collections.defaultdict(list)
    for r in rows:
        by[r["label"]].append(r)
    print(f"  {len(rows)} runs in the last {days}d across {len(by)} lanes\n")
    print(f"  {'lane':11}{'runs':>6}{'fail':>6}{'last run':>13}{'last ok':>13}"
          f"{'median s':>10}  worst")
    for lane in sorted(by):
        rs = by[lane]
        fails = [r for r in rs if r["rc"] != 0]
        oks = [r for r in rs if r["rc"] == 0]
        secs = sorted(r["secs"] for r in rs)
        med = secs[len(secs) // 2] if secs else 0
        worst = max((r["secs"] for r in rs), default=0)
        print(f"  {lane:11}{len(rs):>6}{len(fails):>6}"
              f"{_ago(rs[-1]['_dt']):>13}"
              f"{(_ago(oks[-1]['_dt']) if oks else 'NEVER'):>13}"
              f"{med:>10}  {worst}s")
    bad = [r for r in rows if r["rc"] != 0 or r.get("tracebacks")]
    t429 = [r for r in rows if r.get("http429")]
    print()
    print(f"  failures / tracebacks : {len(bad)}")
    print(f"  runs with HTTP 429    : {len(t429)}"
          + (f"  ({sum(r['http429'] for r in t429)} total)" if t429 else ""))
    if bad:
        print("\n  most recent failures (use --failures for the tails):")
        for r in bad[-5:]:
            print(f"    {r['ts']}  {r['label']:10} rc={r['rc']} "
                  f"tracebacks={r.get('tracebacks', 0)}")


def failures(rows):
    bad = [r for r in rows if r["rc"] != 0 or r.get("tracebacks")]
    if not bad:
        print("  no failures in the window")
        return
    for r in bad:
        print(f"\n=== {r['ts']}  {r['label']}  rc={r['rc']}  {r['secs']}s "
              f"tracebacks={r.get('tracebacks', 0)} ===")
        print((r.get("tail") or "(no tail captured)").rstrip())


def lane(rows, name):
    rs = [r for r in rows if r["label"] == name]
    if not rs:
        print(f"  no runs recorded for lane {name!r}")
        return
    print(f"  {len(rs)} runs of {name!r}"
          + (f"  ({CADENCE[name][0]})" if name in CADENCE else "") + "\n")
    cols = [k for k in ("matched", "scanned", "boards", "shown", "pushed",
                        "tracked", "sampled", "checked", "http429")
            if any(k in r for r in rs)]
    print(f"  {'when':22}{'rc':>4}{'secs':>6}" + "".join(f"{c:>10}" for c in cols))
    for r in rs:
        print(f"  {r['ts']:22}{r['rc']:>4}{r['secs']:>6}"
              + "".join(f"{r.get(c, '-'):>10}" for c in cols))


def scheduled_silence(a, b, window, weekdays=False):
    """-> hours between `a` and `b` in which a lane was due to be running.

    Silence only means something while a lane is scheduled. Cron reads the
    window in local time and "7-19" includes all of hour 19, so a day's
    window is [07:00, 20:00). `weekdays` drops Saturday and Sunday, for the
    one lane whose schedule does.
    """
    start, end = window or (0, 23)
    a, b = a.astimezone(), b.astimezone()
    total, day = 0.0, a.date()
    while day <= b.date():
        if not (weekdays and day.weekday() >= 5):
            # Built from naive local time and then resolved, so a day that
            # changes the clocks still opens and closes on the wall clock.
            mid = datetime(day.year, day.month, day.day)
            lo = max(a, (mid + timedelta(hours=start)).astimezone())
            hi = min(b, (mid + timedelta(hours=end + 1)).astimezone())
            total += max(0.0, (hi - lo).total_seconds())
        day += timedelta(days=1)
    return total / 3600


def overdue_limit(hours, window):
    """-> SCHEDULED hours of silence a lane may show before it is overdue.

    This used to return wall-clock hours, with the overnight gap added on for
    a windowed lane: 13h for fast and daily. That stopped the false alarm
    every morning, but it allowed the overnight gap at midday too. On
    2026-12-16 the VM was off from 11:55 to 15:38, 56 runs were missed, and
    --gaps said every lane had run within its expected interval.

    Compared against scheduled_silence() the night costs nothing, so the
    limit can be tight. Over the 9,745 runs on record by then, every honest
    gap was exactly one cadence and the only two longer ones were real
    outages of 3.75h and 5.33h. The 1h floor keeps one slow or skipped
    5-minute tick from being reported.
    """
    return hours * 2.5 if window is None else max(hours * 2.5, 1.0)


# How far before the window --gaps reads, so a gap that began before it is
# measured whole instead of from the edge.
GAP_LOOKBACK_DAYS = 7


def gaps(rows, days, now=None):
    """Print overdue lanes and gaps that have since closed -> True if any.

    `rows` should reach GAP_LOOKBACK_DAYS further back than `days`.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    by = collections.defaultdict(list)
    for r in rows:
        by[r["label"]].append(r)
    print("  lanes whose last run is overdue for their cadence:\n")
    overdue = False
    closed = []
    skipped = []
    for lane_name, (desc, hours, window) in sorted(CADENCE.items()):
        # A window shorter than the cadence cannot prove anything. Asking
        # "did the Sunday lane run?" on a Tuesday with --days 1 is not a
        # question the data can answer, and reporting it as a gap made this
        # command cry wolf about seven lanes at once - the weekly ones, the
        # Monday one, and the two that simply had not come round yet today.
        # 1.5x so a daily lane needs a day and a half of silence, not 24h
        # and a minute, before it is called missing.
        if days * 24 < hours * 1.5:
            skipped.append((lane_name, hours))
            continue
        rs = by.get(lane_name)
        if not rs:
            print(f"  {lane_name:11} NO RUNS on record   ({desc})")
            overdue = True
            continue
        weekdays = "Mon-Fri" in desc
        limit = overdue_limit(hours, window)
        if window is None:
            # No run anywhere in the window asked about is a gap too, even
            # when that window is shorter than 2.5 cadences.
            limit = min(limit, days * 24)
        last = rs[-1]["_dt"]
        if scheduled_silence(last, now, window, weekdays) > limit:
            age = (now - last).total_seconds() / 3600
            print(f"  {lane_name:11} last ran {age:.1f}h ago   ({desc})")
            overdue = True
        # One good run after an outage used to erase it from this report, so
        # judge the gaps between runs as well as the one still open.
        if window is not None:
            for p, q in zip(rs, rs[1:]):
                if q["_dt"] < cutoff:
                    continue
                quiet = scheduled_silence(p["_dt"], q["_dt"], window,
                                          weekdays)
                if quiet > limit:
                    closed.append((lane_name, p["_dt"], q["_dt"], quiet))
    if not overdue:
        print("  none - every lane has run within its expected interval")
    if closed:
        print("\n  gaps that have since closed (scheduled hours with no run):")
        for name, p, q, quiet in sorted(closed, key=lambda c: (c[1], c[0])):
            print(f"  {name:11} {p.astimezone():%Y-%m-%d %H:%M} -> "
                  f"{q.astimezone():%Y-%m-%d %H:%M}   {quiet:.1f}h")
    if skipped:
        need = max(h * 1.5 / 24 for _n, h in skipped)
        print(f"\n  not assessed, window too short to tell ({days}d):")
        print("    " + ", ".join(f"{n} (every {h:g}h)" for n, h in skipped))
        # Computed, not guessed: a hint that names a window still too short to
        # answer the question is worse than no hint.
        print(f"    use --days {need:.0f} or more to assess all of these")
    return overdue or bool(closed)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=1.0)
    ap.add_argument("--lane")
    ap.add_argument("--failures", action="store_true")
    ap.add_argument("--gaps", action="store_true")
    a = ap.parse_args()
    rows = load(a.days)
    if not rows and not a.gaps:
        return 1
    if a.lane:
        lane(rows, a.lane)
    elif a.failures:
        failures(rows)
    elif a.gaps:
        # Non-zero, because morning_check.sh builds its verdict from exit
        # codes: printing a gap and returning 0 still ends in "clean".
        return int(gaps(load(a.days + GAP_LOOKBACK_DAYS), a.days))
    else:
        summary(rows, a.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
