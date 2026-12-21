# Architecture and findings

Notes from building a job radar that reads eight applicant-tracking systems
directly. Most of this was learned by probing live endpoints and being wrong
first, so it is written down to save the next person the same afternoon.

---

## The premise

A careers page is a JavaScript app. It gets its job list from a public,
unauthenticated endpoint — the same one anyone can call:

```bash
curl -s "https://boards-api.greenhouse.io/v1/boards/gitlab/jobs"
```

A recruiter clicks *Publish* and that endpoint returns the job within seconds.
Aggregators poll the same endpoints on their own schedule, and search engines
have to crawl a mostly client-rendered page before they index anything.

Measured lag, from posting timestamps across ~16,000 requisitions:

| Source | Lag behind publish |
|---|---|
| ATS JSON API | seconds |
| Sitemap `<lastmod>` | minutes |
| Large aggregators | 1–7 days |
| Search engines | 3–20 days, inconsistently |

So the tool reads the source. Everything else is plumbing.

**The honest caveat, measured:** using true publication dates, the median
matched posting is **15 days old and still open**, and long-lived requisitions
are common — one had been open 713 days. Speed is a real edge on a handful of
reqs a week, not a general one. Anyone building this should know that before
optimising latency, and should verify that the "posted" field they are reading
means publication rather than last-modified.

---

## Pipeline

```
targets.json ──► FETCH ──► FILTER ──► HYDRATE ──► SCORE ──► DIFF ──► REPORT
  544 boards    ~56,500     ~200        ~200      ~200     new only
                postings   survive    descriptions
```

**The order is the only interesting part.** Full job descriptions for 48,000
postings is roughly 80 MB per run. Filtering on title and location first — both
available in the cheap list call — cuts that to ~200 detail fetches. Whole run:
**~215 seconds** for 544 boards expanded into 1,126 concurrent tasks. Job Bank
accounts for about half the growth from ~130s on its own: it honours a 5s
`Crawl-delay` on every request, list and hydrate alike, so a run with 16 Job
Bank finalists spends ~105s of that total waiting on purpose.

Workday and SuccessFactors targets fan out to one task per search keyword rather
than one per tenant — `adapters.expand()` asks the adapter — so a nine-tenant
sweep parallelises across the shared pool instead of running ten queries back
to back. The adapter decides per target, not per platform: a SuccessFactors
target carrying `"feed": true` reads the whole board in one request, so
`expand()` hands back a single task rather than ten copies of the same 9 MB
download. That change alone took a run from over two minutes to under thirty
seconds.

State is a SQLite table of seen URLs, so a run reports only what is new.

---

## Per-platform notes

### Greenhouse
`boards-api.greenhouse.io/v1/boards/{token}/jobs`. Clean JSON. `content=true`
returns the full description but inflates the payload — fetch descriptions
per-job in the hydrate pass instead.

**Use `first_published`, not `updated_at`.** This one cost real credibility.
`updated_at` is last-modified: a recruiter editing a six-month-old requisition
makes it look posted today. Measured across 13,528 postings:

| | |
|---|---|
| Median true age (`first_published`) | **49 days** |
| Median age implied by `updated_at` | **6 days** |
| Median understatement | **36 days** |
| Correct (0 days off) | only **17%** of postings |
| Off by 90+ days | **28%** of postings |

The worst case reported a job as one day old when it was first published 2,709
days earlier. A tool whose entire premise is freshness was reading the wrong
field — worth checking what a timestamp actually means before building on it.

`boards.greenhouse.io` now 301s to `job-boards.greenhouse.io`. Anything matching
on the old domain silently misses.

### Lever
`api.lever.co/v0/postings/{token}?mode=json`. The only adapter with a true
creation timestamp (`createdAt`, epoch ms) — everything else exposes
last-modified, which conflates a new req with an edit to an old one. Ships the
full description in the list call, so no hydrate pass needed.

### Ashby
GraphQL at `jobs.ashbyhq.com/api/non-user-graphql`. Where most recent scale-ups
are.

**The board-level type exposes no date field at all.** Asking for
`publishedDate` there fails validation, and because the endpoint answers HTTP
200 with `{"errors": [...], "data": null}`, the adapter read an empty board and
returned zero jobs — **silently, across every Ashby tenant**. A GraphQL API that
returns 200 on a schema error is a good argument for asserting on payload shape,
not status code.

Dates and descriptions both come from the single-posting query, where the
fields are `publishedDate` and `descriptionHtml` (not `descriptionPlainText`).

### Workday — five traps

The biggest enterprise platform and the most quirks.

**1. The country facet parameter is per-tenant.** The Canada GUID
`a30a87ed25634629aa6c3958aa2b91ea` is identical across every tenant on earth,
but the *name of the facet that takes it* is tenant-configured, and guessing
wrong returns HTTP 400 rather than an empty list:

| Tenant | Parameter |
|---|---|
| TD Bank | `locationCountry` |
| CIBC, RBC, BMO | `Country` |
| Sun Life, Manulife | `Location_Country` |

Query with `appliedFacets: {}` first, read the `facets` array, find the entry
whose descriptor is Country, cache it per tenant.

**2. `total` is returned only on page one.** Every subsequent page reports
`total: 0`, so a naive `while offset < total` loop stops after two pages.

The first fix for that was `while offset < 40` — which removed the crash but
*kept the cap*, at exactly 40 rows per query, for a long time afterwards. It
read as deliberate ("2 pages per query") rather than as a workaround, and
nothing reported the rows it was dropping, so the truncation was invisible until
a board was audited by hand. Measured when it was finally fixed: Manulife lost
rows on 4 of 13 queries (`automation engineer` 61, `support engineer` 59,
`platform engineer` 50, `systems engineer` 41) and RBC on 6 of 13 (`support
engineer` 93, `modern workplace` 80, `platform engineer` 70, `systems engineer`
65, `automation engineer` 60, `cloud engineer` 42). Recovering them raised a
full sweep from 149 matches to 154.

`limit` is not a shortcut: Workday caps it at 20 and answers **HTTP 400** above
that — loudly, unlike Amazon's `result_limit=500` returning `hits: 0`. Paging is
the only route. The loop now captures `total` on page one and pages to it,
stopping on whichever comes first: a **short page** (authoritative even when a
tenant omits or zeroes `total`, checked before `total` for that reason),
reaching `total`, or `WD_MAX_PAGES`.

Two things make this cheaper than it sounds. The old code already fetched a
useless second page whenever `total` was 21+, so Manulife goes 18 → 22 requests
and RBC 22 → 31. And it adds no burst pressure, because `_wd_sem` is held across
the whole function: extra pages lengthen one slot rather than widening
concurrency against a platform that rate-limits per tenant. A full sweep went
110.9s → 125.9s with **zero** rate-limit errors.

Hitting `WD_MAX_PAGES` is recorded in `WD_TRUNCATED` and printed in the run
footer. That register exists because silent truncation was the original bug and
a 300-row silence would have been the same mistake at a larger number — and it
earned itself immediately by catching a tenant the sizing sample had missed.

**Where the ceiling came from, and the one board that exceeds it.** The deepest
genuinely-selective query across the large tenants is TD Bank's `platform
engineer` at 123 (7 pages); RBC 93, BMO 84, Thomson Reuters 67, Manulife 61. So
15 pages covers all of them with room. CIBC is the exception and is left
truncating on purpose: its `searchText` works (`devops` → 5, a nonsense term →
0) but `linux` matches **489 of its 490** Canadian reqs, because the word lives
in CIBC's posting boilerplate rather than in 489 Linux jobs — page one of that
query is Mobile Mortgage Advisors. Raising the global ceiling to 25 to absorb it
would spend ~130 extra requests a sweep reading retail-banking listings that
`title_match` rejects at tier 0, while CIBC's real DevOps reqs are already
reachable through the cheap `devops` query. A tenant that genuinely needs deeper
paging gets `"max_pages"` on its own target instead of moving the global.

**3. Enterprise tenants are enormous.** One bank had ~1,029 open Canadian reqs;
paging all of them costs ~51 requests to then discard 98%. Sending keyword
queries and deduping on `externalPath` is far cheaper.

**4. Tenant names are not derivable.** Loblaw's Workday tenant is `myview`.
RBC's site is `RBCGLOBAL1`. Brute-forcing tenant/cluster/site combinations
returned zero hits across 1,755 attempts — the only reliable route is resolving
a real careers URL.

**5. A multi-location req has no city at all in the list call.** `locationsText`
collapses to the literal string `"2 Locations"` / `"3 Locations"`, and nothing
else in the row names a place. That classifies as `MULTI`, which is *kept* —
correctly, because it might include Canada — so the failure is not a dropped
posting but two quieter ones: the digest printed `2 Locations` where a city
belongs, `provinces` came back empty so `--province` could not see it, and a req
open only in Bratislava and Madrid arrived looking like a Canadian candidate.
Measured on PwC and Manulife together: five matches, four of them placeholders,
one of those genuinely non-Canadian.

The fix costs no extra requests, because the detail call is already fetched by
the hydrate pass and carries the real set — `jobPostingInfo.location` is the
primary and `.additionalLocations` is the rest. So hydrate repairs the location
and recomputes the geography pass 1 derived from the placeholder (`bucket`,
`provinces`, `arrangement`), and `main()` re-applies the geography filter
afterwards for exactly those rows. `Senior Platform Engineer` now reads
`Toronto, Ontario / Waterloo, Ontario` with `provinces=['ON']` instead of
`MULTI` with none, and the Bratislava req is dropped — counted in the run footer
as `N dropped once "N Locations" resolved`, so a jump in that number means a
board started collapsing its locations rather than that the search narrowed.

Deliberately **not** done by parsing the city out of `externalPath`. The slug
carries one (`/job/Toronto/…`), but a hyphen is both the separator and part of
real place names — `Toronto-Ontario`, `Los-Angeles-Del-Rey`, `Saint-Laurent` —
so there is no reliable split, and it would have given one city where the point
is that there are several.

Descriptions live at `/wday/cxs/{tenant}/{site}{externalPath}` and include an
exact `startDate`, which beats the list view's "Posted 12 Days Ago". Without
them, Workday postings score on title alone and systematically lose to platforms
whose descriptions are cheap to fetch.

### SuccessFactors — two themes, four traps, and a feed worth more than both

Two ways in. The search page renders server-side, which is workable but full of
traps; and a per-tenant RSS feed that is the best-shaped source on the platform
(below). The scrape path first:

**1. Two different themes.** Most tenants use a table (`<tr class="data-row">`);
others use tiles (`<li class="job-tile">`) with **no location column at all** —
the location is only in the URL slug
(`/job/Toronto-CIVIL-ENGINEERING-TECHNOLOGIST-ON-M5V3C6/`).

**2. Anchor attribute order differs between them.** The table theme writes
`<a href=… class="jobTitle-link">`; the tile theme writes
`<a class="jobTitle-link" … href=…>`. A regex requiring href first matches
nothing on half the tenants and fails silently.

**3. The date it shows is not a posting date.** The only sortable date field is
`referencedate`, and SAP's own documentation is explicit: the Reference Date
*"is not the date when the job was posted in RCM"* — it is set when the job is
first imported into RMK and then **cycled every 28 days automatically** to keep
content fresh for SEO. The real posting date (the RCM Start Date) is *"not
viewable on the RMK career site"* at all.

Verified empirically by sorting each board ascending — the oldest date on the
entire board:

| Tenant | Oldest date anywhere on the board |
|---|---|
| Scotiabank | 28 days ago |
| Rogers | 29 days ago |
| Telus | 28 days ago |
| Canada Life | 28 days ago |

Across boards of several hundred requisitions, **nothing is older than the
cycle length**. Any age computed from this field is meaningless. The adapter
reports SuccessFactors postings as *age unknown* and carries the reference date
labelled as what it is, rather than inventing a freshness number.

**4. Query handling is hostile.** Multi-word `q=` values are OR'd into noise —
`q=site reliability` returns anything matching *"site"*. Use single tokens. And
adding `sortColumn` makes the endpoint **ignore `q=` entirely** and return
everything by date, which looks like a working search returning irrelevant
results.

#### The feed: `"feed": true`

RMK also publishes a **Google-Jobs RSS feed of the entire board**, and where a
tenant serves it, it beats everything above: **one request** returns every
posting with the **full description inline**, so the target needs no keyword
fan-out (`expand` returns a single task) and **no hydrate pass** at all. It is
the Teamtailor shape — the whole board, dates and descriptions in one GET —
arriving on the platform we had written off as the worst-shaped here.

It is also the only way into some tenants. Deloitte Canada runs RMK's newer
`SearchResultsUnify` theme, which renders **no result rows server-side** —
`SF_ROW` and `SF_TILE` both find zero on a page that looks completely normal in
a browser — and fetches them by XHR from `/services/recruiting/v1/jobs`, which
`careers.deloitte.ca/robots.txt` **disallows**. The scrape path cannot work and
the allowed path is better anyway: 609 postings, all Canadian, in one request.

Four traps, every one of them silent:

**1. The path is a catch-all on the file extension, not an endpoint.**
`/sitemap.xml`, `/jobs.xml`, `/feed.xml` and `/totally-bogus-path-xyz.xml` all
return **byte-identical** bodies. A 200 here says nothing about the path being
right — the same silent-success class as Oracle's unvalidated `siteNumber` and
SmartRecruiters' `totalFound: 0`. Confirm a new feed by its `<item>` count and
`g:employer`, never by the status code.

**2. `<description>` is CDATA holding *escaped* HTML, and the tag stripper eats
all of it.** The field is `<![CDATA[&lt;p&gt;…]]>`, so the **only literal angle
brackets in 14 KB of job description are the CDATA delimiters themselves** —
and `fetchcore.TAG` is `<[^>]+>`, which therefore matches the whole description
as a single tag. Measured: `strip_html` on the raw field returns **1
character**. Every posting would have been scored on its title alone, which on
this board is the difference between *Senior DevOps Engineer - Healix* scoring
**61** and scoring **10**. `_feed_field` unescapes **before** stripping; the
ordering is load-bearing, and `test_pure.py` asserts both the bug and the fix.

**3. `g:expiration_date` is not a date.** It is the *same value for every
posting on the board* — `2026-11-27` for all 609 — which is the 28-day
reference-date trap above wearing a new hat. Age is reported as unknown rather
than as a number that means nothing, so `--max-age` cannot suppress a stale req
on a feed target.

**4. The title repeats the location.** `Senior DevOps Engineer (Toronto, ON,
CA, M5H 0A9)`, true of 609 of 609. It is stripped only when it matches
`g:location` **exactly**, because titles legitimately end in a parenthetical —
`Senior Cloud Infrastructure Engineer - Operate (Future Opportunity)` has both.

**Cost, and why it is not in the fast lane.** The whole board is 9.16 MB plain
and 1.53 MB gzipped (13.3s → 2.8s), so `get_text` grew an opt-in
`accept_gzip=True` rather than turning compression on for all 400+ tasks in a
sweep. 26 sweeps a day on the 30-minute lane is the right trade; 156 on the
5-minute lane is not, so `make_fast.py` excludes any target carrying `"feed"`
**by shape rather than by name** — the platform itself stays in the fast lane
for the 14 ordinary kilobyte-sized tenants, and the next feed board inherits
the protection without anyone remembering to add it.

**Not yet switched over.** The feed is per-tenant, not universal:
`jobs.rogers.com` and `jobs.scotiabank.com` serve it, while `careers.telus.com`
and `jobs.toronto.ca` serve a real XML sitemap at the same path. Moving the
existing 14 tenants onto it would trade 10 keyword queries plus a per-posting
hydrate for one request, but it is a separate change needing its own
before/after measurement: `SF_QUERIES` reaches titles the feed surfaces
differently, and the search page carries a reference date the feed does not.

### Phenom — often just a skin, and `postedDate` lies

Same trap as Greenhouse: `postedDate` is a repost/refresh stamp and `dateCreated`
is the origin. One requisition showed `postedDate` 2026-09-03 against
`dateCreated` 2026-06-26 — 69 days understated. Report the origin; carry the
repost date separately, since a recently refreshed old req is a signal the
recruiter is actively working it.

Ships its jobs inline in a `phApp.ddo` script block; paginate with
`?from=N&s=1`. But check a job's `applyUrl` first: for two major banks it
pointed at `myworkdayjobs.com`. Phenom was a front-end over Workday, and polling
the Workday tenant directly gives structured locations and full descriptions
instead of parsed HTML.

---

## Location classification

Deciding whether a posting is reachable from one country turns out to be the
subtlest part of the system, and it broke three times — every time from
substring matching.

| Bug | Cause |
|---|---|
| `"United States of America"` classified as North-America-remote | `"amer"` matched inside "A**mer**ica" |
| `"Hamilton, New Zealand"` classified as Canadian | `"milton"` matched inside "Ha**milton**" |
| `"Hamilton, New Zealand"` again | region marker `" on,"` matched "Hamilt**on,**" |

All three were `substring in string`. Everything now matches on word boundaries.

Two further refinements were needed:

**Ambiguous city names.** London, Victoria, Vancouver, Burlington, Cambridge,
Hamilton, Richmond, Halifax and Kingston all exist in multiple countries.
`"Burlington, MA"` and `"Melbourne, Victoria, Australia"` were both being read
as Canadian. These now require a province or country qualifier *and* the absence
of a foreign marker.

**`", CA"` is genuinely ambiguous.** It means California on US boards and Canada
on SuccessFactors (`"Toronto, ON, CA"`). It is excluded from the US-state list;
US cities are caught instead by having no Canadian marker at all.

The test suite for this function is 29 cases and worth keeping.

---

## What is not reachable

Three dead ends, all verified, all worth not re-discovering:

**Bot-protected.** One major Canadian ATS sits behind Radware Bot Manager —
every request redirects to a validation challenge, including with full browser
headers. Getting past it is fingerprint spoofing; it would break on every rule
change and risks an IP ban on a site a user may need manually.

**Client-side rendering with no discoverable endpoint.** One platform is not bot
blocked but renders jobs client-side, and the search endpoint appears in none of
its fourteen JS bundles. It needs a headless browser, probably per tenant.

**Custom careers SPAs.** Nine large employers return HTTP 200 with no ATS
signature **and no sitemap in robots.txt**, so even sitemap-diffing does not
reach them. These are a manual list, not an automation target.

---

## Coverage is an allowlist, not a crawl

No platform exposes a "list every board" endpoint —
`boards-api.greenhouse.io/v1/boards` 404s, Lever's 404s, Ashby's needs auth. The
only way to widen coverage is to take real company names and test each one.

| Platform | Approximate customers |
|---|---|
| Workday | ~11,000 tenants |
| Greenhouse | 7,500+ |
| Lever | ~5,000 |
| SuccessFactors | ~4,000 |
| Ashby | 2,700+ |
| Phenom | ~1,000 |

469 boards is roughly **1%** of that. Worth stating plainly rather than implying
completeness.

### Diminishing returns, measured

| Effort | Result |
|---|---|
| 163 → 366 boards | **+4 matches** |
| 94 employers hunted for tenants | 6 tenants → **+4 matches** |
| 12 VC portfolio pages | 17 boards → ~0 matches |
| +90 SmartRecruiters tenants | **+15 matches** |
| +1 Taleo tenant | **0 matches** |
| 5 Alberta public-sector employers | **+1 match** |
| 36 staffing agencies fingerprinted | 2 boards → **+3 matches** |
| 1 in-house ATS (Amazon Canada) | 425 postings → **+1 match** |

The funnel explains it:

Measured when the radar polled 374 boards and scanned 19,500 postings. The
absolute numbers have since roughly doubled (469 boards, ~49,200 scanned); the
stage-by-stage proportions are the point, and they have not moved.

```
19,500 scanned
  11,900  not reachable from the target country   (67%)
   2,900  explicitly US-only                      (17%)
   2,950  reachable                               (17%)
     210  + matching title                        (1.2%)
      60  + score and recency thresholds
```

Two thirds of what a new board returns is geographically irrelevant. Nine
Workday tenants produce more matches than 190 Greenhouse boards, because
enterprise tenants are dense with roles in one country. **Adding boards is the
obvious lever and nearly the worst one.**

---

## what the mail channel pushes, and the four things it refuses to push twice

The mail lane exists to reach what the poller cannot, so **nothing is ever
removed from its digest** — a dropped row is a missed job, and that is the one
failure this channel must not have. Filtering happens only at the **push and
the tracker write**, and only on evidence. The digest prints the reason beside
every row it is holding back.

Four suppressions, each from a real alert that buzzed the phone on 2026-10-27:

**1. It is already in your tracker.** Mail postings do not appear in `live` or
`seen` at all — those are the ATS poller's tables and hold **no linkedin.com
URLs whatsoever** — so neither one can tell you a mailed job is one you already
have. `append_to_tracker` always deduped against the tracker itself, which is
why a repeat never produced a duplicate *row*; `--notify` did not, so it buzzed
anyway. A GCP SRE role at J&M Group was pushed as new while the tracker held it
as `applied` from the day before. The same check also covers the `dismissed`
table: 165 jobs had been dismissed in the web app and every one of them was
eligible to be re-pushed from mail.

**2. You already applied to it.** LinkedIn mails a confirmation when you
apply, and renders the job you applied to exactly like an alert row. Only the
dated form `Applied on October 28, 2026` is matched — a bare "Applied" also
occurs in prose ("Applied Sciences"), and dropping a real posting is the worse
error of the two.

**3. The same employer has already posted that exact title.** The mail and the
ATS board rarely spell a company the same way: `seen` held *Associate, DevOps
Engineer* at **BMO** while the mail said **BMO Capital Markets**, so exact
string equality made the night's one real duplicate a near-miss and it went to
the phone. Companies are compared as **token subsets** after the legal suffix
comes off, never as substrings — `"interac"` sits inside
`"guesttekinteractiveentertainment"`, and raw containment would have dropped a
real GuestTek posting. Measured across all **11,325** company pairs in `seen`:
zero false merges. An earlier draft also stripped `canada` as a generic word
and merged **Canada Life with Sun Life**, which is why the generic list holds
only corporate-structure words.

This matcher is deliberately **not** the one `report_employers` uses. There,
crediting "BMO Capital Markets" to "BMO" would hide a board worth adding, so it
refuses to; here the cost runs the other way, and under-matching buzzes the
phone with a job you already have. Same two names, opposite correct answers.

**4. We have been carrying it for a week.** 24 hours old is fine; a week is
not. The honest part first: **LinkedIn alert mail carries no posting age at
all.** Measured across 15 job segments in 6 messages — not one contained "2
days ago", a date, or anything like it; the only badges are *Actively
recruiting*, *Easy Apply* and alumni counts. The pages cannot be fetched
either. Estimating age from the job id was tried and rejected: the per-day
*maximum* id creeps ~170k while the per-day *minimum* swings by tens of
millions, and the max is not even monotonic across days, so any day count from
it would be invented. So `mail_role` records when **we** first saw each URL.
A job new to us is always pushed however old LinkedIn's copy may be, because
suppressing on a guess loses real postings; one we have been carrying for
`--stale-days` (7) stops buzzing. True age on day one remains unknown, and the
only trustworthy evidence of a *closed* req is the board cross-check below.

**Labelled, not suppressed:** LinkedIn pads a message with blocks it chose
itself — *similar jobs you may be interested in*, *People also viewed*. Those
are not alerts you subscribed to, and they carried the oldest ids in the batch,
but they are still real jobs: the three under J&M Group's heading were
Keyfactor, Borrowell and CARET DevOps roles in Toronto. They are tagged in the
digest and still pushed. `_reco_ids` refuses to tag anything unless a job
anchor appears *before* the heading, because `Jobs similar to <title> at
<company>` is a digest's own top-of-message header and keying on it would
relabel — and, in the draft that removed rows instead of tagging them, delete —
every row in the message.

**Measured effect on that night's batch:** 20 roles in, 20 roles still listed,
push 10 → 7. The three removed were the BMO duplicate, the J&M role already
applied to, and a Broadridge role already dismissed in the web app. No
legitimate new job was lost.

### expired: make it observable, not guessed

A `linkedin.com/jobs/view/{id}` link **cannot be checked** — `verify_tracked`
skips those hosts deliberately, so **98 tracked rows sit with no fetchable
state** and a closed req stays in the tracker looking open. That is the real
shape of the *expired* complaint, and there is no way to ask LinkedIn.

The fix is not to infer closure. `report_employers` now returns its findings
as data alongside its markdown, and where it **verified** an employer's board
by finding the mailed title on it, the matching posting's own URL is the same
req on a host the expiry check can read. That URL becomes the row's apply
link. Measured on Capco: mailed as
`linkedin.com/jobs/view/…`, resolved to
`job-boards.greenhouse.io/capco/jobs/7765458`, and
`verify_tracked.skipped()` returns **True** for the first and **False** for the
second. Nothing about expiry is predicted — the row simply becomes checkable,
and the 08:25 run finds it closed on the day it closes.

Two consequences fall out for free. The ATS URL is compared against `live`
like any other, so a req the poller already holds is now recognised as
already-found instead of pushed as new; and the apply link points at the
employer rather than at an aggregator.

The URL is used **only** for the exact title the board match was made on. An
employer can appear in one week's mail under several titles and the cached URL
belongs to whichever one matched; attaching it to another row would point an
application at the wrong req.

**What was NOT done, and why.** The obvious move is to suppress the push on
the `unverified` verdict — a live board that does not list the mailed title.
It reads like proof the req closed. It is not. Of the nine `unverified`
employers cached on 2026-10-28:

| employer | board | postings | what it actually is |
|---|---|---|---|
| Accenture | `recruitee/accenture` | 2 | a Recruitee **demo account** (see `_recruitee_note`) |
| Synechron | `recruitee/synechron` | 1 | the same demo-account class |
| Nasdaq | `greenhouse/nasdaq` | 2 | already documented as a satellite board for a different entity |
| ControlUp | `lever/controlup` | 11 | plausibly the real board, req plausibly closed |
| DV Trading, Enterprise Solutions, FLINT, Relay, Vaco | — | 8–75 | unknown |

Acting on that verdict would have silenced real Accenture, Synechron and
Nasdaq roles on the strength of a demo account's contents.
`resolve_employer`'s own docstring says the verdict means "closed **or** a
lookalike" and that it cannot tell which — it is the check that correctly
rejected `greenhouse/nasdaq` in the first place. So it is printed beside the
row as a caveat and **never used to withhold one**. At least a third of it
points the wrong way, and the wrong way loses jobs.

**Still open:** the 98 rows already tracked under a mailed link keep their
unverifiable URL; only rows resolved from here on get a checkable one.
Rewriting the existing ones would mean editing `applications.md`, which
carries third-party contact details, so it is not done unprompted.
Ageing is the only signal those rows get, and `AGGREGATOR_STALE_DAYS` was
**dropped from 45 days to 10** on 2026-10-28: *"the jobs might be 24 hours
old, that is acceptable, but a week old"* is the standard they are read
against, and 45 days is nowhere near it. 10 rather than 7 because the `Found`
date is when **we** first saw the posting, not when it was published — it
already undercounts the req's real age, so a few days of slack keeps a job
that is merely a week old out of the label.

Measured before changing it: of the 76 LinkedIn rows in the tracker the
**oldest was 5 days**, so nothing was relabelled on the day and it starts
applying around 2026-11-07 as the rows tracked from 2026-10-23 onward age past
it. The old value had never fired once — the web app reported `stale 0`. The
threshold and its boundary are unit-tested rather than left to fire first on
live data, including that a row found *exactly* 10 days ago is not yet stale
and that a row with no `Found` date is never labelled.

Lowering it is safe because `stale` is a label and never a deletion
(`purge_expired.py` keys on `expired`), and a test asserts that the ageing
path cannot write `gone` — if it ever did, lowering this would start
destroying application records instead of surfacing them.

## the tracker refuses a duplicate by SOURCE, because reqs are indistinguishable

`append_to_tracker` has always deduped on the URL: the posting's link, plus
every URL in the `dismissed` table. That catches the same posting arriving
twice under the same link, and it is why rows never duplicated even while
pushes did. It cannot catch one job arriving down two different channels.

The case that forced this: the Deloitte Azure req came in from a LinkedIn
alert as row **387**, located "Canada", scoring **14**, and again from the
SuccessFactors feed as row **518**, located "Toronto, ON, CA", scoring **36**.
Two rows, two URLs, one job.

The obvious fix — suppress a new job whose company and title already appear —
is wrong, and the tracker itself says so. Three rows:

| row | company | title | location | req |
|---|---|---|---|---|
| 278 | TMX Group | DevOps Analyst | Montreal - 1190 av. des Canadiens | R-6461 |
| 279 | TMX Group | DevOps Analyst | Toronto - 100 Adelaide St W | R-6462 |
| 280 | TMX Group | DevOps Analyst | Montreal - 1190 av. des Canadiens | R-6460 |

278 and 280 share a company, a title, a location string **and a day**. They
are still two separate requisitions. Scotiabank's two "Cloud Engineer" rows
(#15 and #208) are likewise two reqs, two weeks and two postal codes apart.
Keying on company+title would have hidden three real openings.

Location cannot rescue it either. The tracker's `bucket` field is `CA` for 67
of 77 rows — it is a geography filter, not an office — and the cross-source
case has *deliberately* mismatched locations, because LinkedIn says "Canada"
where the ATS says "Toronto, ON, CA".

**The signal that separates the two cases is the source.** One board listing a
title twice is advertising two reqs; two different channels carrying it once
each are syndicating one. So a duplicate requires:

- the same folded company, and
- the same folded title, and
- a **different** source, and
- compatible locations — equal, or one too vague to contradict the other, or
  one a refinement of the other ("Toronto, ON, CA" vs "…, M5H 0A9"). Two
  different postal codes are *not* compatible, which is what keeps
  Scotiabank's pair apart.

Folding is case-insensitive on purpose: `applications.md` carries both
`Greenhouse` and `greenhouse`, and if those read as two sources then two reqs
off one board look like a duplicate and one is dropped. There is a test.

A row releases its claim when it is `rejected`, when its URL is in
`dismissed`, or when `verify_tracked` has marked it `gone` or `stale` — the
same title reappearing after that is a new opening, not a duplicate of a dead
one. `applied` keeps its claim: you already dealt with that job.

### the asymmetry runs the other way here

For the alert dedupe, over-claiming is correct — under-claiming buzzes the
phone. For the tracker it inverts. A missed duplicate costs one row dismissed
with a click. A wrong match costs a job that is **never seen and never
reported**. So this guard keeps the row whenever it is unsure, and every
suppression is printed with the row number it matched:

```
   not tracked: Cloud Engineer, Azure at Deloitte Canada - already row #387 under a different source
