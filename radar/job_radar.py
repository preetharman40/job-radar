#!/usr/bin/env python3
"""
job_radar.py - Canada DevOps / SRE / vendor-support job radar.

Polls ATS JSON APIs directly - the same endpoints a company's own careers page
calls. A req shows up here seconds after a recruiter clicks Publish, hours to
weeks before LinkedIn, Indeed or Google have it.

Three role families, all scored against your resume:
  1. DevOps / SRE / Platform / Cloud Infrastructure
  2. Support-adjacent infra (build & release, sysadmin, observability, endpoint)
  3. Technical Support / Solutions Engineer *at DevOps tool vendors* - the
     highest-conversion target for a 6-yr-support + 1-yr-DevOps profile

Usage:
    python3 job_radar.py --seed              # first run: record state, print nothing
    python3 job_radar.py                     # only NEW postings since last run
    python3 job_radar.py --all               # everything currently matching
    python3 job_radar.py --level entry,mid   # drop Senior-titled roles
    python3 job_radar.py --family vendor     # only vendor support/solutions roles
    python3 job_radar.py --md digest.md      # write a markdown digest

No third-party dependencies. Python 3.8+.
"""

import argparse
import collections
import concurrent.futures as cf
import json
import os
import re
import fcntl
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "seen.sqlite3")
TARGETS = os.path.join(HERE, "targets.json")

# The adapters live in their own package and share fetchcore's transport, so
# HERE has to be importable - and it is not always. discover.py loads this file
# with spec_from_file_location() from a different working directory, which puts
# *its* directory on sys.path and not this one; the import below would then
# fail, discover.py would swallow the error (it is written to keep working when
# the engine does not) and silently lose classify_location, title_match and the
# shared Ashby rate limiter. One line prevents that for every loader.
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import adapters                                                   # noqa: E402
from adapters import ADAPTERS, WD_READS, WD_TERMS, WD_TRUNCATED   # noqa: E402
import fetchcore                                                   # noqa: E402
from fetchcore import BackingOff, CF_MITIGATED, days_ago           # noqa: E402
import pending                                                    # noqa: E402
import reads                                                      # noqa: E402

# What the rest of the radar may read off this module. Everything here is
# this file's own: paths, the classifier, the scorer, the tracker, the locks
# and the push. Transport lives in `fetchcore` and anything platform-specific
# in `adapters`, and callers import those directly - this module used to
# re-export both, which is how nine scripts ended up depending on privates
# like `jr._req` and `jr.SF_TILE`. selftest asserts every `jr.X` in the tree
# is named below.
__all__ = [
    # paths and config
    "DB", "TARGETS", "TRACKER", "NTFY_FILE", "RULES_DIR", "HERE", "VENDORS",
    # title / level / location / score - the pure core
    "TITLE_RULES", "TITLE_VETOES", "vetoed", "VETO_CANARIES",
    "SKILL_GROUPS", "SKILLS", "NOT_CANADA",
    "title_match", "level_of", "classify_location", "provinces_of",
    "near_miss", "near_miss_location",
    "arrangement", "canadian_option", "score", "band_of",
    "CANADA_ELIGIBLE", "scoped", "decided_abroad", "ABROAD_RECHECK_DAYS",
    # per-posting checks that need the classifier
    "offshore_marker", "office_mismatch",
    # pipeline
    "hydrate", "will_hydrate", "append_to_tracker", "main",
    # tracker duplicate guard
    "dupe_norm", "loc_compatible", "parse_tracker_rows",
    "tracker_row_active", "find_tracker_dupe", "TRACK_VAGUE_LOC",
    "DISMISSED_JOB_DDL", "pretty_company",
    # what the hosts have told us
    "BACKOFF_FILE", "HTTP_CACHE", "share_http_state", "slow_down_lines",
    "unchanged_lines", "HTTP_429", "split_errors",
    "TRACKER_HEADER", "TRACKER_FOOTER",
    # infrastructure
    "FileLock", "TRACKER_LOCK", "db", "db_write", "claimed_urls",
    "atomic_write", "PAUSE_KEY", "paused_sources", "PACE_KEY",
    "paced_sources", "retry_sources", "polls_per_day", "ACCEPT_KEY", "accepted_refusals",
    "notify", "ntfy_topic",
]

VENDORS = set()   # filled from targets.json at startup

# ------------------------------------------------------------------ titles ---
# The tuning data - title rules and skill weights - lives in rules/*.json
# rather than here. Two reasons. A weight change should not be able to put a
# syntax error in the engine; and these are the only two things in the radar
# that actually get tuned, so the measurement passes that set them become data
# transformations rather than code edits. The justification for each entry
# travels with it in a `note` field, because a rule whose reasoning has been
# lost is a rule nobody can safely change.

RULES_DIR = os.path.join(HERE, "rules")


def _load_rules(filename, key, floor):
    """Read rules/<filename>[key], and refuse anything that looks truncated.

    Loudly, because the quiet failure here is unbounded: an empty TITLE_RULES
    makes every title tier 0, and a sweep then reads 56,000 postings, matches
    none, prints "Nothing new" and exits 0. `floor` is the same shrink guard
    make_fast.py grew after fast.json was nearly rewritten with one board.
    """
    path = os.path.join(RULES_DIR, filename)
    try:
        with open(path) as f:
            items = json.load(f)[key]
    except Exception as e:
        raise RuntimeError(f"cannot read {path}: {type(e).__name__}: {e}")
    if not isinstance(items, list) or len(items) < floor:
        raise RuntimeError(f"{path}: {len(items)} {key}, expected at least "
                           f"{floor} - refusing to run on a truncated rule "
                           f"set")
    return items


def _title_rules():
    """-> [(regex, tier, family)]. Tier drives the base score, family --family.

    title_match() returns the MAX tier among matching rules, so a rule added
    here can only raise a posting's tier, never lower it. That is what makes
    the list safe to extend.
    """
    out = []
    for i, r in enumerate(_load_rules("titles.json", "rules", 20)):
        try:
            re.compile(r["re"])
            out.append((r["re"], int(r["tier"]), str(r["family"])))
        except Exception as e:
            raise RuntimeError(f"rules/titles.json rule {i} "
                               f"({r.get('re')!r}): {type(e).__name__}: {e}")
    return out


def _skill_groups():
    """-> ((canonical name, weight, surface forms), ...).

    The uniqueness check is the invariant the 2026-10-22 restructure existed
    for: one skill, one score, many spellings. Two groups claiming the same
    surface form is exactly how a JD reading "Kubernetes (K8s)" used to score
    the one skill twice, at two different weights.
    """
    out, seen = [], {}
    for i, g in enumerate(_load_rules("skills.json", "groups", 50)):
        forms = g.get("forms")
        # `forms` must be non-empty, and emptiness is the dangerous case
        # rather than the harmless one: "|".join(()) is "", re.compile("")
        # matches every string, and the group would then score on every JD
        # ever read. all() over an empty list is True, so this is checked
        # separately rather than inside the comprehension.
        if not g.get("skill") or g.get("weight") not in (1, 2, 3, 4) \
                or not isinstance(forms, list) or not forms \
                or not all(isinstance(f, str) and f for f in forms):
            raise RuntimeError(f"rules/skills.json group {i} "
                               f"({g.get('skill')!r}): needs a skill, a "
                               f"weight of 1-4, and one or more forms")
        for f in forms:
            if f in seen:
                where = (f"listed twice under {g['skill']!r}"
                         if seen[f] == g["skill"] else
                         f"claimed by both {seen[f]!r} and {g['skill']!r}")
                raise RuntimeError(f"rules/skills.json: {f!r} is {where} - a "
                                   f"surface form belongs to one skill, or a "
                                   f"JD naming it scores twice")
            seen[f] = g["skill"]
        out.append((g["skill"], int(g["weight"]), tuple(forms)))
    return tuple(out)


def _title_veto():
    """-> tuple of (name, subject_rx, rescue_rx). Subjects that are not this job.

    The one loader whose FAILURE MODE IS UNBOUNDED IN BOTH DIRECTIONS, so a bad
    group is refused rather than defaulted. An empty `subject` compiles to
    re.compile(""), which matches every string, so every title would veto and
    the sweep would match nothing while exiting 0 - the same silent blindness a
    truncated titles.json produces. An empty `rescue` matches everything too,
    which disables that group instead: harmless, but it would look like it was
    working.

    Both are caught by proving each group against canaries rather than by
    measuring pattern length. A length floor was the first version of this
    check and it was wrong: `\\banalyst\\b` is a legitimate 11-character
    subject, and a floor that admits it admits most truncations too. What
    actually matters is behavioural - a subject must not swallow the core
    roles, and a rescue must not rescue a job from another profession - and
    that is what is asserted here.
    """
    path = os.path.join(RULES_DIR, "titles.json")
    try:
        with open(path) as f:
            groups = json.load(f)["veto"]["groups"]
        if not isinstance(groups, list) or not groups:
            raise ValueError(f"veto.groups is {type(groups).__name__}, "
                             f"expected a non-empty list")
        spec = [(g["name"], g["subject"], g["rescue"]) for g in groups]
    except Exception as e:
        raise RuntimeError(f"cannot read the title veto from {path}: "
                           f"{type(e).__name__}: {e}")
    out = []
    for name, subject, rescue in spec:
        pats = {"subject": subject, "rescue": rescue}
        for which, pat in pats.items():
            if not isinstance(pat, str) or not pat:
                raise RuntimeError(
                    f"{path}: veto group {name!r} has a "
                    f"{type(pat).__name__} {which} - refusing, because an "
                    f"empty pattern matches every title")
            try:
                re.compile(pat)
            except re.error as e:
                raise RuntimeError(f"{path}: veto group {name!r} {which} "
                                   f"does not compile: {e}")
        subj = re.compile(subject, re.I)
        resc = re.compile(rescue, re.I)
        # A subject that matches any of these would blind the whole sweep, and
        # it is the exact shape an emptied or over-broad pattern takes.
        for canary in VETO_CANARIES:
            if subj.search(canary):
                raise RuntimeError(
                    f"{path}: veto group {name!r} subject matches "
                    f"{canary!r} - refusing, because that is the search")
        # And a rescue has to actually discriminate: an emptied one matches
        # this too, which is how "the veto quietly stopped firing" is caught.
        if resc.search(VETO_NON_IT):
            raise RuntimeError(
                f"{path}: veto group {name!r} rescue matches {VETO_NON_IT!r} "
                f"- refusing, because it would rescue anything")
        out.append((name, subj, resc))
    return tuple(out)


# Held apart from _title_veto so the contract is readable as data, and so a
# test can assert on the same strings the loader guards with.
VETO_CANARIES = ("DevOps Engineer", "Site Reliability Engineer",
                 "Cloud Engineer", "Kubernetes Engineer",
                 "Platform Engineer", "Linux Administrator")
VETO_NON_IT = "Water Treatment Operator"


TITLE_RULES = _title_rules()

# What a posting is ABOUT, when that makes it not an IT job however well its
# title fits a rule. The only thing in the rule set that can lower a tier; see
# `veto.note` in rules/titles.json for the measurement that set it.
TITLE_VETOES = _title_veto()


def vetoed(title):
    """-> the name of the veto group that rejects `title`, or None.

    Returns the NAME rather than a bool so a suppression can be counted and
    printed per group. A veto that cannot be counted is a veto that gets
    blamed for every missing posting, and the only way to answer that is to
    have the sweep say how many it dropped and under which heading.
    """
    t = (title or "").lower()
    for name, subject, rescue in TITLE_VETOES:
        if subject.search(t) and not rescue.search(t):
            return name
    return None

# Straight off the resume. Ranks, never filters. The groups, their weights and
# the measurement that set them are in rules/skills.json - including why
# "cloud", "automation" and "monitoring" are deliberately absent despite being
# on the resume, and why ECS, GitOps and Kafka are held below their rarity.
SKILL_GROUPS = _skill_groups()

# Anchored on both sides so a form only matches as a whole token. \b is wrong
# for forms that END in a non-word character, and several of these contain "/"
# or "-", so the boundary is spelled out as "no alphanumeric either side".
#
# The trailing `s?` is not cosmetic. Anchoring alone made the matcher STRICTER
# than the old substring test in one direction: "incident" stopped matching
# "incidents", and JDs overwhelmingly write the plural ("manage incidents",
# "resolve escalations", "harden endpoints"). Without it, fixing the false
# positives would have introduced a crop of false negatives - six of the eight
# largest score drops in the A/B were a lost plural, not a lost double-count.
_SKILL_RX = tuple(
    (canon, weight,
     re.compile("|".join(r"(?<![a-z0-9])" + re.escape(f) + r"s?(?![a-z0-9])"
                         for f in forms)))
    for canon, weight, forms in SKILL_GROUPS)

# Kept flat for hn.py, which ranks Hacker News "who is hiring" comments with
# the same vocabulary. Every surface form maps to its group's single weight,
# so the two lanes cannot disagree about what a skill is worth.
SKILLS = {f: w for _, w, fs in SKILL_GROUPS for f in fs}

# Levels --------------------------------------------------------------------
L_EXEC = re.compile(
    r"\b(staff|principal|distinguished|architect|director|head\s+of|"
    r"vp\b|vice\s+president|manager|lead\b|fellow)\b", re.I)
# "Senior Associate" is a MID rank on the banking ladder - Analyst, Associate,
# Senior Associate, then VP - not a senior engineer. L_SENIOR is tested before
# L_ENTRY, so "Sr Associate Platform Engineer" came out `senior`, and the web
# app's default view hides senior. A score-36 Scotiabank role was invisible
# while its notification had already reached the phone, which is exactly the
# "I got a push but cannot find it" report. Checked ahead of L_SENIOR.
L_SENIOR_ASSOC = re.compile(r"\b(senior|sr\.?)\s+associate\b", re.I)
L_SENIOR = re.compile(r"\b(senior|sr\.?|iii|iv)\b", re.I)
# Engineering-ladder numerals: I is entry, II is MID, III/IV are senior.
# "ii" sat in L_ENTRY until 2026-10-22, so every "Engineer II" came out
# entry-level and collected the +4 entry bonus in score() that belongs to
# genuinely junior reqs. commonsku's DevOps Engineer II scored 43 as entry
# and scores 41 as mid, which is the more honest number for a role a rung
# up the ladder. A numeral never overrides a seniority WORD: L_SENIOR runs
# first, so "Senior Software Engineer II" stays senior, and "Specialist
# II-IC ... (New or Recent Graduate)" stays entry on `graduate`. Of the 12
# "II" titles seen so far, 9 move entry -> mid and all 9 read correctly as
# mid - one of them literally says "Intermediate Infrastructure Analyst".
# Bare digits are deliberately NOT handled: "Engineer 2" already falls to
# the mid default, while a bare \b1\b would also match requisition numbers
# that some boards append to the title.
L_ENTRY = re.compile(
    r"\b(junior|jr\.?|associate|entry[\s-]?level|graduate|new\s+grad|"
    r"early\s+career|tier\s*1|t1|l1|level\s*1|\bi\b)\b", re.I)
