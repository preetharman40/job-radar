#!/usr/bin/env python3
"""
selftest.py - after changing anything, does the whole system still work?

Run it after every edit, and before every commit (the git pre-commit hook does
this for you):

    python3 selftest.py            # all checks
    python3 selftest.py --quick    # skip the network smoke tests
    python3 selftest.py --verbose  # show output of failing checks

Why it exists: on 2026-10-27 a single non-atomic edit to cronwrap.sh was exec'd
half-written by a cron lane and killed that run, and because the broken file
WAS cronwrap, nothing reported it. Separately, a stray `rc` type confusion and
an over-anchored regex each shipped and ran before being noticed. Every one of
those would have been caught in seconds by a check that simply ran the thing.

Four tiers, cheapest first, and it stops at nothing - a failure in tier 1 does
not prevent tier 3 from running, because when something is broken you want the
whole picture, not the first symptom.

  1 STATIC   every script parses, every cron path exists, config files are
             valid, no secret is tracked by git
  2 SERVICE  cron and both systemd units are active, the web app answers
  3 DATA     the database passes integrity_check, the board lists are sane
  4 SMOKE    each entry point actually RUNS - including a one-board sweep
             through the real pipeline, with --no-claim so it cannot touch
             notification state

Exit status is the number of failed checks, so `selftest.py && git commit`
works. Standard library only.
"""
import argparse
import collections
import tempfile
import copy
import ast
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sqlite3
import sys
from datetime import datetime, timezone
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RESULTS = []


def check(tier, name):
    """Decorator: register a check. It returns (ok, detail)."""
    def wrap(fn):
        RESULTS.append((tier, name, fn))
        return fn
    return wrap


def sh(*cmd, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True,
                       timeout=kw.get("timeout", 120), cwd=kw.get("cwd", HERE))
    return p.returncode, (p.stdout + p.stderr)


# ----------------------------------------------------------------- 1 STATIC --

@check(1, "every python file parses")
def _py():
    bad = []
    files = sorted(glob.glob(os.path.join(HERE, "*.py")) +
                   glob.glob(os.path.join(HERE, "adapters", "*.py")))
    for f in files:
        try:
            compile(open(f).read(), f, "exec")
        except SyntaxError as e:
            bad.append(f"{os.path.relpath(f, HERE)}:{e.lineno} {e.msg}")
    return not bad, f"{len(files)} files" if not bad else "; ".join(bad)


@check(1, "every shell script parses")
def _sh():
    bad = []
    files = sorted(glob.glob(os.path.join(HERE, "*.sh")))
    for f in files:
        rc, out = sh("bash", "-n", f)
        if rc:
            bad.append(f"{os.path.basename(f)}: {out.strip()[:80]}")
    return not bad, f"{len(files)} files" if not bad else "; ".join(bad)


@check(1, "every cron command exists and is executable")
def _cron_paths():
    rc, out = sh("crontab", "-l")
    if rc:
        return False, "cannot read crontab"
    bad, seen = [], set()
    for p in re.findall(r"/home/\S+?\.(?:sh|py)", out):
        if p in seen:
            continue
        seen.add(p)
        if not os.path.isfile(p):
            bad.append(f"missing {p}")
        elif not os.access(p, os.X_OK):
            bad.append(f"not executable {p}")
    return not bad, f"{len(seen)} commands" if not bad else "; ".join(bad)


@check(1, "crontab still holds every expected lane")
def _cron_lanes():
    want = {"fast", "daily", "verify", "health", "inbox", "backup",
            "ratecheck", "prune", "refresh", "logrotate"}
    rc, out = sh("crontab", "-l")
    have = set(re.findall(r"cronwrap\.sh (\w+)", out))
    missing = want - have
    return not missing, (f"{len(have)} wrapped" if not missing
                         else f"MISSING: {sorted(missing)}")


@check(1, "json config files are valid")
def _json():
    bad = []
    files = ["targets.json", "fast.json",
             os.path.join("rules", "titles.json"),
             os.path.join("rules", "skills.json")]
    for f in files:
        try:
            with open(os.path.join(HERE, f)) as fh:
                json.load(fh)
        except Exception as e:
            bad.append(f"{f}: {e}")
    return not bad, f"{len(files)} files" if not bad else "; ".join(bad)


