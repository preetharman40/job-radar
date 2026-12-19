"""Rippling ATS board API.

Part of the adapters package: one module per ATS platform. See
adapters/__init__.py for the contract every module here implements.
"""

from fetchcore import job, req, strip_html

API = "https://api.rippling.com/platform/api/ats/v1/board"

# The list call returns five keys - department, name, url, uuid, workLocation -
# and no description. This adapter was written as if it did, and it was filed
# with the platforms that "deliver the description in the list", so for as
# long as Rippling has been swept every posting on it was scored on its title:
# five matched, none tracked. Measured 2026-12-17 across all 21 boards: one
# character of text beyond the title and location. The description is on the
# posting detail, so finalists are read in pass 2 like the other platforms.


def fetch_rippling(tok):
    d = req(f"{API}/{tok}/jobs")
    out = []
    for j in d if isinstance(d, list) else []:
        loc = j.get("workLocation", {}).get("label", "") or j.get("locationName", "")
        out.append(job("rippling", tok, j.get("name", ""), loc,
                       j.get("url", ""), "", None, f"{j.get('name','')} {loc}",
                       hyd=("rippling", tok, j.get("uuid")) if j.get("uuid")
                       else None))
    return out


def hydrate(j, kind):
    """The detail's `description` is an object, {"company": ..., "role": ...}.

    Both parts are read, role first. Most employers put the posting under
    `role` and a paragraph about themselves under `company`; nesto puts the
    whole posting under `company` and a dash under `role`, so reading `role`
    alone would have left those postings exactly as blank as before.

    `createdOn` is deliberately not used as the posting date. It is when the
    record was made, not when the posting went up, and feeding it to --max-age
    would start dropping postings this platform has always shown.
    """
    _, tok, uuid = kind
    d = req(f"{API}/{tok}/jobs/{uuid}")
    desc = d.get("description") if isinstance(d, dict) else None
    if isinstance(desc, dict):
        text = " ".join(strip_html(desc.get(k) or "") for k in ("role", "company"))
    else:
        text = strip_html(desc or "")
    if not text.strip(" -"):
        raise ValueError("no description in the detail response")
    j["blob"] += " " + text[:8000]