L_INTERN = re.compile(r"\b(intern|internship|co-?op|student|placement)\b", re.I)


def level_of(title):
    t = title or ""
    if L_INTERN.search(t):
        return "intern"
    if L_EXEC.search(t):
        return "exec"
    if L_SENIOR_ASSOC.search(t):
        return "mid"
    if L_SENIOR.search(t):
        return "senior"
    if L_ENTRY.search(t):
        return "entry"
    return "mid"


# ------------------------------------------------- near-miss diagnostics ---
# Which titles did the TITLE GATE throw away that a person would have wanted
# to see?
#
# This is the one filter the tool could not report on. classify_location()
# reports `dropped_geo`, the age cap reports `dropped_age`, but a tier-0 title
# is dropped in pass 1 and leaves no trace anywhere: never hydrated, never
# scored, never printed, never logged. 56,000 postings a sweep vanish with no
# record of what they were, so "are we missing relevant jobs?" was a question
# the tool structurally could not answer. Every title gap found so far - the
# "Engineer II" level bug, "Senior Associate", the kubernetes adjacency gap -
# was found by noticing one posting by hand on LinkedIn.
#
# These three patterns do NOT filter anything. They decide only what gets
# written to the `nearmiss` table for review. Nothing here can cause a posting
# to be notified, tracked, scored or shown.
#
# Measured on 2,958 real titles from six boards: 2,884 scored tier 0, and this
# flags 19 of them (0.66%), every one a plausible infra role. The three
# exclusions below are what took it there from 146.

# A technical token. Deliberately NOT "operations", "systems" or "monitoring"
# on their own: in a real sample those words appear far more often in business
# titles (Fraud Operations Analyst, Marketing Operations Manager, People
# Operations Specialist, Business Systems Architect (Tax)) than in infra ones,
# and keying on them put 100+ payroll and GTM roles in the review list.
NEAR_TECH = re.compile(
    r"\b(kubernetes|k8s|openshift|helm|terraform|ansible|puppet|chef|"
    r"docker|container|containers|jenkins|ci/?cd|gitops|devops|devsecops|sre|"
    r"site\s+reliability|observability|prometheus|grafana|splunk|"
    r"linux|unix|rhel|ubuntu|solaris|vmware|virtuali[sz]ation|hypervisor|"
    r"aws|azure|gcp|google\s+cloud|cloud|serverless|"
    r"infrastructure|infra|platform|sysadmin|system\s+administrat|"
    r"network|networking|firewall|load\s+balanc|dns|bgp|"
    r"storage|backup|disaster\s+recovery|provisioning|orchestration|"
    r"automation|scripting|bash|powershell|"
    r"deployment|release\s+engineer|build\s+engineer|tooling|"
    r"capacity|latency|uptime|availability|scalability|"
    r"endpoint|intune|jamf|active\s+directory|datacent(?:er|re)|"
    r"data\s+cent(?:er|re)|"
    # "operations" QUALIFIED by a technical word, never on its own. Measured on
    # the same sample: this phrase adds exactly one title, the genuine miss
    # "Technical Operations Engineer", where a bare \boperations?\b would add
    # twelve - Risk Operations Analyst, Monetization Operations Analyst,
    # Community Operations Specialist and the rest of the business pile.
    r"(?:technical|service|systems?)\s+operations?)\b", re.I)

# ...attached to a job that is actually done by an engineer or an admin.
NEAR_HEAD = re.compile(
    r"\b(engineer|engineering|administrator|admin|analyst|specialist|"
    r"developer|architect|technician|consultant|operator|ops)\b", re.I)

# A business domain. These are not infra roles whatever vocabulary they borrow,
# and they are the bulk of what a technical-token match picks up by accident.
NEAR_BIZ = re.compile(
    r"\b(financ\w*|marketing|sales|legal|people|recruit\w*|payroll|"
    r"tax|audit\w*|revenue|gtm|procurement|facilities|workplace|hr|talent|"
    r"benefits|compensation|fraud|credit|aml|sanctions|underwrit\w*|claims|"
    r"billing|collections|brand|social|seo|partnership\w*|bizops|strategy|"
    r"content|communications|comms|office|logistics|supply|merchandis\w*|"
    r"investor|accounting|treasury|fp&a)\b", re.I)

# Product engineering. "Senior Software Engineer, Backend (Card Loan Platform)"
# is a backend SWE role where `platform` names the PRODUCT, not the work, and
# these alone were 116 of the original 146 flags - Affirm, Stripe and
# Databricks list dozens of them. They are also not the jobs this search is
# for: the target is infrastructure and support-adjacent operations work, not
# an application-engineering ladder.
NEAR_SWE = re.compile(
    r"\b(software|backend|back[\s-]?end|frontend|front[\s-]?end|"
    r"full[\s-]?stack|fullstack|mobile|ios|android|web|game|firmware|embedded|"
    r"machine\s+learning|ml|ai|data|research|qa|test)\s+engineer\b"
    r"|\bengineering\s+manager\b|\bmanager\s+[IVX0-9]*,?\s*engineering\b", re.I)


# Networking as a SPECIALISM, excluded by request on 2026-10-29: "I don't want
# network engineer jobs to get tracked". They were never tracked - every one of
# these titles is tier 0 and always has been - but the review log surfaced 31 of
# them in its first sweep (Moneris, BMO, TMX, Scotiabank, Rogers, Hydro One,
# RBC, Ubisoft, Accenture, Alstom, Gov of Alberta), which is 21% of a list whose
# only value is being short enough to read.
#
# Recorded here rather than left as a gap, because the evidence is going to keep
# arriving: a Moneris "Network Engineer" in Toronto looks exactly like a missing
# rule, and without this comment the rule gets proposed again every few months.
# Three candidates were measured against those 31 rows - network+engineer admits
# 6, adding admin/analyst/specialist admits 10, allowing one intervening word
# admits 16 - and the answer was no to all three. Routing, switching and
# firewalls are a different specialism from containers and CI/CD, not a widening
# of this one.
#
# The exclusion is by SUBJECT, not by token: a title is dropped from the log when
# networking is what the job is, and kept when a strong devops token earns it a
# place anyway. `cloud` and `platform` are deliberately NOT strong enough - the
# same measurement that built NEAR_SWE showed `platform` alone rescuing telecom
# product-dev titles like "Senior Routing Engine Developer (CX Platform)".
NEAR_NET = re.compile(
    r"\b(network|networking|routing)[\s/()-]*(?:[a-z]+[\s/()-]+)?"
    r"(engineer|engineering|administrat\w+|admin|analyst|specialist|"
    r"technician|developer|architect)\b", re.I)
NEAR_NET_OK = re.compile(
    r"\b(kubernetes|k8s|devops|sre|site\s+reliability|terraform|ansible|"
    r"docker|container|ci/?cd|gitops|observability)\b", re.I)


def near_miss(title):
    """True when a tier-0 title looks like infra work a person should review.

    Diagnostics only - see the block comment above. A title that matches here
    is still dropped from the sweep exactly as before; the only consequence is
    a row in `nearmiss` for the weekly read.
    """
    t = title or ""
    if NEAR_NET.search(t) and not NEAR_NET_OK.search(t):
        return False
    # Vetoed subjects are tier 0 BY DECISION, so they are not misses. Without
    # this the log would fill with exactly the civil-engineering titles the
    # veto was added to remove: "infrastructure" is in NEAR_TECH and
    # "specialist" is a head noun, so every one of them would qualify. Same
    # treatment as networking, and for the same reason.
    if vetoed(t):
        return False
    return bool(NEAR_TECH.search(t) and NEAR_HEAD.search(t)
                and not NEAR_BIZ.search(t) and not NEAR_SWE.search(t))


def near_miss_location(loc):
    """True when a DROPPED location names Canada unambiguously.

    The location gate's precision is measurable and is 100%: of 2,957 real
    strings, all 230 it called CA were genuinely Canada-eligible. Its RECALL is
    not measurable without this, which is the whole reason for the log.

    What makes it usable is the choice of marker. A first attempt flagged any
    Canada-ish word and caught 115 of 2,724 drops at roughly 2% precision -
    `London, United Kingdom` 55 times, bare `London` 31, Dublin variants - all
    correctly dropped. The ambiguous-city list is exactly the set of names that
    cannot carry this on their own, so this reads only the UNAMBIGUOUS markers:
    the safe-city list, the real region names, and a bare province code after a
    comma or bracket. On the same 2,724 drops that flags 2, and both are the
    real misses (`SEA, SF, NY, Toronto` and `Toronto, NY, SEA, SF` - dropped
    because `, NY` trips the foreign veto while canadian_option cannot split a
    comma-separated list).
    """
    l = loc or ""
    return bool(CA_SAFE_RE.search(l) or CA_REGION_RE.search(l)
                or CA_PROVINCE_CODE.search(l))


# --------------------------------------------------------------- locations ---

# Cities whose name alone is enough - no non-Canadian city shares them.
CA_CITIES_SAFE = [
    "toronto", "mississauga", "brampton", "markham", "vaughan", "scarborough",
    "north york", "etobicoke", "oakville", "kitchener", "guelph", "oshawa",
    "barrie", "pickering", "ajax", "whitby", "milton", "burnaby", "coquitlam",
    "kelowna", "saskatoon", "regina", "winnipeg", "calgary", "edmonton",
    "montreal", "montréal", "gatineau", "sherbrooke", "laval", "quebec city",
    "québec", "moncton", "fredericton", "charlottetown", "st. john's",
    "mont-royal", "brossard", "longueuil", "ottawa", "waterloo",
]
# Cities that exist in several countries. "Burlington, MA" and "Melbourne,
# Victoria, Australia" were both being read as Canadian - these now need a
# province or "canada" alongside them.
CA_CITIES_AMBIGUOUS = [
    "london", "windsor", "hamilton", "cambridge", "victoria", "burlington",
    "richmond", "kingston", "vancouver", "halifax", "surrey", "waterloo",
    "sudbury", "peterborough", "chatham", "stratford", "newmarket", "aurora",
]
# Substring matching burned us twice: "amer" inside "United States of America"
# and "milton" inside "Hamilton". City and region names are matched on word
# boundaries, never with `in`.
def _word_re(terms):
    return re.compile(r"(?<![a-z])(" + "|".join(
        re.escape(t).replace(r"\ ", r"\s+") for t in terms) + r")(?![a-z])", re.I)


CA_REGIONS = [
    "canada", "canadian", "ontario", "on", "quebec", "québec",
    "qc", "british columbia", "bc", "alberta", "ab", "manitoba", "mb",
    "saskatchewan", "sk", "nova scotia", "ns", "new brunswick", "nb",
    "newfoundland", "nl", "prince edward island",
]
# Bare province codes only count after a comma or bracket - "ON" and "AB" are
# far too common in free text otherwise.
CA_PROVINCE_CODE = re.compile(r"[,(/]\s*(on|qc|bc|ab|mb|sk|ns|nb|nl|pe)\b", re.I)
CA_SAFE_RE = _word_re(CA_CITIES_SAFE)
CA_AMBIG_RE = _word_re(CA_CITIES_AMBIGUOUS)
CA_REGION_RE = _word_re([r for r in CA_REGIONS if len(r) > 2])
# Wordings a Canadian resident can actually hold.
NORTH_AMERICA = re.compile(
    r"north\s+america(n)?|remote\s*[-,]?\s*americas?\b|\bamer\b"
    r"|north\s*(?:&|and|\+|/)\s*south\s+america"
    r"|u\.?s\.?a?\s*(or|/|&|and)\s*canada"
    r"|united\s+states\s+(or|and|/)\s+canada", re.I)
# "Americas Remote" means the same thing as "Remote - Americas", but the regex
# above only matches the second word order, so Customer.io's whole Americas
# lane read as OTHER and was discarded.
#
# A bare "Americas" - no direction word, nothing to anchor on - is the same
# hemisphere a third time, and two real wordings are written that way:
# "Home Based - Americas" (74 postings in one sweep, the EOR phrasing) and a
# plain "Americas" (every Resend req, including its Platform Engineer). Both
# read as OTHER and were thrown away. Plural only, deliberately: an
# unqualified singular "America" is vanishingly rare, while "Americana" is
# both a Brazilian city and a Los Angeles mall, so matching the singular buys
# nothing and risks those three strings.
#
# LATAM is the one case none of these may admit - "Latin America Remote" and
# "Sao Paulo, Latin America, Brazil" are not roles you can hold - so the veto
# no longer requires "remote" to be present either. It cannot swallow
# "North & South America": NORTH_AMERICA claims that string first, above.
AMERICAS = re.compile(r"americas?\s*[-,/]?\s*remote\b"
                      r"|(?<![a-z])americas(?![a-z])", re.I)
AMERICAS_LATAM = re.compile(r"(?:latin|south|central)\s+americas?|\blatam\b", re.I)
# Wordings that mean "anywhere on earth", which includes Canada. Deliberately
# narrow: a bare "Remote" or "Fully remote" is usually remote-within-the-US, and
# "work from anywhere in the United States" says so outright, so neither counts.
# Measured against one full sweep this moves 148 of 56,524 postings.
GLOBAL_REMOTE = re.compile(
    r"remote[\s,\-/(]*global(?![a-z])|global(?:ly)?[\s,\-]*remote(?![a-z])"
    r"|\bworldwide\b|anywhere in the world"
    r"|work from anywhere(?!\s+in\s+the\s+(?:us\b|u\.s|united\s+states))"
    r"|remote\s*[-(]\s*anywhere", re.I)
# Reached only after the Canada check fails, so a bare "United States" here
# means the req really is US-only.
US_ONLY = re.compile(
    r"united\s+states|\busa?\b|u\.s\.|us[\s-]+(only|based|remote)", re.I)