@check(1, "the rule loaders still refuse bad tuning data")
def _rule_guards():
    """rules/*.json is edited by hand, and a bad edit there must not reach a
    sweep. The quiet failures are the dangerous ones: a truncated titles.json
    makes every title tier 0, so a sweep reads 56,000 postings, matches none,
    prints "Nothing new" and exits 0; a skill group with no surface forms
    compiles to re.compile(""), which matches every JD and scores that skill
    on all of them.

    Mutates copies in a temp directory and points RULES_DIR at them, so the
    real files are never touched. Reaches for the private loaders on purpose -
    this file is the one place that is allowed to, and the loaders are what is
    under test."""
    sys.path.insert(0, HERE)
    try:
        import job_radar as jr
    except Exception as e:
        return False, f"cannot import job_radar: {type(e).__name__}: {e}"

    real = {n: json.load(open(os.path.join(HERE, "rules", n)))
            for n in ("titles.json", "skills.json")}
    CASES = [
        ("titles truncated", "titles.json",
         lambda d: d.update(rules=d["rules"][:3])),
        ("title regex broken", "titles.json",
         lambda d: d["rules"][0].update(re="a(b")),
        ("title field missing", "titles.json",
         lambda d: d["rules"][0].pop("tier")),
        ("skills truncated", "skills.json",
         lambda d: d.update(groups=d["groups"][:4])),
        ("skill form duplicated", "skills.json",
         lambda d: d["groups"][5]["forms"].append(d["groups"][6]["forms"][0])),
        ("skill weight invalid", "skills.json",
         lambda d: d["groups"][0].update(weight=9)),
        ("skill has no forms", "skills.json",
         lambda d: d["groups"][0].update(forms=[])),
        # The veto is the one rule that can LOWER a tier, and both halves fail
        # unbounded: an empty subject matches every title, so the sweep goes
        # blind while exiting 0; an empty rescue matches everything, which
        # disables the veto while looking like it works.
        ("title veto subject emptied", "titles.json",
         lambda d: d["veto"]["groups"][0].update(subject="")),
        ("title veto rescue emptied", "titles.json",
         lambda d: d["veto"]["groups"][0].update(rescue="")),
        ("title veto regex broken", "titles.json",
         lambda d: d["veto"]["groups"][0].update(subject="a(b" + "x" * 50)),
        ("title veto section missing", "titles.json",
         lambda d: d.pop("veto")),
        # The veto became a LIST of groups on 2026-10-31, which added three
        # ways to break it that a single-group file could not express.
        ("title veto groups emptied", "titles.json",
         lambda d: d["veto"].update(groups=[])),
        ("title veto groups not a list", "titles.json",
         lambda d: d["veto"].update(groups={"name": "x"})),
        ("title veto group unnamed", "titles.json",
         lambda d: d["veto"]["groups"][0].pop("name")),
        # The failure a length floor could never catch and a canary does: a
        # subject broad enough to swallow the search itself. This is what an
        # over-eager hand edit looks like - not an empty pattern, a plausible
        # one. "engineer" would veto every title the tool exists to find.
        ("title veto subject swallows the search", "titles.json",
         lambda d: d["veto"]["groups"][0].update(subject=r"\bengineer\b")),
        # And the mirror: a rescue so broad it silently disables its group.
        ("title veto rescue rescues anything", "titles.json",
         lambda d: d["veto"]["groups"][0].update(rescue=r"\w+")),
    ]
    keep, missed = jr.RULES_DIR, []
    try:
        for label, fname, mutate in CASES:
            with tempfile.TemporaryDirectory() as tmp:
                for n, d in real.items():
                    body = copy.deepcopy(d)
                    if n == fname:
                        mutate(body)
                    with open(os.path.join(tmp, n), "w") as fh:
                        json.dump(body, fh)
                jr.RULES_DIR = tmp
                try:
                    jr._title_rules()
                    jr._skill_groups()
                    jr._title_veto()
                    missed.append(label)
                except RuntimeError:
                    pass
                except Exception as e:
                    missed.append(f"{label} (raised {type(e).__name__}, "
                                  f"not RuntimeError)")
        # and the files really do load when they are not sabotaged
        jr.RULES_DIR = keep
        if len(jr._title_rules()) < 20 or len(jr._skill_groups()) < 50:
            missed.append("the real rule files no longer load")
        groups = {name: (subj, resc) for name, subj, resc in jr._title_veto()}
        for name, vetoed, spared in (
                ("civil-infrastructure", "Wastewater Infrastructure Specialist",
                 "Cloud Infrastructure Specialist"),
                ("business-function", "Finance Systems Analyst",
                 "Salesforce DevOps Engineer"),
                ("support-analyst", "IT Operations Analyst II",
                 "Cloud Operations Analyst")):
            if name not in groups:
                missed.append(f"veto group {name!r} has gone")
                continue
            subject, rescue = groups[name]
            # One title the group must take and one it must leave: a group
            # that stopped firing and a group that eats everything both look
            # like "loads fine" from here otherwise.
            if not (subject.search(vetoed) and not rescue.search(vetoed)):
                missed.append(f"veto group {name!r} no longer vetoes "
                              f"{vetoed!r}")
            if subject.search(spared) and not rescue.search(spared):
                missed.append(f"veto group {name!r} now vetoes {spared!r}")
    finally:
        jr.RULES_DIR = keep
    return not missed, (f"{len(CASES)} bad-data cases all refused"
                        if not missed else
                        "accepted bad data: " + "; ".join(missed))


@check(1, "logrotate config is valid")
def _logrotate():
    conf = os.path.join(HERE, "logrotate.conf")
    state = "/tmp/.selftest-lr.state"
    rc, out = sh("/usr/sbin/logrotate", "--debug", "--state", state, conf)
    errs = [l for l in out.splitlines() if l.startswith("error:")]
    for p in (state,):
        if os.path.exists(p):
            os.remove(p)
    if errs:
        return False, "; ".join(errs)
    # Valid syntax is not the same as valid HERE. logrotate takes absolute
    # paths and has no variables, so the committed file names one machine's
    # directory; in any other clone the globs match nothing and logrotate
    # exits 0 having rotated nothing. That is a silent failure of exactly the
    # kind the rotation exists to prevent, and it passes a syntax check, so
    # assert the stanzas name THIS checkout.
    stanzas = re.findall(r"^(/\S+)\s*\{", open(conf).read(), re.M)
    wrong = [p for p in stanzas if os.path.dirname(p) != HERE]
    if wrong:
        return False, (f"{len(wrong)} stanza(s) point elsewhere "
                       f"({os.path.dirname(wrong[0])}) - run ./mklogrotate.sh")
    return True, f"no errors, {len(stanzas)} stanzas rotate this checkout"


@check(1, "unit tests for the pure functions")
def _units():
    """Tier 1 because they are instant (~0.05s) and because they catch the
    class of bug selftest's own smoke tests cannot: a sweep that completes
    happily while classify_location has quietly changed its mind."""
    rc, out = sh(sys.executable, "-m", "unittest", "test_pure", timeout=120)
    if rc == 0:
        n = re.search(r"Ran (\d+) tests", out)
        return True, f"{n.group(1) if n else '?'} tests pass"
    fails = [l for l in out.splitlines() if l.startswith(("FAIL:", "ERROR:"))]
    return False, "; ".join(fails[:3]) or out.strip()[-120:]