```

That line is the whole safety argument. A bug in the matcher shows up as a
visibly wrong suppression message rather than as a job that quietly never
arrives.

**Measured before shipping:** replaying the guard over all 77 rows of the real
tracker, in order, asking of each row whether the rows before it would have
suppressed it — **0 suppressions**. It does not fire on any collision that
exists today, and the two it could have fired on are the ones it must not.

What it deliberately does not catch: the same job on two different boards with
two different titles, and the same req re-posted under a new ID after the old
one went `gone`. Both need the job description to detect, and both are the
cheap error.


## the mail pipeline resolves employers by NAME, because a LinkedIn alert has no board in it

`inbox.py --boards` has always read ATS account tokens out of the links in an
alert email. That works for mail sent *by* an ATS, and it cannot work at all
for the sender that dominates the channel. A LinkedIn digest links only to
`linkedin.com/jobs/view/{id}` — there is no Greenhouse token, no Lever token,
no careers host anywhere in the message — so `board_from_url` has nothing to
read. The measured consequence: **135 of 345 tracked rows (39%) are LinkedIn
URLs**, each one a posting with no board behind it, which is why a role could
be read on the phone and then never be found in the web app by company.

The employer's **name** is the only handle such a message gives. Turning that
name into a board is `discover.resolve_employer`, and `inbox.py --employers`
runs it over every employer the mail names.

This is the one expansion channel that escapes the verdict in *Coverage is an
allowlist* above — "adding boards is the obvious lever and nearly the worst
one". Brute expansion sweeps 425 Amazon reqs to find one match. This is
**demand-driven**: the employers that turn up are the ones already mailing
about these titles in this geography, so the Canada density is far higher than
anything a remote-jobs directory produces. The first 11 boards it found run
trolley 23/26 Canadian, smiledigitalhealth 12/16, shyftlabs 17/25,
coconutsoftware 3/3, layerzerolabs 6/7, maintainx 98/197.

### a name probe plus HTTP 200 is not identity, so there are two checks

An earlier expansion pass added four boards that answered 200 under a
plausible name and belonged to somebody else. A token is only vetted here when
it passes both of:

1. **Identity — the title from the email is still listed on the board.** This
   evidence is specific to this channel and available nowhere else in the
   tool: the employer is in the mail *because of that requisition*, so a board
   still carrying it is that employer's board and not a lookalike. It is what
   rejected `greenhouse/nasdaq`, which answers 200 with two postings — an AVP
   and a sysadmin — and nothing resembling the mailed `DevOps Cloud Engineer`.
   Matching is containment in either direction, because the two sources trim
   differently (the mail said `Cloud Engineer`, Smile Digital Health's board
   says `Cloud Engineer, Automation (Remote Ontario)`), with an 8-character
   floor so `SRE` cannot match half the internet.
2. **Value — the board carries a matching title in a location the radar would
   keep.** Measured on the board's own contents, deliberately *not* on the
   alert's title: an employer worth polling can easily appear in one week's
   mail under a Sales req, and dropping Autodesk on that basis would be the
   expensive mistake — the same reasoning that makes `all_job_links` ignore
   the title filter. It is also what keeps a seniors' home that mailed one
   `Second Cook` out of `targets.json`.

   Both halves are the tool's own existing definitions — `title_match` and
   `classify_location` — so the test asks exactly "would this board ever have
   shown me a row" rather than inventing a second rule set. The location half
   is not decoration. `ashby/ramp` carries 173 postings, 25 of them Canadian
   and 3 with matching titles, but the matching three are all New York and San
   Francisco, so the intersection is empty; a title-only test would have added
   it for nothing. `ashby/cerebras` has 7 in the intersection. Without the
   location half an auto-adding nightly job drifts into exactly the board
   bloat that *Coverage is an allowlist* warns about, and because a miss is
   re-probed once `stale_days` elapses, a US company that later opens a
   Toronto infra req is picked up then rather than never.

   `title_match`'s second argument is the **company**, not the platform — it
   is what decides `is_vendor`, and a vendor-family title only counts at a
   vendor. The adapters set each posting's company to the board token, which
   is what the sweep passes, so this passes the same thing. Judging a board by
   different inputs than the sweep uses is how a token gets added that then
   behaves differently in production.

Only `verified` — both checks — is ever added. `unverified` and
`no-target-roles` are reported and left alone.

The two checks also catch a trap this repo has already paid for once.
`recruitee/accenture` resolves from the mail, answers HTTP 200 and returns 2
postings — and it is the **demo account** documented in `_recruitee_note`, one
of five that were added on the strength of a status code in an earlier pass and
later removed. Identity rejects it, because `Senior Marketer (Sample)` is not
the title that was mailed.

The identity check has one honest failure mode: **mail is days old and a req
can close before the probe runs.** MaintainX verified on
`Site Reliability Engineer` one afternoon and failed the same check 40 minutes
later, because the board had gone 197 → 195 postings and that req was one of
the two. The mitigation is to pass *every* title the employer appeared under,
not one — MaintainX re-verified immediately on
`Infrastructure Developer, Platform Engineering`.

### the logo `alt` is where the employer name actually lives

A digest glues the company onto the end of the title with no delimiter —
`Infrastructure Engineer ElevenLabs` — and the old subtraction rule could only
recover it when the title had its own anchor to subtract. The employer name is
present as a *field* in exactly one place: the `alt` of its logo image, inside
that job's own segment.

Measured over **349 records from 65 digests** across a fortnight:

| | before | after |
|---|---|---|
| records parsed | 349 | 349 |
| with an employer name | 305 | **348** |
| titles the rules match | 226 | **232** |
| records lost | — | **0** |

Used as a fallback rather than a replacement: on all 305 the subtraction rule
already got right the two agree, differing only by a trailing period. The rule
is not wrong, just incomplete.

Naming the employer then unlocked two things that were impossible without it.
The company can be **cut off the end of the title**, so `DevOps Analyst TMX
Group` is filed as `DevOps Analyst` — a title carrying the employer's name
scores against the wrong blob. And where every anchor in a segment was chrome,
the title can be recovered by subtracting the company off the row instead,
which is how adidas' `Platform & Site Reliability Engineer`, BDO's `DevOps
Engineer - New Grad (January 2027)` and four more stopped being filed under
`Learn why we included this.`

That last bug is worth recording for how it was fixed. Blocklisting the junk
anchor by name fixed six rows and immediately mis-titled eight others as
`Help`, then as `Manage recommendations` — the account footer falls inside the
last segment and every one of its links is a plausible 4-to-140-character
string. The durable fix is structural: **consider only anchors whose href
points at this segment's own job id.** A footer link never does, so LinkedIn
cannot add a seventh one and break it again.

### the request budget is the design constraint

Probing names is the only thing in the tool that fires dozens of requests at
one host in seconds, and an unpaced run of it has drawn 429s from Ashby
before. Three measures keep it affordable:

- **Tiered variants.** Tier 1 is the plain concatenation, the dashed form, and
  both with any legal suffix stripped; tier 2 adds `+inc`, `+hq`, `+labs` and
  the rest. Of the 12 boards this channel has found, **all twelve answered on
  tier 1** — not one needed a dash or a suffix. Tier 2 is ~80% of the requests
  (48 per miss against 12), so the nightly run stops at tier 1 and
  `--employer-deep` turns it on for a backfill. Stripping the legal suffix is
  what makes `Tecsys Inc.` probe `tecsys` at all; only true suffixes are
  stripped, never descriptive words, because taking `Solutions` off
  `Enterprise Solutions Inc` would probe `enterprise`, a live Recruitee *demo*
  account (see `_recruitee_note`).
- **A 404 is an answer, not a blip.** `discover._fetch` retried every failure
  twice with 1.5s and 3.0s of backoff, which turned a definitive "no board"
  into 4.5 wasted seconds — and a miss 404s on nearly every variant. Ruling an
  employer out took **~30s before, ~4s after**; only `408/425/429/5xx` are
  retried now. `job_radar._req` deliberately keeps retrying everything, because
  there a blip silently drops a whole board from a 1,100-task sweep.
- **Everything is cached** in `employer_board`, keyed on the name. A fortnight
  of mail names ~200 distinct employers; re-probing all of them nightly would
  be thousands of requests a day at four hosts to re-learn what it already
  knew. A miss is re-probed after 60 days — a company without a board today may
  have one next quarter — and a hit never needs re-probing, because the board
  either entered `targets.json` or is reported again from cache for free.

The scan and the title fetch are also split: the cheap single-request probes in
`PROBES` rule names out, and only the winning token is read through the
radar's own adapter, which is the one that has to agree with what the sweep
will later see. One expensive call per employer instead of up to 36.

### "no board found" must not mean "not already polled"

A name probe covers the four platforms whose account names are guessable, so a
tenant-based board always comes back dead. The first run of the report believed
that and listed **RBC, BMO, Manulife, Scotiabank, TMX Group, PwC Canada,
Interac, Strathcona Resources, Amazon and Insight Global** under "no board
under any name variant" — every one of them a board the radar had been polling
for weeks on Workday, SuccessFactors, Phenom or an in-house adapter. The report
was telling you to go hunt careers URLs for boards you already had.

The already-polled test therefore runs against every platform in
`targets.json`, matching the employer name and its legal-suffix-stripped form
against both the string tokens and the `name` of every dict target. It matches
on those two forms and never on a prefix: `Interac Corp` has to reach the
Workday target named `Interac`, but `BMO Capital Markets` stays listed as
missing rather than being silently credited to `BMO`. Over-claiming here
*hides* a board worth adding, which is the more expensive of the two errors.

### what it cannot reach

Every enterprise it misses, it misses structurally. `--company` probing covers
Greenhouse, Lever, Ashby and Recruitee, whose account names are *guessable from
a company name*. Workday, SuccessFactors, Taleo and Oracle are **tenant-based**
— Loblaw's Workday tenant is `myview` — so no token guess can ever find them.
BMO, WestJet, Tecsys, CI Financial, Tangerine, Porter Airlines, Roche, Alstom,
Broadridge, Livingston, OCS, MDA Space and Stikeman Elliott all came back dead
for that reason and not because they are unreachable. Each needs one
`discover.py --url <careers page>`, which costs a single request but requires
the careers URL — the one input this pipeline cannot derive.

---

## title rules: a tier-0 title is invisible, not merely ranked low

`title_match` is the gate. A title it scores 0 never reaches `score()` at all,
so a recall gap there is categorically worse than a weighting gap - the posting
does not appear anywhere, at any threshold.

Measured on 205 distinct titles from a fortnight of real alert mail: 111 were
infra-shaped and **15 scored tier 0**. The causes were specific, not diffuse:

| missed title | why |
|---|---|
| `DevSecOps Engineer` and 4 variants | `\b(devops\|dev-ops)\b` cannot match *devsec*ops |
| `Dev Ops I`, `Dev Ops II, Public Cloud` | the space form was absent |
| `Kubernetes (K8S) / HPC Engineer` | `\bkubernetes\s+engineer` demands adjacency |
| `Platform Administration Lead` | only `platform engineer` existed |
| `VMware Cloud Foundation (VCF) Operations Engineer` | `cloud operations` demands adjacency |
| `Software Engineer - Infrastructure` and similar | the rule needs `infrastructure` BEFORE the role noun |

Adding rules is monotonic - `title_match` returns the best tier among all
matching rules, so a new rule can only raise a title, never lower one. The A/B
over the 56,524-posting snapshot confirms it: **0 titles lost a tier.**

### the broad fix was wrong, and only measurement showed it

The obvious rule for the last row is "`infrastructure` anywhere AND a role noun
anywhere". It admits **268 postings, 194 distinct titles** - and the additions
are `Specialist, Infrastructure Planning`, `MEP Engineer - Building &
Infrastructure`, `Engineer in Training I Infrastructure Planning`, `GIS Industry
Solutions Specialist - Infrastructure`, `Manager, AMS/SAP Platform
Administration`, `Sr Program Manager, GTM Platform Operations`, and a wave of
`Senior Java Engineer - Core / Infra - Elasticsearch`. Civil engineering, SAP,
GIS sales, programme management and backend software - almost none of it this
search. Constraining it to adjacent-reverse order still admitted 56.

So that rule was **dropped**, and the three that survived were each measured on
their own against the same snapshot:

| rule | extra postings admitted | verdict |
|---|---|---|
| `dev[\s-]?sec[\s-]?ops\|dev[\s-]?ops` | 21 | kept - nearly all real DevSecOps reqs |
| kubernetes/k8s within one word of `engineer` | **1** | kept - the unbounded form admitted 19 coding roles |
| `platform (operations engineer\|administrat…)` | 14 | kept - requiring the role noun kept out 22 PM/support roles |
| `cloud …(≤26 chars)… operations engineer` | **0** | kept - free; the title it rescues arrives by mail |
| `infrastructure` + role noun anywhere | 268 | **dropped** |

Net: **36 newly matched, 0 lost**, and 9 of the 36 also clear the location and
level filters - `Data Platform Operations Engineer` at Scotiabank Toronto,
`Senior AI Platform Operations Engineer` at EQ Bank, `Senior IT Platform
Administrator` at Desjardins, `Dev Ops` reqs at Conga and David Aplin.

Two details that matter for anyone widening these further. The
`(?<!power )` lookbehind on the platform rule is load-bearing: `Power BI & Power
Platform Administrator` is an M365 reporting role and it arrived in the same
fortnight of mail as the titles above. And `Manager, AMS/SAP Platform
Administration and Support` still matches, harmlessly - `level_of` reads
`Manager` as exec, which is -10.

---

## body negative signals: measured, and NOT implemented

The plan was to penalise two things the scorer cannot see, because `level_of`
reads seniority from the title and nothing read the description at all: US
security clearance or citizenship requirements, and demands for far more
experience than the profile has. Both were abandoned on measurement, and the
reason is recorded here so it is not re-attempted.

**US clearance is not what the pattern was finding.** A loose regex
(`security clearance|ts/sci|top secret|secret clearance|us citizen|…`) flagged
10 of the 135 hydrated JDs at a median score of 23 - above the notify threshold
of 15, which looked like a real problem. Reading the matches, **all ten are
Canadian**: five say "ability to obtain and maintain a **Canadian government**
security clearance", one requires **Reliability** status, one "reliability
status security clearance", and one wants an active Top Secret clearance in
**Ottawa**. These are Government-of-Canada and Ottawa defence roles - desirable
in a Canadian search, not disqualifying - and one of them is the
highest-scoring posting in the corpus at **50**. Penalising them would have
demoted the best match in the corpus.

A tightened, genuinely US-specific pattern (`U.S. citizen`, `TS/SCI`, `public
trust`, `ITAR`, `green card`, `authorized to work in the United States` without
a nearby `canada`) matches **0 of 135**. Six JDs carry Canadian clearance
language and none of them trip it, which is the control that proves the
tightening works - but with no positives there is nothing to score.

**Experience demands point the wrong way.** JDs demanding 10+ years alongside
the word "experience" score a median of **29** against a corpus median of
**27**. Asking for more years correlates with a slightly *better* keyword match
here, because those are the deep infrastructure reqs. Senior titles are already
handled where they belong, by `level_of`, at -2.

The honest conclusion is that on the corpus available, body negative signals
are a solution to a problem that is not there. The eligibility question is real
but it lives in the **US-ONLY pile that the location filter already drops**,
not in the postings that survive it.

### two claims that measurement killed

Recorded because both sound obviously true and both are false here.

**There is no length bias.** `r(blob length, score) = +0.06`, and the median
score is identical - 25.0 - in the shortest and longest quartiles of the
corpus. No length normalisation is warranted. The one caveat: hydrate truncates
at 8,000 characters, so the corpus spans ~1.9k-8.5k and this says nothing about
the ~200-character mail snippets, whose cap is already known and handled by a
separate threshold.

**Correlated skill groups barely stack.** The worry was that
kubernetes + helm + ingress + kustomize + argo cd + gitops gives 13 points for
what is one skill. In practice only **9 of 135** JDs fire two of those six and
**none fire three or more**.

### the gap that measurement does support

Coverage is one-directional. The score counts what the JD names that is on the
resume and never what the JD demands that is not, and
`r(score, count of non-resume technologies demanded) = **+0.46**` - positive,
so the kitchen-sink JDs rank highest. The top of the list reads `Engineer,
DevOps` at 46 while also demanding java, ruby, php, snowflake and elastic, and
`Senior Platform Engineer, AI & Fabrics` at 45 demanding java, splunk, datadog,
typescript and azure. Those are polyglot backend roles topping a DevOps search.
Unfixed; it changes the score scale, so it needs the thresholds retuned with it.

### outcome data does not exist yet

`applications.md` has a `toapply -> applied -> interviewing -> rejected`
schema, and weights could in principle be fitted to it. Parsed locally over 368
scored rows: **351 `toapply`, 17 `applied`, and 0 rows in any state beyond
`applied`.** There is no reply, interview or rejection data, so no weight can be
fitted to outcomes today.

What the file does show is a validation rather than a criticism: the median
score of the roles chosen for application is **41**, against **21** for those
never applied to. The scorer already agrees with the human judgement that
followed it, by roughly 2x.

---

## the coverage gap was an artifact of a biased corpus and a careless regex

The claim was that the scorer is one-directional - it counts what a JD names
that is on the resume and never what the JD demands that is not - evidenced by
`r(score, count of non-resume technologies demanded) = +0.46`. That number came
from the 135-JD corpus, which was captured from **fast.json**: the boards
already selected for producing matches. Re-measured against 217 JDs captured
from a full 544-board sweep:

| | fast-lane corpus (135) | full-sweep corpus (217) |
|---|---|---|
| `r(score, distinct foreign tech)` | **+0.46** | **+0.08** |
| `r(score, max mentions of one)` | - | **-0.04** |
| `r(score, blob length)` | +0.06 | **-0.00** |

**160 of 217 JDs name no foreign technology at all.** The correlation was
mostly the corpus, and the rest was the measurement counting things that are
not demands:

- `proficiency in scripting languages (e.g., python, bash, java, ruby, php,
  powershell)` counted as four unmet demands. It is one demand, offering six
  alternatives, and python and bash are both named and both his. That JD -
  `Engineer, DevOps` at Recurrent Energy, score 46 - was the single worst
  "offender" in the original measurement and is a straightforwardly good match.
- `at least one enterprise observability platform (datadog, splunk, grafana,
  new relic or similar)` - grafana is his, so the requirement is **met**.
- `...openai, snap inc., and snowflake` is a **customer list**.
- `...sequoia capital, and spark capital` is a **venture firm**, not Apache
  Spark. A bare `\bgo\b` for golang has the same defect.

Counting only enumeration markers caught a third of it; reading the
"standalone" two thirds showed nearly all of those were alternations too.

The honest test is frequency, not presence: a role really built on a foreign
stack names it repeatedly. Across 217 JDs only four name one more than three
times, and the scorer already ranks the three genuine mismatches at the bottom
of the distribution without any help, because a Salesforce or SAP role does not
hit DevOps skill groups:

```
score 23   DevOps Engineer(Salesforce)                 salesforce x20
score 11   Business System Analyst - Pharmaceutical    salesforce x5
score  8   IT - Senior Solution Systems Analyst        sap x6
score 39   DevOps Engineer                             java x4   <- real DevOps role
```

Median score is 28. **No fix was made, because there is nothing to fix.**

### thresholds were not retuned either, and the reason is the dedupe

`--notify-min-score 15` admits **181 of 217** scored postings - 83% - which
looks far too loose, and 16 of the 17 roles actually applied to score 30 or
more. That argues for raising it, until you notice that a threshold governs a
*per-sweep* pass rate while a notification only fires for a posting not already
in `seen`. Measured from the log: **58 push events and 93 notifications over
~40 days**, about 2.3 a day from the daily lane, with 47 of the 58 pushing
exactly one. New rows entering `seen` run at a median of 8 a day. There is no
alert-volume problem for a higher threshold to solve, and raising it would
discard the one applied role that scored 14.

The lesson worth keeping: the pass rate of a threshold is not the volume it
produces, whenever a dedupe sits downstream of it.

---

## two lanes, one writer: `database is locked`

Four `sqlite3.OperationalError: database is locked` tracebacks, all at the
`INSERT OR IGNORE INTO seen` that claims a posting. `seen.sqlite3` is WAL with
`busy_timeout=30000`, so this means another process held the write lock for
more than thirty seconds.

The intuitive culprit is the full sweep, which upserts one `live` row per
*scanned* posting - 56,524 of them - inside the same transaction as the `seen`
claims, committing only at the end. Measured: that `executemany` plus commit
takes **0.27s**. Not it.

It was `inbox.py`, in two places, both holding a write transaction across
network I/O because the first INSERT opens one implicitly and nothing committed
until the work was done:

| window | transaction opens | held across |
|---|---|---|
| the message loop | first `mail_seen` insert | every remaining `M.fetch()` - 175 IMAP round-trips on a `--days 14 --all` backfill |
| `report_employers` | first `employer_board` insert | the whole probe loop, minutes on a backfill |

The second is why this matters in production rather than only during a manual
backfill: `inbox.py` runs from cron at 19:52 with `--add-employer-boards`, and
the fast lane's last run of the day fires at 19:55.

Both now commit per row. At these volumes - a few dozen messages, a handful of
new employers a night - a commit per row costs nothing and bounds the lock to a
single insert. Reproduced and verified in isolation: a writer that inserts then
sleeps makes a second connection fail with `database is locked`, and the same
writer committing per row lets it through.

### the failure was invisible, which is its own bug

`fast.sh` sent stdout to `/dev/null`, so the only trace of a dying fast lane
was a bare traceback in `fast.log` with nothing around it - no timestamp, no
indication of which run it belonged to, and no record of what that run would
have pushed. The full digest genuinely is too much to keep 156 times a day, so
the lane now logs just its summary line and any `>> pushed` / `>> Tracked`
lines, timestamped: one line on a quiet run against 1,162 for the digest.

---

## robustness: what actually failed, and what was only waiting to

Worth stating the record first, because it changes what is worth fixing. Over
the 31 days to 2026-10-26 the daily lane recorded **26 of 26 sweeps every
single day**. Every failure in the tool's entire log history is six
`sqlite3.OperationalError: database is locked` - four fast-lane runs, one daily
sweep, one verify_tracked - and all six happened on 2026-10-27, caused by a
manual `inbox.py --days 14 --all` backfill holding the write lock across 175
IMAP round-trips. (`web.log` also carries 7 BrokenPipeError and 3
ConnectionResetError, which are browsers closing tabs.)

So the tool was not flaky. One long-running manual command made it flaky, and
it could do so because of four real weaknesses:

### 1. a blocked write threw away the whole run

`seen.sqlite3` is WAL with `busy_timeout=30000`, and five processes write to
it - both poller lanes, verify_tracked, board_health, inbox.py - coordinated by
nothing but cron's clock. Contention is a normal condition, not an error. But
when the 30s wait expired the exception propagated and killed the process,
discarding work that was already complete: 1,126 board fetches for a full
sweep, every HTTP check for verify_tracked.

`db_write(conn, fn, …)` retries instead, up to 4 attempts inside a **75-second
total budget**. The budget matters: each attempt can itself block for the full
`busy_timeout`, so four unbounded attempts would be ~129s, and the fast lane
runs on a 5-minute cadence and already takes ~148s - an unlucky run would
overrun into the next one and *become* the contention it was waiting out.
Verified against a deliberately held 40-second lock: the write succeeded at
38.7s where it previously raised at 30s.

Three consequences shaped how it is applied:

- **The sweep's two writes are now separate transactions.** Losing the `live`
  liveness stamp costs one cycle of prune_live accuracy; losing the `seen`
  claims means either a missed notification or a duplicate one. They no longer
  share a fate.
- **`fresh` is rebuilt on every attempt.** A retry re-runs the INSERTs after a
  rollback, so appending without clearing would count a posting twice and
  notify twice.
- **A final failure is no longer fatal.** The digest still prints, because the
  matches are real and the fetching is done; notify and track are suppressed
  instead, since nothing was claimed and the next sweep will claim it properly.

`verify_tracked` and `board_health` had the opposite structure - execute inside
the loop, commit at the end - which **cannot be retried at all**, because
`db_write` rolls back before retrying and that would discard every row the loop
had queued. Both now collect rows and write once through `executemany`.

### 2. a dead lane was silent

Nothing reported the failed 14:42Z sweep. It was found by grepping logs by
hand, which is not monitoring. `cronwrap.sh <label> <cmd…>` runs a job and, on
a non-zero exit, pushes the last 12 lines of its output to the same ntfy topic
the job alerts use. Six lanes are wrapped: fast, daily, verify, health, prune,
inbox. The topic is read the same way `job_radar.py` reads it and is never
echoed to stdout.

### 3. nothing caught a lane that never starts

`cronwrap.sh` needs an exit code, and a crashed cron daemon, a sleeping machine
or a `.sh` that cron refuses produce none. The symptom is the worst kind: the
radar looks fine and quietly serves yesterday's jobs. `board_health` now also
checks how old the newest full sweep is and alerts past `STALE_SWEEP_HOURS`
(20). It runs at 06:50, before the lanes start, so the newest sweep is normally
from about 19:41 the previous evening - roughly 11 hours - and 20 hours means a
whole evening of sweeps never happened.

This cannot catch everything: if cron itself is dead, so is the check. Only an
external observer can close that gap, and there is not one.

### 4. fast.json could be silently destroyed

`make_fast.py` derives the entire fast lane from one digest's producer list, so
a digest that is truncated, from an incremental run, or from a half-failed
sweep yields a near-empty `fast.json` - and the fast lane then polls almost
nothing every 5 minutes while looking perfectly healthy.

This is not hypothetical. `digest.md` is exactly that trap: `daily.sh` writes
it on every run that found something, but those runs are *incremental*, so it
lists only the new rows. Pointing `make_fast.py` at it looks right and is
wrong - tested, and it would have written **1 board in place of 81**. It now
refuses any drop beyond 40% and writes through a temp file and `os.replace`.

### the remaining sync gaps

- **`fast.json` drifts.** It is regenerated by hand, and sat at 69 boards while
  `targets.json` grew past it, so a productive new board reaches the 5-minute
  lane only when someone remembers. Safe to automate now that the shrink guard
  exists, but it needs a weekly `--all` sweep because an incremental digest
  cannot produce the producer list.
- **`board_health` lags `targets.json` by one run** - it recorded 529 boards
  while targets held 544. Self-correcting: the next run sampled all 544.
- **135 tracked rows are LinkedIn URLs** that `verify_tracked` will not fetch,
  so they never age out. Resolving employers to boards stops new ones
  accumulating; the existing 135 need a policy decision.

---

## the watchdog cannot live in cron, because cron is what it watches

`cronwrap.sh` reports a lane that fails and `board_health` reports a sweep that
is stale, but both are themselves cron jobs. If cron stops, every check stops
with it, and the symptom is the worst available: the web app keeps serving
yesterday's jobs and looks perfectly healthy.

`watchdog.sh` therefore runs from a systemd **user** timer. The user manager is
started by PID 1, `Linger=yes` is already set so it survives logout and reboot,
and its timer fires whether or not cron exists. Every 15 minutes it checks the
three things cron cannot check about itself:

1. **`cron.service` is active.**
2. **The crontab still contains its jobs.** `crontab <file>` silently replaces
   every line, and there is no undo. This was nearly done twice by hand on
   2026-10-27 while wiring cronwrap in; a count is cheap insurance.
3. **A full sweep was recorded recently** - 2h during 08:00-19:00, 14h outside
   it. Two thresholds rather than one, because sweeps stop at 19:00 and the gap
   legitimately reaches ~11h by 06:50; a single 2h limit would alert every
   night.

Alerts are rate-limited to one per distinct problem per 6 hours, so a weekend
outage does not push every 15 minutes for two days.

### what it cannot do by itself

Restarting a system service needs privileges this user does not have, so the
watchdog attempts `sudo -n systemctl restart cron.service`, reports that it
could not, and alerts anyway. A watchdog that silently fails to act is worse
than one that says so. `SUDO_SETUP.md` holds the two root commands that close
the gap: `Restart=always` on `cron.service` (it currently has
`Restart=on-failure`, which covers a crash but not a clean exit or a
`systemctl stop`), and a sudoers rule permitting exactly that one command.

And it cannot catch everything. If the machine is off, or systemd and cron are
both gone, nothing running on this machine can report it. That needs an
external observer; there is not one.

### the web app was the other unsupervised thing

`serve.py` was a bare `python3 serve.py` started by hand - no restart on crash,
no survival across reboot. `job-radar-web.service.example` had been sitting in
the repo uninstalled since it was written. It is now installed as a user
service with `Restart=always` and `StartLimitBurst=0`, verified by `kill -9`:
systemd returned it in under six seconds.

---

## `--no-claim`: a reporting sweep must not touch notification state

`fast.json` is the subset of boards the 5-minute lane polls, derived from which
boards produced a match in one **full** sweep. It was regenerated by hand,
which meant it drifted - it sat at 69 boards while `targets.json` grew past
540, so a productive new board reached the fast lane only when someone
remembered. It is now refreshed weekly (Sunday 05:10, after prune_live and
before the lanes start).

Automating it needed a new flag, because both obvious ways to run the refresh
are wrong:

- **`--all` alone** claims every match it shows. That is correct for a normal
  sweep and silently destructive here: the refresh would consume whatever was
  new that morning and the real lanes would never notify it. This is the trap
  the README warns about - "`--all` without `--track` consumes postings into
  `seen`".
- **`--all --notify`** is worse. `notify()` reads the *shown* set, which under
  `--all` is every match - 181 of 213 on a measured sweep, all pushed to the
  phone at once.

`--no-claim` skips the `seen` write and forces `notify` and `track` off
together, so the run can only produce a digest. Verified on a real refresh:
`seen` held 476 rows before and 476 after, and `fast.json` went 81 -> 83.

The shrink guard in `make_fast.py` is what makes the automation safe rather
than merely convenient - see the robustness section above for why `digest.md`
would otherwise reduce the fast lane to one board.

---

## aggregator rows age by date, because they cannot be asked

`verify_tracked` deliberately refuses to fetch LinkedIn and the other
aggregators: the volume would be ~1,276 requests/day at a host that polices it,
and a logged-out page is a login wall, so the verdict would be noise. Absent
from `tracked_live` was the right call for "do not hide it".

It was the wrong call for "never changes". Measured on 2026-10-27: of 135
LinkedIn rows in the tracker, **0 were in `tracked_live` and 0 had a
`first_seen`** - mail rows never enter `seen`, so there was no state and no age
on any of them, and a req found in September was indistinguishable from one
found yesterday.

They are now aged on the one date that is definitely true for a mail row:
`- **Found:** YYYY-MM-DD`, which inbox.py writes. (`Posted` is
"? (unknown age)" for these, because a digest snippet carries no publication
date.) Past `AGGREGATOR_STALE_DAYS` (**10**, dropped from 45 on 2026-10-28)
the row is marked **`stale`**, not `gone`, and the distinction is the whole
point:

- `serve.py` collects only `state='gone'` into its expired set, and
  `purge_expired.py` deletes on that field. A `stale` row therefore surfaces to
  the reader and **can never be deleted by the purge** - which matters, because
  one of these may be a job that was applied to, and purging by hand on
  2026-10-13 already destroyed two applied records that had to be restored from
  backup.
- `serve.py` exposes `stale` as its own flag beside `expired`, so the app can
  say "probably closed, unverifiable" rather than making a claim the tool
  cannot support.

45 days is deliberately generous: the radar already refuses anything over
`--max-age 30` at discovery, so a row found 45 days ago describes a requisition
that was open at least that long.

**It currently matches nothing.** Every one of the 135 rows reads
`Found: 2026-10-23` or later, because mail rows only began being tracked on
2026-10-22 when `--track-min-score` dropped to 12. The oldest is four days old.
This is a mechanism for a backlog that does not exist yet, which is the right
time to build it.

---

## ratecheck was crying wolf, and hiding its worst offender

Three bugs, all found by wiring `ratecheck.py` into `cronwrap.sh` and reading
what it printed.

**A substring is not a status code.** The test was `if "429" in line`. Across
40 days of `radar.log` that counted 714 "rate-limit errors" where 708 were
real; the other six were four sweep-summary lines whose scanned-posting count
happened to contain those digits, and two job URLs. Every genuine line has the
same shape - `- workday/TC Energy: HTTPError HTTP Error 429: Too Many
Requests` - so the pattern now requires 429 adjacent to an error, and cannot
match a job id.

**Grouping by UTC date splits a day's cron window in half.** Sweeps run
07:00-19:55 local, which is 13:00Z-01:55Z, so every evening sweep landed on the
*next* UTC day's row. The consequence was not cosmetic: the Ashby regression of
2026-10-26 evening was reported under **2026-10-27**, the day *after* the fix
went in, while the real 2026-10-27 sweeps were all clean. The script's own
"only alert on CURRENT trouble" logic then fired, because it compares against
`max(sweeps)` - so the old version pushed

```
!! Radar rate-limited: 14 429s in one sweep (2026-10-27), 39 over 3d
```

an urgent phone alert for a problem that had been fixed the previous evening.
The same log through the fixed version reads

```
note   : worst sweep in window was 14 on 2026-10-27T00:11Z,
         but 2026-10-27 is clean - already fixed
