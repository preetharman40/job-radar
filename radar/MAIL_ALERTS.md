# Job-alert mail as a discovery channel

`inbox.py` is the only part of the radar that can reach an employer the board
list has never heard of. The poller is an allowlist — 583 boards — and the
thing it cannot do is tell you about the 584th. Alert mail can, because every
alert names an employer, and `discover.resolve_employer` turns a name into a
board.

This file is the operator's half: which alerts to create, and what the lane
does with them. Everything below the first section was measured on
2026-12-02, not estimated.

## What is already working

Nothing needs to be connected. LinkedIn alert mail has been arriving in the
radar's own mailbox since before this file existed, and the parser handles it.

Measured over 2026-11-01 to 2026-12-02, in that mailbox:

| sender | messages | postings extracted | employer mentions |
|---|---|---|---|
| `jobalerts-noreply@linkedin.com` | 62 | 345 | 329 |
| `jobs-noreply@linkedin.com` | 22 | 138 | 134 |
| 11 other LinkedIn senders | 94 | **0** | **0** |

The second row is LinkedIn's *recommendation* mail ("X is hiring for Remote"),
a different template from the alert digest; `LI_RECO` reads it. The third row
is newsletters, connection invitations, messaging digests, billing and
security mail — the lane extracts nothing from any of them, which is correct
and is what `EMP_SKIP`, `JUNK_ANCHOR` and `JUNK_RE` are for. **246 distinct
employers** were named in that month.

So the feed's throughput is not limited by parsing. It is limited by how many
of those employers can be resolved to a board, which is the next section.

## Where the names actually stop

`employer_board` caches every resolution, because re-probing 200 names a night
at four ATS hosts to re-learn what it knew is unaffordable. As of 2026-12-02
it holds 356 rows:

| verdict | rows | meaning |
|---|---|---|
| `dead` | 308 | no board answers under any name variant |
| `unverified` | 19 | a board answers, but the mailed title is not on it — possibly a lookalike |
| `verified` | 17 | board found and confirmed by the mailed title; added to `targets.json` |
| `no-target-roles` | 12 | right company, nothing the rules would ever match — deliberately not polled |

The 308 are mostly enterprises on Workday, SuccessFactors, Taleo, Oracle or
iCIMS, whose tenant simply cannot be guessed from a company name — AMD, CGI,
Aptiv, AltaGas. Most of those need one `discover.py --url <careers page>`
and nothing else will do it.

**But 308 overstates the work by 21.** A `dead` row records that the *name
probe* found nothing, and that stays true forever even after the board is
added some other way. Measured 2026-12-02, 21 of the 308 are already polled
under a tenant-based board — Alstom, Autodesk, BDO Canada, Borrowell,
Broadridge, CI Financial, Livingston International, Paymentus, Proofpoint,
Pythian, SimCorp, State Street and the nine added by the fingerprint pass.
The real unresolved count is 287.

Those 21 cost nothing: `_names(name) & polled` catches every one of them
before a single request and reports them in the `already polled` bucket. The
stale row is a reporting artefact, not wasted traffic, which is why it is
left alone. Rewriting it to `already` would read better and introduce a trap —
remove that board from `targets.json` later (as `lever/tsmg` and
`lever/weloglobal` are due to be) and the guard stops firing while the cached
row keeps its never-re-probe semantics, so the employer goes dark for good.
The guard is the authority on "do we already poll this"; the table is only a
record of what probing found.

A miss is re-probed after `--employer-stale-days` (60), on the reasoning that
a company without a board today may have one next quarter.

**After the resolver improves, that 60 days is wrong.** On 2026-12-02
`discover.py` learned to try a slug *shorter* than the company name (Safe
Software is `safe` on Ashby), and 51 of the 308 dead rows carry a strippable
descriptor — Fidus Systems, Hyve Solutions, Kumaran Systems, Myticas
Consulting and so on. They would otherwise have waited out the cache. Force
the re-probe in batches:

```sh
./inbox.py --days 30 --all --employers --employer-stale-days 0 \
           --employer-limit 25 --add-employer-boards
```

`--employer-limit` is not optional at that staleness. 308 names across four
ATS hosts in one run is the unpaced burst that earned an HTTP 429 from Ashby
during an earlier expansion pass.

