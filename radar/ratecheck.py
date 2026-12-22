#!/usr/bin/env python3
"""
ratecheck.py - are the sweeps getting rate-limited?

The cron window was widened on 2026-09-25 from 07:00-15:59 weekdays to
07:00-19:59 every day, roughly doubling request volume. That is safe only while
the Workday per-tenant burst cap (WD_TENANT_BURST in adapters/workday.py) holds. This
reads radar.log and says whether it did.

A 429 is not cosmetic: the board returns nothing for that query and the jobs on
it are invisible until the next sweep. Moneris, Interac and Ledcor all produce
matches and all have been throttled before.

It reads every lane that polls boards - the 30-minute sweeps, the 5-minute fast
lane and the weekly fast.json rebuild - and reports each separately, because
their request volumes differ by a factor of six and a lane only looks healthy
next to its own history.

    python3 ratecheck.py            # last 7 days
    python3 ratecheck.py --days 3 --notify
    python3 ratecheck.py --quiet    # one line, for the watchdog

EXIT CODES, and they are load-bearing:

    0  no lane is being throttled
    1  a lane IS being throttled right now
    2  cannot tell - no sweeps logged in the window

0 covers two different days: one where nothing happened, and one where a
throttle happened and has since stopped. The verdict is about NOW, so a lane
that was throttled this morning and has been quiet since reads as 0 - see
RECOVERY_RUNS below for what "quiet" has to earn. The day's totals are still
printed either way; it is the alert that is held, not the number.

Until 2026-11-18 this returned 0 in every case. It computed the verdict,
printed `!! Radar rate-limited`, pushed an ntfy alert, and then threw the
verdict away, so nothing downstream could act on it. That is how 116,471
rate-limit errors over three days reached no report: cronwrap recorded the
lane as rc=0 (success), selftest's check asserted only that the parser
produced output and so passed while printing the emergency in its own detail
string, and morning_check.sh therefore printed `VERDICT: clean`. Four layers
read the number and none of them could fail on it.

1 and 2 are kept apart for the same reason floorcheck keeps them apart: "the
boards are throttling us" and "this checker is broken" need different
responses, and folding them together lets a bug in here impersonate the
outage it exists to find.
"""
import argparse
import collections
import glob
import gzip
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import job_radar as jr                                             # noqa: E402

# Named here rather than read off jr so the message survives a rename.
ACCEPT_KEY_NAME = "_accepted"

# Every lane that polls boards, and the log it writes to.
#
# This read radar.log alone until 2026-10-28, so it saw the 26 daily sweeps a
# day and none of the 156 fast-lane runs - the lane with six times the request
# volume was the one lane it could not see. Two things hid in that gap on the
# same day: the first run of refresh_fast.sh produced three 429s on
# workday/BDO Canada while `ratecheck --days 1` printed "0 rate-limit errors",
# and fast.sh was filtering error lines out of its own log entirely, so the
# fast lane had no 429 history to read even by hand.
#
# A log that does not exist yet is skipped rather than being an error:
# refresh.log appears the first Sunday the rebuild runs.
LANES = (("daily", "radar.log"),
         ("fast", "fast.log"),
         ("refresh", "refresh.log"))
# Below this, a burst is normal jitter; above it, something is being throttled
# hard enough to lose postings.
PER_SWEEP_ALERT = 5

# The per-run threshold alone cannot see the fast lane's shape of trouble. A
# tenant that throttles it steadily yields 2-4 errors in each of 156 runs -
# hundreds of lost queries a day, never once tripping a per-run count of 5. So
# a lane's DAY total alerts too.
#
# 20 is read off the history rather than chosen: every real incident in 40 days
# of radar.log ran 29, 38, 39, 156, 222 and 222 errors in a day, and every
# other day was 0 or 2. Nothing between 3 and 28 has ever happened, so the
# threshold sits in that gap and fires on all six incidents, none of the
# quiet days.
PER_DAY_ALERT = 20

