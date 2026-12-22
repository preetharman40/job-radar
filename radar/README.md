# radar/

Scripts only. **The full manual is one level up: [`../README.md`](../README.md).**

```bash
cd ~/devops/jobs/radar
python3 job_radar.py --seed     # first run ever: record state, print nothing
./daily.sh                      # from then on: what is new
python3 serve.py                # web view on :8737
```

| Script | Purpose |
|---|---|
| `job_radar.py` | The engine — filtering, scoring, state, tracker, notification, reporting |
| `adapters/` | **One module per ATS platform**, 22 of them. `fetch_*` (pass 1), `hydrate` (pass 2), `expand` (per-query fan-out). Adding a platform is one file, two lines in `adapters/__init__.py`, and one entry in `make_fast.py`'s `TOKEN_SRC`/`DICT_SRC` — the last is easy to forget and silently keeps the platform out of the 5-minute lane, so a test enforces it |
| `fetchcore.py` | HTTP transport (`req`, `get_text`), HTML→text, and `job()` — the record shape the whole pipeline agrees on. Imports nothing from the radar |
| `rules/titles.json` | **The title rules** — `(regex, tier, family)` plus the measurement that justifies each one. Tuning data, not code |
| `rules/skills.json` | **The skill weights** — one skill, one score, many spellings, with the corpus frequencies the weights came from |
| `fast.sh` | Cron lane 1: the productive boards from `fast.json`, every 5 min |
| `daily.sh` | Cron lane 2: all 562 boards, every 30 min |
| `serve.py` | Web app for the tracker (`serve_page.html` is its frontend) |
| `make_fast.py` | Regenerate `fast.json` from a full sweep's digest |
| `backup.sh` | Daily snapshot of the three unregeneratable files |
| `board_health.py` | Boards that quietly stopped returning jobs |
| `reads.py` | When each Workday board was last read in full, from the sweeps themselves |
| `reposts.py` | Is a mailed job one you already have under a new LinkedIn number? Compares employer, title and location against the tracker, against jobs deleted from it, and against the rest of the run. `--backfill` remembers the deleted jobs an old tracker backup still lists |
| `verify_tracked.py` | Are the tracked postings still open. linkedin.com and other aggregator hosts are never fetched, so those rows are judged on age alone and labelled `stale` after `AGGREGATOR_STALE_DAYS` (10) — a label, never a deletion |
| `ratecheck.py` | Did the Workday burst cap hold |
| `purge_expired.py` | Delete dead postings — keeps anything already applied to |
| `prune_live.py` | Bound the `live` table — 60-day retention, weekly via cron |
| `watchdog.sh` | **Is the radar running at all?** systemd USER timer, every 15 min — outside cron, because cron is what it watches. Alerts to your phone |
| `notify_send.py --heartbeat` | **Is the VM running at all?** The watchdog calls it every run. It schedules a "VM is down" alert on ntfy 45 minutes ahead and each beat pushes it back, so it arrives only when the beats stop |
| `cronwrap.sh` | Wraps a cron lane and pushes its failure to ntfy. A silent failure is a data gap |
| `refresh_fast.sh` | Weekly `fast.json` rebuild from a full `--no-claim` sweep (Sun 05:10) |
| `SUDO_SETUP.md` | The two root commands that let cron be restarted automatically |
| `morning_check.sh` | **One command for "is it fine?"** — lane activity, gaps, failures with tails, undelivered pushes, and the selftest. Exits 0 only if all five are clean |
| `logq.py` | **Query the run history.** `--failures`, `--gaps`, `--lane X`. Reads `events.jsonl`, which `cronwrap.sh` appends one JSON record to per run |
| `alert.sh` | systemd `OnFailure=` handler, so a crash in the *watchdog* is not silent |
| `notify_send.py` | **The only path to your phone.** Retries, then queues anything ntfy cannot take and re-sends it on recovery. `--status` shows the backlog, `--drain` flushes it |
| `logrotate.conf` | 12 weekly generations, compressed. Replaced a cron job that **deleted** any log over 5MB |
| `test_pure.py` | **26 unit tests** for the pure functions, plus a 259-case golden master over real postings. 0.05s, runs inside `selftest` on every commit |
| `selftest.py` | **Run after every change.** 23 checks in 4 tiers: scripts parse, cron paths exist, services up, DB sound, and each lane actually runs. `--quick` skips the network tier |
| `pre-commit.hook` | Runs `selftest.py --quick` before each commit — **installed** as a symlink at `.git/hooks/pre-commit`, so edits here take effect with no reinstall. Verified to refuse a commit whose Python does not parse. Bypass once with `git commit --no-verify`; add the smoke tier with `RADAR_FULL_SELFTEST=1` |
| `install_sudo_bits.sh` | The two root changes, as one auditable script: `sudo bash radar/install_sudo_bits.sh` |
| `discover.py` | Fingerprint one company's ATS · `--verify` prunes dead boards |
| `harvest.py` | Bulk: company names → boards |
| `hunt.py` | Workday / SuccessFactors tenants |
| `agencies.txt` | Curated staffing-firm list, input for `harvest.py` |
| `canada_employers.py` | Which companies can legally employ you in Canada |
| `inbox.py` | Job-alert emails over IMAP — reaches what the poller cannot. `--boards` reads ATS tokens out of the links; `--employers` resolves the employer **by name** for LinkedIn mail, which carries no token at all, and vets each board against the title that was mailed. Runs daily 19:52 with `--notify --track --add-employer-boards`. Nothing is ever dropped from its digest; the push alone is deduped — against the tracker and `dismissed`, against jobs you already applied to, against the same employer having posted that title, and against URLs we have carried longer than `--stale-days` (7), and against **reposts**: the same employer, title and location as a tracker row or a deleted job, under a new link, for `--repost-days` (60). Mail read on an earlier night is skipped from its Message-ID header without downloading the body. Where `--employers` verifies an employer's board, the row's apply link becomes the employer's own ATS URL instead of the unverifiable linkedin.com one, so `verify_tracked` can detect expiry |
| `hn.py` | Hacker News "Who is hiring?" |
| `signals.py` | Funding rounds, before the requisition exists |

