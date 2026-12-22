#!/usr/bin/env bash
# One command for "is the radar fine?" - run it whenever you want the verdict.
#
#   ./morning_check.sh          # last 24h
#   ./morning_check.sh 3        # last 3 days
#
# It combines the six things that together mean "clean", because any one of
# them alone can look fine while another is broken:
#
#   1. did every lane RUN            logq --gaps      (a lane that never fired
#                                                      leaves no error to find;
#                                                      a gap that has since
#                                                      closed counts too)
#   2. did any lane FAIL             logq --failures  (with the captured tail)
#   3. is anything undelivered       notify_send --status  (an ntfy outage
#                                                      queues rather than loses)
#   4. is the system itself sound    selftest --quick (services, config, db)
#   5. is the sweep still producing  floorcheck      (every lane can run, exit
#                                                     0, and return nothing -
#                                                     see its docstring)
#   6. did a lane change its own      boards_added.log (the inbox lane writes
#      config behind your back                         new boards itself)
#
# Exit 0 only if all four are clean, so it can be used in a conditional.
set -uo pipefail
cd "$(dirname "$0")"
DAYS="${1:-1}"
# The window is positional, not --days. Typing the flag form used to sail
# through: logq.py rejected it, section 1 printed "last --daysd", and section
# 8 crashed on float("--days") - three different symptoms for one typo, and a
# VERDICT that said something above needs a look without saying what.
case "$DAYS" in
  ''|*[!0-9.]*|*.*.*)
    echo "usage: $(basename "$0") [DAYS]   (a number, positional - not --days)" >&2
    exit 2 ;;
esac
bad=0

echo "================ job radar: $(date '+%Y-%m-%d %H:%M %Z') ================"
echo
echo "---- 1. lane activity (last ${DAYS}d) ----"
./logq.py --days "$DAYS" || bad=1
echo
echo "---- 2. lanes overdue for their cadence ----"
./logq.py --days "$DAYS" --gaps || bad=1
echo
echo "---- 3. failures, with tails ----"
./logq.py --days "$DAYS" --failures || bad=1
echo
echo "---- 4. undelivered notifications ----"
./notify_send.py --status || bad=1
echo
echo "---- 5. system selftest ----"
./selftest.py --quick || bad=1
echo
echo "---- 6. sweep output levels ----"
./floorcheck.py || bad=1
echo
echo "---- 7. are the boards answering, or refusing us? ----"
# Section 1 already prints a 429 COUNT, and that was not enough: it is one
# number in a table of six lanes, it never set `bad`, and so this report said
# VERDICT: clean on 2026-11-16 and -17 while the radar was absorbing 60,000
# rate-limit errors a day and losing most of its Workday coverage. A number
# nothing can fail on is decoration.
#
# ratecheck now exits 1 when a lane is over threshold, so this both shows the
# affected boards - which is what you need to act - and flips the verdict.
./ratecheck.py --days 2 || bad=1

# How many boards on each platform ANSWERED, which is the thing the refusal
# counts above cannot show. The ceilings were sized to tolerate a platform
# refusing everything - a fully dark Workday run is exactly 59 lines against a
# ceiling of 59, tested with `>` - so the louder this section gets the less it
# proves. Informational here and a hard check in selftest; see _dark.
python3 - <<'EOJ'
import collections, os, sqlite3, sys
sys.path.insert(0, ".")
import selftest
try:
    c = sqlite3.connect("file:seen.sqlite3?mode=ro", uri=True)
    rows = list(c.execute("SELECT platform, errors FROM board_health"))
    taken = c.execute("SELECT MAX(checked) FROM board_health").fetchone()[0]
except sqlite3.Error as e:
    print(f"  !! cannot read board_health ({e})")
    raise SystemExit
tot, bad = collections.Counter(), collections.Counter()
for plat, errs in rows:
    tot[plat] += 1
    if (errs or 0) > 0:
        bad[plat] += 1
hurt = sorted((b / tot[p], p) for p, b in bad.items() if b)
# The health check runs at 06:50 on weekdays, so on a Saturday afternoon this
# is Friday morning's answer. Say how old it is rather than let it read as now.
when = selftest.snapshot_age(taken)
if not hurt:
    print(f"  coverage: every board on every platform answered its last "
          f"health check ({when})")
else:
    print(f"  coverage - boards that did NOT answer their last health check "
          f"({when}):")
    for frac, p in reversed(hurt):
        gate = "" if tot[p] < selftest.DARK_MIN_BOARDS else \
            f", dark at {int(tot[p] * selftest.DARK_FRAC) + 1}"
        print(f"    {p:16} {bad[p]:3}/{tot[p]:<4} ({frac:4.0%}){gate}")