# What a lane has to do to earn a recovery hold.
#
# Both thresholds are per-DAY, so they stay true until midnight: on 2026-11-18
# Workday was paused at 13:30Z and the daily lane went to zero 429s
# immediately, but the day still held one run of 488 and a lane total of 950,
# so every watchdog pass for the rest of the day re-reported a throttle that
# had already stopped. Three pushes landed on the phone for one incident that
# was over.
#
# The naive fix - "the most recent run was clean, say nothing" - is worse than
# the spam. A throttle that flaps (some runs refused, some served) is the shape
# this script exists to catch, and one clean run would silence it half the
# time. So a hold has to be EARNED twice over, by a run count and by a clock:
#
#   RECOVERY_RUNS      consecutive clean runs since the lane's last 429
#   RECOVERY_MINUTES   wall-clock quiet since that 429
#
# The two together are deliberately not redundant. The run count alone is
# cheap for the fast lane - 3 runs is 15 minutes - and the clock alone is
# cheap for a lane that simply has not run yet. Needing both means the daily
# lane waits ~90 minutes and 3 runs, the fast lane waits 60 minutes and ~12.
#
# Everything about this fails toward ALERTING: a lane that was throttled today
# and has not run since is not recovered, and one unrecovered lane holds
# nothing back for any of them.
RECOVERY_RUNS = 3
RECOVERY_MINUTES = 60

# A real rate-limit line, not the digits 4-2-9 anywhere in a line. This was
# `"429" in line` until 2026-10-27, which counted 6 extra "errors" out of 714
# across the log: four sweep-summary lines whose scanned-posting count happened
# to contain 429, and two job URLs. Every genuine one in 40 days of log has the
# same shape - `- workday/TC Energy: HTTPError HTTP Error 429: Too Many
# Requests` - and the alternatives below cover plausible rewordings without
# ever being able to match a job id.
HTTP_429 = re.compile(r"HTTP\s*Error\s*429\b"
                      r"|\b429\s*:?\s*Too\s+Many\s+Requests"
                      r"|\bHTTPError\b[^\n]*\b429\b", re.I)

# Cloudflare's own label for a bot challenge, which it serves WITH status 429.
# fetchcore.req puts the header into the exception message precisely so this
# can be counted, because the two conditions need opposite responses:
#
#   a throttle  -> we are asking too fast; slow down and it clears
#   a challenge -> we are not a browser; slowing down changes nothing
#
# For six days every 429 on 50 Workday tenants was reported as a throttle and
# this script's own remedy line said to lower WD_TENANT_BURST. On 2026-11-21 a
# single isolated request to RBC - no concurrency, no burst, nothing to
# pace - came back `cf-mitigated: challenge`, and three sequential attempts
# returned it three times while another tenant answered 200 three times. The
# advice had been pointing at the wrong lever the whole time.
CF_CHALLENGE = re.compile(r"cf-mitigated", re.I)


def remedy(plat, tg, challenge):
    """The next thing to actually DO, decided from config rather than fixed.

    A remedy line that is already done is worse than no remedy line: the
    reader checks, finds it applied, and learns to skip the sentence. This
    one said "Cut the footprint with _cadence in targets.json" for nine days
    after the cadence went in on 2026-11-21, so by the time the envelope
    lapsed on 11-28 the alert was handing out advice from before the fix it
    was reporting on.

    So it reads the config. If the platform is NOT paced, cutting the
    footprint is still the first move. If it is, there is nothing left on
    this side - a challenge does not answer to pacing - and the alert's job
    changes from "do this" to "this is new, and here is where to look".
    """
    pace = ((tg.get(jr.PACE_KEY) or {}).get(plat) or {}).get("hours")
    if not challenge:
        return ("Lower WD_TENANT_BURST in adapters/workday.py."
                if plat == "workday" else
                f"This one IS a throttle: slow the {plat} adapter down.")
    if not isinstance(pace, list) or not pace:
        return (f"Cut the footprint with _cadence in targets.json - {plat} is "
                f"polled on every run.")
    return (f"{plat} is already paced to {len(pace)} hours a day and nothing "
            f"on this side clears a challenge, so this is a CHANGE in size: "
            f"look for added boards, a wider expand, or the challenge "
            f"spreading to tenants that used to answer.")

# The board label runs to the colon before the error. `- (\S+):` could not
# match a name containing a space, so every Workday tenant - TC Energy, Sun
# Life, Canadian Tire - was silently absent from the "boards affected" tally,
# on the one platform this script exists to watch. It is the Workday tenants
# that produced 708 of the 714 lines.
BOARD_RE = re.compile(r"^\s*-\s+([^:]+):")

# How each log delimits one run. The key has to come out of the line itself
# rather than from the file's structure, because the three lanes write three
# different shapes:
#
#   radar.log    `# Job Radar - NEW SINCE LAST RUN - 2026-10-28T18:12Z`
#   fast.log     every line prefixed `2026-10-28T19:22Z ` by fast.sh, no header
#   refresh.log  `=== 2026-10-28T19:13Z refreshing fast.json ===`
RUN_HDR = re.compile(r"^# Job Radar.*?(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})Z")
RUN_REFRESH = re.compile(r"^=== (\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})Z")
RUN_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})Z\s")