# Does a description open a role filed abroad to someone living in Canada?
#
# Deliberately narrow. Measured on Veolia's 36 US remote postings, 2026-12-19:
# six mention Canada and two mean it ("required to be eligible to lawfully work
# in Canada"). The other four are a P.Eng. licence, site assignments, a service
# region and a plant in Edmonton. So the word alone proves nothing; what counts
# is a statement about where the person may live or be authorised to work.
CANADA_ELIGIBLE = re.compile(
    r"(?:eligible|authori[sz]ed|legally\s+(?:entitled|permitted|able)|"
    r"right|permitted)\s+to\s+(?:lawfully\s+|legally\s+)?work\s+in\s+"
    r"(?:the\s+)?(?:u\.?s\.?a?|united\s+states)?\s*(?:or|and|/|&)?\s*canada"
    r"|canadian\s+work\s+authori[sz]ation"
    r"|(?:remote|remotely|work\s+from\s+home)[^.]{0,40}?"
    r"(?:in|within|across|from|throughout)\s+(?:the\s+)?"
    r"(?:(?:u\.?s\.?a?|united\s+states)\s*(?:or|and|/|&)\s*)?canada"
    r"|(?:based|located|resid(?:e|es|ing|ents?))\s+(?:in|of)\s+(?:the\s+)?"
    r"(?:(?:u\.?s\.?a?|united\s+states)\s*(?:or|and|/|&)\s*)?canada"
    r"|(?:open|available)\s+to\s+(?:candidates|applicants|residents)\s+"
    r"(?:in|from|across|of)\s+(?:the\s+)?"
    r"(?:(?:u\.?s\.?a?|united\s+states)\s*(?:or|and|/|&)\s*)?canada"
    r"|anywhere\s+in\s+(?:north\s+america|canada"
    r"|the\s+(?:u\.?s\.?a?|united\s+states)\s*(?:or|and|/|&)\s*canada)"
    r"|canada[\s-]+(?:based|remote)|remote[\s,(/-]+canada"
    # "Location: US or Canada" - a labelled line in the description itself.
    # Chainguard's wording, and the one real match the first version missed
    # when all boards were measured on 2026-12-19.
    r"|\blocations?\s*:\s*[^.;:]{0,40}?\bcanada\b", re.I)

# A verdict that a remote posting filed abroad is NOT open to Canada is kept
# this long and then asked again, in case the posting was edited.
ABROAD_RECHECK_DAYS = 14


def scoped(src, tok, tg):
    """A plain token with its `_scope` entry folded in, for the fetch only.

    The token stays a string in targets.json because make_fast, inbox and
    board_health all treat that platform's entries as strings; the scope rides
    alongside and is joined here, in memory, where the task list is built."""
    s = ((tg.get("_scope") or {}).get(src) or {}).get(tok) \
        if isinstance(tok, str) else None
    return {"name": tok, **s} if s else tok


MULTI_HINT = re.compile(r"\b\d+\s+locations?\b|\bmultiple locations\b", re.I)
# GLOBAL exists only because a req is open to the whole world, so it carries no
# evidence that THIS role suits you - and the vendor-family rules (support,
# sales, field, solutions engineer) are the loosest ones we have. Admitting both
# at once put seven Canonical support and sales reqs above every real SRE role
# in the same batch: "Associate Linux Support Engineer" scored 24, the
# "Site Reliability / Gitops Engineer" 15. Support roles are excluded by
# request, so vendor titles have to earn their place somewhere geographic.
# CA-OPTION is deliberately NOT in here: a named Canadian city on the req is the
# same evidence CA has, where vendor-family already counts.
NO_VENDOR_BUCKETS = {"GLOBAL"}

# Province detection, so results can be filtered to where you actually live.
# Word boundaries, for the same reason everything else here uses them.
PROVINCES = {
    "AB": ["alberta", "calgary", "edmonton", "red deer", "lethbridge",
           "fort mcmurray", "grande prairie", "medicine hat", "airdrie",
           "sherwood park", "st. albert", "banff", "canmore", "leduc",
           "spruce grove"],
    "ON": ["ontario", "toronto", "ottawa", "mississauga", "brampton", "markham",
           "vaughan", "scarborough", "north york", "etobicoke", "oakville",
           "kitchener", "waterloo", "guelph", "hamilton", "london", "windsor",
           "kingston", "barrie", "oshawa", "burlington", "cambridge", "milton"],
    "BC": ["british columbia", "vancouver", "burnaby", "surrey", "richmond",
           "victoria", "kelowna", "coquitlam", "langley", "abbotsford"],
    "QC": ["quebec", "qu\u00e9bec", "montreal", "montr\u00e9al", "laval",
           "gatineau", "sherbrooke", "longueuil", "brossard"],
    "MB": ["manitoba", "winnipeg"],
    "SK": ["saskatchewan", "saskatoon", "regina"],
    "NS": ["nova scotia", "halifax"],
    "NB": ["new brunswick", "moncton", "fredericton"],
    "NL": ["newfoundland", "st. john's"],
    "PE": ["prince edward island", "charlottetown"],
}
PROV_RE = {k: _word_re(v) for k, v in PROVINCES.items()}
PROV_CODE = re.compile(r"[,(/]\s*(AB|ON|BC|QC|MB|SK|NS|NB|NL|PE)\b")


# A province can be named in order to EXCLUDE it, and reading that as a
# location inverts the posting's meaning. Safe Software files four Canada-wide
# DevOps reqs as "Canada Wide - Excluding Quebec", which this function used to
# report as {"QC"} - the one province they cannot be done from. The cost is
# both ways and both silent: `--province ON` dropped all four, because their
# province set was non-empty and did not intersect, while `--province QC`
# offered them up. An empty set is the right answer for a country-wide
# posting, and main() already keeps a job whose set is empty under every
# province filter.
EXCLUDE_RE = re.compile(
    r"\b(?:excluding|excludes|exclude|excl\.?|except(?:\s+for)?|"
    r"outside(?:\s+of)?|other\s+than|but\s+not|not\s+in)\b", re.I)
# Where an exclusion clause stops. Deliberately NOT the comma: boards write
# "excluding Quebec, Alberta" and both are excluded, so a comma continues the
# clause. A slash, semicolon, pipe or closing bracket starts a new location -
# "British Columbia / Canada Wide - Excluding Quebec" has to keep its BC.
EXCLUDE_END = re.compile(r"[/;)|]")


def _province_hits(s):
    return ({k for k, rx in PROV_RE.items() if rx.search(s)}
            | set(PROV_CODE.findall(s.upper())))


def provinces_of(loc):
    """Every Canadian province a posting names. Empty = remote or unclear.

    A province named inside an "excluding ..." clause is subtracted rather
    than collected, so a Canada-wide posting comes back empty instead of
    pinned to the province it rules out.
    """
    if not loc:
        return set()
    out = _province_hits(loc)
    for m in EXCLUDE_RE.finditer(loc):
        tail = loc[m.end():]
        stop = EXCLUDE_END.search(tail)
        out -= _province_hits(tail[:stop.start()] if stop else tail)
    return out


REMOTE_RE = re.compile(r"\bremote\b|work from home|\bwfh\b", re.I)
HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
ONSITE_RE = re.compile(r"\bon[\s-]?site\b|\bin[\s-]?office\b", re.I)


def arrangement(loc, blob=""):
    """remote / hybrid / onsite where the posting actually says so."""
    hay = f"{loc} {blob[:600]}"
    if HYBRID_RE.search(hay):
        return "hybrid"
    if ONSITE_RE.search(hay):
        return "onsite"
    if REMOTE_RE.search(loc):
        return "remote"
    return ""
# Country/state markers that disqualify an ambiguous city outright.
NOT_CANADA = re.compile(
    r"\b(australia|united kingdom|u\.k\.|england|scotland|ireland|"
    r"new zealand|india|singapore|germany|france|netherlands|spain|japan|"
    r"brazil|mexico|philippines|poland|israel|victoria,\s*australia)\b", re.I)
# US state codes are matched CASE-SENSITIVELY against the original string.
# Folding them to lowercase made "or" match the English word in
# "Remote (ON, AB, BC, or NS Only)", which silently dropped 53 Canadian
# postings - every one of them Alberta-eligible.
# ", CA" is deliberately absent: SuccessFactors writes Canadian locations as
# "Toronto, ON, CA". A US city with ", CA" is caught by having no Canadian
# city or region marker at all.
US_STATE_CODE = re.compile(
    r"[,(]\s*(MA|VA|WA|OR|NY|TX|IL|GA|NC|PA|OH|MI|AZ|CO|UT|NJ|MD|MN|MO|"
    r"IN|TN|WI|SC|AL|KY|LA|OK|CT|IA|AR|MS|KS|NV|NM|NE|ID|NH|ME|RI|MT|DE|"
    r"SD|ND|AK|VT|WY|HI|WV|FL)\b")


_LOC_SPLIT = re.compile(r"\s*(?:/|;|\|)\s*")


def canadian_option(loc):
    """True when one segment of a multi-location req is plainly Canadian.

    A req listing "London / Dublin / Hungary / Toronto / Berlin" offers Toronto
    as a real choice, but the foreign veto below sees Germany and throws the
    whole thing away - which is how an ElevenLabs Infrastructure Engineer req
    filed in Toronto stayed invisible. Judged per segment instead, so a foreign
    city in the same list cannot veto a Canadian one.

    Recursion is bounded: segments contain no separator, so the nested call
    takes the len < 2 exit immediately.
    """
    segs = [s.strip() for s in _LOC_SPLIT.split(loc or "") if s.strip()]
    if len(segs) < 2:
        return False
    return any(classify_location(s) == ("CA", True) for s in segs)


def classify_location(loc):
    """-> (bucket, keep). CA | NA-REMOTE | MULTI | US-ONLY | OTHER"""
    if not loc:
        return "OTHER", False
    l = loc.lower()
    # An explicit "Canada" wins outright, before any foreign veto. Boards list
    # one requisition under several countries sharing a single URL - an MLabs
    # SRE role read "Remote - United Kingdom / Remote - Poland / ... / Remote -
    # Canada" - and an absolute veto threw away a role that is genuinely open
    # to you.
    if re.search(r"(?<![a-z])canad(a|ian)(?![a-z])", l):
        return "CA", True
    # Country names on the lowercased string; state codes on the original, so
    # an uppercase "OR" is Oregon but a lowercase "or" is just the word.
    foreign = bool(NOT_CANADA.search(l)) or bool(US_STATE_CODE.search(loc))
    has_region = bool(CA_REGION_RE.search(l)) or bool(CA_PROVINCE_CODE.search(l))
    if (CA_SAFE_RE.search(l) or has_region) and not foreign:
        return "CA", True
    # An ambiguous city counts only with a Canadian qualifier and no foreign one.
    if CA_AMBIG_RE.search(l) and has_region and not foreign:
        return "CA", True
    # A Canadian city offered as one option among many. Ahead of US_ONLY, which
    # otherwise claims "Calgary, Alberta / Atlanta, GA / Arizona" (Benevity).
    if canadian_option(loc):
        return "CA-OPTION", True
    if GLOBAL_REMOTE.search(l):
        return "GLOBAL", True
    if NORTH_AMERICA.search(l) or (AMERICAS.search(l)
                                   and not AMERICAS_LATAM.search(l)):
        return "NA-REMOTE", True
    if MULTI_HINT.search(l):
        return "MULTI", True          # Workday collapses "3 Locations"
    if US_ONLY.search(l):
        return "US-ONLY", False
    return "OTHER", False


# ----------------------------------------------------------------- scoring ---

def title_match(title, company, veto=True):
    """-> (tier, family) or (0, None). Vendor titles only count at vendors.

    `veto=False` asks what the RULES alone would have said. The sweep uses it
    to count what the veto actually removed: most vetoed titles - "Sales
    Analyst", "Water Treatment Operator" - are tier 0 on the rules too, and
    counting those would report 468 suppressions on a sweep that really
    withheld a handful. Nothing but the counter should pass it.
    """
    t = (title or "").lower()
    # Before the rules, not after: a civil-engineering job is not a low-tier IT
    # job, it is a different profession, and no rule in the list can tell the
    # difference because "infrastructure" belongs to both vocabularies. This is
    # the one place a tier can be LOWERED - everywhere else the rules are
    # additive - so it is one subject pattern with one rescue, and nothing more.
    if veto and vetoed(t):
        return 0, None
    is_vendor = company.lower() in VENDORS
    best = (0, None)
    for rx, tier, fam in TITLE_RULES:
        if not re.search(rx, t):
            continue
        if fam == "vendor" and not is_vendor:
            continue
        if tier > best[0]:
            best = (tier, fam)
    return best


def score(title, company, tier, family, blob):
    s = tier * 3
    hits = []
    b = (blob or "").lower()
    # One group scores once, however many of its spellings the JD uses, and
    # the hit is recorded under the group's canonical name so the displayed
    # list reads as skills rather than as whichever synonym appeared.
    for canon, w, rx in _SKILL_RX:
        if rx.search(b):
            s += w
            hits.append((w, canon))

    lvl = level_of(title)
    s += {"entry": 4, "mid": 2, "senior": -2, "exec": -10, "intern": -8}[lvl]

    # A vendor support role is the thesis of this search - weight it like one.
    if family == "vendor":
        s += 4
        if re.search(r"\b(kubernetes|linux|cloud|devops|platform|infra)\b",
                     (title or "").lower()):
            s += 2
    # Heaviest first, name as the tie-break, so a truncated list is the
    # ten skills that earned the score and not the first ten by name.
    hits.sort(key=lambda h: (-h[0], h[1]))
    return s, [c for _, c in hits][:10], lvl


# Offshore hiring markers that staffing agencies put in the TITLE while filing
# the req at the client's Canadian address. Insight Global's "- INTL India"
# convention is the case that prompted this: an MLOps Engineer scoring 39 -
# well above the notify threshold - sat at workAddress Vancouver, BC, and its
# description mentions neither India nor Canada, so the title is the only
# geographic signal there is.
#
# Flagged rather than dropped, deliberately. "Marketing Campaign Manager
# (Intl.)" in Kanata is plausibly a Canadian role with an international remit,
# the evidence for the India one is a single title token, and silently hiding a
# Vancouver req on that basis is the worse error. 3 of 282 rows carry a marker.
OFFSHORE_TITLE = re.compile(
    r"\bINTL\b[\s.\-]*(india|mexico|philippines|brazil|colombia|argentina|"
    r"costa\s*rica|poland|romania)\b|\b(latam|emea|apac)\b", re.I)


def offshore_marker(j):
    """True when the title says offshore but the address says Canada."""
    m = OFFSHORE_TITLE.search(j.get("title") or "")
    if not m or classify_location(j.get("location") or "")[0] != "CA":
        return None
    return (f"title carries an offshore hiring marker ({m.group(0).strip()}) "
            f"though the req is filed at a Canadian address - confirm where "
            f"the role is actually hired before applying")


def office_mismatch(j):
    """True when the location text names a Canadian city the office tags omit.

    Seen on PagerDuty's SRE I: location "Atlanta; Toronto", offices ["Atlanta"].
    The role really is Toronto-eligible - the application form asks which office
    you live near - but PagerDuty's careers page files it under Atlanta, so it is
    invisible to anyone filtering that page by Toronto. Worth surfacing, not
    hiding: fewer applicants ever see these."""
    offs = j.get("offices") or []
    if not offs:
        return None
    l = j["location"].lower()
    blob = " ".join(offs).lower()
    for city in ("toronto", "vancouver", "montreal", "ottawa", "calgary",
                 "waterloo", "mississauga", "edmonton", "halifax"):
        if city in l and city not in blob:
            return f"location says {city.title()} but office tag is "\
                   f"{'/'.join(offs)} - confirm on the job page"
    return None