@check(1, "module boundaries: every cross-module read is a declared name")
def _interface():
    """Three modules declare a public surface - job_radar, fetchcore and
    adapters - and every other script reads only from those lists.

    Before this existed, nine scripts reached for privates: jr._req,
    jr.SF_TILE, jr._ashby_wait, jr._SCRIPT. That is how the adapter extraction
    nearly broke discover.py silently, so the rule is checked rather than
    documented. hasattr() is not enough: a name that happens to exist but is
    not in __all__ is a reach-in that works today and moves tomorrow.

    Read with ast, not grep - a regex for `job_radar.X` also matches the
    string "job_radar.py" in a comment, and the import aliases have to be
    resolved per file anyway."""
    sys.path.insert(0, HERE)
    try:
        import adapters
        import fetchcore
        import job_radar
        import logq
    except Exception as e:
        return False, f"cannot import: {type(e).__name__}: {e}"

    problems = []
    # The layering only holds if it is one-way. An adapter that imports
    # job_radar makes the package circular and pointless.
    for f in sorted(glob.glob(os.path.join(HERE, "adapters", "*.py"))):
        if re.search(r"^\s*(?:import|from)\s+job_radar\b", open(f).read(), re.M):
            problems.append(f"adapters/{os.path.basename(f)} imports job_radar")

    targets = json.load(open(job_radar.TARGETS))
    # keys starting with _ are the per-platform notes kept in targets.json
    platforms = {k for k in targets
                 if k != "devops_vendors" and not k.startswith("_")}
    if platforms - set(adapters.ADAPTERS):
        problems.append(f"targets.json has no adapter for "
                        f"{sorted(platforms - set(adapters.ADAPTERS))}")

    WATCHED = {"job_radar": job_radar, "fetchcore": fetchcore,
               "adapters": adapters, "logq": logq}
    # The tailor tool is a separate checkout that reads job_radar, so its two
    # entry points are scanned by the same boundary rule. It used to be named
    # by absolute path, which meant this check silently scanned nothing on any
    # machine but the author's. Derived from HERE instead, and overridable, so
    # a clone that has the sibling gets the check and one that does not simply
    # scans fewer files - the loop below already skips a path that is absent.
    tailor = os.environ.get(
        "RADAR_TAILOR_DIR",
        os.path.normpath(os.path.join(HERE, "..", "..", "tailor")))
    files = sorted(glob.glob(os.path.join(HERE, "*.py")) +
                   [os.path.join(tailor, "gaps.py"),
                    os.path.join(tailor, "tailor.py")])
    # job_radar and fetchcore define their own surfaces, and this checker has
    # to read __all__ and _MODULES to do the checking, so all three would flag
    # themselves.
    reads = 0
    for f in files:
        if os.path.basename(f) in ("job_radar.py", "fetchcore.py",
                                   "selftest.py") or not os.path.exists(f):
            continue
        name = os.path.basename(f)
        tree = ast.parse(open(f).read())

        # local name -> watched module. Seeded with the project's conventional
        # aliases, not only with what `import` statements declare: discover.py
        # loads job_radar with spec_from_file_location() into a local `jr`, so
        # an import-only alias map is blind to exactly the file that nearly
        # broke when the adapters moved. A coincidental local named `jr` would
        # now produce a false positive, which is the safe direction.
        alias = {"jr": job_radar, "job_radar": job_radar,
                 "fc": fetchcore, "fetchcore": fetchcore,
                 "adapters": adapters, "logq": logq}
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.name in WATCHED:
                        alias[a.asname or a.name] = WATCHED[a.name]
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)):
                continue
            mod = alias.get(n.value.id)
            if mod is None:
                continue
            reads += 1
            if n.attr in getattr(mod, "__all__", ()):
                continue
            # a submodule reached through the package is fine: the import
            # names the platform, which is the point
            if mod is adapters and n.attr in adapters._MODULES:
                continue
            why = ("is private" if n.attr.startswith("_") else
                   "exists but is not in __all__" if hasattr(mod, n.attr)
                   else "does not exist")
            problems.append(f"{name}:{n.lineno} reads "
                            f"{n.value.id}.{n.attr} - {why}")

            # Dynamic lookups are the dangerous ones: discover.py used
            # getattr(jr, "fetch_" + platform, None), which returns None
            # without raising, so the adapter move turned every board probe
            # into a no-op and nothing said so.
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                    and n.func.id == "getattr" and n.args
                    and isinstance(n.args[0], ast.Name)):
                continue
            mod = alias.get(n.args[0].id)
            if mod is None:
                continue
            arg = n.args[1] if len(n.args) > 1 else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                continue                 # a literal name: checked above in spirit
            prefix = (arg.left.value if isinstance(arg, ast.BinOp)
                      and isinstance(arg.left, ast.Constant) else None)
            if isinstance(prefix, str):
                for plat in sorted(adapters.ADAPTERS):
                    if not hasattr(mod, prefix + plat):
                        problems.append(f"{name}:{n.lineno} builds "
                                        f"{n.args[0].id}.{prefix}<platform>, "
                                        f"but {prefix}{plat} does not resolve")
                        break
            else:
                problems.append(f"{name}:{n.lineno} reads "
                                f"{n.args[0].id}.<computed> - "
                                f"cannot be verified here")

    return not problems, (f"{len(adapters.ADAPTERS)} adapters, "
                          f"{len(job_radar.__all__)}+{len(fetchcore.__all__)}"
                          f"+{len(adapters.__all__)}+{len(logq.__all__)}"
                          f" declared names, "
                          f"{reads} cross-module reads ok"
                          if not problems else "; ".join(problems))


@check(1, "entry points keep their executable bit")
def _exec_bits():
    """A lost +x is silent, and it disabled the commit gate once already.

    On 2026-10-29 an edit helper wrote its temp file at 0644 and replaced
    three scripts with it. Nothing noticed: the sweeps run `python3 x.py` and
    do not care, "every cron command is executable" only covers the crontab's
    own commands (the .sh wrappers), and the pre-commit hook's guard read
    `[ -x selftest.py ] || exit 0` - so the gate removed itself and reported
    success. These are the files invoked by PATH rather than through python3.
    """
    want = ["job_radar.py", "inbox.py", "discover.py", "verify_tracked.py",
            "board_health.py", "make_fast.py", "prune_live.py", "logq.py",
            "ratecheck.py", "rescore.py", "purge_expired.py", "nearmiss.py",
            "floorcheck.py", "selftest.py", "test_pure.py", "harvest.py",
            "hunt.py", "hn.py",
            "signals.py", "canada_employers.py", "notify_send.py",
            "fetchcore.py", "pre-commit.hook"]
    bad = [f for f in want
           if not os.access(os.path.join(HERE, f), os.X_OK)]
    return not bad, (f"{len(want)} files" if not bad
                     else f"NOT EXECUTABLE: {', '.join(bad)}")


@check(1, "no secret is tracked by git")
def _secrets():
    must_ignore = ["radar/inbox.json", "radar/.ntfy_topic", "applications.md",
                   "radar/events.jsonl", "radar/seen.sqlite3"]
    leaked = []
    for p in must_ignore:
        rc, _ = sh("git", "check-ignore", "-q", p, cwd=ROOT)
        if rc != 0:
            leaked.append(f"{p} NOT ignored")
    rc, out = sh("git", "ls-files", cwd=ROOT)
    for p in must_ignore:
        if p in out.split("\n"):
            leaked.append(f"{p} IS TRACKED")
    return not leaked, f"{len(must_ignore)} checked" if not leaked else "; ".join(leaked)


@check(1, "files the lanes write themselves stay out of git")
def _generated():
    """Not secrets - churn. A lane that writes to its own config or log on a
    schedule must not be able to dirty the working tree, or `git status` stops
    meaning "work you did" and starts meaning "a cron job ran".

    boards_added.log is the reason this exists: the 19:52 inbox lane appends a
    board to targets.json by itself, and before the journal the only place
    that showed up was an unexplained modified file on main. Committing the
    journal would recreate the same problem one level up.

    fast.json is deliberately absent: it is generated AND committed, because
    the fast lane's board list has to travel with the code.
    """
    want = ["radar/boards_added.log", "radar/digest.md", "radar/events.jsonl",
            "radar/radar.log", "radar/fast.log", "radar/.heartbeat",
            "radar/.backoff.json", "radar/.httpcache/x.json.gz"]
    bad = []
    for f in want:
        rc, _ = sh("git", "check-ignore", "-q", f, cwd=ROOT)
        if rc != 0:
            bad.append(f"{f} NOT ignored")
    _, out = sh("git", "ls-files", cwd=ROOT)
    tracked = set(out.split("\n"))
    bad += [f"{f} IS TRACKED" for f in want if f in tracked]
    return not bad, f"{len(want)} checked" if not bad else "; ".join(bad)