OK - no sweep exceeded 5 rate-limit errors
```

Grouping is now by local day. The sweep's own identity stays the **true UTC
stamp** exactly as the log prints it, with a separate `day_of` map for
grouping, because a composite "local-date + UTC-clock" key reads like a
timestamp and is not one - `2026-10-26 00:11Z` appears nowhere in the log and
could not be grepped for.

**`- (\S+):` cannot match a board name containing a space.** This is the worst
of the three, because naming the throttled board is the script's entire
purpose. `\S+` must be followed immediately by the colon, which fails on
`- workday/TC Energy:`, so every Workday tenant with a space in its name -
TC Energy, Sun Life, Canadian Tire - was silently dropped from the "boards
affected" tally. Over 45 days that is **146 of 714 errors attributed to no
board at all (20%)**, and the single worst offender, `workday/TC Energy` with
**116** errors, never appeared in the report. After the fix every error is
attributed and TC Energy ranks first.

Measured old vs new over the same log:

| | old | new |
|---|---|---|
| errors counted | 714 | **708** |
| attributed to a board | 568 | **708** |
| unattributed | **146** | **0** |
| days with errors (14d window) | `10-22: 1, 10-23: 1, 10-27: 39` | **`10-26: 39`** |
| verdict on a clean day | **false urgent alert** | `OK ... already fixed` |

The pattern across all three is the same one that produced four wrong
conclusions elsewhere on 2026-10-27: a regex that matches a token being read as
a fact about the world. `429` is not an HTTP status, a UTC date is not a local
day, and `\S+` is not a name.

---

## logging: the weekly cron was deleting the evidence

`17 3 * * 0 find radar -maxdepth 1 -name '*.log' -size +5M -delete`.

Not rotating. **Deleting.** Nothing had tripped it yet - the largest log was
841K - but it was certain to: `verify.log` grows 21K/day and would have passed
5MB in about **204 days**, `radar.log` in **362**, and at that moment every
record of what the radar had ever done would have been removed, silently, by a
cron job whose output nobody reads. A log you delete is a log you cannot
analyse.

Replaced with `logrotate` (already installed, run from the user's cron with its
own `--state`, so no root): 12 weekly generations, compressed, date-stamped
filenames rather than `.1/.2/.3` because reconstructing an incident means
opening the week it happened, not counting backwards through generations.

`copytruncate` for every log, including the cron ones that would not strictly
need it. `serve.py` runs under systemd with `StandardOutput=append:`, which
holds `web.log`'s descriptor open for the life of the process; renaming that
file would leave the app writing to an inode nothing can find and the log would
appear to simply stop - exactly the silent failure this is about. A separate
stanza for it is impossible, because `*.log` already matches it and logrotate
rejects a duplicate entry. The cost is a microsecond window between copy and
truncate where a write can be lost, which on logs written a few times an hour
is the right trade for never losing the file.

### the prose logs cannot answer the questions you actually ask

After something goes quietly wrong the questions are: when did this lane last
*succeed*, which run did the 429s start in, is it getting slower, did it run at
all on the 14th. Answering those from prose means regex archaeology over
`radar.log`, and doing that archaeology by hand produced **three** wrong
conclusions in `ratecheck.py` alone - a substring read as a status code, a UTC
date read as a local day, and `\S+` read as a name.

So `cronwrap.sh` now also appends one JSON record per run to `events.jsonl`:

```json
{"ts":"2026-10-27T17:42:10Z","label":"daily","rc":0,"secs":349,
 "shown":0,"matched":213,"scanned":56391,"boards":1126,"http429":0,"tracebacks":0}
```

Deliberately a **second view, not a change to the first**: `radar.log`'s format
is parsed by `ratecheck.py` and `make_fast.py`, and prefixing or reshaping it
would break both. Python does the encoding rather than hand-assembled JSON,
because a stray quote or newline in a job's output would otherwise produce a
line nothing can parse - precisely the failure this is meant to remove. The
whole block is best-effort and cannot change the job's exit status.

The captured `tail` is stored **only** when `rc != 0` or a traceback appeared.
The first version stored it on every run, because `rc` arrives from `argv` as a
string and `"0" != 0` is True in Python - a type confusion of the same family
as the regex errors above, caught by reading the output of a test rather than
assuming it.

`logq.py` queries it: `--days`, `--lane`, `--failures` (with tails), `--gaps`
(lanes overdue for their cadence). It reads the rotated and compressed
generations too, so rotation never shortens the window you can ask about -
which would have been the same mistake as the `find -delete`.

### closing the chain on the watchers themselves

| failure | reported by |
|---|---|
| a lane errors out | `cronwrap.sh` -> phone, and `rc` in `events.jsonl` |
| a lane never runs | `watchdog.sh` -> phone |
| **the watchdog itself fails** | systemd `OnFailure=radar-alert@%n` -> phone |
| the web app fails | systemd restarts it; a persistent failure -> same alert |
| anything at all, after the fact | `logq.py`, 12 months of `events.jsonl` |

The third row is the one that was missing. The whole scheme rested on a process
whose own death was unreported - and `SuccessExitStatus=0 1` means the
watchdog's "I found a problem" exit is not a unit failure, so only a genuine
crash trips `OnFailure`. `alert.sh` pulls the last eight journal lines for the
failed unit into the alert body, so the push says what happened rather than
only that something did.

The systemd units are covered by the journal rather than by `events.jsonl`:
`/var/log/journal` exists, so the user journal is persistent across reboot and
currently retains 25 days. `journalctl --user -u radar-watchdog` and
`journalctl --user -u job-radar-web` are the equivalents of a lane's log.

**What is still not covered:** a machine that is off, and a disk that is full.
Neither can be reported by anything running on the machine.

---

## selftest.py: after a change, does the whole thing still work?

Three defects shipped on 2026-10-27, and every one would have been caught in
seconds by a check that simply **ran** the thing:

- a non-atomic edit to `cronwrap.sh` was exec'd half-written by a cron lane and
  killed that run - and because the broken file *was* cronwrap, nothing
  reported it;
- `rc` arrived from `argv` as a string, and `"0" != 0` is True in Python, so a
  failure tail was stored on every single run;
- a metrics regex anchored at `^` extracted from `daily` and silently not from
  `fast`, whose output is timestamped.

So `selftest.py` runs four tiers, cheapest first, and never stops early -
when something is broken you want the whole picture, not the first symptom.
Exit status is the number of failures, so `selftest.py && git commit` works.

| tier | what it proves | cost |
|---|---|---|
| 1 STATIC | every script parses, every cron path exists and is executable, the crontab still holds all 10 lanes, the JSON and logrotate configs are valid, **no secret is tracked by git** | instant |
| 2 SERVICE | cron and both systemd units are active *and enabled*, linger is on, the web app answers and its API has the expected keys, the ntfy topic is readable at mode 600 and ntfy.sh is reachable | instant |
| 3 DATA | `integrity_check`, all 8 tables present, board counts sane, and **fast.json is a subset of targets.json** | instant |
| 4 SMOKE | every entry point answers `--help`, and each lane actually runs | ~2 min |

The smoke tier is the part that matters, and it is built so it cannot damage
anything:

- **A one-board sweep through the real pipeline**, with `--no-claim`, and the
  check *asserts the database is byte-identical afterwards*. That is the test
  that proves fetch -> filter -> hydrate -> score -> digest still works end to
  end, and it is only safe to run on every edit because `--no-claim` exists.
- `verify_tracked --dry-run`, again asserting no state changed.
- `board_health --report`, which records nothing by design.
- `make_fast.py` fed a deliberately tiny digest, asserting the shrink guard
  **refuses** and `fast.json` is untouched - a test that the guard rail works,
  not just that the tool runs.
- `watchdog.sh`, accepting exit 0 or 1 (1 means "found a problem", which is a
  verdict, not a crash) and requiring a verdict line in the output.

It earned its place on its first full run by failing on something real:
`make_fast.py --help` crashed, because it parsed `sys.argv[1]` directly and
treated `--help` as a digest filename. Every other entry point answered
`--help`; a tool that dies when asked how to use it is a tool whose guard rail
nobody reads. Now fixed with argparse.

`pre-commit.hook` runs tiers 1-3 on every commit - about a second, cheap enough
not to be resented - and `RADAR_FULL_SELFTEST=1` adds the smoke tier. Install
it as a symlink so edits take effect without reinstalling:

```sh
ln -sf ../../radar/pre-commit.hook .git/hooks/pre-commit
```

### the two root changes

`install_sudo_bits.sh` does what `SUDO_SETUP.md` describes, as one auditable
script rather than pasted heredocs: `Restart=always` plus
`StartLimitIntervalSec=0` on `cron.service` (the default `on-failure` covers a
crash but not a clean exit, a `systemctl stop`, or a cron that exits 0 after
refusing to parse something), and one passwordless command -
`systemctl restart cron.service`, exactly that, no wildcards - so `watchdog.sh`
can act instead of only reporting that it could not.

The sudoers line is written to a temp file and validated with `visudo -c -f`
**before** being installed, because a malformed file in `/etc/sudoers.d` breaks
`sudo` for every user on the machine and checking afterwards is too late. On a
validation failure it changes nothing and exits non-zero.

---

## reliability audit: two real loopholes, and three of my own false positives

Asked to find what could still break a lane, the audit turned up two genuine
holes - and, usefully, three things that looked like holes and were not.

### 1. no lane was protected from overlapping itself

`flock` appeared nowhere as a lane guard. Nothing stopped a second copy of a
lane starting on top of the first, contending for the single SQLite writer and
doing the same work twice.

It had not happened yet, but the margin is shrinking rather than growing: the
fast lane fires every 300s and its worst observed run is **147s** - it was
~110s when the board list was smaller, and it has grown with every board
added. `verify_tracked` runs ~370s on an hourly cadence. The daily lane is
~340s on a 1,800s cadence and is comfortable.

`cronwrap.sh` now takes `flock -n` on a per-label lockfile, so one change
covers all ten lanes. `-n` means a busy lock **skips** the tick rather than
queueing: a backlog of waiting sweeps is worse than a missed one, because the
next tick is minutes away and the work is idempotent. It exits 0, because a
deliberate skip is not a failure and must not page anyone, and records
`{"skipped":true}` in `events.jsonl` so it is visible if it starts happening
often.

### 2. a tracker-lock timeout killed the sweep AFTER it had notified

`FileLock` raises `TimeoutError` when it cannot acquire in 15s, and the call in
`job_radar.main()` was unguarded. Five processes write `applications.md` - both
poller lanes, `inbox.py`, `rescore.py` and the web app - so contention is a
normal condition.

The ordering is what made it serious. `if a.notify:` runs **before**
`if a.track:`, so the failure mode was: push the phone alert, raise, die, never
write the row - and the posting is already claimed in `seen`, so no later sweep
retries it. That is the precise shape of *"lots of jobs in my phone alerts that
I cannot see on the job radar app"*, which was reported as a symptom earlier in
this project and attributed to other causes.

Now guarded, with `timeout=60` because the lock is only ever held for a single
read-modify-write, and `main()` returns 1 so `cronwrap.sh` alerts - a sweep
that notified but could not record is an incident, not a cosmetic warning, and
returning 0 would have made it invisible to every check downstream. `inbox.py`
has the same guard for the same reason: it also tracks after notifying.

### three things that looked broken and were not

Recorded because each cost time, and each was the same mistake in a different
costume - a cheap check mistaken for a conclusion.

- **`serve.py`'s locks are already safe.** The audit flagged all five
  `FileLock()` call sites as unguarded by scanning six lines above each one.
  `serve.py` catches `TimeoutError` at the HTTP handler and returns a clean
  503; the guard was simply further up the call stack than the scan looked.
  Acting on the false positive broke the file, which had to be restored from
  git.
- **`grep`, `printf` and `find` are not off cron's PATH.** A check that
  compared `command -v` output against `/usr/bin:/bin` reported them as
  missing, because they resolve as shell builtins. The only genuinely
  off-PATH binary is `logrotate` at `/usr/sbin`, and it is already invoked by
  absolute path.
- **Disk and WAL are fine.** 126G free at 47% used; the SQLite WAL is 0 bytes,
  so checkpointing is working and the weekly `VACUUM` is keeping up.

### what the audit could not rule out

- **ntfy.sh being down** silently swallows every alert. `curl -m 15` means it
  cannot hang a lane, but a failed push is only visible in the lane's log.
- **A machine that is off, or a disk that fills.** Neither can be reported by
  anything running on the machine.
- `rescore.py`'s lock is still unguarded, deliberately: it is a manual tool run
  by hand, where a traceback is the right feedback. Its timeout was widened to
  60s to match the batch writers.

---

## an ntfy outage used to be silent loss; now it is late delivery

Four places pushed to ntfy independently - `job_radar.notify()`,
`cronwrap.sh`, `watchdog.sh` and `alert.sh` - each with its own `curl` or
`urllib` call, no retries, and no memory. When ntfy.sh was unreachable the
message was simply gone. That is worse here than it first looks, for two
reasons that compound:

- **A job push is lost forever.** By the time `notify()` runs, the posting is
  already claimed in `seen`, so no later sweep re-notifies it. One blip and a
  matching job never reaches the phone at all.
- **The alarm travels over the same wire as the signal.** `cronwrap.sh` reports
  a failed lane by pushing to ntfy, so an outage silences both the lane and the
  warning about the lane. No amount of extra alerting fixes that, because every
  alert uses the channel that is down.

The second point is why a queue, rather than more retries, is the answer: the
information has to survive until the channel returns.

`notify_send.py` is now the only way anything reaches the phone. It retries,
and anything still undeliverable is appended to `.pending_pushes.jsonl` and
re-sent by the next push attempt or by `--drain`. Every send drains the queue
first, so recovery is automatic - nothing has to notice that ntfy came back.

The queue is bounded in both directions, because an unbounded one trades a
silent failure for a noisy one: at most 100 entries, oldest dropped first, and
nothing older than 48h is delivered. A job alert from four days ago is noise,
and a flood of them on recovery is worse than useless. Both limits are reported
when they bite. While draining, one failure stops the rest - ntfy is still
down, and hammering it only delays the lane that triggered the drain.

Measured through a simulated outage: three pushes queued with nothing lost, the
next successful push delivered all three plus itself in order, and a 72-hour-old
entry expired instead of being sent.

### the bug this exposed in watchdog.sh

`watchdog.sh` rate-limits its alerts to one per problem per six hours, and it
wrote that timestamp **whether or not the push succeeded**. So an ntfy outage
during an incident recorded "already alerted" for an alert that never arrived,
and the watchdog then went quiet about a live outage for the rest of the
morning. The stamp is now written only on confirmed delivery; an undeliverable
alert is queued *and* left unstamped, so the next 15-minute tick tries again.

### rescore.py's lock

Guarded like the batch writers, and it needed it most: `rescore` rewrites every
row in the tracker, so it is the longest single hold of that lock. Unhandled,
the `TimeoutError` surfaced as a traceback *after* the plan and the backup path
had already been printed, which reads as though the rescore half happened. It
did not - nothing is written outside the locked block - and saying so in three
plain lines is worth more than the traceback.

Verified by making the lock unobtainable and running the real `main()` against
a **copy** of the tracker: clean message, no traceback, `rc=1`, file byte-identical.
The copy matters. The first attempt used the live `applications.md` as its
control and reported the guard had failed - the file really had changed, but
because the fast and daily lanes had each tracked a new posting during the
180-second window (373 rows -> 375). The giveaway was that `rescore` writes a
`pre-rescore` backup inside the lock before touching anything, and the newest
one on disk was five days old. Never use a file that production writes to as
the control in a test.

---

## a gap check that cannot tell must say so

`logq.py --gaps` reports lanes overdue for their cadence. Run on a Tuesday with
`--days 1` it flagged **seven of ten lanes as missing** - the three weekly ones
and the Monday one, which were not due; and `backup` and `inbox`, which run at
18:40 and 19:52 and had simply not come round yet.

All seven were false. A window shorter than a lane's cadence cannot answer the
question at all: asking "did the Sunday lane run?" on a Tuesday within a
one-day window is not a gap, it is an unanswerable query. A health check that
cries wolf about most of the system is worse than none, because the real
signal is then indistinguishable from the noise.

It now assesses a lane only when the window is at least 1.5x its cadence - so a
daily lane needs a day and a half of silence, not twenty-four hours and a
minute - and prints the lanes it could *not* assess, with the window that would
be long enough. That figure is computed from the cadences present rather than
written down, because a hint naming a window still too short to answer the
question is worse than no hint: the first version suggested `--days 8` for
lanes needing 10.5.

`morning_check.sh` wraps the five things that together mean "clean", because
any one of them alone can look fine while another is broken: did every lane
run, did any fail, is anything undelivered, and is the system itself sound. It
exits 0 only if all five pass.

---

## unit tests, as the safety net a refactor needs

`selftest.py` proves the lanes **run**. `test_pure.py` proves they still
**decide the same way**, which is a different question and the one that matters
when moving code. A sweep that completes happily while `classify_location` has
started reading `Americana, Los Angeles` as American is a worse failure than a
crash, because nothing reports it.

52 tests over the pure functions - `classify_location`, `title_match`,
`level_of`, `score`, `discover.variants`, `title_overlap`, the LinkedIn digest
parsers, ratecheck's two patterns, `fetchcore`'s HTML and date helpers, the
adapters package's own contract, and the shipped tuning data. They run in
0.04s, so they sit in tier 1 of the selftest and therefore run on every commit
through the pre-commit hook.

Two rules shaped the file.

**Every expectation was produced by running the function, never by reasoning
about what it ought to return.** That is not pedantry. Two expectations written
the other way round earlier the same day were wrong, and
`Remote (United States / Canada)` returns `CA`, not the `CA-OPTION` the name
suggests. The first run of the suite also failed on
`test_li_segments_groups_by_job_id` - and the **fixture** was wrong, not the
parser: `LI_VIEW` anchors on the `linkedin.com` host, so a relative href is not
a posting link. Keeping the real URL shape rather than the convenient one is
the point of the test.

**Most cases are regressions for bugs that actually happened**, taken from the
comments that record them: `Americana` as a Brazilian city and a Los Angeles
mall, `Burlington, MA` read as Canadian, `Kubernetes (K8s)` scoring one skill
twice, `Power BI & Power Platform Administrator` slipping past the platform
rule, `enterprise` resolving to a Recruitee demo account, `SRE` matching half
the internet, `429` matched as a substring of a job id, and `workday/TC Energy`
dropped from a report because `\S+` cannot hold a space. Each of those has
already cost somebody a day; they are the highest-value assertions in the file.

### the golden master is what protects the refactor

The hand-written cases cover what someone thought to write down.
`testdata_golden.jsonl` covers what nobody did: **259 real postings**,
stratified across every one of the 24 `(bucket, tier)` combinations present in
a 56,524-posting snapshot, each carrying the verdict the code gives today. A
uniform random sample would have been 95% `OTHER`/tier-0 and would have tested
almost nothing.

It asserts only that behaviour has not **changed**, not that it is right. When
a change is deliberate, regenerating the file turns the diff into a record of
exactly which postings moved - which is the review you actually want before
shipping a scoring or geography change.

Verified by breaking the code on purpose: changing one character in the
Americas rule (`americas` -> `america`) failed three hand-written cases and
named the six real postings that moved, including `United States of America`
flipping from `US-ONLY` to `NA-REMOTE`. A failing unit test fails the selftest,
which blocks the commit.

---

## the adapters are a package now, and the seam was already there

`job_radar.py` was 3,169 lines, and 1,520 of them — 48% — were the 21 ATS
adapters. That is also the only part of the file that structurally grows: every
new platform is another `fetch_*`, another block of constants, another `elif` in
`hydrate`, another arm of the per-query fan-out in `main`. Nothing else in the
file gets longer when the radar covers more employers.

**The cut was measured before it was made, not guessed at.** Walking the AST
for every name the adapter region reads from outside itself returns exactly
eight, and all eight are transport:

```
_req  16 uses    job        21    strip_html  23    days_ago  14
_get_text  7     _TAG        1    WD_CANADA    1    _WD_FACET_CACHE  3
```

No adapter touched `classify_location`, `score`, `title_match`, the database or
the tracker. The layering the code wanted was already latent in it:

```
fetchcore.py      HTTP transport, HTML -> text, job()      imports nothing from the radar
     |