# ---------------------------------------- pass 2: hydrate only the finalists --
# Pulling full descriptions for ~12,000 jobs would move ~80MB, so we pull them
# only for the few hundred that already passed the title and location filters.
# The per-platform work is in adapters/<platform>.hydrate(); this dispatches to
# it and re-derives whatever the adapter changed.


def will_hydrate(j):
    """Does this posting cost a pass-2 HTTP request?

    Read by hydrate() and by main()'s request counter, so the count and the
    behaviour cannot drift apart. Six platforms deliver the description in
    the pass-1 list response - lever's `descriptionPlain`, workable,
    teamtailor, recruitee, wpjobs, amazon - and those cost nothing here
    however many finalists they produce. The rest need one request each.
    Rippling, Oracle, Taleo and html were on the first list until December
    2026 and never belonged there; selftest now measures the claim instead of
    trusting it.
    """
    kind = j.get("hyd")
    return bool(kind and adapters.HYDRATORS.get(kind[0]))


def hydrate(j):
    if not will_hydrate(j):
        return j
    kind = j["hyd"]
    fn = adapters.HYDRATORS[kind[0]]
    before = j.get("location") or ""
    try:
        fn(j, kind)
    except Exception as e:
        # Recorded, not swallowed. This was a bare `pass`, and the posting
        # went on to be scored on its title as if that were all there was to
        # know about it. See pending.py.
        j["no_jd"] = f"{type(e).__name__}: {e}"[:200]
        j["closed"] = pending.is_closed(e)
    # An adapter may correct the location while hydrating: Workday's
    # "3 Locations" placeholder resolves to real cities only on the posting
    # detail. Pass 1 derived bucket, provinces and arrangement from the
    # placeholder, so re-derive them from the corrected text. Doing it here
    # rather than in the adapter is what keeps adapters out of the classifier.
    # Same reasoning as the location below, for the date. Several adapters
    # cannot give a posting date in pass 1 and fill it from the detail page -
    # breezy and the schema.org hydrators read `datePosted` there - so `age`
    # was None through the pass-1 filter and stayed None afterwards. Re-derive
    # it, and main() re-applies --max-age to the corrected value.
    if j.get("age") is None and j.get("posted"):
        j["age"] = days_ago(j["posted"])
    now = j.get("location") or ""
    if now != before:
        bucket, keep = classify_location(now)
        j["bucket"], j["geo_keep"] = bucket, keep
        j["provinces"] = sorted(provinces_of(now))
        j["arrangement"] = arrangement(now, j.get("blob", ""))
    return j


# --------------------------------------------------------- shared file lock --
# cron appends to the tracker while the web app edits statuses in it. Both take
# this lock and write atomically, or one silently clobbers the other.

TRACKER_LOCK = os.path.join(HERE, ".applications.lock")


class FileLock:
    def __init__(self, path=TRACKER_LOCK, timeout=15):
        self.path, self.timeout, self.fh = path, timeout, None

    def __enter__(self):
        self.fh = open(self.path, "w")
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    self.fh.close()
                    raise TimeoutError(f"could not lock {self.path}")
                time.sleep(0.15)

    def __exit__(self, *a):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


# A pause is a DEADLINE, not a flag, and that is the whole design.
#
# Workday's Cloudflare started refusing this IP on 2026-11-15. By the 18th the
# fast lane had been taken off Workday entirely - 0 of 7 runs saw a 429 - and
# the 30-minute lane was still sending about 12,000 requests a day that came
# back 429 every single time, roughly 80 minutes of wall-clock per day spent
# being refused, on traffic that is also the one thing that plausibly keeps a
# reputation-based block alive.
#
# The obvious fix is to delete the platform from targets.json and put it back
# later. The reason not to is that "later" is a person remembering, and a
# radar silently missing 50 boards looks exactly like a radar that is fine.
# This expires on its own: once the timestamp passes, nothing has to be done
# and nothing can be forgotten. Until then every layer that can speak says so
# - the sweep footer, board_health, morning_check and selftest - because a
# suppression nobody can see is indistinguishable from a bug.
ACCEPT_KEY = "_accepted"


def accepted_refusals(tg, now=None):
    """-> ({platform: spec} whose refusals are accepted, [complaint, ...])

    The third kind of deliberate suppression, and the most dangerous one, so
    it is the most constrained.

    A pause stops polling. A cadence polls less. This one changes neither: we
    keep polling, the boards keep refusing, and we agree not to be told about
    it. That is the right answer when a refusal is understood, permanent and
    not ours to fix - Cloudflare serves a bot challenge on 41 of 50 Workday
    tenants, and no setting on this side clears it - but it is also exactly
    how a monitor goes quietly deaf. So an acceptance must:

      * name an expiry, and stop applying the moment it passes. The condition
        comes back loudly in a week whether or not anyone remembered to
        review it. This is the whole reason it is config and not a code
        change.
      * carry a ceiling per run and per day. An accepted condition is
        accepted at its MEASURED size; a refusal rate that doubles is a new
        fact and has to get through.
      * say why, in the file, next to the entry.

    Anything missing, malformed or expired means NOT accepted, which means
    the alert fires. Every other suppression in here fails toward noise and
    this one fails hardest, because the cost of a wrong pause is a gap in
    coverage you can see in the footer, and the cost of a wrong acceptance is
    silence.
    """
    raw = tg.get(ACCEPT_KEY) or {}
    now = now or datetime.now(timezone.utc)
    live, problems = {}, []
    if not isinstance(raw, dict):
        return {}, [f"{ACCEPT_KEY} must be an object of platform -> spec, got "
                    f"{type(raw).__name__} - accepting nothing"]
    for src, spec in sorted(raw.items()):
        if src.startswith("_"):
            continue
        if not isinstance(spec, dict):
            problems.append(f"{src}: spec must be an object, got "
                            f"{type(spec).__name__} - NOT accepted")
            continue
        missing = [k for k in ("until", "why", "ceiling_per_run",
                               "ceiling_per_day") if k not in spec]
        if missing:
            problems.append(f"{src}: spec is missing {', '.join(missing)} "
                            f"- NOT accepted")
            continue
        bad = [k for k in ("ceiling_per_run", "ceiling_per_day")
               if not isinstance(spec[k], int) or isinstance(spec[k], bool)
               or spec[k] < 1]
        if bad:
            problems.append(f"{src}: {', '.join(bad)} must be a positive "
                            f"integer - NOT accepted")
            continue
        if not isinstance(spec["until"], str):
            problems.append(f"{src}: until must be an ISO timestamp string "
                            f"- NOT accepted")
            continue
        try:
            when = datetime.fromisoformat(spec["until"].replace("Z", "+00:00"))
        except ValueError:
            problems.append(f"{src}: cannot read until {spec['until']!r} "
                            f"- NOT accepted")
            continue
        if when.tzinfo is None:
            problems.append(f"{src}: until {spec['until']!r} has no timezone "
                            f"- NOT accepted, add Z or an offset")
            continue
        if when <= now:
            # Not a complaint: an expiry doing its job is the design working,
            # and the alert it un-suppresses is the report.
            continue
        live[src] = spec
    return live, problems


PACE_KEY = "_cadence"


def _board_name(tok):
    return tok.get("name", str(tok)) if isinstance(tok, dict) else tok


def _paced_platforms(tg):
    raw = tg.get(PACE_KEY) or {}
    return ({k for k in raw if not k.startswith("_")}
            if isinstance(raw, dict) else set())


def paced_sources(tg, now=None):
    """-> ({platform: "why it is not polled now"}, [complaint, ...])

    A platform in `tg[PACE_KEY]` is polled only during the LOCAL hours it
    lists, and skipped on every other run. This exists because a pause and a
    poll are not the only two options.

    Workday is the case it was written for. 50 enterprise tenants x 13 search
    terms is 650 queries a run, and the daily lane runs 26 times a day: 16,900
    queries a day at RBC, TD, BMO, CIBC, Manulife and 45 others, for a
    personal job search. That is disproportionate however they respond to it,
    and most of it buys nothing - an enterprise req lives for weeks, so asking
    every 30 minutes finds the same postings 26 times. Four polls a day is
    four chances to see a new req on the day it opens, at 15% of the requests.

    LOCAL hours, not UTC, because cron runs local and the person reading the
    config thinks in local. DST is then somebody else's problem, correctly.

    Stateless on purpose: the decision comes from the clock alone, so two
    lanes, a manual run and a dry run all agree without a lock or a file
    recording "when did we last poll Workday".

    Like `paused_sources`, every malformed shape fails toward POLLING and says
    so. The opposite direction lets one typo quietly cut a platform's coverage
    by 85% while every lane keeps reporting success.
    """
    raw = tg.get(PACE_KEY) or {}
    now = now or datetime.now().astimezone()
    skip, problems = {}, []
    if not isinstance(raw, dict):
        return {}, [f"{PACE_KEY} must be an object of platform -> "
                    f"{{\"hours\": [...]}}, got {type(raw).__name__} - "
                    f"ignoring it, every platform polls every run"]
    for src, spec in sorted(raw.items()):
        if src.startswith("_"):
            continue                      # prose, same as everywhere else
        hours = spec.get("hours") if isinstance(spec, dict) else None
        if not isinstance(hours, list) or not hours:
            problems.append(f"{src}: needs a non-empty \"hours\" list, got "
                            f"{spec!r} - polling it every run")
            continue
        bad = [h for h in hours
               if not isinstance(h, int) or isinstance(h, bool)
               or not 0 <= h <= 23]
        if bad:
            problems.append(f"{src}: hours must be integers 0-23, got "
                            f"{bad!r} - polling it every run")
            continue
        if now.hour in hours:
            continue                      # this is one of its slots
        later = sorted(h for h in hours if h > now.hour)
        nxt = (f"{later[0]:02d}:00 today" if later
               else f"{min(hours):02d}:00 tomorrow")
        skip[src] = (f"polls at {', '.join('%02d:00' % h for h in sorted(hours))} "
                     f"- next {nxt}")
    return skip, problems


def retry_sources(tg, now=None):
    """-> ({platform, ...} in a retry hour right now, [complaint, ...])

    A paced platform may also list `retry_hours`. In those hours it is still
    not polled - except for the boards whose last attempt was not a full
    read, which get one more try (reads.to_retry picks them). Written for
    Workday on 2026-12-19: Cloudflare's challenge is per request and comes
    in waves, so a board refused at 11:07 and 11:37 waited for 15:07, and
    seven boards had gone 36 hours or more without a read.

    This costs the boards that answered nothing, which is the difference
    from simply adding slots to `hours`.

    A malformed `retry_hours` means NO retries and a complaint. That is the
    opposite of how a malformed `hours` fails, on purpose: the slots are the
    coverage and must fail toward polling, while a retry is extra requests
    and must not be sent on the strength of a typo.
    """
    raw = tg.get(PACE_KEY) or {}
    now = now or datetime.now().astimezone()
    live, problems = set(), []
    if not isinstance(raw, dict):
        return set(), []                  # paced_sources already complains
    for src, spec in sorted(raw.items()):
        if src.startswith("_") or not isinstance(spec, dict):
            continue
        if "retry_hours" not in spec:
            continue
        hours = spec["retry_hours"]
        bad = (not isinstance(hours, list) or not hours or
               [h for h in hours if not isinstance(h, int)
                or isinstance(h, bool) or not 0 <= h <= 23])
        if bad:
            problems.append(f"{src}: retry_hours must be a non-empty list of "
                            f"integers 0-23, got {hours!r} - NOT retrying")
            continue
        if now.hour in hours:
            live.add(src)
    return live, problems


def polls_per_day(spec, runs_per_hour=2):
    """-> attempts per board per day under one `_cadence` entry, or None.

    The daily lane runs at :07 and :37, so a slot hour is two polls. A retry
    hour is ONE attempt whatever the lane does, because reads.to_retry will
    not try a board twice in a clock hour. The refusal ceilings in
    `_accepted` are sized from this, in selftest and in the tests, so it
    lives in one place.
    """
    hours = spec.get("hours") if isinstance(spec, dict) else None
    if not isinstance(hours, list) or not hours:
        return None
    again = spec.get("retry_hours")
    return (len(hours) * runs_per_hour
            + (len(again) if isinstance(again, list) else 0))


PAUSE_KEY = "_paused"


def paused_sources(tg, now=None):
    """-> ({platform: expiry_iso} still in force, [complaint, ...])

    `tg[PAUSE_KEY]` maps a platform name to an ISO-8601 UTC instant. The
    platform is skipped until that instant, and polled normally after it.

    A malformed or missing timestamp fails toward POLLING, loudly. The other
    direction - treating an unparseable entry as paused - would let one typo
    blind 50 boards for as long as nobody noticed, which is the failure this
    whole mechanism exists to avoid. A complaint is returned rather than
    raised so one bad entry cannot stop a sweep.
    """
    raw = tg.get(PAUSE_KEY) or {}
    now = now or datetime.now(timezone.utc)
    live, problems = {}, []
    if not isinstance(raw, dict):
        return {}, [f"{PAUSE_KEY} must be an object of platform -> expiry, "
                    f"got {type(raw).__name__} - ignoring it, nothing paused"]
    for src, until in sorted(raw.items()):
        # targets.json documents itself with underscore-prefixed keys
        # throughout - _comment, _workday_note, _sf_note. The same convention
        # holds inside this block, so _note is prose and not a platform. Left
        # unhandled it was reported as an unreadable expiry on every run,
        # which is a false alarm in the one register that must stay credible.
        if src.startswith("_"):
            continue
        if not isinstance(until, str):
            problems.append(f"{src}: expiry must be an ISO timestamp string, "
                            f"got {type(until).__name__} - NOT paused")
            continue
        try:
            when = datetime.fromisoformat(until.replace("Z", "+00:00"))
        except ValueError:
            problems.append(f"{src}: cannot read expiry {until!r} - NOT paused")
            continue
        if when.tzinfo is None:
            problems.append(f"{src}: expiry {until!r} has no timezone - "
                            f"NOT paused, add Z or an offset")
            continue
        if when > now:
            live[src] = until
    return live, problems


