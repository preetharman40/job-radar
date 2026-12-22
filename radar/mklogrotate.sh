#!/usr/bin/env bash
# Point logrotate.conf at THIS checkout.
#
# logrotate takes absolute paths and has no variables, so the committed file
# necessarily names one machine's directory. On the author's laptop that is
# /home/harman/devops/jobs/radar and the cron lane works; in any other clone
# the globs match nothing, logrotate exits 0 with nothing to do, and the logs
# grow forever. That is the silent failure the rotation was added to prevent,
# so it is worth one command rather than a README note.
#
# Idempotent: run it after cloning, or after moving the checkout. selftest's
# "logrotate config is valid" check fails until the paths agree, and names
# this script in the failure.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="$HERE/logrotate.conf"
[ -f "$CONF" ] || { echo "no logrotate.conf beside $0" >&2; exit 1; }

tmp="$(mktemp "$CONF.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
# `#` as the delimiter, because the pattern needs `|` for the alternation and
# the replacement is a path full of `/`. Only the two stanza headers carry a
# path; every other line is policy and must not be touched.
sed -E "s#^/.*/(\*\.log|events\.jsonl) \{#$HERE/\1 {#" "$CONF" > "$tmp"
chmod "$(stat -c %a "$CONF")" "$tmp"   # mv is silent about mode
mv "$tmp" "$CONF"
trap - EXIT

echo "logrotate.conf now rotates:"
grep -E '^/' "$CONF" | sed 's/ {$//' | sed 's/^/  /'