# ---------------------------------------------------------------- 2 SERVICE --

@check(2, "cron.service is active")
def _cron_up():
    rc, out = sh("systemctl", "is-active", "cron.service")
    return out.strip() == "active", out.strip()


@check(2, "systemd user units active and enabled")
def _units():
    bad = []
    for u in ("radar-watchdog.timer", "job-radar-web.service"):
        _, a = sh("systemctl", "--user", "is-active", u)
        _, e = sh("systemctl", "--user", "is-enabled", u)
        if a.strip() != "active" or e.strip() != "enabled":
            bad.append(f"{u} active={a.strip()} enabled={e.strip()}")
    return not bad, "watchdog.timer + web" if not bad else "; ".join(bad)


@check(2, "linger is on (units survive logout/reboot)")
def _linger():
    _, out = sh("loginctl", "show-user", os.environ.get("USER", "harman"),
                "-p", "Linger", "--value")
    return out.strip() == "yes", out.strip()


@check(2, "web app answers and its API parses")
def _web():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8737/api/jobs", timeout=15) as f:
            d = json.load(f)
        need = {"jobs", "count", "expired", "stale"}
        missing = need - set(d)
        return not missing, (f"{d['count']} jobs, expired {d['expired']}, "
                             f"stale {d['stale']}" if not missing
                             else f"API missing keys {missing}")
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


@check(2, "alerting prerequisites")
def _alerting():
    topic = os.path.join(HERE, ".ntfy_topic")
    if not os.access(topic, os.R_OK):
        return False, ".ntfy_topic not readable"
    mode = oct(os.stat(topic).st_mode & 0o777)
    try:
        req = urllib.request.Request("https://ntfy.sh/", method="HEAD")
        with urllib.request.urlopen(req, timeout=10) as f:
            code = f.status
    except Exception as e:
        return False, f"ntfy.sh unreachable: {type(e).__name__}"
    return mode == "0o600", f"topic mode {mode}, ntfy.sh HTTP {code}"


# ------------------------------------------------------------------- 3 DATA --

@check(2, "off-VM heartbeat is armed")
def _heartbeat():
    """Past HEARTBEAT_MIN the alert has already fired, or was never set."""
    sys.path.insert(0, HERE)
    import notify_send as ns
    age = ns.heartbeat_age()
    if age is None:
        return False, "ntfy has never accepted a beat"
    return age < ns.HEARTBEAT_MIN, (f"last beat {age:.0f} min ago, alert "
                                    f"after {ns.HEARTBEAT_MIN}")


@check(3, "database passes integrity_check")
def _db():
    try:
        c = sqlite3.connect(f"file:{os.path.join(HERE, 'seen.sqlite3')}?mode=ro",
                            uri=True)
        v = c.execute("PRAGMA integrity_check").fetchone()[0]
        return v == "ok", v
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


@check(3, "expected tables all present")
def _tables():
    want = {"seen", "live", "sweeps", "dismissed", "tracked_live",
            "board_health", "mail_seen", "mail_role", "employer_board",
            "nearmiss", "nearmiss_loc", "pending_jd", "abroad_no",
            "board_reads", "dismissed_job"}
    c = sqlite3.connect(f"file:{os.path.join(HERE, 'seen.sqlite3')}?mode=ro",
                        uri=True)
    have = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing = want - have
    return not missing, f"{len(want)} tables" if not missing else f"MISSING {missing}"


@check(3, "no posting is stuck waiting for its description")
def _pending():
    import pending
    rows = pending.load(os.path.join(HERE, "seen.sqlite3"))
    late = pending.stuck(rows, datetime.now(timezone.utc)
                         .isoformat(timespec="seconds"))
    return not late, (f"{len(rows)} waiting, none over {pending.STUCK_HOURS}h"
                      if not late else
                      f"{len(late)} held over {pending.STUCK_HOURS}h")


@check(3, "board lists are sane and fast is a subset of targets")
def _boards():
    t = json.load(open(os.path.join(HERE, "targets.json")))
    f = json.load(open(os.path.join(HERE, "fast.json")))
    tot = lambda d: sum(len(v) for k, v in d.items()
                        if isinstance(v, list) and k != "devops_vendors")
    nt, nf = tot(t), tot(f)
    problems = []
    if nt < 400:
        problems.append(f"targets.json only {nt} boards")
    if nf < 30:
        problems.append(f"fast.json only {nf} boards - the fast lane is nearly empty")
    if nf > nt:
        problems.append("fast.json is larger than targets.json")
    for k, v in f.items():
        if not isinstance(v, list) or k == "devops_vendors":
            continue
        extra = [x for x in v if isinstance(x, str) and x not in t.get(k, [])]
        if extra:
            problems.append(f"fast.json {k} has boards absent from targets: {extra[:3]}")
    return not problems, f"targets {nt}, fast {nf}" if not problems else "; ".join(problems)