def db_write(conn, fn, tries=4, budget=75.0, label="write"):
    """Run a write transaction against seen.sqlite3, retrying a lock.

    `busy_timeout=30000` already makes SQLite wait 30 seconds for the write
    lock. What it does not do is survive that wait expiring: the
    OperationalError propagates and takes the entire run with it, including
    every network fetch it had already done - 1,126 board requests for a full
    sweep. On 2026-10-27 a long-running inbox.py backfill held the lock across
    175 IMAP round-trips and killed four fast-lane runs, one daily sweep and
    one verify_tracked run exactly that way, all of them after their work was
    finished.

    SQLite in WAL mode allows exactly one writer, so contention is a normal
    condition here, not an error: five processes share this file (both poller
    lanes, verify_tracked, board_health, inbox.py) and the only coordination
    between them is cron's clock. A retry is the difference between "another
    writer was busy for a moment" and "this sweep is lost".

    Returns True on success, False when every attempt was blocked - the caller
    decides whether that is fatal. Anything other than a lock is re-raised
    immediately, because a real error should not be retried four times.

    `budget` caps the TOTAL time spent waiting, which matters because each
    attempt can itself block for busy_timeout (30s). Four unbounded attempts
    would be ~129s, and the fast lane has a 5-minute cadence and already takes
    ~148s, so an unlucky run could overrun into the next one and become the
    contention it was waiting out. 75s keeps the worst case near 220s. A
    verified 40s lock is survived comfortably inside that.
    """
    deadline = time.time() + budget
    for i in range(tries):
        try:
            fn()
            conn.commit()
            return True
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() and "busy" not in str(e).lower():
                raise
            try:
                conn.rollback()
            except Exception:
                pass
            if i == tries - 1 or time.time() >= deadline:
                print(f">> WARNING: {label} gave up after {i + 1} attempt(s) "
                      f"and {budget:.0f}s - database stayed locked ({e})",
                      file=sys.stderr)
                return False
            time.sleep(1.5 * (i + 1))
    return False


def atomic_write(path, text):
    """Write via temp file + rename so a reader never sees a half-written file."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tracker-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------------ tracker --

TRACKER = os.path.abspath(os.path.join(HERE, "..", "applications.md"))
# Waits a host has asked for, and the bodies kept for conditional requests.
# Both are fetchcore's; these only say where the sweep keeps them.
BACKOFF_FILE = os.path.join(HERE, ".backoff.json")
HTTP_CACHE = os.path.join(HERE, ".httpcache")

TRACKER_HEADER = """# Application Tracker

Statuses: `toapply` -> `applied` -> `interviewing` -> `rejected`  (set them in the web app or here)

| # | Company | Role | Location | Posted | Updated | Score | Applied | Status | Next action |
|---|---------|------|----------|--------|---------|-------|---------|--------|-------------|

---
"""

TRACKER_FOOTER = """
## Outreach template

> Hi - saw the [ROLE] req go up on your careers page and applied. Quick context:
> I spent 6 years doing L2 escalation and RCA on production outages, and the last
> year running Terraform/Kubernetes/GitHub Actions on AWS with a Grafana Loki
> stack that cut our MTTR ~45%. Happy to answer anything ahead of screening.

Send to the **hiring manager**, not the recruiter. Search
`<company> "support manager" OR "director of support" OR "engineering manager"`
filtered to Canada or Remote.
"""

FAMILY_WHY = {
    "vendor": "Support/solutions role at a DevOps tool vendor - the 6-yr-support "
              "+ 1-yr-DevOps profile lands here better than anywhere else, and "
              "the internal path to SRE is well-worn.",
    "devops": "Core DevOps/SRE target.",
    "adjacent": "Infra-adjacent role that routinely hires from a support background.",
}


# ATS tokens are lowercase slugs. Fix the ones title-casing gets wrong.
DISPLAY = {
    "gitlab": "GitLab", "jfrog": "JFrog", "grafanalabs": "Grafana Labs",
    "pagerduty": "PagerDuty", "circleci": "CircleCI", "stackadapt": "StackAdapt",
    "newrelic": "New Relic", "launchdarkly": "LaunchDarkly", "beyondtrust": "BeyondTrust",
    "clickhouse": "ClickHouse", "cockroachlabs": "Cockroach Labs", "mongodb": "MongoDB",
    "planetscale": "PlanetScale", "sumologic": "Sumo Logic", "goteleport": "Teleport",
    "jumpcloud": "JumpCloud", "wizinc": "Wiz", "ngrokinc": "ngrok", "runzero": "runZero",
    "octopusdeploy": "Octopus Deploy", "orcasecurity": "Orca Security",
    "endorlabs": "Endor Labs", "keepersecurity": "Keeper Security",
    "catonetworks": "Cato Networks", "coreweave": "CoreWeave", "lastpass": "LastPass",
    "purestorage": "Pure Storage", "sonarsource": "SonarSource", "yugabyte": "YugabyteDB",
    "bluecatnetworks": "BlueCat Networks", "magnetforensics": "Magnet Forensics",
    "pointclickcare": "PointClickCare", "eqbank": "EQ Bank", "waveapps": "Wave",
    "lightspeedhq": "Lightspeed", "1password": "1Password", "d2l": "D2L",
    "waabi": "Waabi", "cloudzero": "CloudZero", "buildops": "BuildOps",
    "gocardless": "GoCardless", "deepgenomics": "Deep Genomics", "airtable": "Airtable",
}


def pretty_company(tok):
    t = (tok or "").strip()
    if " " in t:          # Workday entries already carry a real name
        return t
    return DISPLAY.get(t.lower(), t[:1].upper() + t[1:])


def posted_date(j):
    """Best-effort ISO date. Workday only gives relative ages."""
    p = str(j.get("posted") or "")
    m = re.match(r"(\d{4}-\d{2}-\d{2})", p)
    if m:
        return m.group(1)
    if j.get("age") is not None:
        from datetime import timedelta
        return (datetime.now(timezone.utc) - timedelta(days=j["age"])).date().isoformat()
    return "?"


# --------------------------------------------------- tracker duplicates ---
# The URL guard inside append_to_tracker catches the same posting arriving
# twice under the same link. It cannot catch one job arriving down two
# different channels: the Deloitte Azure req came in from a LinkedIn alert as
# row 387, located "Canada", scoring 14, and again from the SuccessFactors
# feed as row 518, located "Toronto, ON, CA", scoring 36. Two rows, one job.
#
# What this must NOT do is collapse genuinely separate requisitions, which
# look identical from outside. TMX opened R-6460, R-6461 and R-6462 in one
# day, all titled "DevOps Analyst", two of them at the same Montreal address.
# Scotiabank's two "Cloud Engineer" rows sit two weeks and two postal codes
# apart. Those are five real openings, not two duplicates.
#
# The signal that separates the cases is the SOURCE. One board listing a title
# twice is advertising two reqs; two different channels carrying it once each
# are syndicating one. So a duplicate requires a DIFFERENT source, and a
# same-source repeat is always let through. Measured against every collision
# in the tracker, that rule suppresses the Deloitte pair and nothing else.
#
# The asymmetry runs opposite to the alert dedupe. A missed duplicate costs
# one row dismissed with a click; a wrong match silently costs a job you never
# see. So this keeps the row whenever it is unsure, and every suppression is
# printed with the row it matched rather than being swallowed.

TRACK_VAGUE_LOC = frozenset((
    "", "canada", "ca", "remote", "remote canada", "canada remote",
    "anywhere", "various", "multiple locations",
))

TRACK_ROW_RE = re.compile(
    r"(?m)^\|\s*(\d+)\s*\|([^|]*)\|([^|]*)\|[^|]*\|[^|]*\|[^|]*\|[^|]*\|"
    r"[^|]*\|([^|]*)\|")
TRACK_BLOCK_RE = re.compile(r"(?ms)^## (\d+)\. .*?(?=^## \d+\.|\Z)")
TRACK_CLOSED = ("rejected", "declined", "closed", "withdrawn")


# One definition, because three programs create this table: the sweep's db(),
# the web app at delete time, and reposts.py.
DISMISSED_JOB_DDL = (
    "CREATE TABLE IF NOT EXISTS dismissed_job("
    "url TEXT PRIMARY KEY, company TEXT, title TEXT, location TEXT, "
    "source TEXT, at TEXT)")


def dupe_norm(s):
    """Fold a company, title or location for duplicate comparison."""
    s = re.sub(r"\(.*?\)", " ", (s or "").lower())
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def loc_compatible(a, b):
    """Could these two location strings describe the same posting?

    True when they fold equal, when one is too vague to contradict the other
    ("Canada" against "Toronto, ON, CA"), or when one refines the other
    ("Toronto, ON, CA" against "Toronto, ON, CA, M5H 0A9"). Two different
    postal codes are NOT compatible, which is what keeps Scotiabank's two
    Cloud Engineer reqs apart.
    """
    na, nb = dupe_norm(a), dupe_norm(b)
    if na == nb or na in TRACK_VAGUE_LOC or nb in TRACK_VAGUE_LOC:
        return True
    ta, tb = set(na.split()), set(nb.split())
    return ta <= tb or tb <= ta


def parse_tracker_rows(body):
    """Existing tracker rows as dicts.

    The table carries company, title and status; the detail block carries the
    full location, the source and the URL. Both halves are needed: the table's
    location column is truncated at 45 characters, and a truncated location
    cannot be compared.
    """
    meta = {}
    for m in TRACK_BLOCK_RE.finditer(body):
        blk = m.group(0)
        u = re.search(r"\*\*Apply:\*\*\s*(\S+)", blk)
        lo = re.search(r"\*\*Location:\*\*\s*(.*?)\s*-\s*bucket", blk)
        s = re.search(r"\*\*ATS:\*\*\s*(\S+)", blk)
        f = re.search(r"\*\*Found:\*\*\s*(\d{4}-\d{2}-\d{2})", blk)
        meta[m.group(1)] = (u.group(1) if u else "",
                            lo.group(1) if lo else "",
                            s.group(1) if s else "",
                            f.group(1) if f else "")
    rows = []
    for num, co, ti, status in TRACK_ROW_RE.findall(body):
        url, loc, src, found = meta.get(num, ("", "", "", ""))
        rows.append({"num": int(num), "company": co.strip(), "title": ti.strip(),
                     "status": status.strip().strip("` "), "location": loc,
                     "source": src, "url": url, "found": found})
    return rows


def tracker_row_active(row, dismissed=(), closed=()):
    """Is this row still something you would act on?

    A rejected row, a dismissed row, or one whose posting verify_tracked has
    found gone, releases its claim: the same title reappearing later is a new
    opening, not a duplicate of a dead one.
    """
    if (row.get("status") or "").lower() in TRACK_CLOSED:
        return False
    u = row.get("url") or ""
    return not (u and (u in dismissed or u in closed))


def find_tracker_dupe(cand, rows):
    """The number of the active row `cand` duplicates, or None."""
    c_co, c_ti = dupe_norm(cand.get("company")), dupe_norm(cand.get("title"))
    if not c_co or not c_ti:
        return None                       # too little to match on; keep it
    c_src = dupe_norm(cand.get("source"))
    for r in rows:
        if dupe_norm(r.get("source")) == c_src:
            continue                      # same board twice = two reqs
        if dupe_norm(r.get("company")) != c_co:
            continue
        if dupe_norm(r.get("title")) != c_ti:
            continue
        if loc_compatible(r.get("location"), cand.get("location")):
            return r["num"]
    return None


NO_JD_NOTE = " (description unavailable, score is title only)"

HTTP_429 = re.compile(r"\bHTTP Error 429\b")


def split_errors(errors):
    """(dead, challenged, slowed) - three causes that need three remedies.

    A challenge carries Cloudflare's marker. A plain 429 is a live board
    asking for quiet: filed under "dead boards" it came with an instruction to
    re-point or prune it. Everything else is the dead-board list.
    """
    challenged = [e for e in errors if CF_MITIGATED in e]
    rest = [e for e in errors if CF_MITIGATED not in e]
    return ([e for e in rest if not HTTP_429.search(e)], challenged,
            [e for e in rest if HTTP_429.search(e)])


def slow_down_lines(waits, quiet):
    """Footer lines for hosts that asked for quiet. [] when none did.

    `waits` is fetchcore.backing_off(): every wait still running, whether it
    started in this run or was handed over by another lane. `quiet` counts the
    boards this run did not ask because of one. Both are shown, because a wait
    that began on this run's LAST request has skipped nothing yet and still
    has to be said.
    """
    hosts = sorted(set(waits) | set(quiet))
    if not hosts:
        return []
    out = ["---", "**Asked to slow down — these hosts are not being polled "
                  "until the time shown. The boards are fine; do NOT prune:**"]
    for h in hosts:
        e = waits.get(h)
        when = (time.strftime("%H:%M", time.localtime(e["until"]))
                if e else "the wait has just ended")
        why = f" ({e['why']})" if e and e.get("why") else ""
        again = (f", refused {e['step']} times running"
                 if e and e.get("step", 1) > 1 else "")
        out.append(f"- {h}: {quiet.get(h, 0)} boards not read this run, "
                   f"asking again after {when}{why}{again}")
    return out


def unchanged_lines(cond):
    """One footer line for the conditional requests. [] when none were made."""
    hosts = sorted({h for h, _ in cond})
    if not hosts:
        return []
    parts = []
    for h in hosts:
        same, new = cond[h, "unchanged"], cond[h, "downloaded"]
        parts.append(f"{h} {same} of {same + new}")
    return ["---", "**Unchanged since the last read, so not downloaded "
                   "again:** " + " · ".join(parts)]


def append_to_tracker(jobs, path, min_score):
    """Append new high-scorers. Never rewrites existing rows or your notes."""
    if not os.path.exists(path):
        body = TRACKER_HEADER + TRACKER_FOOTER
    else:
        body = open(path).read()

    seen_urls = set(re.findall(r"https?://[^\s)\]]+", body))
    dismissed_urls, closed_urls = set(), set()
    try:
        conn = db()
        dismissed_urls = {r[0] for r in conn.execute("SELECT url FROM dismissed")}
        closed_urls = {r[0] for r in conn.execute(
            "SELECT url FROM tracked_live WHERE state IN ('gone', 'stale')")}
        conn.close()
    except Exception:
        pass
    seen_urls |= dismissed_urls
    nums = [int(n) for n in re.findall(r"(?m)^\|\s*(\d+)\s*\|", body)]
    nxt = max(nums) + 1 if nums else 1

    todo = [j for j in jobs
            if (j["score"] >= min_score or j.get("force"))
            and j["url"].rstrip(".,)") not in seen_urls]
    if not todo:
        return 0, nxt, []

    # Highest score first, so when one job arrives down two channels in the
    # same batch the better-scored row is the one that survives.
    todo.sort(key=lambda j: -j["score"])

    active = [r for r in parse_tracker_rows(body)
              if tracker_row_active(r, dismissed_urls, closed_urls)]
    keep, dropped = [], []
    for j in todo:
        cand = {"company": pretty_company(j["company"]), "title": j["title"],
                "location": j["location"], "source": j.get("source", "")}
        hit = find_tracker_dupe(cand, active)
        if hit is not None:
            dropped.append((j, hit))
            continue
        # Added to `active` so the batch also dedupes against itself.
        active.append({**cand, "num": nxt + len(keep), "url": j["url"],
                       "status": "toapply"})
        keep.append(j)
    todo = keep
    if not todo:
        return 0, nxt, dropped
    rows, blocks = [], []
    today = datetime.now(timezone.utc).date().isoformat()

    for j in todo:
        company = pretty_company(j["company"]).replace("|", "/")
        title = j["title"].strip().replace("|", "/")
        loc = j["location"].strip().replace("|", "/")
        loc_short = loc if len(loc) <= 45 else loc[:42] + "..."
        pdate = posted_date(j)
        nxt_action = ("Apply, then find the hiring manager on LinkedIn"
                      if j["score"] >= 25 else "Read the JD, then decide")
        udate = str(j.get("updated") or "")[:10] or "—"
        rows.append(f"| {nxt} | {company} | {title} | {loc_short} | {pdate} | "
                    f"{udate} | {j['score']} | | `toapply` | {nxt_action} |")

        age = "unknown age" if j["age"] is None else (
            "posted today" if j["age"] == 0 else f"{j['age']}d old when found")
        blocks.append(f"""
