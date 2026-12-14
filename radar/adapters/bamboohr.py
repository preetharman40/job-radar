"""BambooHR hosted careers API.

Part of the adapters package: one module per ATS platform. See
adapters/__init__.py for the contract every module here implements.
"""

from fetchcore import days_ago, job, req, strip_html


# Two public endpoints on the tenant's own host, no auth and no token beyond
# the subdomain:
#
#   GET https://{tok}.bamboohr.com/careers/list          whole board, 1 request
#   GET https://{tok}.bamboohr.com/careers/{id}/detail    date + description
#
# The subdomain is the token, and it is usually the company name with the
# punctuation removed - opalrt, bgcengineering, euna, paybyphone. An unknown
# subdomain answers 302 rather than 200, which is a cheaper negative than
# SmartRecruiters' "200 with totalFound 0".
#
# robots.txt, checked 2026-12-14 on www and on each tenant host: every tenant
# serves its OWN robots.txt at HTTP 200 reading `User-Agent: * / Disallow:`
# with an EMPTY value, which is RFC 9309's explicit "nothing is disallowed"
# rather than an omission, and www.bamboohr.com names ClaudeBot with Allow: /.
# This is the opposite of Dayforce, where the host serving the data disallows
# everything - see _dayforce_note.
#
# THE LIST CARRIES NO DATE. Every datePosted in /careers/list is null; the real
# one is on /careers/{id}/detail. So hydrate here is not enrichment, it is the
# only thing standing between the tracker and an evergreen req - OPAL-RT was
# carrying one dated 2025-07-04 when this was written, seventeen months old.
# Pass 1 therefore reports age None deliberately, which job_radar treats as
# "unknown, not too old", and main() re-applies --max-age after hydrate.


def _loc(j):
    """`location` first, `atsLocation` as the fallback.

    These two are alternatives, not a field and a dead twin. A posting filed
    against a BambooHR location has {city, state} populated and atsLocation
    all-null; one filed as free text has it the other way round and carries
    locationType 1. Measured 2026-12-14 across all four boards: 13 of 119
    postings are the second shape, and reading only `location` would hand
    every one of them an empty string.

    That matters beyond tidiness. An empty location classifies as OTHER and is
    dropped by the geo filter in pass 1, BEFORE hydrate runs - so a Canadian
    posting filed this way would never be seen at all, and nothing downstream
    would report it as suppressed. Today all 13 are UK, US and Japan roles
    that should be dropped, which is exactly why the bug would have sat here
    unnoticed until the first Canadian one.

    atsLocation carries BOTH `state` and `province` and fills whichever suits
    the country, so reading `state` alone loses the province on precisely the
    rows we care about. It also carries `country`, which `location` does not -
    "Edinburgh, United Kingdom" classifies correctly while a bare "Edinburgh"
    would not.
    """
    L = j.get("location") or {}
    parts = [L.get("city"), L.get("state")]
    if not any(parts):
        A = j.get("atsLocation") or {}
        parts = [A.get("city"), A.get("state") or A.get("province"),
                 A.get("country")]
    return ", ".join(p for p in parts if p)


def fetch_bamboohr(tok):
    d = req(f"https://{tok}.bamboohr.com/careers/list")
    out = []
    for j in d.get("result") or []:
        jid = str(j.get("id", ""))
        title = (j.get("jobOpeningName") or "").strip()
        loc = _loc(j)
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"Remote{' - ' + loc if loc else ''}"
        out.append(job("bamboohr", tok, title, loc,
                       f"https://{tok}.bamboohr.com/careers/{jid}",
                       # No date in this call, and saying so honestly is what
                       # lets main() re-filter once hydrate has one.
                       "", None,
                       " ".join(filter(None, [
                           title, loc, j.get("departmentLabel") or "",
                           j.get("employmentStatusLabel") or ""])),
                       hyd=("bamboohr", tok, jid)))
    return out


def hydrate(j, kind):
    """datePosted and the description both live only on the detail call.

    The location is deliberately NOT rewritten here even though detail adds
    location.addressCountry: pass 1 already classifies every shape on these
    boards correctly ("Montreal, Quebec" -> CA, "Nanjing, Jiangsu" -> OTHER,
    all measured), so re-deriving the geo fields would add a moving part and
    change nothing.
    """
    _, tok, jid = kind
    d = req(f"https://{tok}.bamboohr.com/careers/{jid}/detail")
    jo = (d.get("result") or {}).get("jobOpening") or {}
    j["blob"] += " " + strip_html(jo.get("description") or "")[:8000]
    posted = str(jo.get("datePosted") or "")[:10]
    if posted:
        j["posted"] = posted
        j["age"] = days_ago(posted)