@check(3, "any accepted refusals are bounded and justified")
def _accepted():
    """The one suppression whose failure mode is silence.

    A pause and a cadence stop or reduce polling, and their cost shows up as
    a gap in a footer. An acceptance keeps polling, keeps being refused, and
    agrees not to say so - so a wrong one is invisible by construction. Five
    things fail:

      * a malformed entry, which means NOT accepted, so the alert fires while
        the config claims it is handled.
      * an expiry more than MAX_ACCEPT_DAYS out. The design rests on coming
        back loudly whether or not anyone remembers to review it.
      * a ceiling of 0 or a missing one. An accepted condition is accepted at
        its measured size; without a ceiling a refusal rate that triples is
        still "expected".
      * a `why` too short to be a reason. The next reader is the person
        deciding whether this is still true.
      * a ceiling outside the arithmetic of the condition being accepted, in
        EITHER direction. Below the worst case, the known condition breaches
        the envelope and fires exactly the alert this entry exists to
        suppress. Above twice it, nothing can ever breach, which is the same
        silence the entry is most constrained against - and is worse, because
        the config still reads as bounded. Both have shipped here. See the
        arithmetic below.
    """
    MAX_ACCEPT_DAYS = 30
    MIN_WHY = 60
    # The daily lane fires twice an hour, at :07 and :37, so a platform on a
    # _cadence of N hours is polled 2N times a day, not N. Getting this wrong
    # is half of how the first ceilings came out too low.
    RUNS_PER_HOUR = 2
    import datetime as _dt
    sys.path.insert(0, HERE)
    import adapters
    import job_radar as jr
    t = json.load(open(os.path.join(HERE, "targets.json")))

    def worst_lines(src):
        """Refusal LINES in one fully refused run - the unit the ceilings are
        compared against, which is NOT requests.

        Both counters read the digest text rather than the wire: cronwrap.sh
        and ratecheck.py regex `HTTP Error 429` out of a lane log, and the
        sweep appends exactly one error line per task (job_radar.py:1716)
        however many requests that task made behind it. So a fully dark run
        is one line per task, and `expand` decides how many tasks a board
        entry becomes: 50 Workday tenants were 650 tasks until 2026-11-24 and
        are 50 since. Derived from the live board list and the live expand,
        because both have moved under these ceilings already - the board list
        once, the fan-out once, in opposite directions.
        """
        return sum(len(adapters.expand(src, tok)) for tok in (t.get(src) or []))
    live, problems = jr.accepted_refusals(t)
    raw = {k: v for k, v in (t.get(jr.ACCEPT_KEY) or {}).items()
           if not k.startswith("_")}
    now = _dt.datetime.now(_dt.timezone.utc)

    # Every entry PRESENT, not only the ones in force. An expiry lapsing is
    # the design working (see accepted_refusals), but the ceilings on a
    # lapsed entry still have to be right, because renewing one is a one-word
    # edit to `until` and nothing would re-check the numbers it carries.
    # Malformed entries are already complaints from accepted_refusals; they
    # are skipped here rather than crashing the check that reports them.
    KEYS = ("until", "why", "ceiling_per_run", "ceiling_per_day")
    checkable = {
        src: spec for src, spec in raw.items()
        if isinstance(spec, dict) and not (set(KEYS) - set(spec))
        and all(isinstance(spec[k], int) and not isinstance(spec[k], bool)
                for k in ("ceiling_per_run", "ceiling_per_day"))
        and isinstance(spec["until"], str)}

    for src, spec in sorted(checkable.items()):
        when = _dt.datetime.fromisoformat(spec["until"].replace("Z", "+00:00"))
        days = (when - now).total_seconds() / 86400.0
        if days > MAX_ACCEPT_DAYS:
            problems.append(f"{src} accepted {days:.0f} days out, over the "
                            f"{MAX_ACCEPT_DAYS}-day ceiling")
        if len(str(spec.get("why", ""))) < MIN_WHY:
            problems.append(f"{src}: why is {len(str(spec.get('why','')))} "
                            f"chars, needs {MIN_WHY}")
        # The fifth failure mode, and the only one that has shipped here
        # twice - in both directions.
        #
        # TOO LOW (live 2026-11-22): 500 per run, sized from the worst day on
        # record, 467. An observed day is the LUCKY case, because the
        # challenge is per request and some queries get through, so the
        # arithmetic worst case - every tenant challenged on every one of 13
        # terms, 650 - sat above the ceiling and a fully dark day would have
        # read as an escalation.
        #
        # TOO HIGH (live 2026-11-24, found 2026-11-25): 700 per run, sized as
        # 50 tenants x 14 REQUESTS. The counters have never counted requests
        # (see worst_lines), and the same day's read change collapsed 13
        # tasks per tenant to one, so the counter's own maximum fell to 50
        # while the ceiling stood at 700. An unreachable ceiling is the
        # failure mode this whole entry is constrained against: silence that
        # looks like a bound.
        #
        # Hence a window, not a floor: at least the worst case, under twice
        # it. Both ends derived from config, so neither can fall behind the
        # board list or the task fan-out.
        worst_run = worst_lines(src)
        if worst_run and spec["ceiling_per_run"] < worst_run:
            problems.append(f"{src}: ceiling_per_run {spec['ceiling_per_run']} "
                            f"is under the {worst_run} of a fully refused run")
        elif worst_run and spec["ceiling_per_run"] >= worst_run * 2:
            problems.append(f"{src}: ceiling_per_run {spec['ceiling_per_run']} "
                            f"is over twice the {worst_run} of a fully refused "
                            f"run, so no run can ever breach it")
        polls = jr.polls_per_day((t.get(jr.PACE_KEY) or {}).get(src),
                                 RUNS_PER_HOUR)
        worst_day = worst_run * polls if polls else 0
        if worst_day and spec["ceiling_per_day"] < worst_day:
            problems.append(f"{src}: ceiling_per_day {spec['ceiling_per_day']} "
                            f"is under the {worst_day} of a fully refused day "
                            f"({polls} polls)")
        elif worst_day and spec["ceiling_per_day"] >= worst_day * 2:
            problems.append(f"{src}: ceiling_per_day {spec['ceiling_per_day']} "
                            f"is over twice the {worst_day} of a fully refused "
                            f"day ({polls} polls), so no day can ever breach it")
    if problems:
        return False, "; ".join(problems)[:140]
    if not raw:
        return True, "nothing accepted"
    # LAPSED is said out loud rather than reported as "none in force": the
    # entry is still the record of the decision, the alert is back on, and
    # the reader needs to know which of the two it is looking at.
    return True, "; ".join(
        f"{src} {'until' if src in live else 'LAPSED'} {spec['until'][:10]} "
        f"(run {spec['ceiling_per_run']}>={worst_lines(src)} lines"
        f", day {spec['ceiling_per_day']})"
        for src, spec in sorted(checkable.items()))[:140] or \
        "entries present but none readable"


# Pulled out of _dark so it can be tested against an actual blackout rather
# than only read. A selftest check reads HERE and the live database, so a test
# that wanted to see 59 of 59 dark would have to fake one or the other; this
# takes the rows.
DARK_MIN_BOARDS = 10
DARK_FRAC = 0.9


def dark_verdict(rows, min_boards=DARK_MIN_BOARDS, frac=DARK_FRAC):
    """(platform, errors) rows -> (ok, detail). See _dark for the reasoning."""
    if not rows:
        return True, "board_health has no rows yet - nothing to judge"
    tot, bad = collections.Counter(), collections.Counter()
    for plat, errs in rows:
        tot[plat] += 1
        if (errs or 0) > 0:
            bad[plat] += 1
    judged = {p: n for p, n in tot.items() if n >= min_boards}
    if not judged:
        return True, f"no platform has {min_boards} boards yet"
    dark = sorted((p, bad[p], n) for p, n in judged.items()
                  if bad[p] >= n * frac)
    if dark:
        return False, "DARK: " + "; ".join(
            f"{p} {b}/{n} boards failing their last check" for p, b, n in dark)
    worst = max(sorted(judged), key=lambda p: bad[p] / tot[p])
    return True, (f"worst {worst} {bad[worst]}/{tot[worst]} "
                  f"({bad[worst] / tot[worst]:.0%}) of {len(judged)} "
                  f"platforms judged")