**Tuning the radar.** The two things you actually tune are data:
`rules/titles.json` (which titles count, and at what tier) and
`rules/skills.json` (what a JD naming a skill is worth). Each entry carries
the measurement that justifies it in a `note`. After editing either, run
`./selftest.py --quick` — it takes about a second and refuses truncated or
contradictory data, because the failures here are quiet ones: an empty rule
list makes every title tier 0 and the sweep reports "Nothing new" while
exiting 0.

**Module boundaries.** Three modules declare a public surface and nothing
re-exports anything: `job_radar.__all__` (paths, classifier, scorer, tracker,
locks, push), `fetchcore.__all__` (transport and HTML), `adapters.__all__`
(`ADAPTERS`, `HYDRATORS`, `expand`, `platform`, `WD_TRUNCATED`). Platform
specifics are reached through the module — `from adapters import workday` —
so an import line says which platform a file depends on. `selftest.py`
tier 1 reads the tree with `ast` and fails if any script reads a name that is
private or absent from the owning module's `__all__`.

| Data | |
|---|---|
| `targets.json` | 562 boards + 85 DevOps-vendor tags. A platform entry may carry per-target options — e.g. SuccessFactors `"feed": true` polls the whole board from one RSS request instead of scraping the search page |
| `fast.json` | The productive subset — generated, not hand-edited |
| `seen.sqlite3` | Local memory. Delete and re-`--seed` to reset. |
| `seen.sqlite3` → `pending_jd` | Postings whose description would not load. Held out of `seen`, retried at every poll of their platform, and filed anyway after 24h. `./pending.py` lists them |
| `seen.sqlite3` → `abroad_no` | US remote postings whose description was read and does not open the role to Canada. Not fetched again for 14 days. Separate from `seen`, which means the radar showed you the posting |
| `.backoff.json` | Hosts that answered a real HTTP 429 and the time each asked us to stay away until (`Retry-After`, or 15 minutes doubling to 6 hours when it gave none). Every sweep and the health check read it before sending anything, so no request goes to a host that asked for quiet. A Cloudflare bot challenge is not recorded here: waiting does not clear one. Gitignored |
| `.httpcache/` | The last listing each Greenhouse, Lever and SmartRecruiters board sent, with its ETag. The next read sends the ETag and an unchanged board answers 304 with no body. A copy older than 6 hours is not offered, so every board is still downloaded whole at least that often. Safe to delete at any time. Gitignored |
| `seen.sqlite3` → `dismissed_job` | What each job deleted in the web app **was** — employer, title, location, source, date — beside `dismissed`, which holds only its link. LinkedIn gives a repost a new link, so the link alone let a deleted job straight back in. Read by `inbox.py` through `reposts.py`; forgotten after 60 days |
| `seen.sqlite3` → `board_reads` | For each Workday board: the last attempt, the last read of any kind, and the last read **in full**. Written by every sweep that polls it. Decides which boards are retried between slots, and feeds the morning check. `./reads.py` prints it |
| `adapters.IN_LIST` | The six platforms trusted to carry the description in their list response. Selftest measures one live board for each. Rippling, Oracle, Taleo and the `html` board were on this list wrongly until December 2026 and now fetch the description per finalist |
| `.ntfy_topic` | Push topic — **this string is a password** |
| `inbox.json` | IMAP **app password** |

Two traps worth knowing before you run anything:

- **`--all` without `--track` consumes postings** into `seen`, so cron will
  never notify you about them again.
- **Never start both cron lanes on the same minute.** The Workday burst
  semaphore is per process; colliding lanes caused 285 rate-limit errors in a
  day. They are offset to `:07/:37` deliberately.

Every script takes `--help`. No dependencies, Python 3.8+.
