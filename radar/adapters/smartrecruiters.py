"""SmartRecruiters postings API.

Part of the adapters package: one module per ATS platform. See
adapters/__init__.py for the contract every module here implements.
"""

from fetchcore import days_ago, job, req, strip_html


# SmartRecruiters sorts every listing newest-first, so capping pages keeps the
# freshest rather than an arbitrary slice. Five pages covers the largest tenants
# we track (SGS posts 4,506 reqs; its newest 100 still span only two days).
SR_MAX_PAGES = 5


def fetch_smartrecruiters(tok):
    """SmartRecruiters publishes two APIs and only one of them is usable.

    The cross-company search (jobs.smartrecruiters.com/sr-jobs/search) silently
    ignores every location and paging parameter it is given - `location=Canada`,
    `country=ca`, `filter=country:ca` and `offset=1000` all return the identical
    first ~96 global rows - so it can only ever see a fixed window of the newest
    postings worldwide. It is good for harvesting tenant identifiers and nothing
    else; this per-company endpoint pages correctly and returns full inventory.

    Beware: an unknown tenant returns HTTP 200 with totalFound 0, which is
    byte-identical to a real tenant with no openings. A typo here cannot be
    distinguished from an empty board at fetch time - board_health.py is what
    catches it.
    """
    if isinstance(tok, dict):
        return _scoped(tok)
    return _read(tok, "")


def _read(tok, flt):
    """Every page of one company's postings, optionally filtered."""
    out, offset = [], 0
    for _ in range(SR_MAX_PAGES):
        d = req(f"https://api.smartrecruiters.com/v1/companies/{tok}"
                 f"/postings?limit=100&offset={offset}{flt}", cond=True)
        rows = d.get("content") or []
        for j in rows:
            L = j.get("location") or {}
            loc = L.get("fullLocation") or ", ".join(filter(None, [
                L.get("city"), L.get("region"), (L.get("country") or "").upper()]))
            if L.get("remote"):
                loc = f"Remote{' - ' + loc if loc else ''}"
            elif L.get("hybrid") and loc:
                loc = f"Hybrid - {loc}"
            posted = str(j.get("releasedDate") or "")[:10]
            jid = str(j.get("id", ""))
            out.append(job("smartrecruiters", tok, (j.get("name") or "").strip(),
                           loc, f"https://jobs.smartrecruiters.com/{tok}/{jid}",
                           posted, days_ago(posted),
                           " ".join(filter(None, [
                               j.get("name") or "", loc,
                               (j.get("function") or {}).get("label", ""),
                               (j.get("experienceLevel") or {}).get("label", ""),
                               (j.get("typeOfEmployment") or {}).get("label", "")])),
                           hyd=("smartrecruiters", tok, jid)))
        offset += len(rows)
        if not rows or offset >= d.get("totalFound", 0):
            break
    return out


def _scoped(t):
    """A company too large to read whole, read by country instead.

    Veolia lists 2,465 postings and SR_MAX_PAGES stops at 500, which on
    2026-12-19 covered 18 of its 37 Canadian ones. The per-company endpoint
    honours `country=` and `locationType=REMOTE` (the cross-company search
    ignores both - see above), so a scoped target asks for:

      countries          every posting located there
      remote_countries   only the REMOTE postings located there

    The second list is for roles an employer files under a US address and
    opens to people in Canada. Nothing in the list response says which those
    are, so each is marked `remote_abroad` and job_radar reads the description
    before deciding - the location alone would discard it.
    """
    name = t["name"]
    out, seen = [], set()
    for c in t.get("countries") or []:
        for j in _read(name, f"&country={c}"):
            if j["url"] not in seen:
                seen.add(j["url"])
                out.append(j)
    for c in t.get("remote_countries") or []:
        for j in _read(name, f"&country={c}&locationType=REMOTE"):
            if j["url"] not in seen:
                seen.add(j["url"])
                j["remote_abroad"] = True
                out.append(j)
    return out


def hydrate(j, kind):
    """The posting detail splits the description across three jobAd sections."""
    _, tok, jid = kind
    d = req(f"https://api.smartrecruiters.com/v1/companies/{tok}"
             f"/postings/{jid}")
    secs = (d.get("jobAd") or {}).get("sections") or {}
    j["blob"] += " " + strip_html(" ".join(
        (secs.get(k) or {}).get("text", "") for k in
        ("jobDescription", "qualifications", "additionalInformation")
    ))[:8000]