adapters/*.py     21 modules, one per platform             may import fetchcore, never job_radar
     |
job_radar.py      filter, score, state, notify, report     1,421 lines
```

The contract each module implements is three functions, two of them optional:
`fetch_<platform>(target)` for pass 1, `hydrate(job, kind)` for pass 2, and
`expand(target)` for the platforms with no "all jobs" view. Adding a platform
is now one new file plus two lines in `adapters/__init__.py`.

### the one genuine cross-adapter dependency, and the two things that had to change

A cross-reference check over the proposed split found exactly one: Job Bank
called Amazon's `_amz_date`. That is a locale-safe "September 1, 2026" parser
that cron needs because `%B` depends on `LC_TIME`, and two platforms wanting it
is the definition of shared — it moved to `fetchcore.long_date`.

**`hydrate` had to stop reaching into the classifier.** The Workday branch
corrected a `N Locations` placeholder to the real city list and then recomputed
`bucket`, `provinces` and `arrangement` itself. An adapter that imports the
classifier makes the dependency circular and the package pointless. Now the
adapter sets `job["location"]` and nothing else; the caller notices the change
and re-derives. Same output, and the rule is general rather than Workday's.

**`job_radar.py` now bootstraps its own `sys.path`.** `import adapters`
resolves only if the radar directory is importable, and it is not always:
`discover.py` loads `job_radar.py` with `spec_from_file_location()` from a
different working directory, which puts *its* directory on `sys.path` and not
this one. The import would have failed, and `discover.py` is deliberately
written to keep working when the engine does not — so it would have swallowed
the `ImportError` and silently continued without `classify_location`,
`title_match` and the shared Ashby rate limiter. Three lines in `job_radar.py`
prevent that for every loader, present and future.

### verified by equality, not by hope

A pure refactor has a testable claim: the output does not change. Three checks,
in increasing cost:

1. **The task list is byte-identical.** `adapters.expand()` replaced a
   six-armed `if/elif` chain in `main`. Dumping all 1,126 `(platform, target,
   function)` tasks over the real 544-board `targets.json` before and after:
   `diff` is empty.
2. **The pure functions are untouched.** 26 unit tests and the 259-case golden
   master pass unchanged — which is exactly what that file exists for.
3. **The adapters return the same postings.** Every adapter called directly
   against a 20-platform subset, 111 tasks, ~4,800 postings, 0 errors, before
   and after: 3,369 of ~3,400 distinct rows identical, and the remainder is
   live churn on three paginated boards (Air Canada posts continuously; Avature
   and SmartRecruiters page newest-first, so a slice shifts between runs). An
   old-module-against-new-package comparison inside a single process confirmed
   the differing boards agree when both are read at the same moment.

### the reach-ins are preserved deliberately, and now guarded

Eleven modules — plus `tailor/gaps.py`, which lives outside this tree and was
nearly missed — read **33 attributes** off `job_radar`, among them `jr._req`,
`jr.SF_TILE`, `jr.ASHBY_ONE` and `jr._wd_country_facet`. Most of those now live
in `fetchcore` or `adapters`, and survive as explicit re-exports.

Leaving them is the right call for a move commit, but a dropped re-export is a
nasty failure: not an import error, just a board that quietly returns nothing
inside somebody's `try/except`. So the surface is now a tier-1 selftest check
that greps every sibling module for `jr.<attr>`, asserts each one still
resolves, and asserts every platform in `targets.json` has an adapter wired
into the registry. The package `__init__` also refuses to import if the modules
on disk do not match the registry, because an adapter that exists but is not
wired in loses a whole platform in silence.

**The first version of that check was not enough, and a grep found what it
missed.** `discover.py` did not name adapters literally — it built them:

```python
fn = getattr(jr, "fetch_" + platform, None) if jr else None
if not fn:
    return -1
```

Every one of those 21 names had just moved into the package, so the `getattr`
returned `None` for all of them, and `discover.py` is written to treat a
missing adapter as "unverifiable" rather than as an error. Board probing and
the mail pipeline's board resolution would have gone quietly dead — no
traceback, no log line, just `-1` forever. It is exactly the failure the check
exists to prevent, and a check that only looks for `jr.X` cannot see it. Those
three call sites now use `jr.ADAPTERS.get(platform)`, which is the registry
that already exists for this, and the selftest additionally resolves any
`getattr(jr, "<prefix>" + ...)` against every platform and flags any dynamic
lookup it cannot evaluate. Verified by putting the `getattr` line back: the
check fails and names `fetch_amazon`.

Pointing those eleven callers at `fetchcore` and `adapters` directly is the
next step, and a separate one.

---

## three modules, three declared surfaces

The re-exports above were a bridge, and bridges get walked across. Each of the
three modules now states its own surface and nothing else re-exports anything:

| module | names | what it owns |
|---|---|---|
| `job_radar` | 30 | paths, the classifier, the scorer, the tracker, the locks, the push |
| `fetchcore` | 9 | `req`, `get_text`, `strip_html`, `drop_scripts`, `job`, `days_ago`, `long_date`, `TAG`, `UA` |
| `adapters` | 5 | `ADAPTERS`, `HYDRATORS`, `expand`, `platform`, `WD_TRUNCATED` |

**A public API spelled with leading underscores is not one.** `_req` and
`_get_text` were the transport every adapter and four other scripts depend on,
so they are now `req` and `get_text` - 47 call sites, mechanical.

Three reach-ins became functions, which is the part that actually improves the
design rather than relabelling it:

- `fetchcore.drop_scripts(html)` replaces `verify_tracked` reaching for the
  `_SCRIPT` and `_COMMENT` regexes to build the same expression by hand.
- `adapters.workday.probe_canada(api)` replaces `hunt.py` inlining
  `_wd_country_facet` + a `_req` payload + `WD_CANADA` - **twice**, in two
  functions, nine lines each. Both are now four. The facet constant and the
  detector went back to being private.
- `adapters.successfactors.looks_like(html)` replaces `hunt.py` testing
  `SF_ROW` and `SF_TILE` itself to decide whether a careers page is an RMK
  site. The adapter that will poll the board is the right place to answer what
  counts as that board.

`adapters.platform(name)` exists for the one caller that holds a platform
string rather than an import; everything else does
`from adapters import successfactors`, so the import line says which platform
the file depends on.

Two files stopped importing the engine altogether. `hunt.py` needed only those
two functions, and `tailor/gaps.py` needed transport plus one GraphQL
document - neither now pulls in sqlite3, the tracker, argparse or `main()` to
fetch a web page.

### the check is now `__all__`, not `hasattr`

The previous version asserted that every `jr.X` still resolved. That is too
weak: `jr.ADAPTERS` resolves - `job_radar` imports it for its own task loop -
but reading it from another module is exactly the undeclared dependency that
broke when the adapters moved. The check now requires membership in `__all__`,
reports `file:line` and says which of three things is wrong (private, exists
but undeclared, or gone), and covers 85 cross-module reads.

It reads the tree with `ast`, not grep, for two reasons found the hard way: a
regex for `job_radar\.X` also matches the string `"job_radar.py"` in a comment,
which produced eleven phantom failures; and the alias has to be resolved per
file, since `jr` is usually `job_radar` only because of that file's own import
line.

**And resolving aliases from import statements alone was not enough** - found
by auditing the check rather than trusting it. `discover.py` does not import
`job_radar`; it loads the file with `spec_from_file_location()` into a local
`jr`, deliberately, so it can keep working when the engine does not. There is
no `ast.Import` node to read, so the check silently examined none of that
file's reads - and `discover.py` is precisely the file that nearly broke in
silence when the adapters moved. Twice now the same file has slipped past a
check written to protect it, for the same underlying reason: it is the one
consumer that does not import the engine the ordinary way.

The alias map is therefore seeded with the project's conventional names
(`jr`, `fc`, `adapters`, and the full module names) and then extended by
whatever the imports declare. A local variable coincidentally named `jr` would
now raise a false positive, which is the safe direction for this check to
fail. Coverage went from 124 reads to 126, and a private read through that
lazily-loaded `jr` is now reported as
`discover.py:592 reads jr._skill_groups - is private`.

The check's own reach is worth stating: it scans `radar/*.py` plus
`tailor/gaps.py` and `tailor/tailor.py`, which today is all 18 files in
`~/devops` that reference these three modules. A consumer added somewhere else
would not be seen.

Verified in both directions: restoring `jr.ADAPTERS` in `board_health.py` is
caught as *"exists but is not in `__all__`"*, and restoring `jr._req` in
`verify_tracked.py` as *"is private"*.

The new surface got tests too, taking `test_pure.py` from 26 to 46: `strip_html`
had none at all despite feeding every score in the tracker, and the package
contract now asserts that each registry entry really is its module's
`fetch_*`, that the registry matches the modules on disk, and that `expand()`
is the identity for the platforms with an all-jobs view. One of those tests
failed on its first run and the **expectation** was wrong, again - `strip_html`
returns `" Role Terraform "`, with the leading space the `<div>` leaves behind,
and a column-aligned `print` had hidden it.

### one ordering question, measured rather than argued

`strip_html` removed `<script>` bodies before comments; `verify_tracked` built
its own stripper the other way round. Folding both into `drop_scripts` had to
pick one, and it had to be script-first, because `strip_html` feeds the scorer
and the golden master. The orders genuinely differ on HTML where a comment
opens before a `<script>` and closes inside its body. So it was measured on 60
real tracked job pages: `strip_html` byte-identical to the pre-refactor
version, and `drop_scripts` versus the old order identical in **output text**,
not merely in the CLOSED verdict. Zero differences either way.

### a latent bug the fan-out fix exposed

`canada_employers.py` had its own copy of the per-keyword fan-out, and that
copy only handled Workday and SuccessFactors. Replacing it with
`adapters.expand()` took its task list from 1,078 to 1,126: **oracle +27,
jobvite +9, avature +7, taleo +5**. Those four platforms were being polled with
one unfiltered query instead of their keyword list every time that report ran.
Duplicating a fan-out is how that happens, and there is now one copy.

---

## the tuning data is data: `rules/titles.json` and `rules/skills.json`

`TITLE_RULES` and `SKILL_GROUPS` were 220 lines of literal inside
`job_radar.py`, and they are the only two things in the radar that actually get
*tuned*. Every change to them so far has come out of a measurement pass over a
real corpus - which is a data transformation, not a code change. They are now
`rules/titles.json` (22 rules) and `rules/skills.json` (63 groups), and
`job_radar.py` is 1,302 lines.

The win is not tidiness. It is that **a tuning mistake is now a data error
rather than an edit to the engine**: a bad weight is caught by a loader that
names the file, the index and the entry, instead of being a stray bracket
somewhere in a 1,300-line module. Validation is the real gain - a Python
literal cannot check itself.

JSON, not TOML or YAML, for a dull reason: this box runs Python 3.10, there is
no `tomllib`, and the radar has no third-party dependencies and is not
acquiring one for a config format.

### the comments had to survive, because they are the valuable part

Each of these rules carries the measurement that justifies it - why bare
`secops` is excluded, why the `power platform` lookbehind is load-bearing, why
`cloud` and `automation` are absent from the skill list despite being on the
resume, why ECS and GitOps are held at weight 1 below their rarity. A rule
whose reasoning has been lost is a rule nobody can safely change, so JSON with
comments stripped would have been a downgrade dressed as a refactor.

So the comments became fields. The generator walked the AST, attached each
comment block to the element that followed it, promoted `# --- ... ---` lines
to `section`, and put the two long header blocks in `_doc`. Nothing was
retyped, and the round trip was asserted against the live module before the
literals were deleted: **22 rules and 63 groups identical, and the flat
`SKILLS` dict's 181 forms identical**. `test_pure.py` asserts the notes and
sections are still there, so a future edit cannot quietly drop them.

### the loader is strict because the quiet failures are unbounded

Two of them in particular:

- A **truncated `titles.json`** makes every title tier 0. A tier-0 title never
  reaches scoring, so the sweep would read 56,000 postings, match none, print
  *"Nothing new"* and exit **0**. That is the `fast.json` failure again, so it
  gets the same answer: a floor, below which the loader refuses to run.
- A skill group with **no surface forms** compiles to `"|".join(()) == ""`, and
  `re.compile("")` matches every string - so that skill would score on every
  JD ever read.

The second one was a bug in the first version of the loader, found by trying
it: `not all(isinstance(f, str) and f for f in forms)` is `False` for an empty
list, because `all(())` is `True`. Nine guards fired and that one did not.

The loader also enforces the invariant the 2026-10-22 skill restructure
existed for - **one surface form belongs to one skill** - which was previously
only a convention. Two groups claiming `kubernetes` is how a JD reading
"Kubernetes (K8s)" scored the one skill twice at two different weights,
inflating 45 of 177 tracker rows. There are no duplicates today; now there
cannot be one tomorrow.

Errors are `RuntimeError`, deliberately not `SystemExit`: `discover.py` catches
`Exception` so it can keep diagnosing a broken engine, and `SystemExit` is a
`BaseException` that would sail straight through that and take the diagnostics
tool down with the thing it exists to diagnose.

### verified by breaking it, in both directions

Ten sabotage cases - truncated, bad regex, missing field, duplicate form,
weight out of range, formless group, wrong type, missing file, malformed
JSON - and each is refused with a message naming the file, the index and the
entry. Seven of them are now a tier-1 selftest check that mutates copies in a
temp directory and points `RULES_DIR` at them, so the real files are never
touched.

That check is not vacuous either, which was also tested: deleting the floor
guard and the formless-group guard from `job_radar.py` makes it fail and name
exactly the three cases that stop being refused.

---

## Design decisions

**No dependencies.** Standard library only, Python 3.8+. A job-search tool that
needs a virtualenv rebuild after six months of not running is a tool you stop
running.

**Retries in the transport layer.** At 1,051 concurrent tasks a single network
blip silently drops an entire board, and the run reports a clean number while
missing jobs. Two retries with backoff; an instrumented run shows zero fetch
failures.

**Verification probes twice.** Concurrent probing of 148 boards trips rate
limits and reported nine live boards as dead. With an auto-prune flag that would
have silently deleted good targets. The second pass is serial.

**Appending, never rewriting.** The tracker dedupes on URL and never touches a
row a human has edited. A tool that overwrites your notes gets abandoned.

**Empty runs do not clobber output.** Running on a 30-minute schedule means a
quiet run would otherwise overwrite the digest from the run that found
something.

**Score bands over a score threshold.** Lowering the score threshold turned out
to do nothing — measured at 10, 8 and 4, all returned the same count, because
the title filter binds long before the score does. Widening the level filter
roughly doubles results. Worth measuring which knob actually moves before
documenting one.

---

## Posting-time data

From ~16,000 timestamped postings, local time:

- **~60% land between 10am and 4pm**, ramping sharply at 9am, collapsing after 5pm
- Tuesday–Thursday are mildly the busiest days
- **Weekends are ~1% of volume** — scheduling a poller for Saturday is waste

A caveat on the method: only one platform exposes true creation timestamps. The
rest report last-modified, where an edit to an old requisition is
indistinguishable from a new one. The clean sample is smaller than the total,
and one platform's midnight spike is almost certainly batch processing rather
than recruiters working at 3am.

## SmartRecruiters

Two public APIs; only one is usable.

**`jobs.smartrecruiters.com/sr-jobs/search` (cross-company) - do not build on
this.** It silently ignores every filter and paging parameter it is handed.
`location=Canada`, `country=ca`, `countryCode=ca`, `filter=country:ca`,
`loc=`, `geo=`, `region=`, `locations=` and `offset=1000` all return the
identical first ~96 rows, and `totalFound` stays pinned at the unfiltered
count. Sampling 573 rows across ten keywords returned **zero** Canadian
postings - not because SmartRecruiters has no Canadian inventory, but because
the window only ever shows the newest ~96 postings worldwide. It is useful for
exactly one thing: harvesting tenant identifiers (`company.identifier`).

**`api.smartrecruiters.com/v1/companies/{tenant}/postings` (per-company) - this
is the adapter.** Keyless, pages correctly via `offset`, returns full
inventory, and is sorted newest-first, so capping at `SR_MAX_PAGES` keeps the
freshest rather than an arbitrary slice. Records carry a true `releasedDate`,
a structured `location` with `remote`/`hybrid` booleans and an ISO country
code, plus `function` and `experienceLevel` labels that feed the level filter.
Descriptions hydrate from `/postings/{id}` -> `jobAd.sections`.

**Trap: an unknown tenant returns HTTP 200 with `totalFound: 0`,** which is
byte-identical to a real tenant with no openings. Guessed identifiers are
frequently wrong in ways that look like an empty board - `Ubisoft` is empty,
`Ubisoft2` has 300 postings. Never trust a hand-typed token; confirm it has
produced at least once. `board_health.py` is the safety net.

Tenants were found by harvesting `company.identifier` from the cross-company
search across 24 keywords (415 distinct tenants), then scanning each
per-company board for `location.country == "ca"`. 90 of 415 had Canadian
inventory on page one.

## Taleo (via Radancy TalentBrew career sites)

Most large Canadian employers have left Taleo - of 19 guessed tenants
(`rbc`, `td`, `cibc`, `bell`, `telus`, `cn`, ...) only `aircanada.taleo.net`
still resolves, and its public careersection redirects to the SmartOrg admin
login. The Taleo worth reaching is the kind fronted by a Radancy TalentBrew
career site on the employer's own domain, e.g.
`careers.albertahealthservices.ca`. Alberta Health Services is the largest
employer in Alberta and was previously on the manual-check list.

The job list is client-side, but it is driven by a plain JSON facet API:

    GET /ajax/jobs/<search_id>/add/<facet>/<value>      (search_id: read off
                                                         /jobs/search each run)
      -> {"Status":"OK","UserMessage":"<count>","Result":"<new_search_id>"}

Adding a facet does not return jobs; it mints a **new search id** that you then
page through. Three traps, each of which silently returns plausible data:

1. **The keyword facet needs the term in both the path and the query string.**
   `/add/keywords/engineer` returns `Status: OK` and the *unfiltered* board
   (1,228 rows). `/add/keywords/engineer?keywords=engineer` returns 20. Nothing
   distinguishes the two responses except the count.
2. **Pagination is `/jobs/search/<id>/page<n>`** - no slash before the number.
   `?page=2`, `?offset=10`, `/page/2` and six other forms all silently serve
   page 1. The pattern is built in `job_list.js`, not exposed in the HTML.
3. **`POST /ajax/jobs/search/create`** - the endpoint the search box itself
   uses - answers `Invalid Access` to every scripted call, with or without
   cookies, Referer and Origin. The facet API above is the way in.

Keyword matching runs over full job text, not titles, so broad terms are
useless: `support` returns 1,156 of 1,228 rows. Narrow facets are what work -
`category/177` ("Information Technology") is the precise slice, with
`analyst`, `cloud`, `infrastructure`, `network` and `security` as backstops for
IT roles filed under other categories.

**There is no posting date anywhere on this platform** - not on the result card,
not on the job page, not in a meta tag, and there is no JSON-LD block at all.
`age` is always `None`; the only freshness signal is a "New" badge, which the
adapter passes through in `updated` rather than converting into a day count it
cannot justify. This is the same honesty rule applied to SuccessFactors
reference dates.

Result cards carry title, location, category and a description snippet, so no
per-job hydration request is needed.

## Workday: a withdrawn requisition answers 403, not 404

`verify_tracked.py` asks the CXS job endpoint directly rather than trusting the
sweep, because Workday's keyword index lags its job endpoints. That part was
right. What was wrong was the status handling: only **404** was treated as
gone, and 403 was lumped in with 429/500/502 as transient.

Workday does not 404 a pulled requisition. It answers **403 with a JSON body
carrying `errorCode: "S22"`**, while the HTML job URL keeps returning **200** -
it is a single-page app whose shell renders "not found" client-side, so a
surface check of the page cannot tell the difference (6.5KB of shell, no job
text, empty `<title>`).

The consequence was silent: those jobs sat in state `checking` with `misses=0`
forever, never accumulating a miss, never hidden. Seven tracked postings were
stale this way - a Sun Life Cloud Engineer req was still on the board three days
after being pulled, alongside reqs from RBC (x3), TD, Desjardins and one more.
They had been reported as "unclear", which read like harmless noise and was
actually seven dead jobs held open.

**403 alone is not sufficient evidence** - a throttled or bot-blocked tenant
answers 403 too, which is why it was transient in the first place. The check
therefore keys on the S22 body specifically. Verified by firing 10 concurrent
requests at one tenant, the documented 403 trigger: the live requisition
returned 200 all ten times while the pulled one returned 403/S22 all ten, so the
code tracks the requisition's state and not the server's load.

`MISSES_BEFORE_GONE = 3` still applies on top, so a job is hidden only after
three consecutive S22 readings.

---

## Staffing agencies: the platforms they are actually on

LinkedIn's Canadian DevOps volume is heavily agency-posted, and the radar had
zero agency boards. Closing that looked like the obvious next move. It mostly
is not, and the reason is structural.

**Token guessing does not find agencies.** `harvest.py` probed 59 agency and
systems-integrator names across the six token platforms — 648 probes — and
returned 10 hits, of which **one** was the company we were looking for:

| Hit | What it actually was |
|---|---|
| `ashby/harvey` (345 jobs) | Harvey, the legal-AI company — not Harvey Nash |
| `ashby/altis` | a New York venture-intelligence firm — not Altis Recruitment |
| `ashby/quantum` | a London data company — not Quantum Technology Recruitment |
| `ashby/eagle`, `rippling/eagle` | unrelated NYC and New Orleans startups |
| `rippling/motion` | unrelated — not Motion Recruitment |
| `greenhouse/david` | a Madrid ad agency — from "David Aplin Group" |
| `recruitee/adecco` | a Recruitee demo account, one job: "Senior Marketer (Sample)" |
| `greenhouse/vaco` | really Vaco — but 51 *internal* recruiter and BD reqs, no client roles |
| `greenhouse/thoughtworks` | genuine, and kept |

That is `harvest.py`'s first-word heuristic working as designed and still being
wrong: a four-or-more-letter distinctive first word is a good rule for
"Vena Solutions" and a terrible one for agencies, whose names are built out of
common nouns. **Every hit needs its board read before it is added** — three of
those would have poisoned the allowlist with a company on another continent.

**Agencies are not on corporate ATS platforms.** Fingerprinting 36 Canadian IT
staffing firms' own sites found:

| Platform | Firms |
|---|---|
| iCIMS | Insight Global |
| Bullhorn | Motion Recruitment |
| JobDiva | Diverse Lynx |
| UKG | Hays (global) |
| WordPress job plugin | David Aplin Group, Raise |
| nothing detectable | the other 30 |

Agencies run recruiting CRMs — Bullhorn, JobDiva, Avionté — whose public faces
are JavaScript search pages with no feed. The 30 "nothing detectable" sites are
SPAs calling a private XHR endpoint on their own domain.

Two incidental findings: **Eagle Professional Resources now redirects to
sisystems.com** and **Lannick redirects to vaco.com** — both acquired, so
neither is a separate board. Worth re-checking any agency before adding it.

**Hays has a real JSON API and it is gated.** `mapi.hays.com/jobportalapi/...`
is public enough to enumerate but every job route answers **HTTP 401**; the
portal mints a bearer token from
`/usermanagement/create/v1/token` first. Minting tokens against a private API to
read it is a different kind of thing from reading a published feed, and it
breaks the first time they rotate the scheme. Not done.

## `wpjobs` — one adapter, because WordPress ships a REST API

The agencies that *are* reachable are reachable for the same reason: their
careers page is WordPress, and WP job plugins register their post type on
`/wp-json/wp/v2/`. That makes `fetch_wpjobs` worth more than the two boards it
currently serves — it fits any careers site on WP Job Manager or Matador (which
is itself a Bullhorn→WordPress bridge, so it is common among agencies).

Two traps, each of which cost a 404 first:

1. **The route is the post type's `rest_base`, not its name.** Aplin's post type
   is `job_listing` but its route is `/wp/v2/job-listings`; Raise's is
   `matador-job-listings`. Guessing the type name returns HTTP 404
   `rest_no_route`. Read `{base}/wp-json/wp/v2/types` and take `rest_base`.
2. **Paging past the end is HTTP 400**, `rest_post_invalid_page_number`, not an
   empty array — so the loop treats a failure *after* page 1 as the end and only
   a failure *on* page 1 as a broken board.

Location lives in a different place per plugin. WP Job Manager keeps a plain
string in `meta._job_location`; Matador exposes only bare term IDs in the
record, but WordPress also emits readable slugs in `class_list`
(`matador-localities-toronto`, `matador-regions-ontario`,
`matador-workplaces-hybrid`), which is the only way to read it without one
request per taxonomy. `_wp_location` tries meta first, then the slugs.

`content.rendered` carries the full description inline, so this is the only
adapter here that needs no hydrate pass.

**Measured:** 609 postings → 5 matches → **3 above the tracking threshold**, all
from Raise. Aplin returned 301 postings and nothing above 15 — it is largely
accounting, finance and manufacturing recruiting — but it is Edmonton-based, so
it is kept and `board_health` watches it.

### A numeric-entity bug this exposed

`strip_html` folded only the named entities in `_ENT`, so numeric ones survived
the stripper. WordPress REST returns titles like
`Business Analyst &#8211; Senior`, which reached the tracker and the push
notification verbatim. `_NUM_ENT` now folds the numeric dashes and quotes to
ASCII — deliberately, matching what `_ENT` already did, rather than letting
`html_unescape` produce real en-dashes — and anything left over goes through
`html_unescape`.

---

## `amazon` — the first in-house ATS, and why harvesting could never find it

Every other adapter here targets a *third-party ATS product*. Amazon wrote its
own, so it was invisible to the entire discovery toolchain: `harvest.py` probes
token-based platforms, `discover.py --company` probes the same list, and neither
has an Amazon-shaped thing to find. It was not in `targets.json`, not in
`board_health`, and — worse — not in `manual_check.md` either. An unreachable
employer that is *written down* is a known limitation; this was a blind spot.

**How it surfaced.** Not from the radar. A `DevOps Engineer, AFT` req in Toronto
was spotted on LinkedIn, and the URL carried `utm_source=linkedin.com`,
`cmpid=SPLICX0248M` and `ss=paid`. Amazon had *paid* to syndicate it there. That
is the push/pull asymmetry in one artifact: LinkedIn is fed by recruiting
budgets, and an allowlist poller has to go to the source. The req scored **22**
and would have cleared the notify threshold — the radar simply had nowhere to
look.

The endpoint turns out to be one of the better ones on offer:
`/en/search.json` has a real country facet, structured `city`/`state`/
`country_code`, a genuine `posted_date`, and the full description inline, so
like `wpjobs` this needs **no hydrate pass**. One `targets.json` entry covers a
whole country: Amazon Canada is ~425 requisitions in five requests.

Two traps:

1. **`result_limit` is capped at 100 and exceeding it fails silently.**
   `result_limit=500` returns `{"hits": 0, "jobs": []}` — byte-identical to a
   country with no openings, and indistinguishable from success. Same class as
   the SmartRecruiters `totalFound: 0` trap. `AMZ_PER_PAGE` is pinned at 100.
2. **`posted_date` is a localised English string, not ISO** — `"September 25,
   2026"`, sometimes space-padded to a fixed width (`"September  1, 2026"`).
   `days_ago()` parses ISO, and a date it cannot read becomes `None`, which
   means `--max-age` stops filtering that posting. `strptime("%B %d, %Y")` reads
   it but `%B` is **locale-dependent**, and cron runs with a minimal environment
   where `LC_TIME` is not guaranteed to be English — so it would have worked in
   an interactive shell and silently failed on every scheduled sweep. `_amz_date`
   maps the month names by hand for that reason.

One more shape to watch: `team` is an *object*, not a string. Joining it into
the blob raises `TypeError` on the first posting; the readable part is
`team.label`.

**Measured:** 425 postings → 2 passing the title filter → **1 above the tracking
threshold**. The other is `Software Development Manager, Agentic AI DevOps`,
which scores 8 once the `exec` penalty applies. This adapter bought exactly one
match, and it was still worth five requests, because that match was a confirmed
miss rather than a hypothetical.

Geography is unchanged by it: Vancouver 159, Toronto 153, Montreal 20, Ottawa 9,
Calgary 9. Amazon is a relocation-or-remote source, not a local one.

`Edmonton` itself returns 0, but that number needs care: Amazon files its
Edmonton-area sites under suburb names — **Nisku** (4) and **Acheson** (4), in
Leduc and Parkland County, plus Balzac and Rocky View in the Calgary ring —
which is 24 Alberta postings under six place names and not one of them
containing "Edmonton". A human filtering a job board by city misses all of
them. `classify_location` gets it right regardless (`bucket=CA`,
`provinces={'AB'}`), and `title_match` then rejects every one at `tier=0`
because they are fulfillment-centre roles: *Area Manager II, YEG1*, *ICQA Data
Analyst, YEG2*, *Delivery Station Customer Service Associate*. The pipeline
behaves correctly here; the lesson is that a city-name filter is not a
geography filter, which is why province classification exists.

### The rest of the in-house class

Amazon is not special in running its own ATS, only in being reachable. Probed
2026-10-17:

| Employer | Result |
|---|---|
| Amazon | public JSON, no auth — **now polled** |
| Apple | `jobs.apple.com/api/v1/search` → HTTP 401 |
| Microsoft | `gcsservices.careers.microsoft.com` → answered, non-JSON on a first pass |
| Shopify, Nvidia, Intuit, IBM, Telus | `discover.py --company` → no hits; not on a token platform, so each needs `discover.py --url` against its real careers page |

`google` and `meta` *appear* in `targets.json` but are harvest false positives of
the kind warned about above — `recruitee/google` has a best-ever count of 1
posting and is not Google. Presence in the allowlist is not evidence of
coverage.

---

## `avature` — the first platform with no date at all

Every other adapter here gets a publication date from somewhere. Greenhouse,
Lever, Oracle, Workday and Amazon put one in the list response; Ashby withholds
it from the board query but exposes `publishedDate` on the single-posting type;
Jobvite withholds it from the list and leaves schema.org `datePosted` on the
posting page. Avature has **none of those**: no JSON endpoint, no JSON-LD, no
`datePosted`, and no date in the markup of either the result row or the posting
page. Checked both, twice.

So `fetch_avature` reports `posted=""` and `age=None` — "posted age unknown" —
and that is the honest answer rather than a defect. The cost is specific and
worth stating plainly: **`--max-age` stops working on this platform.** A req
that has been open for a year is indistinguishable from one published this
morning. The contrast is Fortinet, added the same day: its four DevOps reqs
scored 10-16 and were *correctly* suppressed at 148, 176, 323 and 393 days old.
Nothing suppresses the equivalent on Avature.

Synthesising a date from first-seen was considered and rejected. It would read
downstream as publication, so every posting that existed before the board was
added would look new on the day it was found and would then age out on a
schedule that has nothing to do with when the recruiter published it — wrong in
both directions, and silently.

The usable substitute is the **Role ID**, which Avature puts in the subtitle and
at the end of every posting URL. EA's 354 live reqs span `209831`-`216503` and
the IDs are roughly sequential, so `216xxx` is current and `213xxx` has been
open a while. That is a proxy, not a date, and it is per-tenant.

### Parsing

Rows are server-rendered and the markup is stable:

```
<article class="article article--result ...">
  <a class="link link_result" href=".../JobDetail/Site-Reliability-Engineer/215922">
  <div class="article__header__text__subtitle">
     Vancouver, Canada - Role ID 215922 - Regular Employee - EA Studios
```

The subtitle is bullet-separated, and **the segments before `Role ID` are all
locations**. A posting open in several offices lists each one, and the extras
use a different field order than the primary — `Vancouver, Canada, British
Columbia` against `Vancouver, Canada` — so neither a positional nor a
`City, Country` parse survives contact with it. Splitting on the bullet and
treating `Role ID` as the terminator is what works. Locations are joined with
`" / "` the way `fetch_ashby` joins secondaries, which is load-bearing:
`Senior Software Engineer (Devops)` is Austin-primary but also open in
Vancouver, and without the join it classifies `US-ONLY` and is dropped. The
segments *after* `Role ID` are the employment type and the department
(`CT - Infrastructure & Platform`) and both stay in the blob, because both
score.

Two traps:

1. **`jobRecordsPerPage` is accepted and ignored.** `=100` and `=200` both
   return 20 rows and a near-identical page length. Nothing errors, so code
   written to request the board in one call would quietly index only the first
   20 of 354 and look like it had swept everything. Same silent-cap class as
   Amazon's `result_limit=500` returning `hits: 0`, and SmartRecruiters'
   `totalFound: 0`. `AV_PAGE` is pinned at 20 and coverage comes from
   `AV_QUERIES`, not from paging the board.
2. **`make_fast.py` rewrites `fast.json` from scratch**, keyed off `TOKEN_SRC`
   and `DICT_SRC`. A new platform missing from those tuples is not an error and
   produces no warning — the next `make_fast.py` run simply writes a `fast.json`
   with no `avature` key, and the board is dropped from the fast lane forever.
   Caught by auditing both tuples against `targets.json` rather than by anything
   failing.

Only `en_US` is polled. EA publishes the same requisitions under `es_ES`,
`fr_CA`, `zh_CN` and others; a second locale would duplicate every posting under
a different URL and defeat the `live`-table dedupe, which keys on URL.

`robots.txt` is permissive here and was checked before anything was fetched:
`Allow: /careers`, `Allow: /*/careers`, and the only `Disallow` is `*qtvc=`,
a tracking parameter the adapter never sends.

**Measured (Electronic Arts, 2026-10-21):** 354 reqs → 160 scanned across 8
queries → **7 matches, all 7 above the tracking threshold** — 48, 45, 44, 33,
26, 24, 17. For scale, the Amazon `DevOps Engineer, AFT` req that exposed the
in-house blind spot scored 22. This is the strongest single board added to the
radar, and it needed a new adapter rather than a `targets.json` line because
`fetch_html`'s `GEN_ROW` is `<tr>`-only and Avature renders `<article>`.

Geography is the reason it scores so well: of 354 reqs, **200 classify `CA`** —
BC 194, QC 30, ON 2 — against 113 `OTHER` and 41 `US-ONLY`. By city that is
Vancouver 170 plus Vancouver-Great Northern Way 27, Montreal 30, Victoria 4,
Toronto 3. It is the most Canada-weighted board in `targets.json` by proportion,
and **none of it is Alberta** — EA has no Edmonton or Calgary presence, so every
match here is a relocation or a remote negotiation.

### What this says about the platform, not the employer

Avature is sold to large enterprises and EA is one tenant of many; the adapter
is tenant-agnostic and takes the locale-scoped careers root, so another Avature
employer is a `targets.json` entry rather than new code. The discovery path is
the weak point: the account token is never in the posting URL — tenants serve
from a vanity domain (`jobs.ea.com`) while the real tenant is `ea.avature.net` —
so `discover.py` classifies these as a **lead**, not an inversion, and
`inbox.py --boards` will surface an Avature link for a human to resolve with
`discover.py --url` instead of adding it automatically.

---

## `teamtailor` — the shape every other platform should have

`{tenant}.teamtailor.com/jobs.json` is a JSON Feed (jsonfeed.org 1.1), and one
request returns everything the pipeline needs per posting:

| field | what it gives |
|---|---|
| `date_published` | a real ISO timestamp — `--max-age` works normally |
| `content_html` | the **full description inline** |
| `_jobposting` | schema.org JobPosting with a structured `PostalAddress` |

So this is the third adapter needing **no hydrate pass** (with `wpjobs` and
`amazon`), and the only one that pairs that with clean dates. It is the direct
opposite of `avature`, added the same day, which has no date anywhere and needs
`<article>` scraping; the two make a decent before-and-after for what a careers
platform can choose to publish.

`robots.txt` was checked before anything was fetched. For `*` it disallows only
`/app/`, `/messages/`, `/messenger/`, `/facebook/tab/` and `/jobs/internal/`,
and the host advertises `Content-Signal: search=yes, ai-input=yes, ai-train=no`
— reading a feed to answer a person's job search is the first two, not the
third.

### Both traps are in the location, and both change the result

**1. `addressCountry` is an ISO code, and bare `CA` is not Canada.** It only
survives `classify_location` when the city itself is already in the
classifier's Canadian list, which the smaller Alberta towns are not:

| location string | bucket | kept |
|---|---|---|
| `Toronto, CA` | `CA` | yes |
| `Lethbridge, CA` | `OTHER` | **dropped** |
| `Medicine Hat, CA` | `OTHER` | **dropped** |
| `Grande Prairie, CA` | `OTHER` | **dropped** |
| `Nisku, CA` | `OTHER` | **dropped** |
| `Lethbridge, Canada` | `CA` | yes |

This is the Amazon Edmonton-suburb failure in different clothing — a genuine
Alberta requisition made invisible by how its country was spelled, in the one
province that matters most here. `TT_ISO` expands the code to a country name
before the string is handed over. Unmapped codes pass through, harmlessly:
`SE` and `DE` reach `OTHER` either way.

**2. `addressRegion` is sometimes a continent, and that silently flips the
bucket.** Teamtailor's own board files Stockholm under region `Sweden` and
Chicago under `North America`. Pasting that through is not just untidy:
`Chicago, North America, United States` classifies **`NA-REMOTE` and is KEPT**,
because "North America" reads as a remote-anywhere-in-NA signal. An on-site
Illinois job would have been shown as a remote opportunity. `TT_SKIP_REGION`
drops continents and a region that merely repeats the country, after which
Chicago reads `US-ONLY` and is correctly excluded.

Neither of these announces itself. Both were found by running the classifier
over the real values before the adapter was written, which is the only reason
they are notes here rather than a quiet hole in the Alberta coverage.

### Paging, written against the Workday lesson

`per_page` and `page` both work and `per_page` was honoured up to 500. The loop
stops on an **empty** page, or when a page contributes no new ids — and
deliberately **never on a short page**, because a server that silently capped
`per_page` below the asked value would make every full page look short and end
the sweep after one. That is precisely how the Workday 40-row cap concealed
itself for months, and the same mistake was available here for free.

### The second `make_fast.py` omission in one day

`make_fast.py` rewrites `fast.json` from scratch from `TOKEN_SRC` and
`DICT_SRC`. A platform missing from those tuples raises nothing, warns nothing,
and simply vanishes from the fast lane on the next regeneration. `avature` hit
this earlier the same day; `teamtailor` hit it again. Two for two means it is
not an oversight but a missing invariant, so adding a platform now ends with
diffing both tuples against `targets.json` keys in each direction.

### Discovery is the easy case here

Unlike Avature, the tenant **is** the subdomain, so one posting URL yields the
whole board and `discover.py` inverts it outright rather than filing it as a
lead. The region segment is part of the identity and is rebuilt from the real
host, never assembled from the company name: commonsku is
`commonsku.na.teamtailor.com`, while European tenants carry no region at all.
`probe_board` then validates the candidate through `fetch_teamtailor` itself,
so a token that inverts cleanly but throws inside the adapter never reaches
`targets.json`.

**Measured (commonsku, 2026-10-21):** 5 reqs → **1 match at score 43** —
`DevOps Engineer II`, Toronto, classified `entry`, which is a closer profile
fit than most of the higher scorers on bigger boards. The employer did not come
from harvesting: it arrived in a LinkedIn job-alert email and was surfaced by
`inbox.py`, then the posting URL inverted straight into a target. That is the
whole intended path from alert mail to polled board, working end to end for the
first time.

---

## `insightglobal` — the agency board that *is* pollable, and a wrong verdict

"Staffing agencies: the platforms they are actually on" above concluded that
agencies are structurally hard: their names defeat token guessing, and the ones
with real boards post through their own sites. Insight Global is the
counter-example that fits that conclusion rather than contradicting it. It was
found by a human — a recruiter pointed it out, 2026-10-23 — and its board is
not an ATS product at all. Like `amazon`, it is an **in-house ATS**, so
`harvest.py` and `discover.py --company` can never fingerprint it; it belongs
with "the rest of the in-house class", not with the agency-token experiment.

### The verdict that was wrong, and why

The board was first investigated and reported as **unreachable**. That was
wrong, and the way it was wrong is the useful part.

`/jobs/` is an Angular SPA. Its runtime config names an API and a Microsoft
Entra CIAM tenant, and every path probed under that API answered
`401 WWW-Authenticate: Bearer` — `/my/jobs`, `/my/jobs/search`, GET, POST, even
OPTIONS. A blanket 401 across an entire prefix reads exactly like a login wall,
and it was reported as one. The bundle says otherwise:

```js
get jobsBasePath() {
  return this.msalService.instance.getActiveAccount() ? "/my/jobs" : "/all/jobs"
}
```

There are **two lanes**. `/my/` is the signed-in one and really is gated;
`/all/` is anonymous and entirely open. The 401s were real but proved only that
the wrong door had been knocked on. `/all/jobs/suggested` and `/all/locations`
were both sitting in the grep output that produced the wrong verdict and were
read straight past.

The lesson is narrow and worth keeping: **an auth gate on one prefix is not
evidence about the origin.** Before calling an SPA's data unreachable, find the
base-path expression in the bundle rather than probing paths — a ternary on
"is anyone signed in" is a common shape, and it is invisible to path guessing.

Two other dead ends were real, and are why the first pass went looking for a
scraper at all: the search route has **no SSR** (`/jobs/search/...` and every
`/jobs/{id}` shape return the same 29,697-byte shell), and the **old board is
decommissioned** — `insightglobal.com/jobs/find_a_job/.../job-433450/` style
URLs, still indexed by search engines, now answer **HTTP 410 Gone**. Anything
found for this employer in a search index is a ghost of that board.

### The API

| call | gives |
|---|---|
| `GET /all/jobs?filter.status=active&filter.locations=ON&page=1&size=50` | the list, plus `pageMetadata{size,number,totalElements,totalPages}` |
| `GET /all/jobs/{requisitionId}` | the same row **plus `descriptionHtml`** |
| `GET /all/jobs/{requisitionId}/details` | the same description under a different key — redundant, not fetched |

Other accepted facets, from the bundle: `keyword`, `sort`, `filter.jobType`,
`filter.includeOnlyRemoteWork`, `filter.minimumPayRateGreaterThan`,
`filter.distance`. Nested filters flatten to dot notation (`filter.locations`)
because the client builds params with a recursive flattener.

`size` is **capped at 50 and clamps silently** — ask for 500 and the response
says `"size": 50`. This is the `AMZ_PER_PAGE` trap again in a politer form: it
does not fail, it just quietly returns less. Paging reads
`pageMetadata.totalPages` rather than trusting the request.

Human URL is `https://insightglobal.com/jobs/{requisitionId}` (the SPA's
`:id` route), which is what the tracker links to.