@check(3, "no platform has gone dark")
def _dark():
    """The gap the ceilings cannot cover: a platform that refuses EVERYTHING.

    Asked on 2026-12-14 - what happens if all 59 Workday tenants go dark? -
    and the answer was nothing, for up to three days. All three existing
    alarms measure the wrong side of the coin:

      * the accepted-refusal ceilings bound REFUSALS, and they were sized to
        tolerate a fully dark platform on purpose. A dark run is exactly one
        line per task, 59 of them, and ratecheck tests `> ceiling_per_run`
        against a ceiling of 59 - so with 59 tenants the per-run ceiling is
        not merely unapproached but unreachable. That is the entry working as
        designed; it is also why it can never report this.
      * floorcheck bounds the SHORTLIST, and Workday is worth about 19% of a
        paced run (median 184 with it, 149 without, over 1,196 runs). It
        needs a 60% collapse sustained across three runs.
      * board_health bounds CONSECUTIVE FAILURES PER BOARD, at 3+, and runs
        `50 6 * * 1-5`. A Friday-evening blackout is first named Monday
        06:50.

    Nothing bounded COVERAGE - how many of a platform's boards actually
    answered. So this does.

    It counts failures rather than postings because last_count is
    deliberately sticky: board_health updates only `errors` and `checked` on
    a failed sample, and board_health.py's own comment explains why - on
    2026-11-18 RBC, BMO, TD Bank and CIBC each still held last_count=300
    through an IP-wide throttle, and that stickiness is what stopped the four
    best boards on the radar being pruned. A metric built on it would be
    blind here by construction.

    DARK_FRAC is 0.9 because a near-total blackout is the thing worth saying
    and a partial one is already normal. Measured 2026-12-14: workday is the
    worst platform in the table at 32 of 59 failing (54%), wpjobs is 1 of 2
    and excluded by MIN_BOARDS, and every other platform is at or under 1.9%.
    Across 49 board_health runs on record the whole radar's fetch errors
    peaked at 43, so even crediting every one of them to Workday the high
    water mark is 73% - 17 points below this floor. A blackout is 100%.

    MIN_BOARDS is 10 for floorcheck's reason: a fraction of 2 is not a
    fraction, and wpjobs at 1 of 2 would fire on a single throttled board.

    Staleness is NOT checked here on purpose. If board_health has not run,
    the watchdog's sweep-recency check and board_health's own last-sweep line
    say so, and a second voice saying it adds nothing.
    """
    c = sqlite3.connect(f"file:{os.path.join(HERE, 'seen.sqlite3')}?mode=ro",
                        uri=True)
    try:
        rows = list(c.execute("SELECT platform, errors FROM board_health"))
    except sqlite3.Error as e:
        return False, f"cannot read board_health ({e})"
    return dark_verdict(rows)


def snapshot_age(taken, now=None):
    """'taken 33h ago, Fri 06:53' for morning_check's coverage line.

    board_health runs on weekday mornings only, so its snapshot is up to
    three days old by Monday and was being read as the present."""
    if not taken:
        return "never taken"
    try:
        when = datetime.fromisoformat(taken.replace("Z", "+00:00"))
    except ValueError:
        return f"taken at an unreadable time: {taken!r}"
    now = now or datetime.now(timezone.utc)
    hours = (now - when).total_seconds() / 3600
    local = when.astimezone().strftime("%a %H:%M")
    age = f"{hours:.0f}h ago" if hours >= 1 else "under an hour ago"
    return f"taken {age}, {local}" + (" - STALE" if hours > 24 else "")


@check(3, "any platform cadence is well-formed and leaves coverage")
def _cadence():
    """A reduced cadence is a deliberate suppression too, so same contract.

    Three things fail:

      * a malformed `_cadence` entry, which fails toward polling every run -
        so the footprint reduction silently does not happen.
      * fewer than MIN_SLOTS hours. One slot a day means a single missed cron
        run blinds the platform for 24 hours with nothing going red; two is
        the floor at which the mechanism tolerates one failure.
      * a paced platform with no boards left in targets.json, which is a
        deletion wearing the costume of a cadence - the same failure the
        pause check guards against.
    """
    MIN_SLOTS = 2
    sys.path.insert(0, HERE)
    import job_radar as jr
    t = json.load(open(os.path.join(HERE, "targets.json")))
    _, problems = jr.paced_sources(t)
    # A malformed retry_hours sends no retries, so the config would promise
    # a second chance that never happens.
    problems = problems + jr.retry_sources(t)[1]
    raw = t.get(jr.PACE_KEY) or {}
    paced = {k: v for k, v in raw.items() if not k.startswith("_")}
    for src, spec in sorted(paced.items()):
        hours = (spec or {}).get("hours") if isinstance(spec, dict) else None
        if isinstance(hours, list) and 0 < len(hours) < MIN_SLOTS:
            problems.append(f"{src} polls only {len(hours)}x a day - one "
                            f"missed run blinds it for a day")
        if not t.get(src):
            problems.append(f"{src} is paced but has no boards in targets")
    if problems:
        return False, "; ".join(problems)[:140]
    if not paced:
        return True, "nothing paced"
    return True, "; ".join(
        f"{src} polls in {len(spec['hours'])} hours/day "
        f"({len(t.get(src, []))} boards)"
        for src, spec in sorted(paced.items()))[:140]


@check(3, "any platform pause is well-formed and time-boxed")
def _pause():
    """A pause is a deliberate suppression, so it is reported, not failed on.

    Two things DO fail, because both defeat the point of the mechanism:

      * a malformed `_paused` entry, which fails toward polling - so the
        platform is NOT paused while the config says it is, and the only way
        to find out is to read a sweep footer.
      * a pause more than MAX_PAUSE_DAYS out. The design rests on expiring by
        itself so a forgotten pause heals; a pause set years ahead is a
        deletion wearing the costume of a pause, and 50 boards vanish with
        nothing ever going red.
    """
    MAX_PAUSE_DAYS = 14
    import datetime as _dt
    sys.path.insert(0, HERE)
    import job_radar as jr
    t = json.load(open(os.path.join(HERE, "targets.json")))
    live, problems = jr.paused_sources(t)
    now = _dt.datetime.now(_dt.timezone.utc)
    for src, until in sorted(live.items()):
        when = _dt.datetime.fromisoformat(until.replace("Z", "+00:00"))
        days = (when - now).total_seconds() / 86400.0
        if days > MAX_PAUSE_DAYS:
            problems.append(f"{src} paused {days:.0f} days out, over the "
                            f"{MAX_PAUSE_DAYS}-day ceiling")
    if problems:
        return False, "; ".join(problems)[:140]
    if not live:
        return True, "nothing paused"
    return True, "; ".join(
        f"{src} paused until {u} ({len(t.get(src, []))} boards)"
        for src, u in sorted(live.items()))[:140]


# ------------------------------------------------------------------ 4 SMOKE --