def _run_of(line):
    """((utc date, utc hh:mm) or None, the part of the line to scan).

    Splitting the payload off the stamp is what makes fast.log work: its lines
    carry their run stamp AND their content, so the same line both opens a run
    and may be the error in it. Handing BOARD_RE the raw line would make the
    board name start at the timestamp. radar.log's header has no payload - its
    error lines come later, under their own heading in the digest.
    """
    m = RUN_HDR.match(line)
    if m:
        return (m.group(1), m.group(2)), ""
    for rx in (RUN_REFRESH, RUN_STAMP):
        m = rx.match(line)
        if m:
            return (m.group(1), m.group(2)), line[m.end():]
    return None, line


def _local_day(utc_date, utc_hm):
    """The LOCAL date a sweep belongs to.

    radar.log stamps sweeps in UTC and cron runs in local time, so grouping on
    the UTC date splits one day's cron window across two rows: the 07:00-19:55
    MDT window is 13:00Z-01:55Z, so every evening sweep landed on the NEXT
    day's row. That made a fixed problem look live - the Ashby regression of
    2026-10-26 evening was reported under 2026-10-27, the day after the fix
    went in, while the real 2026-10-27 sweeps were all clean.
    """
    dt = datetime.strptime(f"{utc_date} {utc_hm}", "%Y-%m-%d %H:%M")
    return dt.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d")


def day_runs(day, errs, day_of):
    """-> {lane: [(utc stamp, 429 count), ...] in time order} for one day.

    Rebuilt from scan()'s two maps rather than returned by it, because `errs`
    holds only the runs that HAD an error - the clean runs, which are the whole
    point here, exist solely as keys in `day_of`. Sorting the stamps as strings
    is correct: they are `%Y-%m-%dT%H:%MZ`, so a local day that spans two UTC
    dates still orders properly.
    """
    out = collections.defaultdict(list)
    for (lane, stamp), d in day_of.items():
        if d == day:
            out[lane].append((stamp, errs.get((lane, stamp), 0)))
    return {lane: sorted(v) for lane, v in out.items()}


def recovery_state(today, now):
    """Which throttled lanes have since gone quiet, and which have not.

    today: {lane: [(utc stamp, 429 count), ...]} in time order, one day.
    now:   tz-aware UTC.

    -> ({lane: (clean runs since, whole minutes since)} that have recovered,
        [lane, ...] that were throttled today and have NOT)

    A lane with no 429s today appears in neither list - it has nothing to
    recover from and cannot vote on whether anything else has.
    """
    quiet, still_hot = {}, []
    for lane, seq in sorted(today.items()):
        hits = [i for i, (_, n) in enumerate(seq) if n]
        if not hits:
            continue
        last = hits[-1]
        clean = len(seq) - last - 1          # every run after the last 429
        try:
            when = datetime.strptime(seq[last][0], "%Y-%m-%dT%H:%MZ").replace(
                tzinfo=timezone.utc)
        except ValueError:
            still_hot.append(lane)           # unreadable stamp: assume live
            continue
        mins = (now - when).total_seconds() / 60.0
        if clean >= RECOVERY_RUNS and mins >= RECOVERY_MINUTES:
            quiet[lane] = (clean, int(mins))
        else:
            still_hot.append(lane)
    return quiet, still_hot


def _generations(path):
    """A lane's log plus every rotated generation, oldest first.

    logrotate.conf rotates *.log weekly with copytruncate, so at 03:17 every
    Sunday the live file is emptied and the week moves to
    radar.log-YYYY-MM-DD. Reading only the live file made every lane look
    like it had never run for the ~2 hours between that rotation and the next
    lane that writes a sweep line, so scan() returned nothing and main()
    returned 2 - "cannot tell".

    The watchdog then turned "cannot tell" into a phone push titled JOB RADAR
    IS BEING RATE-LIMITED, at 03:23 on 2026-11-22, 03:19 on 2026-11-29 and
    03:30 on 2026-12-06. None of the three was a throttle. In the same run
    that pushed the third one, check 3 of the watchdog printed "last full
    sweep 7.85h ago" off the database - so the radar had two checks
    contradicting each other about whether it had run, and believed the one
    reading a file logrotate had just emptied.

    `runs` is already proof against the copy/truncate race, because day_of
    only counts a run stamp the first time it is seen. The race can still
    double-count one line in `errs`. Deduplicating log lines would be the
    worse bug: two identical 429 lines inside one run are real and dropping
    one would undercount the incidents this file exists to catch, while a
    spare line cannot move a run from 4 to 5 or a day from 19 to 20.
    """
    return sorted(glob.glob(path + "-*")) + ([path] if os.path.exists(path)
                                             else [])