### Enumerate by province, not by keyword

This is the first adapter here where **keyword search is the wrong axis**, and
the numbers are not close. Measured 2026-10-23:

| approach | requests | Canadian reqs found | truncation |
|---|---|---|---|
| 13 × `WD_QUERIES`, 6 pages each | 78 | 60 | heavy — `platform engineer` reported 1,486 hits, 300 read |
| 13 × province via `filter.locations` | ~11 | **282 (all of them)** | none |

The endpoint ORs loosely, so a two-word query matches most of the US
inventory and the relevance ranking decides what survives. Enumerating
provinces makes the server do the only filtering it is good at — geography —
and leaves title filtering to `TITLE_RULES`, which is better at it than a
remote ranker. Fewer requests, complete recall, and no truncation register to
maintain.

Full Canadian inventory at the time of writing: ON 192, BC 45, QC 25, AB 9,
NS 4, MB 3, SK 2, NB 2 — **282 active**, six pages' worth.

### `administrativeArea` is not country-safe

The field looks like a province code and is not one. In this feed:

| value | what it means |
|---|---|
| `CA` | **California** — 22 US cities carried it (San Diego, Irvine, San Jose…) |
| `TG`, `KA`, `MH`, `AN` | Indian states (Telangana, Karnataka, Maharashtra, Andaman) |
| `São Paulo`, `Rio de Janeiro` | Brazilian states, spelled out |

So the country filter **must** be the server-side `filter.locations` facet,
which is exact — `ON` returns Ontario only. Filtering this field locally would
have swept 22 California jobs in as Canadian on the first run.
`classify_location` reads `San Diego, CA` as `OTHER` and would have caught most
of it one stage later, but the right place to be correct is in the fetch, before
282 rows become 500. The province codes are safe to drive the facet from for a
separate reason worth stating: **none of the 13 collides with a US state code**
— Nebraska is `NE`, Pennsylvania is `PA`.

`workRemote` is a real boolean, and the location string stays the client's city
regardless, so the adapter appends `/ Remote` for those rows — without it a
remote req reads as on-site and `arrangement()` never sees it. 26 of 282.

### Offshore markers in the title: flagged, not dropped