EOJ
# The snapshot above is one request per board at one moment. For a platform on
# a reduced cadence the sweeps keep their own record of when each board was
# last read IN FULL, which is both current and the question that matters: a
# challenged Workday board raises no error on a partial read. See reads.py.
echo "  paced platforms, from the sweeps themselves:"
python3 reads.py || echo "  !! reads.py failed"
echo
echo "---- 7b. platforms deliberately paused or paced ----"
# A pause is the one suppression that looks exactly like breakage from the
# outside: boards stop being polled and nothing errors. It expires on its own,
# so it cannot be forgotten forever - but it still gets said out loud here
# every morning while it is in force. Informational: a pause you chose is not
# a fault, so it never sets `bad`.
python3 - <<'EOJ'
import json, sys
sys.path.insert(0, ".")
import job_radar as jr
tg = json.load(open(jr.TARGETS))
live, problems = jr.paused_sources(tg)
paced, pace_problems = jr.paced_sources(tg)
for p in problems:
    print(f"  !! _paused is malformed - {p}")
for p in pace_problems:
    print(f"  !! _cadence is malformed - {p}")
# An acceptance is the one suppression that leaves no trace anywhere else:
# the boards are still polled and still refusing, and the only sign it is in
# force is that nothing alerts. So it is printed every morning, with its
# expiry, whether or not it is currently suppressing anything.
acc, acc_problems = jr.accepted_refusals(tg)
for p in acc_problems:
    print(f"  !! _accepted is malformed - {p}")
if not (live or problems or paced or pace_problems or acc or acc_problems):
    print("  none - every platform is polled on every run")
for src in sorted(live):
    n = len(tg.get(src, []))
    print(f"  {src} PAUSED until {live[src]} - {n} boards not polled "
          f"(resumes by itself, no action needed)")
# A cadence is reported whether or not THIS hour is one of its slots, because
# "not polled right now" and "not polled at all today" look identical from
# the outside and only one of them is fine.
for src in sorted(acc):
    spec = acc[src]
    print(f"  {src} REFUSALS ACCEPTED until {spec['until']} - "
          f"not alerting while under {spec['ceiling_per_run']}/run and "
          f"{spec['ceiling_per_day']}/day (then it alerts again by itself)")
cad = (tg.get(jr.PACE_KEY) or {})
for src in sorted(k for k in cad if not k.startswith("_")):
    hours = (cad[src] or {}).get("hours") or []
    n = len(tg.get(src, []))
    state = paced.get(src)
    print(f"  {src} REDUCED CADENCE - {n} boards, "
          f"{len(hours)} hours/day at "
          f"{', '.join('%02d:00' % h for h in sorted(hours))}"
          f"{' - skipped this hour' if state else ' - polling this hour'}")
    again = (cad[src] or {}).get("retry_hours")
    if isinstance(again, list) and again:
        print(f"  {src} RETRIES at "
              f"{', '.join('%02d:00' % h for h in sorted(again))} - only "
              f"boards whose last attempt was not a full read")
EOJ
echo
echo "---- 7c. jobs waiting for a description ----"
./pending.py || bad=1
echo
echo "---- 8. boards the mail lane added itself ----"
# The 19:52 inbox lane resolves employers from the mail to their own ATS board
# and appends them to targets.json with no human in the loop. Before this
# section, `git status` was the only place that showed up - so a live Toronto
# SRE board sat uncommitted for days looking like an unexplained change on
# main. Informational: it never sets `bad`, because a board being added is the
# lane working, not a fault.
#
# The walk lives in discover.journal_rows, which owns the journal, because it
# has to read the rotated generations too: boards_added.log is rotated weekly
# with every other *.log, so the reader this replaced reported "none recorded
# yet" every Sunday morning for the whole preceding week.
python3 - "$DAYS" <<'EOJ'
import sys
sys.path.insert(0, ".")
import discover
days = float(sys.argv[1])
rows = discover.journal_rows(days)
if rows:
    print(f"  {len(rows)} added in the last {days:g}d:")
    for r in rows[-10:]:
        print(f"    {r}")
else:
    # Two different nothings. The default window is 1 day and the inbox lane
    # adds a board every few days, so the common case here is "quiet today",
    # and printing "none recorded yet" for it is the same false reassurance
    # the rotation bug produced - on 2026-12-14 it said exactly that while
    # ashby/ashby and lever/xsolla sat in the journal, added 2 and 4 days
    # earlier.
    ever = discover.journal_rows(None)
    if ever:
        print(f"  none in the last {days:g}d - last was {ever[-1]}")
    else:
        print("  none recorded yet")
EOJ
if ! git -C .. diff --quiet -- radar/targets.json 2>/dev/null; then
  echo "  !! targets.json has uncommitted board additions - commit when convenient"
fi
echo
if [ "$bad" -eq 0 ]; then
  echo "VERDICT: clean"
else
  echo "VERDICT: something above needs a look"
fi
exit "$bad"
