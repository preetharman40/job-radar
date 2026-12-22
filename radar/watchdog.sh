#!/usr/bin/env bash
# Is the radar actually running? Run from a systemd USER timer, never cron.
#
# cronwrap.sh reports a lane that FAILS, and board_health reports a sweep that
# is stale - but both of those are themselves cron jobs. If cron stops, every
# check stops with it, and the failure is silent in the worst possible way: the
# web app keeps serving yesterday's jobs and looks perfectly healthy.
#
# This lives outside cron on purpose. systemd is PID 1, the user manager runs
# with Linger=yes so it survives logout, and its timer fires whether or not
# cron exists. It checks five things cron cannot check about itself:
#
#   1. cron.service is active
#   2. the crontab still contains the expected jobs   (a `crontab <file>` typo
#      silently replaces every line - easy to do, impossible to notice)
#   3. a full sweep was recorded recently
#   4. the sweep is still producing jobs, not just running  (floorcheck.py)
#   5. the boards are still answering, not refusing  (ratecheck.py)
#
# Alerts are rate-limited per problem so a persistent outage does not push
# every 15 minutes for a week.
set -uo pipefail
cd "$(dirname "$0")"

DB=seen.sqlite3
STATE=.watchdog_state
EXPECTED_JOBS=10          # lines in `crontab -l` that invoke this directory
REALERT_HOURS=6
problems=()
# The push title. "IS NOT RUNNING" is right for checks 1-4 and wrong for check
# 5: a throttled radar is running fine and losing coverage, and a title that
# cries outage for a non-outage is how a channel stops being read.
TITLE="JOB RADAR IS NOT RUNNING"

note() { problems+=("$1"); echo "  !! $1"; }

# --- 0. tell ntfy this machine is alive ------------------------------------
# First, so nothing below can stop it. Checks 1-5 cover a radar that is broken
# on a running VM; only this covers a VM that is off. See HEARTBEAT_MIN in
# notify_send.py. A failed beat is logged and not a problem(): if ntfy cannot
# be reached, pushing an alert about it through ntfy cannot work either.
./notify_send.py --heartbeat || true

# --- 1. cron itself --------------------------------------------------------
if ! systemctl is-active --quiet cron.service 2>/dev/null; then
  note "cron.service is NOT active"
  # Restart needs privileges this user does not have without a sudoers rule.
  # Try anyway, non-interactively, and report either way - a watchdog that
  # silently fails to act is worse than one that says it could not.
  if sudo -n systemctl restart cron.service 2>/dev/null; then
    note "cron.service was restarted by the watchdog"
  else
    note "could not restart cron.service (no passwordless sudo - see README)"
  fi
else
  echo "  cron.service active"
fi

# --- 2. the crontab still has its jobs -------------------------------------
n=$(crontab -l 2>/dev/null | grep -c "devops/jobs/radar" || true)
if [ "$n" -lt "$EXPECTED_JOBS" ]; then
  note "crontab has $n radar jobs, expected $EXPECTED_JOBS - was it overwritten?"
else
  echo "  crontab has $n radar jobs"
fi

# --- 3. a sweep happened recently ------------------------------------------
# Sweeps run 07-19 local, so the gap legitimately grows overnight: at 06:50 the
# newest sweep is from ~19:41 the night before, about 11 hours. Two thresholds
# rather than one, or the overnight gap alerts every night.
age=$(python3 - "$DB" <<'PY'
import sqlite3, sys
from datetime import datetime, timezone
try:
    c = sqlite3.connect(sys.argv[1])
    last = c.execute("SELECT MAX(ts) FROM sweeps").fetchone()[0]
    print(f"{(datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()/3600:.2f}")
except Exception:
    print("-1")
PY
)
hour=$(date +%-H)
if [ "$hour" -ge 8 ] && [ "$hour" -le 19 ]; then limit=2; else limit=14; fi
if [ "$(echo "$age < 0" | bc)" = "1" ]; then
  note "cannot read the last sweep time from $DB"
elif [ "$(echo "$age > $limit" | bc)" = "1" ]; then
  note "last full sweep was ${age}h ago (limit ${limit}h at this hour)"
else
  echo "  last full sweep ${age}h ago (limit ${limit}h)"
fi

# --- 4. is the sweep still PRODUCING? --------------------------------------
# Checks 1-3 all ask "did it run". A lane can run, exit 0, and return almost
# nothing - a rules file edited into uselessness, an adapter quietly returning
# empty lists, a platform changing its API shape. floorcheck.py compares the
# recent shortlist against this lane's own trailing median and complains only
# when every recent run is below the floor.
#
# Exit codes are kept apart on purpose: 1 means the sweep collapsed, 2 means
# the check itself is broken. Folding them together would let a bug in
# floorcheck.py impersonate the outage it exists to find.
fc=$(./floorcheck.py --quiet 2>&1)
case $? in
  0) echo "  sweep output within range" ;;
  1) while IFS= read -r line; do
       [ -n "$line" ] && note "$line"
     done <<<"$fc" ;;
  *) note "floorcheck.py could not run: $(echo "$fc" | head -1)" ;;
esac