Staffing agencies sell offshore hiring, and Insight Global marks it in the
**title** while filing the req at the client's Canadian address. `MLOps
Engineer - INTL India` sits at `workAddress: Vancouver, BC` and scores **39** —
well above the notify threshold — and its description mentions neither India
nor Canada. The title is the only geographic signal that exists.

`offshore_marker()` adds a `⚠️` line to the digest instead of filtering the row
out. Three of 282 rows carry a marker, and the evidence is thin in both
directions: `Marketing Campaign Manager (Intl.)` in Kanata is plausibly a
Canadian role with an international remit, and silently hiding a Vancouver req
on one title token is the worse error. The check requires a **country name**
after `INTL` (or a bare `LATAM`/`EMEA`/`APAC`) *and* a Canadian location, so it
stays quiet on `LATAM - Lead Data Engineer` in San Francisco, which is simply a
US job. Run against all 295 titles then in the tracker: **zero** false flags.

### Hydrate, and the `make_fast.py` invariant

The list call carries no description, so this sets `hyd` and takes the JD from
`/all/jobs/{id}` in pass 2 — one request per finalist, no HTML scraping, the
same bargain `greenhouse` and `ashby` make. It is *not* in the no-hydrate class
with `wpjobs`, `amazon` and `teamtailor`.

`insightglobal` was added to `make_fast.py`'s `DICT_SRC` **in the same change**,
and the both-ways diff against `targets.json` keys was run before the change was
called done: 21 adapters, 21 entries, no gaps in either direction. `avature` and
`teamtailor` each hit that omission silently; writing the invariant down was
supposed to end it, and this is the first platform added since, so it is the
first test of whether it did.

**Measured (2026-10-23):** 282 reqs scanned → **7 matches**, in 20.5s with zero
non-Canadian leakage and zero duplicate URLs. Top of the run: `Platform
Engineer, Network Operations` (Vancouver) **44**, `Senior Kubernetes / Cloud
Platform Engineer` (Markham, remote) **36**, `AI Platform Engineer` (Toronto)
**21**. Mix across the Canadian inventory is 40 contract / 14 perm / 5
contract-to-perm — agency-shaped, as expected, and the pay rates are published
(`payRate.min`, hourly or salary) which most employer boards do not do.

`robots.txt` was read before anything was fetched. It is unusually explicit —
it names search and AI agents and states that "every public page is open",
closing only `/wp-content/uploads/`, the WordPress admin, internal site search,
and the job board's **logged-in** areas (`/jobs/applied`, `/jobs/saved`,
`/jobs/profile`). `/all/jobs` is unauthenticated and not disallowed, and job
search results and job pages are permitted by name.

## Ashby rate-limits by volume, so the fix is a gap and not a worker cap

Growing the Ashby list from **55 to 95 boards** in one day broke boards that had
worked for months. Every sweep from that point answered `HTTP 429` for 6-14 of
them, rotating with whichever ones the thread pool reached after the limit
tripped, and **7 of the 16 casualties were pre-existing** boards — `slant`,
`solace`, `synthetic`, `telus-digital`, `thinkific`, `trulioo`, `wealthsimple`.
Nothing was wrong with any of them: asked serially, all 95 answer 200. So the
digest's **"Dead boards"** footer was reporting live boards, which is the
dangerous part — that footer is the signal `discover.py --verify` acts on.

The instinct is to cap concurrency, and it is wrong. 55 boards through the same
24-worker pool never tripped the limit, so what Ashby counts is requests per
window rather than simultaneous connections, and a semaphore does not reduce
volume. A minimum gap does, and `_jb_wait` was already the precedent.

Picking the value took two measurements, and the first was wrong:

| gap | test | result |
|---|---|---|
| 0.4s | one sweep, 95 boards | 95/95, 2,484 postings, 37.9s |
| 0.4s | a second sweep immediately after | **failed partway** |
| 0.8s | two sweeps back to back | 95/95 both, **zero 429s** |

That the *second* 0.4s run failed is the whole lesson: the bucket is depleted by
sustained rate, not just by the opening burst, so a value that survives one
sweep in isolation proves very little. It refills quickly — every board answered
200 again within two minutes — and Ashby sends no `Retry-After` or rate headers,
so the shape can only be inferred by probing it.

0.8s costs a 76s serialised chain on the 30-minute lane and ~11s on the fast
lane's 14 Ashby boards, both running alongside the other platforms rather than
adding to them. The two back-to-back sweeps are ~190 requests over ~160s of
continuous load, which is harsher than the worst real overlap: the fast lane at
`:35` running into the 30-minute lane at `:37`, about 109 requests in ~87s.

Both passes take the gate, because `hydrate` asks the same host once per
finalist. `board_health.py` inherits it for free by calling `jr.ADAPTERS` — which
matters, because it polls every board at 06:50 with its own 12-worker pool, and
its entire job is to alert when a board returns nothing. Without the gate it
would have rate-limited itself and pushed a false "stopped returning jobs"
alert for a dozen healthy Ashby boards.

## two Workday tenants sent no location, and both boards went quiet

`classify_location("")` returns `("OTHER", False)` — `keep=False`. So a posting
with an empty location is discarded. Two tenants send `locationsText` empty on
**every** posting:

| tenant | postings | what they contributed |
|---|---|---|
| Thomson Reuters | 78, all empty | nothing, for weeks |
| Accenture | 156 Canadian, all empty | nothing |

Neither reported an error. The sweep fetched them, classified every row
`OTHER`, dropped them all, and said nothing — the failure mode that costs a day
to notice, except here it cost rather longer because there was no symptom at
all. Thomson Reuters was the find: an existing board, a large Toronto employer,
and among the discarded rows a **"Lead Cloud Platform Engineer, Azure"**.

Two other fields carry the geography and **neither is sufficient alone**:

- **`bulletFields`** — Thomson Reuters: `["Toronto", "Ontario", "JREQ204759"]`,
  the complete city list including every city of a multi-site req. Accenture:
  `["R00360485", "Location Negotiable"]` — the useful half is simply absent,
  and the req id is in slot 0 where Thomson Reuters has a city, so no fixed
  index works either.
- **`externalPath`** — Accenture: `/job/Ottawa-150-Elgin-St-Corp/…`, the real
  office. Thomson Reuters: a req open in Toronto reads
  `/job/United-States-of-America-Eagan-Minnesota/…`, which classifies
  **US-ONLY** and would drop a Toronto job.

So `wd_location()` joins both and lets the classifier decide. Dashes become
spaces first, because the classifier reads
`"United-States-of-America-Eagan-Minnesota"` as `OTHER` but the spaced form as
`US-ONLY`, and correctly labelling a US posting US is the whole reason the path
is consulted. Repeated words are then collapsed, so Thomson Reuters' bullets
plus path reduce from `"Toronto, Ontario, Canada Toronto Ontario"` to
`"Toronto, Ontario, Canada"`.

Req ids are dropped by **shape, not position**: upper-case alphanumerics with
at least one digit and no lower-case. That matches `JREQ204759`, `R00360485`
and `ATCI-5447017-S1998490`, and leaves `"Toronto - 100 Adelaide St W"` alone,
which has lower-case letters.

**Measured after the fix, against the live boards with the Canada facet
applied:** Thomson Reuters **79/79 CA** (was 0 usable), Accenture **153/156
CA** — the 3 remainder being "Location Negotiable" reqs with no usable path.

### I rejected Accenture for the wrong reason first

Accenture was rejected the same day on the grounds that `searchText: "devops"`
answers `total: 2000`, making it an Amazon-shaped sweep of a global req pile.
That number came from a **hand probe that applied no facets**. `fetch_workday`
does `t.get("country_facet") or _wd_country_facet(api)`, Accenture nests its
country facet as `locationCountry` under `locationMainGroup`, `_wd_country_facet`
already walks nested values, and `WD_CANADA` is already the correct id. The
board the adapter actually sees is **156 Canadian postings, 19 for "devops"**.

The tell was in the data and I read past it: the adapter returned exactly 156
postings and the Canada facet count was exactly 156. Two equal numbers from
independent sources is not a coincidence to note and move on from.

## `breezy` — the whole board in one request, and a description that is not

Breezy publishes every posting as JSON at a fixed path, no auth and no paging:

```
GET https://{token}.breezy.hr/json
```

The token is the subdomain. `robots.txt` disallows only `/css`, `/fonts`,
`/stylesheets` and `/javascripts`, so the board and the postings are both fair
game — unlike **iCIMS**, whose careers host answers `Disallow: /` and is
therefore not polled at all, which cost three otherwise-addable boards
(Porter Airlines and Bayview ×2).

The list call is unusually complete — structured location (country, state,
city, plus `is_remote`) and a real `published_date` — with one gap: **no
description**, which the scorer needs. Each posting page embeds a schema.org
`JobPosting` in `ld+json` carrying the full description and `datePosted`, so
`hydrate` reads that one structured field instead of hunting for a content div.
On Auctria's DevOps req that takes the blob from 48 characters to 2,998, and
the posting scores **28** — tier 4, family `devops`, bucket `CA`.

Location may be country-only: Auctria's remote req gives nothing finer than
`Canada`, which the adapter renders `"Remote - Canada"` rather than dropping.

### adding a platform is three places, and the third is now a test

`ARCHITECTURE.md` already recorded that `avature` and `teamtailor` were each
silently absent from the 5-minute lane because `make_fast.py`'s
`TOKEN_SRC`/`DICT_SRC` was not updated, and that the fix was to run the
both-ways diff **by hand**. Doing it by hand is exactly what failed twice, so
`TestMakeFastCoverage` now asserts it: every board key in `targets.json` is
known to `make_fast`, every platform `make_fast` names has an adapter, and the
two lists do not overlap. Verified to bite — with `breezy` omitted it reports
`{'breezy'}`.


## the location filter was silently dropping worldwide-remote work

`classify_location` sorts every posting into a bucket and the sweep keeps only
some of them. For most of this tool's life that list was `CA,NA-REMOTE,MULTI`,
and the failure it caused was invisible precisely because it looked like
correct behaviour: nothing errored, no board went quiet, the digest just never
mentioned a whole class of job.

Four wordings fell through to `OTHER`, which is dropped:

| location string | old bucket | new bucket |
|---|---|---|
| `Remote, Global` · `Global Remote` · `Home based - Worldwide` | `OTHER` | **`GLOBAL`** |
| `Americas Remote` | `OTHER` | **`NA-REMOTE`** |
| `Americas` · `Home Based - Americas` | `OTHER` | **`NA-REMOTE`** |
| `London / Dublin / Hungary / Toronto / Berlin` | `OTHER` | **`CA-OPTION`** |
| `Calgary, Alberta / Atlanta, GA / Arizona` | `US-ONLY` | **`CA-OPTION`** |

Each has its own cause. **Global remote** had no rule at all. **`Americas
Remote`** did have one — `remote\s*[-,]?\s*americas?` — but only in that word
order, so `Remote - Americas` classified and `Americas Remote` did not; that one
regex hid Customer.io's entire Americas lane. **`CA-OPTION`** is the subtlest: a
Canadian city in a multi-location req lost to the foreign veto, because
`NOT_CANADA` saw Germany in the same string and threw the whole posting away.
Judging each `/`-separated segment on its own fixes it, and `canadian_option`
recurses exactly one level deep because a segment contains no separator.

`GLOBAL` is kept deliberately narrow. A bare `Remote` or `Fully remote` does
**not** qualify, because in practice those mean remote-within-the-US, and
`work from anywhere in the United States` says so outright — the regex carries a
negative lookahead for it. `Latin America Remote` is the mirror-image trap on
the Americas rule: the reverse word order would have admitted it, so
`AMERICAS_LATAM` vetoes latin/south/central — and `latam` — explicitly.

The fourth wording is the same rule read one notch wider. `Americas Remote`
was fixed by matching either word order, but both orders still need the word
`remote` to be present, and two wordings in the wild do not supply it: a plain
`Americas` (how **every Resend req** is filed, including its `Platform
Engineer`) and `Home Based - Americas`, the EOR phrasing, which accounted for
**74 postings in one sweep**. A bare `Americas` is matched **plural only**,
because an unqualified singular `America` is vanishingly rare while
`Americana` is both a Brazilian city and a Los Angeles mall — all three appear
in real location fields, and the singular would have claimed them. Dropping
the `remote` requirement from the veto too means `Americas (LATAM)` is still
rejected; `North & South America` survives because `NORTH_AMERICA` claims that
string one branch earlier.

### vendor-family titles do not ride in on GLOBAL

The first measured run of this change was wrong in a way worth recording.
`GLOBAL` exists only because a req is open to the whole world, so it carries no
evidence that *this role* suits you — and the vendor-family rules (support,
sales, field, solutions engineer) are the loosest in `TITLE_RULES`. Admitted
together, they put seven Canonical support and sales reqs **above every real SRE
role in the same batch**: `Associate Linux Support Engineer` scored 24 while
`Site Reliability / Gitops Engineer` scored 15. Support roles are excluded by
request, so `NO_VENDOR_BUCKETS = {"GLOBAL"}` drops them. `CA-OPTION` is
deliberately *not* in that set: a named Canadian city on the req is the same
evidence `CA` has, where vendor-family already counts.

### what it actually changed, measured over one full sweep

56,524 postings, 505 boards:

```
bucket        before    after   delta
CA             11400    11400      +0     <- bit-identical
MULTI           1257     1257      +0     <- bit-identical
NA-REMOTE        128      147     +19
GLOBAL             0      148    +148
CA-OPTION          0       15     +15
OTHER          30189    30009    -180
US-ONLY        13550    13548      -2
```

**Postings kept before and dropped after: 0.** The change is purely additive by
construction — `shadow`/`classify_location` returns the existing verdict
untouched whenever `keep` is already true, so nothing that reached the tracker
before can be reclassified or lost. That also means no migration: unlike the
scorer rebuild, no tracker row needs rescoring.

20 postings are newly admitted with a matching title, 0 of them vendor-family.
**Only 9 actually surface**, because `--max-age 30` suppresses the rest, and
that is the honest number — the scoping pass that predicted 17 had not applied
the age filter. The suppressed 11 are evergreen reqs nobody ever closes:
Canonical's `Site Reliability / Gitops Engineer` is **2,678 days** old and its
`Senior SRE / Gitops Engineer` 1,071, while Metabase's `Senior SRE/DevOps
Engineer` is 2,359. Ashby boards supply no `posted` date before hydrate, so
Supabase's rows carry `age=None` and pass — pre-existing behaviour, not
something this change introduced.

The nine: eight Supabase platform/SRE reqs (`Remote, Global`, scoring 29–45) and
the ElevenLabs `Infrastructure Engineer` filed in **Toronto** at 29.

### the bare-Americas rule, measured on its own

The same 56,524-posting snapshot, classifier before vs after that one rule:

```
NA-REMOTE        147 ->   221    +74
OTHER          30009 -> 29935    -74
```

Every other bucket bit-identical, **0 kept before and dropped after**. All 74
are Canonical `Home Based - Americas` rows and exactly **one** carries a
matching title — `Telco Cloud Field Engineer`, vendor family, tier 3 — which
`--max-age 30` suppresses anyway at **1,645 days** old. So the measurable gain
is not in the snapshot at all: it is Resend, added after the snapshot was taken,
whose entire board is filed `Americas` and whose `Platform Engineer` and
`Security Engineer, Platform` were invisible for that reason alone.

That single Canonical hit is worth recording for a second reason. `NA-REMOTE`
is **not** in `NO_VENDOR_BUCKETS`, so vendor-family titles do count there. The
snapshot's 147 pre-existing `NA-REMOTE` rows contain **zero** vendor postings
and this rule adds one stale one, so the pressure that justified the `GLOBAL`
gate does not exist in this bucket — gating `NA-REMOTE` too would retire a
working bucket/family combination to fix nothing that happens.

### blast radius

Two edits in one file. `bucket` is never written to `applications.md` and is
never read by `serve.py` or `serve_page.html`, so the web app needed nothing;
neither `daily.sh` nor `fast.sh` passes `--bucket`, so both inherit the new
default. The only other place a bucket is recomputed is the Workday
`N Locations` path: the adapter corrects `location`, `job_radar.hydrate()`
re-derives the geo fields from it through `classify_location`, and so picks
up the new rules for free — the post-hydrate re-filter repeats the
vendor-family condition so a Workday row cannot enter `GLOBAL` through it.
- Databento `Site Reliability Engineer` — filed `Remote / San Francisco / New
  York / Salt Lake City`, JD reads *"100% remote, teammates living around the
  globe and paid in their local currency"*.

This cannot be fixed with a location rule, and it cannot be fixed cheaply with a
JD rule either: the evidence lives in the description, descriptions are only
hydrated for finalists, and finalists are chosen *after* the location filter
runs. The pool is **286 US-ONLY postings carrying a tier-4 title**, so checking
them means 286 extra fetches per sweep — far too much for a lane that fires
every five minutes. If it is ever worth doing it belongs in a separate
once-daily pass, not here.

## ratecheck could not see the lane that makes most of the requests

`ratecheck.py` exists to answer one question — are we being throttled? — and
until 2026-10-28 it read `radar.log` and nothing else. That is the 30-minute
sweep: 26 runs a day. The fast lane makes **156 runs a day** and writes
`fast.log`, and the weekly `fast.json` rebuild writes `refresh.log`. Neither
was read. The lane with six times the request volume was the one lane the
rate-limit monitor could not see.

It was worse than an unread file. `fast.sh` captures the digest and keeps only
the lines it wants:

```bash
printf '%s\n' "$out" | grep -E '^_.*scanned|^>> '
```

Rate-limit lines are `- workday/BDO Canada: HTTPError HTTP Error 429: Too Many
Requests`, so that filter **discarded every error the fast lane ever hit**.
`grep -c 429 fast.log` returning 0 was not evidence of health; it was evidence
of filtering, and reading it as health is exactly the trap.

`refresh.log` had the mirror-image problem. `refresh_fast.sh` piped the sweep
through `| tail -3`, and the first real run of that lane produced three 429s on
`workday/BDO Canada` — which reached the log **only because they happened to be
the last three lines of the digest**. Four errors, or one Workday truncation
line after them, and the log would have shown none of it.

The fix is three parts, because any one alone leaves a hole:

- `fast.sh` and `refresh_fast.sh` keep `^- [a-z]+/` — the dead-board and
  truncation lines. It cannot match a posting (`- **Company** ·`,
  `- matched:`, `- https://…`, `` - `CA` · `` — none is
  lowercase-word-slash), and on current boards it costs nothing: no board in
  `fast.json` produced an error line in the three sweeps before the change.
- `ratecheck.py` reads all three logs, with the run key taken from the line
  rather than the file, because the three lanes delimit runs three ways — a
  `# Job Radar` header, a stamp prefixed to every line, and a `=== … ===`
  banner. A log that does not exist yet is skipped, not an error.
- the lane is **part of the run key**. The fast lane and a sweep both fire at
  `:07`, so a key of bare UTC stamp would add their errors together and report
  one run that never ran.

### a per-run threshold cannot see the fast lane's shape of trouble

`PER_SWEEP_ALERT = 5` was written for a lane that runs 26 times a day. A tenant
that throttles the fast lane steadily yields 2–4 errors in each of 156 runs —
several hundred lost queries a day, never once tripping a count of 5. So a
lane's **day total** alerts too, at `PER_DAY_ALERT = 20`.

20 is read off the history, not chosen. Every real incident in 40 days of
`radar.log` ran 29, 38, 39, 156, 222 and 222 errors in a day; every other day
was 0 or 2. Nothing between 3 and 28 has ever happened, so the threshold sits
in that gap: it fires on all six incidents and on none of the quiet days.

### never rewrite a shell script while cron is running it

Applying the change above cost one fast-lane run, `rc=127`:

```
01:15:01Z  fast  rc=127  149s
01:17:03   fast.sh rewritten in place
```

The run started at 01:15 against the old file and was still sweeping two
minutes later. **bash reads a script incrementally, by byte offset.** When it
finished the sweep and went to read the next line, the file under it had been
replaced and its saved offset now pointed into the middle of a comment, so it
executed `dropped them, which meant…` and died with `dropped: command not
found`. `bash -n` passes on the file; the comment block runs clean in
isolation; nothing was wrong with the script. The edit was wrong.

`open(path, "w")` truncates and rewrites in place, which is precisely what a
running script must not have happen. Every data file here is already written
`temp + os.replace`, which swaps the directory entry and leaves the running
process reading the old inode untouched — the same rule applies to the scripts,
and did not get applied to them. The next run at 01:20 was clean with no
intervention, because each fast run re-polls every board from scratch; the cost
was one skipped cycle, and `cronwrap.sh` caught it and pushed the failure to
the phone, which is the part that worked.

## deleting a job left half of it behind

The tracker, the web app and the database are three views of one thing:
`applications.md` *is* the web app's data — `serve.py` parses it on every
request — and `tracked_live` holds the liveness state the page decorates it
with. `delete_job` removed the markdown row and its detail block, recorded the
URL in `dismissed` so the next sweep would not re-add it, and **left the
`tracked_live` row where it was**.

By 2026-10-28 that was 187 orphan rows against 110 real ones. All 187 were in
`dismissed`, which is the proof of what happened: every one was a deliberate
delete that never finished. They had been cleaned out by hand at least three
times, which is the signal that the cleanup belonged in the code.

They are not inert. `verify_tracked` re-checks every row in that table against
its board on every run — 281 rows were being verified to report on 110 — and
`append_to_tracker` reads the same table for `gone`/`stale` state. So the fix
is one statement in the same transaction as the `dismissed` insert, which is
written first: `dismissed` is what stops a re-add, so if the live delete fails
nothing can come back.

## an age rule needs a date, and a quarter of the rows have none

`--older-than 20` sounds like one line until you look: 25 of 110 rows carry
`Posted: ?`. An ATS that omits the field, and every mail-sourced row, arrive
that way — and some of those were found the same morning. Reading `Posted`
alone cannot tell a req found at breakfast from one filed in September.

Every detail block carries **`Found:`**, the day the row entered the tracker,
so age falls back to that. With the fallback nothing in the tracker is
undatable. `Found` is a *lower* bound — a req found on the 27th may have been
posted weeks earlier — and that is the safe direction for a rule that deletes:
it under-states age, so it keeps a row too long rather than removing one too
early.

The guard that already existed is the other half. Purging 37 expired rows by
hand on 2026-10-13 also deleted two APPLIED jobs, PagerDuty and Manulife,
which had to be restored from backup. Anything whose status is not `toapply`
is kept however old it is; `--include-applied` overrides and says what it is
about to lose. On the 2026-10-28 run that guard saved four rows, one of them
an application sent six weeks earlier.

### `--max-age` had a hole exactly the shape of these rows

Pass 1 reads:

```python
if j["age"] is not None and j["age"] > a.max_age:
```

`None` means "the board did not say", and it must pass — otherwise every
undated posting on every board would be discarded wholesale. But several
adapters only learn the date in **pass 2**, from the posting page's
`datePosted`, and nothing looked at `age` again after hydrate filled it in.

So the 30-day cap never applied to those boards at all. The evidence was in the
tracker: 29 rows filed within three days whose postings turned out to be 22 to
274 days old — Accenture at 92–93 days, Nasdaq at 231 — every one of them
through this hole, and the purge above was partly cleaning up after it.

`hydrate()` now re-derives `age` when it was unknown and a date arrived, and
main() re-applies the cap to the corrected value, reporting the count in the
sweep footer the same way the `"N Locations"` geography re-check does. A date
from pass 1 is never overwritten: only a *missing* age is filled, so a hydrate
that reads a different date cannot silently re-age a row.

## the title gate was the one filter that could not report itself

Of the three gates in pass 1, two keep a record and one does not.
`classify_location()` reports `dropped_geo` in the sweep footer, the age cap
reports `dropped_age`, and a **tier-0 title is dropped with no trace anywhere**
— never hydrated, never scored, never printed, never logged. Roughly 56,000 of
the 58,300 postings a full sweep reads leave through that gate every half hour
and nothing records what they were.

So "are we missing relevant jobs?" was a question the tool structurally could
not answer. Every title gap found so far was found by accident, by noticing one
posting by hand: the `"Engineer II"` level bug (9 of 12 such titles were being
scored as entry and collecting the +4 junior bonus), `"Senior Associate"` being
read as senior on a banking ladder where it is a mid rank, and the kubernetes
adjacency gap. Three real defects, all found by eye, none by the tool.

### measuring it first, because the shape of the problem was not obvious

2,958 real titles, pulled from six live Greenhouse boards:

```
raw titles              2,958
pass the title gate        74   (2%)
tier 0 -> invisible     2,884   (97%)
```

The 97% is **correct**, and that is the first thing a detector has to respect.
Stripe alone listed 729 postings, overwhelmingly risk, fraud, legal and sales.
A naive detector keying on the obvious words produces a review list made almost
entirely of jobs nobody wants:

```
Fraud Operations Analyst          Marketing Operations Manager
People Operations Specialist      GTM Strategy & Operations Analyst
Business Systems Architect (Tax)  FP&A Analyst, Cloud Finance
```

`operations`, `systems`, `cloud` and `pipeline` all appear in business titles an
order of magnitude more often than in infrastructure ones. Keying on bare
`\boperations?\b` adds **12** titles to the review list, of which one is real.

### three separate mechanisms produce a real miss

Measured with the rules as they stand:

```
Platform Engineer                     tier 4  PASS
Sr Platform Monitoring Engineer       tier 0  INVISIBLE   <- adjacency
Infrastructure Engineer               tier 4  PASS
Infrastructure Operations Analyst     tier 0  INVISIBLE   <- adjacency
Network Operations Engineer           tier 2  PASS
Network Engineer                      tier 0  INVISIBLE   <- no rule at all
Automation Engineer                   tier 3  PASS
DCSC Automation Specialist            tier 0  INVISIBLE   <- head noun missing
Lead Cloud Platform Engineer          tier 4  dropped: level=exec
```

1. **Adjacency.** `\bplatform\s+engineer` requires the words to touch. One
   inserted word hides a genuine platform role. The fix already exists in the
   rule set and is applied to exactly one of the 22 rules — the kubernetes rule
   carries `[\s/()\[\],.-]*(?:[a-z0-9]+[\s/()\[\],.-]+)?` between token and head.
2. **A missing head noun, or no rule.** `automation engineer` is covered,
   `automation specialist` is not. `Network Engineer` and `Capacity Engineer`
   are untouched by any rule.
3. **`level_of()`, a second title gate.** `L_EXEC` matches staff, principal,
   architect, director, head of, vp, manager, **lead** and fellow, so a tier-4
   title can still be excluded by `--level entry,mid,senior`. This is why three
   of Thomson Reuters' four titles were never going to alert.

The property that makes all of this tractable: `title_match()` returns the
**maximum** tier among matching rules, so a rule added to `titles.json` can only
ever raise a posting's tier, never lower one. The list is safe to extend, which
means the problem is evidence, not design.

### the detector is three patterns, and the exclusions are most of the work

`near_miss()` is deliberately not one regex. It requires a **technical token**
and an **engineering head noun**, and rejects **business domains** and **product
engineering**. The last exclusion is the one that mattered: titles of the shape
`Senior Software Engineer, Backend (Card Loan Platform)` — where `platform`
names the product and not the work — were **116 of the first 146 flags**.
Affirm, Stripe and Databricks list dozens each, and they are also not the jobs
this search is for.

```
first attempt   146 of 2,884 rejects flagged   (unreadable)
+ business-domain exclusion
+ product-engineering exclusion
+ the sweep's own level and age tests
final            19 of 2,884 rejects flagged   (0.66%)
```

All 19 are plausible infra roles: Capacity Engineer, Network Deployment
Engineer, Senior Network Engineer, Infrastructure Operations Analyst, Sr
Platform Monitoring Engineer, DCSC Automation Specialist, DCIM Administrator,
Cloud Security Engineer, Technical Operations Engineer.

`operations` is admitted only when **qualified** by a technical word —
`(technical|service|systems?)\s+operations?` — which adds exactly one title,
the genuine `Technical Operations Engineer`, against twelve for the bare word.

### where it is collected, and why that position is the whole design

Collection happens **inside the pass-1 loop, after the location test**. That
ordering is not incidental:

- Collecting before the location test would log tens of thousands of US and EU
  titles per sweep.
- Collecting after it leaves only rejects that were *otherwise eligible* — the
  posting is somewhere you could work, recent enough for `--max-age`, and at a
  level `--level` accepts. The log answers "what would have been shown but for
  the title rule", which is the only version of the question worth reading.

Three further constraints, each chosen to make the feature unable to cost
anything:

- **Full sweeps only** (`a.targets == TARGETS`). The fast lane polls the same
  100 boards 156 times a day and would add nothing but 156× the write volume.