## {nxt}. {company} - {title}

- **Apply:** {j['url']}
- **Location:** {loc} - bucket `{j['bucket']}`
- **Level:** {j['level']} · **Score:** {j['score']} · **ATS:** {j['source']}
- **Posted:** {pdate} ({age}) · **Last updated by recruiter:** {udate}
- **Found:** {today}
- **Resume keywords matched:** {', '.join(j['kw']) or '-'}{NO_JD_NOTE if j.get('no_jd') else ''}

**Why this fits:** {FAMILY_WHY.get(j['family'], '')}

- [ ] Applied
- [ ] Hiring manager found on LinkedIn
- [ ] Outreach note sent
- Contact:
- Notes:

---
""")
        nxt += 1

    # Table rows go after the last existing table row; detail blocks go just
    # before the outreach template so the file stays readable.
    lines = body.split("\n")
    last_row = max((i for i, l in enumerate(lines)
                    if l.startswith("|") and l.rstrip().endswith("|")), default=None)
    if last_row is None:
        lines = (TRACKER_HEADER + TRACKER_FOOTER).split("\n")
        last_row = max(i for i, l in enumerate(lines) if l.startswith("|"))
    lines[last_row + 1:last_row + 1] = rows
    body = "\n".join(lines)

    detail = "\n".join(blocks)
    anchor = body.find("## Outreach template")
    body = (body[:anchor] + detail.lstrip("\n") + "\n" + body[anchor:]
            if anchor != -1 else body.rstrip() + "\n" + detail)

    atomic_write(path, body)
    return len(todo), nxt, dropped


# ------------------------------------------------------------------- notify --
# Push new matches to a phone via ntfy.sh. The topic is effectively a password:
# anyone who knows it can read your job alerts, so it is generated random and
# kept in a gitignored file.

NTFY_FILE = os.path.join(HERE, ".ntfy_topic")


def ntfy_topic():
    t = os.environ.get("RADAR_NTFY_TOPIC")
    if t:
        return t.strip()
    if os.path.exists(NTFY_FILE):
        return open(NTFY_FILE).read().strip()
    return ""


def _ns():
    """notify_send, imported lazily.

    Lazy because job_radar is imported by discover.py, board_health.py,
    verify_tracked.py and inbox.py, and none of them push - making every one
    of them pay for an import they do not use would be gratuitous. It is also
    one less module that can break `import job_radar` if it is ever edited
    badly, which matters when five other tools depend on that import working.
    """
    if _ns.mod is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "notify_send", os.path.join(HERE, "notify_send.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _ns.mod = m
    return _ns.mod


_ns.mod = None


def notify(jobs, topic, limit=6):
    """One push per strong match, then a single roll-up for the rest."""
    if not topic or not jobs:
        return 0
    jobs = sorted(jobs, key=lambda j: -j["score"])
    sent, failed = 0, []
    for j in jobs[:limit]:
        prio = "urgent" if j["score"] >= 35 else "high" if j["score"] >= 25 else "default"
        tag = {"vendor": "handshake", "devops": "rocket"}.get(j["family"], "wrench")
        age = "" if j["age"] is None else (
            " · posted today" if j["age"] == 0 else f" · {j['age']}d old")
        body = (f"{j['company']} · {j['location'][:60]}{age}\n"
                f"matched: {', '.join(j['kw'][:6]) or '—'}"
                + (NO_JD_NOTE if j.get("no_jd") else ""))
        # Publish as JSON, not via HTTP headers. urllib encodes headers as
        # latin-1, so a single en-dash in a title killed the push outright:
        #   UnicodeEncodeError: 'latin-1' codec can't encode character '\u2013'
        #   - Software Engineer - MLOPS
        # Canadian titles are full of en-dashes and French accents
        # ("Specialiste DevOps"), so this was not an edge case - it was a
        # standing hole that dropped matching jobs with no push at all. A JSON
        # body is UTF-8 end to end and has no such limit.
        payload = {"title": f"[{j['score']}] {j['title'][:80]}",
                   "message": body,
                   "priority": {"urgent": 5, "high": 4, "default": 3}[prio],
                   "tags": [tag], "click": j["url"]}
        # Through notify_send, which retries and then QUEUES anything it still
        # cannot deliver. That matters most here of all the push sites: the
        # posting has already been claimed in `seen` by the time this runs, so
        # a dropped push is a job you never hear about again. Queued, it
        # arrives late instead of never.
        try:
            if _ns().send(payload, tp=topic, verbose=False):
                sent += 1
            else:
                raise RuntimeError("queued for later - ntfy unreachable")
        except Exception as e:
            # Never swallow this. A rate limit, a network drop or a bad topic
            # used to look exactly like "nothing matched" - the alerts simply
            # stopped and nothing said so. cron captures stdout, so a failure
            # here lands in the log where it can be seen.
            failed.append(f"{type(e).__name__}: {e} — {j['title'][:40]}")
    rest = jobs[limit:]
    if rest:
        body = "\n".join(f"[{j['score']}] {j['title'][:52]} — {j['company']}"
                          for j in rest[:14])
        try:
            if _ns().send({"title": f"+{len(rest)} more matches",
                           "message": body, "priority": 2, "tags": ["mag"]},
                          tp=topic, verbose=False):
                sent += 1
            else:
                raise RuntimeError("queued for later - ntfy unreachable")
        except Exception as e:
            failed.append(f"{type(e).__name__}: {e} — roll-up")
    if failed:
        print(f"  !! {len(failed)} notification(s) FAILED to send:")
        for f in failed[:5]:
            print(f"     {f}")
        if sent == 0:
            print("     every push failed - check ntfy.sh reachability and "
                  f"the topic in {NTFY_FILE}")
    return sent


# -------------------------------------------------------------------- state --

def db():
    # The fast lane and the full sweep can overlap, and the web app reads this
    # too. Wait for the writer instead of throwing "database is locked".
    c = sqlite3.connect(DB, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("CREATE TABLE IF NOT EXISTS seen("
              "url TEXT PRIMARY KEY, title TEXT, company TEXT, first_seen TEXT)")
    # Every URL returned by any board this run - not just the ones that matched.
    # A tracked job whose URL stops appearing here has been taken down, which is
    # how the web app knows to stop showing it.
    c.execute("CREATE TABLE IF NOT EXISTS live("
              "url TEXT PRIMARY KEY, last_seen TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS sweeps(ts TEXT)")
    # Remote postings filed abroad whose description was read and does not
    # open the role to Canada. Not `seen`: that table means "the radar showed
    # you this", and the mail lane says so to your face. This one only stops
    # the same description being fetched again on every sweep.
    c.execute("CREATE TABLE IF NOT EXISTS abroad_no("
              "url TEXT PRIMARY KEY, title TEXT, company TEXT, decided TEXT)")
    # Jobs the user deleted from the tracker. Without this the next sweep just
    # re-adds them, because dedupe only looks at URLs currently in the file.
    c.execute("CREATE TABLE IF NOT EXISTS dismissed("
              "url TEXT PRIMARY KEY, at TEXT)")
    # What each deleted job WAS. `dismissed` knows only the link, and LinkedIn
    # gives a repost a new one - see reposts.py.
    c.execute(DISMISSED_JOB_DDL)
    # Titles the TITLE GATE rejected that still look like infra work. Pure
    # diagnostics: nothing reads this table to make a decision. A table rather
    # than a log file because a full sweep re-rejects the same titles 26 times
    # a day and INSERT OR IGNORE deduplicates for free, exactly as `seen` does.
    c.execute("CREATE TABLE IF NOT EXISTS nearmiss("
              "url TEXT PRIMARY KEY, title TEXT, company TEXT, location TEXT, "
              "first_seen TEXT)")
    # The same idea for the OTHER pass-1 gate. A separate table rather than a
    # `kind` column on the one above, deliberately: adding a column would mean
    # an ALTER on a live file five processes share, and a schema that differs
    # between a migrated database and a freshly created one. The payloads also
    # genuinely differ - a location near-miss needs the bucket it was given,
    # and the fix it points at is a location regex, not a title rule.
    c.execute("CREATE TABLE IF NOT EXISTS nearmiss_loc("
              "url TEXT PRIMARY KEY, title TEXT, company TEXT, location TEXT, "
              "bucket TEXT, first_seen TEXT)")
    pending.ensure(c)
    reads.ensure(c)
    return c


def claimed_urls():
    """Every URL already in `seen`, for the pass-2 skip in main().

    Read-only, on its own short-lived connection, so the position and
    lifetime of main()'s write connection are unchanged - it is still opened
    after pass 2, where it has always been.

    Failure returns the EMPTY set, which is the safe direction: an empty set
    skips nothing, so the sweep does exactly what it did before this existed.
    A failed read costs requests, never correctness. A missing file or table
    is the normal state of a fresh install, not an error.
    """
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return set()
    try:
        return {u for (u,) in c.execute("SELECT url FROM seen")}
    except sqlite3.Error as e:
        print(f">> could not read `seen` ({e}); hydrating the whole shortlist",
              file=sys.stderr)
        return set()
    finally:
        c.close()


def decided_abroad(now=None):
    """URLs already read and found not open to Canada, still within the
    recheck window. Same contract as claimed_urls(): read-only, and any
    failure returns the empty set, which costs requests and nothing else."""
    now = now or datetime.now(timezone.utc)
    cut = (now - timedelta(days=ABROAD_RECHECK_DAYS)).isoformat(timespec="seconds")
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return set()
    try:
        return {u for (u,) in c.execute(
            "SELECT url FROM abroad_no WHERE decided >= ?", (cut,))}
    except sqlite3.Error:
        return set()
    finally:
        c.close()


# --------------------------------------------------------------------- main --

FAMILY_LABEL = {"devops": "DevOps/SRE", "adjacent": "Infra-adjacent",
                "vendor": "VENDOR SUPPORT"}

# Lowering --min-score should add depth, not noise. Bands keep the top of the
# list obvious no matter how wide the net is cast.
BANDS = [(25, "APPLY TODAY"), (15, "THIS WEEK"), (8, "WORTH A LOOK"),
         (-999, "LONG SHOT")]


def band_of(score):
    for floor, label in BANDS:
        if score >= floor:
            return label
    return "LONG SHOT"


def main():
    ap = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter, description=__doc__)
    ap.add_argument("--all", action="store_true", help="show all matches, not just new")
    ap.add_argument("--seed", action="store_true", help="record state, print nothing")
    ap.add_argument("--no-claim", action="store_true",
                    help="do not record postings in `seen` (for reporting runs)")
    ap.add_argument("--min-score", type=int, default=8)
    ap.add_argument("--max-age", type=int, default=30, help="skip reqs older than N days")
    ap.add_argument("--level", default="entry,mid,senior",
                    help="comma list of entry,mid,senior,exec,intern")
    ap.add_argument("--family", default="devops,adjacent,vendor",
                    help="comma list of devops,adjacent,vendor")
    ap.add_argument("--bucket", default="CA,CA-OPTION,NA-REMOTE,MULTI,GLOBAL",
                    help="comma list of CA,CA-OPTION,NA-REMOTE,MULTI,GLOBAL,US-ONLY,OTHER")
    ap.add_argument("--province", default="",
                    help="comma list of province codes e.g. AB,BC. Postings that "
                         "name no province (remote) are always kept")
    ap.add_argument("--md", help="also write a markdown digest here")
    ap.add_argument("--notify", action="store_true",
                    help="push new matches to your phone via ntfy")
    ap.add_argument("--notify-min-score", type=int, default=15)
    ap.add_argument("--track", action="store_true",
                    help="append shown postings to the application tracker")
    ap.add_argument("--track-file", default=TRACKER)
    ap.add_argument("--track-min-score", type=int, default=15,
                    help="only track postings at or above this score (default 15, matching --notify-min-score so nothing buzzes your phone without landing in the tracker)")
    ap.add_argument("--targets", default=TARGETS)
    ap.add_argument("--workers", type=int, default=24)
    a = ap.parse_args()

    levels = {x.strip() for x in a.level.split(",") if x.strip()}
    fams = {x.strip() for x in a.family.split(",") if x.strip()}
    buckets = {x.strip() for x in a.bucket.split(",") if x.strip()}
    provs = {x.strip().upper() for x in a.province.split(",") if x.strip()}

    tg = json.load(open(a.targets))
    VENDORS.update(x.lower() for x in tg.get("devops_vendors", []))

    # Platforms with no "all jobs" view are swept once per search term. Which
    # terms, and whether a platform needs the fan-out at all, is the adapter's
    # own business: adapters.expand() asks it.
    tasks = []
    paused, pause_problems = paused_sources(tg)
    paced, pace_problems = paced_sources(tg)
    retrying, retry_problems = retry_sources(tg)
    # Reporting runs claim nothing, so a board they read has not had its
    # postings filed: they neither record a read nor act on the record.
    recording = not (a.all or a.no_claim or a.seed)
    known_reads = reads.load(DB) if recording and retrying & set(paced) else {}
    pause_skipped, pace_skipped, retried = {}, {}, {}
    for src, fn in ADAPTERS.items():
        if src in paused:
            # Counted, not silently dropped: the footer prints how many boards
            # this cost so the number is never a mystery.
            pause_skipped[src] = len(tg.get(src, []))
            continue
        if src in paced:
            # Same contract as a pause: skipped, counted, and said out loud.
            # A pause is checked first because it is the stronger statement -
            # a platform that is both paused and paced is paused.
            # In a retry hour the boards not read in full last time get one
            # more try; the rest are skipped exactly as before.
            toks = tg.get(src, [])
            again = (reads.to_retry(known_reads, src, map(_board_name, toks))
                     if src in retrying else set())
            pace_skipped[src] = len(toks) - len(again)
            if not again:
                continue
            retried[src] = sorted(again)
            toks = [t for t in toks if _board_name(t) in again]
        else:
            toks = tg.get(src, [])
        for tok in toks:
            for task in adapters.expand(src, scoped(src, tok, tg)):
                tasks.append((src, task, fn))

    jobs, errors, failed = [], [], set()
    # host -> boards not asked because the host had asked for quiet.
    quiet = collections.Counter()
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(fn, tok): (src, tok) for src, tok, fn in tasks}
        for f in cf.as_completed(futs):
            src, tok = futs[f]
            label = tok["name"] if isinstance(tok, dict) else tok
            try:
                jobs.extend(f.result())
            except BackingOff as e:
                # Not an error line each: 201 Greenhouse boards behind one
                # request for quiet is one fact, and the footer says it once.
                quiet[e.host] += 1
                failed.add((src, label))
            except Exception as e:
                errors.append(f"{src}/{label}: {type(e).__name__} {e}")
                failed.add((src, label))

    # What each board on a paced platform gave us this run, written down with
    # the claims further on. See reads.py.
    read_now = {}
    for src in sorted({s for s, _, _ in tasks} & _paced_platforms(tg)
                      if recording else ()):
        names = sorted({_board_name(t) for s, t, _ in tasks if s == src})
        lost = {n for s, n in failed if s == src}
        read_now[src] = (
            reads.workday_outcomes(names, list(WD_READS), dict(WD_TERMS), lost)
            if src == "workday" else reads.plain_outcomes(names, lost))

    # The same posting arrives more than once: a Workday req matches several
    # keyword queries, and some boards list one req under several countries
    # sharing a single URL. Keeping the first occurrence silently dropped the
    # Canada-eligible variant - an MLabs SRE role was listed for UK, Poland,
    # Germany, Netherlands and Canada under one shortlink, and the UK entry won.
    # Merge the locations instead so the classifier sees every one of them.
    _byurl = {}
    for j in jobs:
        prev = _byurl.get(j["url"])
        if prev is None:
            _byurl[j["url"]] = j
            continue
        locs = [p.strip() for p in prev["location"].split(" / ") if p.strip()]
        if j["location"] and j["location"] not in locs:
            locs.append(j["location"])
            prev["location"] = " / ".join(locs)
        if len(j.get("blob", "")) > len(prev.get("blob", "")):
            prev["blob"] = j["blob"]
    jobs = list(_byurl.values())

    # Pass 1: cheap filters on title + location only.
    #
    # The near-miss log is collected HERE, and the position in this loop is the
    # whole reason it stays small: location is tested first, so a title only
    # reaches the gate once the posting is already somewhere you could work.
    # Collecting before the location test would mean logging tens of thousands
    # of US and EU titles a sweep; collecting after it leaves a list of rejects
    # that were otherwise eligible, which is the only list worth reading.
    # Full sweeps only - the fast lane runs 156 times a day over the same 100
    # boards and would add nothing but 156x the write volume.
    log_near = (a.targets == TARGETS)
    near = []
    near_loc = []
    shortlist = []
    veto_hits = {}
    for j in jobs:
        bucket, keep = classify_location(j["location"])
        # A remote posting filed abroad cannot be judged on its location: the
        # location says where the requisition lives, and whether someone in
        # Canada may take it is in the description. It goes through to pass 2
        # and is decided there. Only if the sweep wants NA-REMOTE at all.
        #
        # Two ways in: an adapter marked it (a scoped company's remote read),
        # or any board lists it as remote under a US address. Measured across
        # every board on 2026-12-19: 2,740 such postings, 37 past the title,
        # level and age rules below, one of them open to Canada. Remote
        # postings in other foreign countries and ones naming no country are
        # NOT included: 18 of the latter were read and none qualified.
        abroad = ((j.get("remote_abroad")
                   or (bucket == "US-ONLY" and REMOTE_RE.search(j["location"])))
                  and "NA-REMOTE" in buckets
                  and not (keep and bucket in buckets))
        if not abroad and (not keep or bucket not in buckets):
            # The location log is the mirror of the title log below, and it is
            # gated the same way: the posting must be one this sweep would
            # otherwise have SHOWN. Without the title test it would fill with
            # Fraud Operations Analysts in Toronto, which says nothing about
            # the location rules. The hint runs first because it is three
            # regexes against ~56,000 strings and rejects almost all of them,
            # so title_match only runs on the handful that survive.
            if log_near and near_miss_location(j["location"]):
                tier, fam = title_match(j["title"], j["company"])
                if (tier and fam in fams and level_of(j["title"]) in levels
                        and (j["age"] is None or j["age"] <= a.max_age)):
                    near_loc.append((j, bucket))
            continue
        tier, fam = title_match(j["title"], j["company"])
        if tier == 0:
            # Counted here and not inside title_match, which is pure and is
            # called from three other modules. The veto is the only gate
            # that removes a posting on a judgement rather than a fact, so
            # it is the one that has to report its own volume.
            v = vetoed(j["title"])
            # Only count it if a RULE would have admitted it. Otherwise the
            # line reports every "Sales Analyst" on every board and reads as
            # though the veto is eating the search.
            if v and title_match(j["title"], j["company"], veto=False)[0]:
                veto_hits[v] = veto_hits.get(v, 0) + 1
            # Same level and age tests the pipeline would have applied, so the
            # log holds postings that WOULD have been shown but for the title
            # rule - not every stale exec req on a Canadian board.
            if (log_near and near_miss(j["title"])
                    and level_of(j["title"]) in levels
                    and (j["age"] is None or j["age"] <= a.max_age)):
                near.append(j)
            continue
        if fam not in fams:
            continue
        if fam == "vendor" and bucket in NO_VENDOR_BUCKETS:
            continue
        if level_of(j["title"]) not in levels:
            continue
        if j["age"] is not None and j["age"] > a.max_age:
            continue
        if abroad:
            j["geo_pending"] = True
        j.update(bucket=bucket, tier=tier, family=fam,
                 provinces=sorted(provinces_of(j["location"])),
                 arrangement=arrangement(j["location"], j.get("blob", "")))
        shortlist.append(j)

    # Pass 2: fetch descriptions for the shortlist, then score properly.
    #
    # Counted HERE because `shortlist` is reassigned three times below - by the
    # hydrate map, the geography re-check and the age re-check - so by the time
    # the footer is written the pass-2 cost is no longer recoverable from it.
    #
    # These two numbers were the hole in the sweep report. `boards` counts
    # pass-1 fetch tasks and `scanned` counts what they returned, and between
    # `scanned` and `matched` there was nothing at all: the second request per
    # finalist was simply unmeasured. For the fast lane that is 520 list
    # requests a run against an unknown number of detail requests, 156 times a
    # day, which made "is the 429 from pass 1 or pass 2" unanswerable and any
    # description-caching decision a guess.
    n_shortlist = len(shortlist)

    # Pass 2 for a posting already in `seen` is work this sweep throws away.
    #
    # `show` is `hits if a.all else fresh`, and `fresh` is only what the
    # atomic claim actually INSERTED. A posting already in `seen` cannot be
    # fresh, so in the normal path its description was fetched and its score
    # computed for nothing - it reached the footer's `matched` count and
    # stopped there. Measured on 2026-10-29: the fast lane hydrated ~207
    # postings in each of 91 runs, about 18,900 descriptions, to find 7 new
    # ones. 78% of the fast lane's shortlist and 79% of the daily lane's were
    # already claimed.
    #
    # This is NOT a cache. Nothing is stored and nothing is reused, so nothing
    # can go stale: the sweep is declining to ask a question whose answer it
    # would have discarded. The claim inserts the same rows, `fresh` is
    # identical and `show` is byte-for-byte the same.
    #
    # --all is excluded because it reports every match rather than the new
    # ones, so it needs every score - that is the weekly fast.json rebuild,
    # and the one lane this cannot help.
    recurring = 0
    claimed = set()
    if not a.all:
        claimed = claimed_urls()
        if claimed:
            before_seen = len(shortlist)
            shortlist = [j for j in shortlist if j["url"] not in claimed]
            recurring = before_seen - len(shortlist)

    # A remote-abroad posting already read and found closed to Canada is not
    # fetched again until the recheck window passes.
    abroad_known = 0
    if any(j.get("geo_pending") for j in shortlist):
        known = decided_abroad()
        before_known = len(shortlist)
        shortlist = [j for j in shortlist
                     if not (j.get("geo_pending") and j["url"] in known)]
        abroad_known = before_known - len(shortlist)

    # Postings held because their description would not load (pending.py).
    # Reporting runs keep out of it: they claim nothing, so they must not
    # hold anything either.
    holding = not (a.all or a.no_claim or a.seed)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    held = pending.load(DB) if holding else {}
    let_go = set()                  # rows to delete from pending_jd
    if held:
        listed = {j["url"] for j in shortlist}
        for url, row in held.items():
            if url in claimed:
                let_go.add(url)     # another lane finished it
            elif (url not in listed and a.targets == TARGETS
                  and row["platform"] not in paused
                  and row["platform"] not in paced):
                # Only the full sweep revives, and only when the platform is
                # due: a held posting must not become a way round _cadence.
                # A stored record is data, and data can be wrong: a row
                # queued by hand on 2026-12-18 had no `bucket`, and the
                # KeyError it raised further down took the whole 19:07 sweep
                # with it. So a record that cannot be rebuilt is skipped and
                # said so - it stays queued, where pending.py and selftest
                # will flag it - and the location fields are derived again
                # here rather than trusted from the record.
                try:
                    j = pending.revive(row, started)
                    for k in ("title", "company", "location", "blob", "hyd"):
                        j[k]
                    j.setdefault("offices", [])
                    j["bucket"], j["geo_keep"] = classify_location(j["location"])
                    j["provinces"] = sorted(provinces_of(j["location"]))
                    j["arrangement"] = arrangement(j["location"], j["blob"])
                except Exception as e:
                    print(f">> held posting has an unreadable record, skipped "
                          f"({type(e).__name__}: {e}): {url}")
                    continue
                tier, fam = title_match(j["title"], j["company"])
                if not tier or fam not in fams \
                        or level_of(j["title"]) not in levels:
                    print(f">> no longer matches the title rules, letting go: "
                          f"{j['title']} - {j['company']}")
                    let_go.add(url)
                    continue
                j.update(tier=tier, family=fam)
                shortlist.append(j)
        for j in shortlist:
            if j["url"] in held:
                j["held_days"] = pending.held_days(held[j["url"]], started)

    n_hydrated = sum(1 for j in shortlist if will_hydrate(j))
    with cf.ThreadPoolExecutor(a.workers) as ex:
        shortlist = list(ex.map(hydrate, shortlist))
    let_go |= {j["url"] for j in shortlist
               if j["url"] in held and not j.get("no_jd")}
    # A posting that has been withdrawn while it waited. Claimed so that a
    # stale listing cannot start the wait again, and named in the digest.
    closed = [j for j in shortlist if j.get("closed") and holding
              and (j.get("revived")
                   or pending.due(held.get(j["url"]), started))]
    if closed:
        gone = {j["url"] for j in closed}
        shortlist = [j for j in shortlist if j["url"] not in gone]
        let_go |= gone

    # Remote postings filed abroad, now that the description is in hand. Open
    # to Canada -> NA-REMOTE. Not -> dropped by the re-check below, counted,
    # and remembered so it is not fetched again tomorrow. One whose
    # description would not load is neither: nothing was read, so nothing is
    # remembered and the next sweep asks again.
    abroad_no, abroad_unread = [], 0
    for j in shortlist:
        if not j.pop("geo_pending", False):
            continue
        if CANADA_ELIGIBLE.search(j.get("blob") or ""):
            j["bucket"], j["geo_keep"] = "NA-REMOTE", True
            j["arrangement"] = j.get("arrangement") or "remote"
        else:
            j["geo_keep"] = False
            if j.get("no_jd"):
                abroad_unread += 1
            else:
                abroad_no.append(j)

    # Rows that arrived as "N Locations" only have a real location after hydrate,
    # so the geography filter is re-applied to the corrected value. Everything
    # else keeps the verdict pass 1 already reached (geo_keep defaults True).
    before_geo = len(shortlist)
    shortlist = [j for j in shortlist
                 if j.get("geo_keep", True) and j["bucket"] in buckets
                 and not (j["family"] == "vendor"
                          and j["bucket"] in NO_VENDOR_BUCKETS)]
    dropped_geo = before_geo - len(shortlist) - len(abroad_no) - abroad_unread

    # --max-age again, now that hydrate may have supplied the date.
    #
    # Pass 1 reads `if j["age"] is not None and ...`, so a board that omits the
    # date sails through the cap entirely - "unknown" is not "too old", and it
    # must not be, or every undated posting would be discarded. The cost showed
    # up in the tracker on 2026-10-28: 29 rows filed in three days whose
    # postings turned out to be 22 to 274 days old, Accenture at 92-93 days and
    # Nasdaq at 231, all of them through this hole. The date was available by
    # then - hydrate had read it - and nothing looked at it again.
    before_age = len(shortlist)
    shortlist = [j for j in shortlist
                 if j["age"] is None
                 # The cap asks whether it was fresh when FOUND, so days
                 # spent waiting for a description do not count against it.
                 or j["age"] <= a.max_age + j.get("held_days", 0)]
    dropped_age = before_age - len(shortlist)

    if provs:
        # Keep the wanted provinces, plus anything naming no province at all -
        # those are remote or unclear, never "definitely somewhere else".
        shortlist = [j for j in shortlist
                     if not j["provinces"] or (set(j["provinces"]) & provs)]

    hits = []
    waiting = []
    for j in shortlist:
        s, kw, lvl = score(j["title"], j["company"], j["tier"], j["family"], j["blob"])
        if s < a.min_score:
            if j["url"] in held:
                let_go.add(j["url"])    # a rule change put it below the floor
            continue
        j.update(score=s, kw=kw, level=lvl)
        if holding and j.get("no_jd") and s < a.track_min_score:
            # Over the line on its title alone goes straight out, labelled.
            # Under it, the score means nothing yet: wait, then file anyway.
            if not pending.due(held.get(j["url"]), started):
                waiting.append(j)
                continue
            j["force"] = True
        hits.append(j)

    conn = db()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Record liveness for everything scanned, and stamp the sweep. Only a full
    # sweep (no --targets override) is authoritative about what is still up.
    if a.targets == TARGETS:
        # Its own transaction, separate from the seen claims below. These two
        # writes have different consequences: losing the liveness stamp costs
        # one cycle of prune_live accuracy, while losing the seen claims means
        # either no notification or a duplicate one. Keeping them apart means a
        # blocked bulk write cannot take the claims down with it.
        def _live():
            conn.executemany(
                "INSERT INTO live(url,last_seen) VALUES(?,?) "
                "ON CONFLICT(url) DO UPDATE SET last_seen=excluded.last_seen",
                [(j["url"], now) for j in jobs])
            conn.execute("INSERT INTO sweeps(ts) VALUES(?)", (now,))
            conn.execute("DELETE FROM sweeps WHERE ts NOT IN "
                         "(SELECT ts FROM sweeps ORDER BY ts DESC LIMIT 50)")
        db_write(conn, _live, label="live/sweeps stamp")
    # Claiming a posting must be atomic. The fast lane and the full sweep can
    # run in the same minute; when both read `seen` before either wrote, they
    # each decided the same job was new and both pushed a notification. Insert
    # first and let the row count decide - only the writer that actually
    # inserted owns it.
    fresh = []

    # A reporting run must not touch notification state. `--all` claims every
    # match it shows, which is right for a normal sweep and wrong for a sweep
    # whose only purpose is to produce a digest - the weekly fast.json refresh
    # is exactly that. Without this flag the refresh would silently consume
    # whatever was new that morning (the trap the README warns about: "--all
    # without --track consumes postings into seen, so cron will never notify
    # you about them again"), and adding --notify instead is worse, because
    # notify() reads `show`, which under --all is every match - 181 of 213 on
    # a measured sweep, all pushed to the phone at once.
    if a.no_claim:
        print(">> --no-claim: not recording anything in `seen`", file=sys.stderr)
        a.notify = a.track = False

    def _claim():
        fresh.clear()
        for j in hits:
            cur = conn.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?,?)",
                               (j["url"], j["title"], j["company"], now))
            if cur.rowcount:
                fresh.append(j)
        # Same transaction as the claims, so a posting is always in exactly
        # one of the two tables and a rollback undoes both.
        for j in waiting:
            pending.hold(conn, j, now)
        for j in closed:
            conn.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?,?)",
                         (j["url"], j["title"], j["company"], now))
        pending.release(conn, let_go | {j["url"] for j in hits})
        for j in abroad_no:
            conn.execute("INSERT OR REPLACE INTO abroad_no VALUES(?,?,?,?)",
                         (j["url"], j["title"], j["company"], now))
        # With the claims, not before them: "read in full" has to mean the
        # postings were filed, or a retry is skipped for a board whose jobs
        # were lost when this transaction rolled back.
        for src, outcomes in read_now.items():
            reads.record(conn, src, outcomes, now)
    # fresh is rebuilt from scratch on each attempt: a retry re-runs the
    # INSERTs after a rollback, so appending without clearing would count a
    # posting twice and notify twice.
    if a.no_claim:
        fresh = []
    elif not db_write(conn, _claim, label="seen claim"):
        # The fetching is already done and the matches are real, so the digest
        # is still worth printing - but nothing was claimed, so suppress
        # notify/track rather than push alerts this run cannot dedupe. The next
        # sweep claims them properly.
        print(">> database stayed locked: showing results but NOT notifying "
              "or tracking this run (the next sweep will)", file=sys.stderr)
        fresh = []
        a.notify = a.track = False

    # Diagnostics, so it goes LAST and its failure is survivable: a separate
    # transaction after the claim, never before it. If this blocked and took
    # the claim with it, a review log would be costing real notifications -
    # exactly the trade this feature must not make. db_write returns False on
    # a lock rather than raising, and nothing downstream reads `near`.
    if near:
        def _near():
            conn.executemany(
                "INSERT OR IGNORE INTO nearmiss VALUES(?,?,?,?,?)",
                [(j["url"], j["title"], j["company"], j["location"], now)
                 for j in near])
        db_write(conn, _near, label="near-miss log")
    if near_loc:
        def _near_loc():
            conn.executemany(
                "INSERT OR IGNORE INTO nearmiss_loc VALUES(?,?,?,?,?,?)",
                [(j["url"], j["title"], j["company"], j["location"], b, now)
                 for j, b in near_loc])
        db_write(conn, _near_loc, label="near-miss location log")

    if a.seed:
        print(f"Seeded {len(hits)} postings into {DB}.\n"
              f"From now on, a plain `python3 job_radar.py` shows only NEW ones.")
        return

    show = sorted(hits if a.all else fresh,
                  key=lambda j: (-j["score"], j["age"] if j["age"] is not None else 99))

    tally = {}
    for j in show:
        tally[band_of(j["score"])] = tally.get(band_of(j["score"]), 0) + 1
    headline = " · ".join(f"**{tally[b]}** {b.lower()}" for _, b in BANDS
                          if b in tally) or "nothing"
    L = [f"# Job Radar — {'ALL MATCHES' if a.all else 'NEW SINCE LAST RUN'} — {now[:16]}Z",
         f"### {headline}",
         f"_{len(show)} shown · {len(hits)} matched · {len(jobs)} scanned · "
         f"{len(tasks)} boards · {n_shortlist} shortlisted · "
         f"{n_hydrated} hydrated · levels={a.level} · families={a.family}"
         # `matched` counts NEW matches once the seen-skip is on, so the
         # signal that used to live in it - "are the boards still producing"
         # - moves here. Both are reported rather than one replacing the
         # other, because a sudden fall in `recurring` means boards went
         # quiet while a fall in `matched` only means a slow day.
         + (f" · {recurring} recurring" if recurring else "")
         + (f" · {len(waiting)} waiting for a description" if waiting else "")
         # Worth showing: these are rows that looked like candidates until their
         # real cities were resolved, so a sudden jump means a board started
         # collapsing its locations rather than that the search got narrower.
         + (f" · {dropped_geo} dropped once \"N Locations\" resolved"
            if dropped_geo else "")
         + (f" · {len(abroad_no)} remote abroad, not open to Canada"
            if abroad_no else "")
         + (f" · {abroad_unread} remote abroad, description unread"
            if abroad_unread else "")
         + (f" · {abroad_known} remote abroad, already checked"
            if abroad_known else "")
         + (f" · {dropped_age} dropped once the posting date arrived"
            if dropped_age else "")
         # The title gate finally reporting itself. Not a count of mistakes -
         # a count of rejects worth a human glance, read with `nearmiss.py`.
         + (f" · {len(near)} near-miss titles logged" if near else "")
         + (f" · {len(near_loc)} near-miss locations logged"
            if near_loc else "")
         # The veto saying what it took. Zero groups print nothing, so a
         # quiet sweep stays quiet, but a group that suddenly doubles is
         # visible in the same line that reports everything else.
         + "".join(f" · {n} vetoed: {name}"
                   for name, n in sorted(veto_hits.items())) + "_", ""]

    by_fam = {}
    for j in show:
        by_fam.setdefault(j["family"], []).append(j)
    for fam in ("vendor", "devops", "adjacent"):
        group = by_fam.get(fam)
        if not group:
            continue
        counts = {}
        for j in group:
            counts[band_of(j["score"])] = counts.get(band_of(j["score"]), 0) + 1
        tally = " · ".join(f"{n} {b.lower()}" for _, b in BANDS
                           if (n := counts.get(b)))
        L += ["---", f"## {FAMILY_LABEL[fam]}  ({len(group)})", f"_{tally}_", ""]
        current_band = None
        for j in group:
            b = band_of(j["score"])
            if b != current_band:
                current_band = b
                L += [f"**— {b} —**", ""]
            if j["age"] is None:
                # SuccessFactors does not expose a real posting date; show the
                # SEO reference date for what it is instead of inventing an age.
                age = (f"age unknown (ref {j['updated']})" if j.get("updated")
                       else "age unknown")
            else:
                age = "**TODAY**" if j["age"] == 0 else f"{j['age']}d"
            loc = j["location"] if len(j["location"]) <= 80 else j["location"][:77] + "..."
            tags = [j["bucket"], j["level"]]
            if j.get("provinces"):
                tags.append("/".join(j["provinces"]))
            if j.get("arrangement"):
                tags.append(j["arrangement"])
            tagstr = " · ".join("`%s`" % t for t in tags)
            L += [f"### [{j['score']}] {j['title']}",
                  f"- **{j['company']}** · {loc}",
                  f"- {tagstr} · posted {age}",
                  f"- {j['url']}",
                  f"- matched: {', '.join(j['kw']) or '—'}"]
            if j.get("no_jd"):
                L.append("- ⚠️ description unavailable, score is title only")
            for warn in (office_mismatch(j), offshore_marker(j)):
                if warn:
                    L.append(f"- ⚠️ {warn}")
            L.append("")

    if not show:
        L.append("_Nothing new. Try `--all`, or lower `--min-score`._")
    if waiting:
        L += ["---", "**Description would not load — held and retried, filed "
                     "anyway after a day:**"] + \
             [f"- {j['title']} — {j['company']}" for j in waiting]
    if closed:
        L += ["---", "**Closed before a description could be read:**"] + \
             [f"- {j['title']} — {j['company']}" for j in closed]
    if pause_skipped:
        L += ["---", "**Platforms paused — these boards were NOT polled:**"] + \
             [f"- {src}: {pause_skipped[src]} boards, until {paused[src]}"
              for src in sorted(pause_skipped)]
    if pause_problems:
        L += ["---", "**`_paused` is malformed — the platforms below are being "
                     "polled normally:**"] + [f"- ⚠️ {p}" for p in pause_problems]
    if pace_skipped:
        L += ["---", "**Platforms on a reduced cadence — not polled this "
                     "run:**"] + \
             [f"- {src}: {pace_skipped[src]} boards, {paced[src]}"
              for src in sorted(pace_skipped)]
    if pace_problems:
        L += ["---", "**`_cadence` is malformed — the platforms below are "
                     "being polled every run:**"] + \
             [f"- ⚠️ {p}" for p in pace_problems]
    if retried:
        L += ["---", "**Retried — boards not read in full at their last "
                     "attempt:**"]
        for src in sorted(retried):
            got = collections.Counter(
                what for what, _ in read_now.get(src, {}).values())
            L.append(f"- {src}: {len(retried[src])} boards — "
                     f"{got[reads.FULL]} now read in full, "
                     f"{got[reads.PART]} in part, "
                     f"{got[reads.REFUSED]} refused again")
    if retry_problems:
        L += ["---", "**`retry_hours` is malformed — no board is being "
                     "retried:**"] + [f"- ⚠️ {p}" for p in retry_problems]
    L += slow_down_lines(fetchcore.backing_off(), quiet)
    L += unchanged_lines(fetchcore.COND)
    if errors:
        # A bot challenge and a dead token are the same string to the eye -
        # "HTTPError" - and they need OPPOSITE remedies. board_health has
        # split them since 2026-11-21; this footer had not, so every
        # challenged Workday tenant was being filed under "dead boards" with
        # an instruction to re-point or prune it. Following that advice would
        # have deleted 40-odd working boards.
        dead, challenged, slowed = split_errors(errors)
        if slowed:
            L += ["---", "**Refused with HTTP 429 — live boards, asked too "
                         "often. Do NOT prune:**"] + [f"- {e}" for e in slowed]
        if dead:
            L += ["---", "**Dead boards — run `discover.py --verify --add`:**"] + \
                 [f"- {e}" for e in dead]
        if challenged:
            L += ["---", f"**{len(challenged)} boards served a BOT CHALLENGE "
                         f"(`{CF_MITIGATED}`) — the tokens are "
                         f"fine. Do NOT prune and do NOT re-pace; pacing "
                         f"cannot clear a challenge:**"] + \
                 [f"- {e}" for e in challenged]
    if WD_READS:
        # How each Workday tenant was read. Worth a line in every footer
        # because the choice is made per tenant from what the tenant says at
        # request time - whether the full board fits, whether it answers at
        # all - so it cannot be read off the config, and a quiet slide from
        # "full" back to "keywords" across the board is the signature of the
        # Cloudflare challenge spreading.
        full = sorted(n for n, how, _ in WD_READS if how == "full")
        fell = sorted((n, why) for n, how, why in WD_READS if how != "full")
        L += ["---", f"**Workday: {len(full)} of {len(WD_READS)} tenants read "
                     f"in full, {len(fell)} fell back to keyword terms.**"]
        if fell:
            why_counts = collections.Counter(w for _, w in fell)
            L += [f"- {n}× {w}" for w, n in why_counts.most_common()]
    if WD_TRUNCATED:
        L += ["---", "**Workday queries truncated — postings were not read. "
                     "Give the target a higher `max_pages` if the term is "
                     "selective there:**"] + \
             [f"- {w}" for w in sorted(WD_TRUNCATED)]

    out = "\n".join(L)
    print(out)
    if a.md:
        open(a.md, "w").write(out + "\n")

    if a.notify:
        topic = ntfy_topic()
        if not topic:
            print("\n>> --notify needs a topic: write one to radar/.ntfy_topic "
                  "or set RADAR_NTFY_TOPIC")
        else:
            worth = [j for j in show
                     if j["score"] >= a.notify_min_score or j.get("force")]
            n = notify(worth, topic)
            if n:
                print(f"\n>> pushed {n} notification(s) to ntfy topic {topic[:6]}…")
            elif worth:
                print(f"\n>> WARNING: {len(worth)} job(s) matched but NO "
                      "notification was delivered")

    track_failed = False
    if a.track:
        # Guarded, and with a far longer timeout than the 15s default. Five
        # processes write applications.md - both poller lanes, inbox.py,
        # rescore.py and the web app - and an uncaught TimeoutError here killed
        # the sweep AFTER notify() had already pushed. That is the precise
        # shape of "jobs in my phone alerts that I cannot find in the web app":
        # the alert goes out, the process dies, the row is never written, and
        # the posting is already claimed in `seen` so no later sweep retries
        # it. The lock is only ever held for a single read-modify-write, so 60s
        # is generous rather than slow.
        try:
            with FileLock(timeout=60):
                n, _, dup = append_to_tracker(show, a.track_file,
                                              a.track_min_score)
            for j, row in dup:
                print(f"   not tracked: {j['title']} at "
                      f"{pretty_company(j['company'])} - already row #{row} "
                      f"under a different source")
        except TimeoutError as e:
            track_failed = True
            n = 0
            print(f"\n>> WARNING: could not lock the tracker ({e}). "
                  f"{len([j for j in show if j['score'] >= a.track_min_score or j.get('force')])} "
                  f"posting(s) were NOT written to applications.md"
                  + (" and notifications for them have already been sent."
                     if a.notify else "."), file=sys.stderr)
        rel = os.path.relpath(a.track_file, os.getcwd())
        if rel.count("..") > 1:
            rel = a.track_file
        if n:
            print(f"\n>> Tracked {n} new posting(s) (score >= {a.track_min_score}) "
                  f"in {rel}")
        else:
            print(f"\n>> Nothing new to track (score >= {a.track_min_score}); "
                  f"{rel} already covers what was shown.")
    # Non-zero so cronwrap.sh alerts. A sweep that notified but could not
    # record is a real incident, not a cosmetic warning, and returning 0 here
    # would make it invisible to every check downstream.
    return 1 if track_failed else 0


def share_http_state():
    """Let every lane share what the hosts have told us.

    Called from the command line only, never from main(): a test that drives
    main() with fake adapters must not be able to write a wait or a cached
    body where the real lanes will read it.
    """
    fetchcore.share_backoff(BACKOFF_FILE)
    fetchcore.use_cache(HTTP_CACHE)
    fetchcore.prune_cache()


if __name__ == "__main__":
    share_http_state()
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        sys.exit(130)