# --- 5. are the boards still ANSWERING us? ----------------------------------
# Checks 1-4 ask "did it run" and "did it produce". A lane can run, exit 0, and
# produce a plausible shortlist while most of its requests are being refused -
# the postings simply are not in it, and nothing about the run looks wrong.
#
# This is the gap that let the Workday incident run for three days. ratecheck
# had detected it on the Monday and pushed one alert, but it is a WEEKLY cron
# lane, so after that single notification the next look was six days away. The
# watchdog fires every 15 minutes off a systemd timer, which is the right
# cadence for something that starts on a Sunday.
#
# Same exit-code split as floorcheck: 1 is the condition, 2 is a broken
# checker, and they get different messages.
before=${#problems[@]}
rl=$(./ratecheck.py --days 2 --quiet 2>&1)
throttled=0
case $? in
  # rc=0 is two different days. ratecheck prints nothing under --quiet when
  # the day was simply clean, and prints its one-line recovery note when a
  # throttle happened and has since stopped - which belongs in the journal,
  # because "no lane is being rate-limited" is a misleading thing to log on a
  # day that absorbed 950 refusals before lunch.
  0) if [ -n "$rl" ]; then
       echo "  ${rl#"${rl%%[![:space:]]*}"}"
     else
       echo "  no lane is being rate-limited"
     fi ;;
  1) throttled=1
     while IFS= read -r line; do
       line="${line#"${line%%[![:space:]]*}"}"      # ltrim
       [ -n "$line" ] && note "${line#!! }"
     done <<<"$rl" ;;
  *) note "ratecheck.py could not run: $(echo "$rl" | head -1)" ;;
esac
# Only rate limiting fired, so do not shout "NOT RUNNING" about a radar that is.
#
# `throttled`, not "check 5 added a problem", because those are not the same
# thing and conflating them is what reached the phone. rc=2 means CANNOT TELL,
# and for three Sundays it meant one specific thing: logrotate truncated the
# lane logs at 03:17, ratecheck read the empty files and said "no sweeps
# logged in the last 2 days", and this line relabelled that as a throttle -
# 03:23 on 2026-11-22, 03:19 on 2026-11-29, 03:30 on 2026-12-06. ratecheck
# now reads the rotated generations so the condition is gone, but the
# mislabelling was a second bug and would have survived the first fix: any
# future reason the checker cannot answer would still have gone out as a
# confident claim about rate limiting.
#
# "NOT RUNNING" is just as wrong for it - the exit code three lines up is the
# checker reporting that IT could not look, which says nothing about the
# radar - so a checker that cannot answer gets its own title and says so.
if [ "$before" -eq 0 ] && [ ${#problems[@]} -gt 0 ]; then
  if [ "$throttled" -eq 1 ]; then
    TITLE="JOB RADAR IS BEING RATE-LIMITED"
  else
    TITLE="JOB RADAR CHECK COULD NOT RUN"
  fi
fi

[ ${#problems[@]} -eq 0 ] && exit 0

# --- alert, rate-limited ---------------------------------------------------
# The key identifies the PROBLEM, not the wording, so every number is replaced
# by N before hashing.
#
# Until 2026-11-18 the raw text was hashed. That worked only because every
# problem string here was stable prose - "cron.service is NOT active", and a
# crontab count that does not drift. Check 5 broke the assumption: its message
# carries live counters, so on the morning it first fired in anger the counts
# moved between runs, the hash moved with them, and REALERT_HOURS suppressed
# nothing:
#
#   07:17  "462 429s in one daily run ... 462 in the daily lane today"  pushed
#   07:33  (identical)                                                  held
#   07:48  "488 429s in one daily run ... 950 in the daily lane today"  pushed
#
# Three pushes for one unchanged condition. A channel that cries every 15
# minutes about something you already know stops being read, which costs the
# next real alert - the exact failure the TITLE comment above guards against.
#
# Stripping digits also collapses the date, so a persistent problem re-alerts
# on the 6-hour clock rather than once per calendar day. That is the intent:
# the clock is the rate limit, and the date is just more volatile text.
key=$(printf '%s\n' "${problems[@]}" | sed 's/[0-9][0-9]*/N/g' | md5sum | cut -c1-8)
now=$(date +%s)
last=0
[ -r "$STATE" ] && last=$(grep "^$key " "$STATE" 2>/dev/null | awk '{print $2}' || echo 0)
: "${last:=0}"
if [ $((now - last)) -lt $((REALERT_HOURS * 3600)) ]; then
  echo "  (already alerted for this within ${REALERT_HOURS}h, not pushing again)"
  exit 1
fi

body=$(printf '%s\n' "${problems[@]}")
if ./notify_send.py --title "$TITLE" \
     --message "$body" --priority 5 --tags rotating_light; then
  echo "  alert pushed"
  # Only record the rate-limit stamp when the alert ACTUALLY went out.
  # Recording it unconditionally meant a failed push still suppressed the
  # next six hours of retries - so an ntfy outage during an incident hid the
  # incident for the rest of the morning. notify_send queues an undeliverable
  # alert, and leaving the stamp unwritten means this also keeps re-checking.
  # Drop this key's old line, and any entry already past the realert window:
  # one of those can never suppress anything again, so keeping it only grows
  # the file. An entry from 2026-11-02 was still in here on the 18th.
  cutoff=$((now - REALERT_HOURS * 3600))
  awk -v k="$key" -v c="$cutoff" '$1 != k && $2+0 > c' "$STATE" \
      2>/dev/null > "$STATE.tmp" || true
  echo "$key $now" >> "$STATE.tmp"
  mv "$STATE.tmp" "$STATE"
else
  echo "  alert queued or undeliverable - NOT recording it as sent, so the"
  echo "  next run will try again rather than going quiet for ${REALERT_HOURS}h"
fi
exit 1