- **A table, not a log file.** A full sweep re-rejects the same titles 26 times
  a day; `INSERT OR IGNORE` on a `url` primary key deduplicates for free,
  exactly as `seen` does, and `first_seen` keeps the first sighting.
- **Written last, in its own transaction, after the claim.** `db_write()`
  returns False on a lock rather than raising, and nothing reads `near`. If a
  diagnostic write ever blocked and took the `seen` claim with it, a review log
  would be costing real notifications — the one trade this feature must not
  make.

Read it with `nearmiss.py`. Nothing in the decision path reads the table, and a
test asserts that `near_miss()` cannot alter tier, family or level.

### the test could not use the existing end-to-end check

`selftest`'s one-board sweep passes `--targets` a temporary file, so
`a.targets == TARGETS` is false and the near-miss path is switched off — correct
behaviour, and useless as a test of it. The integration tests in `test_pure.py`
run the real `main()` in-process against a fake adapter instead.

Registering that fake is where the module boundary earned its keep. The obvious
move, replacing `jr.ADAPTERS`, passes the test and **fails the boundary check** —
`ADAPTERS` is not in `job_radar.__all__`, because `job_radar` must not re-export
the adapter registry and let callers depend on it through the wrong module.
Widening `__all__` to quiet the check would have traded the architecture for a
test. The legitimate seam was already there: `from adapters import ADAPTERS`
binds the *same dict object*, so inserting a key through `adapters.ADAPTERS` — a
declared name on the package that owns it — is visible to `job_radar`
immediately. Same seam `TestAgeFromHydrate` uses for `HYDRATORS`.

## the commit gate removed itself and reported success

Found while committing the near-miss log, and the mechanism is worth keeping
because nothing in the system noticed.

The in-place edit helper used to apply that change wrote its result to a temp
file and `os.replace`d it over the original. A freshly created temp file gets
default permissions, so **every file it touched came back at 0644** — and three
scripts lost their executable bit: `job_radar.py`, `selftest.py`,
`test_pure.py`.

Losing `+x` on those is invisible from every direction the tool looks:

- the cron lanes invoke `python3 job_radar.py`, which does not need the bit;
- `selftest`'s *"every cron command exists and is executable"* check covers the
  commands in the crontab, and those are the `.sh` wrappers, not the Python;
- `git` recorded `mode change 100755 => 100644` in the diff, where nobody read it.

And then the part that matters. The pre-commit hook began:

```bash
[ -x "$R/selftest.py" ] || exit 0
```

The intent was "skip quietly in a worktree that has no `radar/`". The effect,
once `selftest.py` was no longer executable, was that **the gate skipped itself
and exited 0** — so the commit went through with no tests run and no message
saying so. The suite had in fact been run by hand and passed, which is the only
reason this was harmless; as a mechanism it is a gate that disappears exactly
when something has gone wrong with the tree.

Two fixes, from both sides:

1. **The guard distinguishes absent from broken.** `-e` and exit 0 is a
   legitimate skip; present-but-not-executable prints what happened and exits
   1. *A guard whose failure mode is silence is not a guard.*
2. **`selftest` grew a tier-1 check** — *"entry points keep their executable
   bit"* — over the 22 files that are invoked by path rather than through
   `python3`, the hook among them. Verified from the failing side: `chmod -x
   logq.py` turns it red.

The edit helper now reads the mode before writing and `chmod`s the temp file to
match before the replace. The same class of bug as *"never rewrite a shell
script while cron is running it"* above: an atomic replace is atomic about
**content** and says nothing about metadata.

## the same log for the other pass-1 gate, and why its detector is narrow

The title log above left the geography gate in the same blind spot it had: 2,724
of 2,957 real location strings are dropped, and nothing recorded which.

The gate's **precision** is measurable and is perfect. Of 2,957 strings pulled
from six live boards, 230 were classified `CA` and every one is genuinely
Canada-eligible — `Remote Canada` ×81, `Remote, Canada; Remote, United States`
×39, `Toronto, Canada` ×17. No false positives. That last form is worth
pausing on: it appears 39 times, and it only classifies `CA` because the first
rung of the ladder lets an explicit Canada win *before* the foreign veto. Union
the locations and the rung fires; keep the first arrival and 39 postings become
a coin flip.

**Recall** is what cannot be measured without a log, and the first attempt at a
detector proved why it needs care. Flagging any Canada-ish word caught 115 of
2,724 drops at roughly 2% precision:

```
 55  London, United Kingdom          4  London, Dublin
 31  London                          3  London OR Dublin
  5  Dublin, London                  1  SEA, SF, NY, Toronto      <- real
```

`CA_CITIES_AMBIGUOUS` already names the problem: London, Windsor, Hamilton,
Victoria, Burlington, Richmond and the rest exist in several countries and are
exactly the words that cannot carry this alone. So `near_miss_location()` reads
**only the unambiguous markers** — the safe-city list, the real region names,
and a bare province code after a comma or bracket. On the same 2,724 drops that
flags **2**, and both are real:

```
SEA, SF, NY, Toronto
Toronto, NY, SEA, SF
```

Both are dropped because `", NY"` trips the foreign veto, so rung 2 cannot fire
even though it found Toronto, and `canadian_option` — the rescue built for
precisely this shape — splits on `/`, `;` and `|` but **not comma**, so it sees
one segment and gives up. The fix is one separator, and it is monotonic in the
safe direction: `canadian_option` is reached only after rungs 1–3 fail, so it
can turn a drop into a keep and never the reverse. Not applied yet; the log is
what will say how often it matters on Canadian boards rather than American ones.

Collection mirrors the title log and is gated the opposite way: a row must have
**passed** the title, level and age tests and failed only on geography.
Without the title test it would fill with Fraud Operations Analysts in Toronto,
which says nothing about the location rules. The hint runs before
`title_match()` because it is three regexes against ~56,000 strings that
rejects nearly all of them.

It is a second table rather than a `kind` column on the first, deliberately: a
column would mean an `ALTER` on a live file five processes share, and a schema
that differs between a migrated database and a freshly created one. The
payloads also differ — a location near-miss records the bucket it was given,
and points at the location regexes rather than at `titles.json`.

### networking was ruled out, and the reason is in the code

The first sweep's log surfaced 31 networking titles at exactly the employers
this search targets: Moneris, BMO, TMX Group, Scotiabank, Rogers, Hydro One,
RBC, Ubisoft, Accenture, Alstom, Government of Alberta. Three candidate rules
were measured against them — `network engineer` admits 6, adding
admin/analyst/specialist admits 10, allowing one intervening word admits 16 —
and the answer was **no to all three**. Routing, switching and firewalls are a
different specialism from containers and CI/CD, not a widening of this one, and
the broader two options also add the `Analyst` and `Administrator` titles that
are excluded by standing request.

None of these were ever tracked: every one is tier 0 and always has been. What
changed is the log, where 31 of 146 rows was 21% of a list whose only value is
being short enough to read. `NEAR_NET` now excludes them **by subject** —
dropped when networking is what the job is, kept when a strong devops token
earns a place anyway — and `cloud` and `platform` are deliberately not strong
enough, the same finding that shaped `NEAR_SWE`. 26 rows went, 146 to 120.

The exclusion is written down with its measurements for one reason: a Moneris
"Network Engineer" in Toronto looks exactly like a missing rule, and the
evidence will keep arriving every sweep. Without the note the rule gets
proposed again in three months. A test asserts the excluded titles are still
tier 0, so if a rule is ever added that tracks one of them, the suite says so
rather than the log quietly hiding it.

## pass 2 was fetching descriptions to compute scores the sweep threw away

Found while analysing whether the tool needed a description cache. It did not.
It needed to stop asking for descriptions it had no use for.

One line decides what a sweep actually reports:

```python
show = sorted(hits if a.all else fresh, ...)
```

`fresh` is only what the atomic claim actually INSERTED into `seen`. So in the
normal path, a posting already in `seen` from an earlier run had its
description fetched over the network, its score computed, and the score
discarded — it reached the footer's `matched` count and stopped there.

The scale, measured the day the `hydrated` counter was added:

```
fast lane   91 runs · ~18,900 descriptions fetched · 7 new postings shown
            about 2,700 detail requests per new job found
```

The fix is not a cache. Nothing is stored and nothing is reused, so nothing can
go stale: the sweep declines to ask a question whose answer it would bin.
`claimed_urls()` reads `seen` on its own short-lived read-only connection, so
main()'s write connection stays where it has always been, after pass 2. It
**fails to the empty set** — a missing file, a missing table, any SQLite error
— because an empty set skips nothing and the sweep then behaves exactly as it
did before this existed. A failed read costs requests, never correctness.

`--all` is excluded: it reports every match rather than the new ones, so it
needs every score. That is the weekly `fast.json` rebuild, and the one lane
this cannot help.

### measured on both lanes

```
             hydrated/run      requests/day        wall clock
fast         208 -> 4          32,448 -> 624       154s -> 121s
daily        237 -> 4           6,162 -> 104       362s -> 246s
```

98% of pass-2 traffic gone, and about **136 minutes a day** of request time.
`shortlist` is unchanged on both lanes (279 and 235), which is the check that
pass 1 was not touched.

### two estimates that were wrong, and why

Worth recording, because both were stated confidently before being measured.

**The reduction was predicted at 78%; it is 98%.** The reasoning was that the
~52 shortlist entries per run that score below `--min-score` never enter `seen`
and so would still be hydrated forever — the one gap a cache would uniquely
cover. In practice `seen` is cumulative over 550 postings and many weeks, so
almost all of those had scored ≥ 8 at some earlier point and are in the table
permanently. `recurring` came back at 231 of a 235-row shortlist.

**Pass 2 was estimated at 3–6% of wall clock; it is 22–32%.** That estimate came
from fitting `time = a·(pass-1 tasks) + b·(hydrates)` to the two lanes:

```
151 = 520a + 207b
354 = 1259a + 237b     ->   a ~ 0.27 s/task,  b ~ 0.044 s/hydrate
```

Two equations and two unknowns is zero degrees of freedom, so there was nothing
to validate against — but the real defect is that the two lanes' hydrate counts
were **207 and 237**, nearly identical. The system is ill-conditioned in `b`:
those two equations are almost parallel in that direction, so `b` was
essentially undetermined and the fit put the whole difference into `a`. The
measured cost is roughly 0.15 s/hydrate on the fast lane and 0.46 s on the
daily one — not even a single constant, because the daily lane's shortlist
reaches slower platforms that `fast.json`'s 100 boards exclude.

The lesson is narrow and reusable: a two-point fit whose points barely differ
in one variable cannot measure that variable. Run the experiment instead.

### what it cost: `matched` changed meaning

`matched` is `len(hits)`, and with the skip on, `hits` holds only postings not
previously claimed — so it reads near zero every run where it used to sit
stably at 180–222. That stability was a real health signal: a sudden fall meant
boards had gone quiet.

The signal moves to `recurring`, and both are reported rather than one
replacing the other, because they answer different questions — a fall in
`recurring` means boards went quiet, a fall in `matched` only means a slow day.
`matched` also keeps its exact position in the footer, because cronwrap.sh's
metrics regex is `_(\d+) shown · (\d+) matched · (\d+) scanned · (\d+) boards`
and `fast.sh` greps `^_.*scanned` to decide what reaches the log at all.

Expect the cliff in `events.jsonl` at 2026-10-29T18:51Z: `matched` 222 -> 0 and
`recurring` appearing at 270. Nothing failed.

## nothing was watching the signal that replaced `matched`

The section above moved the "are the boards still producing" signal off
`matched`. It did not ask the next question: who was watching the old signal?

Nobody. `matched` occurs in exactly two places outside the sweep — cronwrap.sh
extracts it into `events.jsonl` and logq.py prints it in a table. No alert, no
threshold, no watchdog arm. So the change broke nothing, and that is the
finding: the metric everybody read as the health signal was never wired to
anything that could wake you up.

That leaves a real gap, because the three existing alarms each answer a
different question and none of them answers this one:

| alarm | fires when | blind to |
|---|---|---|
| cronwrap.sh | a lane exits non-zero | a lane that exits 0 and finds nothing |
| board_health.py | one board returns zero twice | a gate rejecting everything from every board |
| watchdog.sh 1–3 | cron is dead, the crontab was overwritten, no recent sweep | a sweep that runs on time and returns nothing |

The uncovered failure is the quiet one: every lane exits 0, every board still
answers, and the candidate count falls off a cliff. Three plausible causes —
a rules file edited into uselessness, an adapter returning empty lists without
raising, a platform changing its JSON shape — and all three look healthy in
every log.

`floorcheck.py` closes it, and `watchdog.sh` grew a fourth arm that calls it.

**The metric is `shortlist`, not `recurring`.** `shortlist` counts what survived
every pass-1 gate, so it is the most primitive thing that still means
"candidates exist", and it is immune to anything pass 2 does — which matters
precisely because the previous section changed pass 2 underneath it. `recurring`
is `shortlist` minus whatever is new, so it tracks it but can dip on a busy day;
`hydrated` now sits at 4 and `matched` at 0 by design. Both remain selectable
with `--metric` for reading by hand; only `shortlist` is wired to the alert.

**The rule is "every recent run below the floor", never "any".** The tempting
rule is to alert when the latest run is low, and a single timeout against one
slow platform does that most weeks. Three consecutive runs is 15 minutes on the
fast lane, which is also the watchdog's own cadence. The floor is 40% of the
median of that lane's earlier runs in a 14-day window.

Three deliberate silences, each of which is a way to get this wrong rather than
a shortcut:

- **A missing metric is not a zero.** On the day this was written 410 of the
  468 records in `events.jsonl` had no `shortlist` field, because the counter
  was added that afternoon. Reading absent as 0 would drag the median under the
  floor and then report the collapse it had just invented.
- **A failed run is not a low reading.** Its footer is absent or truncated and
  cronwrap has already alerted on it; counting it here turns one failure into a
  second, differently worded alert.
- **A baseline too thin or too small to divide is not judged.** Under ten
  comparable runs, or a median under 20, and it says so and stays quiet. A lane
  that is not running at all is the watchdog's sweep-recency check and
  `logq.py --gaps`, not this.

The baseline excludes the recent window so a collapse cannot pull down the
median it is measured against — but it does age out, so a collapse lasting
past 14 days becomes the new normal and this goes quiet. That is why it is an
alert and not the thing anyone reads; `morning_check.sh` prints the levels as
section 6 either way.

Exit codes are kept apart: 1 means the sweep collapsed, 2 means the checker
itself is broken. Folding them together would let a bug in `floorcheck.py`
impersonate the outage it exists to find, which is the same failure shape as
the pre-commit hook that skipped itself and reported success.

One structural change came with it. `floorcheck.py` needs the event log, and
`logq.py` already walks it including every rotated generation — a walk that is
load-bearing, since a duplicate would go stale at the first logrotate. So
`logq.py` grew an `__all__` and selftest's boundary check grew a fourth watched
module, which turns the new dependency into a checked contract instead of a
reach-in. Proved by making a scratch file read `logq._sources` and
`logq.not_a_real_name`: both flagged, "is private" and "does not exist".

Current state, measured: fast `[237, 236, 234]` against a median of 235, floor
94. The daily lane holds 8 instrumented runs of the 13 the rule needs, so it
reports `not judging` and starts judging after tomorrow's runs — visible proof
that the thin-history silence works rather than an assertion that it does.

## a lane that edits its own config has to say so somewhere

The 19:52 inbox lane resolves employers named in the mail digest to their own
ATS boards and appends them to `targets.json` itself, with no human in the
loop. That is the right behaviour and it works: `greenhouse/contactmonkey`
arrived that way on 2026-10-29, carried a Site Reliability Engineer posting in
Toronto, and every sweep polled it the same evening, because the sweeps read
`targets.json` from disk rather than from git.

The flaw was the notification channel. The only place the addition announced
itself was a modified file in `git status` — so the board sat uncommitted for
days, looking like an unexplained change on `main`, and the question it
prompted was "what changed?" rather than "a new board arrived". Using version
control as the alerting mechanism for a cron job has that failure built in:
`git status` stops meaning *work you did* and starts meaning *a lane ran*.

Three options were on the table. Keep committing by hand — which is what had
already failed. Make the lane report instead of write, which is safest but
gives up the automatic coverage growth and leaves a live board unswept until
someone acts. Or keep the write and give it a journal.

The journal won, because the write is not the problem. `discover.add_boards`
now appends one line per board to `boards_added.log`, and `morning_check.sh`
reads it as section 7:

```
---- 7. boards the mail lane added itself ----
  1 added in the last 1d:
    2026-10-29T19:52:03Z greenhouse/contactmonkey added by inbox.py
```

Four details are load-bearing:

- **It goes in `add_boards`, not in `inbox.py`.** That function is the single
  choke point every write passes through — `--add-employer-boards`,
  `--add-boards`, `discover.py --add`, and whatever calls it next. Journaling
  at the caller would have covered one of them.
- **It runs after `os.replace`, never before.** The journal records what
  landed, not what was attempted.
- **It cannot cost us a board.** `targets.json` has already been replaced by
  the time the journal is written, so an `OSError` here is cosmetic. It is
  caught, reported loudly on stderr, and the board is still returned as added.
  A journal that could lose a board would be worse than no journal.
- **It is gitignored, and selftest enforces that.** Committing the journal
  would recreate the original problem one level up: every night the lane found
  a board, the tree would be dirty again. The new tier-1 check `files the
  lanes write themselves stay out of git` covers it alongside `digest.md`,
  `events.jsonl` and the lane logs — and deliberately excludes `fast.json`,
  which is generated *and* committed because the fast lane's board list has to
  travel with the code.

Section 7 also flags an uncommitted `targets.json` directly, so the thing that
used to be discovered by accident is now stated. It never sets the failure
flag: a board being added is the lane working, not a fault.

## "infrastructure" belongs to two professions, and the gate only knew one

On 2026-10-29 a **Water/Wastewater Infrastructure Specialist** at the
Government of Alberta pushed a notification. The arithmetic was exactly right
and the outcome was exactly wrong:

```
rule   \b(cloud|infrastructure|infra)\s+(engineer|developer|specialist|...)   tier 4
       tier 4 x 3                    = 12
       level_of -> mid               = +2
       JD contained "escalation"     = +2
                                      ---
                                       16     notify threshold is 15
```

One point over, on a municipal civil-engineering job. The rule is not wrong:
`infrastructure` is core DevOps vocabulary *and* core civil-engineering
vocabulary, and no amount of tightening the pattern separates them, because
the two professions genuinely use the same word for the same concept at
different layers of the physical world.

What distinguishes them is not the shape of the title but its **subject** —
water, roads, HVAC, buildings. So `rules/titles.json` grew a `veto` section:
one `subject` pattern naming what the job is about, and one `rescue` pattern
for titles carrying a real IT token, so `Cloud Infrastructure Specialist` and
`IT Infrastructure Specialist` at the same employer still match.

**This breaks a property the rules had, which is why it is one pattern and not
a second rule system.** `title_match` returns the max tier among matching
rules, so until now a rule added to `titles.json` could only ever *raise* a
posting's tier — that is what made the list safe to extend without re-testing
everything. A veto can take a tier to zero, so it can hide a job. Three things
follow from that, and all three are deliberate:

- **It was measured before it shipped,** against 531 distinct real titles from
  `seen` and both `nearmiss` tables, of which 395 were admitted by the gate.
  After: 390. Exactly the five predicted, and the golden master still passes
  at 259 rows unchanged — which is the proof that no baseline posting lost its
  tier.
- **The rescue list omits the words that nearly broke it.** An earlier draft
  included bare `systems`, and all four of the building/electrical titles
  below survived it: a facilities title uses that word as often as an IT one.
  `technology`, `network` and `infrastructure` itself are out for the same
  reason — the last would rescue the posting that prompted the whole thing.
- **`pipeline` is not a veto word, and that is the most expensive mistake
  available here.** Civil engineering says "pipeline" constantly and so does
  CI/CD. Vetoing it would silently drop every deployment and data-pipeline
  title in the search. `platform` and `automation` are likewise absent from
  the subject list. There is a test asserting all of this, because the comment
  alone would not survive the next person widening the pattern.

The five, all previously admitted:

| tier | title | employer |
|---|---|---|
| 4 | Water/Wastewater Infrastructure Specialist | Government of Alberta |
| 3 | Building Automation System Analyst | University of Toronto |
| 3 | Building Automation Systems Engineer | University of Toronto |
| 3 | ELECTRICAL SYSTEMS ENGINEER | City of Toronto |
| 3 | Satellite Electrical Systems Engineer | Scalian |

The last four were not complained about; they surfaced from the measurement,
and the "Building Automation" pair is HVAC controls rather than anything in
this search.

Two smaller consequences. `near_miss()` excludes vetoed subjects too, or the
diagnostic log would fill with precisely the titles the veto removes —
`infrastructure` is in `NEAR_TECH` and `specialist` is a head noun, so every
one would qualify. And the loader refuses an empty `subject` or `rescue`
rather than defaulting: an empty subject compiles to `re.compile("")`, matches
every title, and the sweep would go blind while exiting 0 — the same silent
failure a truncated `titles.json` produces. An empty rescue disables the veto
while looking like it works. selftest's bad-data check went from 7 cases to 11
to cover both, plus a broken regex and a missing section.

One thing the measurement turned up in passing, unrelated to the veto:
**`Kubernetes Administrator` is tier 0** and was before any of this, because
no rule pairs `kubernetes` with `administrator`. A test expectation of mine
briefly blamed the veto for it. It is a rules gap, not a regression, and it is
the kind of thing the near-miss log exists to surface.

### a rescue list belongs to its subject, not to the gate

The civil-engineering veto shipped on 2026-10-29 as one `subject` pattern with
one `rescue` pattern, and the note in `titles.json` said so approvingly:
"deliberately one pattern with one escape hatch rather than a second rule
system." Two days later that shape was the bug.

The 2026-10-31 sweep tracked five rows that are the category Harman has ruled
out in as many words — *"I don't want IT support or analys jobs in my
tracker"*:

```
583  24  Fivetran     IT Operations Analyst II
581  17  Braze        Customer Success Platform Administrator
584  17  Purolator    IT Operations & CMDB Analyst
563  16  TD Bank      IT Operations Analyst II
582  15  1Password    Finance Systems Analyst - Integrations and Automation
```

The obvious move was to add `customer success`, `finance` and `analyst` to the
existing subject list. It does not work, and the reason is the interesting
part. The civil group's rescue carries `it`, `platform`, `software`, `database`
and `cyber`, because those are exactly the tokens that prove a job titled
"Water Infrastructure Specialist" is really an IT job. Run the same list
against the five titles above and **it rescues four of them**: `it` saves both
IT Operations Analysts, `platform` saves the Braze role.

So a rescue list is not a property of the veto. It is a property of the
subject it guards. A token that distinguishes IT-at-a-water-utility from
civil-engineering-at-a-water-utility says nothing at all about
IT-in-a-finance-department, where `it` and `platform` are the ambient
vocabulary rather than the signal. `veto` therefore became a list of named
groups, each carrying its own `subject` and its own `rescue`:

```
civil-infrastructure   water, roads, HVAC, buildings    rescue: wide   (it, platform, software…)
business-function      finance, HR, SAP, customer success  rescue: tight  (devops, k8s, cloud… + engineer)
support-analyst        analyst                           rescue: tight
```

`TestVetoGroups.test_the_civil_rescue_would_have_saved_these` asserts the
collision directly, so if the civil rescue is ever narrowed the test fails and
says the two groups can be collapsed back into one. That is the only honest way
to record "these are separate for a reason."

#### why `analyst` could not be a rule tightening

The first plan was to narrow the admitting rules instead of vetoing, because
the veto is the one thing in the system that can *lower* a tier and every
addition to it costs the max-tier safety property. That plan died on a
measurement. The 69 admitted analyst titles arrive through **six different
rules**:

```
49x  tier 3   (linux|unix|systems?) (engineer|administrator|admin|analyst)
 7x  tier 4   (cloud|infrastructure|infra) (engineer|developer|specialist|analyst…)
 5x  tier 4   (endpoint|mdm|intune|workspace one|unified endpoint|modern workplace…)
 5x  tier 2   it (engineer|operations|infrastructure)
 2x  tier 2   (noc|network operations)
 1x  tier 4   (reliability|observability) engineer
```

Six hand-tightened patterns, each needing its own negative lookahead for a word
that can appear anywhere in the title, is the version of this fix that rots at
the seventh rule. `analyst` is a disqualifier *independent of whatever admitted
the posting*, and a subject group is the only mechanism in the file that can say
that. The architectural preference lost to the measurement, which is the right
way round.

#### a length floor was the wrong guard

The original loader refused any veto pattern under 40 characters, reasoning
that an empty pattern compiles to `re.compile("")`, matches every title, and
takes the whole sweep blind while still exiting 0. The floor caught that. It
also rejects `\banalyst\b`, which is a legitimate 11-character subject — and a
40-character floor admits most truncations anyway.

The replacement is behavioural. Every group is proved against canaries:

```python
VETO_CANARIES = ("DevOps Engineer", "Site Reliability Engineer",
                 "Cloud Engineer", "Kubernetes Engineer",
                 "Platform Engineer", "Linux Administrator")
VETO_NON_IT = "Water Treatment Operator"
```

A subject that matches any canary is refused, *because that is the search*. A
rescue that matches `VETO_NON_IT` is refused, because it would rescue anything.
Both emptied patterns still fail — `""` matches the canaries and it matches the
non-IT control — so the old cases keep passing while the real failure a floor
could never catch is now covered: a subject that is not empty but plausible.
`selftest.py` sabotages a group with `subject = r"\bengineer\b"` and requires
the loader to refuse it. Bad-data cases went 11 → 16.

#### the test suite defended a decision I had forgotten

`business-function` listed `customer success` as a subject word, which is
correct for "Customer Success Platform Administrator" and wrong for one other
title in the corpus. `TestVendorSalesEngineer` failed immediately:

```
FAIL: test_the_support_path_this_family_exists_for_is_untouched
      [Customer Success Engineer]
AssertionError: (0, None) != (4, 'vendor')
```

"Customer Success Engineer" at a registered vendor is a **deliberately kept
tier-4 title** — the support path the whole vendor family exists for, and the
one closest to six years of support work. The veto ran before the vendor check
and killed it everywhere.