**What that backfill actually yielded, measured 2026-12-02.** Of the 246
employers named in a month, 43 carry a strippable descriptor. Re-probing all
of them produced **no new verified board**. Three tier-3 candidates surfaced
and the identity test withheld all three: `greenhouse/apex` (1 posting),
`lever/zeiss` (3), and `lever/safe` — which is a different company from Safe
Software. The rest have no board on any of the four guessable platforms,
because the names are staffing agencies and mid-size enterprises on Workday,
Taleo or iCIMS.

So read tier 3 honestly: it recovered the one board that motivated it, and as
a general heuristic over a month of Canadian alert mail its auto-add yield is
zero. What it does buy is that those three employers now appear as candidates
to confirm instead of as "No hits", and the identity test is what keeps the
yield at zero rather than at three wrong boards.

## The alerts to create

These are the searches worth having, derived from `rules/titles.json` rather
than invented — each line is a tier 3 or tier 4 title pattern the scorer
already recognises, so an alert that fires maps onto a job the radar would
actually show.

**Tier 4 (the core):**

| alert keyword | the rule it feeds |
|---|---|
| DevOps Engineer | `dev[\s-]?ops`, `dev[\s-]?sec[\s-]?ops` — covers "Dev Ops", "DevSecOps" |
| Site Reliability Engineer | `sre`, `site\s+reliability` |
| Platform Engineer | `platform\s+engineer` |
| Cloud Engineer | `(cloud\|infrastructure\|infra)\s+(engineer\|...)` |
| Infrastructure Engineer | same rule, the other half of it |
| Kubernetes Engineer | `(kubernetes\|k8s)...engineer` |
| Reliability Engineer | `(reliability\|observability)\s+engineer` |

**Tier 3 (worth having, scores lower):**

| alert keyword | the rule it feeds |
|---|---|
| Cloud Operations Engineer | `cloud\s+(operations\|ops)` |
| Release Engineer | `(build\|release\|automation\|tooling)\s+engineer` |
| Automation Engineer | same rule |
| Linux Engineer | `(linux\|unix\|systems?)\s+(engineer\|administrator\|...)` |
| MLOps Engineer | `mlops` |
| Developer Experience | `developer\s+(experience\|productivity\|platform)` |

Settings for every one of them:

- **Location: Canada.** Not a city. The radar does its own geography —
  `classify_location` buckets CA / NA-REMOTE / MULTI / US-ONLY / OTHER and
  `provinces_of` reads the province — so narrowing the alert throws away
  employers for no gain. Add a second copy at "Canada (Remote)" if LinkedIn
  separates them for you.
- **Frequency: daily.** The lane runs once a day at 19:52, so "as it happens"
  buys nothing and costs inbox volume. Weekly loses employers.
- **No seniority filter.** `level_of` sorts entry/mid/senior itself, and the
  senior roles go to their own filter in the web app.

**Do not create alerts for:** network engineer (excluded as a specialism), IT
support, help desk, or anything "analyst". Those are excluded by request, they
score 0, and every one of them still costs the lane an employer resolution.

Nothing here needs LinkedIn to be scraped, and it must not be — the alerts are
the sanctioned channel, and an account restriction would close it permanently.

## What the lane does with an alert

1. `extract` reads each posting out of the digest, segmented per LinkedIn job
   id, scoring each against its own surrounding text rather than the whole
   message.
2. `all_employers` collects every employer name **with the titles it appeared
   under**. The titles are the identity evidence, not decoration.
3. `resolve_employer` probes name variants across Greenhouse, Lever, Ashby and
   Recruitee — tier 1 (plain and dashed), then tier 3 (descriptor stripped)
   when tier 1 is empty. Tier 2's embellishments are nightly-off; all twelve
   boards this channel has ever found answered on tier 1.
4. A hit is kept only if a **mailed title is still on the board** and the board
   carries at least one role in a location the radar would keep. That test is
   what caught `ashby/crux` and `greenhouse/bold` masquerading as other
   companies, and what stops `lever/safe` — a different company from Safe
   Software — being added on the strength of a 200.
5. A verified board is appended to `targets.json`, journalled in
   `boards_added.log`, and polled by the daily lane from the next sweep. If it
   produces matches, `refresh_fast.sh` promotes it into the 5-minute lane on
   Sunday.

Three boards arrived this way in the five days to 2026-12-02 —
`lever/baselane`, `greenhouse/zoominfo`, `ashby/redis` — and baselane earned a
fast-lane slot within a day of being found. The mail channel is now the
radar's main source of new boards.