@check(4, "every entry point responds to --help")
def _help():
    bad = []
    for f in ("job_radar.py", "inbox.py", "discover.py", "verify_tracked.py",
              "board_health.py", "make_fast.py", "prune_live.py", "logq.py",
              "ratecheck.py", "rescore.py", "purge_expired.py", "nearmiss.py",
              "floorcheck.py"):
        rc, out = sh(sys.executable, os.path.join(HERE, f), "--help", timeout=30)
        if rc != 0:
            bad.append(f"{f} rc={rc} {out.strip()[:60]}")
    return not bad, "13 entry points" if not bad else "; ".join(bad)


@check(4, "one-board sweep runs the real pipeline without touching state")
def _sweep():
    before = _counts()
    tiny = "/tmp/.selftest-targets.json"
    json.dump({"greenhouse": ["trolley"], "devops_vendors": []}, open(tiny, "w"))
    rc, out = sh(sys.executable, os.path.join(HERE, "job_radar.py"),
                 "--targets", tiny, "--all", "--no-claim",
                 "--level", "entry,mid,senior", "--min-score", "0",
                 timeout=180)
    os.remove(tiny)
    after = _counts()
    if rc != 0:
        return False, f"rc={rc} {out.strip()[-160:]}"
    if "scanned" not in out:
        return False, f"no summary line in output: {out.strip()[-160:]}"
    if before != after:
        return False, f"STATE CHANGED despite --no-claim: {before} -> {after}"
    m = re.search(r"(\d+) scanned", out)
    return True, f"{m.group(1) if m else '?'} postings scanned, db untouched"


def _counts():
    c = sqlite3.connect(f"file:{os.path.join(HERE, 'seen.sqlite3')}?mode=ro",
                        uri=True)
    return tuple(c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                 for t in ("seen", "live", "sweeps"))


@check(4, "platforms said to list descriptions really do")
def _in_list():
    """Ten platforms were trusted to deliver the description in pass 1. Two
    never did, and nothing measured it: the postings scored 14 on a title and
    were never tracked. This reads one live board per such platform and looks
    at how much text there is beyond the title and location."""
    import statistics
    import adapters
    t = json.load(open(os.path.join(HERE, "targets.json")))
    bad, ok, skipped = [], [], []
    for plat in adapters.IN_LIST:
        if plat in adapters.TITLE_ONLY:
            skipped.append(plat)
            continue
        sizes, err = [], ""
        for tok in (t.get(plat) or [])[:4]:          # first board with postings
            try:
                jobs = adapters.ADAPTERS[plat](adapters.expand(plat, tok)[0])
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:80]
                continue
            sizes = [len(j["blob"]) - len(j["title"]) - len(j["location"])
                     for j in jobs]
            if sizes:
                break
        if not sizes:
            if t.get(plat):
                bad.append(f"{plat}: no postings to measure {err}".strip())
            continue
        # 1000, not 150: Taleo's list carries a 270-character teaser, which
        # passed the first version of this check and is still not a
        # description. The real ones measure 3,800 and up.
        med = int(statistics.median(sizes))
        (ok if med >= 1000 else bad).append(f"{plat} {med}")
    # An `html` board is read in pass 2 only if its target says where the
    # description is on a posting page. One without that is scored on titles.
    for tg in t.get("html") or []:
        if not (tg.get("description") or {}).get("start"):
            bad.append(f"html/{tg.get('name', tg.get('url'))}: "
                       "no `description` block in its target")
    note = f"; known title-only: {', '.join(skipped)}" if skipped else ""
    if bad:
        return False, ("TITLE ONLY, needs a hydrate: " + "; ".join(bad) + note)
    return True, "median description chars: " + ", ".join(ok) + note


@check(4, "verify_tracked --dry-run writes nothing")
def _verify_dry():
    # Watch tracked_live, the ONLY table verify_tracked ever writes - and
    # watch its row CONTENTS, not just the count, because a state or misses
    # change rewrites a row in place.
    #
    # This used to compare _counts(), i.e. seen/live/sweeps - three tables
    # verify_tracked does not touch at all, and three that a cron sweep
    # rewrites every half hour. --dry-run takes minutes over the network, so
    # the fast lane lands inside that window often, and the check then failed
    # with "state changed during --dry-run" while verify_tracked had done
    # nothing wrong. Caught on 2026-10-27: the 01:10 fast lane committed at
    # 01:12:33Z mid-check, seen went 485 -> 494 and live 119,054 -> 119,709,
    # and two back-to-back runs with no sweep in the window left tracked_live
    # byte-identical. A safety net that cries wolf gets ignored.
    before = _tracked_live()
    rc, out = sh(sys.executable, os.path.join(HERE, "verify_tracked.py"),
                 "--dry-run", timeout=600)
    if rc != 0:
        return False, f"rc={rc} {out.strip()[-160:]}"
    after = _tracked_live()
    if after != before:
        return False, (f"tracked_live changed during --dry-run: "
                       f"{before[0]} rows -> {after[0]} rows")
    m = re.search(r"(\d+) open", out)
    return True, f"{m.group(1) if m else '?'} open, {before[0]} rows untouched"


def _tracked_live():
    """(row count, digest of every row) - stable across processes.

    hashlib, not hash(): Python randomises string hashing per process, so a
    hash()-based digest compares two different seeds and always looks changed.
    That mistake is how this check was first mis-diagnosed.
    """
    c = sqlite3.connect(f"file:{os.path.join(HERE, 'seen.sqlite3')}?mode=ro",
                        uri=True)
    rows = list(c.execute("SELECT url, state, misses, checked, detail "
                          "FROM tracked_live ORDER BY url"))
    return len(rows), hashlib.sha256(repr(rows).encode()).hexdigest()


@check(4, "board_health --report reads cleanly")
def _health_report():
    rc, out = sh(sys.executable, os.path.join(HERE, "board_health.py"),
                 "--report", timeout=120)
    m = re.search(r"(\d+) boards tracked", out)
    return rc == 0 and bool(m), (f"{m.group(1)} boards tracked" if m
                                 else f"rc={rc} {out.strip()[-120:]}")