The fix was `engineer` in that group's rescue, not deleting the subject word:
the group targets business-function *administration* — analysts,
administrators, consultants — not engineering inside a business domain. It
costs nothing measured, because all ten titles the group drops are Analyst,
Administrator or Consultant roles. Worth recording that the test, written for
an unrelated change two days earlier, is what caught it.

#### two measurement mistakes, for the record

**`clinical` and `pharmaceutical` named an industry, not a function.** Both
were in the first draft of the business group. `clinical` vetoed "IT
Infrastructure Services 4 — Clinical Critical Messaging", a real
infrastructure role, and everything the pair caught legitimately was already
caught by `support-analyst`. A DevOps job at a hospital is still a DevOps job.
Removing them moved the drop count from 73 back to the predicted 72. The
discrepancy between prediction and result is what surfaced it — which is the
argument for predicting a number before shipping rather than reporting one
after.

**A standalone drift check reported 53 changed golden rows where the test
reported 20.** The 33 extra were all `family: vendor`, and the cause was my
script, not the code: `VENDORS` is empty at import and `test_pure.py:45` fills
it from `targets.json`. Reproducing the same 33 on `main` proved it predated
the change. A verification script that does not reproduce the harness is not a
verification.

#### the suppression is counted

`vetoed()` returns the group *name* rather than a bool, and the sweep
accumulates per group:

A veto that cannot be counted is a veto that gets blamed for every missing
posting, and there is no answer to that but a number. Zero groups print
nothing, so a quiet sweep stays quiet. The counting lives in the sweep loop
rather than inside `title_match`, which is pure and is called from `inbox.py`
and `discover.py` as well.

The first version of that counter was wrong, and the way it was wrong is worth
keeping. It counted every vetoed title, and a 269-board run reported:

```
468 vetoed: business-function · 123 vetoed: civil-infrastructure · 207 vetoed: support-analyst
```

798 suppressions on a sweep that withheld a handful. Almost all of those
titles — "Sales Analyst", "Payroll Analyst", every water-treatment job on
every municipal board — are tier 0 on the **rules** too, so the veto removed
nothing by rejecting them. A number like that reads as the veto eating the
search, and the next person to see it would narrow a group for no reason.

So `title_match` grew a `veto=False` seam, and the counter asks what the rules
alone would have said before it counts:

```python
if v and title_match(j["title"], j["company"], veto=False)[0]:
    veto_hits[v] = veto_hits.get(v, 0) + 1
```

Now the line reports postings a rule **would** have admitted — the ones the
veto actually took. The same 269-board run, same corpus:

```
_… · 6255 scanned · 98 shortlisted · 9 vetoed: business-function · 1 vetoed: civil-infrastructure · 14 vetoed: support-analyst_
```

798 became **24**. `veto=True` stays the default so `inbox.py`, `discover.py`
and the sweep itself are untouched, and a test asserts that; nothing but the
counter should ever pass `veto=False`.

`inbox.py` got the same counter and for a sharper reason. The mail lane drops
tier 0 at `inbox.py:1149` with a bare `continue`, which was fine while tier 0
meant "no rule matched" and is not fine now that it can also mean "a group
decided against it". The digest header carries the count:

```
_7 roles from 4 new messages · 3 not already found by the ATS poller · 2 new to you · 2 vetoed: support-analyst_
```

The standing rule is that nothing from the email alerts disappears quietly.
A relevance decision is still allowed to remove a posting — that is what was
asked for — but it has to say it did.

Vetoed titles stay *out* of the near-miss log, same as the networking
exclusion: tier 0 by decision is not a miss, and 72 of them would drown the
table the log exists to make readable. The footer count is the visibility
instead.

Measured: **381 → 309 admitted** of 544 distinct real titles, 72 dropped,
exactly as predicted. Golden master: 20 of 259 rows changed, every one an
analyst or business-function title, nothing else moved. Four borderline titles
went with them by explicit choice — `Sr. Analyst, Application Reliability
Engineering`, `Sr IT Operations Analyst - Cisco UCS & VMware`, `Senior Endpoint
Security Operations Analyst`, `Application & Infrastructure Analyst` — which is
why that group's rescue omits `vmware`, `endpoint`, `reliability` and bare
`infrastructure` on purpose. Widen the rescue if that judgement changes; do not
touch the subject.

### a relative guard cannot see a ratchet

On 2026-11-02 the Sunday refresh rebuilt `fast.json` at **71 boards, down from
100**, and every check in the system stayed green. The shrink guard was:

```python
if prev and kept < prev * 0.6:      # refuse a drop of more than 40%
```

71/100 is a 29% drop, so it passed — correctly, by its own terms. The problem
is what it compares against: the **previous file**. `100 → 71 → 50 → 35 → 25`
is four consecutive Sundays, each one inside tolerance, ending with a 5-minute
lane that polls almost nothing. The guard has no memory, so it cannot see the
trend it exists to prevent. A floor can:

```python
if a.min and kept < a.min:          # 60, full stop, no history needed
```

Both guards are kept, because they fail differently: the relative one catches a
sudden collapse at any size, the absolute one catches the slow bleed.

#### the real bug was the selection, not the guard

The 29% drop was not noise. `make_fast` built the lane from one question —
*which boards appeared in this sweep's digest?* — and the veto groups that
shipped two days earlier withheld 55 postings from that sweep, so 33 boards
stopped looking like producers. Eight demonstrably for that reason (abcellera's
*Clinical Systems Analyst*, City of Edmonton's *Application & Infrastructure
Analyst*, OpenText's *SAP Systems Analyst*, Dexterra, SGS, City of Toronto,
Aritzia, American Iron and Metal).

But even without the veto the criterion was wrong, because **one sweep is one
sample**. A board that posts a relevant req most weeks and happened to post
nothing that Sunday was evicted for the following week. The lane is now a
*fixed size*, ranked over a window:

```
1. days in the last 30 on which the board produced a posting that passed the gate
2. how many postings that was
3. has it EVER produced something the gate still wants
4. did it produce in the sweep that triggered this rebuild      (the old whole criterion)
5. peak req volume
```

Days before postings, deliberately: a board that dumped five reqs on one
Tuesday is not worth 156 polls a day, and one posting on three separate days
is. Sorting on raw count ranks them the wrong way round.

Keys 4 and 5 being last is the point. The digest went from being the selection
to being a tiebreak, which **designs out** the failure the 40% guard was bolted
on to catch: a truncated or incremental digest can no longer shrink the lane,
because it is not what the lane is built from. The selftest check that asserted
"a thin digest makes make_fast refuse" had to be rewritten — and note it would
now have *overwritten the live fast.json* with a passing run, so every case in
it writes to `--out` in a temp directory.

#### `seen` records what passed the gate ON THE DAY

The first build of the new ranking promoted abcellera, Dexterra, SGS, City of
Toronto, Aritzia and the Government of Alberta straight back into the fast
lane — the exact boards the veto had just demoted. Their rows are still in
`seen`, written before those groups existed, and the ranking was counting them.

A board earns a slot on what it produces that is wanted **today**, so every
historical row is re-judged through the live gate before it counts:

```python
hist = history(conn, a.window, keep=lambda t, c: bool(jr.title_match(t, c)[0]))
```

That is the difference between a cache of past decisions and a measurement.
If `job_radar` cannot be imported the ranking still runs, but it says so on
stderr rather than quietly ranking on stale verdicts.

#### filling the tail on volume alone hands slots to the wrong firms

A fixed-size lane always has a tail of boards with no recent production, and
ranking that tail on `board_health.best_count` gave slots to **AECOM, Artelia,
Continental and Collabera** — large civil-engineering and staffing firms that
post constantly and whose postings this tool now vetoes by design. Hence key 3,
"has ever produced something the gate still wants", sitting above volume. It is
a weak signal and it beats *is big*.

The effect, measured:

```
                              recent   proven   volume-only
raw history, no gate            100       -          0      ← re-promoted the vetoed boards
gate-filtered, volume filler     88       -         12      ← AECOM, Artelia, Continental
gate-filtered, proven filler     88      12          0      ← shipped
```

All 100 slots now hold a board with real evidence behind it, and `seen` only
reaches back to 2026-09-18, so key 3 is thin today and gets stronger every week.

One board left the lane against the previous 71: `successfactors/Celestica`.
Thirty rejoined, including the eight the veto had evicted *on merit* — they are
back because they produce other things that still pass, not because the history
was taken at face value.

## A missing description is not a low score (2026-12-17)

BMO's "AI & Agentic Platform DevOps Engineer" was found on 2026-12-11 and
never reached the phone or the tracker. Its description request failed,
`hydrate()` had `except Exception: pass`, and the posting was scored on its
title: 14 against a threshold of 15. It was then claimed in `seen`, which made
the miss permanent. With the description it scores 82. Since 2026-12-07 it had
happened to 12 of 16 new Workday postings.

A posting whose description fails now goes to `pending_jd` instead of `seen`:

- **Over the threshold on its title alone:** filed at once, labelled.
- **Under it:** held, and retried at every poll its platform is due. The full
  sweep retries it even when that board read did not list it, because a
  challenged tenant answers only some search terms. `_cadence` and `_paused`
  still apply, so this is not a way round either.
- **After 24h and at least 4 tries:** filed anyway, past the threshold and
  labelled "score is title only". The try count is there for an outage, when
  the clock runs and nothing is retried.
- **Withdrawn while waiting** (404, 410, or Workday's 403 with S22): let go,
  and named in the digest.

The hold and the claim are written in one transaction, so a posting is always
in one table or the other. `pending.py` lists what is waiting, the morning
check prints it, and anything held over 72h fails the selftest.

## Rippling and Oracle were scored on titles (2026-12-18)

The retry above only helps a posting whose description fetch *failed*. Two
platforms never made the fetch at all. Rippling and Oracle were filed with the
platforms that "deliver the description in the list call", and neither list
does: Rippling returns five keys (name, url, uuid, department, location) and
Oracle's `findReqs` returns the title, location and job family. Measured across
every board on 2026-12-17, the text beyond title and location was 1 character
on Rippling (21 boards) and 6 on Oracle (3 boards). A mid-level tier-4 title
with no description scores 14, one under the tracking threshold, so over three
months ten postings matched on those boards and none was tracked.

Both now have a `hydrate()`:

- **Rippling** — `…/board/{token}/jobs/{uuid}`. `description` is an object with
  `role` and `company`; both are read, because nesto files the whole posting
  under `company`. `createdOn` is not used as a posting date: it is when the
  record was made, and feeding it to `--max-age` would drop postings this
  platform has always shown.
- **Oracle** — `recruitingCEJobRequisitionDetails`, finder `ById`, with the
  site number. Description, responsibilities and qualifications are read;
  `CorporateDescriptionStr` (the employer's own blurb) is not.

A failed read goes through the same hold-and-retry as every other platform.

The wider fault was an unmeasured claim. `adapters.IN_LIST` now names the
platforms that claim to list descriptions, import fails if a platform has
neither a `hydrate()` nor an entry there, and selftest reads one live board
per listed platform and fails if the median text beyond the title is under
150 characters. `html` (one board, City of Calgary) is the declared exception
in `adapters.TITLE_ONLY`: its list page carries titles only and it has no
description fetch yet. *(This paragraph first named Alberta Health Services
as the `html` board. That was wrong: AHS is the Taleo board. See below.)*

## Alberta Health Services: an expired search id and a teaser (2026-12-19)

Two faults on the one Taleo board, found while adding its description fetch.

**The search id expired.** Every facet call hangs off a base search id, and
`targets.json` stored one (`146469417`) that had worked since October. On the
night of 2026-12-18 it began answering HTTP 500, and its result page 404. All
six queries failed on every sweep, and because the adapter wrapped each call
in `except: return []`, the board reported zero postings rather than an error.
Nothing flagged it; it was found by hand the next morning. The adapter now
reads the current id off the site's own `/jobs/search` page, once per run, and
`search_id` is gone from the target. A refused facet call, a bad `Status`, or
a search page with no id is raised, so the sweep footer and board health see a
broken board as broken. A query that matches nothing is still just empty.

**The list is a teaser.** The result card carries about 270 characters of the
posting. That was enough to pass the first version of the selftest measurement
(threshold 150) and not enough to score on. Taleo now has a `hydrate()` that
reads the posting page and takes the `job_description` block, which contains
the qualifications, and stops at the first block after it: the rest of the
page is 30 KB of search box, related links and footer. The selftest threshold
is now 1000 characters; the platforms that really list descriptions measure
3,800 and up.

## City of Calgary: the last board scored on titles (2026-12-19)

The generic `html` adapter reads one board, the City of Calgary careers page:
a table of titles and closing dates, 71 characters beyond the title. Postings
link to the City's PeopleSoft site, which answers "You must have cookies
enabled" to a client that will not carry its session cookie across its own
redirect, so the description had never been read.

A target now carries a `description` block: a `start` regex, an `end` regex
and a `cookies` flag. The posting is split across four `DESCRLONG` blocks, so
the text runs from the first `start` match to the first `end` after the last
one. The cookie jar lives for one request; there is no login and no stored
session, and `recruiting.calgary.ca` publishes no robots.txt.

With that, `adapters.TITLE_ONLY` is empty and `IN_LIST` is down to six
platforms, each measured by selftest. Selftest also fails on any `html` target
with no `description` block, since that is a board scored on titles.

## Board health never forgot a board (2026-12-19)

`board_health` only ever added rows. A board taken out of `targets.json` kept
its last row for good, and since boards are usually removed because they are
erroring, that row said "did not answer". The morning check listed eight dead
boards on 2026-12-19; seven had been removed on the 16th (four moved to Ashby,
three dropped), and the selftest's dark-platform fraction was counting them.

Each health run now starts by forgetting boards that are no longer configured,
and `board_health.py --prune` does only that. A paused platform's boards are
still configured and are kept. If more than 25 rows would go, or the config
lists no boards at all, nothing is removed: that is a damaged `targets.json`,
not a tidy-up, and it must not take the `best_count` history with it.

The one board that really was dead, `greenhouse/technology`, is removed. It
answered 404 on both the US and EU hosts and had one posting at its best.

## A board that answers with nothing may have moved (2026-12-19)

Twenty boards were answering 200 with zero postings. A zero is not an error,
so nothing flags it beyond the health lane's regression alert, and a same-name
probe of the other platforms finds only the easy cases. Each employer's own
careers page was read to see what it links to today. Six had moved:

| was | now |
|---|---|
| `greenhouse/upgrade` | `ashby/upgrade` |
| `greenhouse/tucows` | `greenhouse/remotetcx` (board name "Tucows Inc.") |
| `smartrecruiters/VeoliaEnvironnementSA` | `smartrecruiters/Veolia` |
| `smartrecruiters/Gameloft` | Teamtailor, `gameloft.teamtailor.com` |
| `greenhouse/kentik` | acquired by Infoblox: Oracle `efpv.fa.us6.oraclecloud.com`, site `CX_1` |
| `ashby/sanctuary` | `careers.kula.ai/sanctuary-ai` — no adapter, removed |

Eleven are simply empty: the employer's careers page still points at the board
being read. Three could not be determined (Coursera, FiscalNote, Autodesk).
The full list is in `targets.json` under `_moved_note_2026_12_19`.

Veolia has 2,465 postings and the SmartRecruiters adapter reads the first 500,
which covered 18 of its 37 Canadian postings when measured. The per-company
endpoint accepts `country=ca`; that follow-up is the next section.

## Reading a large company by country, and remote roles filed abroad (2026-12-19)

**Scope.** `targets.json` may carry `_scope`, keyed by platform and token:

    "_scope": {"smartrecruiters": {"Veolia": {"countries": ["ca"],
                                              "remote_countries": ["us"]}}}

The token stays a plain string in its platform list, because `make_fast`,
`inbox` and `board_health` treat SmartRecruiters entries as strings;
`job_radar.scoped()` joins the two in memory where the task list is built.
For a scoped company the adapter asks for `country=ca` (all 37 Canadian
postings, where the unscoped read reached 18) and then
`country=us&locationType=REMOTE` (36 postings). `board_health` still samples
the unscoped company.

**Remote roles filed abroad.** A remote posting under a US address classifies
as `US-ONLY` and was dropped in pass 1, before its description was read, so a
role open to people in Canada was invisible. The location says where the
requisition lives; who may take it is in the text. Postings from
`remote_countries` are marked `remote_abroad`, pass the location filter
provisionally, and are decided after hydrate by `CANADA_ELIGIBLE`:

- open to Canada → bucket `NA-REMOTE`, shown and scored like any other;
- not → dropped, counted in the footer as "N remote abroad, not open to
  Canada", and not claimed.

The pattern is narrow on purpose. Of Veolia's 36 US remote postings, eight
mention Canada or North America and seven mean it: "can be based anywhere in
North America", "required to be eligible to lawfully work in Canada". The rest
are a P.Eng. licence, site assignments in Canada and a service region. A bare
"Canada" therefore proves nothing; the pattern wants a statement about where
the person may live or be authorised to work.

At first this applied only to postings an adapter marked. It was then measured
across every board and widened; see the next section.

## US remote postings on every board (2026-12-19)

One read of all boards, 56,449 postings, counted what the location rule drops
unread:

| dropped on location | all titles | past title, level and age |
|---|---|---|
| remote, US address | 2,740 | 37 |
| remote, no country ("Remote") | 1,412 | 18 |
| remote, another foreign country | 1,515 | 58 (not read) |

The 37 and the 18 were read. One was open to Canada: Chainguard's Senior
Software Engineer, Developer Platform, "Location: US or Canada", which would
score 22. CircleCI's "our team works across North America" describes the team
and was rightly rejected. None of the 18 with no country qualified.

So any posting that classifies `US-ONLY` and says remote in its location now
takes the same path as an adapter-marked one: through pass 1 provisionally,
decided on its description. Postings naming no country, and remote postings in
other foreign countries, are still dropped unread.

`CANADA_ELIGIBLE` gained the labelled form `Location: … Canada`, bounded to 40
characters with no sentence break, because the first version missed the one
real match.

**Verdicts are remembered.** A posting found not open to Canada is written to
`abroad_no` and not fetched again for `ABROAD_RECHECK_DAYS` (14), after which
it is asked once more in case it was edited. It is deliberately not `seen`:
that table means the radar showed the posting, and the mail lane reports it
that way. A posting whose description would not load is not remembered, so
the next sweep asks again. The footer reports all three: "not open to Canada",
"description unread" and "already checked". Without the memory the same 36
descriptions would be fetched on every sweep, 180 times a day.

## Workday: a retry between slots, and a record of what was read (2026-12-19)

The morning check said "13 of 59 Workday boards did NOT answer". Looking into
it found two separate faults in how that was known at all.

**The line was old.** It comes from `board_health`, which makes one request
per board at 06:50 on weekdays. Read on a Saturday afternoon it was Friday
morning's answer, 33 hours old, with nothing to say so. All 13 boards had been
polled many times since.

**"Answered" was the wrong question.** A tenant behind Cloudflare's challenge
is read by 13 keyword terms when its full read is refused, and it reports an
error only when every one of them fails. So a board can go days on a fraction
of its postings and never appear in any list of failures. At 11:07 on the 19th
only 5 boards errored, and 39 of 59 had fallen back to keywords.

The sweeps kept no record of their own. Rebuilt from three days of logs, 48 of
59 boards had been refused outright at least once, and seven had gone 36 hours
or more between reads: Manulife, TD Bank, Canadian Tire, Telus Health, Alberta
Motor Association, McGill and ENMAX. The limit for a posting reaching the mail
digest is a day.

### What changed

`reads.py` and the `board_reads` table. Every sweep that polls a paced
platform writes, per board, one of three outcomes:

| outcome | meaning |
|---|---|
| full | the whole Canadian board in one empty query, or, for a board too big to page (PwC, CIBC), every keyword term answered |
| part | the full read was refused and some terms got through |
| refused | every request refused |

A refused full read that then gets all 13 terms is still *part*: the keyword
read is a strict subset of the full one (UBC, 29 jobs against 123). The adapter
now counts answered terms in `WD_TERMS` so the difference is visible.

The outcome is written in the same transaction as the claims in `seen`. "Read
in full" has to mean the postings were filed; a run that reads a board and
then rolls back must not excuse it from a retry. For the same reason `--all`,
`--no-claim` and `--seed` neither write the record nor act on it.

`retry_hours` in `_cadence`. Workday is polled at 07, 11, 15 and 19. At 09, 13
and 17 it is still skipped, except for boards whose **last attempt was not a
full read**, which get one more try. Three decisions in that:

- **Only the boards that need it.** Adding the same hours to `hours` would
  have asked all 59 again, including the 11 that have never been refused.
- **Midway between slots.** The challenge comes in waves: the two runs of a
  slot hour, 30 minutes apart, fail together (39 and 40 refused; 0 and 1).
  A retry at :37 of the same hour already exists and buys little.
- **Once per clock hour**, though the lane runs twice in it. That keeps the
  cost fixed at one attempt, which is what the refusal ceiling is sized from:
  59 boards x (8 polls + 3 retries) = 649 lines in a fully refused day, up
  from 472. `job_radar.polls_per_day` is the one place that arithmetic lives;
  selftest and the tests both call it.

A malformed `retry_hours` sends **no** retries and says so in the footer. That
is the opposite of how a malformed `hours` fails, deliberately: the slots are
the coverage and fail toward polling; a retry is extra requests and must not
go out on a typo.

The morning check now gives the health snapshot its age ("taken 33h ago, Fri
06:53 - STALE") and, under it, prints from `board_reads` how many boards were
read in full in the last 24 hours and names the ones that were not.

### What it does not do

It does not get past the challenge, and nothing here tries to. A board that
Cloudflare refuses on every request is refused three more times a day. The
gain is for the common case, where a board is refused in one wave and answers
in the next. Nights are unchanged: no lane runs between 19:37 and 07:07, so a
board refused at 19:00 still waits twelve hours.

## LinkedIn reposts: a job is not its link (2026-12-20)

The request was "our tool must check if we already have that job in our
tracker", and the mail lane already did - by link, in five places. That was
the hole. LinkedIn gives a reposted job a new number, so every one of those
checks called it new. Measured on the tracker as it stood that morning: 249 of
542 rows came from LinkedIn mail, and 41 of them repeated a company and title
already in the file.

The tracker's own guard could not catch them, and for a good reason.
`find_tracker_dupe` lets a same-source repeat through on purpose, because one
ATS board listing a title twice is two reqs (TMX opened three "DevOps Analyst"
reqs in a day). A LinkedIn repost is exactly a same-source repeat. The rule is
right for boards and wrong for a publisher that renumbers, so it was left
alone and the mail lane got its own check, in `reposts.py`.

Three decisions worth keeping:

- **Location is compared more strictly inside one publisher than between
  two.** Between publishers a vague "Canada" matches any city, because two
  channels describe one req differently. One publisher describes it the same
  way each time, so there "Canada" against "Toronto, ON" is two jobs. Replayed
  over the 41: 28 are reposts, 13 name a different place and stay separate.
- **Deleting has to remember the job, not the link.** `dismissed` held the
  URL, so a deleted job came back under its next number. `dismissed_job` holds
  employer, title, location, source and date, written by the web app at delete
  time. The 280 rows deleted that morning were backfilled from the backup
  taken before the delete.
- **The in-run merge only looks at rows that were about to be pushed.** Two
  numbers for one job in the same night are pushed once. If the merge ran over
  every row, a copy that is listed-but-not-pushed (carried for a week, say)
  could absorb a fresh copy and the job would be pushed by neither.

What it costs: an employer that really opens a second req with the same title
in the same place has it held back as a repost of the first. It is still in
the digest, flagged with the row or the deletion it matched, and both memories
let go after 60 days.

The same change stopped the nightly run downloading mail it had already
handled. It used to fetch every message whole and then look at the
Message-ID; it now asks for that one header for the whole window in a single
command and skips the bodies it has seen. Anything unclear - a failed command,
a reply it cannot parse, a message with no Message-ID - is downloaded as
before.

## Being asked to slow down, and not downloading what has not changed (2026-12-21)

A review of where the next 429 would come from. Workday aside, no host had
refused a request since Ashby in early November - but three hosts carry about
18,000 of the radar's requests a day with no pacing at all (Greenhouse
~10,000, SmartRecruiters ~4,600, Lever ~3,640), the mail lane adds boards to
them every night without anyone deciding to, and Ashby had started refusing on
exactly the day its list grew from 55 to 95.

Two things were missing.

**Nothing listened to a 429.** `req()` rightly does not resend a refused
request, but every other request to that host still went out - the rest of the
burst, and the whole burst again five minutes later. Now the first real 429
closes the HOST: `fetchcore` raises `BackingOff` before sending, for as long
as `Retry-After` asked, or 15 minutes doubling to 6 hours when the server gave
no figure. The first answer after a wait clears it. The sweep keeps the waits
in `.backoff.json` so the fast lane honours what the 30-minute lane was told.

- A Cloudflare challenge is excluded although it arrives as a 429. It is
  decided per request and waiting does not clear it, so backing off would only
  blind tenants that are read between waves.
- Boards not asked are ONE footer line per host, not an error each, and
  `board_health` leaves their counters alone - otherwise three quiet mornings
  would raise a "dead board" alert for 201 working boards.
- A plain 429 used to be filed under "Dead boards - run discover.py", which is
  an instruction to prune a live board. It has its own heading now.
- Only the command line names the shared file (`share_http_state`), never
  `main()`. The tests drive `main()` with fake adapters and fake 429s; had
  `main()` named the real file, running the test suite would have closed real
  hosts for the real lanes.

**Every poll downloaded the whole board.** Measured: Greenhouse, Lever and
SmartRecruiters each send an ETag and each answer 304 with an empty body when
it is sent back, against 293 kB for a single Lever board. `req(url,
cond=True)` keeps the body and its ETag in `.httpcache/` and returns the kept
body on 304. The request count is unchanged; what they have to send is not.

The risk in any cache is that it lies quietly, so: a copy older than six
hours is never offered, which means every board is downloaded whole at least
four times a day whatever the server claims; and a 304 for a copy that will
not parse is thrown away and the request made again plainly.

Not done, on purpose: pacing Greenhouse, Lever or SmartRecruiters in advance.
None has ever refused, and a gap invented without a measurement is a guess
that slows every sweep. If one of them does start refusing, the back-off
holds the line and the footer says so, and that is the day to measure a gap
the way Ashby's was.