def scan(days, lanes=None):
    # Cutoff in LOCAL dates, to match how sweeps are now grouped.
    cutoff = (datetime.now().astimezone()
              - timedelta(days=days)).strftime("%Y-%m-%d")
    runs = collections.Counter()      # (local day, lane) -> runs
    errs = collections.Counter()      # (lane, utc stamp) -> 429s
    chals = collections.Counter()     # (lane, utc stamp) -> of those, challenges
    plats = collections.Counter()     # ((lane, stamp), platform) -> 429s
    boards = collections.Counter()
    day_of = {}
    worst = (0, None, None)           # count, utc stamp, lane
    for lane, fname in (lanes or LANES):
        # A log that does not exist in any generation is skipped rather than
        # being an error: refresh.log appears the first Sunday the rebuild
        # runs.
        for path in _generations(os.path.join(HERE, fname)):
            cur = None                # a run never spans two generations
            opener = gzip.open if path.endswith(".gz") else open
            try:
                fh = opener(path, "rt", errors="replace")
            except OSError as e:
                print(f"  !! cannot read {path} ({e})", file=sys.stderr)
                continue
            with fh:
                for line in fh:
                    stamp, rest = _run_of(line)
                    if stamp:
                        # Two separate things, deliberately not mashed
                        # into one key: the run is identified by its TRUE
                        # UTC stamp, exactly as the log prints it so it
                        # can be grepped, and `day_of` maps that to the
                        # local day it belongs to for grouping. A
                        # composite "local-date + UTC-clock" key reads
                        # like a timestamp and is not one -
                        # "2026-10-26 00:11Z" appears in no log.
                        #
                        # The lane is part of the key because the stamps
                        # collide: the fast lane and a sweep both run at
                        # :07, and merging them would add their errors
                        # together and report one run that never ran.
                        cur = (lane, "%sT%sZ" % stamp)
                        if cur not in day_of:
                            day_of[cur] = _local_day(*stamp)
                            if day_of[cur] >= cutoff:
                                runs[(day_of[cur], lane)] += 1
                    if (cur and day_of.get(cur, "") >= cutoff
                            and HTTP_429.search(rest)):
                        errs[cur] += 1
                        if CF_CHALLENGE.search(rest):
                            chals[cur] += 1
                        b = BOARD_RE.match(rest)
                        if b:
                            boards[b.group(1).strip()] += 1
                            # Platform attribution, for the acceptance
                            # envelope. A line whose board cannot be read
                            # is counted nowhere, and main() refuses to
                            # accept a day with any such line - "the
                            # refusals I cannot attribute" must never
                            # land in "the refusals we agreed to ignore".
                            plats[(cur,
                                   b.group(1).strip().split("/", 1)[0])] += 1
                        if errs[cur] > worst[0]:
                            worst = (errs[cur], cur[1], lane)
    return runs, errs, boards, worst, day_of, chals, plats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--notify", action="store_true")
    ap.add_argument("--quiet", action="store_true",
                    help="print only the alert line, for the watchdog")
    a = ap.parse_args()
    # `say` swallows the table and the tallies under --quiet; the `!!` line and
    # the no-sweeps line are printed unconditionally, because they are the two
    # things a caller that asked for silence still needs to hear.
    say = (lambda *x, **k: None) if a.quiet else print
    runs, errs, boards, worst, day_of, chals, plats = scan(a.days)
    if not runs:
        print(f"  no sweeps logged in the last {a.days} days")
        return 2

    # Both tallies are per (day, LANE), never per day. 26 daily sweeps and 156
    # fast runs summed into one row would hide a throttled fast lane inside a
    # denominator six times too big, and that is the lane this was blind to.
    byday = collections.Counter()     # (day, lane) -> 429s
    worst_of = collections.Counter()  # (day, lane) -> worst single run
    for k, v in errs.items():
        key = (day_of.get(k, k[1][:10]), k[0])
        byday[key] += v
        worst_of[key] = max(worst_of[key], v)
    say(f"  {'day':12}{'lane':10}{'runs':>7}{'429s':>7}{'worst run':>11}")
    for key in sorted(runs):
        say(f"  {key[0]:12}{key[1]:10}{runs[key]:>7}"
              f"{byday.get(key, 0):>7}{worst_of.get(key, 0):>11}")
    say(f"\n  {sum(runs.values())} runs over "
          f"{len({k[1] for k in runs})} lanes, "
          f"{sum(byday.values())} rate-limit errors")
    if boards:
        say("  boards affected:")
        for b, c in boards.most_common(8):
            say(f"    {b:28} {c}")

    # Only alert on CURRENT trouble. The first version flagged the worst sweep
    # anywhere in the window, so after the :07/:37 offset fixed the collision on
    # 2026-09-28 it kept citing the Sunday before - a fix looked like a live
    # problem for as long as the window reached back to it. What matters is
    # whether the most recent day is still throttled.
    today = max(d for d, _ in runs)
    # Each lane on the latest day as (worst single run, day total, lane), so
    # the two triggers can be read off the same list and either one can name
    # the lane it fired on.
    hot = [(worst_of.get((today, ln), 0), byday.get((today, ln), 0), ln)
           for d, ln in runs if d == today]
    by_run = max(hot)
    by_day = max((t, w, ln) for w, t, ln in hot)
    bad = by_run[0] >= PER_SWEEP_ALERT or by_day[0] >= PER_DAY_ALERT
    if worst[0] >= PER_SWEEP_ALERT and not bad:
        say(f"  note   : worst run in window was {worst[0]} on {worst[1]} "
              f"({worst[2]}), but {today} is clean - already fixed")
    # A throttle that has demonstrably stopped is not a throttle. This runs
    # only when `bad` is already true, so it can downgrade an alert and can
    # never raise one.
    quiet, still_hot = ({}, [])
    if bad:
        quiet, still_hot = recovery_state(day_runs(today, errs, day_of),
                                          datetime.now(timezone.utc))
    held = bool(bad and quiet and not still_hot)

    # --- the acceptance envelope -------------------------------------------
    # A refusal that is understood, permanent and not ours to fix should not
    # page somebody every six hours for a week. It should also not be able to
    # hide anything else, so acceptance is granted only when EVERY one of
    # today's refusals belongs to an accepted platform and sits inside that
    # platform's measured ceilings. See accepted_refusals in job_radar.
    day_429 = sum(v for k, v in errs.items() if day_of.get(k, "") == today)
    day_chal = sum(v for k, v in chals.items() if day_of.get(k, "") == today)
    plat_day, plat_run = collections.Counter(), {}
    for (run, plat), n in plats.items():
        if day_of.get(run, "") != today:
            continue
        plat_day[plat] += n
        plat_run[plat] = max(plat_run.get(plat, 0), n)
    unattributed = day_429 - sum(plat_day.values())

    accepted, acc_problems = {}, []
    if bad and not held:
        try:
            with open(jr.TARGETS) as fh:
                accepted, acc_problems = jr.accepted_refusals(json.load(fh))
        except Exception as e:                       # unreadable config
            acc_problems = [f"cannot read {jr.TARGETS}: {type(e).__name__}"]
    over = []
    for plat, n in sorted(plat_day.items()):
        spec = accepted.get(plat)
        if not spec:
            over.append(f"{plat} is not accepted ({n} today)")
        elif plat_run.get(plat, 0) > spec["ceiling_per_run"]:
            over.append(f"{plat} worst run {plat_run[plat]} is over its "
                        f"ceiling of {spec['ceiling_per_run']}")
        elif n > spec["ceiling_per_day"]:
            over.append(f"{plat} total {n} is over its daily ceiling of "
                        f"{spec['ceiling_per_day']}")
    if unattributed:
        over.append(f"{unattributed} refusals could not be attributed to a "
                    f"platform")
    accept_held = bool(bad and not held and accepted and not over)
    for p in acc_problems:
        print(f"  !! {ACCEPT_KEY_NAME} is malformed - {p}")

    if accept_held:
        spec = accepted[max(plat_day, key=plat_day.get)] if plat_day else {}
        inside = ", ".join(
            f"{plat} worst run {plat_run.get(plat, 0)}/"
            f"{accepted[plat]['ceiling_per_run']}, day {plat_day[plat]}/"
            f"{accepted[plat]['ceiling_per_day']}"
            for plat in sorted(plat_day))
        print(f"\n  -- accepted: {day_429} refusals on {today}"
              f"{f' ({day_chal} bot-challenged)' if day_chal else ''}, "
              f"all from accepted platforms and inside their ceilings "
              f"[{inside}] - not alerting until "
              f"{spec.get('until', '?')}")
    elif held:
        detail = ", ".join(f"{ln} quiet for {n} runs / {m}m"
                           for ln, (n, m) in sorted(quiet.items()))
        # Printed even under --quiet, like the !! line, because it is the
        # answer to "why am I not being told about 950 429s" - and the
        # watchdog echoes it into the journal.
        # TODAY's total, not the window's. `sum(byday.values())` is three
        # days of history and reads as one day of catastrophe.
        tot = sum(v for k, v in byday.items() if k[0] == today)
        print(f"\n  -- recovered: {tot} 429s on {today} "
              f"(worst run {by_run[0]}, {by_day[2]} lane total {by_day[0]}) "
              f"but {detail} - not alerting")
    elif bad:
        if by_run[0] >= PER_SWEEP_ALERT:
            # "25 429s" read as 25 requests. It is 25 refused board READS,
            # one log line each, and behind a Workday line sit up to 14 real
            # requests - the full-board read plus the keyword fallback. The
            # ceilings in targets.json count the same lines, so the alert and
            # the envelope now say the same thing in the same unit.
            what = f"{by_run[0]} board reads refused in one {by_run[2]} run"
            lane, total = by_run[2], by_run[1]
        else:
            what = (f"{by_day[0]} board reads refused across the "
                    f"{by_day[2]} lane")
            lane, total = by_day[2], by_day[0]
        # Which fault is it? Counted from the day's own log lines rather than
        # assumed, because the remedy differs completely and the old fixed
        # sentence was wrong for six days running.
        day_429 = sum(v for k, v in errs.items()
                      if day_of.get(k, "") == today)
        day_chal = sum(v for k, v in chals.items()
                       if day_of.get(k, "") == today)
        worst_board = boards.most_common(1)[0][0] if boards else "?"
        challenge = bool(day_chal) and day_chal * 2 >= day_429
        # The platform comes out of the worst board's own label, so the
        # remedy is about the thing that is actually refusing us.
        plat = worst_board.split("/")[0] if "/" in worst_board else worst_board
        try:
            with open(jr.TARGETS) as fh:
                tg = json.load(fh)
        except Exception:                            # unreadable config
            tg = {}                                  # falls back to "not paced"
        if challenge:
            msg = (f"Radar BOT-CHALLENGED, not throttled: {what} on {today}, "
                   f"{day_chal} of {day_429} refusals carry "
                   f"cf-mitigated. Pacing cannot clear it - one isolated "
                   f"request gets the same answer. Worst board: "
                   f"{worst_board}. {remedy(plat, tg, True)}")
        else:
            msg = (f"Radar rate-limited: {what} on {today}, {total} in the "
                   f"{lane} lane today. Worst board: {worst_board}. "
                   f"{remedy(plat, tg, False)}")
        print(f"\n  !! {msg}")
        if a.notify:
            topic = jr.ntfy_topic()
            if topic:
                jr.notify([{"score": 0,
                            "title": (f"Bot-challenged: {what}" if challenge
                                      else f"Rate limited: {what}"),
                            "company": "job radar",
                            "location": (boards.most_common(1)[0][0]
                                         if boards else "")[:60],
                            "age": None, "kw": [], "family": "devops",
                            "url": ""}], topic)
            else:
                print("  (no ntfy topic configured)")
        if still_hot:
            say(f"  lanes not recovered: {', '.join(still_hot)}")
        # Why the acceptance did NOT apply. Printed with the alert, because
        # an envelope that has been exceeded is the most interesting thing on
        # the page: it means the accepted condition has changed size.
        if accepted and over:
            print("  !! outside the accepted envelope: " + "; ".join(over))
    else:
        say(f"\n  OK - no run exceeded {PER_SWEEP_ALERT} rate-limit errors "
              f"and no lane exceeded {PER_DAY_ALERT} in a day")
    # The whole point. A caller that cannot see stdout - cronwrap, selftest,
    # the watchdog, morning_check - learns the verdict from here or not at all.
    return 1 if (bad and not held and not accept_held) else 0


if __name__ == "__main__":
    sys.exit(main())