@check(4, "make_fast fills the lane and honours its floor")
def _guard():
    """Three things, and the live fast.json must survive all of them.

    The old version of this check wrote a one-producer digest and asserted
    make_fast REFUSED. That stopped being the contract on 2026-11-02: the
    digest is now one tiebreak out of five rather than the selection itself,
    so a thin digest produces a full lane instead of an empty one. The failure
    mode was designed out, so the check that guarded it had to change - and
    note it would now have OVERWRITTEN fast.json with a passing run, which is
    why every case here writes to --out in /tmp.
    """
    out_dir = tempfile.mkdtemp(prefix=".selftest-fast-")
    thin = os.path.join(out_dir, "digest.md")
    with open(thin, "w") as fh:
        fh.write("- **onlyone** · nothing\n")
    before = open(os.path.join(HERE, "fast.json")).read()
    probs = []
    try:
        # 1. a thin digest must NOT shrink the lane any more
        dest = os.path.join(out_dir, "a.json")
        rc, _o = sh(sys.executable, os.path.join(HERE, "make_fast.py"), thin,
                    "--out", dest, timeout=120)
        if rc != 0:
            probs.append(f"a thin digest still fails the build (rc={rc})")
        else:
            got = sum(len(v) for k, v in json.load(open(dest)).items()
                      if isinstance(v, list) and k != "devops_vendors")
            if got < 90:
                probs.append(f"thin digest produced only {got} boards")

        # 2. the ABSOLUTE floor must refuse, and write nothing
        dest2 = os.path.join(out_dir, "b.json")
        rc2, _o2 = sh(sys.executable, os.path.join(HERE, "make_fast.py"),
                      "--target", "5", "--out", dest2, timeout=120)
        if rc2 == 0 or os.path.exists(dest2):
            probs.append(f"floor did not hold (rc={rc2}, "
                         f"wrote={os.path.exists(dest2)})")

        # 3. an unreadable database must refuse rather than rank on nothing
        dest3 = os.path.join(out_dir, "c.json")
        rc3, _o3 = sh(sys.executable, os.path.join(HERE, "make_fast.py"),
                      "--db", os.path.join(out_dir, "no.sqlite3"),
                      "--out", dest3, timeout=120)
        if rc3 == 0 or os.path.exists(dest3):
            probs.append(f"missing db did not refuse (rc={rc3})")
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)
    if open(os.path.join(HERE, "fast.json")).read() != before:
        probs.append("THE LIVE fast.json WAS MODIFIED by this check")
    return not probs, ("lane fills, floor holds, db required"
                       if not probs else "; ".join(probs))


@check(4, "watchdog runs and reports a verdict")
def _watchdog():
    env = dict(os.environ, RADAR_NTFY_TOPIC="")
    p = subprocess.run([os.path.join(HERE, "watchdog.sh")], capture_output=True,
                       text=True, timeout=120, cwd=HERE, env=env)
    out = p.stdout + p.stderr
    if p.returncode not in (0, 1):
        return False, f"rc={p.returncode} (expected 0 healthy or 1 problem found)"
    if "cron.service" not in out:
        return False, f"no verdict in output: {out.strip()[:120]}"
    return p.returncode == 0, ("healthy" if p.returncode == 0
                               else "ran, but reported: "
                                    + "; ".join(l.strip() for l in out.splitlines()
                                                if l.strip().startswith("!!")))


@check(4, "logq reads the event log")
def _logq():
    rc, out = sh(sys.executable, os.path.join(HERE, "logq.py"), "--days", "2",
                 timeout=60)
    if rc != 0 and "does not exist yet" in out:
        return True, "no events yet (fresh install)"
    m = re.search(r"(\d+) runs in the last", out)
    return rc == 0 and bool(m), (f"{m.group(1)} runs readable" if m
                                 else f"rc={rc} {out.strip()[-120:]}")


@check(4, "ratecheck parses every lane log")
def _ratecheck():
    """Does the PARSER still read all three lane logs?

    Deliberately tolerant of rc=1: being throttled is not a parser fault, and
    the check that fails on rc=1 is _not_throttled below. rc=2 does fail here,
    because "no sweeps logged" means this never read anything.
    """
    rc, out = sh(sys.executable, os.path.join(HERE, "ratecheck.py"),
                 "--days", "3", timeout=120)
    return rc in (0, 1) and "rate-limit errors" in out, \
        (out.strip().splitlines()[-1][:90] if out.strip() else f"rc={rc}")


@check(4, "no lane is being rate-limited")
def _not_throttled():
    """Are the boards currently refusing our requests?

    Between 2026-11-15 and 2026-11-18 the radar logged 116,471 rate-limit
    errors against Workday, every sweep lost most of its Workday coverage, and
    morning_check printed VERDICT: clean three days running. Nothing could fail
    on it: ratecheck returned 0 whatever it found, and the only check that
    looked at 429s asserted merely that the parser had produced output.

    Tier 4 ON PURPOSE, which is the opposite of where this started. Tiers 1-3
    gate commits - the pre-commit hook runs `selftest.py --quick` and refuses
    the commit if it fails - and being throttled by a third party is a fact
    about the world, not a defect in the diff. Putting it in tier 3 meant a
    live incident blocked every commit, including the commit fixing the
    monitoring, which is precisely when you need to be able to land code.

    So the commit gate stays about code, and the two things that watch the
    SYSTEM read ratecheck directly and promptly: morning_check.sh section 7
    (which sets its verdict from this exit code) and watchdog.sh check 5,
    every 15 minutes off the systemd timer. The weekly ratecheck cron lane
    stays as the backstop it always was.
    """
    rc, out = sh(sys.executable, os.path.join(HERE, "ratecheck.py"),
                 "--days", "2", "--quiet", timeout=120)
    if rc == 0:
        # rc=0 covers three different days now: nothing happened, a throttle
        # happened and stopped, or the refusals are an accepted condition
        # inside its ceilings. All three pass; the detail says which, rather
        # than printing "no lane over its threshold" about a day with 4,439
        # refusals in it. Any "-- " line ratecheck prints is that explanation.
        held = next((ln.strip() for ln in out.splitlines()
                     if ln.strip().startswith("--")), None)
        return True, (held[:140] if held
                      else "no lane over its 429 threshold in 2 days")
    if rc == 1:
        hit = next((l.strip().lstrip("! ") for l in out.splitlines()
                    if "!!" in l), out.strip())
        return False, hit[:140]
    return False, f"ratecheck could not assess (rc={rc}) {out.strip()[:70]}"


# -------------------------------------------------------------------- main --

TIER = {1: "STATIC", 2: "SERVICE", 3: "DATA", 4: "SMOKE"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true",
                    help="skip tier 4 (the smoke tests that use the network)")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    failed = 0
    for tier in sorted(TIER):
        if a.quick and tier == 4:
            print(f"\n  -- tier {tier} {TIER[tier]}: skipped (--quick)")
            continue
        print(f"\n  -- tier {tier} {TIER[tier]} " + "-" * 46)
        for t, name, fn in RESULTS:
            if t != tier:
                continue
            try:
                ok, detail = fn()
            except Exception as e:
                ok, detail = False, f"{type(e).__name__}: {e}"
            print(f"  [{'PASS' if ok else 'FAIL'}] {name:52} {detail}")
            if not ok:
                failed += 1
    total = len([r for r in RESULTS if not (a.quick and r[0] == 4)])
    print(f"\n  {total - failed}/{total} checks passed"
          + (f"  -- {failed} FAILED" if failed else "  -- all good"))
    return failed


if __name__ == "__main__":
    sys.exit(main())
